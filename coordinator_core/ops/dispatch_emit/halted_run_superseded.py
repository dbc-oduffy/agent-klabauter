"""``dispatch.close_halted_run_superseded``: closes a halted run whose withheld paths later work overwrote.

Params: ``run_id`` (string, required: the halted or resumed run). A halted or resumed run that withholds no path closes without
classification when ``superseded_by`` (full commit sha or run id) names its successor: empty evidence and
dispositions, no git spawn. Fail-closed otherwise: the op writes only when the marker
is ``halted`` or ``resumed`` (not landed, closed, superseded or with a live successor) and withholds at least one path; the run-stage record is
``halted`` (or ``staged`` with no live or claimed token: a staged-but-dead run, its marker already ``halted``/``resumed``) with a parseable ``last_activity_at`` that resolves to a commit (the halt anchor); every
withheld path classifies as exactly one of: ``landed`` (HEAD blob equals the kept blob), ``superseded`` (a commit in
``<halt_anchor>..HEAD`` touched it and a HEAD blob exists that differs from the kept blob) or ``scratch-abandoned``
(under ``scratch/``, untouched since the halt, absent from both the anchor tree and HEAD), ``lost`` (the kept blob
is absent from the object store: recorded with a reason, no superseding commit needed, and a run with a lost path
closes even with no superseded path) or ``unkept`` (the kept file has no entry for the path while another withheld
path has one: recorded with a reason, same closing weight as ``lost``). Any path that classifies
as none refuses naming every such path; so does a run with no superseded path (all landed, or landed plus scratch:
``dispatch.record_halted_run_landed`` records those). Any gap leaves marker and index unchanged.
On success the marker is rewritten ``status: superseded`` with ``superseded_evidence: {path: sha}``
(superseded paths only: the newest post-halt commit touching the path) and ``path_dispositions`` (every path),
and the run leaves the halt-withheld index. When it was the last open run of its sizing, each live parent ask of that
sizing ends: live token dropped, ``live_run_writes`` row removed, run-stage stamped ``halted`` (no extra spawn; a child
still halted, resumed or token-held leaves the parent untouched). It never marks a run landed. Three git spawns: ``rev-list`` (anchor),
``log --name-only``, ``cat-file --batch-check`` (HEAD, kept and anchor blobs in one batch).
Legacy route (anchored at the commit that first added halted.json when one exists, else the halt anchor): taken ONLY when the halt has neither a kept file nor a withheld-prints file (written before both); a
present but unreadable, malformed or blob-less one refuses fail-closed. A withheld path whose newest post-halt touch
is a deletion refuses, evidence sha or not. It takes ``evidence_shas`` (list of full shas,
required): each must be an ancestor of HEAD and touch a withheld path in ``<halt_anchor>..HEAD``, none may have
deleted a withheld path, and between them they cover every withheld path; ``superseded_evidence`` records
``{path: evidence sha}`` for the touched paths; an untouched ``scratch/`` path needs no evidence sha and costs one
extra ``cat-file --batch-check`` spawn (anchor and HEAD absence); there is no landed class. ``memo_id`` (optional string) is echoed in the legacy reply only. A halt with a kept
file keeps the gate above and ignores ``evidence_shas``.
With no run-stage record the anchor is the newest commit touching the run's ``halted.json`` (one extra ``log`` spawn).
Trap: the anchor is the halt, never ``run_base_sha``; base..HEAD would count the run's own pre-halt commits.
Every ok close (kept, legacy and refused-at-stage) then lands one scoped closure commit of the run's record files with
``Checkpoint-Run-Closed:`` trailers (``halted_run_close_commit.commit_close_records``): ``add`` and ``commit`` spawns beyond the counts
above, none on a refusal; a refused commit never fails the close.
Reply: ``{ok, run_id, evidence, dispositions, recorded, records_commit?, records_commit_error?}`` (legacy adds ``legacy: true`` and ``memo_id``) or ``{ok: false, error}``.
"""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root

OP_NAME = "dispatch.close_halted_run_superseded"

_SHA40 = re.compile(r"[0-9a-f]{40}")


