"""coordinator_core.hooks.session_start_pm_rulings -- the PM-rulings session-start source.

Contributes 0 bytes when no accepted ruling's scope bears on the session's repo, else exactly one
line naming the count and the op that lists them. Never emits a ruling's text. Never raises.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

LIST_OP = "rulings.index"


def _repo_tokens(root: Path) -> "list[str]":
    """Lowercase query tokens naming the session's repo: its directory name."""
    name = root.name.lower()
    return [name] if name else []


def applicable_count(root: Path) -> int:
    """Accepted rulings whose scope matches the repo tokens of `root`; 0 when none or unreadable."""
    from coordinator_core.rulings import store
    from coordinator_core.rulings.contract import STATUS_ACCEPTED, scope_token_match

    tokens = _repo_tokens(root)
    if not tokens:
        return 0
    rulings = store.load(root)
    return sum(1 for r in rulings if r.status == STATUS_ACCEPTED and scope_token_match(r.scope, tokens))


def pm_rulings_line(root: "Optional[Path]") -> "Optional[str]":
    """The one count-plus-op line for the repo at `root`, or None (0 bytes) when none applies."""
    if root is None:
        return None
    try:
        count = applicable_count(root)
    except Exception:  # noqa: BLE001 -- SessionStart never blocks; degrade to silence
        return None
    if count <= 0:
        return None
    return f"PM rulings: {count} accepted bear on this repo; list: coordinator-invoke {LIST_OP} '{{\"verb\":\"list\"}}'"
