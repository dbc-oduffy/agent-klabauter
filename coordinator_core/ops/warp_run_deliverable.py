"""Shared reader of a warp run's deliverable binding, for the commit-trailer resolver and the
hand-shipped sizing sweep.

`live_run_deliverable_id` answers which deliverable a session's live, sizing-bound run is for;
`run_records` lists every run dir with its submission, declared writes and reconciled state;
`write_reconciled` records the run-local terminal marker the sweep leaves.

Invariants: in-process file I/O only (no spawn, no transcript read), so it is safe on the commit
hot path. Ambiguity returns "" (omit rather than guess).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator, Optional

from coordinator_core.baton_index import iter_run_evidence
from coordinator_core.ops._path_guard import contained_path, safe_id
from coordinator_core.ops.dispatch_emit import run_dir_stat_cache, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, WALL_START_FIELD
from coordinator_core.ops.dispatch_emit.run_dir_stat_cache import record_dir
from coordinator_core.ops.dispatch_emit.commit_request import MalformedCommitRequestError, parse_marker
from coordinator_core.session import record_homes

RECONCILED_FILE = "reconciled.json"
COMMIT_REQUEST_FILE = "commit-request.txt"
SUBMISSION_FILE = "submission.json"

_SCALAR_RE = r"^{key}:[ \t]*(?:\"([^\"\n]*)\"|'([^'\n]*)'|([^\s#'\"][^\s#]*))"


@dataclass(frozen=True)
class RunRecord:
    """One run dir under `scratch/warp`. `submitted_at` is 0.0 and `session_id` "" when
    `submission.json` is absent or unreadable; `sizing_rel` is "" when no record names one."""

    run_id: str
    session_id: str
    submitted_at: float
    sizing_rel: str
    writes: tuple
    reconciled: bool


def _norm(path: str) -> str:
    text = (path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _read_json(path: Path) -> dict:
    from coordinator_core.git import call_io_scope

    try:
        raw = call_io_scope.read_bytes(path)
        data = json.loads(raw) if raw is not None else None
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def sizing_scalar(repo_root: Path, sizing_rel: str, key: str) -> str:
    """A top-level scalar of a sizing yaml (`deliverable_id`, `status`) read by line match, "" when
    the file or key is absent. No YAML parse: the commit hot path pays for a line scan only."""
    if not sizing_rel or not key:
        return ""
    from coordinator_core.git import call_io_scope

    try:
        raw = call_io_scope.read_bytes(Path(repo_root) / sizing_rel)
    except OSError:
        return ""
    if raw is None:
        return ""
    match = re.search(_SCALAR_RE.format(key=re.escape(key)), raw.decode("utf-8"), re.MULTILINE)
    if match is None:
        return ""
    return next((g for g in match.groups() if g is not None), "").strip()


def declared_writes(run_dir: Path) -> tuple:
    """Every chunk path the run's `commit-request.txt` promises its terminal commit, normalized;
    empty when the marker is absent or malformed."""
    try:
        request = parse_marker((run_dir / COMMIT_REQUEST_FILE).read_text(encoding="utf-8"))
    except (OSError, MalformedCommitRequestError):
        return ()
    if request is None:
        return ()
    seen: dict = {}
    for chunk in request.chunks:
        for path in chunk.paths:
            seen.setdefault(_norm(path), None)
    return tuple(seen)


def record_sizing_rel(repo_root: Path, run_id: str) -> str:
    """The normalized `sizing_rel` a run's record-dir `run.json` names, "" when absent or unsafe."""
    try:
        run_json = record_dir(repo_root, run_id) / "run.json"
    except ValueError:
        return ""
    value = _read_json(run_json).get("sizing_rel")
    return _norm(value) if isinstance(value, str) else ""


_JOURNAL_SIZING_HEAD_BYTES = 1024 * 1024
_JOURNAL_SIZING_MAX_WF_DIRS = 16


