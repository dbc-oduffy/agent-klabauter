"""The continuation record a bug blitz leaves for the rows its run cap did not admit."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping, Optional, Sequence

from coordinator_core.ops.dispatch_emit.grind_admission import ROW_TOTAL_TOKENS

CONTINUATION_FILE = "continuation.json"


def carry(
    not_admitted: Sequence[str],
    *,
    parent_stamp: str,
    run_tag: str,
    depth: int,
    appetite: Optional[str],
    budget_tokens: Optional[int],
    target_ref: str,
    session_id: str,
    admitted_count: int,
    targets: Sequence[Mapping[str, Optional[str]]] = (),
    parent_token: bool = False,
) -> Optional[dict]:
    """The record naming the rows a continuation run owes, or None when none is owed.

    None when nothing was not-admitted, when the parent admitted nothing (a child would chain
    forever), or when an explicit `budget_tokens`, spent down by the parent's admitted rows,
    cannot cover one more row. `targets` are filtered to the carried ids, order kept.
    """
    carried = [str(row_id) for row_id in not_admitted]
    if not carried or admitted_count <= 0:
        return None
    remaining = budget_tokens
    if budget_tokens is not None:
        remaining = budget_tokens - admitted_count * ROW_TOTAL_TOKENS
        if remaining < ROW_TOTAL_TOKENS:
            return None
    wanted = set(carried)
    return {
        "parent_stamp": parent_stamp,
        "run_tag": run_tag,
        "carried_row_ids": carried,
        "depth": depth,
        "appetite": appetite,
        "budget_tokens": remaining,
        "target_ref": target_ref,
        "session_id": session_id,
        "targets": [
            {"nodeid": t.get("nodeid"), "test_file": t.get("test_file"), "row_id": t.get("row_id")}
            for t in targets
            if t.get("row_id") in wanted
        ],
        "parent_token": bool(parent_token),
    }


def write_record(run_dir: Path, record: dict) -> None:
    """Write `continuation.json` into `run_dir` as UTF-8 with LF newlines."""
    (Path(run_dir) / CONTINUATION_FILE).write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )


def read_record(run_dir: Path) -> Optional[dict]:
    """The record in `run_dir`, or None when absent or not a JSON object."""
    try:
        data = json.loads((Path(run_dir) / CONTINUATION_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
