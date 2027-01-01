"""Low-disk check shared by the group-EM watch and the warm idle tick, and its fan-out to live sessions.

`check` claims at most one alert per window across processes, through the stamps under
`<settings home>/group-em/`. A healthy or rate-limited check opens no file.
"""
from __future__ import annotations

import getpass
import json
import os
import shutil
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from coordinator_core import locked_write, machine_resolver
from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.session import core, harness_registry

_LOW_DISK_FREE_BYTES = 100 * 1024**3
_LOW_DISK_CRITICAL_BYTES = 30 * 1024**3
_LOW_DISK_FALL_BYTES = 20 * 1024**3
_LOW_DISK_ENTRY_CAP = 1000
_LOW_DISK_WINDOW_SECONDS = 3600.0
_FALL_LOOKBACK_SECONDS = 600.0
_FALL_HORIZON_SECONDS = 3600.0
_PROBE_SECONDS = 1.0
_LOCK_SECONDS = 0.2
_SENDER = "low-disk"
#: Machine-local registry keys overriding the defaults above (bytes / entries).
LOW_DISK_FREE_BYTES_KEY = "group_em.low_disk_free_bytes"
LOW_DISK_CRITICAL_BYTES_KEY = "group_em.low_disk_critical_bytes"
LOW_DISK_FALL_BYTES_KEY = "group_em.low_disk_fall_bytes"
LOW_DISK_ENTRY_CAP_KEY = "group_em.low_disk_entry_cap"

LOW = "LOW"
CRITICAL = "CRITICAL"

_samples: deque = deque()
_stamp_cache: dict = {}
_held_stamps: dict = {}
_registry_cache: list = [None, {}]
_stuck: dict = {}
_probe_lock = threading.Lock()


@dataclass(frozen=True)
class Alert:
    """One claimed low-disk announcement: `level` is "LOW" or "CRITICAL", `line` is the text to send."""

    level: str
    free: int
    line: str
    claimed_at: float


def _registry() -> dict:
    """The merged registry, re-read only when a registry file's stat (or the reader) changes."""
    directory = machine_resolver.registry_dir()
    key: list = [machine_resolver.merged_flat_registry, str(directory)]
    for name in ("registry.toml", "registry.local.toml"):
        try:
            st = os.stat(os.path.join(directory, name))
            key.append((st.st_mtime_ns, st.st_size))
        except OSError:
            key.append(None)
    if _registry_cache[0] != key:
        _registry_cache[1] = machine_resolver.merged_flat_registry()
        _registry_cache[0] = key
    return _registry_cache[1]


def _low_disk_setting(key: str, default: int) -> int:
    """The positive-int registry value for `key`, else `default` (absent, unparseable or non-positive)."""
    try:
        value = int(_registry().get(key))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _low_disk_stamp_path(level: str = LOW) -> str:
    name = "low-disk-critical.stamp" if level == CRITICAL else "low-disk.stamp"
    return os.path.join(str(settings_home()), "group-em", name)


def _read_stamp(path: str, *, fresh: bool = False) -> Optional[float]:
    try:
        st = os.stat(path)
    except OSError:
        _stamp_cache.pop(path, None)
        return None
    key = (st.st_mtime_ns, st.st_size)
    cached = _stamp_cache.get(path)
    if not fresh and cached is not None and cached[0] == key:
        return cached[1]
    try:
        with open(path, "r", encoding="utf-8") as fh:
            value: Optional[float] = float(fh.read().strip())
    except ValueError:
        value = None
    except OSError:
        return None
    _stamp_cache[path] = (key, value)
    return value


def _announced(level: str, now_epoch: float, *, fresh: bool = False) -> bool:
    """True when `level`, or a higher one, was claimed inside the window."""
    paths = [_low_disk_stamp_path(CRITICAL)]
    if level == LOW:
        paths.append(_low_disk_stamp_path(LOW))
    for path in paths:
        for last in (_read_stamp(path, fresh=fresh), _held_stamps.get(path)):
            if last is not None and 0 <= now_epoch - last < _LOW_DISK_WINDOW_SECONDS:
                return True
    return False


