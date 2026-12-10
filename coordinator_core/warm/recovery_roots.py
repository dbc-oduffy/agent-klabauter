"""Exact checkout eligibility for unattended workflow recovery."""
from functools import lru_cache
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic

from coordinator_core import run_scratch
from coordinator_core.git import call_io_scope
from coordinator_core.git.git_dir import resolve_git_dir

_REGISTRY_READ_GRACE_SECONDS = 5.0
_registry_lock = Lock()
_last_good = None
_DETACHED_OPERATION_MARKERS = (
    ("rebase-merge/head-name", "rebase-merge/onto", "rebase-merge/orig-head"),
    ("rebase-apply/head-name", "rebase-apply/onto", "rebase-apply/orig-head"),
    ("BISECT_START", "BISECT_LOG"),
    ("CHERRY_PICK_HEAD", "MERGE_MSG"),
)


def _signature(path: Path) -> tuple[int, ...]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return ()
    return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino


@lru_cache(maxsize=1)
def _registered_roots(files: tuple[Path, ...], signatures: tuple[tuple[int, ...], ...]) -> frozenset[Path] | None:
    from coordinator_core.machine_resolver import _read_registry_file_strict

    entries = {}
    for path in files:
        data = _read_registry_file_strict(path)
        if data is None:
            return None
        entries.update(data)
    return frozenset(
        Path(value).resolve()
        for key, value in entries.items()
        if key.startswith("repos.") and isinstance(value, str) and Path(value).is_absolute()
    )


def registered_roots() -> frozenset[Path]:
    from coordinator_core.machine_resolver import registry_dir

    global _last_good
    with _registry_lock:
        try:
            home = registry_dir()
        except (OSError, RuntimeError, ValueError):
            return frozenset()
        files = (home / "registry.toml", home / "registry.local.toml")
        try:
            roots = _registered_roots(files, tuple(_signature(path) for path in files))
        except (OSError, RuntimeError, ValueError):
            roots = None
        observed = monotonic()
        if roots is not None:
            _last_good = files, observed, roots
            return roots
        if _last_good is not None:
            prior_files, recorded, prior_roots = _last_good
            if files == prior_files and observed - recorded < _REGISTRY_READ_GRACE_SECONDS:
                return prior_roots
        return frozenset()


def _excluded_roots() -> tuple[str, ...]:
    def compute() -> tuple[str, ...]:
        found = []
        for key in ("paths.scratch_root", "paths.build_root"):
            try:
                value = run_scratch.configured(key)
                if value:
                    found.append(os.path.normcase(str(Path(value).resolve())))
            except (OSError, RuntimeError, ValueError):
                continue
        return tuple(found)

    return call_io_scope.memo("recovery-excluded-roots", "", compute)


def served_root_excluded(root: Path) -> bool:
    """True when ``root`` equals or sits under the configured scratch or build root; an unset key excludes nothing."""
    excluded = _excluded_roots()
    if not excluded:
        return False
    try:
        resolved = os.path.normcase(str(Path(root).resolve()))
    except (OSError, RuntimeError, ValueError):
        return False
    return any(resolved == base or resolved.startswith(base.rstrip(os.sep) + os.sep) for base in excluded)


def eligible(root: Path, registered: frozenset[Path]) -> bool:
    try:
        root = root.resolve()
        if root not in registered:
            return False
        if served_root_excluded(root):
            return False
        git_dir = resolve_git_dir(root)
        with (git_dir / "HEAD").open("rb") as stream:
            ref = stream.readline(1024).rstrip(b"\r\n")
        if ref.startswith(b"ref: refs/heads/"):
            return len(ref) > len(b"ref: refs/heads/")
        if not re.fullmatch(rb"(?:[0-9a-f]{40}|[0-9a-f]{64})", ref):
            return False
        return any(all((git_dir / name).is_file() for name in markers)
                   for markers in _DETACHED_OPERATION_MARKERS)
    except (OSError, RuntimeError, ValueError):
        return False


def idle_eligible(root: Path) -> bool:
    return eligible(root, registered_roots())