def _prints_plan(record: Path, withheld) -> Optional[tuple]:
    """``(paths, kept)`` from ``withheld-prints.json`` when ``kept.json`` records no blob for any withheld path.

    Trap: a halt whose chunks returned no paths still prints each withheld path's halt-time blob, so
    without this the close refuses a run whose content is fully recorded (d0fe80 bf64ab, 2026-11-21)."""
    import json

    from coordinator_core.ops.dispatch_emit.write_baseline import WITHHELD_PRINTS_FILE

    try:
        prints = json.loads((record / WITHHELD_PRINTS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(prints, dict):
        return None
    kept = {p: b for p, b in prints.items() if p in withheld and isinstance(b, str) and b}
    return (sorted(kept), kept) if kept else None


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


def _halt_anchor(root: Path, run_id: str, unanchored_ok: bool = False) -> tuple:
    """``(anchor_sha, None)`` or ``(None, reason)``: the last commit at or before the halt stamp. With
    ``unanchored_ok`` a run-stage record that is neither halted nor staged anchors on the commit of its halt record."""
    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.dispatch_emit.halted_hunk_attribution import _iso_epoch

    stage = ask_contract.read_run_stage(root, run_id)
    if not stage or (unanchored_ok and stage.get("stage") not in ("halted", "staged")):
        from coordinator_core.ops.dispatch_emit import halted_run

        rel = (ask_contract.record_dir(root, run_id) / halted_run.HALTED_FILE).relative_to(root).as_posix()
        proc = run_git(["log", "-1", "--format=%H", "--", rel], cwd=str(root))
        sha = proc.stdout.strip() if proc.returncode == 0 else ""
        if _SHA40.fullmatch(sha):
            return sha, None
        return None, f"{run_id} has no run-stage record and no commit of its halt record; the halt is unanchored"
    if stage.get("stage") == "staged":
        from coordinator_core.ops.dispatch_emit import run_token

        if run_token.is_live(root, run_id) or run_token._read_rec(root, run_id, claimed=True) is not None:
            return None, f"{run_id} is staged with a live or claimed token; the halt is unanchored"
    elif stage.get("stage") != "halted":
        return None, f"{run_id} has no halted run-stage record; the halt is unanchored"
    epoch = _iso_epoch(stage.get("last_activity_at"))
    if epoch is None:
        return None, f"{run_id} run-stage record has no parseable last_activity_at; the halt is unanchored"
    proc = run_git(["rev-list", "-1", f"--before={int(epoch)}", "HEAD"], cwd=str(root))
    sha = proc.stdout.strip() if proc.returncode == 0 else ""
    if not _SHA40.fullmatch(sha):
        return None, f"no commit at or before the halt of {run_id} resolves; the halt is unanchored"
    return sha, None


def _newest_touch(root: Path, base: str, paths: list) -> Optional[dict]:
    """``{path: [(sha, status), ...]}`` for the paths touched in ``base..HEAD``, newest first (status ``D`` is a
    deletion); None when git fails. One ``log`` spawn."""
    from coordinator_core.git.run import run_git

    proc = run_git(
        ["-c", "core.quotepath=off", "log", "--name-status", "--no-renames", "--format=%H", f"{base}..HEAD", "--", *paths],
        cwd=str(root),
    )
    if proc.returncode != 0:
        return None
    wanted, found, current = set(paths), {}, None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if _SHA40.fullmatch(line):
            current = line
            continue
        status, _, path = line.partition("\t")
        if current and path in wanted:
            found.setdefault(path, []).append((current, status[:1]))
    return found


def _dirty_paths(root: Path, paths: list) -> Optional[list]:
    """The subset of ``paths`` with working-tree or index changes, sorted; None when git fails. One ``status`` spawn."""
    from coordinator_core.git.run import run_git

    proc = run_git(["-c", "core.quotepath=off", "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *paths], cwd=str(root), binary=True)
    if proc.returncode != 0:
        return None
    wanted, dirty = set(paths), set()
    entries = proc.stdout_bytes.decode("utf-8", "replace").split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if len(e) < 4:
            continue
        if e[0] in "RC":
            i += 1
        if e[3:] in wanted:
            dirty.add(e[3:])
    return sorted(dirty)


def _blob_ids(root: Path, specs: list) -> Optional[list]:
    """The object id per spec (None when missing), one ``cat-file --batch-check``; None when git fails."""
    from coordinator_core.git.run import run_git

    proc = run_git(["cat-file", "--batch-check"], cwd=str(root), input="".join(s + "\n" for s in specs).encode())
    if proc.returncode != 0:
        return None
    lines = proc.stdout_bytes.decode("utf-8", "replace").splitlines()
    if len(lines) != len(specs):
        return None
    out = []
    for line in lines:
        parts = line.rsplit(" ", 2)
        out.append(parts[0] if len(parts) == 3 and parts[1] == "blob" else None)
    return out


_LOST_REASON = "kept blob absent from the object store; no content left to protect"
DISPOSITION_UNKEPT = "unkept"
_UNKEPT_REASON = "no kept entry recorded for the path; no kept content left to protect"
DISPOSITION_RECORD = "record"
_RECORD_REASON = "the run's own record (its sizing or run-record file), not product work"
DISPOSITION_DELETED_LATER = "deleted_later"


def _own_record_paths(root: Path, record: Path, marker: dict, paths: list) -> frozenset:
    """The withheld *paths* that are the run's own record: the marker's ``sizing_rel`` or a path under the run's
    record directory. Compared by normalized posix spelling; a path with ``..`` or a backslash never matches."""
    own = set()
    sizing = marker.get("sizing_rel")
    if isinstance(sizing, str) and sizing:
        own.add(sizing)
    try:
        prefix = record.relative_to(root).as_posix().rstrip("/") + "/"
    except ValueError:
        prefix = None
    return frozenset(
        p for p in paths
        if "\\" not in p and posixpath.normpath(p) == p and (p in own or (prefix is not None and p.startswith(prefix)))
    )
_SCRATCH_PREFIX = "scratch/"
_SCRATCH_REASON = "under scratch/, never tracked at halt or HEAD"


def _is_scratch_path(p: str) -> bool:
    """Under ``scratch/`` by its normalized spelling: ``scratch/../src/x`` names a path outside scratch/, and git
    does not resolve ``..`` in a ``<rev>:<path>`` spec, so it would read as absent everywhere."""
    return p.startswith(_SCRATCH_PREFIX) and "\\" not in p and posixpath.normpath(p) == p


def _non_canonical_scratch(raw: dict) -> list:
    """Marker-spelled withheld paths that name ``scratch/`` yet are not canonical (``scratch//x``, ``scratch/./x``).
    Trap: the withheld index normalizes them, so the index read alone would close them as scratch-abandoned."""
    return sorted(p for p in raw if not _is_scratch_path(p) and posixpath.normpath(p.replace("\\", "/")).startswith(_SCRATCH_PREFIX))


def _classify_paths(
    paths: list, touched: dict, head: dict, keep: dict, base: dict, anchor: str, unkept: frozenset = frozenset(), deleted_later: bool = False,
    records: frozenset = frozenset(),
) -> tuple:
    """``(dispositions, unclassified)``: ``{path: {disposition, blob|sha|reason}}`` for the classified paths and
    ``["path (reason)", ...]`` for the rest. ``head``/``base`` map a path to its blob id at HEAD / the halt anchor
    (None when absent); a path missing from ``head`` was not read (legacy touched path: never landed or scratch).
    ``keep`` maps a path to its withheld blob (empty on the legacy route, which has no landed class); ``unkept``
    names the paths the kept file has no entry for (``unkept`` class, never ``lost``: no blob was ever recorded)."""
    from coordinator_core.ops.dispatch_emit import halted_run

    done, bad = {}, []
    for p in paths:
        h, k = head.get(p), keep.get(p)
        if p in unkept:
            done[p] = {"disposition": DISPOSITION_UNKEPT, "reason": _UNKEPT_REASON}
        elif h is not None and h == k:
            done[p] = {"disposition": halted_run.DISPOSITION_LANDED, "blob": h}
        elif keep and k is None:
            done[p] = {"disposition": halted_run.DISPOSITION_LOST, "reason": _LOST_REASON}
        elif p in touched:
            if p in head and h is None:
                deleter = touched[p][0]
                if deleted_later and deleter[1] == "D":
                    done[p] = {"disposition": DISPOSITION_DELETED_LATER, "sha": deleter[0]}
                else:
                    bad.append(f"{p} (absent at HEAD; deletion by {deleter[0][:12]} is not verified as supersession)")
            else:
                done[p] = {"disposition": halted_run.DISPOSITION_SUPERSEDED, "sha": touched[p][0][0]}
        elif _is_scratch_path(p) and p in head and h is None and base.get(p) is None:
            done[p] = {"disposition": halted_run.DISPOSITION_SCRATCH, "reason": _SCRATCH_REASON}
        elif p in records:
            done[p] = {"disposition": DISPOSITION_RECORD, "reason": _RECORD_REASON}
        else:
            bad.append(f"{p} (no commit after the halt ({anchor[:12]}) touched it, and it is neither landed nor untracked scratch)")
    return done, bad


def _land_closure(root: Path, record: Path, run_id: str, reply: dict, op_name: str, word: str) -> dict:
    """*reply* merged with the closure commit's ``records_commit`` or ``records_commit_error``; a failed commit never fails the close."""
    from coordinator_core.ops.dispatch_emit.halted_run_close_commit import commit_close_records

    reply.update(commit_close_records(root, run_id, record, f"{op_name}: {run_id} closed {word}"))
    return reply


def _refuse_unclassified(bad: list) -> dict:
    return _refuse(f"cannot classify {len(bad)} withheld path(s), the run is not closed: " + "; ".join(sorted(bad)))


def _refuse_without_supersession(done: dict) -> Optional[dict]:
    """None when some path is superseded or lost; else the refusal (a superseded close claims a later commit replaced work)."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if any(d["disposition"] in (halted_run.DISPOSITION_SUPERSEDED, halted_run.DISPOSITION_LOST, DISPOSITION_UNKEPT, DISPOSITION_DELETED_LATER) for d in done.values()):
        return None
    if done and all(d["disposition"] == DISPOSITION_RECORD for d in done.values()):
        return None
    scratch = sorted(p for p, d in done.items() if d["disposition"] == halted_run.DISPOSITION_SCRATCH)
    if not scratch:
        landed = sorted(done)
        return _refuse(
            f"HEAD's blob of {landed[0]} equals the withheld blob; the run's work landed, record it landed with dispatch.record_halted_run_landed"
        )
    return _refuse(
        f"no withheld path was superseded; scratch-only {', '.join(scratch)} is not closable as superseded: "
        "record the landed rest with dispatch.record_halted_run_landed"
    )


def _evidence_shas(params: dict) -> tuple:
    """``(sorted unique 40-hex shas, None)`` or ``(None, reason)`` from ``params["evidence_shas"]``."""
    raw = params.get("evidence_shas")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        return None, "a legacy halt record (no kept blobs) needs evidence_shas: the commits that shipped the withheld paths"
    shas = []
    for item in raw:
        if not isinstance(item, str) or not _SHA40.fullmatch(item.strip().lower()):
            return None, f"evidence_shas entry {item!r} is not a full 40-hex commit sha"
        shas.append(item.strip().lower())
    return sorted(set(shas)), None


def _all_ancestors_of_head(root: Path, shas: list) -> Optional[str]:
    """None when every sha is a commit reachable from HEAD, else the reason; one ``rev-list`` spawn."""
    from coordinator_core.git.run import run_git

    proc = run_git(["rev-list", "--no-walk=unsorted", *shas, "--not", "HEAD"], cwd=str(root))
    if proc.returncode != 0:
        return "an evidence sha does not resolve to a commit; supersession cannot be verified"
    stray = proc.stdout.split()
    if stray:
        return f"evidence sha {stray[0][:12]} is not an ancestor of HEAD"
    return None


def _first_record_anchor(root: Path, run_id: str) -> tuple:
    """``(sha, None)`` of the commit that first added the run's ``halted.json`` (the halt as first recorded), or
    ``(None, reason)`` when none is committed. A later revision of the record or run-stage stamp can postdate the shipping commits."""
    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    rel = (ask_contract.record_dir(root, run_id) / halted_run.HALTED_FILE).relative_to(root).as_posix()
    proc = run_git(["log", "--diff-filter=A", "--format=%H", "--", rel], cwd=str(root))
    shas = proc.stdout.split() if proc.returncode == 0 else []
    if shas and _SHA40.fullmatch(shas[-1]):
        return shas[-1], None
    return None, f"{run_id} has no commit that added its halt record; the halt is unanchored"


def _mark_superseded(record: Path, expected: dict, evidence: dict, dispositions: dict) -> bool:
    """``halted_run.mark_superseded`` for a halted marker; a resumed marker is rewritten the same way when it
    still equals *expected*. False and no write when the marker changed under the write."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if expected.get("status") != halted_run.STATUS_RESUMED:
        return halted_run.mark_superseded(record, expected, evidence, dispositions)
    marker = halted_run._read(record)
    if marker is None or marker != expected:
        return False
    halted_run._write(record, {
        **marker, "status": halted_run.STATUS_SUPERSEDED, halted_run.SUPERSEDED_EVIDENCE_FIELD: evidence,
        halted_run.PATH_DISPOSITIONS_FIELD: dispositions,
    })
    halted_run._live_index_drop(record)
    halted_run._record_judge(record)
    return True


def _legacy_close(root: Path, record: Path, marker: dict, run_id: str, paths: list, params: dict) -> dict:
    """Close a halt that predates kept blobs: every withheld path must be touched in ``<anchor>..HEAD`` and
    covered by a caller-named evidence commit that is an ancestor of HEAD, with HEAD's blob differing from the
    blob at the anchor. Three git spawns."""
    from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index

    records = _own_record_paths(root, record, marker, paths)
    if records and records == frozenset(paths):
        shas, why = [], None
    else:
        shas, why = _evidence_shas(params)
    if shas is None:
        return _refuse(why)
    anchor, _ = _first_record_anchor(root, run_id)
    if anchor is None:
        anchor, why = _halt_anchor(root, run_id)
        if anchor is None:
            return _refuse(why)
    why = _all_ancestors_of_head(root, shas)
    if why:
        return _refuse(why)
    touching = _newest_touch(root, anchor, paths)
    if touching is None:
        return _refuse(f"git log over {anchor[:12]}..HEAD failed; retry")
    scratchy = [p for p in paths if p not in touching and _is_scratch_path(p)]
    probed = scratchy + [p for p in paths if p in touching]
    ids = _blob_ids(root, [f"HEAD:{p}" for p in probed] + [f"{anchor}:{p}" for p in probed])
    if ids is None:
        return _refuse("git cat-file failed; retry")
    head_all = dict(zip(probed, ids))
    base_all = dict(zip(probed, ids[len(probed):]))
    head = {p: head_all[p] for p in scratchy}
    base = {p: base_all[p] for p in scratchy}
    dispositions, bad = _classify_paths(
        paths, touching, head, {}, base, anchor, records=records,
    )
    if bad:
        return _refuse_unclassified(bad)
    why = _refuse_without_supersession(dispositions)
    if why:
        return why
    given = set(shas)
    evidence = {}
    for p in paths:
        if p not in touching:
            continue
        if touching[p][0][1] == "D":
            return _refuse(f"newest touch of withheld {p} ({touching[p][0][0][:12]}) deleted it; a deletion is not verified as supersession")
        hit = next((s for s, _ in touching[p] if s in given), None)
        if hit is None:
            return _refuse(f"no evidence sha touches withheld {p}; name the commit that shipped it")
        deleted = next((s for s, st in touching[p] if s in given and st == "D"), None)
        if deleted:
            return _refuse(f"evidence sha {deleted[:12]} deleted withheld {p}; a deletion is not shipping it")
        if head_all[p] == base_all[p]:
            return _refuse(f"HEAD's blob of withheld {p} equals its blob at the halt ({anchor[:12]}); touched then reverted is not shipped")
        evidence[p] = hit
        dispositions[p]["sha"] = hit
    unused = sorted(given - {s for p in paths for s, _ in touching.get(p, ())})
    if unused:
        return _refuse(f"evidence sha {unused[0][:12]} touches no withheld path in {anchor[:12]}..HEAD")
    if not _mark_superseded(record, marker, evidence, dispositions):
        return _refuse(f"{run_id} halt marker changed under the write; retry")
    halted_withheld_index.remove_run(root, run_id)
    _end_parent_ask(root, run_id, marker.get("sizing_rel"))
    reply = {
        "ok": True, "run_id": run_id, "evidence": evidence, "dispositions": dispositions, "legacy": True,
        "recorded": (record / halted_run.HALTED_FILE).relative_to(root).as_posix(),
    }
    memo = params.get("memo_id")
    if isinstance(memo, str) and memo:
        reply["memo_id"] = memo
    return _land_closure(root, record, run_id, reply, OP_NAME, "superseded")


def _sizing_stem(root: Path, ask_id: str, token_sizing: object) -> Optional[str]:
    """Stem of the sizing an ask run is bound to: its ``run.json``, else the sizing on its live token."""
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    sizing = token_sizing
    try:
        data = json.loads((root / RECORD_DIR_ROOT / ask_id / "run.json").read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("sizing_rel"), str):
            sizing = data["sizing_rel"]
    except (OSError, ValueError):
        pass
    return posixpath.splitext(posixpath.basename(sizing.replace("\\", "/")))[0] if isinstance(sizing, str) and sizing else None


def _end_parent_ask(root: Path, run_id: str, sizing_rel: object) -> list:
    """After ``run_id`` closed, end every live parent ask of its sizing whose children are all over: drop its
    live token and ``live_run_writes`` row and stamp its run-stage ``halted``. A child is open while its marker is
    ``halted``/``resumed`` or a token record names it; a parent claimed mid terminal-commit keeps its claim.
    Returns the sorted ids of the parent asks it ended (``[]`` when none, or on an error).
    No git spawn; never raises (the close already landed)."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run, live_run_index, live_run_writes, run_token
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, stamp_run_stage_at

        if not isinstance(sizing_rel, str) or not sizing_rel:
            return []
        stem = posixpath.splitext(posixpath.basename(sizing_rel.replace("\\", "/")))[0]
        held = {r.get("run_id"): r for r in run_token.held_records(root)}
        rows = live_run_index.read(root, 150.0)
        parents = {
            rid: rec.get("sizing_rel") for rid, rec in held.items()
            if isinstance(rid, str) and rid.startswith("ask-") and rid != run_id
        }
        for rid in rows if isinstance(rows, dict) else ():
            if rid.startswith("ask-") and rid != run_id:
                parents.setdefault(rid, None)
        parents = {rid: s for rid, s in parents.items() if _sizing_stem(root, rid, s) == stem}
        if not parents:
            return []
        warp = root / RECORD_DIR_ROOT
        siblings = [n for n in (f"warp-{stem}-{s}" for s in halted_run._warp_stamps(warp, f"warp-{stem}-")) if n != run_id]
        open_children = set(halted_run._indexed_runs(root, sizing_rel) or ())
        if any(name in held or name in open_children for name in siblings) or open_children - set(parents):
            return []
        for rid in sorted(parents):
            if run_token._read_rec(root, rid, claimed=True) is None:
                run_token.discard(root, rid)
            live_run_writes.index_remove(root, rid)
            stamp_run_stage_at(warp / rid, "halted")
        return sorted(parents)
    except Exception as exc:  # noqa: BLE001
        import sys

        print(f"advisory: parent ask of {run_id} left live: {type(exc).__name__}: {exc}", file=sys.stderr)
        return []


def _refused_at_stage(root: Path, record: Path, run_id: str) -> dict:
    """The close reply for a run that refused at the nested-chain start (no ``halted.json``), else a refusal.

    Fail-closed: the run-stage record is ``minted``/``staged`` and idle past ``UNLAUNCHED_GRACE_SECONDS``, the
    stage receipt exists, no kept/withheld-prints/baton file records work, and no live run resumes it. Writes a
    ``closed`` marker and stamps the run-stage ``halted``."""
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit import ask_stage_receipt, co_tenant_owner, halted_run, halted_withheld_index, kept_work, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_BATON_FILE, read_run_stage
    from coordinator_core.ops.dispatch_emit.halted_hunk_attribution import _iso_epoch
    from coordinator_core.ops.dispatch_emit.halted_run_landed import _live_successor
    from coordinator_core.ops.dispatch_emit.write_baseline import WITHHELD_PRINTS_FILE
    from coordinator_core.warp_live import UNLAUNCHED_GRACE_SECONDS

    stage = read_run_stage(root, run_id)
    if not stage or stage.get("stage") not in ("minted", "staged") or not (record / ask_stage_receipt.RECEIPT_NAME).is_file():
        return _refuse(f"{run_id} has no halt record and no staged-then-refused run record")
    wrote = [f for f in (kept_work.KEPT_FILE, WITHHELD_PRINTS_FILE, RUN_BATON_FILE) if (record / f).exists()]
    landed = False
    if wrote:
        if run_token.is_live(root, run_id) or run_token._read_rec(root, run_id, claimed=True) is not None or not co_tenant_owner.work_landed_at_head(root, run_id):
            return _refuse(f"{run_id} has no halt record and holds {wrote[0]}; it may have written work")
        landed = True
    epoch = _iso_epoch(stage.get("last_activity_at"))
    now = datetime.now(timezone.utc)
    if epoch is None or now.timestamp() - epoch < UNLAUNCHED_GRACE_SECONDS:
        return _refuse(f"{run_id} has no halt record and was active within {UNLAUNCHED_GRACE_SECONDS // 60} minutes; it may be live")
    successor = _live_successor(root, run_id)
    if successor:
        return _refuse(f"{run_id} has a live successor {successor}; wait for it or stop it")
    at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    halted_run._write(record, {
        "status": halted_run.STATUS_CLOSED, "halted": run_id, "sizing_rel": None,
        "closed": {
            "reason": "no halt record, declared writes landed at HEAD" if landed else "refused-at-stage: no halt record, nothing written",
            "at": at,
        },
    })
    halted_run.stamp_run_stage_at(record, "halted")
    if landed:
        halted_withheld_index.remove_run(root, run_id)
    reply = {"ok": True, "run_id": run_id, "evidence": {}, "dispositions": {}, "recorded": (record / halted_run.HALTED_FILE).relative_to(root).as_posix()}
    return _land_closure(root, record, run_id, reply, OP_NAME, "superseded")


def _close_orphan_terminal_fires(root: Path, record: Path, run_id: str) -> Optional[dict]:
    """The close reply for a marker-less run whose every fire is terminal (``blocker_check.orphan_fires_terminal``)
    and which has no live successor; None when it is no such orphan. Writes a ``closed`` marker and stamps the
    run-stage ``halted``. Fail-closed: an unreadable source reads as no orphan."""
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit import blocker_check, halted_run
    from coordinator_core.ops.dispatch_emit.halted_run_landed import _live_successor

    if not blocker_check.orphan_fires_terminal(root, run_id) or _live_successor(root, run_id):
        return None
    halted_run._write(record, {
        "status": halted_run.STATUS_CLOSED, "halted": run_id, "sizing_rel": None,
        "closed": {"reason": "all-fires-terminal", "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
    })
    halted_run.stamp_run_stage_at(record, "halted")
    reply = {"ok": True, "run_id": run_id, "evidence": {}, "dispositions": {}, "recorded": (record / halted_run.HALTED_FILE).relative_to(root).as_posix()}
    return _land_closure(root, record, run_id, reply, OP_NAME, "superseded")


def _close_withholding_nothing(root: Path, record: Path, marker: dict, run_id: str, params: dict) -> dict:
    """Close a halted run that withholds no path: nothing to classify, so no classification spawn; the closure
    commit follows like every other ok close. ``superseded_by`` (the successor commit sha or run id, required) is
    recorded on the marker; evidence and dispositions are empty."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index

    by = params.get("superseded_by")
    by = by.strip() if isinstance(by, str) else ""
    if not (_SHA40.fullmatch(by) or (by and safe_id(by))):
        return _refuse(f"{run_id} withholds no paths; name its successor in superseded_by (a full commit sha or a run id)")
    if halted_run._read(record) != marker:
        return _refuse(f"{run_id} halt marker changed under the write; retry")
    halted_run._write(record, {
        **marker, "status": halted_run.STATUS_SUPERSEDED, halted_run.SUPERSEDED_EVIDENCE_FIELD: {},
        halted_run.PATH_DISPOSITIONS_FIELD: {}, "superseded_by": by,
    })
    halted_run._live_index_drop(record)
    halted_run._record_judge(record)
    halted_withheld_index.remove_run(root, run_id)
    _end_parent_ask(root, run_id, marker.get("sizing_rel"))
    return _land_closure(root, record, run_id, {
        "ok": True, "run_id": run_id, "evidence": {}, "dispositions": {}, "superseded_by": by,
        "recorded": (record / halted_run.HALTED_FILE).relative_to(root).as_posix(),
    }, OP_NAME, "superseded")


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.close_halted_run_superseded": verify supersession evidence, then close the run.

    An ok close ends the run as a blocker: the stage waiters parked behind it are woken once through
    ``halted_run_landed._release_stage_waiters`` (reply key ``stage_waiters``)."""
    reply = _close(params, repo_root)
    if isinstance(reply, dict) and reply.get("ok") and repo_root is not None:
        from coordinator_core.ops.dispatch_emit.halted_run_landed import _release_stage_waiters

        reply.update(_release_stage_waiters(main_worktree_root(Path(repo_root)), reply.get("run_id") or params["run_id"]))
    return reply


def _close(params: dict, repo_root: Optional[Path] = None) -> dict:
    """The close itself; ``_handler`` adds the stage-waiter wake."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_hold_release, halted_run, halted_withheld_index, kept_work
    from coordinator_core.ops.dispatch_emit.halted_run_landed import _live_successor
    from coordinator_core.ops.dispatch_emit.write_baseline import WITHHELD_PRINTS_FILE

    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    params = params if isinstance(params, dict) else {}
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _refuse(f"{OP_NAME} requires a safe string run_id")
    root = main_worktree_root(Path(repo_root))
    try:
        record = ask_contract.record_dir(root, run_id)
        marker = halted_run.read_strict_run(record)
        withheld = halted_run.halted_withheld_strict(record)
    except halted_run.UnreadableHaltRecord as exc:
        return _refuse(f"{exc.reason}: halt marker unreadable; {run_id} is not closed superseded")
    except ValueError as exc:
        return _refuse(str(exc))
    if marker is None:
        staged = _refused_at_stage(root, record, run_id)
        if staged.get("ok"):
            return staged
        return _close_orphan_terminal_fires(root, record, run_id) or staged
    status = marker.get("status")
    if status not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        return _refuse(f"{run_id} is {status}; only a halted or resumed run closes superseded")
    successor = _live_successor(root, run_id)
    if successor:
        return _refuse(f"{run_id} has a live successor {successor}; wait for it or stop it")
    if not withheld:
        return _close_withholding_nothing(root, record, marker, run_id, params)
    odd = _non_canonical_scratch(halted_run._withheld_of(marker))
    if odd:
        return _refuse_unclassified([f"{p} (non-normalized scratch/ spelling; record it as {posixpath.normpath(p.replace(chr(92), '/'))})" for p in odd])
    plan = halted_hold_release._kept_plan(record) or _prints_plan(record, withheld)
    if plan is None:
        if not any((record / f).exists() for f in (kept_work.KEPT_FILE, WITHHELD_PRINTS_FILE)):
            return _legacy_close(root, record, marker, run_id, sorted(withheld), params)
        return _refuse(f"{run_id} kept or withheld-prints file is present but yields no kept blob for a withheld path; supersession cannot be verified")
    kept = plan[1]
    paths = sorted(withheld)
    kept_paths = [p for p in paths if p in kept]
    unkept = frozenset(paths) - set(kept_paths)
    from coordinator_core.ops.dispatch_emit import run_token

    stage = ask_contract.read_run_stage(root, run_id)
    unanchored = bool(stage) and stage.get("stage") not in ("halted", "staged")
    if unanchored and (run_token.is_live(root, run_id) or run_token._read_rec(root, run_id, claimed=True) is not None):
        return _refuse(f"{run_id} holds a live or claimed token; wait for it or stop it")
    deleted_later = params.get("deleted_later") is True
    anchor, why = _halt_anchor(root, run_id, unanchored_ok=True)
    if anchor is None:
        return _refuse(why)
    touched = _newest_touch(root, anchor, paths)
    if touched is None:
        return _refuse(f"git log over {anchor[:12]}..HEAD failed; retry")
    n = len(paths)
    m = len(kept_paths)
    ids = _blob_ids(root, [f"HEAD:{p}" for p in paths] + [kept[p] for p in kept_paths] + [f"{anchor}:{p}" for p in paths])
    if ids is None:
        return _refuse("git cat-file failed; retry")
    dispositions, bad = _classify_paths(
        paths, touched, dict(zip(paths, ids[:n])), dict(zip(kept_paths, ids[n:n + m])), dict(zip(paths, ids[n + m:])), anchor, unkept, deleted_later,
        records=_own_record_paths(root, record, marker, paths),
    )
    if bad:
        return _refuse_unclassified(bad)
    if not unanchored:
        why = _refuse_without_supersession(dispositions)
        if why:
            return why
    if unanchored or deleted_later:
        dirty = _dirty_paths(root, paths)
        if dirty is None:
            return _refuse("git status failed; retry")
        if dirty:
            return _refuse(f"withheld path(s) dirty in the working tree, the run is not closed: {', '.join(dirty)}")
    evidence = {p: d["sha"] for p, d in dispositions.items() if d["disposition"] == halted_run.DISPOSITION_SUPERSEDED}
    if not _mark_superseded(record, marker, evidence, dispositions):
        return _refuse(f"{run_id} halt marker changed under the write; retry")
    halted_withheld_index.remove_run(root, run_id)
    _end_parent_ask(root, run_id, marker.get("sizing_rel"))
    reply = {
        "ok": True, "run_id": run_id, "evidence": evidence, "dispositions": dispositions,
        "recorded": (record / halted_run.HALTED_FILE).relative_to(root).as_posix(),
    }
    return _land_closure(root, record, run_id, reply, OP_NAME, "superseded")
