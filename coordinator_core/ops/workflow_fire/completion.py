"""Engine-owned, restart-recoverable observation of external workflow completions.

The warm watchdog calls ``on_idle_tick``; callers never poll a live run. Disk
records are authoritative, so a successor discovers unfinished deliveries. A
per-record claim serializes watchdog and explicit status delivery attempts.
"""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from coordinator_core.ops.workflow_fire import fire
from coordinator_core.warm import idle_watch

_lock = threading.Lock()
_next_tick = 0.0
#: Repos whose discovery pass stopped at the read budget and is not finished.
_scans: dict[Path, object] = {}
#: Per-record verdict cache: path -> (repo, stat signature, pending, dynamic dependencies).
_scan_stamps: dict[Path, tuple] = {}
_active: dict[Path, Path | None] = {}
_tickets = None
_priority_turn = True
#: Owed peer-delivery records: path -> (repo, next check on the tick clock, seconds until the check after).
_owed: dict[Path, tuple] = {}
OWED_FIRST_SECONDS = 60.0
OWED_CAP_SECONDS = 3600.0
OWED_MAX_AGE_SECONDS = 7 * 24 * 3600.0
#: A notice whose recipient is still out of reach this long after the run's end is not tried again.
GIVE_UP_AFTER_S = 24 * 3600.0
_repo_cursor = 0
INTERVAL_SECONDS = 1.0
DISCOVERY_BATCH = 128
_DRIVER_BATCH = 8
_RECENT_NS = idle_watch.RECENT_MTIME_NS


def _watches() -> Path:
    from coordinator_core._settings_home import settings_home

    return settings_home() / "state" / "fire-completions"


def watch_driver(root: str, fire_id: str) -> None:
    """The emitter can exit in a checkout the listener never served."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.warm.recovery_roots import served_root_excluded

    if served_root_excluded(Path(root)):
        return
    folder = _watches()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write_bytes(folder / fire_id, os.fsencode(root), sweep=False)


def _discover_drivers() -> Path | None:
    """Only the exact fire is eligible for observation. Its repo joins no other sweep."""
    from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import repo_root_is_checkout
    from coordinator_core.warm.recovery_roots import served_root_excluded

    global _tickets
    first = None
    try:
        if _tickets is None:
            _tickets = os.scandir(_watches())
        for _ in range(_DRIVER_BATCH):
            entry = next(_tickets, None)
            if entry is None:
                _tickets.close()
                _tickets = None
                break
            try:
                if not re.fullmatch("[a-f0-9]{32}", entry.name) or not entry.is_file(follow_symlinks=False):
                    continue
                ticket = Path(entry.path)
                if entry.stat(follow_symlinks=False).st_size > 32768:
                    continue
                root = Path(os.fsdecode(ticket.read_bytes()))
                if not repo_root_is_checkout(root) or served_root_excluded(root):
                    continue
                path = fire._record_path(fire._registry_dir(str(root)), entry.name)
                if not path.is_file():
                    ticket.unlink(missing_ok=True)
                    continue
                if first is None and path not in _active:
                    first = path
                _active[path] = root
            except (OSError, ValueError, RuntimeError):
                continue
    except OSError:
        _tickets = None
    return first


def _observe(path: Path, root: Path | None) -> bool:
    if root is not None:
        from coordinator_core.ops.dispatch_emit.auto_resume_gate import held

        record = fire._read_record(path)
        if record is None and path.is_file():
            return False
        if (not record or record.get("fire_id") != path.stem
                or record.get("repo_root") != str(root) or not record.get("run_id")):
            (_watches() / path.stem).unlink(missing_ok=True)
            return False
        if held(root, record["run_id"]):
            return False
    record = refresh_and_notify(path)
    if _pending(record):
        return True
    if root is not None and (not record or record.get("state") == "exited"):
        (_watches() / path.stem).unlink(missing_ok=True)
    return False


def refresh_and_notify(path: Path) -> dict | None:
    """Observe through the fleet's shared kernel-backed notification transaction."""
    from coordinator_core.agent_pipe import unreached
    from coordinator_core.ops.workflow_fire.notify import GIVEN_UP_FIELD, refresh_record

    record = fire._read_record(path)
    if not isinstance(record, dict):
        return None
    target = record.get("notify_to")
    known = unreached.state(target) if target else None
    refreshed = refresh_record(path, record, notify=bool(target) and not known and not recipient_ended(target))
    if known == unreached.GONE and refreshed.get("state") == "exited" and not _ended_within(refreshed, GIVE_UP_AFTER_S):
        refreshed = fire._write_record(path, {**refreshed, GIVEN_UP_FIELD: datetime.now(timezone.utc).isoformat()})
    return start_if_due(path, refreshed)


def _ended_within(record: dict, seconds: float) -> bool:
    ended = record.get("ended_at") or record.get("started_at")
    return isinstance(ended, (int, float)) and time.time() - ended <= seconds


def start_if_due(path: Path, record: dict) -> dict:
    """Finalizer entry: start the record's due chained child once; return the record, restamped when a start was attempted."""
    return _start_due_child(path, record) if _chained_due(record) else record


