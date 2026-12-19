"""Stamp-ancestry gate for the land path: is the live engine stamp's source commit in HEAD, and if
not, report the merge route as an advisory.

Invariants:
  - `check` spends one spawn (zero for a None stamp); `merge_stamp` at most one.
  - The trial (`merge-tree --write-tree`) runs in the object store; HEAD, index and worktree are
    never touched, and no merge, abort or ref update is made here (peers' uncommitted edits share
    the worktree).
  - A behind branch never refuses: every trial outcome, conflicting or clean, is `behind` and the
    caller lands with the advisory carrying the merge route.
  - Nothing raises; an unreadable stamp or a trial that cannot run is `unknown` and the caller
    lands with an advisory.
"""

from __future__ import annotations

from typing import Any, Dict, NamedTuple, Optional

from coordinator_core.git.run import run_git

CURRENT = "current"
BEHIND = "behind"
UNKNOWN = "unknown"


class Verdict(NamedTuple):
    """`state` is one of CURRENT, BEHIND, UNKNOWN; `stamp` is the sha asked about (may be None)."""

    state: str
    stamp: Optional[str]


def live_stamp_sha() -> Optional[str]:
    """The running engine's stamp source sha, read in process with zero spawns; None for an
    unstamped source tree (a dev checkout, not a stamp). `skew` is imported lazily: it pulls
    subprocess."""
    from pathlib import Path

    from coordinator_core.warm.skew import read_engine_stamp_sha

    return read_engine_stamp_sha(Path(__file__).resolve().parents[3])


def _git(root, args) -> Any:
    from coordinator_core.git_scope import scoped_git_env

    return run_git(["-C", str(root), *args], env=scoped_git_env())


def check(root, stamp: Optional[str]) -> Verdict:
    """Whether `stamp` is an ancestor of HEAD: rc 0 current, rc 1 behind, anything else unknown
    (128 is an object absent from this repo, as in a foreign-repo land)."""
    if not stamp:
        return Verdict(UNKNOWN, stamp)
    res = _git(root, ["merge-base", "--is-ancestor", stamp, "HEAD"])
    if res.timed_out:
        return Verdict(UNKNOWN, stamp)
    if res.returncode == 0:
        return Verdict(CURRENT, stamp)
    if res.returncode == 1:
        return Verdict(BEHIND, stamp)
    return Verdict(UNKNOWN, stamp)


def _tail(res) -> str:
    text = (res.stderr or res.stdout or "").strip()
    return text.splitlines()[0] if text else f"git exit {res.returncode}"


def _conflicted_paths(trial) -> list:
    """Paths from `merge-tree --write-tree --name-only` stdout: line 1 is the tree oid, then the
    conflicted file names up to the first blank line (informational messages follow)."""
    lines = (trial.stdout or "").replace("\r", "").split("\n")[1:]
    out: list = []
    for line in lines:
        if not line:
            break
        out.append(line)
    return out


def _intersects(conflicted, writes) -> bool:
    for path in conflicted:
        for w in writes:
            w = w.rstrip("/")
            if path == w or path.startswith(w + "/"):
                return True
    return False


def merge_stamp(root, stamp: str, branch: str, writes=None) -> Dict[str, Any]:
    """Trial the stamp merge in the object store; never merges, never refuses.

    Returns `{state: "unknown", reason}` when the trial could not run, else `{state: "behind",
    stamp_sha, conflicted_paths, merge_route, remedy, advisory}`; `conflicted_paths` is empty for a
    clean trial. The advisory says whether a conflict touches `writes` (the run's write paths or
    path prefixes).
    """
    trial = _git(root, ["merge-tree", "--write-tree", "--name-only", "HEAD", stamp])
    if trial.timed_out:
        return {"state": UNKNOWN, "reason": "merge-tree timed out"}
    if trial.returncode not in (0, 1):
        return {"state": UNKNOWN, "reason": f"merge-tree rc {trial.returncode}: {_tail(trial)}"}
    conflicted = _conflicted_paths(trial) if trial.returncode == 1 else []
    route = (
        f"git merge-tree --write-tree {branch} {stamp}, then git commit-tree <tree> -p {branch} -p {stamp} "
        f"-m 'merge live stamp source {stamp}' and git update-ref refs/heads/{branch} <commit> <branch-tip>"
    )
    if not conflicted and trial.returncode == 0:
        detail = "the trial merge is clean"
    else:
        shown = ", ".join(conflicted[:3]) + (f" (+{len(conflicted) - 3})" if len(conflicted) > 3 else "")
        if writes is None or not conflicted:
            scope = "on"
        elif _intersects(conflicted, writes):
            scope = "including paths this run writes, on"
        else:
            scope = "only on paths this run does not write, on"
        detail = f"trial merge conflicts {scope} {shown or 'unlisted paths'}"
    return {
        "state": BEHIND,
        "stamp_sha": stamp,
        "conflicted_paths": conflicted,
        "merge_route": route,
        "remedy": route,
        "advisory": (
            f"stamp-behind: {branch} lacks live stamp source {stamp}; {detail}; landed without the merge; "
            f"merge route: {route}"
        ),
    }
