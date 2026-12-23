"""The hook friction log: one JSON line per check that records instead of speaking.

Same record shape as DoE's ``_protected_act.advise_and_record``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.git.repo_root import show_toplevel


def record_friction(guard_id: str, text: str, event: str, cwd: Optional[str]) -> None:
    """Append ``{ts, guard_id, event, deny_text, cwd}`` to
    ``<repo root of cwd>/.coordinator-local/hook-friction.jsonl``, using ``cwd``
    itself outside a repo. An empty ``cwd`` writes nothing: the process's own
    directory is not the session's. Spawns no git and never raises."""
    if not cwd:
        return
    try:
        root = Path(show_toplevel(cwd) or cwd)
        path = root / ".coordinator-local" / "hook-friction.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "guard_id": guard_id,
            "event": event,
            "deny_text": text,
            "cwd": cwd,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        return
