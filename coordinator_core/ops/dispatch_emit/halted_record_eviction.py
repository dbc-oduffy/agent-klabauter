"""Halted-record run-dirt and tree eviction: the live-run and review/touch-record write sources,
the run-dirt withhold, and the plan that parks every run-owned unlanded write in the record.
Imports no sibling ``halted_record_*`` module."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.ops.dispatch_emit import land_deadline, review_edits


def _live_run_ids(repo_root: Path) -> list:
    """Run ids holding a live or claimed token; a read failure names none."""
    from coordinator_core.ops.dispatch_emit import abandoned_runs

    try:
        return [r["run_id"] for r in abandoned_runs._token_records(repo_root)]
    except Exception:
        return []


def _review_written(worktree_root: Path, session_id: Optional[str], run_id: str) -> Optional[dict]:
    """Review-stage writes since the run started; None when the source cannot answer."""
    from coordinator_core.ops.dispatch_emit.terminal_commit import _run_started_at

    try:
        return review_edits.review_writes(worktree_root, session_id, _run_started_at(worktree_root, run_id))
    except Exception:
        return None


#: ``withheld`` reason for a path this run wrote that stays uncommitted and no other leg named.
RUN_DIRT_UNCOMMITTED = "run-dirt-uncommitted"


def _own_attributed(worktree_root: Path, run_id: str) -> set:
    """Paths the run's own manifest ``write_baseline`` declares; empty when unreadable."""
    from coordinator_core.ops.dispatch_emit import halted_hunk_attribution as hha

    try:
        return set(hha._baseline(worktree_root, run_id) or ())
    except Exception:  # noqa: BLE001 -- unknown attributes nothing
        return set()


def _own_measured(worktree_root: Path, run_id: str, paths: list, live_run_ids: Optional[list]) -> list:
    """``paths`` measured as dirt since the stage marker that this run can claim. Trap: with another run
    live, a measured path is claimed only on own evidence (``write_baseline`` or own-edits journal or
    write prints); otherwise a concurrent run's new file is swept into this run's ``post_checkpoint``."""
    if not paths or not any(r != run_id for r in live_run_ids or ()):
        return paths
    from coordinator_core.ops.dispatch_emit import run_write_prints

    own = _own_attributed(worktree_root, run_id)
    return [p for p in paths if p in own or run_write_prints._run_holds(worktree_root, run_id, p)]


#: Allowance for filesystem timestamp granularity when a touch file's mtime is compared with a run start.
_STAMP_SLACK_SECS = 5.0


def _write_touch_paths(raw: bytes, since: float) -> set:
    """Worktree-relative paths of every complete line in ``raw`` that ``touch_record.decode_line`` accepts
    as a non-read touch at or after ``since``, in-worktree and outside ``scratch/``. The lines parse in one
    ``json.loads`` call with the ``decode_line`` field checks inline; any line that breaks that batch (bad
    utf-8, bad json, a line that is not exactly one value) sends the whole file down the per-line decoder."""
    import json
    import re

    from coordinator_core.session import touch_record

    valid_verbs, valid_kinds = touch_record._VALID_VERBS, touch_record._VALID_KINDS
    touch, read = touch_record.VERB_TOUCH, touch_record.KIND_READ
    stamp = re.compile(rb'"ts": ?(\d+(?:\.\d+)?)[,}]').search
    kept_lines = [
        ln for ln in raw[: raw.rfind(b"\n") + 1].split(b"\n")[:-1]
        if (found_ts := stamp(ln)) is None or float(found_ts[1]) >= since
    ]
    complete = b"".join(ln + b"\n" for ln in kept_lines)
    records = None
    try:
        records = json.loads("[" + complete[:-1].replace(b"\n", b",").decode("utf-8") + "]") if complete else []
        if len(records) != complete.count(b"\n"):
            records = None
    except (UnicodeDecodeError, ValueError):
        pass
    found: set = set()
    norm, out_of_worktree = review_edits.norm, review_edits.out_of_worktree
    if records is None:
        for line in (ln for ln in complete.split(b"\n") if ln):
            try:
                event = touch_record.decode_line(line + b"\n")
            except touch_record.MalformedRecordLine:
                continue
            if event.verb == touch and event.kind != read and event.timestamp >= since:
                rel = norm(event.path)
                if not out_of_worktree(rel) and not rel.startswith("scratch/"):
                    found.add(rel)
        return found
    for rec in records:
        if type(rec) is not dict:
            continue
        try:
            int(rec["v"])
            verb = rec["verb"]
            ts = float(rec["ts"])
            sid = rec["sid"]
            agent = rec["agent"]
            path = rec["path"]
        except (KeyError, TypeError, ValueError):
            continue
        if verb != touch or not ts >= since:
            continue
        kind, digest, name = rec.get("kind"), rec.get("hash"), rec.get("name")
        if (
            (kind is not None and kind not in valid_kinds) or kind == read
            or (digest is not None and not isinstance(digest, str))
            or (name is not None and not isinstance(name, str))
            or not isinstance(sid, str) or not sid
            or (agent is not None and not isinstance(agent, str))
            or not isinstance(path, str) or not path
        ):
            continue
        if "\\" in path or path[0] in "./" or path[1:2] == ":":
            path = norm(path)
            if out_of_worktree(path):
                continue
        if not path.startswith("scratch/"):
            found.add(path)
    return found


