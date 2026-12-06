"""Landing marker: lets a publish writer hold engine readers out of its swap window.

Imported by coordinator_core/__init__.py on every hook start: stdlib only, no coordinator_core
import. The marker lives at <engine_root>/.git/coordinator-engine-landing and carries one field,
the epoch deadline after which it reads as stale.
"""

from __future__ import annotations

import os
import sys
import time

# json, pathlib and typing stay off the marker-absent path: this module loads on every hook
# start and the import budget counts each stdlib module they drag in. The literal False (not
# typing.TYPE_CHECKING) keeps typing itself unimported.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Callable, Optional

MARKER_NAME = "coordinator-engine-landing"

# A reader past the gate when the marker rises finishes inside this before the writer swaps.
SWAP_GRACE_S: float = 0.3

# Reader's max park. Held under the DR-344 500ms bar; the swap itself is renames, so a park
# that outlives this means the writer is wedged, and the reader proceeds rather than stall.
WAIT_BUDGET_S: float = 0.45

_POLL_S = 0.02

_import_identity: "Optional[tuple]" = None


class EngineMoved(ImportError):
    """The engine tree was swapped under this process after it first imported coordinator_core."""


def _unit_identity(engine_root: "Path | str") -> "Optional[tuple]":
    try:
        st = os.stat(os.path.join(os.fspath(engine_root), "coordinator_core"))
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def record_import_identity(engine_root: "Path | str") -> None:
    """Remember the (st_dev, st_ino) of <root>/coordinator_core; unrecorded when the stat fails.

    trap: never key on _engine_stamp; an unchanged file is hard-linked into the staged tree and
    keeps its inode, while swap_root always renames in a fresh directory.
    """
    global _import_identity
    _import_identity = _unit_identity(engine_root)


def tree_moved_since_import(engine_root: "Path | str") -> bool:
    """True when <root>/coordinator_core is absent or no longer the recorded (st_dev, st_ino).

    One os.stat; False when no identity was recorded.
    """
    if _import_identity is None:
        return False
    return _unit_identity(engine_root) != _import_identity

# One overrun report per process: a hook that polls repeatedly must not repeat the line.
_reported_overrun = False


def marker_path(engine_root: Path) -> Optional[Path]:
    """Marker location for an engine root, or None when <root>/.git is not a directory."""
    from pathlib import Path

    git_dir = Path(engine_root) / ".git"
    if not git_dir.is_dir():
        return None
    return git_dir / MARKER_NAME


def begin_swap(engine_root: Path, *, deadline_s: float) -> Optional[Path]:
    """Raise the marker (tmp + os.replace) with a deadline deadline_s from now; None if unguardable."""
    import json

    target = marker_path(engine_root)
    if target is None:
        return None
    tmp = target.with_name(f"{MARKER_NAME}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"deadline_epoch": time.time() + deadline_s}), encoding="utf-8")
    os.replace(tmp, target)
    return target


def end_swap(engine_root: Path) -> None:
    """Lower the marker; a missing marker is not an error."""
    target = marker_path(engine_root)
    if target is None:
        return
    for attempt in range(10):
        try:
            target.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError:
            # Windows: a reader holding the marker open (no FILE_SHARE_DELETE) blocks the unlink.
            if attempt == 9:
                raise
            time.sleep(_POLL_S)


def swap_in_progress(engine_root: Path) -> bool:
    """True while a live marker exists; a missing, unreadable, or past-deadline marker reads False."""
    path = os.path.join(os.fspath(engine_root), ".git", MARKER_NAME)
    # The miss path is the hook hot path: one stat, no open. The contract tests pin this.
    try:
        os.stat(path)
    except OSError:
        return False
    import json

    try:
        with open(path, encoding="utf-8") as fh:
            deadline = float(json.load(fh)["deadline_epoch"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return time.time() < deadline


def wait_until_clear(
    engine_root: Path,
    *,
    budget_s: float = WAIT_BUDGET_S,
    sleep: "Callable[[float], None]" = time.sleep,
) -> bool:
    """Stat-poll until no swap is live; False (reported on stderr) when budget_s runs out."""
    global _reported_overrun
    start = time.monotonic()
    while swap_in_progress(engine_root):
        if time.monotonic() - start >= budget_s:
            if _reported_overrun:
                return False
            _reported_overrun = True
            print(
                f"engine landing marker still live after {budget_s}s at {engine_root}; "
                "proceeding. Remove .git/" + MARKER_NAME + " if no publish is running.",
                file=sys.stderr,
            )
            return False
        sleep(_POLL_S)
    return True
