import pytest

from coordinator_core.session.engine_fire_caller import FIRE_OPS, engine_fire_refusal, workflow_agent_emit_exempt


def test_fire_ops_pinned():
    assert FIRE_OPS == {"engine_ask.submit", "dispatch.emit", "workflow.fire"}


@pytest.mark.parametrize("op", sorted(FIRE_OPS))
@pytest.mark.parametrize("env,needle", [
    ({"COORDINATOR_AGENT_WORKER": "1"}, "COORDINATOR_AGENT_WORKER"),
    ({"COORDINATOR_AGENT_ROLE": "worker"}, "COORDINATOR_AGENT_ROLE=worker"),
    ({"COORDINATOR_AGENT_ROLE": "reviewer"}, "COORDINATOR_AGENT_ROLE=reviewer"),
    ({"COORDINATOR_PARENT_SESSION_ID": "abc"}, "COORDINATOR_PARENT_SESSION_ID"),
])
def test_refused_for_env_markers(op, env, needle):
    msg = engine_fire_refusal(op, env)
    assert msg.startswith("engine-fire-refused:") and needle in msg


WORKFLOW_AGENT = {"COORDINATOR_AGENT_ROLE": "workflow-agent"}


def test_dispatch_emit_from_a_workflow_agent_is_not_refused():
    assert engine_fire_refusal("dispatch.emit", WORKFLOW_AGENT) is None
    assert engine_fire_refusal("dispatch.emit", WORKFLOW_AGENT, {"session_id": "s"}) is None


@pytest.mark.parametrize("op", ["engine_ask.submit", "workflow.fire"])
def test_other_fire_ops_stay_refused_for_a_workflow_agent(op):
    msg = engine_fire_refusal(op, WORKFLOW_AGENT)
    assert msg.startswith("engine-fire-refused:") and "COORDINATOR_AGENT_ROLE=workflow-agent" in msg


def test_workflow_agent_dispatch_emit_stays_refused_for_a_worker_flag():
    env = {**WORKFLOW_AGENT, "COORDINATOR_AGENT_WORKER": "1"}
    msg = engine_fire_refusal("dispatch.emit", env, {"agent_id": "a1"})
    assert msg.startswith("engine-fire-refused:") and "COORDINATOR_AGENT_WORKER" in msg


def test_workflow_agent_dispatch_emit_with_payload_agent_id_is_left_to_the_own_run_chain_check():
    assert engine_fire_refusal("dispatch.emit", WORKFLOW_AGENT, {"agent_id": "a1"}) is None
    assert workflow_agent_emit_exempt("dispatch.emit", WORKFLOW_AGENT, {"agent_id": "a1"}) is True


@pytest.mark.parametrize("op", ["engine_ask.submit", "workflow.fire"])
def test_payload_agent_id_does_not_exempt_other_fire_ops(op):
    msg = engine_fire_refusal(op, WORKFLOW_AGENT, {"agent_id": "a1"})
    assert msg.startswith("engine-fire-refused:") and "COORDINATOR_AGENT_ROLE=workflow-agent" in msg


def test_refused_for_payload_agent_id():
    msg = engine_fire_refusal("dispatch.emit", {}, {"agent_id": "a1"})
    assert msg.startswith("engine-fire-refused:") and "agent_id" in msg


@pytest.mark.parametrize("env,payload", [
    ({}, None),
    ({}, {}),
    ({"COORDINATOR_AGENT_ROLE": "em"}, {"session_id": "s"}),
    (None, None),
])
def test_allowed_for_em(env, payload):
    for op in FIRE_OPS:
        assert engine_fire_refusal(op, env, payload) is None


def test_non_fire_op_not_refused():
    assert engine_fire_refusal("workflow.status", {"COORDINATOR_AGENT_WORKER": "1"}) is None