def _journal_gate_sizing(path: Path, run_id: str, *, trusted: bool) -> str:
    """The last `sizing_path` a gate `result` event of the journal at `path` names, "" when none.
    An untrusted journal counts only when one of its `result.run_id` values is `run_id`."""
    try:
        with open(path, "rb") as handle:
            text = handle.read(_JOURNAL_SIZING_HEAD_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return ""
    owned = trusted
    found = ""
    for raw in text.split("\n"):
        if '"result"' not in raw or not (('"sizing_path"' in raw) or ('"run_id"' in raw)):
            continue
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        result = event.get("result") if isinstance(event, dict) else None
        if not isinstance(result, dict):
            continue
        if result.get("run_id") == run_id:
            owned = True
        named = result.get("sizing_path")
        if isinstance(named, str) and named.strip():
            found = named
    return _norm(found) if owned and found else ""


def journal_gate_sizing_rel(repo_root: Path, run_id: str, session_id: str = "") -> str:
    """The sizing the run's workflow journal gate result named, "" when absent, unreadable, absolute,
    outside `repo_root` or not a file. Reads the headless fire journals recorded for `run_id`, then the
    `wf_*` journals of `session_id` (and each fire's driver session) that own `run_id`; never raises."""
    try:
        root = Path(repo_root)
        journals: list = []
        sessions: list = [session_id] if session_id else []
        from coordinator_core.ops.dispatch_emit import staged_stall

        for _, record in staged_stall.fire_records_for_run(root, run_id):
            home = record.get("artifact_dir")
            given = record.get("journal_path") or (Path(str(home)) / "journal.jsonl" if home else None)
            if given:
                journals.append((Path(str(given)), True))
            driver = record.get("driver_session_id")
            if isinstance(driver, str) and driver and driver not in sessions:
                sessions.append(driver)
        from coordinator_core.usage import run_locate

        for sid in sessions:
            session_dir = run_locate.session_dir_for(sid)
            if session_dir is None:
                continue
            wf_root = session_dir / "subagents" / "workflows"
            with os.scandir(wf_root) as it:
                wfs = [Path(e.path) for e in it if e.name.startswith("wf_") and e.is_dir()]
            wfs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            journals.extend((wf / "journal.jsonl", False) for wf in wfs[:_JOURNAL_SIZING_MAX_WF_DIRS])
        for path, trusted in journals:
            named = _journal_gate_sizing(path, run_id, trusted=trusted)
            if not named or Path(named).is_absolute() or re.match(r"^[A-Za-z]:", named):
                continue
            found = contained_path(root / named, [root])
            if found is not None and found.is_file():
                return named
    except Exception:  # noqa: BLE001 -- a journal that cannot be read names no sizing
        return ""
    return ""


def run_records(repo_root: Path) -> Iterator[RunRecord]:
    """One `RunRecord` per run dir under `scratch/warp`, in name order."""
    root = Path(repo_root)
    try:
        run_dirs = sorted(p for p in (root / RUN_DIR_ROOT).iterdir() if p.is_dir())
    except OSError:
        run_dirs = []
    seen = {p.name for p in run_dirs}
    for run_dir in run_dirs:
        submission = _read_json(run_dir / SUBMISSION_FILE)
        sizing_rel = submission.get("sizing_rel")
        sizing_rel = _norm(sizing_rel) if isinstance(sizing_rel, str) else ""
        submitted_at = submission.get("submitted_at")
        session_id = submission.get("session_id")
        yield RunRecord(
            run_id=run_dir.name,
            session_id=session_id if isinstance(session_id, str) else "",
            submitted_at=float(submitted_at) if isinstance(submitted_at, (int, float)) else 0.0,
            sizing_rel=sizing_rel or record_sizing_rel(root, run_dir.name),
            writes=declared_writes(run_dir),
            reconciled=(run_dir / RECONCILED_FILE).is_file(),
        )
    yield from _tracked_outcome_records(root, seen)


def _tracked_outcome_records(root: Path, seen: set) -> Iterator[RunRecord]:
    """`RunRecord`s of runs another box ran, read from the tracked `outcome.json` (the run dir is
    local-only); a `landed` outcome counts as reconciled, a halted one as still open."""
    for name, run_dir in iter_run_evidence(root):
        if name in seen:
            continue
        outcome = _read_json(Path(run_dir) / "outcome.json")
        if not outcome:
            continue
        sizing_rel = outcome.get("sizing_rel")
        yield RunRecord(
            run_id=name,
            session_id="",
            submitted_at=0.0,
            sizing_rel=_norm(sizing_rel) if isinstance(sizing_rel, str) else "",
            writes=(),
            reconciled=outcome.get("state") == "landed",
        )


def live_run_deliverable_id(repo_root: Path, session_id: str, paths: Iterable[str]) -> str:
    """The `deliverable_id` of the one sizing-bound live run `session_id` holds whose declared
    writes include a staged path, else "". Zero, or two-plus distinct ids, return "".

    The path gate keeps an abandoned run's token (live for `run_token.TTL_SECONDS`) from claiming
    every later commit of the session."""
    if not session_id:
        return ""
    staged = {_norm(p) for p in paths if p}
    if not staged:
        return ""
    root = Path(repo_root)
    ids: set = set()
    for record in run_token.live_records(root):
        sizing_rel = record.get("sizing_rel")
        if record.get("session_id") != session_id or not isinstance(sizing_rel, str) or not sizing_rel:
            continue
        run_dir = root / RUN_DIR_ROOT / str(record["run_id"])
        if (run_dir / RECONCILED_FILE).is_file() or staged.isdisjoint(declared_writes(run_dir)):
            continue
        did = sizing_scalar(root, _norm(sizing_rel), "deliverable_id")
        if did:
            ids.add(did)
    return next(iter(ids)) if len(ids) == 1 else ""


def _fresh_entry(root: Path, run_id: str):
    """`halted_withheld_index.fresh_entry` for `run_id` under `root`: `halted_run.fresh_index_entry`
    without deriving the root from a record-dir `Path` (a hot per-run call of the claim pass)."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    return halted_withheld_index.fresh_entry(root, run_id)


def _no_marker(root: Path, run_id: str) -> bool:
    """Whether `run_id`'s `state/warp` record dir exists and holds no `halted.json`: two stats, no
    record-dir resolve. The answer to "is this run halted, landed or resumed?" for a token-only run, which
    is most of the in-window runs. False when the dir is absent (the marker may sit under `scratch/warp`),
    when the id is not a single safe segment, or when a marker exists: the caller reads it."""
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE

    if not isinstance(run_id, str) or not safe_id(run_id):
        return False
    rdir = os.path.join(root, RECORD_DIR_ROOT, run_id)
    return not os.path.exists(os.path.join(rdir, HALTED_FILE)) and os.path.isdir(rdir)


def _halted(root: Path, run_id: str, *, include_superseded: bool = False) -> bool:
    """A run whose record carries a `halted` marker writes nothing more; its token stays fresh for
    the TTL and its declaration contests no live write. Its declared writes stay held against
    another run's carry, while they carry hunks attributable to it, until it resumes, ages out, or
    `halted_hold_release.release_reason` frees it (`halted_run_write_claims`). A `resumed` marker is
    live again. Live-write checks also exclude superseded records, while the
    halted-hunk reader considers only actual halts."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if _no_marker(root, run_id):
        return False
    try:
        if _fresh_entry(root, run_id) is not None:
            return True
        marker = halted_run.read_strict_run(record_dir(root, run_id))
    except halted_run.UnreadableHaltRecord:
        return True
    except ValueError:  # not a run id (a claim's reason string): no record, not halted
        return False
    status = marker.get("status") if marker is not None else None
    return status == halted_run.STATUS_HALTED or (
        include_superseded and status == halted_run.STATUS_SUPERSEDED
    )


def _superseded(root: Path, run_id: str) -> bool:
    """A run whose record marker is `superseded`: a successor replaced it, so it writes nothing more and its
    declaration holds no path against the session's hand writes. False with no marker or an unreadable one."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if _no_marker(root, run_id):
        return False
    try:
        marker = halted_run.read_strict_run(record_dir(root, run_id))
    except ValueError:
        return False
    return marker is not None and marker.get("status") == halted_run.STATUS_SUPERSEDED


def _closed(root: Path, run_id: str) -> bool:
    """A run whose record marker is `closed` (`halted_run.mark_closed`, `halted_run_rejected`,
    `halted_run_superseded`): terminal, it writes nothing more. False with no marker or an unreadable one."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if _no_marker(root, run_id):
        return False
    try:
        marker = halted_run.read_strict_run(record_dir(root, run_id))
    except ValueError:
        return False
    return marker is not None and marker.get("status") == halted_run.STATUS_CLOSED


def resumed_run_released(root: Path, run_id: str, exclude_run: Optional[str]) -> bool:
    """Whether `run_id`'s marker reads `resumed` or `landed` and `halted_hold_release.release_reason`
    frees it (recorded landed, superseded or shipped sizing, or a landed successor). A run with no
    marker, or any other status, is False without consulting the predicate."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_run

    if _no_marker(root, run_id):
        return False
    try:
        marker = halted_run.read_strict_run(record_dir(root, run_id))
        if marker is None or marker.get("status") not in (halted_run.STATUS_RESUMED, halted_run.STATUS_LANDED):
            return False
        return bool(halted_hold_release.release_reason(root, run_id, exclude_run, None))
    except Exception:  # noqa: BLE001 -- unreadable record holds
        return False


def _landed(root: Path, run_id: str) -> bool:
    """A run whose record marker is `landed` (`halted_run.mark_landed`) has put its work in a
    commit: it writes nothing more and claims nothing, whatever its token's remaining TTL."""
    from coordinator_core.ops.dispatch_emit import halted_run

    if _no_marker(root, run_id):
        return False
    try:
        marker = halted_run.read_strict_run(record_dir(root, run_id))
    except ValueError:  # UnreadableHaltRecord, or not a run id: no landed record
        return False
    return marker is not None and marker.get("status") == halted_run.STATUS_LANDED


def _manifest_declared(run_id: str, root: Path) -> tuple:
    """`(paths, prefixes, unreadable)` a run's `manifest.json` (`rows[].writes`, `doc_writes`)
    and `commit-request.txt` (chunk paths and prefixes) declare, normalized. `unreadable` is True
    when a file exists but does not parse; an absent file is not unreadable. A manifest that fails
    mid-parse keeps the paths gathered before the failure. Inside `halted_hold_release.release_scope()` the
    answer, `unreadable` included, is memoised per (root, run_id) in the scope's state; outside a scope
    nothing is cached."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release

    state = halted_hold_release._SCOPE.get()
    if state is None:
        return _manifest_declared_uncached(run_id, root)
    memo = state.setdefault("manifest_declared", {})
    key = (str(root), run_id)
    if key not in memo:
        memo[key] = _manifest_declared_uncached(run_id, root)
    return memo[key]


MANIFEST_PARSE_CACHE_NAMESPACE = "manifest-declared-manifest"
REQUEST_PARSE_CACHE_NAMESPACE = "manifest-declared-request"


def _normalized(items: list, rstrip: bool = False) -> tuple:
    out = (_norm(x) for x in items)
    return tuple(p.rstrip("/") for p in out if p.rstrip("/")) if rstrip else tuple(p for p in out if p)


def _parse_manifest_file(path) -> tuple:
    """`(paths, unreadable)` of one `manifest.json`; raises OSError (never cached) when it cannot be read."""
    from coordinator_core.git import call_io_scope

    raw = call_io_scope.read_bytes(path)
    if raw is None:
        raise FileNotFoundError(path)
    paths: list = []
    try:
        data = json.loads(raw.decode("utf-8"))
        for row in data["rows"]:
            paths.extend(w for w in row["writes"] if isinstance(w, str))
        paths.extend(w for w in (data.get("doc_writes") or ()) if isinstance(w, str))
    except UnicodeDecodeError:
        return ((), False)
    except (ValueError, KeyError, TypeError):
        return (_normalized(paths), True)
    return (_normalized(paths), False)


def _parse_request_file(path) -> tuple:
    """`(paths, prefixes, unreadable)` of one `commit-request.txt`; raises OSError (never cached) when
    it cannot be read."""
    from coordinator_core.git import call_io_scope

    raw = call_io_scope.read_bytes(path)
    if raw is None:
        raise FileNotFoundError(path)
    try:
        request = parse_marker(raw.decode("utf-8"))
    except MalformedCommitRequestError:
        return ((), (), True)
    paths: list = []
    prefixes: list = []
    for chunk in request.chunks if request is not None else ():
        paths.extend(chunk.paths)
        prefixes.extend(chunk.prefixes)
    return (_normalized(paths), _normalized(prefixes, rstrip=True), False)


def _stat_cached_parse(namespace: str, path, compute, absent: tuple) -> tuple:
    """`compute(path)` reused while `path`'s (mtime_ns, size) is unchanged; `absent` when the file is
    missing (a failed stat, no read) or unreadable (nothing stored)."""
    try:
        st = os.stat(path)
    except OSError:
        run_dir_stat_cache.drop(namespace, path)
        return absent
    try:
        return run_dir_stat_cache.cached(namespace, path, compute, st=st)
    except OSError:
        return absent


def _manifest_declared_uncached(run_id: str, root: Path) -> tuple:
    manifest_paths, manifest_unreadable = _stat_cached_parse(
        MANIFEST_PARSE_CACHE_NAMESPACE, record_dir(root, run_id) / "manifest.json", _parse_manifest_file, ((), False)
    )
    request_paths, request_prefixes, request_unreadable = _stat_cached_parse(
        REQUEST_PARSE_CACHE_NAMESPACE,
        root / RUN_DIR_ROOT / run_id / COMMIT_REQUEST_FILE,
        _parse_request_file,
        ((), (), False),
    )
    return (manifest_paths + request_paths, request_prefixes, manifest_unreadable or request_unreadable)


def _withheld_paths(root: Path, run_id: str) -> set:
    """Normalized paths a run recorded in `withhold.jsonl`: it promised not to carry them."""
    from coordinator_core.ops.dispatch_emit import run_withhold

    return {n for n in (_norm(p) for p in run_withhold.read([record_dir(root, run_id)])) if n}


#: A run still at stage `minted` this long after its last recorded activity is abandoned: its agent
#: died or was stopped before the ledger advanced it, and it holds nothing against a peer.
MINTED_STALE_SECONDS = 1800
ABANDONED_AT_MINTED = "abandoned_at_minted"
#: Record-dir file marking a run's one abandon retry (its spool id); present in a lineage means it is spent.
ABANDON_RETRY_FILE = "abandon-retry.json"
#: A run at stage `staged` with no live session and no activity this long (hours) holds nothing.
STAGED_STALE_SECONDS = 4 * 3600
ABANDONED_AT_STAGED = "abandoned_at_staged"
#: A run alive this long since `started_at`, at any non-terminal stage and whatever its activity, is
#: halted by the peer-liveness reaper.
RUN_WALL_TIMEOUT_SECONDS = 4 * 3600
WALL_TIMEOUT = "wall_timeout"
#: `resume.json` `gate_verdict.halt.kind` of a fire refused at sizing; such a run is halted terminal-refused
#: ahead of the stale and wall paths and never retry-queued.
SIZING_REFUSAL_KIND = "SizingFireRefused"
SIZING_REFUSED = "sizing_refused"


def _stamp_epoch(value: object) -> Optional[float]:
    """Epoch seconds of a `run-stage.json` ISO-8601 UTC stamp, None when absent or unparseable."""
    from datetime import datetime, timezone

    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


#: Depth and entry bounds of the artifact walk. The entry cap is shared by one `run_activity_epoch`
#: call: the run's own dirs and every descendant candidate's.
ACTIVITY_WALK_DEPTH = 3
ACTIVITY_WALK_ENTRY_CAP = 2000


def _freshest_run_artifact_epoch(
    root: Path, run_id: str, now: Optional[float] = None, bound: float = MINTED_STALE_SECONDS,
    budget: Optional[list] = None,
) -> Optional[float]:
    """Newest mtime among the entries of the run's record dir and scratch run dir, walked
    `ACTIVITY_WALK_DEPTH` levels down; `halted.json` and `run-stage.json` at the record dir top (the
    stamp is read separately) excluded. A launcher that drives a child's stages leaves its writes
    here while the child's own `run-stage.json` stays at `minted`. With `now`, returns the first
    mtime within `bound` of it. `budget` is a one-item list holding the entries still allowed to be
    stat'ed (`ACTIVITY_WALK_ENTRY_CAP` when None); the walk stops at zero, and with `now` an
    exhausted walk returns `now` (unseen entries are unknown, never quiet). None when nothing was
    seen. Stat calls only."""
    if budget is None:
        budget = [ACTIVITY_WALK_ENTRY_CAP]
    newest: Optional[float] = None
    skip = ("halted.json", "run-stage.json")
    for base in (record_dir(root, run_id), Path(root) / RUN_DIR_ROOT / run_id):
        pending = [(base, 1)]
        while pending:
            directory, depth = pending.pop()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        if depth == 1 and entry.name in skip:
                            continue
                        if budget[0] <= 0:
                            return newest if now is None else now
                        budget[0] -= 1
                        mtime = entry.stat(follow_symlinks=False).st_mtime
                        if now is not None and now - mtime <= bound:
                            return mtime
                        if newest is None or mtime > newest:
                            newest = mtime
                        if depth < ACTIVITY_WALK_DEPTH and entry.is_dir(follow_symlinks=False):
                            pending.append((Path(entry.path), depth + 1))
            except OSError:
                continue
    return newest


def _own_activity_epoch(
    root: Path, run_id: str, now: Optional[float] = None, bound: float = MINTED_STALE_SECONDS,
    budget: Optional[list] = None,
) -> Optional[float]:
    """Later of a run's stage stamp (`last_activity_at`, else `started_at`) and its newest artifact
    (`_freshest_run_artifact_epoch`); None when neither exists."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    stage = _read_stage(root, run_id) or {}
    seen = _stamp_epoch(stage.get("last_activity_at"))
    if seen is None:
        seen = _stamp_epoch(stage.get("started_at"))
    if now is not None and seen is not None and now - seen <= bound:
        return seen
    artifact = _freshest_run_artifact_epoch(root, run_id, now, bound, budget)
    if artifact is not None and (seen is None or artifact > seen):
        seen = artifact
    return seen


def _descends_from(root: Path, run_id: str, ancestor: str, ancestor_sizing: str) -> bool:
    """Whether `run_id` is a descendant run of `ancestor`: its `run.json` `resumed_from` chain reaches
    `ancestor` (a warp child names the ask run it continues there), or at any hop its `sizing_rel`
    is `ancestor_sizing` (the child binds the ask run's sizing). Cycle-safe, capped at
    `CARRIED_HOP_CAP`; run ids are compared, never parsed."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    seen: set = set()
    cur = run_id
    for _ in range(rl.CARRIED_HOP_CAP):
        if cur in seen:
            return False
        seen.add(cur)
        data = _run_json(root, cur)
        sizing = data.get("sizing_rel")
        if ancestor_sizing and isinstance(sizing, str) and _norm(sizing) == ancestor_sizing:
            return True
        prev = data.get(rl.RESUMED_FROM_FIELD)
        if not (isinstance(prev, str) and safe_id(prev)):
            return False
        if prev == ancestor:
            return True
        cur = prev
    return False


_SWEEP_LISTINGS: ContextVar[Optional[dict]] = ContextVar("wrd_sweep_listings", default=None)


@contextlib.contextmanager
def one_listing_per_sweep() -> Iterator[None]:
    """Within the block, each directory is listed once per context: `_recent_dir_names` filters one cached
    (name, mtime) listing per `base` by the caller's `now` and `bound`. Re-entrant; a nested block shares the outer cache."""
    if _SWEEP_LISTINGS.get() is not None:
        yield
        return
    token = _SWEEP_LISTINGS.set({})
    try:
        yield
    finally:
        _SWEEP_LISTINGS.reset(token)


@dataclass(frozen=True)
class ListedEntry:
    """One entry of a `listing`: its name, whether it is a directory, and its mtime in seconds and nanoseconds."""

    name: str
    is_dir: bool
    mtime: float
    mtime_ns: int


def listing(base: Path) -> Optional[list]:
    """Every entry of `base` as `ListedEntry`, files included; None when `base` is unreadable.

    Contract: inside `one_listing_per_sweep()` the directory is read once per block and shared by every caller; with no open block
    it is read afresh. An entry that vanishes mid-scan is skipped."""
    cache = _SWEEP_LISTINGS.get()
    key = os.path.normpath(os.fspath(base))
    if cache is not None and key in cache:
        return cache[key]
    out = []
    try:
        with os.scandir(base) as entries:
            for e in entries:
                try:
                    st = e.stat()
                    out.append(ListedEntry(e.name, e.is_dir(), st.st_mtime, st.st_mtime_ns))
                except OSError:
                    continue
    except OSError:
        return None
    if cache is not None:
        cache[key] = out
    return out


def forget_listing(base: Path) -> None:
    """Drop the open block's cached listing of `base`, so its next read lists afresh. A no-op outside a block."""
    cache = _SWEEP_LISTINGS.get()
    if cache is not None:
        cache.pop(os.path.normpath(os.fspath(base)), None)


@contextlib.contextmanager
def uncached_listings() -> Iterator[None]:
    """Within the block, listings read afresh and cache nothing; the enclosing block's cache is restored on exit."""
    token = _SWEEP_LISTINGS.set(None)
    try:
        yield
    finally:
        _SWEEP_LISTINGS.reset(token)


def _recent_dir_names(base: Path, now: float, bound: float) -> set:
    """Names of the subdirectories of `base` whose mtime is within `bound` of `now`; empty when unreadable."""
    entries = listing(base)
    if entries is None:
        return set()
    return {e.name for e in entries if e.is_dir and now - e.mtime <= bound}


def _chained_research_run(root: Path, run_id: str, ask_sizing: str) -> Optional[str]:
    """The pipeline-research run an ask chained into; None for a non-ask run or one without a sizing."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac

    ask_stamp = run_id[4:] if run_id.startswith("ask-") else ""
    if not ask_sizing or not ac._BASE_REF_RUN_STAMP.fullmatch(ask_stamp):
        return None
    return ac._ask_research_run(root, ask_stamp, ask_sizing)


def _descendant_activity_epoch(
    root: Path, run_id: str, now: float, bound: float = MINTED_STALE_SECONDS, budget: Optional[list] = None,
) -> Optional[float]:
    """First activity epoch within `bound` of `now` among live descendant runs of `run_id`
    (`_descends_from`), None when no descendant was active within `bound` seconds of `now`. A descendant that is halted or
    landed does not count. Candidates are the `RECORD_DIR_ROOT` or `RUN_DIR_ROOT` entries whose
    directory mtime falls in the window (an atomic stage write or a new artifact bumps it), so the scan
    is two listings plus reads for the few recent dirs; stat/read calls only."""
    ask_sizing = _lineage_sizing(root, run_id)
    newest: Optional[float] = None
    recent = _recent_dir_names(Path(root) / RECORD_DIR_ROOT, now, bound) | _recent_dir_names(
        Path(root) / RUN_DIR_ROOT, now, bound,
    )
    recent.discard(run_id)
    research = _chained_research_run(root, run_id, ask_sizing)
    if research and research != run_id:
        recent.add(research)
    for name in sorted(recent):
        if budget is not None and budget[0] <= 0:
            break
        if not safe_id(name) or not (
            name == research or _descends_from(root, name, run_id, ask_sizing)
        ):
            continue
        if _halted(root, name) or _landed(root, name):
            continue
        seen = _own_activity_epoch(root, name, now, bound, budget)
        if seen is not None and now - seen <= bound and (newest is None or seen > newest):
            newest = seen
            break
    return newest


def run_activity_epoch(
    root: Path, run_id: str, now: float, bound: float = MINTED_STALE_SECONDS, *, own: bool = True,
) -> Optional[float]:
    """Epoch of the freshest activity of `run_id` or of a live descendant run: the stage stamp
    (`last_activity_at`, else `started_at`), an artifact in its record or scratch dirs (a bounded
    walk, `ACTIVITY_WALK_DEPTH` deep, `ACTIVITY_WALK_ENTRY_CAP` entries across the run and all its
    descendant candidates), or a descendant's (`_descendant_activity_epoch`). Returns the first epoch
    within `bound` of `now` when one exists, else the newest older one, None when the run has no
    stamp and no artifact. `own=False` leaves the run's own stamp and artifacts out (a halted run's
    halt writes are fresh by construction). A run token is never activity. Stat/read calls only."""
    budget = [ACTIVITY_WALK_ENTRY_CAP]
    mine = _own_activity_epoch(root, run_id, now, bound, budget) if own else None
    if mine is not None and now - mine <= bound:
        return mine
    child = _descendant_activity_epoch(root, run_id, now, bound, budget)
    if child is not None and (mine is None or child > mine):
        return child
    return mine


_TAIL_STAGES: ContextVar[Optional[dict]] = ContextVar("wrd_tail_stages", default=None)


def _read_stage(root: Path, run_id: str) -> Optional[dict]:
    """`read_run_stage`, answered once per run while `_live_peer_tail` weighs it: its staleness, wall and
    activity checks each read the same stage record."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    held = _TAIL_STAGES.get()
    if held is None:
        return read_run_stage(root, run_id)
    key = (str(root), run_id)
    if key not in held:
        held[key] = read_run_stage(root, run_id)
    return held[key]


