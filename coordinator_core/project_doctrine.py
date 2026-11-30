"""coordinator_core.project_doctrine -- the project doctrine file: AGENTS.md, and the CLAUDE.md migration into it.

``read_path`` answers which project file to read; ``migrate`` answers where a
CLAUDE.md's text went. Root files only, names matched by exact case, bytes never
decoded or re-encoded.

trap: a merge writes AGENTS.md before it unlinks CLAUDE.md, never the reverse; a
rerun after a crash classifies the merged AGENTS.md as containing CLAUDE.md and
only unlinks.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Callable, Optional, Union

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.session.declared_writes import declare_write

__all__ = ["AGENTS_MD", "CLAUDE_MD", "migrate", "read_path"]

AGENTS_MD = "AGENTS.md"
CLAUDE_MD = "CLAUDE.md"

_IMPORT_LINE = b"@AGENTS.md"
_RETRIES = 3


def _names(root: Path) -> set[str]:
    try:
        return set(os.listdir(root))
    except FileNotFoundError:
        return set()


def _lexists(path: Path) -> bool:
    return os.path.lexists(path)


def _remove(path: Path) -> None:
    os.unlink(path)


def _kind(path: Path) -> str:
    """none | file | link | other (a directory or special file)."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return "none"
    if stat.S_ISLNK(mode):
        return "link"
    return "file" if stat.S_ISREG(mode) else "other"


def _points_to(link: Path, target: Path) -> bool:
    raw = os.readlink(link)
    joined = os.path.normpath(os.path.join(os.path.dirname(link), raw))
    return joined == os.path.normpath(target) or os.path.realpath(link) == os.path.realpath(target)


def _newline(data: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in data else b"\n"


def _merged(agents: bytes, claude: bytes) -> bytes:
    nl = _newline(agents)
    if not agents:
        return claude
    if agents.endswith(nl + nl):
        sep = b""
    elif agents.endswith(b"\n"):
        sep = nl
    else:
        sep = nl + nl
    return agents + sep + claude


def _plan(root: Path, discard: Optional[Callable[[bytes], bool]]) -> tuple[str, Optional[bytes]]:
    """Return (outcome, merged bytes or None); reads, never writes."""
    names = _names(root)
    ap, cp = root / AGENTS_MD, root / CLAUDE_MD
    for name, p in ((AGENTS_MD, ap), (CLAUDE_MD, cp)):
        if name not in names and _lexists(p):
            return "blocked", None
    a, c = _kind(ap), _kind(cp)
    if a == "other" or c == "other":
        return "blocked", None
    if a == "link":
        if c == "file" and _points_to(ap, cp):
            return "moved", None
        return "blocked", None
    if a == "none" and c == "none":
        return "absent", None
    if c == "none":
        return "present", None
    if a == "none":
        if c == "link" and _points_to(cp, ap):
            return "blocked", None
        return "moved", None
    if c == "link":
        return ("removed", None) if _points_to(cp, ap) else ("blocked", None)
    claude = cp.read_bytes()
    agents = ap.read_bytes()
    if claude.strip() == _IMPORT_LINE or claude in agents:
        return "removed", None
    if discard is not None and discard(claude):
        return "removed", None
    return "merged", _merged(agents, claude)


def migrate(
    root: Union[str, Path],
    *,
    dry_run: bool = False,
    discard: Optional[Callable[[bytes], bool]] = None,
) -> str:
    """Turn root's CLAUDE.md into AGENTS.md; return the outcome.

    Outcomes: absent, present, moved, merged, removed, blocked. ``blocked`` removes
    nothing. ``dry_run`` returns the outcome and writes nothing. A changed path is
    declared through ``declare_write``.
    """
    root = Path(root)
    ap, cp = root / AGENTS_MD, root / CLAUDE_MD
    for _ in range(_RETRIES):
        try:
            outcome, merged = _plan(root, discard)
            if dry_run or outcome in ("absent", "present", "blocked"):
                return outcome
            if outcome == "moved":
                os.replace(cp, ap)
            elif outcome == "merged":
                assert merged is not None
                atomic_write_bytes(ap, merged)
                _remove(cp)
            else:
                _remove(cp)
        except FileNotFoundError:
            continue
        except OSError:
            return "blocked"
        declare_write(ap)
        declare_write(cp)
        return outcome
    return "blocked"


def read_path(root: Union[str, Path]) -> Optional[Path]:
    """The project doctrine file to read: AGENTS.md, else CLAUDE.md, else None.

    An AGENTS.md symlink to CLAUDE.md counts as CLAUDE.md; a dangling link or a
    directory counts as absent.
    """
    root = Path(root)
    names = _names(root)
    ap, cp = root / AGENTS_MD, root / CLAUDE_MD
    if AGENTS_MD in names and ap.is_file():
        if not (ap.is_symlink() and _points_to(ap, cp)):
            return ap
    if CLAUDE_MD in names and cp.is_file():
        return cp
    return None
