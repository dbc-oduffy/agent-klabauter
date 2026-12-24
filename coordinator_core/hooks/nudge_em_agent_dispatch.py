"""coordinator_core.hooks.nudge_em_agent_dispatch — PreToolUse EM agent-dispatch advisory op.

Advisory-only: nudges top-level EM sessions dispatching raw Agent/invoke_subagent
workers or unreceipted agent-spawning Workflow/run_workflow scripts toward
``coordinator-invoke engine_ask.submit``. Never denies, never emits
``updatedInput``, speaks once per session (one claim sentinel, no other disk
files), and spawns no subprocesses.

Forwarder contract: ``evaluate(payload, env=None, repo_root=None) -> dict`` is
the single body behind ``@register_op("hooks.nudge_em_agent_dispatch")`` and
external PreToolUse forwarders. Any internal error fails open to ``no_advisory()``
(``{}``).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core._hook_envelope import context_only, no_advisory, payload_of
from coordinator_core.hooks._engine_first_once import claim_once
from coordinator_core.ipc import register_op

_ONCE_KEY = "agent-dispatch-nag"

_MATCHED_TOOLS = frozenset({
    "Agent", "Workflow", "invoke_subagent", "run_workflow",
    "spawn_agent", "spawn_subagent", "agents.spawn", "Task", "Subagent",
})
_WORKFLOW_TOOLS = frozenset({"Workflow", "run_workflow"})

_EXEMPT_WORKFLOW_SUFFIXES = ("engine-ask", "bug-blitz")

_SCRIPT_READ_CAP = 1_000_000

EXEMPT_ROLES = frozenset({
    "code-reviewer",
    "code-reviewer-weekly",
    "test-runner",
    "apm",
    "premise-checker",
    "prior-art-checker",
    "plan-reviewer",
    "plan-coverage-checker",
    "falsifier-integrity-reviewer",
    "exit-criterion-judge",
    "overengineering-reviewer",
    "subtractive-adjudicator",
    "security-audit-worker",
    "doc-link-checker",
    "docs-checker",
    "research",
    "lean-reader",
    "op-relay",
    "git-commit-agent",
    "Explore",
})

_PM_DIRECT_RE = re.compile(
    r"\b(?:"
    r"(?:use|spawn|invoke|with)\s+(?:(?:a|an|the)\s+)?(?:native\s+)?(?:sub)?agents?"
    r"|dispatch\s+(?:(?:a|an|the)\s+)?(?:native\s+)?(?:sub)?agents?"
    r"|invoke_subagent"
    r"|do\s+it\s+(?:yourself|directly|by\s+hand)"
    r"|instead\s+of\s+the\s+engine"
    r"|without\s+the\s+engine"
    r")\b",
    re.IGNORECASE,
)

# invariant: a negation up to three words before a direct-agent phrase reverses it ("do not use agents").
_NEGATED_BEFORE_RE = re.compile(
    r"(?:\bnot|\bnever|\bno|\bwithout|n't|\bstop|\bavoid|\binstead\s+of)\s+(?:\w+\s+){0,3}$",
    re.IGNORECASE,
)

_ADVISORY_MESSAGE = (
    "Hand-dispatching a code-writing agent: prefer coordinator-invoke "
    "engine_ask.submit unless the PM asked for agents."
)

_CODE_WRITING_ROLES = frozenset({"executor", "implementer"})

_PROMPT_KEYS = ("prompt", "Prompt", "message", "Message", "description", "task")

_WRITE_INTENT_RE = re.compile(
    r"\b(?:edit|implement|fix|refactor|modify|patch|rewrite|rename"
    r"|write\s+(?:the\s+|a\s+|some\s+)?(?:code|tests?|files?|fix)"
    r"|code\s+changes?)\b",
    re.IGNORECASE,
)

_READ_ONLY_RE = re.compile(r"\bread[\s-]?only\b", re.IGNORECASE)


def _resolve_eff_env(
    params: Mapping, env: Optional[Mapping[str, str]]
) -> dict[str, object]:
    """Merge ``payload.get('env')`` and explicit ``env`` without reading ``os.environ``."""
    eff_env: dict[str, object] = {}
    payload_env = params.get("env")
    if isinstance(payload_env, Mapping):
        eff_env.update(payload_env)
    if isinstance(env, Mapping):
        eff_env.update(env)
    return eff_env


def _is_worker_or_non_em(params: Mapping, eff_env: Mapping[str, object]) -> bool:
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    if is_non_em_worker_payload({**params, "env": dict(eff_env)}):
        return True
    return (eff_env.get("COORDINATOR_AGENT_ROLE") or "em") != "em"


def _candidate_script_paths(
    raw_path: str, params: Mapping, repo_root
) -> list[Path]:
    path = Path(raw_path)
    if path.is_absolute():
        return [path]
    candidates: list[Path] = []
    seen: set[Path] = set()
    for base in (repo_root, params.get("cwd")):
        if isinstance(base, (str, Path)) and str(base):
            cand = Path(base) / path
            if cand not in seen:
                seen.add(cand)
                candidates.append(cand)
    return candidates or [path]


def _workflow_suppressed(tool_input: Mapping, params: Mapping, repo_root) -> bool:
    wf_name = tool_input.get("name")
    if isinstance(wf_name, str) and wf_name.endswith(_EXEMPT_WORKFLOW_SUFFIXES):
        return True

    raw_path = tool_input.get("scriptPath")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raw_path = tool_input.get("ScriptPath")

    candidates: list[Path] = []
    if isinstance(raw_path, str) and raw_path.strip():
        candidates = _candidate_script_paths(raw_path.strip(), params, repo_root)
        for cand in candidates:
            if cand.with_name(cand.name + ".emitted.json").is_file():
                return True

    inline_script = (
        tool_input.get("script")
        if isinstance(tool_input.get("script"), str)
        else tool_input.get("Script")
    )
    if isinstance(inline_script, str):
        return "agent(" not in inline_script

    for cand in candidates:
        if cand.is_file():
            try:
                if cand.stat().st_size <= _SCRIPT_READ_CAP:
                    text = cand.read_text(encoding="utf-8", errors="replace")
                    return "agent(" not in text
            except OSError:
                return False
            return False
    return False


def _agent_role(tool_input: Mapping) -> str:
    raw_role = next(
        (tool_input[k] for k in ("subagent_type", "TypeName", "agent_type", "subagentType")
         if isinstance(tool_input.get(k), str)),
        None,
    )
    role = raw_role.strip() if isinstance(raw_role, str) else ""
    if role.startswith("coordinator:"):
        role = role[len("coordinator:"):]
    return role


def _agent_suppressed(tool_input: Mapping) -> bool:
    """True unless the dispatch is code-writing: a writing role or a prompt stating write intent."""
    role = _agent_role(tool_input)
    if role in EXEMPT_ROLES:
        return True
    prompt = " ".join(
        tool_input[k] for k in _PROMPT_KEYS if isinstance(tool_input.get(k), str)
    )
    if _READ_ONLY_RE.search(prompt):
        return True
    return role not in _CODE_WRITING_ROLES and not _WRITE_INTENT_RE.search(prompt)


def _pm_requested_direct_agents(params: Mapping, repo_root) -> bool:
    from coordinator_core.ops import baton_pm_turns

    cwd_val = repo_root or params.get("cwd") or ""
    res = baton_pm_turns.read_turns(
        session_id=params.get("session_id"),
        cwd=str(cwd_val),
        turn=-1,
    )
    if not isinstance(res, Mapping) or not res.get("ok"):
        return False
    text = res.get("text")
    if not isinstance(text, str):
        return False
    return any(not _NEGATED_BEFORE_RE.search(text[: m.start()]) for m in _PM_DIRECT_RE.finditer(text))


def _engine_free(params: Mapping, repo_root) -> bool:
    """True when an `engine-role: none` skill is in force for the current PM turn."""
    from coordinator_core.hooks._repo_root_walk import repo_root as _repo_root
    from coordinator_core.session.skill_engine_role import engine_free_in_force

    root = _repo_root(dict(params)) if params.get("cwd") else repo_root
    return engine_free_in_force(root, params.get("session_id"), params.get("transcript_path"))


def _evaluate(
    params: Mapping, env: Optional[Mapping[str, str]], repo_root
) -> dict:
    tool_name = params.get("tool_name")
    if tool_name not in _MATCHED_TOOLS:
        return no_advisory()

    tool_input = params.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return no_advisory()

    eff_env = _resolve_eff_env(params, env)
    if _is_worker_or_non_em(params, eff_env):
        return no_advisory()

    if tool_name in _WORKFLOW_TOOLS:
        if _workflow_suppressed(tool_input, params, repo_root):
            return no_advisory()
    elif _agent_suppressed(tool_input):
        return no_advisory()

    if _pm_requested_direct_agents(params, repo_root) or _engine_free(params, repo_root):
        return no_advisory()

    session_id = params.get("session_id")
    if not isinstance(session_id, str) or not claim_once(session_id, _ONCE_KEY):
        return no_advisory()

    return context_only("PreToolUse", _ADVISORY_MESSAGE)


def evaluate(
    payload: dict,
    env: Optional[Mapping[str, str]] = None,
    repo_root=None,
) -> dict:
    """Single-call forwarder seam -- see module docstring."""
    try:
        unwrapped = payload_of(payload)
        if not isinstance(unwrapped, Mapping):
            return no_advisory()
        return _evaluate(unwrapped, env, repo_root)
    except Exception:
        return no_advisory()


def _sibling_key(envelope: object, key: str) -> object:
    """`envelope[key]` read beside `payload`, not inside it."""
    return envelope.get(key) if isinstance(envelope, Mapping) else None


@register_op("hooks.nudge_em_agent_dispatch")
def _handler(params: dict, repo_root=None) -> dict:
    payload = payload_of(params)
    env = payload.get("env") if isinstance(payload, Mapping) else None
    if not isinstance(env, Mapping):
        env = _sibling_key(params, "env")
    return evaluate(payload, env if isinstance(env, Mapping) else {}, repo_root)
