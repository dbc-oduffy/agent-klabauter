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
    "[coordinator] Hand-dispatching a code-writing agent: prefer coordinator-invoke "
    "engine_ask.submit unless the PM asked for agents."
)

_WRITE_PROMPT = "implement the fix in foo.py"
_GP_WRITE = {"subagent_type": "general-purpose", "prompt": _WRITE_PROMPT}

_real_evaluate = hook.evaluate


@pytest.fixture(autouse=True)
def _fresh_session_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every payload without a session_id gets its own, so each call is that session's first."""
    counter = iter(range(1_000_000))

    def _evaluate(payload, env=None, repo_root=None):
        if isinstance(payload, dict) and "session_id" not in payload:
            payload = {**payload, "session_id": f"auto-sess-{next(counter)}"}
        return _real_evaluate(payload, env, repo_root)

    monkeypatch.setattr(hook, "evaluate", _evaluate)


def test_the_nag_speaks_once_per_session_and_a_second_session_hears_it_again() -> None:
    payload = {"tool_name": "Agent", "session_id": "sess-once-a", "tool_input": _GP_WRITE}
    _assert_advisory(_real_evaluate(payload))
    assert _real_evaluate(payload) == {}
    assert _real_evaluate(payload) == {}
    _assert_advisory(_real_evaluate({**payload, "session_id": "sess-once-b"}))


def test_a_payload_without_a_session_id_is_silent() -> None:
    assert _real_evaluate({"tool_name": "Agent", "tool_input": _GP_WRITE}) == {}


def test_a_suppressed_dispatch_does_not_burn_the_once() -> None:
    sid = "sess-suppressed-first"
    read_only = {"tool_name": "Agent", "session_id": sid, "tool_input": {"subagent_type": "general-purpose"}}
    assert _real_evaluate(read_only) == {}
    assert _real_evaluate({**read_only, "agent_id": "worker-1", "tool_input": _GP_WRITE}) == {}
    _assert_advisory(_real_evaluate({**read_only, "tool_input": _GP_WRITE}))
    assert _real_evaluate({**read_only, "tool_input": _GP_WRITE}) == {}


@pytest.mark.parametrize("tool", ["spawn_agent", "spawn_subagent", "agents.spawn", "Task", "Subagent"])
def test_native_spawn_tools_draw_the_engine_first_nag(tool: str) -> None:
    _assert_advisory(hook.evaluate({"tool_name": tool, "tool_input": {"message": _WRITE_PROMPT}}))


def test_the_short_line_is_one_line_under_160_chars_naming_the_engine_door() -> None:
    assert len(_EXPECTED_CONTEXT) < 160
    assert "\n" not in _EXPECTED_CONTEXT
    assert "engine_ask.submit" in _EXPECTED_CONTEXT


@pytest.mark.parametrize(
    "tool_input",
    [
        {"subagent_type": "general-purpose", "prompt": "research how X works, read only"},
        {"subagent_type": "general-purpose", "prompt": "find where the hook is registered and summarize"},
        {"subagent_type": "general-purpose"},
        {"subagent_type": "some-unknown-role", "prompt": "look at the logs and report back"},
        {"subagent_type": "coordinator:executor", "prompt": "read only: list the callers of foo"},
        {},
    ],
)
def test_read_only_or_research_dispatch_injects_nothing(tool_input: dict) -> None:
    assert hook.evaluate({"tool_name": "Agent", "tool_input": tool_input}) == {}


@pytest.mark.parametrize(
    "tool_input",
    [
        {"subagent_type": "general-purpose", "prompt": "implement the fix in foo.py"},
        {"subagent_type": "coordinator:executor", "prompt": "implement the fix in foo.py"},
        {"subagent_type": "coordinator:executor"},
        {"subagent_type": "general-purpose", "prompt": "Edit bar.py to rename the flag"},
        {"subagent_type": "general-purpose", "prompt": "write code for the parser"},
    ],
)
def test_code_writing_dispatch_draws_the_one_short_line(tool_input: dict) -> None:
    _assert_advisory(hook.evaluate({"tool_name": "Agent", "tool_input": tool_input}))


@pytest.mark.parametrize("env", [{"COORDINATOR_AGENT_WORKER": "1"}, {"COORDINATOR_AGENT_ROLE": "worker"}])
def test_native_spawn_by_an_env_marked_worker_is_never_nagged(env: dict) -> None:
    payload = {"tool_name": "spawn_agent", "tool_input": {"message": _WRITE_PROMPT}, "env": env}
    assert hook.evaluate(payload) == {}


@pytest.mark.parametrize("prompt", ["Do not use agents here.", "never spawn an agent for this", "don't use subagents"])
def test_a_negated_pm_agent_phrase_does_not_suppress(tmp_path: Path, prompt: str) -> None:
    sid = "sess-pm-negated"
    _write_pm_turns(tmp_path, sid, [prompt])
    out = hook.evaluate(
        {"tool_name": "Agent", "session_id": sid, "cwd": str(tmp_path), "tool_input": _GP_WRITE},
        repo_root=tmp_path,
    )
    _assert_advisory(out)


def test_a_pm_turn_naming_native_agents_suppresses(tmp_path: Path) -> None:
    sid = "sess-pm-native"
    _write_pm_turns(tmp_path, sid, ["please use native agents for this"])
    out = hook.evaluate(
        {"tool_name": "spawn_agent", "session_id": sid, "cwd": str(tmp_path), "tool_input": {"message": _WRITE_PROMPT}},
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
                "tool_input": _GP_WRITE,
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
        {"tool_name": "Agent", "tool_input": _GP_WRITE},
        {"tool_name": "Agent", "tool_input": {"subagent_type": "coordinator:executor"}},
        {"tool_name": "Agent", "tool_input": {"prompt": _WRITE_PROMPT}},
        {"tool_name": "invoke_subagent", "tool_input": {"TypeName": "self", "prompt": _WRITE_PROMPT}},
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
    base = {"tool_name": "Agent", "tool_input": _GP_WRITE}
    assert hook.evaluate({**base, "agent_id": "worker-123"}) == {}
    _assert_advisory(hook.evaluate({**base, "agent_id": ""}))


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "Yes"])
def test_coordinator_agent_worker_env_suppresses(val: str) -> None:
    payload = {"tool_name": "Agent", "tool_input": _GP_WRITE}
    assert hook.evaluate(payload, env={"COORDINATOR_AGENT_WORKER": val}) == {}
    assert hook.evaluate({**payload, "env": {"COORDINATOR_AGENT_WORKER": val}}) == {}


def test_coordinator_agent_role_non_em_suppresses_and_does_not_leak_os_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "workflow-agent")
    payload = {"tool_name": "Agent", "tool_input": _GP_WRITE}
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
            "tool_input": _GP_WRITE,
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
            "tool_input": _GP_WRITE,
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
    out = hook.evaluate({"tool_name": "Agent", "tool_input": _GP_WRITE})
    assert out == {}


def test_evaluate_malformed_payload_fails_open() -> None:
    assert hook.evaluate(None) == {}  # type: ignore[arg-type]
    assert hook.evaluate("bad") == {}  # type: ignore[arg-type]
