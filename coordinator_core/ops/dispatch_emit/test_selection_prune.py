"""Prune a test selection against the paths removed or absent at a run's measured tree.

Derived targets that vanished are dropped and recorded; plan-declared ones that vanished are reported, never dropped.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Collection, Sequence

REASON_REMOVED = "removed-at-measured-rev"
REASON_ABSENT = "absent-at-measured-tree"


@dataclass(frozen=True)
class Pruned:
    """``kept``: targets still to run (option-shaped targets included). ``pruned``: derived targets dropped, each
    ``{"path", "reason"}``. ``missing_explicit``: declared targets that are removed or absent, in the same shape."""

    kept: tuple[str, ...]
    pruned: tuple[dict, ...]
    missing_explicit: tuple[dict, ...]


def _norm(path: str) -> str:
    """Posix-normalised path part of a target (before ``::``), without a leading ``./``."""
    p = path.split("::", 1)[0].replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def prune_selection(
    targets: Sequence[str],
    *,
    declared: Collection[str],
    removed: Collection[str],
    exists: Callable[[str], bool],
) -> Pruned:
    """Split ``targets`` into kept, pruned (derived and gone) and missing_explicit (declared and gone).

    A target is gone when its path part is in ``removed`` or ``exists(path)`` is false; ``exists`` receives the
    posix-normalised repo-relative path. An option-shaped target (leading ``-``) is never a path and stays kept.
    A declared target is matched by its normalised path part, so a node-id form of a declared file is declared too.
    """
    removed_set = {_norm(r) for r in removed}
    declared_set = {_norm(d) for d in declared}
    kept: list[str] = []
    pruned: list[dict] = []
    missing: list[dict] = []
    for t in targets:
        if t.startswith("-"):
            kept.append(t)
            continue
        path = _norm(t)
        if path in removed_set:
            reason = REASON_REMOVED
        elif not exists(path):
            reason = REASON_ABSENT
        else:
            kept.append(t)
            continue
        entry = {"path": path, "reason": reason}
        if path in declared_set:
            if entry not in missing:
                missing.append(entry)
        elif entry not in pruned:
            pruned.append(entry)
    return Pruned(tuple(kept), tuple(pruned), tuple(missing))
