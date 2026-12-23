"""
coordinator_core.ops._distill_containment — the typed containment check the distill ops share.

Purpose: refuse a caller's run id, path, glob or repo root before a distill op
reads, writes or deletes outside the repo it was pointed at. Every check raises
DistillPathError and touches nothing.

Negative-spec: does not repair a value, and does not return resolved paths, so an
unlink acts on the entry the caller named. Imports only ``_path_guard`` and the
standard library.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath

from coordinator_core.ops._path_guard import contained_path, safe_id, strip_extended_length_prefix

# Equal to distill_scope.RUN_DIR_REL; a literal because that import would be circular.
DEFAULT_RUN_DIR_BASE = "state/scratch/artifact-distillation"

_SEPARATORS = re.compile(r"[\\/]")
_WILDCARDS = re.compile(r"[*?\[]")
_MOUNT_POINT = 0xA0000003  # st_reparse_tag of a Windows junction


class DistillPathError(ValueError):
    """A refused run id, path, glob or root; ``param`` names the input, ``path`` is its value."""

    def __init__(self, param: str, path: object, reason: str) -> None:
        super().__init__(f"{param}: refused path '{path}': {reason}")
        self.param = param
        self.path = path


def _is_git_part(part: str) -> bool:
    return part.casefold() == ".git"


def _require_string(param: str, value: object) -> str:
    if not isinstance(value, str) or not value:
        raise DistillPathError(param, value, "not a non-empty string")
    if "\0" in value:
        raise DistillPathError(param, value, "contains NUL")
    return value


def _lexical_parts(param: str, value: object) -> list[str]:
    """Apply the host-independent rules and return the parts that name something."""
    text = _require_string(param, value)
    windows = PureWindowsPath(text)
    if PurePosixPath(text).is_absolute() or windows.drive or windows.root:
        raise DistillPathError(param, text, "absolute or drive path")
    parts = [p for p in _SEPARATORS.split(text) if p not in ("", ".")]
    if ".." in parts:
        raise DistillPathError(param, text, "contains a '..' part")
    if any(_is_git_part(p) for p in parts):
        raise DistillPathError(param, text, "names a .git path")
    if not parts:
        raise DistillPathError(param, text, "names nothing below the root")
    return parts


def _require_resolved_inside(root: Path, candidate: Path, param: str, value: object) -> None:
    try:
        resolved = contained_path(candidate, [root])
        resolved_root = root.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise DistillPathError(param, value, f"cannot be resolved ({exc})") from exc
    if resolved is None:
        raise DistillPathError(param, value, "resolves outside the repo")
    relative = os.path.relpath(
        strip_extended_length_prefix(str(resolved)),
        strip_extended_length_prefix(str(resolved_root)),
    )
    if relative == os.curdir:
        raise DistillPathError(param, value, "resolves to the repo root itself")
    if any(_is_git_part(p) for p in _SEPARATORS.split(relative)):
        raise DistillPathError(param, value, "resolves under .git")


def require_contained(root: Path, param: str, value: object) -> Path:
    """Return ``root / value``, unresolved, if ``value`` is a relative path staying below ``root``."""
    _lexical_parts(param, value)
    candidate = Path(root) / value
    _require_resolved_inside(Path(root), candidate, param, value)
    return candidate


def require_glob(root: Path, param: str, pattern: object) -> None:
    """Check a glob: lexical rules on all of it, containment on its literal leading directory.

    Matches still need ``require_match``: a wildcard can reach ``.git`` or a symlink.
    """
    parts = _lexical_parts(param, pattern)
    literal: list[str] = []
    for part in parts:
        if _WILDCARDS.search(part):
            break
        literal.append(part)
    if literal:
        require_contained(root, param, "/".join(literal))


def require_match(root: Path, param: str, path: str | os.PathLike[str]) -> Path:
    """Return a path found by a walk or glob if it resolves inside ``root`` and not under ``.git``."""
    candidate = Path(root) / path
    _require_resolved_inside(Path(root), candidate, param, path)
    return candidate


def require_run_id(param: str, value: object) -> str:
    """Return ``value`` if it is a safe single-segment id other than ``.git``."""
    if not isinstance(value, str) or not safe_id(value) or _is_git_part(value):
        raise DistillPathError(param, value, "not a safe id")
    return value


def require_run_dir(
    root: Path, param: str, run_id: object, base: str = DEFAULT_RUN_DIR_BASE
) -> Path:
    """Return ``root/base/run_id`` if the id is safe, the path is contained and it is not a symlink."""
    relative = f"{base}/{require_run_id(param, run_id)}"
    run_dir = require_contained(root, param, relative)
    if run_dir.is_symlink():
        raise DistillPathError(param, relative, "run directory is a symlink")
    return run_dir


def require_repo_root(param: str, value: object) -> Path:
    """Return ``value`` if it is an existing git worktree root or ``.git`` folder."""
    root = Path(_require_string(param, value))
    dot_git = root / ".git"
    try:
        if dot_git.is_dir():
            return root
        if dot_git.is_file():
            with dot_git.open("rb") as handle:
                if handle.read(7) == b"gitdir:":
                    return root
        if _is_git_part(root.name) and (root / "HEAD").is_file():
            return root
    except OSError as exc:
        raise DistillPathError(param, value, f"cannot be read ({exc})") from exc
    raise DistillPathError(param, value, "not a git worktree root or .git folder")


def require_absolute_root(param: str, value: object) -> Path:
    """Return ``value`` as a Path if it is an absolute path string."""
    root = Path(_require_string(param, value))
    if not root.is_absolute():
        raise DistillPathError(param, value, "not an absolute path")
    return root


def is_link(path: str | Path) -> bool:
    """True for a symlink or a Windows junction; False when nothing is there."""
    try:
        found = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(found.st_mode) or getattr(found, "st_reparse_tag", 0) == _MOUNT_POINT


def unsafe_path(worktree_root: Path, path: Path, *, deep: bool = False) -> str | None:
    """The repo-relative path that makes ``path`` unsafe to delete, else None: a link or junction on
    the way to it (``deep``: or anywhere below it), a resolution outside the repo, or a failed read."""
    rel = Path(os.path.relpath(path, worktree_root)).as_posix()
    try:
        current = Path(worktree_root)
        for part in rel.split("/"):
            current = current / part
            if is_link(current):
                return current.relative_to(worktree_root).as_posix()
        require_contained(worktree_root, "warp delete", rel)
        pending = [str(path)] if deep and os.path.isdir(path) else []
        while pending:
            with os.scandir(pending.pop()) as it:
                for entry in it:
                    if is_link(entry.path):
                        return Path(os.path.relpath(entry.path, worktree_root)).as_posix()
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
    except (OSError, ValueError):
        return rel
    return None
