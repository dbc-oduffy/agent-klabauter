"""Belt-bearing engine-ask routing: the Workflow-tool call is rewritten onto a run `workflow.fire` hosts.

A research-belt gate runs as an engine op (`engineOp`), bound only by the headless `workflow.fire` runner.
`route` is called by `submit_engine_ask` after `dispatch.emit` minted a run: when the emitted script carries
the belt gate it fires that script headless (the one run) and answers the rewrite onto an inert receipted
script, so no native run starts beside it. Every failure returns None and the caller keeps its own rewrite.

Negative spec: never denies, never relays through an agent, never touches a script without the gate.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

BELT_GATE_MARKER = "engineOp unavailable: the research-belt gate runs as an engine op"

_INERT_JS = r"""export const meta = { name: 'engine-ask-headless-routed', description: 'The run is hosted by workflow.fire' }
return { status: 'routed_headless', run_id: __RUN_ID__, fire_id: __FIRE_ID__, backend: __BACKEND__ };
"""


def _default_fire(params: dict, root: Path) -> dict:
    from coordinator_core.ops.workflow_fire.op import _workflow_fire

    return _workflow_fire(params, root)


def has_belt_gate(script_text: str) -> bool:
    """True when the emitted script's research-belt gate needs an engine-op binding."""
    return BELT_GATE_MARKER in script_text


def route(
    root: Path,
    script: str,
    run_id: str,
    fire_args: Optional[Mapping[str, Any]],
    payload: Mapping[str, Any],
    *,
    backend: str = "claude",
    fire: Optional[Callable[[dict, Path], dict]] = None,
) -> Optional[tuple[dict, str]]:
    """`(new_input, note)` rewriting the call onto the headless-hosted run of `script`, or None to keep the native run."""
    try:
        data = Path(script).read_bytes()
        if not has_belt_gate(data.decode("utf-8", errors="replace")):
            return None
        import hashlib

        from coordinator_core.ops.workflow_fire.authority import require_queue_authority
        from coordinator_core.ops.workflow_fire.receipt import write_fire_receipt

        session_id = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
        require_queue_authority(payload.get("cwd"), session_id)
        params: dict = {
            "script_path": str(script), "expected": hashlib.sha256(data).hexdigest(),
            "executor": "headless", "backend": backend, "run_id": run_id, "caller_session_id": session_id,
        }
        if session_id:
            params["notify_to"] = session_id
        if fire_args:
            params["args"] = dict(fire_args)
        inert = root / "scratch" / "warp" / f"belt-headless-{run_id}.workflow.mjs"
        inert.parent.mkdir(parents=True, exist_ok=True)

        def _write_inert(fire_id: str) -> None:
            body = (
                _INERT_JS.replace("__RUN_ID__", json.dumps(run_id))
                .replace("__FIRE_ID__", json.dumps(fire_id))
                .replace("__BACKEND__", json.dumps(backend))
                .encode("utf-8")
            )
            inert.write_bytes(body)
            write_fire_receipt(inert, script_bytes=body)

        # Written before the fire so a failure after it can never leave a native run beside the hosted one.
        _write_inert("pending")
        fired = (fire or _default_fire)(params, root)
        fire_id = fired.get("fire_id") if isinstance(fired, dict) else None
        if not isinstance(fire_id, str) or not fire_id.strip():
            return None
        try:
            _write_inert(fire_id)
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        return None
    note = (
        f"Run {run_id} carries a research-belt gate, which needs an engine op the Workflow tool does not bind: "
        f"it is hosted headless by workflow.fire (fire {fire_id}, backend {backend}); this call only reports that."
    )
    return {"scriptPath": str(inert)}, note
