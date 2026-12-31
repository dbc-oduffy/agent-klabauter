"""The ask gate verdict spawns no agent; the gate-held-wait leg that remains is typed with a shell-pinned, model-pinned agent type."""

from __future__ import annotations

import re

import pytest

from coordinator_core.codex_runner.workflow import _INVOKE_ONLY_AGENT_TYPES
from coordinator_core.ops.dispatch_emit import ask_compose, ask_gate, emit
from coordinator_core.ops.dispatch_emit import leg_register as lr
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_launcher_child_resume import _script
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import _BLITZ_FN

pytestmark = pytest.mark.complete


@pytest.fixture(autouse=True)
def _unhoisted_script_over_the_runner_cap_is_not_the_subject(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite composes unhoisted scripts, which exceed the runner cap the hoisted production script fits."""
    from coordinator_core.ops.dispatch_emit import emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)

_GATE_CALL = re.compile(r"label: 'gate-held-wait', phase: '[^']*', agentType: '([^']*)', model: '([^']*)'")


def _gate_legs(script: str):
    return [leg for leg in lr.emitted_legs(script) if leg.label == "gate"]


_LEAN_SHELL = "coordinator:lean-shell"
_EXECUTOR = "coordinator:executor"
_FALLBACK = ask_compose._GATE_FALLBACK_AGENT_TYPE
_SESSION = "11111111-2222-3333-4444-555555555555"


def _loaded(monkeypatch: pytest.MonkeyPatch, loaded) -> None:
    from coordinator_core import agent_types

    monkeypatch.setattr(agent_types, "loaded_agent_types", lambda *_a, **_k: loaded)


@pytest.mark.parametrize("launcher_child", [True, False])
@pytest.mark.parametrize("raw", [True, False])
@pytest.mark.parametrize(
    "loaded,expected",
    [(None, _LEAN_SHELL), (frozenset({_LEAN_SHELL, _EXECUTOR}), _LEAN_SHELL), (frozenset({_EXECUTOR}), _FALLBACK)],
)
def test_no_gate_leg_is_emitted_and_the_gate_wait_leg_emits_the_resolved_gate_type(monkeypatch: pytest.MonkeyPatch, launcher_child, raw, loaded, expected) -> None:
    _loaded(monkeypatch, loaded)
    script = _script_with_session(monkeypatch, launcher_child=launcher_child, raw=raw, session_id=_SESSION if loaded else None)
    assert "label: 'gate'" not in script and not _gate_legs(script)
    calls = _GATE_CALL.findall(script)
    assert len(calls) == script.count("label: 'gate-held-wait'") >= 1
    for agent_type, model in calls:
        assert agent_type == expected != "general-purpose"
        assert model == emit._AGENT_MODELS[agent_type]


def _script_with_session(monkeypatch: pytest.MonkeyPatch, *, launcher_child: bool, raw: bool, session_id) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "s")
    return compose_ask_script(
        repo_root="REPO", prompt="do the thing" if raw else None, sizing_rel=None if raw else "state/sizings/x.yaml",
        run_id="run-1", session_id=session_id, wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub", script_path="scratch/warp/x.mjs", in_run_commit=True,
        launcher_child=launcher_child, **REVIEW_KW,
    )


def test_the_gate_type_is_the_model_pinned_lean_shell_never_op_runner_test_runner_or_unpinned() -> None:
    gate = ask_compose._GATE_AGENT_TYPE
    assert gate == _LEAN_SHELL
    assert gate not in (emit._TEST_AGENT_TYPE, "general-purpose", _FALLBACK, "coordinator:op-relay")
    assert emit._AGENT_MODELS[gate] == "haiku" == ask_compose._MECHANICAL_MODEL
    assert gate not in _INVOKE_ONLY_AGENT_TYPES


def test_the_gate_is_lean_shell_unless_the_session_proves_a_loaded_set_lacking_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lean = (_LEAN_SHELL, "haiku")
    fallback = (_FALLBACK, emit._AGENT_MODELS[_FALLBACK])
    _loaded(monkeypatch, None)
    assert ask_compose.gate_agent_for_session(None) == lean
    assert ask_compose.gate_agent_for_session(_SESSION) == lean
    _loaded(monkeypatch, frozenset({_LEAN_SHELL, _EXECUTOR}))
    assert ask_compose.gate_agent_for_session(_SESSION) == lean
    assert ask_compose.gate_agent_for_session(None) == lean
    _loaded(monkeypatch, frozenset({_EXECUTOR}))
    assert ask_compose.gate_agent_for_session(_SESSION) == fallback
    assert ask_compose.gate_agent_for_session(None) == lean
    assert fallback[0] != _EXECUTOR


@pytest.mark.parametrize("arm", ["xs", "s", "m_plus"])
def test_no_emitted_agent_prompt_relays_the_gate_op(monkeypatch: pytest.MonkeyPatch, arm) -> None:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    script = ask_compose_script_presized()
    assert not _gate_legs(script)
    for leg in lr.emitted_legs(script):
        assert ask_compose.OP_ASK_GATE not in (leg.prompt or ""), leg.label
    assert "_gateReplyOk({" in script
    declared = {f.name for f in ask_gate._PARAMS}
    assert {"stage_act", "gated", "chain_emit", "target_root", "stop_after"} <= declared


def test_the_rulings_alias_stays_off_the_gate_type() -> None:
    assert ask_compose._RULINGS_AGENT_TYPE == ask_compose._PLAN_AUTHOR_AGENT_TYPE != ask_compose._GATE_AGENT_TYPE


def ask_compose_script_presized() -> str:
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", **REVIEW_KW,
    )


def _closing(repo, params: dict, out: dict) -> dict:
    (repo / ".git").mkdir(exist_ok=True)
    _put(repo, tshirt="XS", route="dispatch")
    return ask_gate._close_gate_leg({"sizing_path": REL, **params}, out, repo / ".git")


def test_the_gate_reply_carries_the_sizings_tshirt_and_route_read_in_process(repo) -> None:
    out = _closing(repo, {}, {"arm": "xs", "halt": None})
    assert out["tshirt"] == "XS" and out["route"] == "dispatch"
    assert "stage_reply" not in out and "chain_emit" not in out


def test_the_stage_act_stages_an_xs_arm_in_process_and_only_then(
    repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import ask_stage

    calls: list = []
    monkeypatch.setattr(ask_stage, "_handler", lambda p, r=None: calls.append(p) or {"manifest_handle": {"path": "m"}})
    act = {"stage_act": True, "cross_repo_approved": True, "session_id": "s1", "gated": [{"id": "G"}]}
    out = _closing(repo, {"run_id": "r1", "writes": ["a.py"], **act}, {"arm": "xs", "halt": None})
    assert out["stage_reply"] == {"manifest_handle": {"path": "m"}}
    assert calls == [{
        "cross_repo_approved": True, "session_id": "s1", "run_id": "r1", "writes": ["a.py"],
        "sizing_path": REL, "gated": [{"id": "G"}],
    }]
    calls.clear()
    out = _closing(repo, {"run_id": "r1", **act}, {"arm": "xs", "halt": None, "resume_plan": "p.md", "resume_rows": ["A2"]})
    assert calls == [{
        "cross_repo_approved": True, "session_id": "s1", "run_id": "r1", "plan_path": "p.md",
        "commit_sizing_path": REL, "only_rows": ["A2"],
    }]
    calls.clear()
    for refused in (
        {"arm": "xs", "halt": {"kind": "refusal", "reason": "x"}},
        {"arm": "s", "halt": None},
        {"arm": "m_plus", "halt": None},
        {"arm": "s", "halt": None, "resume_plan": "p.md", "manifest_handle": {"path": "h"}},
    ):
        out = _closing(repo, {"run_id": "r1", **act}, refused)
        assert not calls and out.get("stage_reply") in (None, {"manifest_handle": {"path": "h"}})
    out = _closing(repo, {"run_id": "r1", **act}, {"arm": "s", "halt": None, "manifest": {"error": "boom"}})
    assert out["stage_reply"] == {"error": "boom"} and not calls
    out = _closing(repo, {"run_id": "r1", "cross_repo_approved": True}, {"arm": "xs", "halt": None})
    assert not calls and "stage_reply" not in out


def test_the_chain_emit_runs_in_process_on_an_m_plus_or_roadmap_arm_with_a_null_halt(
    repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import op

    calls: list = []
    monkeypatch.setattr(op, "_dispatch_emit", lambda p, r=None, **_kw: calls.append(p) or {"path": "x.mjs", "run_id": "c1", "extra": 1})
    chain = {"chain_emit": True, "target_root": "/r", "run_id": "r1", "session_id": "s1", "stop_after": "plan"}
    for arm in ("m_plus", "roadmap"):
        out = _closing(repo, chain, {"arm": arm, "halt": None})
        assert out["chain_emit"] == {"path": "x.mjs", "run_id": "c1"}
    assert [(c["ask"], c["sizing_path"], c["target_root"], c["chain_parent"], c["session_id"], c["stop_after"])
            for c in calls] == [(True, REL, "/r", "r1", "s1", "plan")] * 2
    assert all(LAUNCHER_CHILD_EMIT_PARAM in c and "cross_repo_approved" not in c for c in calls)
    calls.clear()
    for refused in ({"arm": "xs", "halt": None}, {"arm": "s", "halt": None}, {"arm": "m_plus", "halt": {"kind": "room"}}):
        assert "chain_emit" not in _closing(repo, chain, refused)
    assert "chain_emit" not in _closing(repo, {}, {"arm": "m_plus", "halt": None})
    assert not calls
    monkeypatch.setattr(op, "_dispatch_emit", lambda p, r=None, **_kw: {"error": "bad"})
    assert _closing(repo, chain, {"arm": "m_plus", "halt": None})["chain_emit"] == {
        "error": "bad [own-run delegation: chain emit caller is not a workflow agent with a parent session]"
    }

    def boom(p, r=None, **_kw):
        raise RuntimeError("down")

    monkeypatch.setattr(op, "_dispatch_emit", boom)
    assert _closing(repo, chain, {"arm": "m_plus", "halt": None})["chain_emit"] == {
        "error": "RuntimeError: down [own-run delegation: chain emit caller is not a workflow agent with a parent session]"
    }


@pytest.mark.parametrize("launcher_child", [True, False])
def test_a_merge_shaped_ask_routes_no_gate_leg_to_the_test_runner(
    monkeypatch: pytest.MonkeyPatch, launcher_child
) -> None:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "s")
    # The gate type is one module constant, not a per-repo route: the composition takes no repo-dependent type input.
    script = compose_ask_script(
        repo_root="REPO", prompt="merge branch mini into machine-a: git consolidation, no code rows",
        sizing_rel=None, run_id="run-1", session_id=None, wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub", script_path="scratch/warp/x.mjs", in_run_commit=True,
        launcher_child=launcher_child, **REVIEW_KW,
    )
    assert not _gate_legs(script)
    calls = _GATE_CALL.findall(script)
    assert calls and len(calls) == script.count("label: 'gate-held-wait'")
    for agent_type, model in calls:
        assert agent_type != emit._TEST_AGENT_TYPE
        assert agent_type in (_LEAN_SHELL, _FALLBACK)
        assert agent_type not in _INVOKE_ONLY_AGENT_TYPES
        assert model == emit._AGENT_MODELS[agent_type]


@pytest.mark.parametrize(
    "loaded,expected",
    [(None, _LEAN_SHELL), (frozenset({_LEAN_SHELL, _EXECUTOR}), _LEAN_SHELL), (frozenset({_EXECUTOR}), _FALLBACK)],
)
def test_the_roadmap_script_emits_no_gate_leg_whatever_the_loaded_types(monkeypatch: pytest.MonkeyPatch, tmp_path, loaded, expected) -> None:
    from coordinator_core.ops.dispatch_emit.tests import test_ask_roadmap as roadmap

    _loaded(monkeypatch, loaded)
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", _SESSION)
    roadmap._put(tmp_path)
    script = roadmap._compose(tmp_path, session_id=_SESSION if loaded else None)
    gate_line = script[script.index("  const _gate = "):].split("\n", 1)[0]
    assert "agent(" not in gate_line and not _gate_legs(script)
    assert ask_compose._lit(expected) not in gate_line and "coordinator:op-relay" not in gate_line