def _chained_due(record) -> bool:
    """True when the record's chained child is stamped due, unstarted, has not already failed its one start attempt, and names a repo to start in."""
    chained = record.get("chained") if isinstance(record, dict) else None
    return (isinstance(chained, dict) and bool(chained.get("due")) and not chained.get("started")
            and not chained.get("start_error") and bool(record.get("repo_root")))


def _start_due_child(path: Path, record: dict) -> dict:
    """Start the record's due chained child once, under the record's kernel lock; a busy lock skips until the next tick."""
    from coordinator_core.locked_write import LockTimeout, held_lock

    try:
        with held_lock(path.resolve(), timeout=0, holder_label="workflow.fire chained child start"):
            current = fire._read_record(path) or record
            if not _chained_due(current):
                return current
            stamp = fire.start_due_chained_child(Path(current["repo_root"]), current)
            if stamp is None:
                return current
            return fire._write_record(path, {**current, "chained": stamp})
    except LockTimeout:
        return record


def recipient_ended(target: str) -> bool:
    """Only positive terminal evidence defers a default UUID recipient.

    Explicit/peer routing overrides remain authoritative. An unknown, missing,
    offline or unreadable binding is not terminal evidence and keeps retrying.
    """
    from coordinator_core.agent_pipe import roster
    from coordinator_core.session import host_session_registry

    try:
        return host_session_registry.is_ended(target) and roster.resolve(target) is None
    except (OSError, ValueError, TypeError):
        return False  # Unreadable routing is unknown, never confirmed ended.


def _pending(record) -> bool:
    if not isinstance(record, dict):
        return False
    state = record.get("state")
    if state == "exited" and _chained_due(record):
        return True
    from coordinator_core.ops.workflow_fire.notify import GIVEN_UP_FIELD

    if record.get("notified_at") or record.get(GIVEN_UP_FIELD):
        return False
    target = record.get("notify_to")
    if state == "running":
        if type(record.get("pid")) is not int or record["pid"] <= 0:
            return False
        return bool(target) or (
            record.get("executor") != "headless" and bool(record.get("run_id")) and bool(record.get("log_path"))
            and not fire._pid_alive(record["pid"])
        ) or (
            record.get("executor") == "headless" and record.get("backend") == "codex"
            and all(isinstance(value := record.get(key), str) and value
                    for key in ("caller_session_id", "registration_generation", "run_id"))
        )
    return bool(target) and (state == "pending" or (state == "exited" and not recipient_ended(target)))


def _dependencies(record: object) -> tuple:
    """What `_pending(record)` consulted besides the record itself: `("recipient", target)` when a
    resumed recipient could make an exited record deliverable, `("pid", pid)` when a run's death could."""
    if not isinstance(record, dict) or record.get("notified_at"):
        return ()
    state, target = record.get("state"), record.get("notify_to")
    if state == "exited" and target and not _chained_due(record):
        return (("recipient", target),)
    pid = record.get("pid")
    if (state == "running" and type(pid) is int and pid > 0 and not target
            and record.get("executor") != "headless" and record.get("run_id") and record.get("log_path")):
        return (("pid", pid),)
    return ()


def _note_recipient_rows(target: object) -> None:
    """Note every file `recipient_ended(target)` reads: the host-session rows and the routing tables."""
    from coordinator_core.agent_pipe import contract
    from coordinator_core.session import host_session_registry as hosts

    idle_watch.note_path(contract.roster_path())
    idle_watch.note_path(contract.peers_path())
    try:
        sid = hosts._sid(target)
    except (ValueError, TypeError, AttributeError):
        return  # Not a session id: `is_ended` is False without a read.
    for folder in hosts._search_dirs(None):
        idle_watch.note_path(folder / f"{sid}.json")
    idle_watch.note_path(hosts.archive_dir() / f"{sid}.json")


def _owed_fresh(record) -> bool:
    """True for a record whose peer delivery is owed and whose end is within `OWED_MAX_AGE_SECONDS`."""
    from coordinator_core.ops.workflow_fire import peer_delivery

    if not peer_delivery.owed(record):
        return False
    ended = record.get("ended_at") or record.get("status_checked_at")
    return not (isinstance(ended, (int, float)) and time.time() - ended > OWED_MAX_AGE_SECONDS)


def _settle_owed(current: set, now: float) -> None:
    """Settle at most one due owed peer delivery, then reschedule it (60 s, doubling to 1 h while pending); never raises.

    A path whose file is gone, whose repo is retired, or that is no longer owed leaves `_owed`. A loss that
    turns the record `failed` joins `_active`, whose refresh sends its one notice."""
    from coordinator_core.ops.workflow_fire import peer_delivery

    for path, (repo, due, interval) in list(_owed.items()):
        if repo not in current:
            _owed.pop(path, None)
            continue
        if due > now:
            continue
        try:
            record = fire._read_record(path)
            if not _owed_fresh(record):
                _owed.pop(path, None)
                continue
            _owed[path] = (repo, now + interval, min(interval * 2, OWED_CAP_SECONDS))
            settled = peer_delivery.refresh(path)
            if isinstance(settled, dict):
                if not peer_delivery.owed(settled):
                    _owed.pop(path, None)
                if _pending(settled):
                    _active.setdefault(path, None)
        except Exception:  # noqa: BLE001 -- a failed refresh keeps its next interval and never stops the tick
            pass
        return


