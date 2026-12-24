"""Spawn-free reader of the cached HEAD baseline: which failing ids a clean-tree suite run recorded red at the current HEAD."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Sequence

from coordinator_core.ops.dispatch_emit.landing_targeted_tests import norm_node_id
from coordinator_core.testing import suite_run_record


def _clean_head_slot(rec: object, head: str) -> bool:
    """True for a slot recorded at ``head`` whose ``dirty_paths`` key is present and an empty list."""
    return (
        isinstance(rec, dict)
        and rec.get("head_sha") == head
        and isinstance(rec.get("dirty_paths"), list)
        and not rec["dirty_paths"]
    )


def head_red_ids(root: Path, ids: Sequence[str]) -> tuple[set[str], Optional[str], bool]:
    """(the normalised ``ids`` red at HEAD, the head sha, whether any clean slot at HEAD was found);
    (set(), None, False) when HEAD is unreadable.

    Only a suite-run record slot (current, previous or main, any collection) whose ``head_sha``
    equals HEAD and whose ``dirty_paths`` is an empty list counts. Unreadable slots are skipped;
    never raises, never spawns.
    """
    try:
        head = suite_run_record.read_head_sha(root)
        if not head:
            return set(), None, False
        wanted = {norm_node_id(i) for i in ids}
        red: set[str] = set()
        measured = False
        base = Path(root) / ".coordinator-local" / "suite-runs"
        try:
            with os.scandir(base) as it:
                names = sorted(e.name for e in it if suite_run_record.COLLECTION_RE.match(e.name))
        except OSError:
            return set(), head, False
        for name in names:
            rec_dir = base / name
            slots = [*suite_run_record.read_runs(rec_dir).values(), suite_run_record.read_main(rec_dir)]
            for rec in slots:
                if not _clean_head_slot(rec, head):
                    continue
                measured = True
                failed = rec.get("failed_ids")
                if isinstance(failed, list):
                    red.update(norm_node_id(f) for f in failed if f)
        return red & wanted, head, measured
    except Exception:
        return set(), None, False


def all_red_at_head(root: Path, ids: Sequence[str]) -> Optional[str]:
    """The head sha when ``ids`` is non-empty and every one is banked red at HEAD (``head_red_ids``); None
    otherwise, including an id no clean slot records red there. Never raises, never spawns."""
    wanted = {norm_node_id(i) for i in ids if i}
    if not wanted:
        return None
    red, head, measured = head_red_ids(root, list(wanted))
    return head if measured and wanted <= red else None
