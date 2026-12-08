"""Tests for coordinator_core.hooks.nudge_em_agent_dispatch."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.hooks import _EAGER_HOOK_MODULES
from coordinator_core.hooks import nudge_em_agent_dispatch as hook
from coordinator_core.ops import baton_pm_turns
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.session_hub_path import session_dir_for

_EXPECTED_CONTEXT = (
    "[coordinator] Direct EM agent dispatch skips engine sizing, review, and "
    "scoped landing (superior in ~95% of tasks). Submit the ask via "
    "coordinator-invoke engine_ask.submit (Workflow coordinator:engine-ask) unless the PM requested agents."
)


@pytest.mark.parametrize("tool", ["spawn_agent", "spawn_subagent", "agents.spawn", "Task", "Subagent"])
def test_native_spawn_tools_draw_the_engine_first_nag(tool: str) -> None:
    _assert_advisory(hook.evaluate({"tool_name": tool, "tool_input": {"message": "do it"}}))


@pytest.mark.parametrize("env", [{"COORDINATOR_AGENT_WORKER": "1"}, {"COORDINATOR_AGENT_ROLE": "worker"}])
def test_native_spawn_by_an_env_marked_worker_is_never_nagged(env: dict) -> None:
    payload = {"tool_name": "spawn_agent", "tool_input": {"message": "x"}, "env": env}
    assert hook.evaluate(payload) == {}


@pytest.mark.parametrize("prompt", ["Do not use agents here.", "never spawn an agent for this", "don't use subagents"])
def test_a_negated_pm_agent_phrase_does_not_suppress(tmp_path: Path, prompt: str) -> None:
    sid = "sess-pm-negated"
    _write_pm_turns(tmp_path, sid, [prompt])
    out = hook.evaluate(
        {"tool_name": "Agent", "session_id": sid, "cwd": str(tmp_path), "tool_input": {"subagent_type": "general-purpose"}},
        repo_root=tmp_path,
    )
    _assert_advisory(out)


def test_a_pm_turn_naming_native_agents_suppresses(tmp_path: Path) -> None:
    sid = "sess-pm-native"
    _write_pm_turns(tmp_path, sid, ["please use native agents for this"])
    out = hook.evaluate(
        {"tool_name": "spawn_agent", "session_id": sid, "cwd": str(tmp_path), "tool_input": {"message": "x"}},
        repo_root=tmp_path,
    )
    assert out == {}


def _assert_advisory(out: dict) -> None:
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["additionalContext"] == _EXPECTED_CONTEXT
    assert "permissionDecision" not in hso
    assert "updatedInput" not in hso


def _write_pm_turns(repo: Path, sid: str, prompts: list[str]) -> None:
    (repo / ".git").mkdir(exist_ok=True)
    sdir = session_dir_for(repo / ".git", sid)
    sdir.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({"turn": idx, "prompt": prompt}) + "\n"
        for idx, prompt in enumerate(prompts)
    ]
    (sdir / "pm_turns.jsonl").write_text("".join(lines), encoding="utf-8")


# ---------------------------------------------------------------------------
# Registration & op handler
# ---------------------------------------------------------------------------


def test_registration_entries_present() -> None:
    assert "coordinator_core.hooks.nudge_em_agent_dispatch" in _EAGER_HOOK_MODULES
    assert (
        OP_MODULE_MAP["hooks.nudge_em_agent_dispatch"]
        == "coordinator_core.hooks.nudge_em_agent_dispatch"
    )
    assert OP_CLASSIFICATION["hooks.nudge_em_agent_dispatch"] == OpClass.COMPUTE_ONLY


def test_handler_dispatches_advisory_and_suppression() -> None:
    out = hook._handler(
        {
            "payload": {
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "general-purpose"},
            }
        }
    )
    _assert_advisory(out)

    suppressed = hook._handler(
        {
            "payload": {
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "coordinator:code-reviewer"},
            }
        }
    )
    assert suppressed == {}


# ---------------------------------------------------------------------------
# Tool matching & positive advisory shapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}},
        {"tool_name": "Agent", "tool_input": {"subagent_type": "coordinator:executor"}},
        {"tool_name": "Agent", "tool_input": {}},
        {"tool_name": "invoke_subagent", "tool_input": {"TypeName": "self"}},
        {"tool_name": "Workflow", "tool_input": {"script": "agent('x')"}},
        {"tool_name": "run_workflow", "tool_input": {"Script": "agent('y')"}},
    ],
)
def test_unexempt_em_dispatch_returns_advisory(payload: dict) -> None:
    _assert_advisory(hook.evaluate(payload))


@pytest.mark.parametrize(
    "payload",
    [
        {"tool_name": "Bash", "tool_input": {"command": "ls"}},
        {"tool_name": "Read", "tool_input": {"file_path": "a.py"}},
        {"tool_name": None, "tool_input": {}},
        {"tool_name": "Agent", "tool_input": "not-a-mapping"},
        {"tool_name": "Agent", "tool_input": None},
    ],
)
def test_non_matching_tool_or_input_suppressed(payload: dict) -> None:
    assert hook.evaluate(payload) == {}


# ---------------------------------------------------------------------------
# (a) Worker / non-EM suppression
# ---------------------------------------------------------------------------


def test_agent_id_suppresses() -> None:
    base = {"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}}
    assert hook.evaluate({**base, "agent_id": "worker-123"}) == {}
    _assert_advisory(hook.evaluate({**base, "agent_id": ""}))


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "Yes"])
def test_coordinator_agent_worker_env_suppresses(val: str) -> None:
    payload = {"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}}
    assert hook.evaluate(payload, env={"COORDINATOR_AGENT_WORKER": val}) == {}
    assert hook.evaluate({**payload, "env": {"COORDINATOR_AGENT_WORKER": val}}) == {}


def test_coordinator_agent_role_non_em_suppresses_and_does_not_leak_os_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "workflow-agent")
    payload = {"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}}
    _assert_advisory(hook.evaluate(payload))
    _assert_advisory(hook.evaluate(payload, env={"COORDINATOR_AGENT_ROLE": "em"}))
    assert hook.evaluate(payload, env={"COORDINATOR_AGENT_ROLE": "workflow-agent"}) == {}
    assert (
        hook.evaluate(
            {**payload, "env": {"COORDINATOR_AGENT_ROLE": "workflow-agent"}},
            env={"COORDINATOR_AGENT_ROLE": "em"},
        )
        != {}
    )


# ---------------------------------------------------------------------------
# (b) Workflow / run_workflow suppression
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["engine-ask", "coordinator:engine-ask", "bug-blitz"])
def test_workflow_exempt_names_suppress(name: str) -> None:
    for tool in ("Workflow", "run_workflow"):
        assert hook.evaluate({"tool_name": tool, "tool_input": {"name": name}}) == {}


def test_workflow_receipt_suppresses_across_repo_root_cwd_and_abs(tmp_path: Path) -> None:
    rel = Path("scripts/wf.py")
    (tmp_path / "scripts").mkdir()
    script = tmp_path / rel
    script.write_text("agent('worker')\n", encoding="utf-8")
    (tmp_path / "scripts/wf.py.emitted.json").write_text("{}", encoding="utf-8")

    # Relative path resolved against repo_root
    assert (
        hook.evaluate(
            {"tool_name": "run_workflow", "tool_input": {"ScriptPath": str(rel)}},
            repo_root=tmp_path,
        )
        == {}
    )
    # Relative path resolved against payload cwd
    assert (
        hook.evaluate(
            {
                "tool_name": "Workflow",
                "cwd": str(tmp_path),
                "tool_input": {"scriptPath": str(rel)},
            }
        )
        == {}
    )
    # Absolute path
    assert (
        hook.evaluate(
            {"tool_name": "Workflow", "tool_input": {"scriptPath": str(script)}}
        )
        == {}
    )


def test_workflow_inline_and_file_agent_call_detection(tmp_path: Path) -> None:
    # Inline without agent( -> suppressed; with agent( -> advisory
    assert hook.evaluate({"tool_name": "Workflow", "tool_input": {"script": "x = 1"}}) == {}
    assert hook.evaluate({"tool_name": "run_workflow", "tool_input": {"Script": "print(1)"}}) == {}
    _assert_advisory(
        hook.evaluate({"tool_name": "Workflow", "tool_input": {"script": "agent('a')"}})
    )

    # Unreceipted file <= 1 MB without agent( -> suppressed; with agent( -> advisory
    no_agent = tmp_path / "no_agent.py"
    no_agent.write_text("def run():\n    return 42\n", encoding="utf-8")
    assert (
        hook.evaluate(
            {"tool_name": "run_workflow", "tool_input": {"ScriptPath": str(no_agent)}}
        )
        == {}
    )

    with_agent = tmp_path / "with_agent.py"
    with_agent.write_text("agent('executor')\n", encoding="utf-8")
    _assert_advisory(
        hook.evaluate(
            {"tool_name": "run_workflow", "tool_input": {"ScriptPath": str(with_agent)}}
        )
    )


def test_workflow_oversize_unreceipted_script_not_read_and_not_suppressed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = tmp_path / "big.py"
    big.write_bytes(b"x" * (hook._SCRIPT_READ_CAP + 1))

    def _boom(*args, **kwargs):
        raise AssertionError("should not read script > 1 MB")

    monkeypatch.setattr(Path, "read_text", _boom)
    _assert_advisory(
        hook.evaluate({"tool_name": "run_workflow", "tool_input": {"ScriptPath": str(big)}})
    )


# ---------------------------------------------------------------------------
# (c) Agent / invoke_subagent exempt roles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", sorted(hook.EXEMPT_ROLES))
def test_exempt_roles_suppressed_with_and_without_prefix(role: str) -> None:
    for candidate in (role, f"coordinator:{role}"):
        assert (
            hook.evaluate(
                {"tool_name": "Agent", "tool_input": {"subagent_type": candidate}}
            )
            == {}
        )
        assert (
            hook.evaluate(
                {"tool_name": "invoke_subagent", "tool_input": {"TypeName": candidate}}
            )
            == {}
        )


# ---------------------------------------------------------------------------
# (d) PM turn direct-agent / hand-work phrases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prompt",
    [
        "Please use agents for this.",
        "Can you use subagents to check both files?",
        "Spawn subagents directly.",
        "Invoke agents on this task.",
        "Do this with subagents.",
        "Just dispatch the agents now.",
        "Please use an agent for this.",
        "Spawn an agent to check it.",
        "Dispatch an agent now.",
        "Do it yourself without waiting.",
        "Do it directly, please.",
        "Do it by hand.",
        "Run it instead of the engine.",
        "Handle this without the engine.",
    ],
)
def test_pm_turn_direct_agent_phrases_suppress(tmp_path: Path, prompt: str) -> None:
    sid = "sess-pm-yes"
    _write_pm_turns(tmp_path, sid, ["unrelated earlier turn", prompt])
    out = hook.evaluate(
        {
            "tool_name": "Agent",
            "session_id": sid,
            "cwd": str(tmp_path),
            "tool_input": {"subagent_type": "general-purpose"},
        },
        repo_root=tmp_path,
    )
    assert out == {}


def test_pm_turn_negative_latest_turn_does_not_suppress(tmp_path: Path) -> None:
    sid = "sess-pm-no"
    _write_pm_turns(
        tmp_path,
        sid,
        ["use subagents on that earlier task", "Now fix the typo in README.md"],
    )
    out = hook.evaluate(
        {
            "tool_name": "Agent",
            "session_id": sid,
            "cwd": str(tmp_path),
            "tool_input": {"subagent_type": "general-purpose"},
        },
        repo_root=tmp_path,
    )
    _assert_advisory(out)


def test_pm_turns_exception_fails_open_to_no_advisory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(baton_pm_turns, "read_turns", _broken)
    out = hook.evaluate(
        {"tool_name": "Agent", "tool_input": {"subagent_type": "general-purpose"}}
    )
    assert out == {}


def test_evaluate_malformed_payload_fails_open() -> None:
    assert hook.evaluate(None) == {}  # type: ignore[arg-type]
    assert hook.evaluate("bad") == {}  # type: ignore[arg-type]
