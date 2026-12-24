"""`dispatch.backfill_run_records`: commit ended runs' untracked run dirs and record writes in scoped batches.

Params: `repo_root` (the target tree; falls back to the caller's worktree), `max_batches` (default 1, capped at `MAX_BATCHES`),
`dry_run` (true: `would_commit: [{runs, paths}]`, nothing committed and the cursor unmoved). An unknown param is refused.
Reply: `{ok, committed: [{sha, runs, paths}], remaining, complete, unattributed}`; `remaining` counts run dirs in the whole
record root still holding owed files, less the runs this call finished and the runs a live index entry holds; `complete` is true once a whole pass since
the last commit examined every run dir and found none owing. Discovery stops taking windows after `SCAN_DEADLINE_S` once a batch
is pending; commits are never cut. A batch whose every owed path holds a peer's edits is passed over: its paths are in
`unattributed`, its runs stay in `remaining`, and `complete` stays false until they are committed.
A run is ended on a terminal record, or when no live index entry holds it, its run-dir listing is whole and its newest file
predates the oldest live run's start. Discovery is one `git ls-files` per window of run dirs; a cursor (last run id examined)
lives in the engine record dir and is only a hint. Each batch is one `ceremony.commit_v2` call over named paths from
`run_record_set`, at most `BATCH_FILES` of them; a dirty tracked record member lands only the run's own hunks.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from coordinator_core.git import call_io_scope
from coordinator_core.ipc import register_op

OP_NAME = "dispatch.backfill_run_records"
BATCH_RUNS = 10
BATCH_FILES = 500
WINDOW_RUNS = 50
MAX_WINDOWS = 20
MAX_BATCHES = 10
DEFAULT_MAX_BATCHES = 1
_PARAMS = ("repo_root", "max_batches", "dry_run")
UNATTRIBUTED_CAP = 100
CURSOR_FILE = "coordinator-backfill-run-records-cursor.json"
CURSOR_DEADLINE_MS = 2000.0
LS_FILES_TIMEOUT_S = 60.0
# Seconds of window scanning after which discovery stops, leaving the 30 s warm budget room for one commit.
SCAN_DEADLINE_S = 15.0
_ON_MAIN_REASON = "backfill of ended runs' untracked records"


def _error(message: str) -> dict:
    return {"ok": False, "error": message}


def _record_root() -> str:
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    return RECORD_DIR_ROOT


def _evidence_root() -> str:
    from coordinator_core.ops.dispatch_emit.run_artifacts import EVIDENCE_ROOT

    return EVIDENCE_ROOT


def _run_names(root: Path) -> list:
    """Sorted safe run ids with a dir under the record root or the evidence root."""
    from coordinator_core.baton_index import iter_run_evidence
    from coordinator_core.ops._path_guard import safe_id

    names: set = {r for r, path in iter_run_evidence(root) if safe_id(r) and not os.path.islink(path)}
    try:
        with os.scandir(root / _record_root()) as it:
            names.update(e.name for e in it if e.is_dir(follow_symlinks=False) and safe_id(e.name))
    except OSError:
        pass
    return sorted(names)


def _cursor_path(root: Path) -> Optional[Path]:
    from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir

    home = engine_record_dir(root)
    return None if home is None else home / CURSOR_FILE


def _read_state(root: Path) -> dict:
    """`{cursor, clean}`; a missing, stalled or malformed file restarts from the top."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import MISSING, OVERSIZE, STALLED, bounded_read

    path = _cursor_path(root)
    blank = {"cursor": "", "clean": 0}
    if path is None:
        return blank
    raw = bounded_read(path, CURSOR_DEADLINE_MS)
    if raw is MISSING or raw is STALLED or raw is OVERSIZE:
        return blank
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return blank
    if not isinstance(data, dict):
        return blank
    cursor, clean = data.get("cursor"), data.get("clean")
    return {
        "cursor": cursor if isinstance(cursor, str) else "",
        "clean": clean if isinstance(clean, int) and not isinstance(clean, bool) and clean > 0 else 0,
    }


