"""Submit receipts expose one action matching the actual launch state."""

import json
import re

import pytest

from coordinator_core.hooks import _engine_ask_gates
from coordinator_core.ops import engine_ask_submit as submit
from coordinator_core.ops.workflow_fire import authority
from coordinator_core.ops.workflow_fire import op as workflow
from coordinator_core.warm.sandboxed_spawn import SpawnIndeterminate


RUN = "run-abc123"
FIRE = "f" * 32


@pytest.fixture
def invoke(tmp_path, monkeypatch):
    params = {"ask": "build the thing", "ask_source": "pm", "session_id": "sess-1",
              "caller": "codex-em", "cwd": str(tmp_path)}
    calls = []

    def mint(**kwargs):
        calls.append(kwargs)
        return {"run_id": RUN, "script_path": str(tmp_path / "run.mjs"), "sha256": "a" * 64}

    monkeypatch.setattr(authority, "caller_principal",
                        lambda *_: authority.Principal("sess-1", "em", {"COORDINATOR_AGENT_VENDOR": "codex"}))
    monkeypatch.setattr(submit, "_interactive_em_family", lambda *a: ("sess-1", "codex"))
    monkeypatch.setattr(_engine_ask_gates, "submit_ask", mint)

    def call(fire_result=None, **overrides):
        def fire_once(*args):
            if isinstance(fire_result, Exception):
                raise fire_result
            return fire_result

        monkeypatch.setattr(workflow, "_workflow_fire", fire_once)
        result = submit._engine_ask_submit({**params, **overrides}, tmp_path)
        assert len(calls) == 1
        return result

    return call


def _has_fire_instruction(receipt):
    return bool(re.search(r"workflow\.fire\b", receipt["next_action"] + receipt["advice"]))


@pytest.mark.parametrize("state", ["pending", "running"])
def test_started_waits_for_completion_wake(invoke, state):
    reply = invoke({"fire_id": FIRE, "state": state, "run_id": RUN})
    assert (reply["run_id"], reply["fire_id"], reply["fire_state"]) == (RUN, FIRE, "running")
    assert reply["next_action"] == f"Wait for the completion wake for run {RUN}, fire {FIRE}."
    assert not _has_fire_instruction(reply)
    assert not re.search(r"\b(sizing|skill)\b", reply["next_action"] + reply["advice"], re.I)


def test_active_fire_waits_for_completion_wake():
    reply = {"run_id": RUN, "active_fire_id": FIRE}
    submit._guidance(reply)
    assert reply["fire_state"] == "running" and reply["fire_id"] == FIRE
    assert "completion wake" in reply["next_action"] and not _has_fire_instruction(reply)


def test_explicit_mint_has_one_exact_fire_call(invoke):
    reply = invoke(fire=False)
    assert reply["fire_state"] == "minted" and reply["fire_id"] is None
    action, rest = reply["next_action"].split("workflow.fire ", 1)
    assert "once" in action and "fire_params" in rest and reply["fire_params"]["script_path"] not in rest
    assert "workflow.fire" not in reply["advice"]


def test_exited_fire_names_the_exact_outcome_lookup(invoke):
    reply = invoke({"fire_id": FIRE, "state": "exited"})
    assert reply["fire_state"] == "exited"
    query = reply["next_action"].split("workflow.fire_status ", 1)[1]
    assert json.loads(query) == {"fire_id": FIRE}
    assert not _has_fire_instruction(reply)


def test_native_uses_the_returned_native_call():
    reply = {"run_id": RUN, "native": True, "native_call": {"workflow": "ask"}}
    submit._guidance(reply)
    assert reply["fire_state"] == "native" and "native_call" in reply["next_action"]
    assert not _has_fire_instruction(reply)


def test_fire_refusal_surfaces_its_remedy_without_another_launch(invoke):
    reply = invoke({"refused": "not-em", "reason": "Use a verified EM session"})
    assert reply["fire_state"] == "refused"
    assert "Use a verified EM session" in reply["next_action"]
    assert not _has_fire_instruction(reply)


@pytest.mark.parametrize("response,state,remedy", [
    ({"refused": "gate-refused", "reason": "Set a verified caller"}, "refused", "Set a verified caller"),
    ({"queued": True, "spool_id": "sp1", "blockers": [{"run_id": "previous"}]}, "blocked", "previous"),
])
def test_unminted_reply_names_the_gate_or_blocker(response, state, remedy):
    submit._guidance(response)
    assert response["fire_state"] == state and response["fire_id"] is None
    assert remedy in response["next_action"] and not _has_fire_instruction(response)


def test_indeterminate_reply_uses_the_supported_warm_status_key(invoke):
    error = {"data": {"dispatch_key": "req-1", "engine_pid": 37, "engine_boot_ns": 123}}
    reply = invoke(SpawnIndeterminate(RUN, error))
    assert reply["fire_state"] == "indeterminate"
    query = reply["next_action"].split("warm.request_status ", 1)[1]
    assert json.loads(query) == {"key": "req-1", "expect_engine": {"pid": 37, "boot_ns": 123}}
    assert not _has_fire_instruction(reply)


@pytest.mark.parametrize("result", [None, RuntimeError("lost reply")])
def test_missing_receipt_reconciles_the_run_instead_of_inventing_a_fire_id(invoke, result):
    reply = invoke(result)
    assert reply["fire_state"] == "indeterminate" and reply["fire_id"] is None
    assert f"fire records for run {RUN}" in reply["next_action"]
    assert "workflow.fire_status" not in reply["next_action"] and not _has_fire_instruction(reply)


def test_mismatched_receipt_reconciles_its_handle_even_if_running(invoke):
    reply = invoke({"fire_id": FIRE, "state": "running", "run_id": "a-different-run"})
    assert reply["fire_state"] == "indeterminate" and reply["fire_id"] == FIRE
    assert "workflow.fire_status" in reply["next_action"] and not _has_fire_instruction(reply)


def test_registry_active_fire_waits_and_names_no_fire_call(invoke, monkeypatch):
    monkeypatch.setattr(submit, "_active_fire_for", lambda reply, cwd: FIRE)
    reply = invoke({"fire_id": "g" * 32, "state": "running", "run_id": RUN})
    assert reply["fire_state"] == "running" and reply["active_fire_id"] == FIRE
    assert "completion wake" in reply["next_action"] and not _has_fire_instruction(reply)


@pytest.mark.parametrize("fired,extra", [
    ({"fire_id": FIRE, "state": "running"}, {}),
    ({"fire_id": FIRE, "state": "running"}, {"executor": "headless"}),
    ({"refused": "x", "reason": "y"}, {}),
    (None, {"fire": False}),
])
def test_no_receipt_both_reports_running_and_advises_firing(invoke, fired, extra):
    reply = invoke(fired, **extra)
    running = reply["fire_state"] == "running" or (isinstance(reply.get("fire"), dict) and reply["fire"].get("state") == "running")
    assert not (running and _has_fire_instruction(reply))

