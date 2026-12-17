"""Codex lifecycle context bridge to doctrine-owned audience and Unreal notices."""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from typing import Mapping

from coordinator_core.session.agent_role import classify, native_launch
from coordinator_core.warp_fire import fire_step


_ADAPTER_UNAVAILABLE_SENTENCE = re.compile(r"Report the unavailable route[^;.\n]*[;.]\s*")
_UNVERIFIED_ROUTE_LINE = (
    "example-retrieval-repo route readiness could not be checked in this launch's time budget (the route was not refused): "
    "call the example-retrieval-repo tools directly and trust their result; do not substitute training recall.")


def load_adapter(plugin_root=None) -> ModuleType:
    if plugin_root is None:
        from coordinator_core.content_root import read_content_root
        value = read_content_root()
        if not value:
            raise ValueError("coordinator content root unavailable")
        plugin_root = Path(value)
    root = Path(plugin_root)
    # The content root is either a published plugin (hooks/ at its top) or the DoE
    # authoring checkout, where the plugin sits one level down under coordinator/.
    candidates = (root / "hooks" / "scripts" / "codex-session-context.py",
                  root / "coordinator" / "hooks" / "scripts" / "codex-session-context.py")
    path = next((c for c in candidates if c.is_file()), None)
    if path is None:
        raise ValueError(f"published doctrine lacks Codex session context adapter (looked in {', '.join(str(c) for c in candidates)})")
    spec = importlib.util.spec_from_file_location("coordinator_codex_session_context", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_FAMILY_ALIASES = {"vibe": "mistral"}


def family_of(payload, family=None) -> str | None:
    """Model family of the host that fired the hook: explicit `family`, else the payload provider, else None."""
    raw = family or payload.get("provider")
    if not raw:
        return None
    raw = str(raw).lower()
    return _FAMILY_ALIASES.get(raw, raw)


def engine_dispatch_steer(family: str | None, env: Mapping[str, str] | None = None) -> str:
    """EM session-start steer: dispatch goes through the engine; a native child is given the family's worker-tier model."""
    from coordinator_core.agent_pipe.model_tiers import model_for_agent
    intake = (
        " Preserve provenance and authorization for direct PM asks and expressly authorized relays. "
        "For ordinary peer research intake, a specific gap and a good-faith statement that they tried the corpus are sufficient. "
        "Ask for specifics when the report is vague. A PM quotation or query log is optional."
    )
    lead = "Every new PM ask and product change goes through the engine first: "
    if family == "codex":
        text = lead + fire_step(host=family, codex_env=env if env is not None else {})
    elif family == "agy":
        text = lead + fire_step(host=family)
    else:
        text = lead + "use `coordinator-invoke engine_ask.submit --params-file <file>`."
    text += (
        " Never hand-edit product code or hand-dispatch workers outside an active engine run, "
        "except under confirmed terminal engine-failure recovery with no live fire." + intake
    )
    if not family:
        return text + " A native child you must spawn is passed an explicit worker-tier `model`; never leave it unset, which inherits this EM's model."
    try:
        model = model_for_agent(family, "coordinator:executor")
    except (LookupError, ValueError):
        return text
    return text + f" A native child you must spawn is passed model={model} (worker tier); never leave `model` unset, which inherits this EM's model."


_RETAINED_ROLES = ("worker", "reviewer", "workflow-agent")


def retained_role(payload, env, role: str) -> str:
    """`role` unless classify said unknown for a session whose registry row retains a non-em worker role.

    An explicit env role or worker marker always wins; a row never yields `em`.
    """
    if role != "unknown" or env.get("COORDINATOR_AGENT_ROLE") or env.get("COORDINATOR_AGENT_WORKER"):
        return role
    sid = payload.get("session_id")
    if not isinstance(sid, str):
        return role
    from coordinator_core.session import host_session_registry
    row = host_session_registry.lookup(sid)
    kept = row.get("role") if isinstance(row, dict) and row.get("session_id") == sid else None
    return kept if kept in _RETAINED_ROLES else role


def hook_context_output(payload: dict, role: str, text: str, adapter: ModuleType) -> dict:
    event = payload["hook_event_name"]
    output = {"hookEventName": event, "additionalContext": text}
    if (role == "em" and not payload.get("agent_id")
            and event in ("SessionStart", "UserPromptSubmit")
            and payload.get("coordinator_managed_context") == "em-role-v1"):
        segment_reader = getattr(adapter, "managed_em_role", None)
        if callable(segment_reader):
            try:
                segment = segment_reader(payload)
                if isinstance(segment, str) and segment:
                    raw, body = text.encode("utf-8"), segment.encode("utf-8")
                    offset = raw.find(body)
                    if (offset >= 0 and offset == raw.rfind(body)
                            and (event == "SessionStart" or raw == body)):
                        from hashlib import sha256

                        output["coordinatorEmRole"] = {
                            "offset": offset, "length": len(body), "sha256": sha256(body).hexdigest(),
                        }
            except (OSError, ValueError):
                pass  # invariant: unavailable evidence must preserve the hook output
    return {"hookSpecificOutput": output}


def context(payload, env, *, plugin_root=None, observed=None, probe=None, family=None) -> dict:
    """Build one native hook envelope without changing registration or parent role."""
    role = retained_role(payload, env, classify(payload, env, **(native_launch() if observed is None else observed)))
    adapter = load_adapter(plugin_root)
    route = None
    if adapter.is_unreal(payload):
        if probe is None:
            from coordinator_core.host_hooks.ue_route import probe_example_retrieval_repo
            probe = probe_example_retrieval_repo
        route = probe()
    text = adapter.render_context(payload, role, route)
    if isinstance(route, dict) and route.get("verdict") == "unverified":
        text = _ADAPTER_UNAVAILABLE_SENTENCE.sub("", text).rstrip() + "\n\n" + _UNVERIFIED_ROUTE_LINE
    event = payload.get("hook_event_name")
    if event not in ("SessionStart", "SubagentStart"):
        return {}
    if event == "SessionStart" and role == "em":
        text = f"{text}\n\n{engine_dispatch_steer(family_of(payload, family), env)}"
    return hook_context_output(payload, role, text, adapter)