def _stale_at_minted(root: Path, run_id: str, now: Optional[float] = None) -> bool:
    """`_stale_at` for stage `minted` and `MINTED_STALE_SECONDS`; False for a run carrying `plan_started_at`
    or a refire launch whose script still exists (invariant: such a run's stage stays `minted` across an
    engine restart, and only `RUN_WALL_TIMEOUT_SECONDS` bounds it), and for a run parked stage-wait on an
    unstarted, unexpired record (`_parked_stage_wait`)."""
    from coordinator_core.ops.dispatch_emit.ask_contract import PLAN_STARTED_FIELD, read_run_stage

    stage = _read_stage(root, run_id)
    if stage and stage.get(PLAN_STARTED_FIELD):
        return False
    if _refire_launched(root, run_id):
        return False
    if _parked_stage_wait(root, run_id, now):
        return False
    return _stale_at(root, run_id, "minted", MINTED_STALE_SECONDS, now)


def _parked_stage_wait(root: Path, run_id: str, now: Optional[float]) -> bool:
    """True when the run holds an unstarted, unexpired stage-wait record (parked behind a live overlap).
    A started record is not parked, so a woken-but-idle run is still reaped. Never raises."""
    from coordinator_core.ops.dispatch_emit import stage_wait

    try:
        record = stage_wait.read(root, run_id)
        return bool(record) and not record.get("started") and not stage_wait.expired(root, run_id, now=now)
    except Exception:
        return False