def _bounded(slot: str, fn: Callable[[], object]) -> object:
    """`fn()` on a throwaway thread, waited `_PROBE_SECONDS`; None on failure, timeout, or while a prior one is stuck."""
    box: list = []

    def _run() -> None:
        try:
            box.append(fn())
        except Exception:  # noqa: BLE001 - an unreadable drive is no verdict
            pass

    with _probe_lock:
        prior = _stuck.get(slot)
        if prior is not None and prior.is_alive():
            return None
        _stuck.pop(slot, None)
    thread = threading.Thread(target=_run, daemon=True, name=f"low-disk-{slot}")
    thread.start()
    thread.join(_PROBE_SECONDS)
    if thread.is_alive():
        with _probe_lock:
            _stuck[slot] = thread
        return None
    return box[0] if box else None


def _fast_fall(now_epoch: float, free: int) -> Optional[str]:
    """Record a sample; the `falling <n>GB in <m>min` reason when the drive would be full within the horizon."""
    threshold = _low_disk_setting(LOW_DISK_FALL_BYTES_KEY, _LOW_DISK_FALL_BYTES)
    for sample in list(_samples):
        if not 0 <= now_epoch - sample[0] <= _FALL_LOOKBACK_SECONDS:
            try:
                _samples.remove(sample)
            except ValueError:
                pass
    reason = None
    worst = 0
    for at, was in list(_samples):
        drop, elapsed = was - free, now_epoch - at
        if drop >= threshold and drop > worst and elapsed > 0 and free * elapsed / drop <= _FALL_HORIZON_SECONDS:
            worst = drop
            reason = f"falling {drop / 1024**3:.0f}GB in {max(1, round(elapsed / 60))}min"
    _samples.append((now_epoch, free))
    return reason


def _entry_count(root: str, cap: int) -> str:
    """Top-level entry count of `root`, `>=cap` when capped. Never descends: a tree walk here saturated a drive."""
    count = 0
    try:
        with os.scandir(root) as it:
            for _ in it:
                count += 1
                if count >= cap:
                    return f">={count}"
    except FileNotFoundError:
        return "0"
    return str(count)


def _holders(tmp_root: str, cap: int) -> str:
    """The holder tokens of the line; a holder that cannot be listed is left out."""
    tokens = []
    try:
        root = os.path.join(tmp_root, f"pytest-of-{getpass.getuser()}")
        tokens.append(f"pytest-entries={_entry_count(root, cap)}")
    except Exception:  # noqa: BLE001
        pass
    try:
        from coordinator_core import temp_layout

        scratch = str(temp_layout.scratch_root())
        if os.stat(scratch).st_dev == os.stat(tmp_root).st_dev:
            tokens.append(f"scratch-entries={_entry_count(scratch, cap)} scratch={scratch}")
    except Exception:  # noqa: BLE001
        pass
    return " ".join(tokens)


def _claim(level: str, now_epoch: float) -> bool:
    """Take the window for `level` under the cross-process lock; False when another source has it."""
    target = _low_disk_stamp_path(LOW)
    lock = locked_write.held_lock(Path(target), timeout=_LOCK_SECONDS)
    try:
        lock.__enter__()
    except locked_write.LockTimeout:
        return False
    except OSError:  # a full disk can refuse the lock file; the alert still goes
        lock = None
    try:
        if _announced(level, now_epoch, fresh=True):
            return False
        paths = [target] if level == LOW else [_low_disk_stamp_path(CRITICAL), target]
        for path in paths:
            try:
                atomic_write_bytes(path, repr(now_epoch).encode("utf-8"))
                _held_stamps.pop(path, None)
            except OSError:
                _held_stamps[path] = now_epoch
        return True
    finally:
        if lock is not None:
            lock.__exit__(None, None, None)


