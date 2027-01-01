"""coordinator_core.ops.unique_git_work -- does a folder about to be deleted hold git work that
exists nowhere else?

For the unattended cleaners. Every doubt (unreadable folder, git not answering, too many
repositories) reads as "yes, it does": the caller keeps the folder.
"""

from __future__ import annotations

import os
import stat
from collections import deque
from typing import Callable, Optional

GENERATES = []

MAX_REPOSITORIES = 4
_CHECK_EVERY = 64
_BARE = frozenset({"HEAD", "objects", "refs"})
_TEST_TEMP_PREFIX = "pytest-of-"


class TooBig(Exception):
    """`expired` became true before every folder was read."""


def repositories_under(top: str, expired: Callable[[], bool], skip_top: bool = False) -> "Optional[list[str]]":
    """Every git repository at or under `top`, bare ones and submodule stores included; None when a
    folder cannot be read. Links are never followed and pytest's own temp trees are not searched.
    `skip_top` leaves out `top` itself. Stops after `MAX_REPOSITORIES` + 1. Raises `TooBig`."""
    from coordinator_core.ops.repo_scratch_sweep import _is_link

    found: "list[str]" = []
    queue, n = deque([top]), 0
    while queue:
        if expired():
            raise TooBig
        cur = queue.popleft()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        names = {e.name for e in entries}
        store = _BARE <= names
        if (".git" in names or (store and os.path.basename(cur) != ".git")) and not (skip_top and cur == top):
            found.append(cur)
            if len(found) > MAX_REPOSITORIES:
                return found
        for e in entries:
            n += 1
            if n % _CHECK_EVERY == 0 and expired():
                raise TooBig
            if e.name.startswith(_TEST_TEMP_PREFIX) or (store and e.name == "objects"):
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                return None
            if stat.S_ISDIR(st.st_mode) and not _is_link(st):
                queue.append(e.path)
    return found


def holds_repository(top: str, expired: Callable[[], bool]) -> bool:
    """True when `top` holds any git repository, or when that cannot be told. No spawn: for a cleaner
    that runs too often to ask git, which leaves the folder to one that does (`work_only_in`)."""
    try:
        return repositories_under(top, expired) != []
    except TooBig:
        return True


def _plain(path: str) -> str:
    """trap: git cannot open a repository under Windows' `\\\\?\\` prefix, which cleaners walk with."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[8:]
    return path[4:] if path.startswith("\\\\?\\") else path


def _git_in(root: str):
    """A `clone_failure` runner bound to the repository at `root`.

    trap: without `--git-dir`, git answers for the ENCLOSING repository when `root`'s own store is
    damaged, and an ignored folder there reads as clean and pushed."""
    from coordinator_core.git.run import run_git

    root = _plain(root)
    gitdir = os.path.join(root, ".git")
    where = ["--git-dir", gitdir, "--work-tree", root] if os.path.lexists(gitdir) else ["--git-dir", root]

    def run(args, cwd):
        r = run_git([*where, *args], cwd=_plain(str(cwd)))
        return (1 if r.timed_out else r.returncode), r.stdout

    return run


def work_only_in(top: str, expired: Callable[[], bool], skip_top: bool = False) -> str:
    """Why `top` must stay, or '' when deleting it loses no git work: every repository inside is
    clean, without untracked files, stashes or unpushed commits. Raises `TooBig`. At most `MAX_REPOSITORIES`;
    two git reads for each whose own files do not tell."""
    repositories = repositories_under(top, expired, skip_top)
    if repositories is None:
        return "a folder inside cannot be read"
    if len(repositories) > MAX_REPOSITORIES:
        return f"more than {MAX_REPOSITORIES} git repositories inside"
    if not repositories:
        return ""
    from coordinator_core.bash_guards._unborn_scratch_repo import clone_failure, clone_failures

    known = clone_failures(repositories)
    for root in repositories:
        if os.path.isfile(os.path.join(root, ".git")):
            # Its commits can hang on a HEAD kept elsewhere, which the two reads do not see.
            return f"linked worktree or submodule at {root}"
        failed = known[root] if root in known else clone_failure(root, _git_in(root))
        if failed:
            return f"{', '.join(failed)} in {root}"
    return ""
