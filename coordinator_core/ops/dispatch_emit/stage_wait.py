"""Bounded stage wait records: a stage whose writes overlap only live engine runs parks here instead of ending.

One record per parked run, `<run-token home>/coordinator-warp-stage-waits/<run_id>.json`, beside the
run-token records (home from `run_token._record_home`). The blocker's own `run_token.consume` (landed)
or `run_token.discard` (released or abandoned) calls `wake_on_end`; no poll, sleep or watcher exists.
`release` restores a claimed record and is not an end.

Resume route (the C0 spike; C2's premise). A woken stage is resumed by the ask spool, not inside the
blocker's op. `wake_on_end` only flips the record, sends the start notice and returns the waiter
(enqueue-only, 0 spawns). The caller then queues the refire the EM runs by hand today, an
`engine-ask {"sizing": <rel>, "resume_run_id": <waiter run_id>}` payload, with
`ask_spool.record.spool_ask`; `ask_spool.drain.run` mints it through `submit_engine_ask.evaluate`,
whose resume branch (`_resume_run_id`, `halted_run_to_resume`) re-stages the run. No new op-catalog op.
`run_token._wake_stage_waiters` only spools; it starts no drain (a spawn on the blocker's op), so the
refire waits for the warm server's own drain (`warm/server.py :: _DrainTrigger.maybe_drain`).
Trap: `ask_spool.drain._live_token_run` treats a `run:<id>` entry whose run still holds a live token as
  already minted (coalesced), so the parked stager's token must be gone before its refire drains.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Collection, Iterable, Mapping, Optional

BLOCKER_KINDS = ("run_end", "run_landed", "file_state", "oracle_check", "remote_run", "commit_landed")
RESUME_ACTIONS = ("refire", "close_landed", "notify")
ON_BLOCKER_DEAD = ("surface", "proceed")

#: Default policy for a blocker whose owner is gone. An explicit surface policy can hold the waiter.
DEAD_POLICY = "proceed"

#: Source tag of the spool entries `resume_halted_holders` writes.
HOLDER_SOURCE = "stage-wait-holder"

#: Seconds a parked stage may wait for its blockers; past it the baseline refusal applies.
STAGE_WAIT_DEADLINE_S = 7200.0

_END_KINDS = ("run_end", "run_landed")
_DIR = "coordinator-warp-stage-waits"
_STARTED_SUFFIX = ".started"
_LOCK_SUFFIX = ".lock"
_LOCK_STALE_S = 5.0
_LOCK_SPIN_S = 2.0
_lock = threading.Lock()


@contextlib.contextmanager
def _record_lock(path: Path):
    """Cross-process exclusion for one record's read-modify-write: an O_EXCL lock file beside it.

    A lock older than `_LOCK_STALE_S` is a dead holder's and is stolen; past `_LOCK_SPIN_S` the
    caller proceeds unlocked rather than deadlock."""
    lock_path = path.with_suffix(_LOCK_SUFFIX)
    held = False
    end = time.monotonic() + _LOCK_SPIN_S
    while True:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            os.close(os.open(str(lock_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            held = True
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > _LOCK_STALE_S:
                    lock_path.unlink()
                    continue
            except OSError:
                continue
        except OSError:
            break
        if time.monotonic() >= end:
            break
        time.sleep(0.005)
    try:
        yield
    finally:
        if held:
            try:
                lock_path.unlink()
            except OSError:
                pass


def _wait_dir(root: Path) -> Optional[Path]:
    from coordinator_core.ops.dispatch_emit import run_token

    home = run_token._record_home(Path(root))
    return None if home is None else home / _DIR


def _path(root: Path, run_id: str) -> Optional[Path]:
    from coordinator_core.ops.dispatch_emit import run_token

    directory = _wait_dir(root)
    if directory is None or not run_token._RUN_ID_RE.match(run_id or ""):
        return None
    return directory / f"{run_id}.json"


def _write(path: Path, record: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, json.dumps(record, sort_keys=True).encode("utf-8"), preserve_mode=False)


def read(root: Path, run_id: str) -> Optional[dict]:
    """The run's wait record, or None when it is absent, malformed or unreadable.

    A run with no record file whose `halted.json` is a `parked` halt naming `waits_on` run ids reads as a
    `legacy_marker` record (`_legacy_wait`)."""
    path = _path(root, run_id)
    if path is None:
        return None
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _legacy_wait(root, run_id)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    record["typed_blockers"] = typed_blockers(record)
    record["on_blocker_dead"] = DEAD_POLICY
    return record


def _legacy_wait(root: Path, run_id: str) -> Optional[dict]:
    """The wait a legacy `parked` halt marker stands for: `halted.json` is `halted`/`parked` with a non-empty
    `waits_on` list of run ids and no wait record file exists. A `run_end` blocker per id, `writes` from the
    run's manifest footprint, `parked_at` the marker's mtime, a rolling deadline, `legacy_marker: true`. None
    for any other marker, a `{stop_after: plan}` park, or an unreadable one. Writes nothing."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, HALT_WAITS_ON_FIELD, record_dir
    from coordinator_core.ops.dispatch_emit.halted_withheld_index import _manifest_declared

    try:
        rdir = record_dir(root, run_id)
        marker = halted_run.read_strict(rdir)
        if not marker or marker.get("status") != halted_run.STATUS_HALTED or marker.get("halted") != HALT_PARKED:
            return None
        waits = marker.get(HALT_WAITS_ON_FIELD)
        refs = sorted({w for w in waits if isinstance(w, str) and w}) if isinstance(waits, list) else []
        if not refs:
            return None
        parked_at = (rdir / halted_run.HALTED_FILE).stat().st_mtime
        writes = sorted(w for w in _manifest_declared(rdir) if isinstance(w, str))
    except (OSError, ValueError):
        return None
    record = {
        "run_id": run_id,
        "blockers": refs,
        "typed_blockers": [{"kind": "run_end", "ref": ref} for ref in refs],
        "resume_action": RESUME_ACTIONS[0],
        "on_blocker_dead": DEAD_POLICY,
        "writes": writes,
        "session_id": "",
        "parked_at": parked_at,
        "deadline": time.time() + STAGE_WAIT_DEADLINE_S,
        "started": False,
        "last_activity": {},
        "legacy_marker": True,
    }
    if isinstance(marker.get("sizing_rel"), str) and marker["sizing_rel"]:
        record["sizing_rel"] = marker["sizing_rel"]
    return record