def _run_written(
    worktree_root: Path, session_id: Optional[str], run_id: str, live_run_ids: Optional[list] = None,
) -> list:
    """Worktree-relative paths the session or any agent it dispatched wrote since the run started,
    from the engine's touch records (executors included, unlike the review-stage source). Empty
    when the source cannot answer: unknown never names a path, so a peer's dirt is never claimed.

    Trap: a touch record is keyed by session, not run, so while another run is live a touched path
    may be that run's. Then only a path in this run's own ``write_baseline`` is named; the rest stay
    in the tree (``live_run_ids`` carries the live runs; None or only this run means no contention)."""
    import os

    from coordinator_core.ops.dispatch_emit.terminal_commit import _run_started_at
    from coordinator_core.session import core, touch_record

    try:
        since = _run_started_at(worktree_root, run_id)
        hub = core.sessions_dir(str(worktree_root))
        if not session_id or since is None or not hub:
            return []
        session_dir = os.path.join(hub, session_id)
        sinks = [session_dir]
        try:
            ledger = Path(session_dir, "dispatched-agents.txt").read_text(encoding="utf-8")
        except FileNotFoundError:
            ledger = ""
        for row in ledger.splitlines():
            fields = row.split("\t")
            agent_dir = os.path.join(hub, ".agents", fields[0]) if fields[0] else None
            if agent_dir and len(fields) >= 3 and touch_record.agent_owner_sid(agent_dir)[0] == session_id:
                sinks.append(agent_dir)
        found: set = set()
        for sink in dict.fromkeys(sinks):
            for member in touch_record.discover_family(touch_record.sink_path(sink)):
                try:
                    # a line is stamped before it is appended: a file last written before the run holds none of it
                    if member.stat().st_mtime < since - _STAMP_SLACK_SECS:
                        continue
                    raw = member.read_bytes()
                except FileNotFoundError:
                    continue
                found |= _write_touch_paths(raw, since)
        if any(r != run_id for r in live_run_ids or ()):
            found &= _own_attributed(worktree_root, run_id)
        return sorted(found)
    except Exception:  # noqa: BLE001 -- an unreadable source names no path
        return []


def _withhold_run_dirt(withheld: dict, written: list, changed: set, landed: set) -> None:
    """Add to ``withheld`` each path in ``written`` that is still changed against HEAD, not landed
    by this commit and not already named; never a path the run did not write."""
    for p in written:
        if p in changed and p not in landed and p not in withheld:
            withheld[p] = RUN_DIRT_UNCOMMITTED


#: ``withheld`` reason prefix for a staged test that imports or reads a path the halt commit withholds.
WITHHELD_WITH_PRODUCT = "withheld-with-product"


