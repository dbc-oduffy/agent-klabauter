"""coordinator_core.ops.dag_ever_tracked_index -- op `dag.rebuild_ever_tracked_index`.

Starts the full ever-tracked path index build as a detached child and returns at
once; the whole-history walk never runs inside the op or inside a check. A lock
file under the git common dir makes the start single-flight.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from coordinator_core import ever_tracked_index
from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn, register_spawn
from coordinator_core.ipc import register_op
from coordinator_core.run_scratch import pid_alive
from coordinator_core.win_portability import leaf_spawn_creationflags

_LOCK_GRACE_SECS = 30.0
_ADMISSION_PEAK_GIB = 1.0


def _lock_holder(lock: str) -> Optional[int]:
    """Pid recorded in a live lock, or None when the lock is absent or stale."""
    try:
        with open(lock, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read().strip()
        age = time.time() - os.stat(lock).st_mtime
    except OSError:
        return None
    if text.isdigit():
        return int(text) if pid_alive(int(text)) else None
    return -1 if age < _LOCK_GRACE_SECS else None


def _claim(lock: str) -> bool:
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(str(os.getpid()))
    return True


@register_op("dag.rebuild_ever_tracked_index")
def _rebuild_ever_tracked_index(params: dict, repo_root: Path | None = None) -> dict:
    """MUTATING: start the detached full build of the ever-tracked path index.

    Returns `{started: true, pid, index_path}` at once, or `{started: false, pid,
    index_path}` while a live build already holds the lock. Never waits on the walk.
    """
    root_arg = params.get("root") or repo_root
    if not root_arg:
        raise ValueError("dag.rebuild_ever_tracked_index requires 'root' or a dispatched repo_root")
    root = os.fspath(root_arg)
    index = ever_tracked_index.index_path(root)
    lock = ever_tracked_index.lock_path(root)
    if index is None or lock is None:
        raise ValueError("dag.rebuild_ever_tracked_index: %s is not a git checkout" % root)

    if not _claim(lock):
        holder = _lock_holder(lock)
        if holder is not None:
            return {"started": False, "pid": holder if holder > 0 else None, "index_path": index}
        try:
            os.unlink(lock)
        except OSError:
            pass
        if not _claim(lock):
            return {"started": False, "pid": None, "index_path": index}

    admission = admit_before_spawn("ever-tracked-index-rebuild", _ADMISSION_PEAK_GIB)
    if not admission.admitted:
        try:
            os.unlink(lock)
        except OSError:
            pass
        return {"started": False, "pid": None, "index_path": index, "reason": admission.reason}

    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(Path(__file__).resolve().parents[2]), env.get("PYTHONPATH")]))
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL, "close_fds": True, "cwd": root, "env": env}
    if os.name == "nt":
        kwargs.update(leaf_spawn_creationflags())
    else:
        kwargs["start_new_session"] = True
    try:
        child = subprocess.Popen(
            [sys.executable, "-P", "-m", "coordinator_core.ever_tracked_index", "rebuild", "--repo", root],
            creationflags=kwargs.pop("creationflags", 0),
            **kwargs,
        )
    except BaseException:
        try:
            os.unlink(lock)
        except OSError:
            pass
        raise
    register_spawn(admission.key, admission.peak_gib, child.pid)
    tmp = "%s.%d" % (lock, child.pid)
    try:
        with open(tmp, "w", encoding="ascii") as fh:
            fh.write(str(child.pid))
        os.replace(tmp, lock)
    except OSError:
        pass
    return {"started": True, "pid": child.pid, "index_path": index}