def _refire_launched(root: Path, run_id: str) -> bool:
    """True when the run's `refire-launches.jsonl` newest line names a script file that still exists.
    Never raises."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    try:
        launcher = halt_resume_record.latest_launcher(record_dir(root, run_id))
        if launcher is None:
            return False
        script = Path(launcher["script_path"])
        return (script if script.is_absolute() else Path(root) / script).is_file()
    except (OSError, ValueError):
        return False


def _stale_at_staged(root: Path, run_id: str, now: Optional[float] = None) -> bool:
    """`_stale_at` for stage `staged` and `STAGED_STALE_SECONDS`."""
    return _stale_at(root, run_id, "staged", STAGED_STALE_SECONDS, now)


def _stale_at(root: Path, run_id: str, stage_name: str, bound: float, now: Optional[float] = None) -> bool:
    """True when the run's `run-stage.json` reads `stage_name` with its freshest activity older than
    `bound` seconds. Freshest activity is the later of the stage stamp (`last_activity_at`,
    else `started_at`), the newest artifact the launcher left in the run's record/scratch dirs
    (`_freshest_run_artifact_epoch`), and any live descendant run's activity: `run_activity_epoch`.
    An absent or malformed stage record, any other stage, or no parseable stamp is not stale."""
    import time

    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    stage = _read_stage(root, run_id)
    if not stage or stage.get("stage") != stage_name:
        return False
    if _stamp_epoch(stage.get("last_activity_at")) is None and _stamp_epoch(stage.get("started_at")) is None:
        return False
    current = time.time() if now is None else now
    seen = run_activity_epoch(root, run_id, current, bound)
    if seen is not None and current - seen <= bound:
        return False
    return not _planning_agent_in_flight(root, run_id, stage, current, bound)


def run_family(root: Path, run_id: str, now: float, bound: float = STAGED_STALE_SECONDS) -> frozenset:
    """Run ids whose progress is `run_id`'s: itself, its `resumed_from` ancestors, and its recently active
    descendants (`_descends_from`) plus the research run an ask chained into. Cycle-safe, hop-capped; stat
    and read calls only; never raises."""
    members = {run_id}
    try:
        from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

        cur = run_id
        for _ in range(rl.CARRIED_HOP_CAP):
            prev = _run_json(root, cur).get(rl.RESUMED_FROM_FIELD)
            if not (isinstance(prev, str) and safe_id(prev)) or prev in members:
                break
            members.add(prev)
            cur = prev
        sizing = _lineage_sizing(root, run_id)
        research = _chained_research_run(root, run_id, sizing)
        if research:
            members.add(research)
        recent = _recent_dir_names(Path(root) / RECORD_DIR_ROOT, now, bound) | _recent_dir_names(
            Path(root) / RUN_DIR_ROOT, now, bound,
        )
        members.update(n for n in recent if safe_id(n) and n not in members and _descends_from(root, n, run_id, sizing))
    except Exception:  # noqa: BLE001 -- a partial family still names the run's own lineage
        pass
    return frozenset(members)


def _planning_agent_in_flight(root: Path, run_id: str, stage: dict, now: float, bound: float) -> bool:
    """True when a run whose Workflow started (`plan_started_at`) has progress attributable to it or its family
    (`staged_stall.agent_in_flight`) in its session's workflow dirs within `bound`. A plan-author or enrichment
    agent runs for tens of minutes without an op call, so the run dir stays quiet while the run is live; a
    never-started mint has no Workflow and is never spared by another run's journal. Runs only once the run-dir
    signals are stale; never raises."""
    from coordinator_core.ops.dispatch_emit.ask_contract import PLAN_STARTED_FIELD

    sid = stage.get("session_id")
    if not stage.get(PLAN_STARTED_FIELD) or not isinstance(sid, str) or not sid:
        return False
    try:
        from coordinator_core.ops.dispatch_emit import staged_stall

        return staged_stall.agent_in_flight(sid, now - bound, **staged_stall.liveness_kwargs(root, run_id, stage, now))
    except Exception:  # noqa: BLE001 -- a missing signal means the run-dir verdict stands
        return False


def _past_wall_timeout(root: Path, run_id: str, now: Optional[float] = None) -> Optional[float]:
    """Seconds since the run's `run-stage.json` `wall_started_at` (a same-id resume's re-arm), else
    `started_at`, when that exceeds `RUN_WALL_TIMEOUT_SECONDS`, else None. Activity and stage are
    ignored, bar a terminal stage; an absent or malformed record or an unparseable stamp is no bound.
    A run whose `resume.json` records SizingFireRefused is halted terminal-refused first and never asked."""
    import time

    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    stage = _read_stage(root, run_id)
    if not stage or stage.get("stage") in ("halted", "landed"):
        return None
    started = _stamp_epoch(stage.get(WALL_START_FIELD))
    if started is None:
        started = _stamp_epoch(stage.get("started_at"))
    if started is None:
        return None
    elapsed = (time.time() if now is None else now) - started
    if elapsed <= RUN_WALL_TIMEOUT_SECONDS:
        return None
    from coordinator_core.ops.dispatch_emit.research_parent_close import ask_closed_by_research

    return None if ask_closed_by_research(root, run_id) else elapsed


def _halt_abandoned(root: Path, run_id: str, stage_name: str = "minted") -> None:
    """`_halt_run` for a run stale at `minted` or `staged`. A minted halt carries a refire `next_action` and,
    on the first abandonment of its sizing in the run lineage, spools one engine-ask refire (`_spool_retry`)."""
    staged = stage_name == "staged"
    bound = STAGED_STALE_SECONDS if staged else MINTED_STALE_SECONDS
    reason = f"abandoned: stuck at stage {stage_name} for over {bound}s with no activity"
    if staged:
        _halt_run(root, run_id, ABANDONED_AT_STAGED, reason)
        return
    sizing = record_sizing_rel(root, run_id)
    next_action = None
    earlier = _same_reason_earlier(root, run_id) if sizing else None
    if earlier:
        _halt_run(root, run_id, ABANDONED_AT_MINTED, reason, next_action=_same_reason_exit(run_id, earlier))
        return
    if sizing:
        from coordinator_core.ops.dispatch_emit.ask_contract import refire_next_action_for

        next_action = refire_next_action_for(
            ABANDONED_AT_MINTED, run_id=run_id, sizing_rel=sizing,
            detail=f"{reason}; the engine refires it once on its own, else refire to resume",
        )
    if _halt_run(root, run_id, ABANDONED_AT_MINTED, reason, next_action=next_action) and sizing:
        _spool_retry(root, run_id, sizing)


def _same_reason_earlier(root: Path, run_id: str) -> Optional[str]:
    """The earlier run id when `run_id`'s lineage already halted twice on the same unmet rows
    (`refire_noop.same_reason_rehalt`), else None. Never raises."""
    try:
        from coordinator_core.ops.dispatch_emit.refire_noop import same_reason_rehalt

        return same_reason_rehalt(root, run_id)
    except Exception:  # noqa: BLE001 -- an unreadable lineage leaves the single-retry bound in force
        return None


def _same_reason_exit(run_id: str, earlier: str) -> dict:
    """The exit `next_action` of an abandonment whose lineage re-halted on the same reason: a fixer leg or
    the owner of the blocking rows, never a refire."""
    from coordinator_core.ops.dispatch_emit import halt_refire

    return halt_refire.exit_next_action(
        reason=(
            f"same_reason_rehalt: runs {earlier} and its resume halted on the same blocking rows with no change; "
            "a refire re-halts identically"
        ),
        route=halt_refire.ROUTE_REVISE,
        call=(
            f"workflow.revise run_id={run_id} "
            f"note=\"same_reason_rehalt of {earlier}: route the blocking rows to a fixer leg or their owner_route\""
        ),
    )


def _retry_spent(root: Path, run_id: str) -> bool:
    """True when this run or a `resumed_from` ancestor already carries `ABANDON_RETRY_FILE`: its sizing's one
    retry of the lineage is used."""
    seen: set = set()
    cur: Optional[str] = run_id
    for _ in range(16):
        if not (isinstance(cur, str) and safe_id(cur)) or cur in seen:
            return False
        seen.add(cur)
        if (record_dir(root, cur) / ABANDON_RETRY_FILE).exists():
            return True
        cur = _run_json(root, cur).get("resumed_from")
    return False


def retry_pending(root: Path, run_id: str) -> bool:
    """True when the run's abandon retry was spooled and its spool entry is still queued or claimed."""
    from coordinator_core.ask_spool import record

    data = _read_json(record_dir(root, run_id) / ABANDON_RETRY_FILE)
    spool_id = data.get("spool_id")
    if not isinstance(spool_id, str) or not spool_id:
        return False
    return any(
        os.path.exists(record.entry_path(str(root), spool_id, suffix))
        for suffix in (record.PENDING_SUFFIX, record.CLAIMED_SUFFIX)
    )