def _check(now_epoch: float, may_claim: Optional[Callable[[], bool]]) -> Optional[Alert]:
    try:
        tmp_root = tempfile.gettempdir()
        free = _bounded("probe", lambda: shutil.disk_usage(tmp_root).free)
        if free is None:
            return None
        low = _low_disk_setting(LOW_DISK_FREE_BYTES_KEY, _LOW_DISK_FREE_BYTES)
        critical = _low_disk_setting(LOW_DISK_CRITICAL_BYTES_KEY, _LOW_DISK_CRITICAL_BYTES)
        if critical >= low:
            critical = low // 2
        falling = _fast_fall(now_epoch, free)
        if free < critical:
            level, reason = CRITICAL, "floor"
        elif falling:
            level, reason = CRITICAL, falling
        elif free < low:
            level, reason = LOW, None
        else:
            return None
        if _announced(level, now_epoch) or (may_claim is not None and not may_claim()):
            return None
        cap = _low_disk_setting(LOW_DISK_ENTRY_CAP_KEY, _LOW_DISK_ENTRY_CAP)
        holders = _bounded("holders", lambda: _holders(tmp_root, cap)) or ""
        if not _claim(level, now_epoch):
            return None
        head = "LOW-DISK" if level == LOW else "LOW-DISK CRITICAL"
        line = f"{head} free={free / 1024**3:.0f}GB drive={tmp_root}"
        if holders:
            line += f" {holders}"
        if reason:
            line += f" reason={reason}"
        return Alert(level=level, free=free, line=line, claimed_at=now_epoch)
    except Exception:  # noqa: BLE001 - neither caller may fail on a disk check
        return None


def check(now_epoch: float) -> Optional[Alert]:
    """Probe the temp drive once and claim an alert if one is due; None otherwise. Never raises."""
    return _check(now_epoch, None)


def _recipients(exclude: frozenset) -> dict:
    """Live local Claude sessions by session id; router faces, far and engine-bound records are skipped."""
    with harness_registry.without_face_projection():
        records = harness_registry.snapshot()
    return {
        sid: record
        for sid, record in records.items()
        if type(record) is harness_registry.RegistryRecord
        and sid not in exclude
        and core.stable_pid_alive(record.pid, "", str(record.start_epoch))
    }


def _send_all(alert: Alert, source: str, exclude: frozenset) -> None:
    from coordinator_core.agent_pipe import session_socket

    outcomes = {}
    for sid, record in _recipients(exclude).items():
        try:
            outcomes[sid] = session_socket.push(sid, record, alert.line, _SENDER)
        except Exception as exc:  # noqa: BLE001 - one recipient never stops the rest
            outcomes[sid] = f"failed:{type(exc).__name__}: {exc}"
    report = {"ts": alert.claimed_at, "level": alert.level, "free": alert.free, "source": source, "outcomes": outcomes}
    try:
        path = os.path.join(str(settings_home()), "group-em", "low-disk-last.json")
        atomic_write_bytes(path, json.dumps(report).encode("utf-8"))
    except OSError:
        pass


def fan_out(alert: Alert, *, source: str, exclude: frozenset = frozenset()) -> threading.Thread:
    """Send `alert.line` to every live local Claude session outside `exclude`; returns the started thread.

    Non-daemon, so a one-shot caller does not exit with the window claimed and nobody told.
    """
    thread = threading.Thread(
        target=_send_all, args=(alert, source, exclude), daemon=False, name="low-disk-fan-out"
    )
    thread.start()
    return thread


def on_idle_tick(now_epoch: Optional[float] = None) -> bool:
    """Check and fan out from the warm idle tick; False when silent. Claims nothing with no live recipient."""
    now = time.time() if now_epoch is None else now_epoch
    alert = _check(now, lambda: bool(_recipients(frozenset())))
    if alert is None:
        return False
    fan_out(alert, source="warm-idle-tick")
    return True
