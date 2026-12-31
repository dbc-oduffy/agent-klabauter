"""coordinator_core.bash_guards._unborn_scratch_repo -- the destructive-rm guard's exemptions
for removing a whole repo under an enclosing repo's scratch/: a history-less repo, or a clone
provably recoverable by re-clone.

`is_unborn_scratch_repo` and `clone_failures` are spawn-free. `scratch_clone_failures` runs two bounded git reads
(`rev-list`, `status`) and is called only for a scratch repo root the guard would otherwise refuse.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

UNPUSHED = "unpushed local ref"
STASH = "stash present"
UNTRACKED = "untracked files"
MODIFIED = "modified files"
UNREADABLE = "git state unreadable"


def _in_scratch(root: str) -> bool:
    parts = os.path.normpath(os.path.abspath(root)).split(os.sep)
    return any(
        parts[i] == "scratch" and os.path.exists(os.sep.join(parts[:i] + [".git"]))
        for i in range(1, len(parts) - 1)
    )


def is_unborn_scratch_repo(root: str) -> bool:
    """True when root is a non-bare repo inside a `scratch/` directory of an enclosing repo and
    its store holds no refs, packed refs, stash or reflog: deleting it loses only scratch files.

    TRAP: an empty refs/ tree is the only no-history proof; a repo with any ref, even unpushed,
    stays denied. Spawn-free.
    """
    gitdir = os.path.join(root, ".git")
    if not os.path.isdir(gitdir):
        return False
    if not _in_scratch(root):
        return False
    try:
        for _dirpath, _dirs, files in os.walk(os.path.join(gitdir, "refs")):
            if files:
                return False
        packed = os.path.join(gitdir, "packed-refs")
        if os.path.isfile(packed) and any(
            line.strip() and not line.startswith("#")
            for line in open(packed, encoding="utf-8", errors="replace")
        ):
            return False
    except OSError:
        return False
    return not os.path.exists(os.path.join(gitdir, "logs"))


GitRunner = Callable[[List[str], Optional[str]], Tuple[int, str]]


def _git(run_git: GitRunner, root: str, *args: str) -> str | None:
    try:
        rc, out = run_git(list(args), root)
    except (OSError, subprocess.SubprocessError):
        return None
    return out if rc == 0 else None


# Bounds the network call: no credential prompt, abort an HTTP transfer stalled for 2s.
_LS_REMOTE_BOUNDED = (
    "-c", "credential.interactive=never", "-c", "core.askPass=",
    "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=2",
)


def _remote_advertised_tag_commits(run_git: GitRunner, root: str) -> list[str]:
    """Commit ids of local tags that `origin` advertises under the same name and object; [] when
    none, or when the remote cannot be read (the caller then keeps the tag ahead = UNPUSHED).
    """
    local = _git(
        run_git, root, "for-each-ref", "--format=%(refname) %(objectname) %(*objectname)", "refs/tags"
    )
    remote = (
        _git(run_git, root, *_LS_REMOTE_BOUNDED, "ls-remote", "--tags", "origin") if local else None
    )
    if not local or not remote:
        return []
    advertised: dict[str, str] = {}
    for line in remote.splitlines():
        oid, _, ref = line.partition("\t")
        if oid and ref and not ref.endswith("^{}"):
            advertised[ref.strip()] = oid.strip()
    commits: list[str] = []
    for line in local.splitlines():
        parts = line.split()
        if len(parts) >= 2 and advertised.get(parts[0]) == parts[1]:
            commits.append(parts[2] if len(parts) > 2 else parts[1])
    return commits


def scratch_clone_failures(root: str, run_git: GitRunner) -> list[str] | None:
    """None when root is not a non-bare repo under an enclosing repo's `scratch/` (the predicate
    does not apply). Otherwise the failed recoverable-by-re-clone conditions, a subset of
    UNPUSHED, STASH, UNTRACKED, MODIFIED (UNREADABLE if git cannot be read); [] means removing
    root loses nothing a re-clone does not restore.

    `run_git(args, cwd) -> (rc, stdout)` is the caller's shared git runner (args exclude `git`);
    any rc != 0 reads as UNREADABLE.

    TRAP: a repo with no remote-tracking refs fails UNPUSHED as soon as it has any local ref;
    a detached HEAD is counted as a local ref. A local tag is not under refs/remotes, so when
    tips are ahead of --remotes, tags `origin` advertises (same name and object) are subtracted
    via `ls-remote` before UNPUSHED is decided. Spawns: 2 (rev-list, status) when clean, 4 when a
    tag is ahead. Ignored files are not checked.
    """
    if not os.path.isdir(os.path.join(root, ".git")) or not _in_scratch(root):
        return None
    return clone_failure(root, run_git)


def _has_stash(gitdir: str) -> bool:
    if os.path.exists(os.path.join(gitdir, "refs", "stash")):
        return True
    try:
        with open(os.path.join(gitdir, "packed-refs"), encoding="utf-8", errors="replace") as fh:
            return any(line.rstrip().endswith(" refs/stash") for line in fh)
    except FileNotFoundError:
        return False


#: Above this size of the index git itself is the faster reader of the work tree.
_INDEX_BYTES_READ = 512 * 1024


def _refs(gitdir: str) -> dict[str, str]:
    """Every ref with its value. Raises OSError when one cannot be read."""
    found: dict[str, str] = {}
    try:
        with open(os.path.join(gitdir, "packed-refs"), encoding="utf-8") as fh:
            for line in fh:
                value, _, name = line.rstrip("\n").partition(" ")
                if name.startswith("refs/"):
                    found[name] = value
    except FileNotFoundError:
        pass
    folders = ["refs"]
    while folders:
        folder = folders.pop()
        with os.scandir(os.path.join(gitdir, folder)) as entries:
            for entry in entries:
                name = f"{folder}/{entry.name}"
                if entry.is_symlink():
                    raise OSError(f"{name} is a link")
                if entry.is_dir():
                    folders.append(name)
                elif not name.endswith(".lock"):
                    with open(entry.path, encoding="utf-8") as fh:
                        found[name] = fh.read().strip()
    return found


def _all_pushed(gitdir: str) -> bool:
    """True when each branch, each tag and a detached HEAD is itself the tip of a remote-tracking ref."""
    refs = _refs(gitdir)
    tips = {value for name, value in refs.items() if name.startswith(("refs/heads/", "refs/tags/"))}
    with open(os.path.join(gitdir, "HEAD"), encoding="utf-8") as fh:
        head = fh.read().strip()
    if not head.startswith("ref:"):
        tips.add(head)
    # trap: a repository with a reftable store shows no ref here, so no tip at all proves nothing.
    return bool(tips) and tips <= {value for name, value in refs.items() if name.startswith("refs/remotes/")}


def _nothing_uncommitted(root: str, gitdir: str) -> bool:
    from coordinator_core.git.git_state import read_index_paths
    from coordinator_core.git.scoped_worktree_status import scoped_worktree_status

    if os.path.getsize(os.path.join(gitdir, "index")) > _INDEX_BYTES_READ:
        return False
    folders = {path.split("/", 1)[0] for path in read_index_paths(root) if "/" in path}
    with os.scandir(root) as entries:
        folders.update(e.name for e in entries if e.name != ".git" and e.is_dir(follow_symlinks=False))
    found = scoped_worktree_status(Path(root), [], sorted(folders), [":(glob)*"])
    return found is not None and not found[0]


def clone_failures(roots: Sequence[str]) -> dict[str, list[str]]:
    """The answers of `clone_failure` that the files of the repositories give without git: `[]` for each root that
    provably loses nothing. A root that is missing here has to be asked of git."""
    known: dict[str, list[str]] = {}
    for root in roots:
        gitdir = os.path.join(root, ".git")
        try:
            if os.path.isdir(gitdir) and not _has_stash(gitdir) and _all_pushed(gitdir) and _nothing_uncommitted(root, gitdir):
                known[root] = []
        except Exception:  # invariant: what cannot be read is not proven
            continue
    return known


def clone_failure(root: str, run_git: GitRunner) -> list[str]:
    """`scratch_clone_failures` for the repository at `root`, wherever it lies. A bare one has no files to ask about.
    Where `.git` is a file the history lies elsewhere and stays, so only the files count."""
    gitdir = os.path.join(root, ".git")
    bare = not os.path.lexists(gitdir)
    if bare:
        gitdir = root
    elif not os.path.isdir(gitdir):
        return _file_failures(root, run_git)
    failed: list[str] = []

    try:
        if _has_stash(gitdir):
            failed.append(STASH)
    except OSError:
        return [UNREADABLE]

    tips = ["--branches", "--tags"]
    try:
        with open(os.path.join(gitdir, "HEAD"), encoding="utf-8", errors="replace") as fh:
            if not fh.read().startswith("ref:"):
                tips.append("HEAD")
    except OSError:
        return [UNREADABLE]
    ahead = _git(run_git, root, "rev-list", "--max-count=1", *tips, "--not", "--remotes")
    if ahead is not None and ahead.strip():
        pushed = _remote_advertised_tag_commits(run_git, root)
        if pushed:
            ahead = _git(run_git, root, "rev-list", "--max-count=1", *tips, "--not", "--remotes", *pushed)
    files = [] if bare else _file_failures(root, run_git)
    if ahead is None or files == [UNREADABLE]:
        return [UNREADABLE]
    if ahead.strip():
        failed.insert(0, UNPUSHED)
    return failed + files


def _file_failures(root: str, run_git: GitRunner) -> list[str]:
    status = _git(run_git, root, "status", "--porcelain=v1", "--untracked-files=all", "--no-renames")
    if status is None:
        return [UNREADABLE]
    failed: list[str] = []
    lines = [ln for ln in status.splitlines() if ln]
    if any(ln.startswith("??") for ln in lines):
        failed.append(UNTRACKED)
    if any(not ln.startswith("??") for ln in lines):
        failed.append(MODIFIED)
    return failed
