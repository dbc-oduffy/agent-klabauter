"""coordinator_core.bash_guards._rm_repo_lookup -- which repository a folder is in, for the targets of one recursive
delete, by looking for `.git` upwards; git is started once per repository found and never for a folder outside one
(state/apm-rulings/2026-12/2026-12-24-recursive-delete-late-answer.md, part 1).

Not `coordinator_core.git.repo_root`: its answers outlive the command, and an unreadable folder reads as "no
repository" there."""

from __future__ import annotations

import os
import time
from typing import Callable, Dict, List, Optional, Tuple

#: Each makes git's answer depend on more than the folders above the target.
_GIT_DISCOVERY_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_CEILING_DIRECTORIES",
)
#: Where to ask git: at the folder in question itself.
_ITSELF = ""


class RepoLookup:
    """One per command. `run_git(args) -> (rc, stdout)` is the caller's memoised runner."""

    def __init__(self, run_git: Callable[[List[str]], Tuple[int, str]]) -> None:
        self._run_git = run_git
        #: Folder -> the folder to ask git at, `_ITSELF`, or None outside any repository.
        self._ask_at: Dict[str, Optional[str]] = {}

    def toplevel(self, folder: str) -> str:
        """What `git -C <folder> rev-parse --show-toplevel` prints, "" when it fails.

        invariant: `folder` has its links resolved (`_dc_rm._abs_path`); the climb is by name, so a link into a
        repository would read as outside."""
        at = self._where(folder)
        if at is None:
            return ""
        # git confirms the find: an empty `.git`, a foreign owner or core.worktree make its answer another one.
        rc, out = self._run_git(["-C", at or folder, "rev-parse", "--show-toplevel"])
        return out.strip() if rc == 0 else ""

    def in_git_dir(self, folder: str) -> bool:
        """`folder` is a bare repository or a separate git dir, or lies in one."""
        at = self._where(folder)
        try:
            return bool(at) and not _there(at + "/.git") and _is_git_dir(at)
        except (OSError, ValueError):
            return False

    def is_outside(self, path: str) -> bool:
        """No repository holds `path`; False when the lookup failed."""
        return self._where(path if os.path.isdir(path) else os.path.dirname(path)) is None

    def _where(self, folder: str) -> Optional[str]:
        if not os.path.isabs(folder) or any(name in os.environ for name in _GIT_DISCOVERY_ENV):
            return _ITSELF
        climbed: List[str] = []
        here = folder
        while here not in self._ask_at:
            climbed.append(here)
            above = os.path.dirname(here)
            try:
                found = _there(here + "/.git") or _is_git_dir(here)
            except (OSError, ValueError):
                self._ask_at[here] = _ITSELF
                break
            if found or above == here:
                self._ask_at[here] = here if found else None
                break
            here = above
        for below in reversed(climbed):
            if below not in self._ask_at:
                at = self._ask_at[os.path.dirname(below)]
                self._ask_at[below] = below if at and _on_another_disk(below) else at
        return self._ask_at[folder]


#: `held_repositories` stops there. Far above any folder of repositories, and a few ms for a large package folder.
_LOOK_ENTRIES, _LOOK_SECONDS = 4000, 0.1


def _is_repository(folder: str) -> bool:
    """An empty `.git` folder makes none.
    trap: Windows reports a file in a folder that is not there as another error than a missing file, and `_there`
    raises on it."""
    git = folder + "/.git"
    return os.path.isfile(git) or (os.path.isdir(git) and _there(git + "/HEAD")) or _is_git_dir(folder)


def held_repositories(folder: str) -> Tuple[List[str], bool]:
    """(the repositories directly in `folder`, whether all of it was looked at). No process start."""
    found: List[str] = []
    until = time.monotonic() + _LOOK_SECONDS
    try:
        with os.scandir(folder) as entries:
            for seen, entry in enumerate(entries):
                if seen >= _LOOK_ENTRIES or time.monotonic() > until:
                    return found, False
                if entry.is_dir(follow_symlinks=False) and _is_repository(entry.path):
                    found.append(entry.path)
    except (OSError, ValueError):
        return found, False
    return found, True


def _there(path: str) -> bool:
    """Raises on any failure but "not there"."""
    try:
        os.stat(path)
    except FileNotFoundError as exc:
        # Windows files a lost network share and an over-long path under the same exception.
        if getattr(exc, "winerror", None) not in (None, 2):
            raise
        return False
    return True


def _is_git_dir(folder: str) -> bool:
    """A bare repository or a separate git dir, whose core.worktree can name a work tree elsewhere."""
    return _there(folder + "/HEAD") and (
        _there(folder + "/commondir") or (_there(folder + "/objects") and _there(folder + "/refs"))
    )


def _on_another_disk(folder: str) -> bool:
    """git stops looking at a mount point, but not on Windows."""
    if os.name == "nt":
        return False
    try:
        return os.stat(folder).st_dev != os.stat(os.path.dirname(folder)).st_dev
    except OSError:
        return True
