"""Owner-keyed fire index: one small entry file per owned headless fire under
``<registry>/owners/<session_id>/<generation|_legacy>/<fire_id>``, so a status read lists one
owner's directory instead of scanning the registry.

The entry only nominates candidates; the fire record stays authoritative. Writes are
``atomic_write_bytes`` replaces and never take the fire concurrency-cap lock.

Coverage is claimed only for a matching generation and registry directory stamp.
Receipt publication changes the stamp even for a writer that has no index support.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, field
from collections.abc import Callable
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.group_em.atomic_record import LockTimeout, holder_lock
from coordinator_core.ops._path_guard import safe_id

OWNERS_DIRNAME = "owners"
LEGACY_GENERATION = "_legacy"
BOOTSTRAP_MARKER = ".bootstrap-v4"
_PUBLISHING = ".publishing-v4"
_READ_WAIT_S = 0.150
_BATCH_COLLECTION_S = 0.002
_READ_POLL_S = 0.002
_BOOTSTRAP_PROGRESS = ".bootstrap-progress-v3"
_RECEIPT_VERSIONS = ".receipt-versions-v3"
_BOOTSTRAP_SLICE_NS = 35_000_000
_BOOTSTRAP_YIELD_S = 0.040
GENERATION_FILE = ".owner-index-generation"
_LOCK_TARGET = ".owner-index"
_DISABLED = ".owner-index-disabled"
_PENDING_LOCK = threading.Lock()
_PENDING_WRITES: dict[Path, list[_ReceiptWrite]] = {}



def supports_coverage() -> bool:
    # trap: NTFS can replace a receipt without changing any directory stamp field.
    return os.name != "nt"


def _owners_root(registry: Path) -> Path:
    return Path(registry) / OWNERS_DIRNAME


def _marker_path(registry: Path) -> Path:
    return _owners_root(registry) / BOOTSTRAP_MARKER


def entry_dir(registry: Path, session_id: str, generation: Optional[str]) -> Path:
    """Directory holding one owner's entries for a registration generation (``_legacy`` when None)."""
    gen = LEGACY_GENERATION if generation is None else str(generation)
    return _owners_root(registry) / session_id / gen


def record_owner_entry(registry: Path, record: dict) -> bool:
    """Write or refresh the owner entry for ``record``; return whether one was written.

    No-op unless the record is a headless fire with a ``caller_session_id`` and safe ids.
    Raises OSError on a failed write; the caller decides how to degrade.
    """
    if record.get("executor") != "headless":
        return False
    session_id = record.get("caller_session_id")
    fire_id = record.get("fire_id")
    if not isinstance(session_id, str) or not isinstance(fire_id, str):
        return False
    generation = record.get("registration_generation")
    generation = None if generation in (None, "") else str(generation)
    if not (safe_id(session_id) and safe_id(fire_id) and (generation is None or safe_id(generation))):
        return False
    payload = {
        "fire_id": fire_id,
        "run_id": record.get("run_id"),
        "state": record.get("state"),
        "started_at": record.get("started_at"),
    }
    atomic_write_bytes(
        entry_dir(registry, session_id, generation) / fire_id,
        json.dumps(payload, sort_keys=True).encode("utf-8"),
        preserve_mode=False,
        sweep=False,
    )
    return True


def list_owner_fires(registry: Path, session_id: str, generation: Optional[str]) -> list[str] | None:
    """Fire ids the owner filed under ``generation`` and ``_legacy``; one directory listing each."""
    if not safe_id(session_id) or (generation not in (None, "") and not safe_id(str(generation))):
        return None
    gens = [LEGACY_GENERATION]
    if generation not in (None, ""):
        gens.insert(0, str(generation))
    found: list = []
    seen = set()
    for gen in gens:
        try:
            names = os.listdir(entry_dir(registry, session_id, None if gen == LEGACY_GENERATION else gen))
        except FileNotFoundError:
            continue
        except OSError:
            return None
        for name in names:
            if name.startswith(".") or name in seen or not safe_id(name):
                continue
            seen.add(name)
            found.append(name)
    return found


def _current_generation(registry: Path) -> str:
    try:
        return (registry / GENERATION_FILE).read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return "initial"


def _coverage_lock(registry: Path, *, timeout: float = 0.05):
    return holder_lock(registry / _LOCK_TARGET, timeout=timeout, poll_interval=0.002)


def _invalidate_locked(registry: Path) -> None:
    atomic_write_bytes(registry / GENERATION_FILE, uuid.uuid4().hex.encode("ascii"), sweep=False)
    try:
        _marker_path(registry).unlink(missing_ok=True)
    except OSError:
        pass  # the generation already invalidates the marker


def _registry_stamp(registry: Path) -> list[int]:
    stat = registry.stat()
    return [stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns]


def _coverage_snapshot(registry: Path) -> dict:
    return {"generation": _current_generation(registry), "registry": _registry_stamp(registry)}


