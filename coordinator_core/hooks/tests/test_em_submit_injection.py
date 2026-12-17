"""Tests for the hooks.em_submit_injection interface: the submit literal and marker name."""

from __future__ import annotations

import json

import pytest

from coordinator_core.hooks import em_submit_injection as inj

_PREFIX = "Workflow({name: 'coordinator:engine-ask', args: {ask: "
_SUFFIX = "}})"


def test_literal_plain_prompt() -> None:
    prompt = "Add a subtract(a, b) function to calc.py"
    assert inj.submit_call_literal(prompt) == _PREFIX + json.dumps(prompt) + _SUFFIX


@pytest.mark.parametrize(
    "prompt",
    ['say "hi"', "back\\slash", "line1\nline2\ttab", 'mix "q" \\ \n end', "unicode café ✓", ""],
)
def test_literal_round_trips_through_json(prompt: str) -> None:
    out = inj.submit_call_literal(prompt)
    assert out.startswith(_PREFIX) and out.endswith(_SUFFIX)
    ask = out[len(_PREFIX) : -len(_SUFFIX)]
    assert json.loads(ask) == prompt
    assert "\n" not in out


def test_literal_keeps_non_ascii_unescaped() -> None:
    assert "café" in inj.submit_call_literal("café")


def test_oversized_literal_instructs_verbatim_submit_without_echoing_prompt() -> None:
    prompt = "é" * 130
    instruction = inj.submit_call_literal(prompt)
    assert len(instruction.encode("utf-8")) <= 300
    assert "verbatim" in instruction
    assert "é" not in instruction


def test_literal_names_the_submit_skill() -> None:
    assert inj.SUBMIT_SKILL == "coordinator:engine-ask"
    assert inj.MARKER_NAME == "em-submit-injection.json"


# --- handler -----------------------------------------------------------------

import asyncio
from pathlib import PureWindowsPath

from coordinator_core.session import em_turn_count as etc
from coordinator_core.session import engine_route_state as ers

SID = "sess-sub-1"
PROMPT = 'Add subtract(a, b) to calc.py, and a "pytest" test.'
LITERAL = inj.submit_call_literal(PROMPT)


class Env:
    def __init__(self, tmp_path):
        self.root = tmp_path / "repo"
        (self.root / ".git").mkdir(parents=True)
        self.state = tmp_path / "hub" / SID / "em-turns.json"
        self.phase = ers.RoutePhase(ers.PHASE_UNFIRED)

    def prompt(self, text=PROMPT, **extra) -> dict:
        p = {
            "session_id": SID, "cwd": str(self.root), "hook_event_name": "UserPromptSubmit",
            "prompt": text, "env": {"COORDINATOR_JOB_MODE": "unattended"},
        }
        p.update(extra)
        return p

    def tool(self, name, tool_input=None, **extra) -> dict:
        p = {
            "session_id": SID, "cwd": str(self.root), "hook_event_name": "PreToolUse",
            "tool_name": name, "tool_input": tool_input or {},
            "env": {"COORDINATOR_JOB_MODE": "unattended"},
        }
        p.update(extra)
        return p


def run(params: dict) -> dict:
    return asyncio.run(inj._handler(params))


def ctx(result: dict) -> str:
    return result["hookSpecificOutput"]["additionalContext"]


def first_line(result: dict) -> str:
    """First context line without the shared envelope's provenance marker prefix."""
    return ctx(result).splitlines()[0].removeprefix("[coordinator] ")


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    monkeypatch.setattr(etc, "state_path", lambda root, sid: e.state)
    monkeypatch.setattr(ers, "session_route_phase", lambda *a, **k: e.phase)
    for key in ("COORDINATOR_JOB_MODE", "COORDINATOR_AGENT_ROLE", "COORDINATOR_HOOK_EM_SUBMIT_INJECTION_DISABLED"):
        monkeypatch.delenv(key, raising=False)
    return e


