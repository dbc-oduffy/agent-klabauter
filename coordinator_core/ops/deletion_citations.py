"""Which tracked code lines name a scratch entry, from one ``git grep``.

A match means the line names the entry; a text match cannot tell a read from a write.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple, Optional, Union

from coordinator_core.git.run import run_git

_MAX_PER_ENTRY = 5
_WALL_CAP_SECS = 2.0
_NEEDLES = ("scratch/", 'scratch"', "scratch'", "scratch\\")
_SUFFIXES = (
    "py js mjs cjs ts tsx sh ps1 psm1 bat cmd c cc cpp h hpp cs go rs java rb toml cfg ini yaml yml"
).split()
_EXCLUDED = ("state", "archive", "docs", "scratch")

_JOIN = re.compile(r"""["']\s*\)?\s*[,/]\s*[A-Za-z]{0,2}["']""")
_BACKSLASHES = re.compile(r"\\+")
_CITE = re.compile(r"(?<![\w-])((?:state/)?scratch/(?:warp/)?[\w.\-]+)")


class Citations(NamedTuple):
    """``by_entry`` maps a lower-case repo-relative posix entry to at most five ``"file:line"``;
    ``error`` says why the lookup gave no answer."""

    by_entry: "dict[str, list[str]]"
    error: Optional[str]


def tracked_scratch_citations(repo_root: Union[str, Path]) -> Citations:
    """Every scratch entry named by a tracked code file of ``repo_root``. Spawns git once,
    or not at all without a ``.git``; never raises for a git failure."""
    root = Path(repo_root)
    if not (root / ".git").exists():
        return Citations({}, None)
    args = ["-C", str(root), "grep", "--threads=1", "-I", "-n", "-z", "-F"]
    for needle in _NEEDLES:
        args += ["-e", needle]
    args.append("--")
    args += [f"*.{suffix}" for suffix in _SUFFIXES]
    args += [f":(exclude){name}" for name in _EXCLUDED]

    result = run_git(args, binary=True, wall_cap=_WALL_CAP_SECS)
    if result.returncode not in (0, 1):
        if result.timed_out:
            return Citations({}, "git grep timed out")
        detail = result.stderr.strip().splitlines()
        return Citations({}, f"git grep exit {result.returncode}: {detail[0] if detail else ''}".rstrip(": "))

    by_entry: "dict[str, list[str]]" = {}
    for record in result.stdout_bytes.split(b"\n"):
        parts = record.split(b"\x00", 2)
        if len(parts) != 3:
            continue
        name, number, content = (part.decode("utf-8", "replace") for part in parts)
        line = _BACKSLASHES.sub("/", _JOIN.sub("/", content))
        for match in _CITE.finditer(line):
            entry = match.group(1).rstrip(".").lower()
            if entry.endswith("/"):
                continue
            where = by_entry.setdefault(entry, [])
            cite = f"{name}:{number}"
            if len(where) < _MAX_PER_ENTRY and cite not in where:
                where.append(cite)
    return Citations(by_entry, None)
