"""Witnessed add_writes record: out-of-footprint paths an EM admitted to a chunk of a fired run.

Invariant: an admission lives only in a run's record dir (beside ``notes.jsonl``) and carries the
resolved session id of the admitting EM. Stdlib plus read-only owner lookups; spawns no process.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.session.declared_writes import declare_write
from coordinator_core.session.record_homes import home_dir

ADD_WRITES_FILE = "add_writes.jsonl"
MAX_ENTRIES = 64
REASON_CAP = 500
_RECORD_PREFIX = Path(home_dir("", "warp")).as_posix() + "/"


def validate(entries: object) -> list[dict]:
    """Normalise ``[{chunk, path, reason}]``; raise ``ValueError`` naming the first bad entry.

    Paths are normalised backslash to slash with ``./`` stripped.
    """
    from coordinator_core.ops.dispatch_emit.run_artifacts import _norm_rel

    if not isinstance(entries, (list, tuple)):
        raise ValueError("add_writes must be a list of {chunk, path, reason}")
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"add_writes holds {len(entries)} entries; the cap is {MAX_ENTRIES}")
    out: list[dict] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"add_writes[{i}] is not an object with chunk, path and reason")
        chunk = entry.get("chunk")
        chunk = chunk.strip() if isinstance(chunk, str) else ""
        if not chunk:
            raise ValueError(f"add_writes[{i}].chunk is empty")
        path = _norm_rel(entry.get("path"))
        if path is None:
            raise ValueError(f"add_writes[{i}].path {entry.get('path')!r} is not a clean repo-relative path")
        if path.startswith(_RECORD_PREFIX):
            raise ValueError(f"add_writes[{i}].path {path!r} is under {_RECORD_PREFIX}; the record dir lands with the run")
        reason = entry.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        if not reason:
            raise ValueError(f"add_writes[{i}].reason is empty")
        out.append({"chunk": chunk, "path": path, "reason": reason[:REASON_CAP]})
    return out


def witness(root) -> Optional[str]:
    """The resolved session id of the admitting caller, or None on any failure."""
    try:
        from coordinator_core.session import core as session_core

        sid = session_core.resolve_session_id(str(root))
    except Exception:  # noqa: BLE001 -- an unresolvable witness is a refusal upstream, never a raise
        return None
    return sid if isinstance(sid, str) and sid.strip() else None


def foreign_owned(root, run_id: str, paths: Iterable[str]) -> dict[str, str]:
    """``{path: owning_run_id}`` for paths another live run claims; this run's own id is dropped."""
    from coordinator_core.authoring_leaks import run_owner

    owners = run_owner.owning_runs(root, list(paths))
    return {p: r for p, r in owners.items() if r and r != run_id}


def record(dir_: Path, entries: list[dict], witness: str) -> Path:
    """Append one ``{chunk, path, reason, witness, at}`` JSON line per entry to ``dir_/add_writes.jsonl``."""
    from coordinator_core.atomic_append import append_line

    sink = Path(dir_) / ADD_WRITES_FILE
    sink.parent.mkdir(parents=True, exist_ok=True)
    at = datetime.now(timezone.utc).isoformat()
    for e in entries:
        line = json.dumps(
            {"chunk": e["chunk"], "path": e["path"], "reason": e["reason"], "witness": witness, "at": at},
            ensure_ascii=False,
        )
        append_line(sink, (line + "\n").encode("utf-8"))
    declare_write(sink)
    return sink


def read(dirs: Iterable[Path]) -> list[str]:
    """Admitted paths across the dirs, first-seen order, deduplicated; never raises."""
    seen: dict[str, None] = {}
    for d in dirs:
        try:
            text = (Path(d) / ADD_WRITES_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):
            continue
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            path = obj.get("path") if isinstance(obj, dict) else None
            if isinstance(path, str) and path:
                seen.setdefault(path, None)
    return list(seen)


def add_writes_call(run_id: str, entries: list[dict]) -> str:
    """The ``coordinator-invoke workflow.revise`` call text that admits ``entries`` to ``run_id``; a ``'`` in the JSON is shell-escaped as ``'\\''``."""
    payload = {
        "run_id": run_id,
        "add_writes": [{"chunk": e["chunk"], "path": e["path"], "reason": e["reason"]} for e in entries],
    }
    body = json.dumps(payload, ensure_ascii=False).replace("'", "'\\''")
    return "coordinator-invoke workflow.revise '" + body + "'"