def denied(result: dict) -> str:
    """The deny reason without the provenance prefix; "" when `result` is not a deny."""
    hso = result.get("hookSpecificOutput") or {}
    if hso.get("permissionDecision") != "deny":
        return ""
    return str(hso.get("permissionDecisionReason") or "").removeprefix("[coordinator] ")


def _assert_no_deny(result: dict) -> None:
    assert "permissionDecision" not in json.dumps(result)
    assert "deny" not in json.dumps(result).lower().replace("denied", "")


def test_prompt_injects_literal_first_line(env):
    out = run(env.prompt())
    assert first_line(out) == LITERAL
    _assert_no_deny(out)
    marker = json.loads((env.state.parent / inj.MARKER_NAME).read_text())
    assert marker["prompt"] == PROMPT and marker["submitted"] is False


def test_headless_entrypoint_is_unattended(env):
    p = env.prompt(env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
    assert first_line(run(p)) == LITERAL


def test_process_env_job_mode_is_read(env, monkeypatch):
    monkeypatch.setenv("COORDINATOR_JOB_MODE", "blitz")
    p = env.prompt()
    p["env"] = {}
    assert first_line(run(p)) == LITERAL


@pytest.mark.parametrize("tool,tool_input", [
    ("Read", {"file_path": "calc.py"}), ("Grep", {"pattern": "x"}), ("Glob", {"pattern": "*.py"}), ("Bash", {"command": "ls"}),
])
def test_every_pre_submit_probe_is_denied_with_the_literal(env, tool, tool_input):
    run(env.prompt())
    for _ in range(2):
        out = run(env.tool(tool, tool_input))
        assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
        assert denied(out) == "Pre-submit probe: submit first. " + LITERAL


def test_probe_after_submit_is_allowed(env):
    run(env.prompt())
    run(env.tool("Workflow", {"name": "coordinator:engine-ask"}))
    assert run(env.tool("Read", {"file_path": "calc.py"})) == {}


def test_workflow_submit_marks_submitted_then_probe_silent(env):
    run(env.prompt())
    out = run(env.tool("Workflow", {"name": "coordinator:engine-ask"}))
    assert out == {}
    assert json.loads((env.state.parent / inj.MARKER_NAME).read_text())["submitted"] is True
    assert run(env.tool("Read", {"file_path": "calc.py"})) == {}


def test_workflow_submit_after_a_probe_advisory_stamps_and_stays_silent(env):
    run(env.prompt())
    run(env.tool("Read", {}))
    assert run(env.tool("Workflow", {"name": "coordinator:engine-ask"})) == {}
    assert json.loads((env.state.parent / inj.MARKER_NAME).read_text())["submitted"] is True


def test_attended_workflow_submit_gets_no_advisory(env):
    p = env.tool("Workflow", {"name": "coordinator:engine-ask"})
    p["env"] = {"COORDINATOR_JOB_MODE": "interactive"}
    assert run(p) == {}


@pytest.mark.parametrize("mutate", [lambda e: e.update(COORDINATOR_JOB_MODE="interactive"), lambda e: e.pop("COORDINATOR_JOB_MODE")])
def test_attended_em_prompt_injects_literal(env, mutate):
    p = env.prompt()
    mutate(p["env"])
    assert first_line(run(p)) == LITERAL


def test_non_em_role_workflow_submit_gets_no_advisory(env):
    p = env.tool("Workflow", {"name": "coordinator:engine-ask"})
    p["env"] = {"COORDINATOR_JOB_MODE": "unattended", "COORDINATOR_AGENT_ROLE": "executor"}
    assert run(p) == {}


def test_non_submit_workflow_does_not_mark(env):
    run(env.prompt())
    assert run(env.tool("Workflow", {"name": "something-else"})) == {}
    assert "Pre-submit probe" in denied(run(env.tool("Read", {})))


@pytest.mark.parametrize("command", ["python -m engine_ask.submit --x", "coordinator-invoke workflow.fire {}"])
def test_bash_cli_submit_marks_submitted(env, command):
    run(env.prompt())
    assert run(env.tool("Bash", {"command": command})) == {}
    assert run(env.tool("Read", {})) == {}


@pytest.mark.parametrize("command", ["grep workflow.fire docs.md", "echo engine_ask.submit", "cat x | grep workflow.fire"])
def test_bash_text_mention_of_submit_does_not_mark(env, command):
    run(env.prompt())
    assert "Pre-submit probe" in denied(run(env.tool("Bash", {"command": command})))
    assert json.loads((env.state.parent / inj.MARKER_NAME).read_text())["submitted"] is False


def test_new_prompt_opens_a_new_turn(env):
    run(env.prompt())
    run(env.tool("Read", {}))
    run(env.prompt("second ask"))
    assert denied(run(env.tool("Read", {}))).endswith(inj.submit_call_literal("second ask"))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(agent_id="a1"),
        lambda p: p.update(prompt=""),
        lambda p: p.update(prompt="/compact"),
        lambda p: p.update(prompt="  <task-notification>completed</task-notification>"),
        lambda p: p.update(prompt="WORKER ROLE: do the thing"),
        lambda p: p["env"].update(COORDINATOR_AGENT_ROLE="worker"),
        lambda p: p["env"].update(COORDINATOR_HOOK_EM_SUBMIT_INJECTION_DISABLED="1"),
    ],
)
def test_prompt_silent_cases(env, mutate):
    p = env.prompt()
    mutate(p)
    assert run(p) == {}
    assert not (env.state.parent / inj.MARKER_NAME).exists()