def _reached_withheld(
    root: Path, rel: str, held: set, texts: Optional[dict] = None, deps: Optional[dict] = None
) -> Optional[str]:
    """The first withheld path the test `rel` imports (directly or through repo-local modules, up to
    ``HELPER_IMPORT_HOPS`` hops) or names by path in its text; None when it reaches none. A test that cannot be analysed is refused (fails closed):
    the reason names the test itself. A test absent from the tree reaches nothing. `texts` and `deps` hold
    each file's text and imports across the tests of one commit; a failed read is not held."""
    from coordinator_core.ops.dispatch_emit import own_hunk_candidate as ohc

    texts = {} if texts is None else texts
    deps = {} if deps is None else deps
    try:
        frontier, seen = [rel], {rel}
        for _ in range(ohc.HELPER_IMPORT_HOPS + 1):
            nxt: list = []
            for cur in frontier:
                if cur not in texts:
                    texts[cur] = (root / cur).read_text(encoding="utf-8", errors="replace")
                if cur not in deps:
                    deps[cur] = ohc._imported_files(root, cur, texts[cur])
                for dep in deps[cur]:
                    if dep in held:
                        return dep
                    if dep not in seen:
                        seen.add(dep)
                        nxt.append(dep)
            frontier = nxt
        return ohc._named_tests(root, [rel], held, texts).get(rel)
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001 -- a test that cannot be analysed is not landed beside a withheld product
        return f"{rel} (unanalysable)"


def withhold_tests_of_withheld_product(root: Path, paths: list, withheld: dict) -> None:
    """Move from ``paths`` (in place) into ``withheld`` each staged test module whose repo-local import
    closure or path text reaches a path already in ``withheld``, reason ``withheld-with-product: <path>``:
    a halt commit never lands a test without the product it needs. A test reaching nothing withheld stays."""
    from coordinator_core.ops.dispatch_emit.halt_landed_closure import is_test_module
    from coordinator_core.ops.dispatch_emit.own_hunk_candidate import _norm

    held = {_norm(p) for p in withheld}
    if not held:
        return
    texts: dict = {}
    deps: dict = {}
    for p in list(paths):
        rel = _norm(p)
        if rel in held or not rel.endswith(".py") or not is_test_module(root, rel):
            continue
        product = _reached_withheld(root, rel, held, texts, deps)
        if product is not None:
            withheld[p] = f"{WITHHELD_WITH_PRODUCT}: {product}"
            paths.remove(p)


#: Halt kind of a verify that ran zero tests (`clean_overlay_verify.ZERO_RUN_TEST_INFRA`); never evicts.
TEST_INFRA_HALT = "test_infra_failure"

#: ``withheld`` reason for any other run-owned unlanded path whose bytes were moved into the halted record.
EVICTED_PARKED = "evicted-parked"

#: Withheld reasons that mark a path as not this run's: never judged for eviction, never reset.
_NOT_RUN_OWNED = frozenset({"peer-held", "peer-claim-indeterminate", "sibling-claimed", "foreign-halted-withheld"})


class TreeEviction:
    """A planned parking of run-owned bytes. ``plan`` mutates nothing on disk; ``apply`` copies each
    path's tree bytes into the record and never writes or unlinks a worktree file. Run ``apply`` after
    ``_record_kept``, which fingerprints the run's bytes."""

    def __init__(
        self, root: Path, record_dir_rel: str, evicted_paths: Iterable[str], origin: dict,
        withheld: Optional[dict] = None, unimportable: Optional[Iterable[str]] = None,
    ) -> None:
        self.root, self.record_dir_rel = root, record_dir_rel
        self.evicted_paths = sorted(evicted_paths)
        self.origin = origin
        self.withheld = withheld
        self._unimportable = set(unimportable or ())
        self.record_paths: list = []
        self.paths: Optional[list] = None

    @property
    def evicted(self) -> list:
        return list(self.evicted_paths)

    @property
    def unimportable(self) -> list:
        """Evicted paths the halt import check judged broken: a reply diagnostic only (the withheld
        reason stays ``EVICTED_PARKED``), read by ``land_run_halt`` and ``halted_record_commit``."""
        return sorted(p for p in self.evicted if p in self._unimportable)

    def kept_view(self, withheld: dict) -> dict:
        """``withheld`` with each evicted path back at its pre-eviction reason, so a kept chunk stays kept."""
        return {**withheld, **self.origin}

    def apply(self) -> None:
        from coordinator_core.ops.dispatch_emit import halt_tree_evict

        halt_tree_evict.evict(self.root, self.root / self.record_dir_rel, self.evicted_paths)
        if self.paths is not None:
            for rel in self.record_paths:
                if not (self.root / rel).exists() and rel in self.paths:
                    self.paths.remove(rel)


