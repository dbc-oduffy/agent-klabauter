"""The joint mode of ``dispatch.land_run``: one landing of a co-tenant need cycle's halted runs.

``params["joint"]`` names the cycle's run ids. The call refuses unless ``co_tenant_cycle`` confirms the ids
form one cycle. The union is each run's halted-withheld-index entry (withheld plus declared paths) and the
dirty files under its record dir. A path a run withholds lands as HEAD plus each run's own delta
(its ``withheld-own-delta.json`` blob, 3-way applied in turn over
its baseline or its base commit's blob), never a worktree or ``kept.json`` blob; a withheld path with no own
blob refuses, and a ``{kind: co_tenant}`` print is the owner's path and contributes nothing. An overlapping hunk
refuses before any export. The test leg (``run_leg``: one ``clean_export`` over the union, pytest over
``landing_reach.seeds_for_landing``; a red whose failing ids all fail at HEAD is ``pre_existing``) never runs in
the op: ``land`` reads the verdict ``joint_leg_verdict`` recorded under the union's key, launches the detached
leg and replies ``awaiting: joint-test-leg`` when none is fresh. The union is
then staged into a private index seeded from HEAD and committed once through ``combined_landing.land_combined``
(its ``_commit_index`` and crediting), with a ``Joint-Land: <run_id>`` trailer per run; a run it leaves
``partial`` fails the landing. The repo's own index keeps every peer entry; only landed paths it still held at
the old HEAD blob move to the new one.

``land`` (the mode entry) only confirms the cycle and replies with the landing's ``joint_land_receipt``
(``joint-land-started``, ``joint-land-running``, ``landed`` or ``refused``); the detached
``joint_land_background`` worker runs ``land_now``, the synchronous landing described above.

Trap: the test leg exports the worktree bytes of every union path; a composed path is committed as HEAD plus
the runs' own deltas, so a foreign hunk riding in the worktree is tested but not committed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.combined_landing import _git
from coordinator_core.session import record_homes

JOINT_TRAILER = "Joint-Land"
MIN_RUNS = 2

REFUSED_IDS = "joint-ids"
REFUSED_NOT_CYCLE = "joint-not-a-cycle"
REFUSED_RUN = "joint-run"
REFUSED_COMPOSE = "joint-compose-unavailable"
REFUSED_OVERLAP = "joint-overlap"
REFUSED_TOO_LARGE = "joint-too-large"
REFUSED_LEG_RED = "joint-red"
REFUSED_LEG_INCONCLUSIVE = "joint-inconclusive"
REFUSED_EXPORT = "joint-export"
REFUSED_INDEX = "joint-index"
REFUSED_COMMIT = "joint-commit"
REFUSED_LAND_WORKER = "joint-land-worker"

_ACCEPTED = ("green", "pre_existing")


def _refuse(error: str, refused: str, **extra: object) -> dict:
    return {"committed": False, "sha": None, "error": error, "refused": refused, **extra}


def _norm(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def _ids(raw: object) -> Optional[list]:
    if not isinstance(raw, list) or any(not isinstance(i, str) or not safe_id(i) for i in raw):
        return None
    ids = sorted(dict.fromkeys(raw))
    return ids if len(ids) >= MIN_RUNS else None


def confirm_cycle(root: Path, ids: list) -> bool:
    """True when `ids` are one strongly connected set of need edges: from every id, following needs that stay
    inside `ids` reaches every other id. A set of three runs that all hold one path is one such set even
    though the shortest cycle `cycle_through` finds names two of them."""
    from coordinator_core.ops.dispatch_emit import co_tenant_cycle

    wanted = set(ids)

    def reach(start: str) -> set:
        seen, stack = {start}, [start]
        while stack:
            node = stack.pop()
            for nxt in co_tenant_cycle.joint_needs(root, node, wanted):
                if nxt in wanted and nxt not in seen:
                    seen.add(nxt)
                    stack.append(nxt)
        return seen

    return all(reach(run_id) == wanted for run_id in ids)


def _own_deltas(root: Path, run_id: str) -> dict:
    """``{path: blob sha}`` of the run's own image of each path, derived at use from its journaled writes plus
    the live tree (``own_delta_live.own_blob``) over the path set of ``withheld-own-delta.json``, the run's
    journal, and the base-absent paths its baseline and withheld prints name; the recorded blob only for a path
    whose own image does not derive. Never scans the tree. Empty when nothing is recorded or derivable."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution, own_delta_live, own_edit_journal
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE

    recorded: dict = {}
    try:
        doc = json.loads((record_dir(root, run_id) / WITHHELD_OWN_DELTA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = None
    paths = doc.get("paths") if isinstance(doc, dict) else None
    for path, spec in (paths.items() if isinstance(paths, dict) else ()):
        blob = spec.get("blob") if isinstance(spec, dict) else None
        if isinstance(path, str) and isinstance(blob, str) and blob:
            recorded[_norm(path)] = blob
    journaled: set = set()
    named_new: set = set()
    try:
        journaled = {_norm(p) for p in own_edit_journal.entries(record_dir(root, run_id))}
        named_new = {_norm(p) for p in _run_prints(root, run_id)}
    except ValueError:
        pass
    named_new |= {p for p, sha in (halted_hunk_attribution._baseline(root, run_id) or {}).items() if sha is None}
    candidates = sorted(set(recorded) | journaled | named_new)
    if not candidates:
        return {}
    derived = own_delta_live.derive_own_delta(root, run_id, candidates)
    out: dict = {}
    for path in candidates:
        delta = derived.get(path)
        keep = delta is not None and delta.image is not None and (
            path in recorded or path in journaled or delta.source == own_delta_live.SOURCE_NEW_FILE
        )
        blob = None
        if keep:
            try:
                blob = write_object(resolve_git_common_dir(root), b"blob", delta.image)
            except OSError as exc:
                print(f"[land-joint] advisory: own image of {path} not stored ({type(exc).__name__}: {exc}); recorded blob used", file=sys.stderr)
                blob = None
        if blob is None:
            blob = recorded.get(path)
        if blob:
            out[path] = blob
    return out


def _blob(common: Path, sha: Optional[str]) -> Optional[bytes]:
    from coordinator_core.git.git_objects import read_object

    if sha is None:
        return b""
    got = read_object(common, sha)
    return got[1] if got is not None and got[0] == "blob" else None


class _Why(str):
    """A compose refusal message carrying its refusal ``kind``."""

    kind: str = REFUSED_COMPOSE

    def __new__(cls, text: str, kind: str) -> "_Why":
        obj = super().__new__(cls, text)
        obj.kind = kind
        return obj


def compose_path(root: Path, head, common: Path, path: str, runs: list) -> tuple:
    """``(bytes, None)`` of `path` as HEAD plus each of `runs` (``[(run_id, baseline sha | None, own-delta blob)]``,
    optionally a fourth ``base pre-image sha | None`` used only when the baseline's delta overlaps) own delta
    applied in turn, or ``(None, reason)`` naming the run whose pre-image or hunk cannot apply, or whose own delta
    is too large to merge."""
    from coordinator_core.git.own_delta_merge import MAX_MERGE_LINES, apply_own_delta, too_large
    from coordinator_core.ops.dispatch_emit.grind_landing_select import _image_form

    head_raw = head.head_bytes(path) if head.in_head(path) else b""
    if head_raw is None:
        return None, f"HEAD bytes of {path} are unreadable"
    built = head_raw
    applied: list = []
    for run_id, pre_sha, blob_sha, *alt in runs:
        pre_raw, post_raw = _blob(common, pre_sha), _blob(common, blob_sha)
        if pre_raw is None or post_raw is None:
            return None, f"{path}: {run_id}'s baseline or own-delta blob is unreadable"
        pre, post, tip = (_image_form(root, path, raw, head_raw) for raw in (pre_raw, post_raw, built))
        if pre is None or post is None or tip is None:
            return None, f"{path}: {run_id}'s image has no line-ending-normal form"
        nxt = post if pre == tip else apply_own_delta(pre, post, tip)
        if nxt is None and alt:
            base_raw = _blob(common, alt[0])
            base = _image_form(root, path, base_raw, head_raw) if base_raw is not None else None
            if base is not None and base != pre:
                nxt = post if base == tip else apply_own_delta(base, post, tip)
        if nxt is None and too_large(pre, post, tip):
            return None, _Why(
                f"{path}: {run_id}'s own delta is too large to merge (over MAX_MERGE_LINES={MAX_MERGE_LINES} lines)",
                REFUSED_TOO_LARGE,
            )
        if nxt is None:
            return None, _Why(
                f"{path}: {run_id}'s hunk overlaps {', '.join(applied) if applied else 'a change already at HEAD'}",
                REFUSED_OVERLAP,
            )
        built = nxt
        applied.append(run_id)
    return built, None


CO_TENANT_KIND = "co_tenant"


def _run_prints(root: Path, run_id: str) -> dict:
    """``{path: blob sha | typed entry}`` of the run's ``withheld-prints.json``; empty when absent or unreadable."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.write_baseline import WITHHELD_PRINTS_FILE

    try:
        doc = json.loads((record_dir(root, run_id) / WITHHELD_PRINTS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {_norm(p): v for p, v in doc.items() if isinstance(p, str)} if isinstance(doc, dict) else {}


def _own_blob(root: Path, run_id: str, path: str, prints: dict, deltas: dict) -> tuple:
    """``(kind, blob sha | None)``: ``("typed", None)`` for a ``{kind: co_tenant}`` print, ``("blob", sha)`` for
    the run's own-delta post-image of `path`, ``("none", None)`` otherwise (a withheld print or parked blob is a
    worktree snapshot carrying peers' hunks and is never an own blob)."""
    printed = prints.get(path)
    if isinstance(printed, dict) and printed.get("kind") == CO_TENANT_KIND:
        return "typed", None
    if deltas.get(path):
        return "blob", deltas[path]
    return "none", None


def _materialise(common: Path, run_id: str, root: Path, blob: str) -> None:
    """Put `blob` in the object store from the run's ``withheld-blobs/`` when the store lacks it."""
    from coordinator_core.git.git_objects import read_object, write_object
    from coordinator_core.ops.dispatch_emit import halt_tree_evict
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if read_object(common, blob) is not None:
        return
    try:
        data = (record_dir(root, run_id) / halt_tree_evict.BLOBS_DIR / blob).read_bytes()
    except OSError:
        return
    write_object(common, b"blob", data)


def _pre_image(root: Path, common: Path, run_id: str, path: str, baseline: dict) -> tuple:
    """``(True, sha | None)`` of the blob `run_id` staged `path` against: its ``write_baseline`` entry, else the
    path's blob at the run's recorded base commit; ``(False, None)`` when neither is recorded."""
    from coordinator_core.git.rollback_check import ABSENT, _blob_at_commit
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if path in baseline:
        return True, baseline[path]
    base = halted_hold_release._base_sha(halted_run._read(record_dir(root, run_id)) or {})
    if not base:
        return False, None
    got = _blob_at_commit(common, base, path)
    if got is None:
        return False, None
    return True, None if got is ABSENT else got


def _unchanged_base_blob(root: Path, common: Path, run_id: str, path: str, head) -> tuple:
    """``(True, sha | None)`` of `path` at the run's base commit when HEAD still holds that same blob (the path is
    unchanged since the run began), else ``(False, None)``."""
    from coordinator_core.git.rollback_check import ABSENT, _blob_at_commit
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    base = halted_hold_release._base_sha(halted_run._read(record_dir(root, run_id)) or {})
    if not base:
        return False, None
    at_base = _blob_at_commit(common, base, path)
    if at_base is None:
        return False, None
    sha = None if at_base is ABSENT else at_base
    head_raw = head.head_bytes(path) if head.in_head(path) else b""
    if head_raw is None or _blob(common, sha) != head_raw:
        return False, None
    return True, sha


#: Run record dirs (`ask_contract.record_dir`). trap: a halted run's withheld set carries every record file it
#: and its earlier attempts wrote, mostly with a print whose blob was never written; each run's halt-record commit
#: lands them, so a joint code landing never composes one.
_RUN_RECORD_PREFIXES = (record_homes.home_rel("warp") + "/", "scratch/warp/")


def _is_record_path(path: str) -> bool:
    """True for a path under a run-record prefix and for the bare prefix directory itself (``state/warp``)."""
    return (path.rstrip("/") + "/").startswith(_RUN_RECORD_PREFIXES)


def _ignored(root: Path, paths: set) -> set:
    """The untracked `paths` git ignores, one spawn; a tracked path is never reported ignored.

    trap: a halted run's withheld set can carry its own ignored record-dir scratch (``state/warp/<run>/prompts``);
    such a path has no own blob and a commit cannot carry it."""
    if not paths:
        return set()
    done = _git(root, "check-ignore", "-z", "--stdin", stdin="\0".join(sorted(paths)).encode("utf-8") + b"\0")
    if done.returncode not in (0, 1):
        return set()
    return {_norm(n) for n in done.stdout.split("\0") if n}


def _plan(root: Path, ids: list) -> tuple:
    """``(plan, None)`` with ``plan = {union, composed: {path: bytes}, exempt: {run_id: [path]}, head}``, or
    ``(None, refusal reply)``. A withheld path no run composes (every withholder printed it ``co_tenant``) leaves
    the union; a withheld path with a run's own record never reads worktree bytes."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution, halted_withheld_index

    entries = halted_withheld_index.entries(root)
    withheld: dict = {}
    union: set = set()
    for run_id in ids:
        entry = entries.get(run_id)
        if entry is None:
            return None, _refuse(f"{run_id} has no halted-withheld index entry", REFUSED_RUN, run_id=run_id)
        withheld[run_id] = {_norm(p) for p in entry.paths}
        union |= withheld[run_id] | {_norm(p) for p in entry.declared}
    dropped = {p for p in union if _is_record_path(p)} | _ignored(root, union)
    if dropped:
        union -= dropped
        withheld = {run_id: paths - dropped for run_id, paths in withheld.items()}
    head = HeadView(root, union)
    common = resolve_git_common_dir(root)
    composed: dict = {}
    deltas = {run_id: _own_deltas(root, run_id) for run_id in ids}
    baselines = {run_id: halted_hunk_attribution._baseline(root, run_id) or {} for run_id in ids}
    prints = {run_id: _run_prints(root, run_id) for run_id in ids}
    declared_all = {_norm(p) for entry in entries.values() for p in entry.declared}
    exempt: dict = {}
    for path in sorted(set().union(*withheld.values())):
        runs: list = []
        for run_id in ids:
            if path not in withheld[run_id]:
                continue
            kind, blob = _own_blob(root, run_id, path, prints[run_id], deltas[run_id])
            if kind == "typed":
                exempt.setdefault(run_id, []).append(path)
                continue
            if blob is None:
                if not (root / path).exists() and head.in_head(path):
                    continue
                return None, _refuse(
                    f"{run_id} withholds {path} and records no own blob for it; a joint landing never takes a "
                    "withheld path from worktree bytes", REFUSED_COMPOSE, path=path, run_id=run_id,
                )
            known, pre = _pre_image(root, common, run_id, path, baselines[run_id])
            if not known:
                return None, _refuse(
                    f"{run_id} records no baseline and no base commit blob for {path}; its own delta has no pre-image",
                    REFUSED_COMPOSE, path=path, run_id=run_id,
                )
            _materialise(common, run_id, root, blob)
            unchanged, base_pre = _unchanged_base_blob(root, common, run_id, path, head)
            runs.append((run_id, pre, blob, base_pre) if unchanged else (run_id, pre, blob))
        if not runs:
            if path not in declared_all and any(path in v for v in exempt.values()):
                union.discard(path)
            continue
        data, why = compose_path(root, head, common, path, runs)
        if data is None:
            return None, _refuse(
                f"{why} (path {path}, runs {', '.join(r[0] for r in runs)})",
                getattr(why, "kind", REFUSED_COMPOSE),
                path=path, runs=[r[0] for r in runs],
            )
        composed[path] = data
    return {"union": union, "composed": composed, "head": head, "exempt": exempt}, None


def _record_dirty(root: Path, ids: list) -> list:
    """Dirty (modified, deleted or untracked) files under the runs' record dirs, one spawn."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rels = [record_dir(root, run_id).relative_to(root).as_posix() for run_id in ids]
    done = _git(root, "ls-files", "-z", "-d", "-m", "-o", "--exclude-standard", "--", *rels)
    return [_norm(n) for n in done.stdout.split("\0") if n] if done.ok else []


def _judge(ran: subprocess.CompletedProcess) -> tuple:
    """``(verdict, failing ids, tail)`` of one pytest run: green, or red with the failing node ids."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    out = ran.stdout + ran.stderr
    tail = out.strip()[-2000:]
    if ran.returncode == 0 or cov.hygiene_only_exit(ran.returncode, out):
        return "green", (), tail
    if cov.collection_error(ran.returncode, out):
        return "red", cov.failing_ids(out), f"test collection failed: {tail}"
    return "red", cov.failing_ids(out), tail


LEG_CO_TENANT = "co_tenant_dependency"


def _leg(root: Path, label: str, union: list, seeds: list, members: list) -> tuple:
    """``(verdict, failing ids, tail)`` of one clean export over `union` crediting the `members` run ids and one
    pytest over `seeds`. A red whose failing ids all fail in a plain HEAD export is ``pre_existing``. An export that
    imports a peer path only in an uncommitted edit is its own ``co_tenant_dependency`` verdict whose second field
    is ``(peer path,)``, never folded into ``inconclusive``. Never raises: a setup failure is ``inconclusive``."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    argv = ["pytest", *seeds]
    try:
        with cov.clean_export(root, label, union, argv=argv, members=members) as dest:
            verdict, failing, tail = _judge(_pytest_in(root, dest, label, seeds))
        if verdict == "green":
            return "green", (), tail
        if failing:
            with cov.clean_export(root, f"{label}-base", (), argv=argv, members=members) as base:
                _, at_base, _ = _judge(_pytest_in(root, base, f"{label}-base", list(failing)))
            if set(failing) <= set(at_base):
                return "pre_existing", failing, f"every failing test also fails at HEAD: {', '.join(failing)}"
        return "red", failing, tail
    except cov.CoTenantDependency as exc:
        return LEG_CO_TENANT, (_norm(exc.peer),), str(exc)
    except cov.ExportError as exc:
        return "inconclusive", (), str(exc)
    except (OSError, subprocess.SubprocessError) as exc:
        return "inconclusive", (), f"joint test leg did not complete: {type(exc).__name__}: {exc}"


def _pytest_in(root: Path, dest: Path, slug: str, seeds: list) -> subprocess.CompletedProcess:
    import shutil

    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
    from coordinator_core.testing import scoped_pytest

    holder, basetemp, tmp = scoped_pytest.per_run_dirs(root, slug)
    try:
        return cov._run_pytest_retrying(cov._pytest_argv(root, dest, basetemp, seeds), dest, cov._pytest_env(tmp, dest, seeds, root=root))
    finally:
        shutil.rmtree(holder, ignore_errors=True)


def run_leg(root: Path, run_id: str, union: list, seeds: list, ids: Optional[list] = None) -> tuple:
    """``(verdict, detail)`` of one clean export over `union` and one pytest over `seeds`; a red whose failing
    ids all fail in a plain HEAD export is ``pre_existing``. `run_id` is the joint label (``A+B``); the member
    run ids `ids` (default: the label split on ``+``) are the only record keys the export credits. Never raises:
    a setup failure is ``inconclusive``."""
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    argv = ["pytest", *seeds]
    members = list(ids) if ids else [m for m in run_id.split("+") if m]
    label = re.sub(r"[^A-Za-z0-9_.-]", "-", run_id)
    try:
        with cov.clean_export(root, label, union, argv=argv, members=members) as dest:
            verdict, failing, tail = _judge(_pytest_in(root, dest, label, seeds))
        if verdict == "green":
            return "green", tail
        if failing:
            with cov.clean_export(root, f"{label}-base", (), argv=argv, members=members) as base:
                _, at_base, _ = _judge(_pytest_in(root, base, f"{label}-base", list(failing)))
            if set(failing) <= set(at_base):
                return "pre_existing", f"every failing test also fails at HEAD: {', '.join(failing)}"
        return "red", tail
    except cov.ExportError as exc:
        return "inconclusive", str(exc)
    except (OSError, subprocess.SubprocessError) as exc:
        return "inconclusive", f"joint test leg did not complete: {type(exc).__name__}: {exc}"


def _stage(root: Path, plan: dict, paths: list, index_file: str) -> Optional[str]:
    """Seed the private index at `index_file` from HEAD, then stage the union into it: composed blobs by
    ``update-index --index-info``, the rest by ``add``. The repo's own index is never touched.
    Returns an error text or None."""
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import write_object

    seeded = _git(root, "read-tree", "HEAD", index_file=index_file)
    if not seeded.ok:
        return f"git read-tree HEAD failed: {seeded.stderr.strip() or seeded.returncode}"
    common = resolve_git_common_dir(root)
    head = plan["head"]
    lines = []
    for path, data in sorted(plan["composed"].items()):
        entry = head.entry(path)
        mode = f"{entry[0]:o}" if entry is not None else "100644"
        lines.append(f"{mode if mode.startswith(('100', '120')) else '100644'} {write_object(common, b'blob', data)}\t{path}")
    if lines:
        done = _git(
            root, "update-index", "--add", "--index-info", stdin=("\n".join(lines) + "\n").encode("utf-8"), index_file=index_file,
        )
        if not done.ok:
            return f"git update-index failed: {done.stderr.strip() or done.returncode}"
    wanted = [p for p in paths if p not in plan["composed"] and ((root / p).exists() or head.in_head(p))]
    barred = {p for p in wanted if _is_record_path(p)} | _ignored(root, set(wanted))
    rest = [p for p in wanted if p not in barred]
    if rest:
        done = _git(root, "--literal-pathspecs", "add", "-A", "--", *rest, index_file=index_file)
        if not done.ok:
            return f"git add failed: {done.stderr.strip() or done.returncode}"
    return None


def _refresh_real_index(root: Path, plan: dict, paths: list, sha: str) -> Optional[str]:
    """Move each landed path's real-index entry to the new HEAD when it still equalled the old HEAD entry, so the
    landing does not read as a staged revert; an entry a peer staged differently is left as it is.
    Returns an error text or None."""
    head = plan["head"]
    real = _git(root, "--literal-pathspecs", "ls-files", "-s", "-z", "--", *paths)
    new = _git(root, "--literal-pathspecs", "ls-tree", "-r", "-z", sha, "--", *paths)
    if not (real.ok and new.ok):
        return f"git ls-files/ls-tree failed: {(real.stderr or new.stderr).strip()}"

    def parse(out: str, sha_at: int, stage0_at: Optional[int]) -> dict:
        got: dict = {}
        for row in out.split("\0"):
            meta, _, name = row.partition("\t")
            parts = meta.split()
            if name and len(parts) == 3 and (stage0_at is None or parts[stage0_at] == "0"):
                got[_norm(name)] = (int(parts[0], 8), parts[sha_at])
        return got

    real_now, landed = parse(real.stdout, 1, 2), parse(new.stdout, 2, None)
    lines = []
    for path in paths:
        old = head.entry(path)
        if real_now.get(path) != (tuple(old) if old is not None else None):
            continue
        fresh = landed.get(path)
        lines.append(f"{fresh[0]:o} {fresh[1]}\t{path}" if fresh is not None else f"0 {'0' * len(sha)}\t{path}")
    if not lines:
        return None
    done = _git(root, "update-index", "--add", "--remove", "--index-info", stdin=("\n".join(lines) + "\n").encode("utf-8"))
    return None if done.ok else f"git update-index failed: {done.stderr.strip() or done.returncode}"


def _ctx_for(root: Path, ids: list) -> tuple:
    """``(ctx, None)`` with ``ctx = {ids, plan, union, seeds}``, or ``(None, refusal reply)``: the compose plan,
    union and test seeds of landing `ids` together, computed before any test leg."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit import combined_landing, landing_reach

    plan, refusal = _plan(root, ids)
    if refusal is not None:
        return None, refusal
    union = sorted(plan["union"] | set(_record_dirty(root, ids)))
    plan["head"] = HeadView(root, union)
    for run_id in ids:
        problem, _missing = combined_landing.classify(root, run_id, set(union))
        if problem:
            return None, _refuse(problem, REFUSED_RUN, run_id=run_id)
    return {"ids": ids, "plan": plan, "union": union, "seeds": landing_reach.seeds_for_landing(root, union)}, None


def land_ids(worktree_root: Path, repo_root: Path, ids: list, *, leg: Optional[tuple] = None) -> dict:
    """Land the runs `ids` as one commit with a ``Joint-Land`` trailer per run and no cycle check: compose each
    path as HEAD plus the runs' own deltas, run the test leg (or take `leg`, an already-run ``(verdict, detail)``),
    stage into a private index and commit through ``combined_landing.land_combined``. A set of one run lands its
    own delta alone."""
    from coordinator_core.ops.dispatch_emit import combined_landing

    root = Path(worktree_root)
    ctx, refusal = _ctx_for(root, ids)
    if refusal is not None:
        return refusal
    plan, union, seeds = ctx["plan"], ctx["union"], ctx["seeds"]
    if leg is not None:
        verdict, detail = leg
    elif seeds:
        verdict, detail = run_leg(root, "+".join(ids), union, seeds)
    else:
        verdict, detail = "green", "no test seeds in the union"
    if verdict not in _ACCEPTED:
        kind = REFUSED_LEG_RED if verdict == "red" else REFUSED_LEG_INCONCLUSIVE
        return _refuse(f"joint test leg {verdict}: {detail}", kind, verdict=verdict, seeds=seeds)

    with tempfile.TemporaryDirectory(prefix="joint-land-") as scratch:
        index_file = os.path.join(scratch, "index")
        problem = _stage(root, plan, union, index_file)
        if problem:
            return _refuse(problem, REFUSED_INDEX)
        now = _git(root, "diff", "--cached", "--name-only", "-z", index_file=index_file)
        declared = sorted({_norm(n) for n in now.stdout.split("\0") if n}) if now.ok else []
        if not declared:
            return {"committed": False, "sha": None, "nothing_to_commit": True, "joint": ids}
        reply = combined_landing.land_combined(
            {"paths": declared, "run_ids": ids, "message": _message(ids)}, repo_root, index_file, plan["exempt"],
        )
    if not reply.get("ok"):
        return _refuse(str(reply.get("error")), REFUSED_COMMIT)
    out = {
        "committed": True, "sha": reply["sha"], "joint": ids, "landed": reply["landed"], "partial": reply["partial"],
        "paths": reply["committed"], "composed": sorted(plan["composed"]),
    }
    problem = _refresh_real_index(root, plan, declared, reply["sha"])
    if problem:
        out["advisory"] = [f"real index not refreshed after the landing: {problem}"]
    if verdict != "green":
        out["advisory"] = [*out.get("advisory", []), f"joint test leg {verdict}: {detail}"]
    if reply["partial"]:
        out["error"] = "joint landing left a run partial: " + ", ".join(p["run_id"] for p in reply["partial"])
        out["incomplete_reasons"] = [f"{p['run_id']}: {', '.join(p['missing'][:5])}" for p in reply["partial"]]
    return out


def _message(ids: list) -> str:
    head = f"joint land: {' + '.join(ids)}"
    return head + "\n\n" + "\n".join(f"{JOINT_TRAILER}: {run_id}" for run_id in ids)


def prepare(root: Path, raw_ids: object) -> tuple:
    """``(ctx, None)`` with ``ctx = {ids, plan, union, seeds}``, or ``(None, refusal reply)``: the ids, compose plan,
    union and test seeds of a joint landing, computed before its test leg."""
    from coordinator_core.authoring_leaks import HeadView
    from coordinator_core.ops.dispatch_emit import combined_landing, co_tenant_cycle, landing_reach

    ids = _ids(raw_ids)
    if ids is None:
        return None, _refuse(f"params.joint needs at least {MIN_RUNS} distinct safe run ids", REFUSED_IDS)
    if not confirm_cycle(root, ids):
        return None, _refuse(
            f"{', '.join(ids)} do not form one co-tenant need cycle; nothing landed",
            REFUSED_NOT_CYCLE, joint=ids, cause=co_tenant_cycle.CAUSE_CYCLE,
        )
    plan, refusal = _plan(root, ids)
    if refusal is not None:
        return None, refusal
    union = sorted(plan["union"] | set(_record_dirty(root, ids)))
    plan["head"] = HeadView(root, union)
    for run_id in ids:
        problem, _missing = combined_landing.classify(root, run_id, set(union))
        if problem:
            return None, _refuse(problem, REFUSED_RUN, run_id=run_id)
    return {"ids": ids, "plan": plan, "union": union, "seeds": landing_reach.seeds_for_landing(root, union)}, None


def current_leg_key(root: Path, ids: list) -> tuple:
    """``(key, None)`` with the joint test leg's content key of the cycle `ids` at the current HEAD, or
    ``(None, refusal reply)`` when ``prepare`` refuses; the key is computed whether or not the union has seeds."""
    from coordinator_core.git import git_state
    from coordinator_core.ops.dispatch_emit import joint_leg_verdict

    ctx, refusal = prepare(root, ids)
    if refusal is not None:
        return None, refusal
    key = joint_leg_verdict.leg_key(
        git_state.head_sha(root), ctx["ids"], ctx["union"], ctx["plan"]["composed"], root, ctx["seeds"],
    )
    return key, None


def _receipt_reply(receipt: dict, ids: list) -> dict:
    """The ``land_run`` reply for a joint-land receipt: ``status`` is ``joint-land-started``, ``joint-land-running``,
    ``landed`` or ``refused``; ``receipt`` is the receipt file's path."""
    from coordinator_core.ops.dispatch_emit import co_tenant_cycle, joint_land_receipt as jlr

    status = receipt.get("status")
    base = {"joint": ids, "receipt": receipt.get("receipt")}
    if status == jlr.LANDED:
        reply = {**base, "status": "landed", "committed": bool(receipt.get("sha")), "sha": receipt.get("sha")}
        for key in ("landed", "partial", "paths", "composed", "advisory", "error", "incomplete_reasons", "nothing_to_commit"):
            if receipt.get(key):
                reply[key] = receipt[key]
        return reply
    if status == jlr.REFUSED:
        reason = str(receipt.get("reason") or "joint land refused")
        return {
            **base, "status": "refused", "committed": False, "sha": None, "error": reason,
            "refused": receipt.get("refused") or REFUSED_LAND_WORKER,
        }
    name = "joint-land-running" if status == jlr.RUNNING else "joint-land-started"
    return {**base, "status": name, "committed": False, "remedy": co_tenant_cycle.joint_remedy(ids)}


def land(worktree_root: Path, repo_root: Path, params: dict) -> dict:
    """Mode entry ``land_run`` imports: reply at once for the cycle named by ``params["joint"]``. Refuses typed on
    unsafe ids or a set that is not one cycle; otherwise returns the landing's receipt through
    ``joint_land_receipt.start``, which spawns one detached worker (``joint_land_background``) running ``land_now``
    when none is running or done. A repeat call reads the receipt; a refused receipt is retried once the cycle's
    leg key has changed."""
    from coordinator_core.ops.dispatch_emit import joint_land_receipt as jlr

    root = Path(worktree_root)
    ids = _ids(params.get("joint"))
    if ids is None:
        return _refuse(f"params.joint needs at least {MIN_RUNS} distinct safe run ids", REFUSED_IDS)
    if not confirm_cycle(root, ids):
        from coordinator_core.ops.dispatch_emit import co_tenant_cycle

        return _refuse(
            f"{', '.join(ids)} do not form one co-tenant need cycle; nothing landed",
            REFUSED_NOT_CYCLE, joint=ids, cause=co_tenant_cycle.CAUSE_CYCLE,
        )
    prior = jlr.read(root, ids)
    leg_key = None
    if prior is not None and prior["status"] == jlr.REFUSED:
        leg_key, refusal = current_leg_key(root, ids)
        if refusal is not None:
            return refusal
    return _receipt_reply(jlr.start(root, ids, leg_key=leg_key), ids)


def land_now(worktree_root: Path, repo_root: Path, params: dict) -> dict:
    """Land the cycle named by ``params["joint"]`` as one commit, in this process (the detached worker's body)."""
    from coordinator_core.ops.dispatch_emit import combined_landing

    root = Path(worktree_root)
    ctx, refusal = prepare(root, params.get("joint"))
    if refusal is not None:
        return refusal
    ids, plan, union, seeds = ctx["ids"], ctx["plan"], ctx["union"], ctx["seeds"]
    exempt = plan["exempt"]
    leg_key = None
    if seeds:
        from coordinator_core.git import git_state
        from coordinator_core.ops.dispatch_emit import co_tenant_cycle, joint_leg_verdict

        leg_key = joint_leg_verdict.leg_key(git_state.head_sha(root), ids, union, plan["composed"], root, seeds)
        rec = joint_leg_verdict.read_fresh(root, ids, leg_key)
        if rec is None:
            if not joint_leg_verdict.launch(root, ids, leg_key):
                return _refuse("joint test leg launch failed", REFUSED_LEG_INCONCLUSIVE, seeds=seeds)
            return {
                "committed": False, "awaiting": "joint-test-leg", "joint": ids, "key": leg_key,
                "remedy": co_tenant_cycle.joint_remedy(ids),
            }
        verdict, detail = rec["verdict"], str(rec.get("detail", ""))
        if verdict not in ("green", "pre_existing", "red", joint_leg_verdict.INDETERMINATE):
            joint_leg_verdict.clear(root, ids)
    else:
        verdict, detail = "green", "no test seeds in the union"
    if verdict not in _ACCEPTED:
        kind = REFUSED_LEG_RED if verdict == "red" else REFUSED_LEG_INCONCLUSIVE
        return _refuse(f"joint test leg {verdict}: {detail}", kind, verdict=verdict, seeds=seeds)

    with tempfile.TemporaryDirectory(prefix="joint-land-") as scratch:
        index_file = os.path.join(scratch, "index")
        problem = _stage(root, plan, union, index_file)
        if problem:
            return _refuse(problem, REFUSED_INDEX)
        now = _git(root, "diff", "--cached", "--name-only", "-z", index_file=index_file)
        declared = sorted({_norm(n) for n in now.stdout.split("\0") if n}) if now.ok else []
        if not declared:
            return {"committed": False, "sha": None, "nothing_to_commit": True, "joint": ids}
        reply = combined_landing.land_combined(
            {"paths": declared, "run_ids": ids, "message": _message(ids)}, repo_root, index_file, exempt,
        )
    if not reply.get("ok"):
        return _refuse(str(reply.get("error")), REFUSED_COMMIT)
    out = {
        "committed": True, "sha": reply["sha"], "joint": ids, "landed": reply["landed"], "partial": reply["partial"],
        "paths": reply["committed"], "composed": sorted(plan["composed"]),
    }
    if leg_key:
        out["leg_key"] = leg_key
    problem = _refresh_real_index(root, plan, declared, reply["sha"])
    if problem:
        out["advisory"] = [f"real index not refreshed after the landing: {problem}"]
    if verdict != "green":
        out["advisory"] = [*out.get("advisory", []), f"joint test leg {verdict}: {detail}"]
    if reply["partial"]:
        out["error"] = "joint landing left a run partial: " + ", ".join(p["run_id"] for p in reply["partial"])
        out["incomplete_reasons"] = [f"{p['run_id']}: {', '.join(p['missing'][:5])}" for p in reply["partial"]]
    return out
