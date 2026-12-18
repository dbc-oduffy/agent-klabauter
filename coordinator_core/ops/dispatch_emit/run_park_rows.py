"""Structured per-run parked-row list: rows an EM ruled out of dispatch (a provider-refused row) until a PM reviews them.

Invariant: a parked row lives only in a run's record dir (beside ``notes.jsonl``) and follows the run's
``resumed_from`` chain, so a refire still holds it; the emit that reads it holds the row and its
dependents out of the waves. Stdlib only; spawns no process.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

from coordinator_core.session.declared_writes import declare_write

PARKED_ROWS_FILE = "parked_rows.jsonl"
MAX_ENTRIES = 64
REASON_CAP = 500
_ROW_RE = re.compile(r"^[A-Za-z0-9_@+][A-Za-z0-9_.@+-]*$")


def validate(raw: object) -> list[dict]:
    """Normalise ``[{row, reason, release?}]``; raise ``ValueError`` naming the first bad entry. ``release: true``
    un-parks the row (3c561b: parking C7 held its write-overlap dependent C5 too, and nothing could undo it)."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError("park_rows must be a list of {row, reason}")
    if len(raw) > MAX_ENTRIES:
        raise ValueError(f"park_rows holds {len(raw)} entries; the cap is {MAX_ENTRIES}")
    out: list[dict] = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"park_rows[{i}] is not an object with row and reason")
        row = entry.get("row")
        row = row.strip() if isinstance(row, str) else ""
        if not row or not _ROW_RE.match(row):
            raise ValueError(f"park_rows[{i}].row {entry.get('row')!r} is not a row id")
        reason = entry.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not reason:
            raise ValueError(f"park_rows[{i}].reason is empty")
        release = entry.get("release", False)
        if not isinstance(release, bool):
            raise ValueError(f"park_rows[{i}].release must be true or false")
        out.append({"row": row, "reason": reason[:REASON_CAP], **({"release": True} if release else {})})
    return out


def record(dir_: Path, entries: list[dict], at: str) -> Path:
    """Append one ``{row, reason, at}`` JSON line per entry to ``dir_/parked_rows.jsonl``."""
    from coordinator_core.atomic_append import append_line

    sink = Path(dir_) / PARKED_ROWS_FILE
    sink.parent.mkdir(parents=True, exist_ok=True)
    for e in entries:
        line = json.dumps({"row": e["row"], "reason": e["reason"], "at": at, **({"released": True} if e.get("release") else {})},
                          ensure_ascii=False)
        append_line(sink, (line + "\n").encode("utf-8"))
    declare_write(sink)
    return sink


def read_chain(root: Path, run_id: str) -> dict[str, str]:
    """``{row: reason}`` for ``run_id`` and its ``resumed_from`` predecessors; the nearest run wins per row."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.landing_integrity import _resumed_chain

    chain = [run_id, *_resumed_chain(Path(root), run_id)]
    return read([record_dir(Path(root), rid) for rid in reversed(chain)])


def read(record_dirs: Iterable[Path]) -> dict[str, str]:
    """``{row: reason}`` across the dirs; later line wins per row, and a ``released`` line drops the row; never raises."""
    merged: dict[str, str] = {}
    for d in record_dirs:
        try:
            text = (Path(d) / PARKED_ROWS_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            row, reason = obj.get("row"), obj.get("reason")
            if isinstance(row, str) and row and obj.get("released") is True:
                merged.pop(row, None)
            elif isinstance(row, str) and row and isinstance(reason, str) and reason:
                merged[row] = reason
    return merged