def test_interactive_job_mode_headless_still_injects(env):
    p = env.prompt(env={"COORDINATOR_JOB_MODE": "interactive", "CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
    assert first_line(run(p)) == LITERAL


@pytest.mark.parametrize("phase", [ers.PHASE_IN_FLIGHT, ers.PHASE_LANDED_GREEN, ers.PHASE_UNKNOWN])
def test_prompt_silent_when_run_not_unfired(env, phase):
    env.phase = ers.RoutePhase(phase, "run-1")
    assert run(env.prompt()) == {}


def test_probe_silent_for_agent_id_and_without_marker(env):
    assert run(env.tool("Read", {})) == {}
    run(env.prompt())
    assert run(env.tool("Read", {}, agent_id="sub1")) == {}


def test_other_events_and_tools_silent(env):
    run(env.prompt())
    assert run(env.tool("Edit", {})) == {}
    assert run(env.tool("Read", {}, hook_event_name="PostToolUse")) == {}


def test_errors_return_no_advisory(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(ers, "session_route_phase", boom)
    assert run(env.prompt()) == {}
    assert run({"hook_event_name": "UserPromptSubmit"}) == {}
    assert run("not a dict") == {}


def test_unresolvable_hub_returns_no_advisory(env, monkeypatch):
    def boom(root, sid):
        raise RuntimeError("no hub")

    monkeypatch.setattr(etc, "state_path", boom)
    assert run(env.prompt()) == {}


@pytest.mark.parametrize("cwd", ["/home/dev/repo/pkg", "C:\\Users\\dev\\repo\\pkg", "D:/work/repo/pkg"])
def test_cwd_shapes_reach_the_root_walk(env, cwd, monkeypatch):
    """A POSIX- or Windows-shaped cwd is handed to the root walk unchanged and the op works from the root it returns."""
    from coordinator_core.hooks import _repo_root_walk

    seen = []

    def walk(payload):
        seen.append(payload["cwd"])
        return str(env.root)

    monkeypatch.setattr(_repo_root_walk, "repo_root", walk)
    assert first_line(run(env.prompt(cwd=cwd))) == LITERAL
    assert seen == [cwd]
    assert PureWindowsPath(cwd).drive in ("", "C:", "D:")
