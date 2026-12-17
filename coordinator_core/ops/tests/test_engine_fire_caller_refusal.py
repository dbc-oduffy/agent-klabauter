"""The three engine-run fire ops refuse a subagent or engine-child caller and never refuse the EM."""
from __future__ import annotations

import pytest

from coordinator_core import deny_registry
from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops import engine_ask_submit
from coordinator_core.session import core
from coordinator_core.session.caller_env import bind_caller_env
from coordinator_core.session.engine_fire_caller import engine_fire_refusal

TOKEN = "engine-fire-refused"
MARKERS = [
    {"COORDINATOR_AGENT_WORKER": "1"},
    {"COORDINATOR_AGENT_ROLE": "worker"},
    {"COORDINATOR_AGENT_ROLE": "reviewer"},
    {"COORDINATOR_PARENT_SESSION_ID": "parent-session"},
]


@pytest.mark.parametrize("env", MARKERS)
def test_engine_ask_submit_refuses_a_marked_caller(env) -> None:
    with core.warm_served_request(), bind_caller_env(env):
        reply = engine_ask_submit._engine_ask_submit({})
    assert reply["refused"] == "bad-request" and TOKEN in reply["reason"]


@pytest.mark.parametrize("env", MARKERS)
def test_dispatch_emit_refuses_a_marked_caller(env) -> None:
    with core.warm_served_request(), bind_caller_env(env):
        reply = emit_op._dispatch_emit({})
    assert TOKEN in reply["error"]


WORKFLOW_AGENT = {"COORDINATOR_AGENT_ROLE": "workflow-agent"}


def test_workflow_agent_dispatch_emit_is_bound_to_its_own_run() -> None:
    with core.warm_served_request(), bind_caller_env(WORKFLOW_AGENT):
        reply = emit_op._dispatch_emit({})
    assert TOKEN in reply["error"] and "[own-run delegation:" in reply["error"]
    assert "COORDINATOR_AGENT_ROLE=workflow-agent" not in reply["error"]


def test_workflow_agent_worker_marked_dispatch_emit_has_no_own_run_escape() -> None:
    with core.warm_served_request(), bind_caller_env({**WORKFLOW_AGENT, "COORDINATOR_AGENT_WORKER": "1"}):
        reply = emit_op._dispatch_emit({})
    assert TOKEN in reply["error"] and "COORDINATOR_AGENT_WORKER" in reply["error"]
    assert "[own-run delegation:" not in reply["error"]


def test_engine_ask_submit_still_refuses_a_workflow_agent() -> None:
    with core.warm_served_request(), bind_caller_env(WORKFLOW_AGENT):
        reply = engine_ask_submit._engine_ask_submit({})
    assert reply["refused"] == "bad-request" and TOKEN in reply["reason"]


def test_workflow_fire_still_refuses_a_workflow_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sid", "unknown", dict(WORKFLOW_AGENT)))
    with pytest.raises(authority.EngineFireRefused, match=TOKEN):
        authority.require_fire_authority("unused.mjs", None, cwd=None, native=False, backend="claude")


def test_marker_free_engine_ask_submit_is_not_refused() -> None:
    with core.warm_served_request(), bind_caller_env({}):
        reply = engine_ask_submit._engine_ask_submit({"bogus-key": 1})
    assert TOKEN not in str(reply)


def test_marker_free_dispatch_emit_is_not_refused() -> None:
    with core.warm_served_request(), bind_caller_env({"COORDINATOR_AGENT_ROLE": "em"}):
        reply = emit_op._dispatch_emit({"bogus-key": 1})
    assert TOKEN not in str(reply)


@pytest.mark.parametrize("env", MARKERS)
def test_workflow_fire_refuses_an_unknown_role_caller_with_a_marker(monkeypatch: pytest.MonkeyPatch, env) -> None:
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sid", "unknown", dict(env)))
    with pytest.raises(authority.EngineFireRefused, match=TOKEN):
        authority.require_fire_authority("unused.mjs", None, cwd=None, native=False, backend="claude")


def test_workflow_fire_admits_a_markerless_legacy_claude_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sid", "unknown", {}))
    caller = authority.require_fire_authority("unused.mjs", None, cwd=None, native=False, backend="claude")
    assert caller.role == "unknown"


def test_submission_em_refuses_a_marked_non_em_and_admits_the_em(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authority, "caller_principal",
                        lambda *a: authority.Principal("sid", "worker", {"COORDINATOR_AGENT_WORKER": "1"}))
    assert TOKEN in authority.require_submission_em("sid", ".")
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sid", "em", {}))
    assert authority.require_submission_em("sid", ".") is None


def test_engine_fire_refusal_site_is_registered_box_degrading() -> None:
    key = "coordinator_core.ops.workflow_fire.authority:EngineFireRefused"
    assert deny_registry.OP_REFUSAL_CLASS[key] == deny_registry.BOX_DEGRADING


@pytest.mark.parametrize("env", MARKERS)
@pytest.mark.parametrize("op", ["engine_ask.submit", "dispatch.emit", "workflow.fire"])
def test_predicate_refuses_marked_caller(op, env):
    assert TOKEN in engine_fire_refusal(op, env)


@pytest.mark.parametrize("op", ["engine_ask.submit", "dispatch.emit", "workflow.fire"])
def test_predicate_admits_marker_free_em(op):
    assert engine_fire_refusal(op, {}) is None


def test_predicate_refuses_payload_agent_id_and_ignores_other_ops():
    assert TOKEN in engine_fire_refusal("dispatch.emit", {}, {"agent_id": "a1"})
    assert engine_fire_refusal("plan.read", {"COORDINATOR_AGENT_WORKER": "1"}) is None


@pytest.mark.parametrize("env", MARKERS)
def test_engine_ask_submit_refuses_marked_caller(env, tmp_path):
    from coordinator_core.ops import engine_ask_submit as op

    with bind_caller_env(env):
        result = op._engine_ask_submit({}, tmp_path)
    assert result["refused"] == "bad-request" and TOKEN in result["reason"]


def test_engine_ask_submit_em_caller_is_not_refused(tmp_path):
    from coordinator_core.ops import engine_ask_submit as op

    with bind_caller_env({}):
        result = op._engine_ask_submit({}, tmp_path)
    assert TOKEN not in str(result)


@pytest.mark.parametrize("env", MARKERS)
def test_dispatch_emit_refuses_marked_caller(env, tmp_path):
    from coordinator_core.ops.dispatch_emit import op

    with bind_caller_env(env):
        result = op._dispatch_emit({}, tmp_path)
    assert TOKEN in result["error"]


def test_dispatch_emit_em_caller_is_not_refused(tmp_path):
    from coordinator_core.ops.dispatch_emit import op

    with bind_caller_env({}), pytest.raises(ValueError, match="requires param: plan_path") as raised:
        op._dispatch_emit({}, tmp_path)
    assert TOKEN not in str(raised.value)


def test_dispatch_emit_verified_own_run_chain_bypasses_the_refusal(tmp_path):
    from coordinator_core.ops.dispatch_emit import op

    env = {"COORDINATOR_PARENT_SESSION_ID": "parent-session"}
    with bind_caller_env(env), pytest.raises(ValueError, match="requires param: plan_path") as raised:
        op._dispatch_emit({}, tmp_path, _own_run_chain_verified=True)
    assert TOKEN not in str(raised.value)