def iso_utc(epoch: float) -> str:
    """`epoch` seconds as an ISO-8601 UTC stamp, second resolution (`2026-11-13T12:21:04Z`)."""
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalise_blocker(blocker: object) -> Optional[dict]:
    """A string is a `run_end` blocker on that run id; a mapping keeps its extra keys. None when unusable."""
    if isinstance(blocker, str):
        return {"kind": "run_end", "ref": blocker} if blocker else None
    if isinstance(blocker, Mapping):
        ref = blocker.get("ref")
        if not isinstance(ref, str) or not ref:
            return None
        kind = blocker.get("kind", "run_end")
        if kind not in BLOCKER_KINDS:
            raise ValueError(f"stage_wait: unknown blocker kind {kind!r}; one of {BLOCKER_KINDS}")
        return {**blocker, "kind": kind, "ref": ref}
    return None


def typed_blockers(record: Mapping) -> list[dict]:
    """The record's blockers as `{kind, ref, ...}` objects; a legacy string-only record reads as `run_end`."""
    typed = record.get("typed_blockers")
    if isinstance(typed, list):
        return [b for b in typed if isinstance(b, dict) and b.get("ref")]
    out = [_normalise_blocker(b) for b in record.get("blockers") or ()]
    return [b for b in out if b is not None]


def _landed_cleared(root: Path, ref: str) -> bool:
    """True when `blocker_check` finds the `run_landed` blocker's landed marker sha; a failing check is not cleared."""
    # trap: blocker_check imports stage_wait at module level, so this import stays lazy.
    from coordinator_core.ops.dispatch_emit import blocker_check

    try:
        return blocker_check.evaluate(Path(root), {"kind": "run_landed", "ref": ref}).cleared
    except Exception:
        return False


def park(
    root: Path,
    run_id: str,
    blockers: Iterable[object],
    writes: Iterable[str],
    *,
    session_id: str = "",
    now: Optional[float] = None,
    last_activity: Optional[Mapping[str, float]] = None,
    sizing_rel: str = "",
    reason: str = "",
    resume_action: Optional[str] = None,
    on_blocker_dead: Optional[str] = None,
    overlaps: Optional[Mapping[str, Iterable[str]]] = None,
) -> Optional[dict]:
    """Write the run's one wait record naming `blockers`; None when no record home or run id resolves.

    A blocker is a run-id string (a `run_end` blocker) or a `{kind, ref, ...}` mapping with `kind` in
    `BLOCKER_KINDS`. The record keeps `typed_blockers` (the objects) and `blockers` (their refs, for
    readers that test run-id membership). `resume_action` (`RESUME_ACTIONS`, default `refire`) and
    `on_blocker_dead` (a value of `ON_BLOCKER_DEAD`, validated, always stored as `proceed`) are record-level;
    a repeat park that omits `resume_action` keeps the prior value.

    A repeat park of a still-waiting run replaces the blocker set and keeps the first deadline, so
    re-attempts never extend the bound. `session_id` receives the start notice. `last_activity` maps a
    blocker ref to its last-activity epoch; the record carries it as ISO UTC under `last_activity`, so a
    reader tells a live blocker from a dead one without the stage stamp. `sizing_rel` is the refire's
    sizing when the waiter's own token record is gone (a halted run discards it); `reason` tags a park
    that is not a stage-write overlap (`co-tenant-wait`, `verdict-pin-wait`). Both are omitted from the record when empty.
    `overlaps` (blocker ref -> overlapping paths) lands as `overlap` (first `OVERLAP_PATHS_SHOWN` paths and the count
    of the rest per blocker) and `overlap_note`, the text a halt reason appends."""
    path = _path(root, run_id)
    normalised = [n for n in (_normalise_blocker(b) for b in blockers) if n is not None]
    unique = {(b["kind"], b["ref"]): b for b in normalised}
    typed = [unique[key] for key in sorted(unique)]
    names = sorted({b["ref"] for b in typed})
    if path is None:
        return None
    if not typed:
        raise ValueError("stage_wait.park: blockers must be non-empty")
    for value, allowed, label in ((resume_action, RESUME_ACTIONS, "resume_action"), (on_blocker_dead, ON_BLOCKER_DEAD, "on_blocker_dead")):
        if value is not None and value not in allowed:
            raise ValueError(f"stage_wait.park: {label} {value!r} is not one of {allowed}")
    stamp = time.time() if now is None else now
    with _lock, _record_lock(path):
        prior = read(root, run_id)
        keep = prior is not None and not prior.get("started")
        record = {
            "run_id": run_id,
            "blockers": names,
            "typed_blockers": typed,
            "resume_action": resume_action or (prior or {}).get("resume_action") or RESUME_ACTIONS[0],
            "on_blocker_dead": DEAD_POLICY,
            "writes": sorted({w for w in writes if isinstance(w, str)}),
            "session_id": session_id,
            "parked_at": prior["parked_at"] if keep else stamp,
            "deadline": prior["deadline"] if keep else stamp + STAGE_WAIT_DEADLINE_S,
            "started": False,
            "last_activity": {b: iso_utc(last_activity[b]) for b in names if b in (last_activity or {})},
        }
        sizing_rel = sizing_rel or (prior or {}).get("sizing_rel") or ""
        reason = reason or (prior or {}).get("reason") or ""
        if sizing_rel:
            record["sizing_rel"] = sizing_rel
        if reason:
            record["reason"] = reason
        if overlaps:
            record["overlap"], record["overlap_note"] = overlap_summary(overlaps)
        record.update(_start_history(path, prior))
        _write(path, record)
    return record


