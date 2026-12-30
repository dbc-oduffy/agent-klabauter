"""Codex adapter: payload mapping, engine-event shape, verdict rendering, unserved events."""
from __future__ import annotations

import json
import os
from typing import Any

from coordinator_core.bash_guards import block_subagent_destructive_action, dispatch
from coordinator_core.host_hooks import codex_adapter
from coordinator_core.host_hooks.codex_adapter import _DEFAULT_SHELL_TOOL, SERVED_EVENTS, CodexAdapter, verdict_parts
from coordinator_core.host_hooks.contract import Adapter, neutral_fallback
from coordinator_core.warm import hook_http
import pytest

PAYLOAD = {
    "session_id": "codex-sess-1",
    "hook_event_name": "PreToolUse",
    "cwd": "/work/repo",
    "tool_name": "Bash",
    "tool_input": {"command": "git push origin main"},
}


def test_conforms_to_adapter_protocol() -> None:
    assert isinstance(CodexAdapter(), Adapter)


def test_adapt_event_takes_session_from_payload_not_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_SESSION_ID", "env-session")
    ev = CodexAdapter().adapt_event(PAYLOAD)
    assert ev.session_id == "codex-sess-1"
    assert (ev.host, ev.event, ev.tool_name, ev.cwd) == ("codex", "PreToolUse", _DEFAULT_SHELL_TOOL, "/work/repo")
    assert ev.tool_input == {"command": "git push origin main"}


def test_adapt_event_missing_session_is_empty_never_fabricated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_SESSION_ID", "env-session")
    ev = CodexAdapter().adapt_event({"hook_event_name": "PreToolUse", "tool_name": "Bash"})
    assert ev.session_id == ""
    assert CodexAdapter().engine_event(ev)["session_id"] is None


def test_the_default_shell_is_powershell_on_windows_alone() -> None:
    assert _DEFAULT_SHELL_TOOL == ("PowerShell" if os.name == "nt" else "Bash")


@pytest.mark.parametrize("default", ["Bash", "PowerShell"])
@pytest.mark.parametrize("tool", ["Bash", "exec_command", "shell"])
def test_a_shell_tool_without_a_shell_field_is_named_by_the_box(
    monkeypatch: pytest.MonkeyPatch, tool: str, default: str
) -> None:
    monkeypatch.setattr(codex_adapter, "_DEFAULT_SHELL_TOOL", default)
    assert CodexAdapter().adapt_event({**PAYLOAD, "tool_name": tool}).tool_name == default


@pytest.mark.parametrize("default", ["Bash", "PowerShell"])
@pytest.mark.parametrize("shell, name", [
    ("bash", "Bash"), ("/bin/zsh", "Bash"), ("Q:\\Git\\bin\\bash.exe", "Bash"),
    ("pwsh", "PowerShell"), ("Q:\\v1.0\\powershell.exe", "PowerShell"),
])
def test_a_shell_field_names_the_tool_on_every_box(
    monkeypatch: pytest.MonkeyPatch, default: str, shell: str, name: str
) -> None:
    monkeypatch.setattr(codex_adapter, "_DEFAULT_SHELL_TOOL", default)
    payload = {**PAYLOAD, "tool_input": {"command": "ls", "shell": shell}}
    assert CodexAdapter().adapt_event(payload).tool_name == name


def test_a_tool_that_is_no_shell_keeps_its_name() -> None:
    assert CodexAdapter().adapt_event({**PAYLOAD, "tool_name": "apply_patch"}).tool_name == "apply_patch"


_ASSIGNMENTS = [
    "$files=@('tools/a.py','tools/b.py','tools/c.py'); foreach ($f in $files) { Get-Content $f }",
    "$s='state/warp/run/pre-planning'; Get-Content \"$s/a.md\",\"$s/b.md\" -TotalCount 90; Get-ChildItem 'state/reviews'",
    "$s = 'docs/a.md'\nGet-Content $s",
]
_DELETES = [
    "Remove-Item -Recurse -Force src",
    "ri -r -fo src",
    "$d='src'; Remove-Item -Recurse -Force $d",
    "rm -rf state",
    "rm -fr state && echo done",
    "sudo rm -rf state",
    "bash -lc 'rm -rf state'",
    "for d in state; do rm -rf \"$d\"; done",
    "$d='state'; rm -fr $d",
    "$files=@('a.py','b.py'); rm -fr state",
    "git push --force",
    "git branch -D topic",
    "bash -lc 'git push --force'",
    "bash -lc 'git branch -D topic'",
]


