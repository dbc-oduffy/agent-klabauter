"""Reuse of a review leg's blob-keyed test verdict at landing: which owed invariant nodes a credited leg already tested.

Reads only runner-structured leg records (`ledger_test_freshness.credited_leg_records`); never mints or
overwrites a verdict. Zero spawns: the only process work is hashing each distinct path once.
"""

from __future__ import annotations

from pathlib import Path
from typing import Mapping, Optional, Sequence

from coordinator_core.ops.dispatch_emit.ledger_test_freshness import credited_leg_records


def _norm(path: str) -> str:
    return path.replace("\\", "/")


def _failing_ids(record: Mapping) -> Optional[set]:
    """The `/`-normalised node ids in the record's `failing`; None when the list is unreadable."""
    out: set = set()
    for entry in record.get("failing") or ():
        if isinstance(entry, Mapping):
            entry = entry.get("nodeid", entry.get("id"))
        if not isinstance(entry, str) or not entry.strip():
            return None
        out.add(_norm(entry.strip()))
    return out


def _names_node(failing: set, node: str) -> bool:
    """True when a failing id is the node, a parametrised or nested id under it, or its whole test file."""
    file = node.split("::")[0]
    return any(f == node or f == file or f.startswith((node + "::", node + "[")) for f in failing)


def _record_credits(
    record: Mapping, node: str, landed: Sequence[str], current: Mapping[str, Optional[str]],
) -> bool:
    """True when this ONE record tested the node's test file and every landed path at today's blobs."""
    blobs, targets = record.get("tested_blobs"), record.get("tested_targets")
    if not isinstance(blobs, Mapping) or not isinstance(targets, (list, tuple)):
        return False
    file = node.split("::")[0]
    if file not in {_norm(t) for t in targets if isinstance(t, str)}:
        return False
    failing = _failing_ids(record)
    if failing is None or _names_node(failing, node):
        return False
    recorded = {_norm(k): v for k, v in blobs.items() if isinstance(k, str) and isinstance(v, str) and v}
    return all(current.get(p) is not None and recorded.get(p) == current[p] for p in (file, *landed))


def reused_nodes(
    worktree_root: Path, run_id: Optional[str], nodes: Sequence[str], landed_paths: Sequence[str],
) -> tuple[list[str], list[str]]:
    """`(credited, remaining)` over `nodes`: a node is credited iff one credited leg record lists the node's
    test file in `tested_targets`, does not name the node in `failing`, and recorded the check-in blob that
    the test file and every landed path have now. Blobs of two records never combine. Any reader or hash
    error, or a record without `tested_targets`, credits nothing."""
    nodes = [_norm(n) for n in nodes]
    if not nodes or not run_id:
        return [], list(nodes)
    try:
        records = list(credited_leg_records(worktree_root, run_id))
        if not records:
            return [], list(nodes)
        from coordinator_core.git import commit

        landed = list(dict.fromkeys(_norm(p) for p in landed_paths))
        wanted = dict.fromkeys([*landed, *(n.split("::")[0] for n in nodes)])
        current = {p: commit.checkin_blob_sha(Path(worktree_root), p) for p in wanted}
        credited = [n for n in nodes if any(_record_credits(r, n, landed, current) for r in records)]
    except Exception:
        return [], list(nodes)
    return credited, [n for n in nodes if n not in credited]