def _start_history(path: Path, prior: Optional[dict]) -> dict:
    """What a repeat park keeps of the starts before it: `start_gen` (how many there were), `prior_start` (when the
    last one was) and `settled_start` (the start whose resume has finished, stamped by `_resume_stage_waiter`).

    invariant: a new park never starts under a marker that is already there. One the record does not count (left by
    an engine that kept no count, or by a start still being written) belongs to an earlier start, at its file time."""
    prior = prior or {}
    gen, last = int(prior.get("start_gen") or 0), prior.get("prior_start")
    if prior.get("started"):
        gen, last = gen + 1, prior.get("started_at") or 0.0
    while True:
        try:
            last = _claim_path(path, {"start_gen": gen}).stat().st_mtime
        except OSError:
            break
        gen += 1
    if not gen:
        return {}
    return {"start_gen": gen, "prior_start": last, "settled_start": prior.get("settled_start")}


#: Overlapping paths named per blocker in a park record and its reason.
OVERLAP_PATHS_SHOWN = 3


def overlap_summary(overlaps: Mapping[str, Iterable[str]]) -> tuple[dict, str]:
    """`({ref: {paths, more}}, note)`: per blocker the first `OVERLAP_PATHS_SHOWN` sorted paths and the count of the rest."""
    shown: dict = {}
    parts = []
    for ref in sorted(overlaps):
        paths = sorted({p for p in overlaps[ref] if isinstance(p, str)})
        head, more = paths[:OVERLAP_PATHS_SHOWN], max(0, len(paths) - OVERLAP_PATHS_SHOWN)
        shown[ref] = {"paths": head, "more": more}
        parts.append(f"{ref}: {', '.join(head)}" + (f" and {more} more" if more else ""))
    return shown, " (overlapping paths - " + "; ".join(parts) + ")"


def expired(root: Path, run_id: str, *, now: Optional[float] = None) -> bool:
    """True when the run's still-waiting record is past its deadline; no record or a started one is False."""
    record = read(root, run_id)
    if record is None or record.get("started"):
        return False
    stamp = time.time() if now is None else now
    return stamp >= float(record.get("deadline") or 0.0)


def clear(root: Path, run_id: str) -> None:
    """Remove the run's wait record and its start marker; a missing one is already clear."""
    path = _path(root, run_id)
    if path is None:
        return
    claims = [_claim_path(path, {"start_gen": gen}) for gen in range(int((read(root, run_id) or {}).get("start_gen") or 0) + 1)]
    for target in (path, *claims, path.with_suffix(_LOCK_SUFFIX)):
        try:
            target.unlink()
        except OSError:
            pass


def _notify_started(root: Path, record: dict) -> None:
    from coordinator_core.ask_spool import drain

    try:
        drain._notify(
            str(root),
            {"spool_id": f"stage-wait-{record['run_id']}", "session_id": record.get("session_id")},
            {"status": "started", "run_id": record["run_id"]},
        )
    except OSError:
        pass


def _claim_path(path: Path, record: Mapping) -> Path:
    """The start marker of the record's current park: `<run>.started`, then `<run>.<n>.started` after n starts.

    trap: a run woken once and parked again needs a marker of its own. With the first one still there no wake wins,
    and removing it would let a wake that is still queueing its refire be followed by a second."""
    gen = int(record.get("start_gen") or 0)
    return path.with_suffix(f".{gen}{_STARTED_SUFFIX}" if gen else _STARTED_SUFFIX)