def _spool_retry(root: Path, run_id: str, sizing_rel: str) -> bool:
    """Spool one engine-ask refire of the abandoned run, once per sizing per run lineage; True when spooled.
    Records `ABANDON_RETRY_FILE` first so a second abandonment of the run or its descendant never spools again.
    Best effort: a failure leaves the halt marker's refire `next_action` as the way forward."""
    import time

    try:
        from coordinator_core.ops.dispatch_emit import auto_resume_gate

        if auto_resume_gate.held(root, run_id) or auto_resume_gate.barred(root, run_id):
            return False
        if _retry_spent(root, run_id) or _sizing_refusal(root, run_id) is not None:
            return False
        from coordinator_core.ask_spool import record as spool
        from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG, read_run_stage

        session = (read_run_stage(root, run_id) or {}).get("session_id")
        session = session if isinstance(session, str) and session else "abandon-retry"
        payload = {
            "tool_name": "Workflow",
            "tool_input": {
                "name": "coordinator:engine-ask",
                "args": {"sizing": sizing_rel, RESUME_RUN_ID_ARG: run_id, "repo": str(Path(root).resolve())},
            },
        }
        tool_use_id = f"abandon-retry-{run_id}"
        payload.update(session_id=session, tool_use_id=tool_use_id)
        spool_id, created = spool.spool_ask(
            str(root), json.dumps(payload, sort_keys=True).encode("utf-8"), session_id=session,
            tool_use_id=tool_use_id, reason="abandoned at minted: one retry",
        )
        rdir = record_dir(root, run_id)
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / ABANDON_RETRY_FILE).write_text(
            json.dumps({"spool_id": spool_id, "sizing_rel": sizing_rel, "spooled_at": time.time()}),
            encoding="utf-8",
        )
        return created
    except Exception:  # noqa: BLE001 -- the halt record's next_action still names the refire
        logging.getLogger(__name__).warning("run %s: abandon retry not spooled", run_id)
        return False


