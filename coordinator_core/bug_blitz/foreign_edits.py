"""foreign_edits: which dirty paths are not a bug-blitz row's own, and which live sessions hold them.

`foreign_dirty` answers "which uncommitted paths in the shared tree are not this row's own edits" (one
`git status` spawn). `holders_of` answers "which live session holds each" (no spawn). Both read the
shared tree; nothing here copies, exports or builds a tree.
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from coordinator_core.git.run import run_git

UNATTRIBUTED = "unattributed"


def _normalize(repo_root: Path, raw: str) -> str:
    """Repo-relative POSIX form of *raw*; "" for an absolute path outside the repo or an escaping one."""
    p = Path(raw)
    if p.is_absolute():
        try:
            p = p.resolve().relative_to(repo_root.resolve())
        except ValueError:
            return ""
    rel = p.as_posix()
    if rel == ".." or rel.startswith("../") or "/../" in rel:
        return ""
    return rel


def foreign_dirty(repo_root: Path, own: Sequence[str], *, strict: bool = False) -> list[str]:
    """Repo-relative POSIX paths git reports dirty (untracked included) that are not in *own*.

    One `git status --porcelain -z --untracked-files=all` spawn. A git failure returns [] (the caller
    keeps judging the live tree); with `strict` it raises RuntimeError, so a failed read is never
    mistaken for a clean tree.
    """
    repo_root = Path(repo_root)
    res = run_git(
        ["status", "--porcelain", "-z", "--untracked-files=all"],
        cwd=str(repo_root),
    )
    if res.returncode != 0:
        if strict:
            raise RuntimeError(f"foreign_dirty: git status failed: {res.stderr.strip()}")
        return []
    own_set = {n for n in (_normalize(repo_root, o) for o in own) if n}
    out: list[str] = []
    seen: set[str] = set()
    tokens = res.stdout.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        if entry[0] in "RC" or entry[1] in "RC":
            i += 1  # the rename/copy source path follows as its own token
        path = entry[3:]
        if path in own_set or path in seen:
            continue
        seen.add(path)
        out.append(path)
    return out


def holders_of(repo_root: Path, paths: Sequence[str], sid: str) -> dict[str, list[str]]:
    """Map each of *paths* to the live peer sessions holding it, else `["unattributed"]`.

    Wraps `scope.contested_by_live_peers`; a path it omits, or every path when it returns None
    ("could not establish"), reads `unattributed`, never "no holder". No spawn.
    """
    from coordinator_core.session.scope import contested_by_live_peers

    wanted = [p for p in paths if p]
    contested = contested_by_live_peers(wanted, sid, cwd=str(repo_root))
    result: dict[str, list[str]] = {}
    for p in wanted:
        holders = list((contested or {}).get(p) or [])
        result[p] = holders or [UNATTRIBUTED]
    return result
