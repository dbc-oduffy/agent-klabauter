"""workflow_fire.native_route -- which route an engine starter takes for a submitter: the EM's native Workflow tool or a headless fire.

`resolve` answers from a POSITIVE signal only: a Claude Code EM (registered claude roster role, or the Claude Code
launcher env) is `native`; a `warp_fire.NO_WORKFLOW_HOSTS` member is `headless` naming the host; anything else is
`headless` with `no_native_path: unresolved-host`.
Trap: `halt_refire.detect_host` returning None is not proof of Claude Code; it is None for every non-NO_WORKFLOW host.
`handoff_notice` enqueues one mailbox message to the EM carrying the `native_call`; no spawn, no registry scan.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Mapping

from coordinator_core.agent_pipe import bridge, notice_ledger, roster
from coordinator_core.agent_pipe.contract import KIND_CLAUDE
from coordinator_core.git.agent_provenance import VENDOR_ENV, detect_agent_provenance
from coordinator_core.ops.workflow_fire.notify import FROM_IDENTITY
from coordinator_core.warp_fire import NO_WORKFLOW_HOSTS

NATIVE = "native"
HEADLESS = "headless"
UNRESOLVED_HOST = "unresolved-host"
NO_NATIVE_PATH = "no_native_path"
_CLAUDE_ENV = "CLAUDECODE"


@dataclass(frozen=True)
class NativeRoute:
    """`kind` is `native` or `headless`; `host` the resolved vendor (None when unresolved); `reason` is `no_native_path: <host>` for a headless route."""

    kind: str
    host: str | None
    reason: str


def _headless(host: str | None) -> NativeRoute:
    return NativeRoute(HEADLESS, host, f"{NO_NATIVE_PATH}: {host or UNRESOLVED_HOST}")


def _from_env(env: Mapping[str, str]) -> NativeRoute:
    prov = detect_agent_provenance(env)
    if prov is not None and prov.vendor in NO_WORKFLOW_HOSTS:
        return _headless(prov.vendor)
    vendor = str(env.get(VENDOR_ENV, "")).strip().lower()
    if vendor == KIND_CLAUDE or (not vendor and str(env.get(_CLAUDE_ENV, "")).strip() not in ("", "0")):
        return NativeRoute(NATIVE, KIND_CLAUDE, "claude-code-env")
    return _headless(None)


def _from_principal(name: str) -> NativeRoute:
    binding = roster.resolve(name)
    kind = binding.get("kind") if isinstance(binding, dict) else None
    if kind == KIND_CLAUDE:
        return NativeRoute(NATIVE, KIND_CLAUDE, "claude-roster-role")
    if kind in NO_WORKFLOW_HOSTS:
        return _headless(kind)
    return _headless(None)


def resolve(principal_or_env: str | Mapping[str, str] | None = None) -> NativeRoute:
    """The route for a submitter: a roster identity name (str), an env mapping, or None for the process env.

    Never raises on an unbound or malformed principal; that is the unresolved headless route.
    """
    try:
        if isinstance(principal_or_env, str):
            return _from_principal(principal_or_env) if principal_or_env.strip() else _headless(None)
        return _from_env(os.environ if principal_or_env is None else principal_or_env)
    except Exception:  # noqa: BLE001 - an unreadable roster is no positive signal
        return _headless(None)


def native_call(script_path: str, args: Any, run_id: str) -> str:
    """The exact `Workflow({"scriptPath": ..., "args": ...})` call string the EM runs for `run_id`'s script."""
    if not run_id:
        raise ValueError("native_call needs a run_id")
    return f'Workflow({{"scriptPath": {json.dumps(script_path)}, "args": {json.dumps(args)}}})'


def minted_start_command(run_id: str) -> str:
    """The exact shell command that starts the run `run_id` left at stage minted."""
    payload = json.dumps({"run_id": run_id, "action": "start"}, separators=(",", ":"))
    return f"coordinator-invoke dispatch.minted_run '{payload}'"


def handoff_ready(root, run_id: str, script_path: str, args: Any, notify_to: str) -> bridge.Delivery:
    """Start the recovery clock only after the recipient got a fresh ready notice."""
    import time
    from pathlib import Path

    delivery = handoff_notice(run_id, script_path, args, notify_to)
    if delivery.status in ("delivered", "handed-off", "queued"):
        from coordinator_core.ask_spool import handoff_watch
        from coordinator_core.ops.dispatch_emit import emit_failure

        try:
            handoff_watch.remember(Path(root), run_id, notify_to, time.time(), script_path)
        except (OSError, ValueError, RuntimeError) as exc:
            emit_failure.log_housekeeping(Path(root), __file__, f"Cannot record handoff of {run_id}: {type(exc).__name__}")
    return delivery


def handoff_notice(run_id: str, script_path: str, args: Any, notify_to: str) -> bridge.Delivery:
    """Enqueue one mailbox message to `notify_to` carrying the native call; returns the Delivery.

    The text is a pure function of the inputs and the ledger key is (workflow.fire, run_id, notify_to), so a
    second notice for the same run is `already-delivered` with nothing routed.
    """
    text = (f"workflow.fire handoff: run {run_id} is minted and waiting. Start it with: {minted_start_command(run_id)}")
    if os.path.basename(str(script_path).replace("\\", "/")) != f"{run_id}.workflow.mjs":
        text += f" . Run: {native_call(script_path, args, run_id)}"
    return notice_ledger.deliver_workflow(run_id, FROM_IDENTITY, notify_to, text)