def _discover(repo: Path) -> None:
    """One repo's discovery pass: every record's pending verdict, re-read only when its stat changed (or
    when it rests on a recipient or run process). At most `DISCOVERY_BATCH` reads per pass; a pass that
    stopped at the budget is unfinished and runs again. Everything read is noted for the idle watch."""
    directory = fire._registry_dir(str(repo))
    idle_watch.note_path(directory)
    if not directory.is_dir():
        _scans.pop(repo, None)
        for stale in [p for p, v in _scan_stamps.items() if v[0] == repo]:
            _scan_stamps.pop(stale, None)
        return
    reads, unfinished, seen = 0, False, set()
    with os.scandir(directory) as entries:
        listing = [Path(entry.path) for entry in entries if entry.name.endswith(".json")]
    for path in listing:
        idle_watch.note_path(path)
        try:
            st = os.stat(path)
        except OSError:
            continue
        seen.add(path)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        cached = _scan_stamps.get(path)
        settled = time.time_ns() - st.st_mtime_ns >= _RECENT_NS
        if cached and cached[1] == sig and settled and not cached[3]:
            pending, dependencies = cached[2], ()
        elif reads >= DISCOVERY_BATCH:
            unfinished = True
            continue
        else:
            reads += 1
            record = fire._read_record(path)
            pending, dependencies = _pending(record), _dependencies(record)
            _scan_stamps[path] = (repo, sig, pending, dependencies)
            if _owed_fresh(record):
                _owed.setdefault(path, (repo, 0.0, OWED_FIRST_SECONDS))
        for kind, value in dependencies:
            if kind == "pid":
                idle_watch.note_pid(value)
            else:
                _note_recipient_rows(value)
        if pending:
            _active.setdefault(path, None)
    for stale in [p for p, v in _scan_stamps.items() if v[0] == repo and p not in seen]:
        _scan_stamps.pop(stale, None)
    if unfinished:
        _scans[repo] = True
        idle_watch.note_unknown()
    else:
        _scans.pop(repo, None)


def on_idle_tick(repos, *, clock=time.monotonic) -> bool:
    """Observe pending deliveries and owner-bound Codex status once per second. The tick spawns at most one chained-child fire per parent, through ``fire.start_due_chained_child``.

    Returns whether pending work needs the warm engine kept alive. Discovery
    advances one bounded directory batch per tick, rotating repos. One active
    delivery is refreshed per tick, rotating active records. At most one due owed peer delivery is settled per tick;
    owed records do not keep the engine alive (`fire_status` also settles them). Completed records drop out of the active
    set. A terminal record for a known ended recipient stays on disk but does not
    keep the engine alive. Resume or a future warm boot can discover it again.
    Unavailable repos or malformed records cannot stop other deliveries.
    """
    global _next_tick, _repo_cursor, _priority_turn
    if not _lock.acquire(blocking=False):
        return bool(_active)
    try:
        now = clock()
        if now < _next_tick:
            return bool(_active)
        _next_tick = now + INTERVAL_SECONDS
        repos = tuple(dict.fromkeys(Path(repo) for repo in repos))
        current = set(repos)
        for retired in _scans.keys() - current:
            _scans.pop(retired, None)
        for retired in [p for p, v in _scan_stamps.items() if v[0] not in current]:
            _scan_stamps.pop(retired, None)
        idle_watch.GATE.retain(lambda key: not (isinstance(key, tuple) and key[:1] == ("completion",))
                               or key[1] in {str(repo) for repo in current})
        # One repo discovery pass and one active delivery per tick bound IPC occupancy independently of
        # fleet size and historical record count. The pass goes to the next repo whose watch changed or
        # whose last pass is unfinished, so a change waits no more than one tick.
        wall = time.time()
        selected = None
        for offset in range(len(repos)):
            candidate = repos[(_repo_cursor + offset) % len(repos)]
            if candidate in _scans or not idle_watch.GATE.would_skip(("completion", str(candidate)), wall):
                selected = candidate
                _repo_cursor += offset
                break
        _repo_cursor += 1
        if selected is not None:
            try:
                idle_watch.GATE.run(("completion", str(selected)), lambda: _discover(selected), wall)
            except (OSError, RuntimeError, ValueError):
                pass
        if _owed:
            _settle_owed(current, now)
        # New driver exits get a first look without starving the regular rotation.
        fresh = _discover_drivers()
        path = fresh if fresh and _priority_turn else next(iter(_active), None)
        _priority_turn = fresh is None or not _priority_turn
        if path is not None:
            root = _active.pop(path)
            _active[path] = root
            try:
                if not _observe(path, root):
                    _active.pop(path, None)
            except OSError:
                pass  # Retry a transient I/O failure on the next rotation.
            except (ValueError, KeyError, TypeError):
                _active.pop(path, None)  # Malformed input is not live work.
        return bool(_active)
    finally:
        _lock.release()