def _read_coverage_marker(registry: Path) -> dict | None:
    try:
        marker = json.loads(_marker_path(registry).read_text(encoding="ascii"))
        if (isinstance(marker, dict) and isinstance(marker.get("count"), int)
                and isinstance(marker.get("fingerprint"), str) and len(marker["fingerprint"]) == 64
                and isinstance(marker.get("coverage"), dict)):
            return marker
    except (OSError, ValueError):
        pass
    return None


def _receipt_key(name: str, version: str) -> int:
    value = hashlib.blake2b(os.fsencode(name) + b"\0" + version.encode("ascii"), digest_size=32)
    return int.from_bytes(value.digest(), "big")


def _registry_fingerprint(registry: Path) -> tuple[int, int]:
    count = fingerprint = 0
    with os.scandir(registry) as entries:
        for entry in entries:
            if entry.name.endswith(".json"):
                count += 1
                fingerprint ^= _receipt_key(entry.name, _receipt_version(entry.path))
    return count, fingerprint


def _seal(registry: Path, snapshot: dict, count: int, fingerprint: int) -> None:
    payload = {"coverage": snapshot, "count": count, "fingerprint": format(fingerprint, "064x")}
    atomic_write_bytes(_marker_path(registry), json.dumps(payload).encode("ascii"), sweep=False)


@dataclass
class _ReceiptWrite:
    path: Path
    record: dict
    replace: Callable[[], bytes | None]
    done: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None

    def publish(self) -> bytes | None:
        try:
            return self.replace()
        except Exception as exc:
            self.error = exc
            return None


def _refresh_after_writes(
    registry: Path, seal: dict, previous: dict[Path, str | None], published: dict[Path, bytes],
) -> None:
    snapshot = _coverage_snapshot(registry)
    count, fingerprint = _registry_fingerprint(registry)
    expected = int(seal["fingerprint"], 16)
    expected_count = seal["count"]
    for path, body in published.items():
        if path.read_bytes() != body:
            return
        expected ^= _receipt_key(path.name, _receipt_version(path))
        if previous[path] is None:
            expected_count += 1
        else:
            expected ^= _receipt_key(path.name, previous[path])
    if count == expected_count and fingerprint == expected and snapshot == _coverage_snapshot(registry):
        _seal(registry, snapshot, count, fingerprint)


def _marked_write_batch(registry: Path, writes: list[_ReceiptWrite], seal: dict) -> None:
    previous = {}
    publishing = _owners_root(registry) / _PUBLISHING
    try:
        for write in writes:
            if write.path not in previous:
                try:
                    previous[write.path] = _receipt_version(write.path)
                except FileNotFoundError:
                    previous[write.path] = None
        publishing.touch()
    except OSError:
        for write in writes:
            write.publish()
        return
    try:
        published = {}
        complete = True
        for write in writes:
            body = write.publish()
            if body is None:
                complete = False
            else:
                published[write.path] = body
        if complete:
            try:
                _refresh_after_writes(registry, seal, previous, published)
            except (OSError, ValueError, KeyError, TypeError):
                pass
    finally:
        try:
            publishing.unlink(missing_ok=True)
        except OSError:
            pass


def _publish_batch(registry: Path, writes: list[_ReceiptWrite]) -> None:
    with ExitStack() as stack:
        try:
            stack.enter_context(_coverage_lock(registry, timeout=0.4))
        except (OSError, LockTimeout):
            for write in writes:
                write.publish()
            return
        seal = _read_coverage_marker(registry)
        try:
            for write in writes:
                record_owner_entry(registry, {
                    **write.record, "fire_id": write.record.get("fire_id") or write.path.stem,
                })
            if seal is not None and seal["coverage"].get("generation") != _current_generation(registry):
                seal = None
        except OSError:
            seal = None
            try:
                _invalidate_locked(registry)
            except OSError:
                pass  # invariant: atomic receipt replacement still changes the directory stamp
        if seal is None:
            for write in writes:
                write.publish()
        else:
            _marked_write_batch(registry, writes, seal)


def write_record(path: Path, record: dict, replace: Callable[[], bytes | None]) -> None:
    """Publish authoritative receipts. Simultaneous local writers share one seal verification."""
    if not supports_coverage():
        replace()
        return
    registry = path.parent
    write = _ReceiptWrite(path, record, replace)
    with _PENDING_LOCK:
        queue = _PENDING_WRITES.get(registry)
        already_running = queue is not None
        if queue is None:
            queue = []
            _PENDING_WRITES[registry] = queue
        queue.append(write)
    if already_running:
        write.done.wait()
    else:
        writes = []
        try:
            time.sleep(_BATCH_COLLECTION_S)
            while True:
                with _PENDING_LOCK:
                    writes = queue.copy()
                    queue.clear()
                _publish_batch(registry, writes)
                for pending in writes:
                    pending.done.set()
                writes = []
                with _PENDING_LOCK:
                    if not queue:
                        del _PENDING_WRITES[registry]
                        break
        except BaseException as exc:
            with _PENDING_LOCK:
                if _PENDING_WRITES.get(registry) is queue:
                    del _PENDING_WRITES[registry]
                writes.extend(queue)
            for pending in writes:
                pending.error = pending.error or exc
                pending.done.set()
            raise
    if write.error is not None:
        raise write.error