def _sizing_refusal(root: Path, run_id: str) -> Optional[str]:
    """The refusal text when the run's `resume.json` `gate_verdict.halt.kind` is `SizingFireRefused`, else
    None. An absent, unreadable or differently-shaped record is None; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit.halt_resume_record import RESUME_FILE

        verdict = _read_json(record_dir(root, run_id) / RESUME_FILE).get("gate_verdict")
        halt = verdict.get("halt") if isinstance(verdict, dict) else None
        if not isinstance(halt, dict) or halt.get("kind") != SIZING_REFUSAL_KIND:
            return None
        reason = halt.get("reason")
        return reason if isinstance(reason, str) and reason.strip() else "the fire was refused at sizing"
    except Exception:  # noqa: BLE001 -- an unreadable record names no refusal
        return None


def _halt_sizing_refused(root: Path, run_id: str, refusal: str) -> None:
    """`_halt_run` for a fire refused at sizing: terminal, the refusal as `reason` and as an exit
    `next_action` for the EM. Never queues a refire or an abandon retry."""
    from coordinator_core.ops.dispatch_emit import halt_refire

    reason = f"sizing refused the fire: {refusal}"
    _halt_run(
        root, run_id, SIZING_REFUSED, reason,
        next_action=halt_refire.exit_next_action(
            reason=reason,
            route=halt_refire.ROUTE_REVISE,
            call=f"workflow.revise run_id={run_id} note=\"resolve the sizing refusal, then re-fire\"",
        ),
    )


def _halt_wall_timeout(root: Path, run_id: str, elapsed: float) -> None:
    """`_halt_run` for a run alive `elapsed` seconds, over `RUN_WALL_TIMEOUT_SECONDS`."""
    _halt_run(
        root, run_id, WALL_TIMEOUT,
        f"wall timeout: run alive {int(elapsed)}s, over the {RUN_WALL_TIMEOUT_SECONDS}s run wall timeout; "
        "Instead: refire to resume (the wall re-arms at the resume's stage stamp)",
    )


def _halt_run(root: Path, run_id: str, halted: str, reason: str, next_action: Optional[dict] = None) -> bool:
    """Record the terminal `halted` outcome `halted` with `reason` (and a refire `next_action` when given), so
    `_halted` sees it and the firing EM finds a halt record, and append a halt notice for the run's session.
    Best effort: a failed write leaves the run merely released and returns False."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        halted_run.write_halt_marker(
            record_dir(root, run_id),
            halted=halted,
            sizing_rel=record_sizing_rel(root, run_id) or None,
            reason=reason,
            next_action=next_action,
        )
    except Exception:  # noqa: BLE001 -- the release does not depend on the record
        logging.getLogger(__name__).warning("run %s: %s halt record not written", run_id, halted)
        return False
    try:
        from coordinator_core.ask_spool import notice
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        sid = (read_run_stage(root, run_id) or {}).get("session_id")
        if isinstance(sid, str) and sid:
            notice.append_halt_notice(str(root), sid, run_id, halted, reason)
            home = notice.session_home_repo(sid)
            if home and os.path.normcase(os.path.normpath(home)) != os.path.normcase(os.path.normpath(str(root))):
                notice.append_halt_notice(home, sid, run_id, halted, reason)
    except Exception:  # noqa: BLE001 -- the release does not depend on the notice
        logging.getLogger(__name__).warning("run %s: %s halt notice not written", run_id, halted)
    return True


def _live_peer_run(
    root: Path, record: dict, exclude_session: str, cwd: Optional[str], minted_before: Optional[tuple] = None,
) -> bool:
    """True when a held `record` is a live peer's run: fresh (claimed records included), a
    non-empty `session_id` other than `exclude_session` that is `touch_record.session_live`, not
    halted, not landed, not stale at stage `minted` or `staged` (`_stale_at_minted`,
    `_stale_at_staged`; such a run is halted here), not past `RUN_WALL_TIMEOUT_SECONDS` of
    `_past_wall_timeout` (halted here too, whatever its activity),
    not minted with an unproven runner (`warp_live.runner_unproven`; resumable, not held),
    and (when given) strictly senior to `minted_before=(minted_at, run_id)`. Inside a `call_io_scope`
    the record-reading tail is answered once per run and `cwd`: the landing's several claim scans
    weigh each sibling run once."""
    from coordinator_core.git import call_io_scope

    sid = record.get("session_id")
    run_id = record["run_id"]
    if not isinstance(sid, str) or not sid or sid == exclude_session or not run_token._fresh(record):
        return False
    if minted_before is not None and (record["minted_at"], run_id) >= tuple(minted_before):
        return False
    return call_io_scope.memo(
        "wrd.live_peer_run", repr((str(root), run_id, sid, cwd)), lambda: _live_peer_tail(root, run_id, sid, cwd),
    )


def _live_peer_tail(root: Path, run_id: str, sid: str, cwd: Optional[str]) -> bool:
    """The record-reading tail of `_live_peer_run`; a SizingFireRefused run is halted before the stale and wall branches."""
    token = _TAIL_STAGES.set({})
    try:
        return _live_peer_checks(root, run_id, sid, cwd)
    finally:
        _TAIL_STAGES.reset(token)


def _live_peer_checks(root: Path, run_id: str, sid: str, cwd: Optional[str]) -> bool:
    from coordinator_core.session import touch_record

    if _halted(root, run_id, include_superseded=True) or _landed(root, run_id):
        return False
    if not touch_record.session_live(sid, cwd):
        # trap: a minted run whose owner session is gone is reaped here too; gated on the live session it never aged out.
        if _stale_at_minted(root, run_id):
            _halt_abandoned(root, run_id)
        return False
    refusal = _sizing_refusal(root, run_id)
    if refusal is not None:
        _halt_sizing_refused(root, run_id, refusal)
        return False
    if _stale_at_minted(root, run_id):
        _halt_abandoned(root, run_id)
        return False
    if _stale_at_staged(root, run_id):
        _halt_abandoned(root, run_id, "staged")
        return False
    elapsed = _past_wall_timeout(root, run_id)
    if elapsed is not None:
        _halt_wall_timeout(root, run_id, elapsed)
        return False
    from coordinator_core import warp_live

    return not warp_live.runner_unproven(root, run_id)


def live_record_dir_owners(
    repo_root: Path, paths: Iterable[str], *, exclude_session: str, cwd: Optional[str] = None,
) -> dict:
    """`{path: sorted peer session ids}` for each of `paths` under a run's record dir
    (`RECORD_DIR_ROOT/<run_id>/...`) whose run is held by a live peer (`_live_peer_run`).

    Paths outside a record dir, runs held by `exclude_session`, and unheld runs are absent.
    One token-dir listing, no spawn."""
    root = Path(repo_root)
    prefix = RECORD_DIR_ROOT + "/"
    by_run: dict = {}
    for path in (_norm(p) for p in paths if p):
        if path.startswith(prefix):
            run_id = path[len(prefix):].split("/", 1)[0]
            if run_id:
                by_run.setdefault(run_id, []).append(path)
    owners: dict = {}
    if not by_run:
        return owners
    for record in run_token.held_records(root):
        run_id = record["run_id"]
        if run_id in by_run and _live_peer_run(root, record, exclude_session, cwd):
            for path in by_run[run_id]:
                owners.setdefault(path, set()).add(record["session_id"])
    return {p: sorted(s) for p, s in owners.items()}


def _run_json(root: Path, run_id: str) -> dict:
    """A run's `run.json` from its record dir, else from `RUN_DIR_ROOT/<run_id>`: an in-flight run's
    record dir can already exist under `state/warp` (a usage record) while its `run.json` is still in scratch."""
    for base in (RECORD_DIR_ROOT, RUN_DIR_ROOT):
        data = _read_json(Path(root) / base / run_id / "run.json")
        if data:
            return data
    return {}


