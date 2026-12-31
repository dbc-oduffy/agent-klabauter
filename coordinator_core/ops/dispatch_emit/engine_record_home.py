"""Per-repo engine record directory under the settings home (off the repo's `.git`).

`engine_record_dir` is where hot engine records (live-run index, run tokens) live;
`legacy_record_dir` is the old in-`.git` home, kept for read fallback. Neither creates
a directory: callers mkdir. The token record names live here, not in `run_token`, so that the
status line finds a token on each draw without loading that module.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Optional

_KEY_LEN = 16
#: Below the settings home's machine-local folder: one folder per repository, named by `engine_record_key`.
RECORDS_DIR_NAME = "engine-records"
#: Seconds a run token stays usable after its mint.
TTL_SECONDS = 24 * 3600
_DIR = "coordinator-warp-run-tokens"
#: Where `redeem` creates the claim record; `consume` or `release` ends it.
_CLAIMED = "claimed"
#: Where `consume(landed=...)` leaves the receipt of a landed commit; `mint` removes a stale one.
_SPENT = "spent"
#: Where `note_halt_landing` leaves the receipt of a landed halted-run record commit, which never spends the token.
_HALTED = "halted"
#: Where `escrow` keeps a launcher child's plaintext token for the stage-time twin write.
_ESCROW = "escrow"
#: Where a record removed without a landed commit (`consume`, `discard`, a re-`mint`) leaves its
#: receipt, which `halt_own_token` reads; `mint` removes a stale one.
_RETIRED = "retired"
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}\Z")


def _common_dir(repo_root: Path) -> Optional[Path]:
    """`<main worktree>/.git` for a worktree root or a common dir; None when neither holds."""
    root = Path(repo_root)
    if root.name == ".git" and root.is_dir():
        return root
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        # A linked worktree: `gitdir: <common>/worktrees/<name>`.
        text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if text.startswith("gitdir:"):
            gitdir = Path(text[len("gitdir:"):].strip())
            if not gitdir.is_absolute():
                gitdir = (root / gitdir).resolve()
            return gitdir.parent.parent if gitdir.parent.name == "worktrees" else gitdir
    return None


def _under(base: Path, run_id: str, claimed: bool, spent: bool, halted: bool, escrow: bool, retired: bool) -> Path:
    sub = _SPENT if spent else _HALTED if halted else _ESCROW if escrow else _RETIRED if retired else _CLAIMED if claimed else None
    return (base / sub if sub else base) / f"{run_id}.json"


def legacy_record_dir(repo_root: Path) -> Optional[Path]:
    """The git common dir that held engine records before the move; None when `repo_root` has none."""
    return _common_dir(Path(repo_root))


def engine_record_key(common: Path) -> str:
    """Short sha256 of the resolved git common dir, which every worktree of one repo shares."""
    try:
        common = common.resolve()
    except OSError:
        pass
    return hashlib.sha256(str(common).encode("utf-8")).hexdigest()[:_KEY_LEN]


def engine_record_dir(repo_root: Path) -> Optional[Path]:
    """`<settings home>/machine-local/engine-records/<key>`; None when `repo_root` has no common dir."""
    common = legacy_record_dir(repo_root)
    if common is None:
        return None
    from coordinator_core import _settings_home

    return _settings_home.machine_local_dir() / RECORDS_DIR_NAME / engine_record_key(common)
