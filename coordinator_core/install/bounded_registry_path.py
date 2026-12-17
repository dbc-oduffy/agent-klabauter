"""Per-mount deadline for filesystem touches of registry-named paths during setup.

``touch_registry_path`` runs a caller's stat/iterdir/read under
``bounded_io.run_bounded`` keyed on the path's MOUNT, so many registry keys on
one frozen mount cost one stall and one WARN. ``mount_of`` derives the mount
without touching the target; ``is_repo_key`` filters out registry keys that
name no repo, which discovery must never touch.
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Optional, TypeVar

from coordinator_core.bounded_io import READ_DEADLINE_SECS, read_bytes_bounded, run_bounded, IoIndeterminate

T = TypeVar("T")

_MOUNT_KEY_PREFIX = "registry-path:"
_MOUNT_TABLE_PATH = "/proc/self/mounts"
_FALLBACK_CONTAINER_KEYS = frozenset({"repos.fleet_root"})
_STORE_SEGMENTS = frozenset({"store", "stores"})
_STORE_SEGMENT_SUFFIXES = ("_store_dir", "_store_root", "_store_path", "_store_dirs")

_state_lock = threading.Lock()
_warned_mounts: "set[str]" = set()
_mount_table: "Optional[list[str]]" = None
_mount_table_loaded = False
_container_keys: "Optional[frozenset[str]]" = None
_TIMED_OUT = object()


def _is_windows() -> bool:
    return sys.platform.startswith("win")


def _load_mount_table() -> "Optional[list[str]]":
    """Mount points from the kernel table, read once under the bound; ``None`` when unavailable."""
    global _mount_table, _mount_table_loaded
    with _state_lock:
        if _mount_table_loaded:
            return _mount_table
    points: "Optional[list[str]]" = None
    if not _is_windows():
        try:
            raw = read_bytes_bounded(_MOUNT_TABLE_PATH, deadline=READ_DEADLINE_SECS)
        except (IoIndeterminate, OSError):
            raw = None
        if raw:
            parsed = []
            for line in raw.decode("utf-8", "replace").splitlines():
                fields = line.split()
                if len(fields) >= 2:
                    parsed.append(fields[1].replace("\\040", " "))
            points = parsed or None
    with _state_lock:
        _mount_table = points
        _mount_table_loaded = True
    return points


def mount_of(path: str) -> str:
    """Name the mount ``path`` lives on, without touching the filesystem.

    Windows: the drive or UNC anchor. POSIX: the longest mount-table prefix, or
    the first two path components when no table can be read.
    """
    text = str(path)
    if _is_windows():
        anchor = PureWindowsPath(text).anchor
        return anchor.rstrip("\\/").lower() + "\\" if anchor else text
    pure = PurePosixPath(text)
    table = _load_mount_table()
    if table:
        best = ""
        for point in table:
            if point == "/" or pure == PurePosixPath(point) or PurePosixPath(point) in pure.parents:
                if len(point) > len(best):
                    best = point
        if best:
            return best
    parts = pure.parts
    if len(parts) >= 3:
        return str(PurePosixPath(parts[0], parts[1], parts[2]))
    return str(pure)


def _container_registry_keys() -> "frozenset[str]":
    global _container_keys
    if _container_keys is not None:
        return _container_keys
    found: "Optional[frozenset[str]]" = None
    for parent in Path(__file__).resolve().parents:
        cand = parent / "coordinator" / "bin" / "lib"
        if (cand / "git_hook_install.py").is_file():
            cand_str = str(cand)
            inserted = cand_str not in sys.path
            if inserted:
                sys.path.insert(0, cand_str)
            try:
                import git_hook_install  # noqa: PLC0415

                found = frozenset(git_hook_install._CONTAINER_REGISTRY_KEYS)
            except Exception:
                found = None
            finally:
                if inserted:
                    try:
                        del sys.path[sys.path.index(cand_str)]
                    except ValueError:
                        pass
            break
    _container_keys = found if found is not None else _FALLBACK_CONTAINER_KEYS
    return _container_keys


def is_repo_key(key: str) -> bool:
    """True only for a ``repos.*`` key that names a repo.

    Rejects container keys (``git_hook_install._CONTAINER_REGISTRY_KEYS``) and
    store-namespace keys, whose values are data stores, never repo roots.
    """
    if not isinstance(key, str) or not key.startswith("repos."):
        return False
    if key in _container_registry_keys():
        return False
    for segment in key.split(".")[1:]:
        if segment in _STORE_SEGMENTS or segment.endswith(_STORE_SEGMENT_SUFFIXES):
            return False
    return True


def touch_registry_path(key: str, path: str, fn: Callable[[], T], *, default: T) -> T:
    """Return ``fn()`` bounded per mount of ``path``, or ``default`` if the mount did not answer.

    A stalled mount prints one ``[WARN]`` naming the first key and the mount;
    later keys on that mount return ``default`` at once. Exceptions ``fn``
    raises inside the deadline propagate.
    """
    mount = mount_of(path)
    result = run_bounded(
        _MOUNT_KEY_PREFIX + mount, fn, deadline=READ_DEADLINE_SECS, default=_TIMED_OUT  # type: ignore[arg-type]
    )
    if result is not _TIMED_OUT:
        return result  # type: ignore[return-value]
    with _state_lock:
        first = mount not in _warned_mounts
        _warned_mounts.add(mount)
    if first:
        print(
            f"[WARN] registry key {key} on mount {mount} did not answer within "
            f"{READ_DEADLINE_SECS}s; skipped"
        )
    return default


def _reset_for_tests() -> None:
    global _mount_table, _mount_table_loaded, _container_keys
    with _state_lock:
        _warned_mounts.clear()
        _mount_table = None
        _mount_table_loaded = False
        _container_keys = None