def _worker_verdict(command: str, name: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """The shared guard's decision for a Codex worker's command. Text only; nothing is run.
    trap: the cwd is no temp folder, or every relative target counts as scratch."""
    monkeypatch.setattr(codex_adapter, "_DEFAULT_SHELL_TOOL", name)
    adapter = CodexAdapter()
    event = adapter.engine_event(adapter.adapt_event(
        {**PAYLOAD, "agent_id": "16", "tool_input": {"command": command}}))
    return getattr(block_subagent_destructive_action.check(event), "verdict_kind", "")


@pytest.mark.parametrize("command", _ASSIGNMENTS)
def test_a_windows_worker_may_set_a_variable(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _worker_verdict(command, "PowerShell", monkeypatch) != "deny"


@pytest.mark.parametrize("command", _DELETES)
def test_a_windows_worker_is_refused_what_destroys_work(command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _worker_verdict(command, "PowerShell", monkeypatch) == "deny"


def test_only_an_unnamed_shell_on_windows_is_read_both_ways(monkeypatch: pytest.MonkeyPatch) -> None:
    def flagged(default: str, tool_input: dict) -> bool:
        monkeypatch.setattr(codex_adapter, "_DEFAULT_SHELL_TOOL", default)
        adapter = CodexAdapter()
        return "shell_unnamed" in adapter.engine_event(adapter.adapt_event({**PAYLOAD, "tool_input": tool_input}))

    assert flagged("PowerShell", {"command": "ls"})
    assert not flagged("PowerShell", {"command": "ls", "shell": "pwsh"})
    assert not flagged("PowerShell", {"command": "ls", "shell": "bash"})
    assert not flagged("Bash", {"command": "ls"})


def test_served_events_match_hook_http() -> None:
    assert SERVED_EVENTS == hook_http.SERVED_EVENTS


def test_engine_event_is_framed_by_build_request_with_payload_session() -> None:
    import json

    adapter = CodexAdapter()
    engine_event = adapter.engine_event(adapter.adapt_event(PAYLOAD))
    frame = json.loads(hook_http.build_request(engine_event, hook_http.DEFAULT_OP_NAME))
    assert frame["method"] == hook_http.DEFAULT_OP_NAME
    assert frame["params"]["payload"]["tool_input"] == {"command": "git push origin main"}
    assert frame["params"]["payload"]["session_id"] == "codex-sess-1"
    assert frame["_caller"]["session_id"] == "codex-sess-1"
    assert frame["_origin_worktree"] == "/work/repo"


def test_unserved_event_has_no_engine_event_and_renders_neutral() -> None:
    adapter = CodexAdapter()
    ev = adapter.adapt_event({**PAYLOAD, "hook_event_name": "SessionStart"})
    assert adapter.engine_event(ev) is None
    assert adapter.render(ev, {"decision": "deny", "reason": "x"}) == neutral_fallback("codex") == {}


def test_deny_renders_exactly_the_hook_http_deny_shape() -> None:
    adapter = CodexAdapter()
    ev = adapter.adapt_event(PAYLOAD)
    out = adapter.render(ev, {"decision": "deny", "reason": "push to non-owned remote"})
    assert out == hook_http.deny_response("PreToolUse", "push to non-owned remote")


def test_nested_engine_deny_is_rendered_as_deny() -> None:
    adapter = CodexAdapter()
    ev = adapter.adapt_event(PAYLOAD)
    engine = hook_http.deny_response("PreToolUse", "nested reason")
    assert adapter.render(ev, engine) == engine


def test_deny_without_reason_still_carries_a_reason() -> None:
    out = CodexAdapter().render(CodexAdapter().adapt_event(PAYLOAD), {"decision": "deny"})
    assert out["hookSpecificOutput"]["permissionDecisionReason"]


def test_allow_and_empty_render_empty_object() -> None:
    adapter = CodexAdapter()
    ev = adapter.adapt_event(PAYLOAD)
    for verdict in ({}, {"decision": "allow"}, None):
        assert adapter.render(ev, verdict) == {}


# Premise (unprobed live): codex has no ask it can answer under `codex exec` (`codex exec --help`: approvals
# are bypassed or auto-reviewed, never put to a human). A `{}` answer drops the ask and its reason: a silent
# pass. Registry class -> deny; else the reason reaches the model as additionalContext.
@pytest.mark.parametrize("verdict", [
    {"decision": "ask", "reason": "r"},
    {"decision": "force_ask", "reason": "r"},
    {"hookSpecificOutput": {"permissionDecision": "ask", "permissionDecisionReason": "r"}},
])
def test_a_non_registry_ask_reaches_the_model_as_additional_context_never_silently(verdict) -> None:
    adapter = CodexAdapter()
    out = adapter.render(adapter.adapt_event(PAYLOAD), verdict)
    assert out == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "r"}}


@pytest.mark.parametrize("decision", ["ask", "force_ask"])
def test_a_registry_classed_guard_ask_is_a_deny_with_its_reason(decision) -> None:
    adapter = CodexAdapter()
    out = adapter.render(adapter.adapt_event(PAYLOAD),
                         {"decision": decision, "reason": "r", "guard": "block-held-push"})
    assert out == hook_http.deny_response("PreToolUse", "r")


def test_an_unknown_guard_name_is_not_registry_backed_so_its_ask_stays_an_advisory() -> None:
    adapter = CodexAdapter()
    out = adapter.render(adapter.adapt_event(PAYLOAD), {"decision": "ask", "reason": "r", "guard": "no-such-guard"})
    assert out["hookSpecificOutput"]["additionalContext"] == "r"


def test_verdict_parts_flat_nested_and_absent() -> None:
    assert verdict_parts({"permissionDecision": "deny", "permissionDecisionReason": "r"}) == ("deny", "r")
    assert verdict_parts({"decision": "deny", "reason": "r"}) == ("deny", "r")
    assert verdict_parts(None) == ("", "")


@pytest.mark.parametrize("command", [
    "rm -rf state",
    "bash -lc 'rm -rf state'",
    "git push --force",
    "bash -lc 'git push --force'",
    "git branch -D topic",
])
def test_the_main_session_gets_the_bash_answer_under_the_powershell_name(command: str) -> None:
    def denied(**named: Any) -> bool:
        event = {**PAYLOAD, "tool_input": {"command": command}, **named}
        return '"deny"' in json.dumps(dispatch.evaluate_payload_json(json.dumps(event)))

    as_powershell = denied(tool_name="PowerShell", shell_unnamed=True)
    assert as_powershell == denied(tool_name="Bash")
    assert as_powershell or "push" not in command
