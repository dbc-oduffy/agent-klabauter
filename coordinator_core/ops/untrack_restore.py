"""Restore the bytes of files an untrack commit removed from the index, on a box that takes the commit.

A commit that lands an untrack row names each removed path in an `Untracks:` trailer. Git deletes such a
file from any worktree that fast-forwards or merges onto the commit; `restore_between` writes it back from
the commit's first parent. It never overwrites an existing file and never stages anything."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Optional, Sequence

from coordinator_core.ops.dispatch_emit.untrack_rows import TRAILER_KEY, parse_untrack_trailers

_ZERO_SHA = "0" * 40
_REGULAR_MODES = ("100644", "100755")


def _git(repo: Path, *args: str, binary: bool = False) -> Any:
    from coordinator_core.git.run import run_git

    return run_git(list(args), cwd=str(repo), binary=binary)


def _unsafe(repo: Path, rel: str) -> Optional[str]:
    """Why `rel` may not be written under `repo`, else None."""
    pure = PurePosixPath(rel.replace("\\", "/"))
    if not rel or pure.is_absolute() or Path(rel).is_absolute() or ".." in pure.parts or rel.startswith((":", "-")):
        return "path is absolute or climbs out of the repo"
    root = repo.resolve()
    parent = (repo / pure).parent
    probe = parent
    while not probe.exists() and probe != root:
        probe = probe.parent
    try:
        probe.resolve().relative_to(root)
    except ValueError:
        return "a symlinked parent leads outside the repo"
    return None


def restore_between(repo, old: str, new: str) -> dict:
    """Write back every file an `Untracks:` commit in `old..new` removed from the index that is absent from
    disk and from `new`'s tree, from that commit's first parent (the newest such commit wins). Returns
    `{"restored", "present", "skipped"}` counts and prints each skipped path to stderr. Never raises."""
    counts = {"restored": 0, "present": 0, "skipped": 0}
    try:
        return _restore(Path(repo), old, new, counts)
    except Exception as exc:  # noqa: BLE001 -- a hook never fails the git operation it rides
        print(f"untrack-restore: {exc}", file=sys.stderr)
        return counts


def _restore(repo: Path, old: str, new: str, counts: dict) -> dict:
    if not old or old == _ZERO_SHA or not new or new == _ZERO_SHA:
        return counts
    res = _git(repo, "log", "--format=%H%x00%B%x01", f"--grep=^{TRAILER_KEY}", f"{old}..{new}")
    if res.returncode != 0 or not res.stdout.strip():
        return counts
    wanted: dict = {}
    for record in res.stdout.split("\x01"):
        sha, _, message = record.strip().partition("\x00")
        if not sha:
            continue
        for rel in parse_untrack_trailers(message):
            wanted.setdefault(rel, sha)
    for rel, sha in wanted.items():
        why = _unsafe(repo, rel)
        target = repo / rel
        if why is None and (target.exists() or target.is_symlink()):
            counts["present"] += 1
            continue
        if why is None:
            tree = _git(repo, "ls-tree", "-z", new, "--", rel)
            if tree.returncode == 0 and tree.stdout.strip("\0"):
                counts["present"] += 1
                continue
            why = _write_back(repo, rel, sha, target)
            if why is None:
                counts["restored"] += 1
                continue
        counts["skipped"] += 1
        print(f"untrack-restore: skipped {rel}: {why}", file=sys.stderr)
    return counts


def _write_back(repo: Path, rel: str, sha: str, target: Path) -> Optional[str]:
    entry = _git(repo, "ls-tree", "-z", f"{sha}^", "--", rel)
    if entry.returncode != 0 or not entry.stdout.strip("\0"):
        return "absent from the commit's parent"
    meta = entry.stdout.strip("\0").split("\t", 1)[0].split()
    if len(meta) < 3 or meta[0] not in _REGULAR_MODES or meta[1] != "blob":
        return "not a regular file in the parent"
    blob = _git(repo, "cat-file", "--filters", f"{sha}^:{rel}", binary=True)
    if blob.returncode != 0:
        return "cannot read the parent's blob"
    data = blob.stdout if isinstance(blob.stdout, bytes) else blob.stdout.encode("utf-8", "surrogateescape")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(target, "xb") as fh:
            fh.write(data)
    except FileExistsError:
        return None
    if meta[0] == "100755":
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return None


def main(argv: Optional[Sequence[str]] = None) -> int:
    """`--repo <r> --between <old> <new>`; always exit 0 (a hook never fails the git operation)."""
    args = list(sys.argv[1:] if argv is None else argv)
    repo = Path(os.getcwd())
    old = new = ""
    i = 0
    while i < len(args):
        if args[i] == "--repo" and i + 1 < len(args):
            repo = Path(args[i + 1])
            i += 2
        elif args[i] == "--between" and i + 2 < len(args):
            old, new = args[i + 1], args[i + 2]
            i += 3
        else:
            i += 1
    result = restore_between(repo, old, new)
    if result["restored"]:
        print(f"untrack-restore: restored {result['restored']} file(s)", file=sys.stderr)
    return 0