def is_complete(registry: Path) -> bool:
    """Return whether the owner entries cover the current receipt directory."""
    if not supports_coverage():
        return False
    seal = _read_coverage_marker(registry)
    if seal is None:
        return False
    try:
        return seal["coverage"] == _coverage_snapshot(registry)
    except OSError:
        return False


def ready_for_read(registry: Path) -> bool:
    """Allow a short indexed publication to finish before taking the legacy fallback."""
    if not supports_coverage():
        return False
    expires = time.monotonic() + _READ_WAIT_S
    publishing = _owners_root(registry) / _PUBLISHING
    while not is_complete(registry):
        if not publishing.exists():
            return is_complete(registry)
        if time.monotonic() >= expires:
            return False
        time.sleep(_READ_POLL_S)
    return True


def _read_cursor(progress: Path, snapshot: dict) -> str:
    try:
        value = json.loads(progress.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return ""
    if not isinstance(value, dict) or value.get("coverage") != snapshot:
        return ""
    cursor = value.get("after")
    return cursor if isinstance(cursor, str) and cursor.endswith(".json") and Path(cursor).name == cursor else ""


def _read_receipt_versions(registry: Path, generation: str) -> dict[str, str]:
    try:
        data = json.loads((_owners_root(registry) / _RECEIPT_VERSIONS).read_text(encoding="ascii"))
        if data.get("generation") == generation and isinstance(data.get("receipts"), dict):
            return data["receipts"]
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def _stat_version(stat: os.stat_result) -> str:
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_ctime_ns}:{stat.st_size}"


def _receipt_version(path: str | Path) -> str:
    return _stat_version(os.stat(path))


def _checkpoint(
    registry: Path, snapshot: dict, cursor: str | None, versions: dict[str, str] | None = None,
    fingerprint: int = 0,
) -> bool:
    progress = _owners_root(registry) / _BOOTSTRAP_PROGRESS
    with _coverage_lock(registry):
        if _coverage_snapshot(registry) != snapshot:
            return False
        if cursor is None:
            if versions is not None:
                payload = json.dumps({"generation": snapshot["generation"], "receipts": versions}).encode("ascii")
                atomic_write_bytes(_owners_root(registry) / _RECEIPT_VERSIONS, payload, sweep=False)
            _seal(registry, snapshot, len(versions or {}), fingerprint)
            try:
                progress.unlink(missing_ok=True)
            except OSError:
                pass
        elif not is_complete(registry) and cursor > _read_cursor(progress, snapshot):
            payload = json.dumps({"coverage": snapshot, "after": cursor}).encode("ascii")
            atomic_write_bytes(progress, payload, sweep=False)
    return True


def ensure_bootstrapped(registry: Path) -> bool:
    """Prepare a complete owner index in resumable, yielding background slices."""
    if not supports_coverage():
        return False
    registry = Path(registry)
    try:
        if not registry.is_dir():
            return False
        if is_complete(registry):
            return True
        slice_start = time.thread_time_ns()
        with _coverage_lock(registry):
            _owners_root(registry).mkdir(exist_ok=True)
            (registry / _DISABLED).unlink(missing_ok=True)
            (_owners_root(registry) / _PUBLISHING).unlink(missing_ok=True)
            snapshot = _coverage_snapshot(registry)
            cursor = _read_cursor(_owners_root(registry) / _BOOTSTRAP_PROGRESS, snapshot)
            prior_versions = _read_receipt_versions(registry, snapshot["generation"])
        with os.scandir(registry) as entries:
            names = sorted(entry.name for entry in entries if entry.name.endswith(".json"))
        versions = {}
        fingerprint = 0
        for name in names:
            path = registry / name
            version = _receipt_version(path)
            if name > cursor and prior_versions.get(name) != version:
                try:
                    record = json.loads(path.read_text(encoding="utf-8"))
                except ValueError:
                    record = None
                if isinstance(record, dict):
                    record.setdefault("fire_id", path.stem)
                    record_owner_entry(registry, record)
            versions[name] = version
            fingerprint ^= _receipt_key(name, version)
            if time.thread_time_ns() - slice_start >= _BOOTSTRAP_SLICE_NS:
                if not _checkpoint(registry, snapshot, max(cursor, name)):
                    return False
                time.sleep(_BOOTSTRAP_YIELD_S)
                slice_start = time.thread_time_ns()
        return _checkpoint(registry, snapshot, None, versions, fingerprint)
    except (OSError, LockTimeout, ValueError):
        return False