def record_touched_blobs(
    root: Path, record_dir_rel: str, run_written: list, paths: list, dirty: Optional[list] = None,
) -> list:
    """Write ``<record_dir>/touched-blobs.json`` (``{path: {base, run}}``) for every path in
    ``run_written`` and append its repo-relative path to ``paths``. ``base`` is the manifest
    ``write_baseline`` blob, else the HEAD blob from one ``HeadView`` over the whole set; ``run`` is the
    worktree bytes' blob (None when deleted). Returns the ``dirty`` paths no run manifest declares
    (``stranded_sibling.ownerless``). Never raises: an unwritable record names no claim."""
    try:
        from coordinator_core.authoring_leaks import HeadView
        from coordinator_core.ops.dispatch_emit import kept_work, stranded_sibling
        from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_baseline

        record_dir = root / record_dir_rel
        owned = sorted({p for p in run_written if not p.startswith(record_dir_rel + "/")})
        ownerless = stranded_sibling.ownerless(root, [p for p in (dirty or ()) if not p.startswith(record_dir_rel + "/")])
        if not record_dir.is_dir() or not owned:
            return ownerless
        baseline = _manifest_baseline(record_dir) or {}
        head = HeadView(root, [p for p in owned if p not in baseline])
        touched = {}
        for p in owned:
            if p in baseline:
                base = baseline[p]
            else:
                entry = head.entry(p)
                base = entry[1] if entry else None
            touched[p] = {"base": base, "run": kept_work.fingerprint(root, p)}
        out = stranded_sibling.write(record_dir, touched)
        rel = f"{record_dir_rel}/{stranded_sibling.TOUCHED_FILE}"
        if out is not None and rel not in paths:
            paths.append(rel)
        return ownerless
    except Exception:  # noqa: BLE001 -- the record is advisory; a halt never fails on it
        return []


def _on_baseline(root: Path, record_dir: Path, paths: list) -> list:
    """``paths`` minus each whose manifest ``write_baseline`` blob is not HEAD's blob now: a later
    commit or peer moved it past the run's baseline, so the bytes are not provably the run's change.
    A path outside the baseline, or no readable baseline, is kept."""
    if not paths:
        return paths
    try:
        from coordinator_core.ops.dispatch_emit.halt_tree_evict import _current_heads
        from coordinator_core.ops.dispatch_emit.halted_record_request import _manifest_baseline

        baseline = _manifest_baseline(record_dir)
        if not baseline:
            return paths
        heads = _current_heads(root, [p for p in paths if p in baseline])
    except Exception:  # noqa: BLE001 -- an unreadable baseline fences nothing
        return paths
    return [p for p in paths if p not in baseline or baseline[p] == heads.get(p)]


def landable_blobs(tested: dict, withheld: dict) -> dict:
    """``{path: blob}`` the run may land: every tested path at its tested blob. A withheld blob that differs
    from the tested one is replaced by it; a tested path the withheld set lacks is added; a withheld path
    the leg never tested stays at its withheld blob."""
    return {**withheld, **tested}


