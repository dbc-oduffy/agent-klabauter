"""Counts an EM's shell command that writes code files as one code edit, in the Edit/Write count.

`hooks.nudge_em_code_dispatch.edit_count_verdict` decides: a reminder, or the deny of a running pause.
A command counts once, however many files it writes. A subagent or inside-engine worker payload and an
authorized terminal engine-failure recovery return at once. No subprocess. Fail-open on a crash.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

CODE_WRITE_WORDS = (">", "tee", "sed", "perl", "cp", "mv", "patch", "python", "node", "install", "dd", "truncate")


def _record(envelope: Optional[Dict[str, Any]]) -> Any:
    """The chain's record for `edit_count_verdict`'s answer: its text, offering the engine ask it names."""
    if not envelope:
        return None
    from coordinator_core.bash_guards._rewrite_support import _advisory_record, _deny_record, _offer
    from coordinator_core.hooks.nudge_em_code_dispatch import PAUSE_GUARD

    answer = envelope["hookSpecificOutput"]
    denied = answer.get("permissionDecision") == "deny"
    text = answer["permissionDecisionReason" if denied else "additionalContext"]
    build = _deny_record if denied else _advisory_record
    return build(PAUSE_GUARD, text, (_offer("engine-ask", "engine-ask"),), em_text=text)


def check(cmd: str, session_id: str, cwd: str, payload: Optional[Dict[str, Any]] = None) -> Any:
    """The reminder or deny record for the first counted code file `cmd` writes, else None."""
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    payload = payload or {}
    if not cmd or not session_id or not any(tok in cmd for tok in CODE_WRITE_WORDS):
        return None
    if is_non_em_worker_payload(payload):
        return None
    try:
        from coordinator_core.bash_guards._shell_write_projection import shell_writes
        from coordinator_core.hooks import _em_post_fire
        from coordinator_core.hooks import nudge_em_code_dispatch as counter
        from coordinator_core.hooks._repo_root_walk import repo_root
        from coordinator_core.warp_live import listing_scope

        where = cwd or payload.get("cwd") or ""
        root = repo_root(dict(payload, cwd=where))
        if not root:
            return None
        targets = shell_writes(cmd, where, root)
        path = next((t.abs_path for t in targets if counter.is_counted_code_path(t.abs_path)), None)
        if path is None:
            return None
        with listing_scope():
            if _em_post_fire.terminal_recovery_authorized(root, session_id):
                return None
            return _record(counter.edit_count_verdict(payload, session_id, path, root))
    except Exception:  # noqa: BLE001 -- fail-open
        return None
