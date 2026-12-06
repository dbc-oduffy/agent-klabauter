"""Pure interface for the plan-path post-execution tail: review groups, quiescence, slice prefix.

Stdlib only; no coordinator_core imports. Callers: execute_review (group review mode) and
dispatch_emit.emit (compose_script wiring).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence


@dataclass(frozen=True)
class ReviewGroup:
    """One emit wave's review unit.

    `paths` is the POSIX-sorted union of the wave rows' declared writes; `quiescence_rows` is every
    row in the whole plan (later waves included) that writes any of `paths`, and the group's review
    may start only once all of them have landed.
    """

    index: int
    rows: tuple[str, ...]
    paths: tuple[str, ...]
    quiescence_rows: tuple[str, ...]


def _posix(path: str) -> str:
    return path.replace("\\", "/")


def review_groups(
    waves: Sequence[Sequence[str]], writes: Mapping[str, Sequence[str]]
) -> list[ReviewGroup]:
    """One group per non-empty wave, in wave order; `index` is the position among emitted groups."""
    row_paths: dict[str, frozenset[str]] = {
        row: frozenset(_posix(p) for p in paths) for row, paths in writes.items()
    }
    order: list[str] = []
    for wave in waves:
        for row in wave:
            if row not in order:
                order.append(row)
    for row in row_paths:
        if row not in order:
            order.append(row)

    groups: list[ReviewGroup] = []
    for wave in waves:
        if not wave:
            continue
        rows = tuple(wave)
        paths = frozenset().union(*(row_paths.get(r, frozenset()) for r in rows))
        quiescence = tuple(r for r in order if row_paths.get(r, frozenset()) & paths)
        quiescence = tuple(dict.fromkeys((*rows, *quiescence))) if paths else rows
        groups.append(
            ReviewGroup(
                index=len(groups),
                rows=rows,
                paths=tuple(sorted(paths)),
                quiescence_rows=quiescence,
            )
        )
    return groups


def group_slice_prefix(sidecar_key: str, index: int, base: str) -> str:
    """The one spelling of a group's review.prep slice prefix and its reverify calls. `base` is
    the diff base the frozen diff holds (first 12 chars), so a re-emit over another base never
    reuses an earlier frozen diff; the same base spells the same prefix. The `-prep` tail marks it
    run-keyed to review.freeze_diff: a resumed run whose worktree moved re-freezes over its own
    earlier attempt (shelved), while a generic id still refuses a peer's content."""
    return f"{sidecar_key}.g{index}-{base[:12]}-prep"