def _lineage_sizing(root: Path, run_id: str) -> str:
    value = _run_json(root, run_id).get("sizing_rel")
    return _norm(value) if isinstance(value, str) else ""


def _own_lineage(root: Path, run_id: Optional[str]) -> tuple:
    """`(sizing_rel, resumed_from predecessor run ids)` of `run_id`; `("", frozenset())` when the run has no
    sizing, so no predecessor can match. The chain walk is cycle-safe and capped at `CARRIED_HOP_CAP`."""
    if run_id is None or not safe_id(run_id):
        return "", frozenset()
    sizing = _lineage_sizing(root, run_id)
    if not sizing:
        return "", frozenset()
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    chain: list = []
    cur = run_id
    for _ in range(rl.CARRIED_HOP_CAP):
        prev = _run_json(root, cur).get(rl.RESUMED_FROM_FIELD)
        if not (isinstance(prev, str) and safe_id(prev)) or prev == run_id or prev in chain:
            break
        chain.append(prev)
        cur = prev
    return sizing, frozenset(chain)


def chain_ancestors(root: Path, run_id: Optional[str]) -> frozenset:
    """Run ids reached from `run_id` by transitive `run.json` `chain_parent` links (the chained_from lineage),
    excluding `run_id`. The walk is cycle-safe, capped at `ask_contract._LINEAGE_MAX_DEPTH`, and stops at the
    first non-string or unsafe id. The one chain-ancestor walk every exemption reads."""
    if not isinstance(run_id, str) or not safe_id(run_id):
        return frozenset()
    from coordinator_core.ops.dispatch_emit.ask_contract import _LINEAGE_MAX_DEPTH

    chain: list = []
    cur = run_id
    for _ in range(_LINEAGE_MAX_DEPTH):
        parent = _run_json(root, cur).get("chain_parent")
        if not (isinstance(parent, str) and safe_id(parent)) or parent == run_id or parent in chain:
            break
        chain.append(parent)
        cur = parent
    return frozenset(chain)


_SCOPE_PEERS: ContextVar[Optional[tuple]] = ContextVar("warp_run_deliverable_scope_peers", default=None)


def _scoped_peer_views() -> Optional[dict]:
    """The per-land_run-scope `{view key: peer view}` memo; None outside a `land_deadline.scope`. Keyed by
    the scope's deadline value, so a new scope starts empty and nothing is held across scopes."""
    from coordinator_core.ops.dispatch_emit import land_deadline

    deadline = land_deadline._DEADLINE.get()
    if deadline is None:
        return None
    held = _SCOPE_PEERS.get()
    if held is None or held[0] != deadline:
        held = (deadline, {})
        _SCOPE_PEERS.set(held)
    return held[1]


def may_skip_unweighed(run_id: str) -> bool:
    """True when `run_id`'s id stamp is at most `RUN_WALL_TIMEOUT_SECONDS` old. Only such a run may be left out
    of a path-selected claim scan unweighed: weighing is what halts an older or unstamped one."""
    import time

    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    stamp = halted_withheld_index._stamp_ns(run_id)
    return stamp is not None and time.time_ns() - stamp <= RUN_WALL_TIMEOUT_SECONDS * 1_000_000_000


def _claim_covers(path: str, declared, prefixes, own_exact) -> bool:
    """Whether a run declaring `declared` and `prefixes` claims `path` against a run naming `own_exact` exactly."""
    return path in declared or (
        path not in own_exact and any(path.startswith(pre + "/") or path == pre for pre in prefixes)
    )


def _records_claiming(root: Path, wanted: frozenset, own_exact: frozenset) -> tuple:
    """`(rows, narrowed)`: the `run_token.held_records` rows that can claim a path of `wanted`, and whether any run
    was left out. A run younger than the wall timeout whose valid claim row is readable and names none of them is
    dropped with no record of it opened."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    keep: set = set()
    dropped = False
    with contextlib.nullcontext() if call_io_scope.scope_open() else call_io_scope.call_io_scope():
        for run_id in run_token.held_run_ids(root):
            if may_skip_unweighed(run_id):
                row = halted_withheld_index.claim_footprint(root, run_id, live=True)
                if row is not None and not row["u"]:
                    declared = set(row["p"])
                    if not any(_claim_covers(p, declared, row["x"], own_exact) for p in wanted):
                        dropped = True
                        continue
            keep.add(run_id)
    halted_withheld_index.claims_flush(root)
    if not dropped:
        return run_token.held_records(root), False
    return (run_token.held_records_for(root, run_ids=frozenset(keep)) if keep else []), True


def _peer_view(
    root: Path, exclude_session: str, cwd: Optional[str], minted_before: Optional[tuple], exclude_run: Optional[str],
    wanted: Optional[frozenset] = None,
) -> Optional[list]:
    """`[(minted_at, run_id, session_id, declared_set, prefixes, withheld)]` per live peer run, in
    `held_records` order; None when a live peer's declaration is unreadable (contest unknown).
    With `wanted`, runs that cannot claim one of those paths may be absent (`_records_claiming`).
    Inside a `land_deadline.scope` it is built once per argument tuple, so the land_run's several claim
    readers share one token pass and one verdict, manifest and withheld read per run."""
    views = _scoped_peer_views()
    key = (str(root), exclude_session, cwd, None if minted_before is None else tuple(minted_before), exclude_run)
    if views is not None:
        for held in ((key, None), (key, wanted)):
            if held in views:
                return views[held]
    if wanted is None:
        records, narrowed = run_token.held_records(root), False
    else:
        own_exact = frozenset(_manifest_declared(exclude_run, root)[0]) if exclude_run else frozenset()
        records, narrowed = _records_claiming(root, wanted, own_exact)
    view = _build_peer_view(root, exclude_session, cwd, minted_before, exclude_run, records)
    if views is not None:
        views[(key, wanted if narrowed else None)] = view
    return view


def _build_peer_view(
    root: Path, exclude_session: str, cwd: Optional[str], minted_before: Optional[tuple], exclude_run: Optional[str],
    records: list,
) -> Optional[list]:
    own_sizing, predecessors = _own_lineage(root, exclude_run)
    ancestors = chain_ancestors(root, exclude_run)
    view: list = []
    for record in records:
        run_id = record["run_id"]
        if exclude_run is not None and run_id == exclude_run:
            continue
        if run_id in ancestors:
            continue
        if not _live_peer_run(root, record, exclude_session, cwd, minted_before):
            continue
        if run_id in predecessors and _lineage_sizing(root, run_id) == own_sizing:
            continue
        if resumed_run_released(root, run_id, exclude_run):
            continue
        declared, prefixes, unreadable = _manifest_declared(run_id, root)
        if unreadable and not declared and not prefixes:
            logging.getLogger(__name__).warning("live run %s: unreadable write declaration", run_id)
            return None
        view.append(
            (record["minted_at"], run_id, record.get("session_id"), frozenset(declared), prefixes, _withheld_paths(root, run_id))
        )
    return view


def _live_claim_scan(
    repo_root: Path,
    paths: Iterable[str],
    exclude_session: str,
    cwd: Optional[str],
    minted_before: Optional[tuple],
    exclude_run: Optional[str],
) -> Optional[dict]:
    """`{path: [(minted_at, run_id, session_id)]}` oldest first; None when contest unknown.
    The single token pass behind both claim readers; filters as `live_run_write_claims`."""
    root = Path(repo_root)
    wanted = {_norm(p) for p in paths if p}
    wanted.discard("")
    claims: dict = {}
    if not wanted:
        return claims
    view = _peer_view(root, exclude_session, cwd, minted_before, exclude_run, frozenset(wanted))
    if view is None:
        return None
    # A peer's bare prefix (`writes_under`, as wide as `coordinator_core/`) never holds a path the
    # asking run names exactly: it would strand that run's own written files at checkpoint and empty
    # its review prep, for the peer token's whole TTL. An exact peer declaration still holds.
    own_exact = set(_manifest_declared(exclude_run, root)[0]) if exclude_run else set()
    for minted_at, run_id, sid, declared_set, prefixes, withheld in view:
        for path in wanted - withheld:
            if _claim_covers(path, declared_set, prefixes, own_exact):
                claims.setdefault(path, []).append((minted_at, run_id, sid))
    for entries in claims.values():
        entries.sort()
    return claims


def live_run_write_claims(
    repo_root: Path,
    paths: Iterable[str],
    *,
    exclude_session: str,
    cwd: Optional[str] = None,
    minted_before: Optional[tuple] = None,
    exclude_run: Optional[str] = None,
) -> Optional[dict]:
    """`{path: sorted peer session ids}` for each of `paths` a live peer run declares it writes.

    A peer run is a held token (`run_token.held_records`, listed once) that is fresh, whose
    non-empty `session_id` differs from `exclude_session` and is `touch_record.session_live`.
    `exclude_run` skips that run id before any other test, each run in its `resumed_from` chain
    whose record names the same non-empty `sizing_rel` (a predecessor fire; a concurrent sibling of the
    same sizing still holds, and touch claims are not read here), and each chain ancestor
    (`chain_ancestors`: its transitive `chain_parent` links). `minted_before=(minted_at, run_id)`
    keeps only strictly senior runs. A path matches a declared path or sits under a declared
    prefix, unless the run recorded it with `workflow.revise withhold_paths`. Returns None (contest unknown) when a live peer's declaration is unparseable and
    yields no usable paths; {} when nothing is declared."""
    scan = _live_claim_scan(repo_root, paths, exclude_session, cwd, minted_before, exclude_run)
    if scan is None:
        return None
    return {p: sorted({sid for _, _, sid in e}) for p, e in scan.items()}


def halted_run_write_claims(
    repo_root: Path,
    paths: Iterable[str],
    *,
    exclude_run: Optional[str],
    now: Optional[float] = None,
    own_plan: Optional[str] = None,
    dirty=None,
    attributable=None,
) -> Optional[dict]:
    """`{path: sorted halted run ids}` for each of `paths` a halted, unresumed run's halt record
    names as withheld, plus (when `dirty`, a no-arg callable returning the set of paths dirty in
    the tree, is given) each path its manifest declares that is dirty now and carries hunks
    attributable to that run (`attributable(run_id, paths) -> held subset`, default a lazily built
    `halted_hunk_attribution.reader`). `dirty` is called at most
    once per call, and only when an unreleased halted run declares a candidate; a halted run that
    withheld nothing and left nothing dirty holds nothing.

    The withheld set is `halted_hold_release.held_paths(root, run_id, exclude_run, own_plan)`: empty
    for a run it frees (superseded sizing, same sizing/deliverable as `exclude_run`, or `own_plan`
    landing), so a freed run claims nothing from its record either.

    Only record dirs whose run-id stamp is within `run_token.TTL_SECONDS` of `now` are read; a name
    with no stamp, or an older one, costs no IO. `exclude_run` is skipped. No session filter."""
    import time

    from coordinator_core.ops.dispatch_emit import halted_hold_release, halted_holder_lookup, halted_run, stopped_runs

    root = Path(repo_root)
    wanted = {_norm(p) for p in paths if p}
    wanted.discard("")
    claims: dict = {}
    if not wanted:
        return claims
    moment = time.time() if now is None else now
    with halted_hold_release.blob_scope(root):
        # The lookup judges a run's age by the wall clock, so a caller's own `now` takes the full scan.
        named = halted_holder_lookup.candidates(root, wanted, recent=True) if now is None else None
        if named is None:
            try:
                with os.scandir(root / RECORD_DIR_ROOT) as entries:
                    names = sorted(e.name for e in entries if e.is_dir())
            except OSError:
                return claims
        else:
            names = sorted(n for n in named if os.path.isdir(root / RECORD_DIR_ROOT / n))
        return _halted_claims(
            root, wanted, names, exclude_run, moment, own_plan, dirty, attributable, halted_hold_release, stopped_runs,
        )


def _index_clear(root: Path, run_id: str, wanted: set) -> bool:
    """True when `run_id`'s fresh `halted_withheld_index` entry shows neither its withheld paths nor its
    declared footprint cover any of `wanted`, and it left no `commit-request.txt` (the footprint the entry
    does not carry): such a run claims none of them, so its marker is never opened. Absent, stale or
    covering entries are False, and the caller reads the marker."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import run_ownership

    try:
        entry = _fresh_entry(root, run_id)
        if entry is None or call_io_scope.read_bytes(root / RUN_DIR_ROOT / run_id / COMMIT_REQUEST_FILE) is not None:
            return False
    except (OSError, ValueError):
        return False
    return not any(run_ownership._covers(w, c) for w in (*entry.paths, *entry.declared) for c in wanted)


