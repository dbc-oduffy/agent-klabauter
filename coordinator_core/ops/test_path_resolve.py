"""Resolve bare test paths to their subproject and group them by pytest rootdir.

A repo whose code lives in a subproject receives test paths relative to that subproject
(``tests/test_x.py``). ``resolve_target`` maps a path absent under the repo root to the one tracked
file it names; ``group_by_rootdir`` groups resolved targets by the nearest pytest root so each group
runs from its own rootdir.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional, Sequence

#: Files whose presence marks a directory as a pytest rootdir.
ROOT_MARKERS = ("pyproject.toml", "conftest.py", "pytest.ini", "setup.cfg", "tox.ini")


#: Seconds a single ``git ls-files`` read may take before the resolver treats git as unable to answer.
_LS_FILES_TIMEOUT_S = 60


@dataclass(frozen=True)
class Resolved:
    """``path``: the target (with any ``::`` suffix), repo-relative POSIX when resolved; ``rootdir``: the
    pytest rootdir of ``path``; ``candidates``: every tracked match when the target was not found under the
    root (one entry when mapped, several when ambiguous, empty when unmatched); ``resolved``: False when the
    target is absent and unmapped (zero or several candidates)."""

    path: str
    rootdir: Path
    candidates: tuple[str, ...] = ()
    resolved: bool = True


def _posix(value: str) -> str:
    return value.replace("\\", "/")


def rootdir_for(root: Path, rel: str) -> Path:
    """Nearest ancestor of ``root/rel`` (stopping at ``root``) holding a pytest root marker; ``root`` when none below it."""
    root = Path(root)
    current = (root / _posix(rel).split("::", 1)[0]).parent
    while current != root and root in current.parents:
        if any((current / marker).exists() for marker in ROOT_MARKERS):
            return current
        current = current.parent
    return root


def tracked_files(root: Path) -> list[str]:
    """Tracked repo-relative POSIX paths from one ``git ls-files``; empty when git cannot answer."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files"], capture_output=True, text=True, timeout=_LS_FILES_TIMEOUT_S,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if out.returncode != 0:
        return []
    return [_posix(line) for line in out.stdout.splitlines() if line]


class _Lister:
    """Calls ``tracked`` at most once, on first use."""

    def __init__(self, tracked: Optional[Callable[[], Sequence[str]]], root: Path) -> None:
        self._tracked = tracked
        self._root = root
        self._files: Optional[Sequence[str]] = None

    def files(self) -> Sequence[str]:
        if self._files is None:
            self._files = list(self._tracked()) if self._tracked is not None else tracked_files(self._root)
        return self._files


def resolve_target(
    root: Path, target: str, tracked: Optional[Callable[[], Sequence[str]]] = None,
    *, _lister: Optional[_Lister] = None,
) -> Resolved:
    """Map one handed target to its repo-relative path and rootdir, keeping any ``::`` suffix.

    A path existing under ``root`` is kept as is. Otherwise it matches tracked files ending in ``/<path>``
    (``tracked`` is an injectable zero-arg ``git ls-files`` reader, called lazily). Exactly one match maps;
    zero or several leave the target unresolved with ``candidates`` listed. An option-shaped target is kept.
    Use ``resolve_targets`` for a batch so ``git ls-files`` runs at most once.
    """
    root = Path(root)
    target = _posix(target)
    path, sep, suffix = target.partition("::")
    if target.startswith("-") or (root / path).exists():
        return Resolved(target, rootdir_for(root, path) if not target.startswith("-") else root)
    lister = _lister or _Lister(tracked, root)
    tail = "/" + path.lstrip("/")
    matches = tuple(sorted(f for f in lister.files() if f.endswith(tail)))
    if len(matches) == 1:
        return Resolved(matches[0] + sep + suffix, rootdir_for(root, matches[0]), matches)
    return Resolved(target, root, matches, resolved=False)


def resolve_targets(
    root: Path, targets: Sequence[str], tracked: Optional[Callable[[], Sequence[str]]] = None,
) -> list[Resolved]:
    """``resolve_target`` over a batch sharing one lazy ``git ls-files`` read (none when every target exists)."""
    lister = _Lister(tracked, Path(root))
    return [resolve_target(root, t, _lister=lister) for t in targets]


def group_by_rootdir(root: Path, targets: Sequence[str]) -> dict[Path, list[str]]:
    """Group repo-relative ``targets`` by pytest rootdir, each made relative to its rootdir (``::`` kept).
    An option-shaped target joins the repo-root group."""
    root = Path(root)
    groups: dict[Path, list[str]] = {}
    for target in targets:
        target = _posix(target)
        if target.startswith("-"):
            groups.setdefault(root, []).append(target)
            continue
        path, sep, suffix = target.partition("::")
        rootdir = rootdir_for(root, path)
        rel = (root / path).relative_to(rootdir).as_posix()
        groups.setdefault(rootdir, []).append(rel + sep + suffix)
    return groups
