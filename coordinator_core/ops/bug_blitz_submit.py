"""coordinator_core.ops.bug_blitz_submit -- JSON-RPC "bug_blitz.submit": the bug-blitz door for a caller with
no Workflow tool (Codex, Grok).

Wire params: the skill args `targets`, `appetite`, `limit`, `budget_tokens`, `rulings`, plus `fire` (bool,
default true: hand the run to `workflow.fire` with `expected=<sha256>`; false mints without starting) and
optional `session_id`, `cwd`, `agent_id`. The authenticated EM session supplies the session; an explicit
`session_id` must match it. Unresolved identity returns `bad-request` with `routing_status: routing-unresolved`.
Any other param returns `bad-request`. A caller carrying `agent_id` is refused by the hook's own gate.

The op builds the synthetic Workflow payload the PreToolUse hook parses and calls
`hooks.submit_bug_blitz.evaluate`, so hook and op share one submission path.

Reply, never empty: `{run_id, script_path, sha256, fire_args, reason}` (plus `fire` when `fire` is not false)
or `{refused, reason}`. A fire that is refused or raises after a successful submit keeps the run handle and adds
`fire_error` naming the cause.

Spec backlink: docs/plans/2026-12/2026-12-21-hnd-bug-blitz-op-b67696.md § C1
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op

_SKILL_ARGS = ("targets", "appetite", "limit", "budget_tokens", "rulings")
_KNOWN_KEYS = frozenset((*_SKILL_ARGS, "fire", "session_id", "cwd", "agent_id"))


@register_op("bug_blitz.submit")
def _bug_blitz_submit(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Submit one bug blitz through the hook's gates and fire it headless unless `fire` is false."""
    from coordinator_core.hooks.submit_bug_blitz import SUBMIT_NAME, _is_deny, evaluate
    from coordinator_core.ops.engine_ask_submit import _present, _with_bound_identity

    if not isinstance(params, dict):
        return {"refused": "bad-request", "reason": "bug_blitz.submit takes an object of params."}
    if repo_root is not None and repo_root.name == ".git":
        repo_root = repo_root.parent
    unknown = sorted(set(params) - _KNOWN_KEYS)
    if unknown:
        return {
            "refused": "bad-request",
            "reason": f"Unknown param(s): {', '.join(unknown)}. Accepted: {', '.join(sorted(_KNOWN_KEYS))}.",
        }
    if not isinstance(params.get("fire", True), bool):
        return {"refused": "bad-request", "reason": "fire must be a boolean (default true; false mints without starting)."}
    for key in ("session_id", "cwd"):
        if key in params and not _present(params[key]):
            return {"refused": "bad-request", "reason": f"{key} must be a non-empty string when supplied."}

    identity = _with_bound_identity({}, repo_root)
    session_id = identity.get("session_id")
    claimed = params.get("session_id")
    if not session_id or (_present(claimed) and claimed.strip() != session_id):
        return {
            "refused": "bad-request", "routing_status": "routing-unresolved",
            "reason": "Identity unresolved: submit from an authenticated EM session with a verified session and provider.",
        }
    cwd = params.get("cwd") or identity.get("cwd") or (str(repo_root) if repo_root is not None else None)
    if not cwd:
        return {"refused": "bad-request", "reason": "cwd unresolved: pass an absolute cwd."}

    skill_args = {key: params[key] for key in _SKILL_ARGS if key in params}
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": SUBMIT_NAME, "args": skill_args},
        "cwd": cwd,
        "session_id": session_id,
    }
    if params.get("agent_id"):
        payload["agent_id"] = params["agent_id"]
    envelope = evaluate(payload)
    hso = envelope.get("hookSpecificOutput") if isinstance(envelope, dict) else None
    if not isinstance(hso, dict):
        return {"refused": "gate-refused", "reason": "The bug-blitz gate returned no decision."}
    if _is_deny(envelope):
        return {"refused": "gate-refused", "reason": hso.get("permissionDecisionReason", "")}
    updated = hso.get("updatedInput")
    if not isinstance(updated, dict) or not updated.get("scriptPath"):
        return {"refused": "gate-refused", "reason": "The bug-blitz gate allowed without a script to fire."}
    script = Path(updated["scriptPath"])
    try:
        sha256 = hashlib.sha256(script.read_bytes()).hexdigest()
    except OSError as exc:
        return {"refused": "gate-refused", "reason": f"Emitted script unreadable: {exc}"}
    reply = {
        "run_id": script.parent.name,
        "script_path": str(script),
        "sha256": sha256,
        "fire_args": updated.get("args"),
        "reason": hso.get("permissionDecisionReason", ""),
    }
    if not params.get("fire", True):
        return reply

    from coordinator_core.ops.workflow_fire.op import _workflow_fire

    fire_params = {"script_path": reply["script_path"], "args": reply["fire_args"],
                   "expected": sha256, "run_id": reply["run_id"]}
    try:
        reply["fire"] = _workflow_fire(fire_params, Path(cwd))
        fired = reply["fire"]
        if isinstance(fired, dict) and fired.get("refused"):
            reply["fire_error"] = f"{fired['refused']}: {fired.get('reason', '')}"
        elif not isinstance(fired, dict) or not isinstance(fired.get("fire_id"), str) or not fired["fire_id"].strip():
            reply["fire_error"] = "Requested fire returned no fire_id; reconcile the minted run before retrying."
    except Exception as exc:  # the minted run survives a failed launch
        reply["fire_error"] = f"{type(exc).__name__}: {exc}"
    return reply