def _write_state(root: Path, cursor: str, clean: int) -> None:
    from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_write

    path = _cursor_path(root)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        bounded_write(path, (json.dumps({"cursor": cursor, "clean": clean}) + "\n").encode("utf-8"), CURSOR_DEADLINE_MS)
    except OSError:
        return


def _live_starts(root: Path) -> dict:
    """run_id -> minted_at (None when unknown) for every indexed run."""
    from coordinator_core.ops.dispatch_emit import live_run_index

    path = live_run_index.index_path(root)
    runs = live_run_index._load(root, path) if path is not None else {}
    return {rid: (e.get("minted_at") if isinstance(e, dict) else None) for rid, e in runs.items()}


def _terminal(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit import run_terminality

    rel = f"{_record_root()}/{run_id}"
    return bool(run_terminality._handler({"run_dir": rel}, repo_root=root).get("terminal"))


def _holds_floor(root: Path, run_id: str, started: float) -> bool:
    """False for an indexed run that can no longer write: terminal, holding no claim
    (`live_run_index.run_holds_no_claim`), or started before `halted_withheld_index.stale_horizon` with no
    file touched since. Trap: one dead index entry otherwise holds every younger run's records back for good."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index, live_run_index

    if _terminal(root, run_id) or live_run_index.run_holds_no_claim(root, run_id):
        return False
    cutoff = halted_withheld_index.stale_horizon()[0] / 1_000_000_000
    if started >= cutoff:
        return True
    newest, cut = _newest_mtime(root, run_id)
    return cut or newest >= cutoff


def _floor(root: Path, starts: dict) -> float:
    """The oldest live run's start; `inf` when no indexed run with a known start still holds it (`_holds_floor`)."""
    stamps = [
        s for rid, s in starts.items()
        if isinstance(s, (int, float)) and not isinstance(s, bool) and _holds_floor(root, rid, s)
    ]
    return min(stamps) if stamps else float("inf")


def _newest_mtime(root: Path, run_id: str) -> tuple:
    """`(newest mtime, listing_was_cut)` over the run dir's files; a cut listing cannot prove the dir inactive."""
    from coordinator_core.ops.dispatch_emit.run_record_set import _run_dir_listing

    files, cut = _run_dir_listing(root, run_id)
    newest = 0.0
    for rel in files:
        try:
            newest = max(newest, os.stat(root / rel).st_mtime)
        except OSError:
            continue
    return newest, cut


def _ended(root: Path, run_id: str, starts: dict, floor: float) -> bool:
    if _terminal(root, run_id):
        return True
    if run_id in starts:
        return False
    newest, cut = _newest_mtime(root, run_id)
    return not cut and newest < floor


def _now() -> float:
    return time.monotonic()


def _window_hits(root: Path, names: list, specs: Optional[list] = None) -> set:
    """Run ids among `names` with an untracked or modified run-dir file or outcome file: one `git ls-files`.

    `specs` replaces the per-name pathspecs (the whole-tree call passes the two roots alone).
    """
    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_locate

    prefix = _record_root()
    specs = specs if specs is not None else [*(f"{prefix}/{n}" for n in names), *(outcome_locate(root, n) for n in names)]
    proc = run_git(
        ["-C", str(root), "--no-optional-locks", "ls-files", "-m", "-o", "--exclude-standard", "-z", "--", *specs],
        binary=True,
        timeout=LS_FILES_TIMEOUT_S,
    )
    if proc.returncode != 0:
        return set(names)
    hits: set = set()
    wanted = set(names)
    for raw in proc.stdout_bytes.split(b"\0"):
        rel = raw.decode("utf-8", "surrogateescape")
        parts = rel.split("/")
        depth = prefix.count("/") + 1
        if rel.startswith(prefix + "/"):
            if len(parts) > depth and parts[depth] in wanted:
                hits.add(parts[depth])
        elif len(parts) > 1 and parts[-2] in wanted and rel == outcome_locate(root, parts[-2]):
            hits.add(parts[-2])
    return hits


def _batches(sets: list) -> list:
    """Group `[(run_id, paths)]` into batches bounded by `BATCH_RUNS` runs and `BATCH_FILES` files."""
    out: list = []
    cur: list = []
    files = 0
    for run_id, paths in sets:
        if cur and (len(cur) >= BATCH_RUNS or files + len(paths) > BATCH_FILES):
            out.append(cur)
            cur, files = [], 0
        cur.append((run_id, paths))
        files += len(paths)
    if cur:
        out.append(cur)
    return out


def _units(run_id: str, paths: list) -> list:
    """One run's paths cut into units of at most `BATCH_FILES`, so an oversized run spans several commits."""
    return [(run_id, paths[i : i + BATCH_FILES]) for i in range(0, len(paths), BATCH_FILES)]


def _commit(root: Path, batch: list, dirty: dict) -> dict:
    """One commit over the batch; `{committed, sha, paths, held}` or `{error}`. Dirty tracked paths carry only the run's own hunks."""
    from coordinator_core.git.checkpoint_hunks import checkpoint_own_blobs
    from coordinator_core.lifecycle import git_common_dir
    from coordinator_core.ops.ceremony import commit_v2

    from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_locate
    from coordinator_core.ops.dispatch_emit.run_record_set import split_oversize

    runs = [rid for rid, _ps in batch]
    message = f"backfill: untracked records of {len(runs)} ended run(s)\n\n" + "\n".join(f"- {r}" for r in runs) + "\n"
    blobs: dict = {}
    held: list = []
    paths: list = []
    for rid, ps in batch:
        own = outcome_locate(root, rid)
        mine = [p for p in ps if p in dirty.get(rid, ()) and p != own]
        got, withheld = checkpoint_own_blobs(root, rid, mine, message) if mine else ({}, [])
        blobs.update(got)
        held.extend(withheld)
        paths.extend(p for p in ps if p not in set(withheld))
    paths, oversize = split_oversize(root, paths)
    if not paths:
        if oversize:
            return {"committed": True, "sha": None, "paths": [], "held": held, "oversize": oversize}
        return {"committed": False, "all_held": True, "held": held}
    params = {"paths": paths, "message": message, "one_commit": True, "on_main_reason": _ON_MAIN_REASON}
    if blobs:
        params["supplied_blobs"] = blobs
    out = commit_v2._handler(params, repo_root=git_common_dir(root))
    out = dict(out) if isinstance(out, dict) else {"error": repr(out)}
    out["paths"], out["held"], out["oversize"] = paths, held, oversize
    return out


def backfill(root: Path, max_batches: int, *, dry_run: bool = False) -> dict:
    """Commit (or, with `dry_run`, list) up to `max_batches` batches of ended runs' owed record paths; see the module docstring."""
    from coordinator_core.ops.dispatch_emit.run_record_set import run_record_set

    from coordinator_core.ops.dispatch_emit import process_artifact_policy

    if not process_artifact_policy.hosts_coordinator_state(root):
        return {"ok": True, "committed": [], "remaining": 0, "complete": True, "unattributed": []}
    max_batches = min(max_batches, MAX_BATCHES)
    names = _run_names(root)
    state = _read_state(root)
    start = 0
    if state["cursor"] in names:
        start = names.index(state["cursor"]) + 1
    ring = names[start:] + names[:start]
    starts = _live_starts(root)
    floor = _floor(root, starts) if starts else float("inf")

    pending: list = []
    dirty: dict = {}
    unattributed: list = []
    incomplete: list = []
    owing_order: list = []
    examined = 0
    all_hits = _window_hits(root, names, [_record_root(), _evidence_root()])
    deadline = _now() + SCAN_DEADLINE_S
    for w in range(MAX_WINDOWS):
        window = ring[w * WINDOW_RUNS : (w + 1) * WINDOW_RUNS]
        if not window:
            break
        hits = all_hits
        for run_id in window:
            if run_id not in hits or not _ended(root, run_id, starts, floor):
                continue
            got = run_record_set(root, run_id)
            unattributed.extend(got.withheld)
            if got.incomplete:
                incomplete.append(run_id)
            owed = [*got.dirty_tracked, *got.untracked]
            if owed:
                dirty[run_id] = frozenset(got.dirty_tracked)
                pending.extend(_units(run_id, owed))
                owing_order.append(run_id)
        examined += len(window)
        if len(_batches(pending)) > max_batches:
            break
        if pending and _now() > deadline:
            break

    batches = _batches(pending)
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "committed": [],
            "would_commit": [
                {"runs": list(dict.fromkeys(r for r, _ in b)), "paths": sorted({p for _, ps in b for p in ps})}
                for b in batches[:max_batches]
            ],
            "remaining": len(all_hits - set(starts)),
            "complete": False,
            "unattributed": sorted(set(unattributed))[:UNATTRIBUTED_CAP],
        }
    committed: list = []
    held_all: list = []
    oversize_all: list = []
    failure: Optional[str] = None
    done_units = 0
    for batch in batches[:max_batches]:
        with call_io_scope.call_io_scope():
            live_now = _live_starts(root)
            floor_now = _floor(root, live_now) if live_now else float("inf")
            keep = [(r, ps) for r, ps in batch if _ended(root, r, live_now, floor_now)]
            out = _commit(root, keep, dirty) if keep else {}
        if not keep:
            done_units += len(batch)
            continue
        held_all.extend(out.get("held") or ())
        oversize_all.extend(out.get("oversize") or ())
        if out.get("all_held"):
            # Trap: a failure here leaves the cursor in front of the batch, so no later run is ever reached.
            done_units += len(batch)
            continue
        if out.get("committed") is not True:
            failure = str(out.get("error") or out)
            break
        done_units += len(batch)
        committed.append({"sha": out.get("sha"), "runs": [r for r, _ in keep], "paths": out["paths"]})

    left = [u for b in batches for u in b][done_units:]
    left_runs = list(dict.fromkeys(r for r, _ in left))
    if left_runs:
        first = ring.index(left_runs[0])
        cursor = ring[first - 1] if first > 0 else state["cursor"]
    else:
        cursor = ring[min(examined, len(ring)) - 1] if examined else state["cursor"]
    owing_found = bool(owing_order)
    clean = 0 if (owing_found or committed) else state["clean"] + examined
    _write_state(root, cursor, clean)
    reply = {
        "ok": failure is None,
        "committed": committed,
        "remaining": len(all_hits - set(starts) - (set(r for c in committed for r in c["runs"]) - set(left_runs))),
        "complete": failure is None and not owing_found and clean >= len(names),
        "unattributed": sorted(set([*unattributed, *held_all]))[:UNATTRIBUTED_CAP],
    }
    if failure is not None:
        reply["error"] = failure
    if oversize_all:
        reply["oversize"] = sorted(set(oversize_all))
    if incomplete:
        reply["incomplete_runs"] = sorted(set(incomplete))
    return reply


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.backfill_run_records" handler -- mutating, sync.

    Params: ``repo_root`` (target tree; else the caller's worktree), ``max_batches`` (positive int, default 1, capped),
    ``dry_run`` (bool, default false).
    Reply: ``{ok, committed: [{sha, runs, paths}], remaining, complete, unattributed}`` or ``{ok: false, error}``.
    ``remaining`` counts run dirs still holding owed files over the whole record root, live runs excluded.
    """
    params = params if isinstance(params, dict) else {}
    unknown = sorted(str(k) for k in params if k not in _PARAMS and not str(k).startswith("_"))
    if unknown:
        return _error(f"unknown params: {', '.join(unknown)}. Accepted: {', '.join(_PARAMS)}")
    dry_run = params.get("dry_run", False)
    if not isinstance(dry_run, bool):
        return _error("params.dry_run must be true or false")
    given = params.get("repo_root")
    if isinstance(given, str) and given.strip():
        root = Path(given)
    elif repo_root is not None:
        from coordinator_core.lifecycle import main_worktree_root

        root = main_worktree_root(Path(repo_root))
    else:
        return _error(f"{OP_NAME} requires params.repo_root")
    if not (root / ".git").exists():
        return _error(f"repo_root {str(root)!r} is not a git worktree root")
    max_batches = params.get("max_batches", DEFAULT_MAX_BATCHES)
    if isinstance(max_batches, bool) or not isinstance(max_batches, int) or max_batches < 1:
        return _error("params.max_batches must be a positive integer")
    with call_io_scope.call_io_scope():
        return backfill(root, max_batches, dry_run=dry_run)