def _halted_claims(
    root: Path, wanted: set, names: list, exclude_run: Optional[str], moment: float, own_plan: Optional[str],
    dirty, attributable, halted_hold_release, stopped_runs,
) -> dict:
    """`halted_run_write_claims` body, run inside one `halted_hold_release.blob_scope` whose blobs are
    prefetched for every in-window halted run in a single git spawn."""
    from coordinator_core.ops.dispatch_emit import halted_run

    claims: dict = {}
    halted_ids = []
    for run_id in names:
        if exclude_run is not None and run_id == exclude_run:
            continue
        stamp = stopped_runs._stamp_epoch(run_id)
        if stamp is None or moment - stamp > run_token.TTL_SECONDS:
            continue
        if _index_clear(root, run_id, wanted):
            continue
        if _halted(root, run_id):
            halted_ids.append(run_id)
    markers: dict = {}

    def strict_marker(run_id: str):
        # One parse per run for this pass; UnreadableHaltRecord is not cached, it re-raises.
        if run_id not in markers:
            markers[run_id] = halted_run.read_strict_run(record_dir(root, run_id))
        return markers[run_id]

    plans = []
    for run_id in halted_ids:
        try:
            rdir = record_dir(root, run_id)
            marker = strict_marker(run_id)
        except Exception:  # noqa: BLE001 -- unreadable record: read (and held) on demand
            continue
        if marker is not None:
            plans.append((rdir, marker))
    halted_hold_release.prefetch_kept_blobs(root, plans)
    for run_id in halted_ids:
        try:
            if _fresh_entry(root, run_id) is None:
                strict_marker(run_id)
        except halted_run.UnreadableHaltRecord as exc:
            for path in wanted:
                claims.setdefault(path, set()).add(exc.reason)
            continue
        held = set(halted_hold_release.held_paths(root, run_id, exclude_run, own_plan))
        freed: set = set()
        if held & wanted:
            try:
                rdir = record_dir(root, run_id)
                marker = strict_marker(run_id)
                if marker is not None:
                    freed = {_norm(p) for p in halted_hold_release.kept_at_head_paths(root, rdir, marker)}
            except Exception:  # noqa: BLE001 -- unreadable record: nothing freed, the hold stands
                freed = set()
            held = held - freed
        if dirty is not None:
            declared, prefixes, _unreadable = _manifest_declared(run_id, root)
            if declared or prefixes:
                declared_set = set(declared)
                hot = [p for p in wanted if p not in held and p not in freed and (
                    p in declared_set or any(p == pre or p.startswith(pre + "/") for pre in prefixes))]
                if hot:
                    if attributable is None:
                        from coordinator_core.ops.dispatch_emit import halted_hunk_attribution

                        attributable = halted_hunk_attribution.reader(root, exclude_run, landing_plan=own_plan)
                    held = held | attributable(run_id, (set(hot) & dirty()) - held)
        for path in wanted & held:
            claims.setdefault(path, set()).add(run_id)
    return {p: sorted(s) for p, s in claims.items()}


def halted_withheld_paths(root: Path, run_id: str) -> set:
    """Normalized paths a halted run's marker records as withheld (hunks it left in the tree);
    empty when the marker has none or is absent; `UnreadableHaltRecord` when it is corrupt."""
    from coordinator_core.ops.dispatch_emit import halted_run

    withheld = halted_run.halted_withheld_strict(record_dir(root, run_id))
    return {n for n in (_norm(p) for p in withheld) if n}


def write_reconciled(run_dir: Path, sizing_rel: str, deliverable_id: str, shas: Iterable[str]) -> Path:
    """Write the run-local terminal marker naming the commits that shipped the run by hand."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    target = Path(run_dir) / RECONCILED_FILE
    body = {"sizing_rel": _norm(sizing_rel), "deliverable_id": deliverable_id, "shas": list(shas)}
    atomic_write_bytes(target, json.dumps(body, sort_keys=True).encode("utf-8"), preserve_mode=False)
    return target
