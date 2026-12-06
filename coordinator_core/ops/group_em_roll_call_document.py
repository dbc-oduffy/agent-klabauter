"""
coordinator_core.ops.group_em_roll_call_document -- JSON-RPC "groupem.roll_call_document".

Purpose: a thin veneer over `coordinator_core.group_em.roll_call_document`. One call assembles the
Markdown document and the read-only executive-rewrite brief for a roll call; a second call with the
rewrite text stores it. Self-registration: importing this module registers the op as a side-effect.

Negative-spec:
    - Never spawns the rewrite worker: the Group EM fires `coordinator:lean-reader` from the returned brief.
    - A non-holder caller writes nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from coordinator_core.group_em import gem_home, roll_call, roll_call_document
from coordinator_core.ipc import CallerFacingValidationError, register_op


@register_op("groupem.roll_call_document")
def _groupem_roll_call_document(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.roll_call_document" handler; an internal and recovery op (the operator
    action is `groupem.roll_call_start`).

    Params: roll_call_id (str, required), caller_session_id (str, required; must be the live Group EM
    holder's session), exec_text (str, optional).

    Without exec_text: writes `<id>.md` and the rewrite brief, returns `{ok, roll_call_id,
    document_path, phases, rewrite: {agent_type, brief_path, output_path}}`. With exec_text: stores
    it as `<id>.exec.md` and returns `{ok, roll_call_id, exec_path}`. An unknown id returns
    `{ok: False, reason: "unknown_roll_call"}` from any session; a non-holder caller returns
    `{ok: False, reason: "not_group_em"}` and writes nothing.
    """
    p = params if isinstance(params, dict) else {}
    op = "groupem.roll_call_document"
    values = {}
    for key in ("roll_call_id", "caller_session_id"):
        value = p.get(key)
        if not isinstance(value, str) or not value.strip():
            raise CallerFacingValidationError(f"{op}: {key} (string) is required")
        values[key] = value
    rc_id, caller = values["roll_call_id"], values["caller_session_id"]
    exec_text = p.get("exec_text")
    if exec_text is not None and not isinstance(exec_text, str):
        raise CallerFacingValidationError(f"{op}: exec_text must be a string")
    try:
        record = roll_call.load_record(rc_id)
    except ValueError as exc:
        raise CallerFacingValidationError(f"{op}: {exc}") from exc
    if record is None:
        return {"ok": False, "reason": "unknown_roll_call"}
    holder = gem_home.gem_holder()
    if not (isinstance(holder, dict) and holder.get("session_id") == caller):
        return {"ok": False, "reason": "not_group_em"}
    if exec_text is not None:
        return {
            "ok": True,
            "roll_call_id": rc_id,
            "exec_path": str(roll_call_document.store_exec_rewrite(rc_id, exec_text)),
        }
    document = roll_call_document.write_document(rc_id)
    brief = roll_call_document.write_rewrite_brief(rc_id)
    return {
        "ok": True,
        "roll_call_id": rc_id,
        "document_path": str(document),
        "phases": roll_call.status(rc_id).get("phases"),
        "rewrite": {
            "agent_type": roll_call_document.REWRITE_AGENT_TYPE,
            "brief_path": str(brief),
            "output_path": str(roll_call_document.exec_path(rc_id)),
        },
    }
