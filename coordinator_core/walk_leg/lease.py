"""walk_leg.lease: a box-wide mutex serializing walks on one shared dev server.

The lease is one JSON file under settings_home(), created exclusively; a holder that is dead
(creation-time liveness, so a reused pid does not keep it alive) is reaped by the next waiter.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.bash_guards import _host_probe

DEFAULT_POLL_INTERVAL_S = 0.2


class WalkLeaseBusy(RuntimeError):
    """The lease stayed held past the acquire timeout; `.holder` is the holder's record (or None)."""

    def __init__(self, holder: Optional[dict]) -> None:
        self.holder = holder
        if holder:
            msg = f"walk lease held by run={holder.get('run')!r} row={holder.get('row')!r} pid={holder.get('pid')}"
        else:
            msg = "walk lease held by an unreadable record"
        super().__init__(msg)


def lease_path() -> Path:
    """The box-wide lease file."""
    return settings_home() / "walk-leg" / "box.lease"


class _HostProcs:
    def alive(self, pid: int, ctime: int) -> bool:
        return _host_probe.alive(pid, ctime)

    def creation_time(self, pid: int) -> Optional[int]:
        return _host_probe.creation_time(pid)


def _pid_exists(pid: int) -> bool:
    """Fallback liveness for a record whose creation time was unreadable (stored as 0)."""
    if os.name == "nt":  # trap: os.kill(pid, 0) sends CTRL_C_EVENT on Windows
        from coordinator_core.session.core import pid_alive

        return pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


class WalkLease:
    """Exclusive box-wide walk lease; implements `WalkLeaseLike` and is a context manager.

    `acquire(timeout)` returns True once held and raises `WalkLeaseBusy` naming the holder's
    run/row when `timeout` seconds pass first (`None` waits forever). `path`, `pid` and `procs`
    (an object with `alive(pid, ctime)` and `creation_time(pid)`) are test seams.
    """

    def __init__(
        self,
        run: str = "",
        row: str = "",
        *,
        path: Optional[Path] = None,
        procs: Any = None,
        pid: Optional[int] = None,
        poll_interval: float = DEFAULT_POLL_INTERVAL_S,
    ) -> None:
        self._run = run
        self._row = row
        self._path = path
        self._procs = procs or _HostProcs()
        self._pid = pid if pid is not None else os.getpid()
        self._poll = poll_interval
        self._held = False

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else lease_path()

    def _record(self) -> dict:
        pid = self._pid
        return {
            "pid": pid,
            "creation_time": self._procs.creation_time(pid) or 0,
            "run": self._run,
            "row": self._row,
        }

    def _try_create(self) -> bool:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(self._record()))
            try:
                os.link(str(tmp), str(path))
            except FileExistsError:
                return False
            return True
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    @staticmethod
    def _read(path: Path) -> Optional[dict]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def _holder_dead(self, rec: Optional[dict]) -> bool:
        if rec is None:
            return True
        try:
            pid, ctime = int(rec["pid"]), int(rec["creation_time"])
            if ctime == 0:
                return not _pid_exists(pid)
            return not self._procs.alive(pid, ctime)
        except (KeyError, TypeError, ValueError):
            return True

    def _reap(self) -> None:
        """Remove a dead holder's lease without ever unlinking a live holder's fresh one."""
        path = self.path
        if not self._holder_dead(self._read(path)):
            return
        tomb = path.with_name(f"{path.name}.tomb.{self._pid}.{uuid.uuid4().hex[:8]}")
        try:
            os.replace(path, tomb)
        except OSError:
            return
        if self._holder_dead(self._read(tomb)):
            try:
                os.unlink(tomb)
            except OSError:
                pass
            return
        try:
            os.link(str(tomb), str(path))
        except OSError:
            pass
        try:
            os.unlink(tomb)
        except OSError:
            pass

    def acquire(self, timeout: Optional[float] = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self._try_create():
                self._held = True
                return True
            self._reap()
            if self._try_create():
                self._held = True
                return True
            if deadline is not None and time.monotonic() >= deadline:
                raise WalkLeaseBusy(self._read(self.path))
            time.sleep(self._poll)

    def release(self) -> None:
        """Release a held lease; a lease file that is no longer ours is left alone."""
        if not self._held:
            return
        self._held = False
        rec = self._read(self.path)
        mine = self._record()
        if rec and rec.get("pid") == mine["pid"] and rec.get("creation_time") == mine["creation_time"]:
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def __enter__(self) -> "WalkLease":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()
