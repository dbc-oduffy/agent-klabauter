"""guard-ue-automation-nullrhi: an automation launch without -nullrhi or a render reason is denied."""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards.guard_ue_automation_nullrhi import check as _check
from coordinator_core.guard_messages.testing import envelope_of

_RUN = 'UnrealEditor-Cmd P.uproject -ExecCmds="Automation RunTests Foo;Quit"'


def check(*args, **kwargs):
    return envelope_of(_check(*args, **kwargs))


def _payload(command, *, tool="Bash", agent_id=None):
    body = {"tool_name": tool, "tool_input": {"command": command}}
    if agent_id is not None:
        body["agent_id"] = agent_id
    return body


@pytest.mark.parametrize(
    "tool,command",
    [
        ("Bash", _RUN),
        ("Bash", "UnrealEditor-Cmd.exe P.uproject -run=Automation -unattended"),
        ("Bash", "cd /x && " + _RUN),
        ("Bash", "timeout 600 " + _RUN),
        ("Bash", 'bash -c \'' + _RUN + "'"),
        ("PowerShell", '& "C:\\UE\\Engine\\Binaries\\Win64\\UnrealEditor.exe" P.uproject -ExecCmds="Automation RunTest Foo"'),
    ],
)
def test_denies_an_automation_launch_without_nullrhi(tool, command):
    result = check(_payload(command, tool=tool))
    assert result is not None
    assert "-nullrhi" in result["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command",
    [
        _RUN + " -nullrhi",
        _RUN + " -NullRHI -unattended",
        _RUN + " --render-reason screenshot",
        'UnrealEditor-Cmd P.uproject -ExecCmds="Automation RunTests Foo" -nullrhi',
        "UnrealEditor-Cmd P.uproject -run=Cook",
        "UnrealEditor P.uproject",
        "grep -n 'Automation RunTests' UnrealEditor.log",
        "echo UnrealEditor-Cmd -ExecCmds=Automation RunTests",
        "git log -- UnrealEditor-Cmd.txt",
        "ls",
    ],
)
def test_allows_a_headless_a_reasoned_or_non_automation_command(command):
    assert check(_payload(command)) is None


def test_an_empty_render_reason_does_not_allow():
    assert check(_payload(_RUN + ' --render-reason ""')) is not None


def test_applies_to_a_subagent_caller_too():
    assert check(_payload(_RUN, agent_id="agent-abc123")) is not None


def test_a_non_command_tool_or_malformed_payload_is_allowed():
    assert _check({"tool_name": "Read", "tool_input": {"command": _RUN}}) is None
    assert _check({"tool_name": "Bash", "tool_input": None}) is None
    assert _check("nope") is None


def test_fails_open_on_exception(monkeypatch, capsys):
    from coordinator_core.bash_guards import guard_ue_automation_nullrhi as mod

    def boom(_cmd):
        raise RuntimeError("x")

    monkeypatch.setattr(mod, "_offending", boom)
    assert mod.check(_payload(_RUN)) is None
    assert "failed open" in capsys.readouterr().err


def _denied_for_nullrhi(command):
    """True when the chain denies `command` with this guard's own reason (box-load guards may also deny)."""
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    out = (dispatch.evaluate_payload_json(payload) or {}).get("hookSpecificOutput", {})
    return out.get("permissionDecision") == "deny" and "-nullrhi" in out.get("permissionDecisionReason", "")


def test_dispatch_chain_denies_without_nullrhi_and_allows_with_nullrhi_or_a_render_reason():
    assert _denied_for_nullrhi(_RUN)
    assert not _denied_for_nullrhi(_RUN + " -nullrhi")
    assert not _denied_for_nullrhi(_RUN + " --render-reason screenshot")