def _claim_start(path: Path, record: Mapping) -> bool:
    """True for exactly one caller per park: the marker is created O_EXCL."""
    try:
        fd = os.open(str(_claim_path(path, record)), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        return False
    os.close(fd)
    return True


#: A start that never reported its resume finished (its process died) stops holding the next one after this.
START_SETTLE_S = 600.0


def _refire_queued(root: Path, run_id: str) -> bool:
    """True when the ask spool holds a refire of `run_id` that is not minted yet, whichever session queued it."""
    from coordinator_core.ask_spool import record as spool
    from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_RUN_ID_ARG

    base = spool.spool_dir(str(root))
    try:
        names = [n for n in os.listdir(base) if n.endswith((spool.PENDING_SUFFIX, spool.CLAIMED_SUFFIX))]
    except OSError:
        return False
    for name in names:
        try:
            _header, payload = spool.read_entry(os.path.join(base, name))
            args = json.loads(payload)["tool_input"]["args"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if isinstance(args, dict) and args.get(RESUME_RUN_ID_ARG) == run_id:
            return True
    return False


def _may_start(root: Path, path: Path, record: Mapping) -> bool:
    """False when this park's start is already claimed, or the start before this park has not finished its resume, or
    the refire it queued still waits in the ask spool: a second start would run the waiter twice."""
    if _claim_path(path, record).exists():
        return False
    if not record.get("start_gen"):
        return True
    last = record.get("prior_start") or 0.0
    if record.get("settled_start") != last and time.time() - float(last) < START_SETTLE_S:
        return False
    return not _refire_queued(root, record["run_id"])


def wake_on_end(root: Path, ended_run_id: str) -> list[dict]:
    """Drop `ended_run_id` from every waiter's blockers; return the waiters left with none, each once.

    A returned waiter's record is flipped to started and its session got one start notice; a second
    end event finds it started and returns nothing. Never raises for a bad record: it is skipped."""
    directory = _wait_dir(root)
    if directory is None:
        return []
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
    except OSError:
        return []
    woken: list[dict] = []
    for name in names:
        path = directory / name
        with _lock, _record_lock(path):
            record = _wake_one(root, path, ended_run_id)
        if record is not None:
            woken.append(record)
    return woken


def _wake_one(root: Path, path: Path, ended_run_id: str) -> Optional[dict]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("started"):
        return None
    from coordinator_core.ops.dispatch_emit import blocker_check

    typed = typed_blockers(record)
    hit = [
        b for b in typed
        if b["kind"] in _END_KINDS
        and (b["ref"] == ended_run_id or blocker_check.spool_minted_run(root, b["ref"]) == ended_run_id)
    ]
    if not hit:
        return None
    cleared = [b for b in hit if b["kind"] == "run_end" or _landed_cleared(root, ended_run_id)]
    if not cleared:
        return None
    return _drop_cleared(root, path, record, typed, cleared)


def _drop_cleared(root: Path, path: Path, record: dict, typed: list, cleared: list) -> Optional[dict]:
    """Remove `cleared` from the record's blockers; start the record when none are left and return it."""
    record.setdefault("recovery_blockers", typed)
    left = [b for b in typed if not any(b is c for c in cleared)]
    record["typed_blockers"] = left
    record["blockers"] = sorted({b["ref"] for b in left})
    if left:
        _write_quiet(path, record)
        return None
    return _start_cleared(root, path, record, ended={b["ref"] for b in cleared})


def _start_cleared(root: Path, path: Path, record: dict, *, ended: Collection[str] = ()) -> Optional[dict]:
    """Start a cleared waiter and return it only when its legacy resume action is still needed.

    A `refire` waiter whose run is held (or whose `held.json` is unreadable) is not started: no `.started`, no
    start notice, nothing written, so the next `sweep_terminal` after the clear starts it once. A `refire` waiter
    that `parked_overlap.held_by` still finds held, the refs in `ended` aside, is not started either: the holders
    become its blockers again. When the overlap read fails and names no holder, the record is written as it stands
    and not started, so the next `sweep_terminal` retries it. `notify` and `close_landed` waiters re-run no work
    and are never held. A halted waiter whose refire shared admission spooled is never returned, so its owner is told
    here, with the start call."""
    from coordinator_core.ops.dispatch_emit import auto_resume_gate, parked_overlap

    if record.get("resume_action", "refire") == "refire":
        if auto_resume_gate.held(root, record["run_id"]):
            return None
        unread: list = []
        holders = parked_overlap.held_by(root, record["run_id"], record, ended=ended, unread=unread)
        if holders:
            _hold_again(path, record, holders)
            return None
        if unread:
            _write_quiet(path, record)  # trap: an end wake is sent once, so the dropped blockers must persist
            return None
    if not _may_start(root, path, record):
        return None
    recovery = _admit_halted_waiter(root, record)
    if recovery is False:
        return None
    if not _claim_start(path, record):
        return None
    # invariant: no "started" for a refire the gate will bar; `_refire_stage_waiter` tells its owner why.
    barred = record.get("resume_action", "refire") == "refire" and auto_resume_gate.barred(root, record["run_id"])
    if not record.get("notified") and not barred:
        _notify_started(root, record)
        record["notified"] = True
    record["started"] = True
    record["started_at"] = time.time()
    if recovery is not None:
        record["settled_start"] = record["started_at"]
    if recovery:
        _notify_woken(root, record)
    _write_quiet(path, record)
    return record if recovery is None else None


def _notify_woken(root: Path, record: dict) -> None:
    """Stamp `woken_at` on a spooled halted waiter and send its owner the not-started message naming the start call."""
    from coordinator_core.ops.dispatch_emit import run_token

    now = record["started_at"]
    record.update(woken_at=now, action="refire", session=None)
    if record.get("pm_resolved"):
        return
    try:
        record["em_notice"] = run_token._notify_resume_owner(root, record, "refire", now, spooled=True)
    except Exception:  # noqa: BLE001 -- an undelivered message never undoes the spooled refire
        pass


def _hold_again(path: Path, record: dict, holders: list[dict]) -> None:
    """Write `parked_overlap.held_by` rows back as the record's blockers, keeping them in `recovery_blockers`.

    A holder already saved there is written back whole, with its `repo`, `expect` and `mtime_after`."""
    saved = list(recovery_blockers(record))
    known = {b.get("ref"): b for b in saved if isinstance(b, dict)}
    typed = [dict(known.get(row["ref"]) or {"kind": row["kind"], "ref": row["ref"]}) for row in holders]
    record["recovery_blockers"] = saved + [b for b in typed if b["ref"] not in known]
    record["typed_blockers"] = typed
    record["blockers"] = sorted({b["ref"] for b in typed})
    overlaps = {row["ref"]: row["paths"] for row in holders if row["paths"]}
    if overlaps:
        record["overlap"], record["overlap_note"] = overlap_summary(overlaps)
    else:
        record.pop("overlap", None)
        record.pop("overlap_note", None)
    _write_quiet(path, record)


def reopen_start(root: Path, run_id: str) -> bool:
    """Undo a start claim whose refire could not be spooled: drop the `.started` marker and write
    `started: false`, so `sweep_terminal` retries it. The start notice already sent is not repeated
    (`notified`). True when a started record was reopened."""
    path = _path(root, run_id)
    if path is None:
        return False
    with _lock, _record_lock(path):
        record = read(root, run_id)
        if record is None or not record.get("started"):
            return False
        marker = _claim_path(path, record)
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            return False
        record["started"] = False
        record.pop("started_at", None)
        try:
            _write(path, record)
        except OSError:
            _claim_start(path, record)
            return False
    return True


def _admit_halted_waiter(root: Path, record: dict) -> Optional[bool]:
    """Use shared admission for a halted waiter. None leaves other wake actions with their caller."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if record.get("resume_action", "refire") != "refire":
        return None
    run_id = record["run_id"]
    try:
        marker = halted_run.read_strict(record_dir(root, run_id)) or {}
    except (OSError, ValueError):
        return False
    if marker.get("status") != halted_run.STATUS_HALTED:
        return None
    witness = _holder_witness(root, run_id, marker.get("halted"))
    if witness is None:
        return False
    sizing = marker.get("sizing_rel") or record.get("sizing_rel")
    if not isinstance(sizing, str) or not sizing:
        return None
    if run_token.escrowed(root, run_id) is not None:
        return None
    return _spool_holder_recovery(
        root, run_id, sizing, 1, source=HOLDER_SOURCE, reason="stage-wait: waiter dependencies cleared",
        witness=witness,
    )


def sweep_terminal(root: Path, *, terminal_only: bool = False) -> list[dict]:
    """Start every un-started waiter whose blockers `blocker_check.evaluate` already reads `cleared`, or whose
    `run_end` blocker's `halted.json` is terminal (`blocker_check.run_terminal`, whatever its token reads).
    `terminal_only` clears only that terminal-run kind and leaves a tokenless blocker to its explicit end call.

    Covers a blocker that ended with no wake call (its record gone before the waiter parked, or removed by a
    path that never woke). Only a `cleared` verdict drops a blocker; `live`, `dead` and `pending` stay for
    `stranded_wait`. Returns the started waiters, each once; stat/json reads and record writes only, no
    drain, spawn or sleep. Never raises for a bad record: it is skipped."""
    directory = _wait_dir(root)
    if directory is None:
        return []
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
    except OSError:
        return []
    from coordinator_core.ops.dispatch_emit import blocker_check

    woken: list[dict] = []
    for name in names:
        path = directory / name
        with _lock, _record_lock(path):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or record.get("started"):
                continue
            typed = typed_blockers(record)
            cleared = []
            for blocker in typed:
                try:
                    is_run_end = blocker["kind"] == "run_end"
                    if (is_run_end and blocker_check.run_terminal(Path(root), blocker["ref"])) or (
                        not terminal_only
                        and (
                            blocker_check.evaluate(Path(root), blocker).cleared
                            or (is_run_end and _landed_cleared(root, blocker["ref"]))
                        )
                    ):
                        cleared.append(blocker)
                except Exception:  # noqa: BLE001 -- an unreadable blocker stays parked
                    continue
            if typed and not cleared:
                continue
            started = _drop_cleared(root, path, record, typed, cleared)
        if started is not None:
            woken.append(started)
    return woken


def blockers_ended(root: Path, run_id: str) -> Optional[dict]:
    """The run's wait record when every blocker in its full wait predicate has ended (`cleared`, or `dead`), else None.

    A `live` or `pending` blocker, no record, an empty predicate or an unreadable blocker keeps the wait held, so a
    caller exempting a waiter from a bound exempts it only while a blocker is still live. Started and un-started
    records both read. Never raises."""
    try:
        record = read(root, run_id)
        if record is None:
            return None
        blockers = recovery_blockers(record)
        if not blockers:
            return None
        from coordinator_core.ops.dispatch_emit import blocker_check

        for blocker in blockers:
            verdict = blocker_check.evaluate(Path(root), blocker)
            if verdict.cleared or verdict.dead:
                continue
            if blocker.get("kind") == "run_end" and _landed_cleared(root, blocker["ref"]):
                continue
            return None
        return record
    except Exception:  # noqa: BLE001 -- an unreadable blocker keeps the wait held
        return None


def note_ended_seen(root: Path, run_id: str, now: float) -> float:
    """Epoch a sweep first saw the run's blockers ended: the record's `ended_seen_at`, written as `now` when absent.

    Returns `now` when the record cannot be read or written."""
    path = _path(root, run_id)
    if path is None:
        return now
    try:
        with _lock, _record_lock(path):
            record = json.loads(path.read_text(encoding="utf-8"))
            seen = record.get("ended_seen_at")
            if isinstance(seen, (int, float)):
                return float(seen)
            record["ended_seen_at"] = now
            _write(path, record)
            return now
    except (OSError, ValueError, AttributeError):
        return now


def recovery_blockers(wait: Mapping) -> list[dict]:
    """Return the full wait predicate, including blockers already dropped by a wake pass."""
    saved = wait.get("recovery_blockers")
    if isinstance(saved, list):
        return saved
    return typed_blockers(wait)


def recovery_witness(root: Path, run_id: str, blockers: list[dict]) -> Optional[dict]:
    """Read every predicate again and bind any landing receipt to its observed SHA. A `run_end`/`run_landed`
    blocker the wait recorded under `proceeded_without` (dropped by `_drop_holder` after the parked-path check
    passed) counts as `{"blocker", "released": true}`, with no sha."""
    from coordinator_core.ops.dispatch_emit import blocker_check, halted_run, halted_run_landed
    from coordinator_core.ops.dispatch_emit.ask_contract import SAME_REASON_REHALT, record_dir

    try:
        marker = halted_run.read_strict(record_dir(root, run_id)) or {}
    except (OSError, ValueError):
        return None
    if marker.get("halted") == SAME_REASON_REHALT:
        return None
    if marker.get(halted_run_landed.PENDING_ORACLE_FIELD) and not halted_run_landed._oracle_clearance(run_id, marker):
        return None
    evidence = []
    released = set((read(root, run_id) or {}).get("proceeded_without") or ())
    for blocker in blockers:
        if not isinstance(blocker, dict) or blocker.get("kind") not in BLOCKER_KINDS:
            return None
        if blocker["kind"] in _END_KINDS and blocker.get("ref") in released:
            evidence.append({"blocker": blocker, "released": True})
            continue
        try:
            verdict = blocker_check.evaluate(root, blocker)
        except (OSError, ValueError):
            return None
        if not verdict.cleared:
            return None
        proof = {"blocker": blocker}
        if blocker["kind"] in ("run_landed", "commit_landed"):
            sha = verdict.payload.get("sha")
            if not isinstance(sha, str) or not sha:
                return None
            proof["sha"] = sha
        evidence.append(proof)
    return {"kind": "stage_wait_cleared", "ref": run_id, "blockers": evidence} if evidence else None


def _holder_witness(root: Path, run_id: str, halt_kind: Optional[str]) -> Optional[dict]:
    """Verify a halted run's typed dependency or its durable pause remedy."""
    from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, halted_run_landed
    from coordinator_core.ops.dispatch_emit.ask_contract import SAME_REASON_REHALT, record_dir

    marker = halted_run._read(record_dir(root, run_id)) or {}
    if SAME_REASON_REHALT in (halt_kind, marker.get("halted")):
        return None
    oracle = None
    if marker.get(halted_run_landed.PENDING_ORACLE_FIELD):
        oracle = halted_run_landed._oracle_clearance(run_id, marker)
        if oracle is None:
            return None
    wait = read(root, run_id)
    if wait:
        blockers = recovery_blockers(wait)
        witness = recovery_witness(root, run_id, blockers)
        if witness is not None and oracle is None and len(blockers) == 1:
            blocker = blockers[0]
            if blocker["kind"] == "run_landed" and blocker.keys() == {"kind", "ref"} and "sha" in witness["blockers"][0]:
                return {**blocker, "sha": witness["blockers"][0]["sha"]}
        return witness
    clearance = oracle or halt_pauses.halt_clearance(root, run_id, halt_kind)
    if clearance:
        return clearance
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED

    recorded_kind = marker.get("halted")
    if (marker.get("status") == halted_run.STATUS_HALTED and recorded_kind not in CAUSE_CLEARED
            and recorded_kind != "review_blocked"):
        return {"kind": "run_ended", "ref": run_id}
    return None


def _spool_holder_recovery(
    root: Path, run_id: str, sizing_rel: str, attempt: int, *, source: str, reason: str, witness: dict,
) -> bool:
    """Submit a typed clearance with the C0 delivery identity to shared admission."""
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.ops.dispatch_emit import pending_oracle, unlanded_ask

    repo = Path(main_worktree_root(root)).resolve()
    if not (repo / sizing_rel).resolve().is_relative_to(repo):
        return False
    info = unlanded_ask._sizing_info(repo, sizing_rel)
    if info is None or unlanded_ask.landed_work(repo, run_id, info["plan"]) is not False:
        return False
    delivery = info["delivery"]
    if not isinstance(delivery, str) or not delivery:
        return False
    return pending_oracle.spool_refire(
        repo, run_id, sizing_rel, attempt, source=source, reason=reason, queued=True,
        recovery_event={"repo": str(repo), "delivery_id": delivery, "clearing_witness": witness},
    )


_SETTLED_MAX = 4096
_SETTLED: dict = {}


def _settled(path: Path) -> bool:
    """True when the wait file at `path` holds a started or `attention` record. Remembered per file stat
    signature, so an unchanged settled file is skipped with one stat and no read; any rewrite re-reads it."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    sig = (st.st_mtime_ns, st.st_size)
    if _SETTLED.get(path) == sig:
        return True
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if isinstance(record, dict) and (record.get("started") or record.get("status") == "attention"):
        if len(_SETTLED) >= _SETTLED_MAX:
            _SETTLED.clear()
        _SETTLED[path] = sig
        return True
    _SETTLED.pop(path, None)
    return False


def resume_halted_holders(root: Path, now: Optional[float] = None) -> list[dict]:
    """Resume halted holders whose typed wait records prove clearance, or release an uncontended waiter.

    One pass shares a single session-liveness snapshot (`liveness.session_snapshot_scope`) across every blocker
    check and skips started or `attention` waits without a full record read.

    `now` is accepted for caller compatibility and unused."""
    from coordinator_core.session import liveness

    with liveness.session_snapshot_scope():
        return _resume_halted_holders_pass(root)


def _resume_halted_holders_pass(root: Path) -> list[dict]:
    from coordinator_core.ops.dispatch_emit import (
        blocker_check, halt_pauses, pause_resume,
    )

    directory = _wait_dir(root)
    if directory is None:
        return []
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
    except OSError:
        return []
    waiting = []
    for name in names:
        if _settled(directory / name):
            continue
        record = read(root, name[: -len(".json")])
        if record is None or record.get("started") or record.get("status") == "attention":
            continue
        refs = sorted({
            b["ref"] for b in typed_blockers(record)
            if b["kind"] in _END_KINDS and not b["ref"].startswith(blocker_check.SPOOL_REF_PREFIX)
        })
        if refs:
            waiting.append((directory / name, refs))
    if not waiting:
        return []
    pauses = {p.run_id: p for p in halt_pauses.open_pauses(root)}
    actions: list[dict] = []
    for path, refs in waiting:
        for ref in refs:
            pause = pauses.get(ref)
            released = _release_uncontended(root, path, ref, pause, pause_resume)
            if released is not None:
                actions.append(released)
                continue
            if pause is None or not pause.sizing_rel:
                continue
            verdict = blocker_check._run_end(root, ref)
            if verdict.state not in (blocker_check.LIVE, blocker_check.DEAD) or not verdict.payload.get("sizing_rel"):
                continue
            # trap: a halted run with no live fire reads `dead` yet is still paused; it resumes only on positive
            # clearance, never on the bare `run_ended` fallback, and never when `run_terminal` says it is over.
            dead = verdict.state == blocker_check.DEAD
            if dead and blocker_check.run_terminal(root, ref):
                continue
            witness = _holder_witness(root, ref, pause.halt_kind)
            if witness is None or (dead and witness.get("kind") == "run_ended"):
                continue
            with _lock, _record_lock(path):
                record = read(root, path.stem)
                if record is None or record.get("started") or ref not in (record.get("blockers") or ()):
                    continue
                counts = dict(record.get("holder_refires") or {})
                done = int(counts.get(ref, 0))
                if _spool_holder_recovery(
                    root, ref, pause.sizing_rel, done + 1, source=HOLDER_SOURCE,
                    reason=f"stage-wait: holder {pause.halt_kind}", witness=witness,
                ):
                    counts[ref] = done + 1
                    record["holder_refires"] = counts
                    _write_quiet(path, record)
                    actions.append({"waiter": path.stem, "owner": ref, "action": "holder-resume", "attempt": done + 1})
    return actions


def _release_uncontended(root: Path, path: Path, ref: str, pause: object, pause_resume: object) -> Optional[dict]:
    """Drop holder `ref` from the wait at `path` when it is dead (or the wait is a `co-tenant-wait` on a paused
    holder) and `pause_resume.wait_released` finds the waiter's writes uncontended; the waiter starts when no
    blocker is left. Returns the `release-uncontended` action, or None when the wait stays."""
    from coordinator_core.ops.dispatch_emit import blocker_check

    with _lock, _record_lock(path):
        record = read(root, path.stem)
        if record is None or record.get("started") or ref not in (record.get("blockers") or ()):
            return None
        dead = blocker_check._run_end(root, ref).state == blocker_check.DEAD
        if not (dead or (pause is not None and record.get("reason") == "co-tenant-wait")):
            return None
        if not pause_resume.wait_released(root, path.stem, record.get("writes")):  # type: ignore[attr-defined]
            return None
        woken = _drop_holder(root, path, record, ref)
    acted = {"waiter": path.stem, "owner": ref, "action": "release-uncontended"}
    if woken is not None:
        acted["woken"] = woken
    return acted


def _drop_holder(root: Path, path: Path, record: dict, ref: str) -> Optional[dict]:
    """Record `ref` as proceeded-without and drop its end/landed blockers from the wait at `path` (caller holds
    the record lock); returns the started record when the drop left no blocker and the legacy resume is owed."""
    typed = typed_blockers(record)
    gone = [b for b in typed if b["ref"] == ref and b["kind"] in _END_KINDS]
    record["proceeded_without"] = sorted({*(record.get("proceeded_without") or ()), ref})
    record.pop("legacy_marker", None)
    _write_quiet(path, record)  # trap: the halted waiter's start admission re-reads this record from disk
    return _drop_cleared(root, path, record, typed, gone)


def release_on_holder_release(root: Path, holder_run_id: str) -> list[dict]:
    """Re-evaluate every un-started wait parked on `holder_run_id` (a `run_end`/`run_landed` blocker) after the
    operator released that halted holder's path. A waiter passing `pause_resume.wait_released` drops the holder
    and starts (`release-uncontended`, with `started` read back from its record: a run hold or a missing holder
    witness leaves it unstarted); one with a live owner on any of its paths is untouched (`still-held`). Never
    raises: an unreadable record is skipped."""
    from coordinator_core.ops.dispatch_emit import pause_resume

    directory = _wait_dir(root)
    if directory is None or not isinstance(holder_run_id, str) or not holder_run_id:
        return []
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
    except OSError:
        names = []
    actions: list[dict] = []
    for name in names:
        path = directory / name
        try:
            with _lock, _record_lock(path):
                record = read(root, path.stem)
                if record is None or record.get("started"):
                    continue
                if not any(b["ref"] == holder_run_id and b["kind"] in _END_KINDS for b in typed_blockers(record)):
                    continue
                if not pause_resume.wait_released(root, path.stem, record.get("writes")):
                    actions.append({"waiter": path.stem, "owner": holder_run_id, "action": "still-held"})
                    continue
                woken = _drop_holder(root, path, record, holder_run_id)
                after = read(root, path.stem) or {}
            acted = {
                "waiter": path.stem, "owner": holder_run_id, "action": "release-uncontended",
                "started": bool(after.get("started")),
            }
            if woken is not None:
                acted["woken"] = woken
            actions.append(acted)
        except Exception as exc:  # noqa: BLE001 -- a bad record never blocks the release
            actions.append({"waiter": path.stem, "owner": holder_run_id, "action": "error", "error": repr(exc)})
    actions.extend(_release_legacy_waiters(root, holder_run_id))
    return actions


LEGACY_SCAN_BUDGET_S = 0.3


def _release_legacy_waiters(root: Path, holder_run_id: str) -> list[dict]:
    """The `release_on_holder_release` pass over legacy `parked` halt markers (`_legacy_wait`) that name
    `holder_run_id` in `waits_on` and have no wait record file. One bounded scan of the record dirs: a raw-text
    prefilter on `halted.json`, then the same `wait_released` check and `_drop_holder` start as a typed waiter.
    A scan past `LEGACY_SCAN_BUDGET_S` stops and adds `{action: "scan-truncated"}`. Never raises."""
    from coordinator_core.ops.dispatch_emit import halted_run, pause_resume
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    actions: list[dict] = []
    deadline = time.monotonic() + LEGACY_SCAN_BUDGET_S
    try:
        with os.scandir(Path(root) / RECORD_DIR_ROOT) as it:
            names = sorted(e.name for e in it if e.is_dir())
    except OSError:
        return actions
    for name in names:
        if name == holder_run_id:
            continue
        if time.monotonic() > deadline:
            actions.append({"owner": holder_run_id, "action": "scan-truncated"})
            break
        try:
            text = (Path(root) / RECORD_DIR_ROOT / name / halted_run.HALTED_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        if holder_run_id not in text:
            continue
        try:
            path = _path(root, name)
            if path is None:
                continue
            with _lock, _record_lock(path):
                record = _legacy_wait(root, name) if not path.exists() else None
                if record is None or not any(b["ref"] == holder_run_id for b in record["typed_blockers"]):
                    continue
                if not pause_resume.wait_released(root, name, record.get("writes")):
                    actions.append({"waiter": name, "owner": holder_run_id, "action": "still-held"})
                    continue
                woken = _drop_holder(root, path, record, holder_run_id)
                after = read(root, name) or {}
            acted = {
                "waiter": name, "owner": holder_run_id, "action": "release-uncontended",
                "started": bool(after.get("started")), "legacy_marker": True,
            }
            if woken is not None:
                acted["woken"] = woken
            actions.append(acted)
        except Exception as exc:  # noqa: BLE001 -- a bad marker never blocks the release
            actions.append({"waiter": name, "owner": holder_run_id, "action": "error", "error": repr(exc)})
    return actions


def _write_quiet(path: Path, record: dict) -> None:
    try:
        _write(path, record)
    except OSError:
        pass
