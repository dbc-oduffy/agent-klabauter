"""Untrack rows: plan spine rows whose acceptance leads with `untracked`, their declared paths, the
`git ls-files` evidence check, and the `Untracks:` commit trailers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Optional, Sequence

TRAILER_KEY = "Untracks: "


def _spine(plan_text: str) -> Optional[list]:
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    return rl._spine_rows(plan_text) or []


def _asking_ids(spine: list) -> set:
    from coordinator_core.ops.dispatch_emit import hunk_stage

    return {
        str(r["id"]) for r in spine
        if isinstance(r, dict) and r.get("id") and hunk_stage.asks_untracked(r.get("acceptance"))
    }


def untrack_row_ids(plan_text: Optional[str]) -> set:
    """Ids of the live spine rows whose acceptance asks `untracked`. Empty when no plan text is given or
    the spine cannot be read."""
    if not plan_text:
        return set()
    try:
        spine = _spine(plan_text)
    except Exception:  # noqa: BLE001 -- an unreadable spine names no rows
        return set()
    return _asking_ids(spine)


def untrack_row_declared(plan_text: Optional[str], chunks: Iterable) -> Optional[list]:
    """Every declared path (posix) of the chunks whose spine row asks `untracked`, with no disk or HEAD
    filter. Empty when no plan text is given; None when the spine cannot be read."""
    if not plan_text:
        return []
    try:
        spine = _spine(plan_text)
    except Exception:  # noqa: BLE001 -- an unreadable spine is unknown, not "asks nothing"
        return None
    asking = _asking_ids(spine)
    return [p.replace("\\", "/") for c in chunks if c.id in asking for p in c.paths]


def untrack_row_paths(root: Path, plan_text: Optional[str], chunks: Iterable) -> Optional[list]:
    """Sorted paths of the untrack rows' chunks that are files on disk and tracked at HEAD: the landing
    removes them from the index and never stages a blob. Empty when no plan text is given; None when the
    spine cannot be read (the caller refuses rather than stage a blob for a row that may ask `untracked`)."""
    declared = untrack_row_declared(plan_text, chunks)
    if declared is None:
        return None
    wanted = [p for p in declared if (root / p).is_file()]
    if not wanted:
        return []
    from coordinator_core.git.commit import partition_declared_deletions

    split = partition_declared_deletions(root, wanted)
    return sorted(set(split[0])) if split is not None else []


def untrack_evidence_refusal(root: Path, paths: Sequence[str]) -> Optional[str]:
    """None only when every path is gone from the index (`git ls-files`) and is a file on disk; else a
    sentence naming the paths still listed, the paths not on disk, or the git failure. No paths is a
    refusal."""
    if not paths:
        return "untrack row declares no paths"
    from coordinator_core.git.run import run_git

    res = run_git(["--literal-pathspecs", "ls-files", "-z", "--", *paths], cwd=str(root))
    if res.returncode != 0:
        detail = (getattr(res, "stderr", "") or "").strip()
        return f"git ls-files failed (exit {res.returncode}): {detail}"
    listed = sorted({p for p in res.stdout.split("\0") if p})
    missing = [p for p in paths if not (Path(root) / p).is_file()]
    parts = []
    if listed:
        parts.append("still in the index: " + ", ".join(listed))
    if missing:
        parts.append("not a file on disk: " + ", ".join(missing))
    return "; ".join(parts) if parts else None


def _needs_quote(path: str) -> bool:
    return (
        path != path.strip()
        or '"' in path
        or any(ord(ch) < 32 or ord(ch) == 127 or ord(ch) > 126 for ch in path)
    )


def untrack_trailers(paths: Iterable[str]) -> list:
    """One `Untracks: <path>` line per path; a path holding a control character, quote, edge whitespace
    or non-ASCII character is JSON-quoted."""
    return [TRAILER_KEY + (json.dumps(p) if _needs_quote(p) else p) for p in paths]


def parse_untrack_trailers(message: str) -> list:
    """Paths of the `Untracks: ` lines of a commit message; inverse of `untrack_trailers`."""
    out = []
    for line in str(message).splitlines():
        if not line.startswith(TRAILER_KEY):
            continue
        value = line[len(TRAILER_KEY):]
        if value.startswith('"'):
            try:
                decoded = json.loads(value)
            except ValueError:
                continue
            if isinstance(decoded, str):
                out.append(decoded)
        elif value:
            out.append(value)
    return out
