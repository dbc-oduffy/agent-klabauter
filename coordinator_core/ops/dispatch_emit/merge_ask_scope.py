"""The paths a merge ask owns: conflicted paths, paths both sides edited, and EM-named local edits; a clean incoming path is not the run's work.

`merge_overlap_writes` is the one entry point. It spawns git four times at most (merge-base, two diffs, merge-tree),
never once per path, and reads MERGE_HEAD liveness from the git dir without a spawn.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional, Sequence

from coordinator_core.ask_spool.held import _git_dirs
from coordinator_core.git.run import run_git


class MergeOverlapEmpty(ValueError):
    """A live merge left an ask with no path it owns; the ask is refused, never composed with empty writes."""


def _merge_head(root: Path) -> Optional[str]:
    """The sha in MERGE_HEAD, or ``None`` when no merge is in progress. Reads a file; spawns nothing."""
    dirs = _git_dirs(root)
    if dirs is None:
        return None
    try:
        text = (dirs[0] / "MERGE_HEAD").read_text(encoding="utf-8").split()
    except OSError:
        return None
    return text[0] if text else None


def _git_z(root: Path, args: Sequence[str], ok: tuple = (0,)) -> Optional[list[str]]:
    res = run_git(["--literal-pathspecs", "-C", str(root), *args], binary=True)
    if res.returncode not in ok:
        return None
    return [p.decode("utf-8", "replace") for p in res.stdout_bytes.split(b"\0")]


def _names(parts: list[str]) -> set[str]:
    return {p for p in parts if p}


def _conflicted(root: Path, theirs: str) -> Optional[set[str]]:
    """Conflicted names of merging ``theirs`` into HEAD: the section after the tree id, up to the first empty field."""
    parts = _git_z(root, ["merge-tree", "--write-tree", "--name-only", "-z", "HEAD", theirs], ok=(0, 1))
    if parts is None:
        return None
    names: set[str] = set()
    for part in parts[1:]:
        if not part:
            break
        names.add(part)
    return names


def merge_overlap_writes(root: Path, writes: Sequence[str], em_named: Sequence[str] = ()) -> list[str]:
    """``writes`` narrowed to the paths a merge ask owns; ``writes`` unchanged when no merge is in progress.

    With a live MERGE_HEAD a path of ``writes`` survives when merging does not bring it in clean: it is not in
    the incoming set (``merge-base..MERGE_HEAD``), or it is conflicted, or ours also changed it
    (``merge-base..HEAD``). ``em_named`` paths are appended, deduplicated, order kept. Paths are git's
    forward-slash repo-relative names. Raises ``MergeOverlapEmpty`` when nothing is left, and ``RuntimeError``
    when git cannot answer.
    """
    root = Path(root)
    theirs = _merge_head(root)
    if theirs is None:
        return list(writes)
    base_parts = _git_z(root, ["merge-base", "HEAD", theirs])
    base = (base_parts[0].strip() if base_parts else "")
    if not base:
        raise RuntimeError(f"merge ask scope: git merge-base HEAD {theirs} found no common ancestor")
    incoming = _git_z(root, ["diff", "--name-only", "-z", base, theirs])
    ours = _git_z(root, ["diff", "--name-only", "-z", base, "HEAD"])
    conflicted = _conflicted(root, theirs)
    if incoming is None or ours is None or conflicted is None:
        raise RuntimeError(f"merge ask scope: git could not list the merge of {theirs} into HEAD")
    incoming_set = _names(incoming)
    overlap = conflicted | (incoming_set & _names(ours))
    kept = [p for p in writes if p not in incoming_set or p in overlap]
    result = list(dict.fromkeys([*kept, *em_named]))
    if not result:
        raise MergeOverlapEmpty(
            f"merge ask scope: merging {theirs} into HEAD leaves no conflicted, overlapping or EM-named path; "
            "name the local edits this ask owns"
        )
    return result
