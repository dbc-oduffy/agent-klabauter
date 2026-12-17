"""Halt-record guards: the run's started-but-unreturned workflow legs, and held-row re-derivation."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional


def unreturned_legs(worktree_root, run_id: str, session_id: Optional[str]) -> Optional[list]:
    """Sorted agent ids the run's own workflow journal shows started and not returned, less the
    close legs (`run_locate.DEFAULT_AGENT_DESCRIPTIONS`). None when the journal cannot be located
    (no session id, or no uniquely resolved wf dir) or any step raises: unknown, not live."""
    try:
        if not session_id:
            return None
        from coordinator_core.usage import run_locate

        session_dir = run_locate.session_dir_for(session_id)
        if session_dir is None:
            return None
        wf = run_locate.locate_run_dir(session_dir, run_id)
        if wf is None:
            return None
        live = []
        for agent_id in sorted(run_locate._unsettled_agent_ids(wf / "journal.jsonl")):
            if not isinstance(agent_id, str) or Path(agent_id).name != agent_id:
                continue
            try:
                meta = json.loads((wf / f"agent-{agent_id}.meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = None
            description = meta.get("description") if isinstance(meta, dict) else None
            if description in run_locate.DEFAULT_AGENT_DESCRIPTIONS:
                continue
            live.append(agent_id)
        return live
    except Exception:
        return None


def _entry(item) -> tuple:
    if isinstance(item, dict):
        return str(item.get("id") or ""), str(item.get("reason") or "")
    try:
        ident, reason = item
        return str(ident), str(reason or "")
    except (TypeError, ValueError):
        return "", ""


def rederive_held_rows(repo_root, plan_rel: Optional[str], held) -> tuple:
    """`(kept, resolved)` over the snapshot's `held` entries: an entry is resolved when its id is
    not an open spine row (non-dispatchable disposition, or EM-discharged in the plan's
    `evidence.yaml`), or when its reason names spine row ids and none of them is open. An
    unreadable plan keeps every entry and resolves none. `resolved` is a list of ids."""
    held = list(held or [])
    try:
        from coordinator_core.ops.dispatch_emit import spine_read

        plan = Path(repo_root) / str(plan_rel)
        text = plan.read_text(encoding="utf-8")
        rows = [r for r in spine_read.load_rows_memo(text).rows if isinstance(r, dict)]
        canonical = [spine_read.with_canonical_disposition(r) for r in rows]
        open_ids = [
            r["id"]
            for r in canonical
            if r.get("id") and str(r.get("disposition") or "open").strip() not in spine_read.NON_DISPATCHABLE_DISPOSITIONS
        ]
        open_ids = spine_read.drop_em_discharged(plan, text, rows, open_ids)
        all_ids = {str(r["id"]) for r in rows if r.get("id")}
    except Exception:
        return held, []
    open_set = {str(i) for i in open_ids}
    kept, resolved = [], []
    for item in held:
        ident, reason = _entry(item)
        named = {t for t in (m.strip(".") for m in re.findall(r"[A-Za-z0-9_.\-]+", reason)) if t in all_ids}
        if (ident in all_ids and ident not in open_set) or (named and not named & open_set):
            resolved.append(ident)
        else:
            kept.append(item)
    return kept, resolved