def recorded_blobs(root: Path, record_dir_rel: str) -> dict:
    """``{path: blob sha}`` this run recorded as its own: its ``withheld-own-delta.json`` paths and
    ``evicted.json`` entries, overridden per path by the ``tested_blobs`` of a leg record
    ``leg_credit`` accepts when that record carries ``tests_ran_at`` (``landable_blobs``).
    A missing or unreadable record contributes nothing."""
    import json

    from coordinator_core.ops.dispatch_emit import halt_tree_evict
    from coordinator_core.ops.dispatch_emit.halt_refire import WITHHELD_OWN_DELTA_FILE
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import (
        _LEG_RECORD_NAMES,
        TESTS_RAN_AT_KEY,
        leg_credit as credited,
    )

    rdir = root / record_dir_rel

    def _doc(name: str) -> dict:
        try:
            doc = json.loads((rdir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return doc if isinstance(doc, dict) else {}

    withheld: dict = {}
    delta = _doc(WITHHELD_OWN_DELTA_FILE).get("paths")
    for p, e in (delta.items() if isinstance(delta, dict) else ()):
        if isinstance(e, dict) and isinstance(e.get("blob"), str):
            withheld[p] = e["blob"]
    for p, e in halt_tree_evict._load(rdir).items():
        withheld[p] = e["blob"]
    tested: dict = {}
    scratch = root / "scratch" / "warp" / rdir.name if rdir.parent.name == "warp" else None
    sources = [d for d in (scratch, rdir) if d is not None]
    for name in reversed(_LEG_RECORD_NAMES):
        for src in sources:
            try:
                leg = json.loads((src / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            held = leg.get("tested_blobs") if isinstance(leg, dict) and credited(leg) and leg.get(TESTS_RAN_AT_KEY) else None
            if isinstance(held, dict):
                tested.update({p: b for p, b in held.items() if isinstance(p, str) and isinstance(b, str)})
    return landable_blobs(tested, withheld)


def _live_sibling_paths(root: Path, record_dir_rel: str) -> frozenset:
    """Paths another live run declared (the verify leg's peer predicate); empty when peers cannot be read."""
    from coordinator_core.ops.dispatch_emit import review_edits

    try:
        return frozenset(review_edits.norm(p) for p in review_edits.live_sibling_declared(root, Path(record_dir_rel).name))
    except Exception:  # noqa: BLE001 -- peers unknown: paths keep their eviction
        return frozenset()


def _peer_held_paths(root: Path, record_dir_rel: str, paths: list, siblings: frozenset = frozenset()) -> frozenset:
    """The subset of `paths` another live run declared or another run's record names: its tree bytes carry that
    peer's hunks, so the run's own delta (``withheld-own-delta.json``) stands for it and it is never parked.
    One batched ownership query per landing; empty beyond the declared siblings when peers cannot be read."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    held = {p for p in paths if p in siblings}
    rest = [p for p in paths if p not in held]
    if rest:
        try:
            named = co_tenant_owner.peer_hunk_runs_many(root, rest, exclude_run_id=Path(record_dir_rel).name)
            held.update(p for p in rest if named.get(p))
        except Exception:  # noqa: BLE001 -- peers unknown: the paths keep their eviction
            pass
    return frozenset(held)


def _journaled_paths(record_dir: Path) -> frozenset:
    """Paths the run's own-edit journal (``own-edits.jsonl``, lineage included) names; empty when unreadable."""
    from coordinator_core.ops.dispatch_emit import own_edit_journal

    try:
        return frozenset(own_edit_journal.entries(record_dir))
    except Exception:  # noqa: BLE001 -- an unreadable journal names no path
        return frozenset()


def _dirty_journaled(root: Path, journaled: frozenset, changed: set) -> set:
    """Journaled paths outside ``changed`` whose live file differs from HEAD (untracked included): the
    commit's status snapshot is bounded to listed paths and never saw a path only the journal names."""
    import subprocess

    from coordinator_core.win_portability import no_console_creationflags

    rest = sorted(p for p in journaled if p not in changed and (root / p).is_file())
    if not rest:
        return set()
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain", "-z", "--untracked-files=all", "--", *rest],
            cwd=str(root), capture_output=True, text=True, check=True, timeout=60, **no_console_creationflags(),
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {e[3:] for e in out.split("\0") if len(e) > 3 and e[3:] in journaled}


def plan_tree_eviction(
    root: Path, record_dir_rel: str, run_written: list, changed: set, write_set: list,
    withheld: dict, paths: list, credited: Optional[set] = None, *, halt_kind: Optional[str] = None,
) -> Optional[TreeEviction]:
    """``_plan_tree_eviction``, then every test left in ``paths`` that reaches a withheld path is withheld
    too (``withhold_tests_of_withheld_product``): the last landing-set edit of both halt commits."""
    eviction = _plan_tree_eviction(
        root, record_dir_rel, run_written, changed, write_set, withheld, paths, credited, halt_kind=halt_kind,
    )
    land_deadline.mark("halted_record_eviction.withhold_tests")
    withhold_tests_of_withheld_product(root, paths, withheld)
    return eviction


def _plan_tree_eviction(
    root: Path, record_dir_rel: str, run_written: list, changed: set, write_set: list,
    withheld: dict, paths: list, credited: Optional[set] = None, *, halt_kind: Optional[str] = None,
) -> Optional[TreeEviction]:
    """Park every run-owned, changed, unlanded path (any extension) in the halted record; the tree keeps
    its bytes. A ``.py`` that ``halt_tree_check.broken_paths`` judges unimportable (with its write-set
    importers) is listed in ``TreeEviction.unimportable``; every parked path is named in ``withheld`` as
    ``EVICTED_PARKED``. Paths under the record dir, peer-owned paths (``_NOT_RUN_OWNED``) and paths another
    run's record names (``_peer_held``) are never parked. The record's ``evicted.json`` is appended to
    ``paths`` (in place); its blobs stay on disk, never in a commit (``withheld-blobs/`` is a raw-bytes store).
    Call after ``_withhold_run_dirt`` and before the nothing-to-commit return. None when nothing is parked,
    and always None for a ``test_infra_failure`` halt: the tests never judged the bytes (zero ran). A path
    whose bytes equal the blob the run itself recorded (``recorded_blobs``) and that is not unimportable is landed instead:
    appended to ``paths``, dropped from ``withheld``, never parked.
    ``credited`` (when given) bounds eviction to the run's declared or touch-recorded paths: a path
    found only by the tree mtime sweep is a peer's live dirt until declared, and is never recorded."""
    from coordinator_core.ops.dispatch_emit import halt_tree_check, halt_tree_evict, kept_work

    if halt_kind == TEST_INFRA_HALT or not (root / record_dir_rel).is_dir():
        return None
    landed = set(paths)
    journaled = _journaled_paths(root / record_dir_rel)
    changed = changed | _dirty_journaled(root, journaled, changed)
    own = [
        p for p in dict.fromkeys([*run_written, *sorted(journaled)])
        if p in changed and p not in landed and withheld.get(p) not in _NOT_RUN_OWNED
        and not p.startswith(record_dir_rel + "/") and (credited is None or p in credited or p in journaled)
    ]
    siblings = _live_sibling_paths(root, record_dir_rel) if own else frozenset()
    peer_held = _peer_held_paths(root, record_dir_rel, own, siblings) if own else frozenset()
    own = _on_baseline(root, root / record_dir_rel, [p for p in own if p not in peer_held])
    prints: dict = {}
    for p in own:
        try:
            prints[p] = kept_work.blob_sha((root / p).read_bytes())
        except OSError:
            continue
    if not prints:
        return None
    checked_py = [p for p in prints if p.endswith(".py")]
    broken = halt_tree_check.broken_paths(root, checked_py, write_set) if checked_py else {}
    land_deadline.mark("halted_record_eviction.recorded_blobs")
    recorded = recorded_blobs(root, record_dir_rel)
    landable = [p for p, sha in prints.items() if recorded.get(p) == sha and p not in broken]
    parked = [p for p in prints if p not in landable]
    if landable and parked:
        from coordinator_core.ops.dispatch_emit import own_hunk_candidate

        land_deadline.mark("halted_record_eviction.close_over")
        pulled = own_hunk_candidate.close_over(root, landable, parked, own_sources=list(prints))
        landable = [p for p in landable if p not in pulled]
    for p in landable:
        del prints[p]
        withheld.pop(p, None)
        paths.append(p)
    if not prints:
        return None
    origin = {p: withheld[p] for p in prints if p in withheld}
    for p in prints:
        withheld[p] = EVICTED_PARKED
    appended: list = []
    rel = f"{record_dir_rel}/{halt_tree_evict.EVICTED_FILE}"
    if rel not in paths:
        paths.append(rel)
        appended.append(rel)
    eviction = TreeEviction(root, record_dir_rel, prints, origin, withheld, unimportable=broken)
    eviction.record_paths, eviction.paths = appended, paths
    return eviction
