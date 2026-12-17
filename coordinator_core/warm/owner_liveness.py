"""Shared owner-liveness predicate: one verdict on whether a run's owner is still executing.

`dead` is returned exactly on a positive process-gone witness (recorded pid not running, or
running with a creation time more than OWNER_BIRTH_TOLERANCE_S off) with no live descendant.
Heartbeat, transcript and session signals only upgrade `unknown` to `live`; they never override
that witness. PID reuse: a recycled pid must also be born within the tolerance of the recorded
birth, which a reuse after the original exits does not satisfy in practice. An unreadable or
malformed recorded birth is never a pid live signal.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import time
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Literal, Optional

OWNER_BIRTH_TOLERANCE_S = 5.0
OWNER_HEARTBEAT_FRESH_S = 300.0


@dataclass(frozen=True)
class OwnerVerdict:
    """state is live | dead | unknown; basis names the deciding signal."""

    state: Literal["live", "dead", "unknown"]
    basis: str


def _is_number(value: object) -> bool:
    return type(value) in (int, float)


def _pid_state(pid: int) -> Optional[bool]:
    from coordinator_core.ask_spool.record import pid_state

    return pid_state(pid)


def _pid_birth(pid: int) -> Optional[float]:
    from coordinator_core.ask_spool.record import pid_create_time

    return pid_create_time(pid)


_TABLE: "contextvars.ContextVar[Optional[list]]" = contextvars.ContextVar("_owner_process_table", default=None)


@contextlib.contextmanager
def process_table_batch() -> Iterator[None]:
    """Within the block every descendant judgement shares one process enumeration (read on first need)."""
    token = _TABLE.set([])
    try:
        yield
    finally:
        _TABLE.reset(token)


def _live_descendant(pid: int) -> Optional[bool]:
    """True when a descendant of the ended process pid runs, False when none does, None when the table is unreadable.

    A process now running under pid reused the number: only children older than it can belong to the ended one."""
    try:
        from coordinator_core.bash_guards import _host_probe
        from coordinator_core.bash_guards._heavy_admission_contract import ProcRow
        from coordinator_core.bash_guards._session_census import _children, _subtree

        batch = _TABLE.get()
        rows = batch[0] if batch else _host_probe.snapshot()
        if rows is None:
            return None
        if batch is not None and not batch:
            batch.append(rows)
        root = ProcRow(pid, 0, 0, "")
        children = _children(rows)
        reused = next((row for row in rows if row.pid == pid), None)
        if reused is not None:
            children[pid] = [child for child in children.get(pid, ()) if child.ctime < reused.ctime]
        return len(_subtree(root, children)) > 1
    except Exception:  # noqa: BLE001 - unreadable table is unknown, never dead
        return None


def _stat(path: object) -> Optional[os.stat_result]:
    if not isinstance(path, (str, os.PathLike)) or not str(path):
        return None
    try:
        return os.stat(path)
    except OSError:
        return None


def _fresh_heartbeat(paths: Iterable[object], now: float) -> Optional[str]:
    for path in paths:
        st = _stat(path)
        if st is not None and 0 <= now - st.st_mtime <= OWNER_HEARTBEAT_FRESH_S:
            return str(path)
    return None


def terminal_status_is_final(
    *,
    state: object,
    exit_code: object,
    stamped_at: Any,
    verdict: OwnerVerdict,
    owner_birth: Any = None,
) -> bool:
    """Whether a stored exited/failed status may be read as final.

    A stored exited/failed with exit_code None is never final when it was stamped at or before the
    owner's birth, and no more than OWNER_BIRTH_TOLERANCE_S before it (a reservation or launch race
    wrote it before the owner existed; a stamp long before a later-born pid is a recycled pid, not
    this owner), or when the live verdict contradicts it. Any other stored terminal status stays
    final unless the verdict is live.
    """
    if state not in ("exited", "failed"):
        return False
    if verdict.state == "live":
        return False
    if (
        exit_code is None
        and _is_number(stamped_at)
        and _is_number(owner_birth)
        and 0 <= owner_birth - stamped_at <= OWNER_BIRTH_TOLERANCE_S
    ):
        return False
    return True


def owner_alive(
    *,
    pid: Optional[int] = None,
    pid_birth: Any = None,
    session_id: Optional[str] = None,
    heartbeat_paths: Iterable[object] = (),
    transcript_path: Any = None,
    now: Optional[float] = None,
) -> OwnerVerdict:
    """Judge whether the owner of a run is executing; cheap signals first, first live signal wins.

    Pure reads, no spawn. The transcript signal is its mtime inside the freshness window.
    """
    now = time.time() if now is None else now
    st = _stat(transcript_path)

    witness_dead = False
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        state = _pid_state(pid)
        if state is False:
            witness_dead = True
        elif _is_number(pid_birth):
            current = _pid_birth(pid)
            if current is not None:
                if abs(current - pid_birth) <= OWNER_BIRTH_TOLERANCE_S:
                    return OwnerVerdict("live", "pid+birth")
                witness_dead = True
        if witness_dead:
            desc = _live_descendant(pid)
            if desc:
                return OwnerVerdict("live", "descendant")
            if desc is None:
                return OwnerVerdict("unknown", "descendant-table-unreadable")
            return OwnerVerdict("dead", "pid-gone")

    beat = _fresh_heartbeat(heartbeat_paths, now)
    if beat is not None:
        return OwnerVerdict("live", "heartbeat")
    if st is not None and 0 <= now - st.st_mtime <= OWNER_HEARTBEAT_FRESH_S:
        return OwnerVerdict("live", "transcript-fresh")
    if isinstance(session_id, str) and session_id:
        try:
            from coordinator_core.warm.live_runs import owner_live

            if owner_live(session_id):
                return OwnerVerdict("live", "session")
        except Exception:  # noqa: BLE001
            pass
    return OwnerVerdict("unknown", "no-signal")
