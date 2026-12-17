"""A submit whose hook emit outran its budget replies with the minted run's own workflow.fire route."""

import json

import pytest

from coordinator_core.hooks import _engine_ask_gates
from coordinator_core.ops import engine_ask_submit as submit
from coordinator_core.ops.dispatch_emit import minted_run
from coordinator_core.ops.workflow_fire import op as workflow

RUN = "ask-timeout-route"
OWN_SHA = "b" * 64
NOTICE_SHA = "a" * 64


@pytest.fixture
def invoke(tmp_path, monkeypatch):
    notice = tmp_path / "scratch" / "warp" / "minted-notice-0123456789ab.workflow.mjs"
    own = tmp_path / "scratch" / "warp" / f"{RUN}.start.workflow.mjs"
    state = {"script": str(notice), "started": []}
    params = {"ask": "build the thing", "ask_source": "pm", "session_id": "sess-1",
              "caller": "codex-em", "cwd": str(tmp_path), "fire": False}

    monkeypatch.setattr(submit, "_em_family", lambda _: None)
    monkeypatch.setattr(_engine_ask_gates, "submit_ask", lambda **kw: {
        "run_id": RUN, "script_path": state["script"], "sha256": NOTICE_SHA})
    monkeypatch.setattr(workflow, "_workflow_fire", lambda *a: pytest.fail("a notice route must not fire"))

    def start(root, run_id, **kwargs):
        state["started"].append((root, run_id, kwargs))
        if isinstance(state["reply"], Exception):
            raise state["reply"]
        return state["reply"]

    monkeypatch.setattr(minted_run, "_start", start)
    state["reply"] = {"ok": True, "run_id": RUN, "script_path": str(own), "fire_params": {
        "script_path": str(own), "expected": OWN_SHA, "executor": "headless", "backend": "codex",
        "args": {"repoRoot": str(tmp_path), "runToken": "tok"}, "run_id": RUN}}

    def call(**overrides):
        return submit._engine_ask_submit({**params, **overrides}, tmp_path), state

    return call


def test_a_notice_reply_is_rebuilt_on_the_runs_own_start_script(invoke, tmp_path):
    reply, state = invoke()
    own = str(tmp_path / "scratch" / "warp" / f"{RUN}.start.workflow.mjs")
    assert state["started"] == [(tmp_path, RUN, {"wait": False})]
    params = reply["fire_params"]
    assert (params["script_path"], params["expected"], params["args"]) == (
        own, OWN_SHA, {"repoRoot": str(tmp_path), "runToken": "tok"})
    assert "minted-notice" not in json.dumps(reply)
    assert reply["fire_state"] == "minted" and "workflow.fire" in reply["next_action"]
    assert "script_path" not in reply["next_action"] and OWN_SHA not in reply["next_action"]


@pytest.mark.parametrize("refusal", ["emit-pending: the run's emit is still writing", "no-script: no script on disk"])
def test_a_start_refusal_keeps_the_run_and_names_the_start_call(invoke, refusal):
    _, state = invoke()
    state["reply"] = {"ok": False, "run_id": RUN, "refusal": refusal}
    reply, _ = invoke()
    assert reply["run_id"] == RUN and "fire_params" not in reply and "script_path" not in reply
    assert refusal in reply["fire_error"] and f'dispatch.minted_run {{"run_id":"{RUN}","action":"start"}}' in reply["fire_error"]
    assert refusal not in reply["next_action"] and reply["fire_state"] == "indeterminate"
    assert reply["next_action"] == f'Start the run with dispatch.minted_run {{"run_id":"{RUN}","action":"start"}}.'


def _stdout(reply, tmp_path):
    from coordinator_core.invoke.__main__ import _project_refusal_stdout

    return _project_refusal_stdout(
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": reply}, indent=2), ["engine_ask.submit"], str(tmp_path))


START_CALL = f'dispatch.minted_run {{"run_id":"{RUN}","action":"start"}}'


def test_a_start_refusal_stdout_is_under_the_ceiling_and_names_the_start_route(invoke, tmp_path):
    _, state = invoke()
    state["reply"] = {"ok": False, "run_id": RUN, "refusal": "emit-pending: the run's emit is still writing"}
    reply, _ = invoke()
    out = _stdout(reply, tmp_path)
    assert len(out.encode("utf-8")) <= 400
    brief = json.loads(out)
    assert START_CALL in brief["next"] and brief["refused"] and brief["fact"]


def test_a_fire_refusal_after_the_start_route_stdout_is_under_the_ceiling(invoke, monkeypatch, tmp_path):
    monkeypatch.setattr(workflow, "_workflow_fire", lambda *a: {
        "refused": "no-script-hash", "reason": "script sha256 differs from the minted hash " * 4})
    reply, _ = invoke(fire=True)
    assert "fire_params" in reply and reply["fire_state"] == "refused"
    assert refusal_size(reply) > 400
    out = _stdout(reply, tmp_path)
    assert len(out.encode("utf-8")) <= 400
    brief = json.loads(out)
    assert START_CALL in brief["next"] and brief["refused"] == "no-script-hash"


def test_a_fire_false_route_reply_names_the_route_once_without_repeating_fire_params(invoke):
    reply, _ = invoke()
    action = reply["next_action"]
    assert action.count("workflow.fire") == 1 and len(action) < 150
    for repeated in (reply["fire_params"]["script_path"], OWN_SHA, "runToken"):
        assert repeated not in action


def refusal_size(reply):
    return len(json.dumps(reply, indent=2).encode("utf-8"))


def test_a_raising_start_keeps_the_run_handle(invoke):
    reply, state = invoke()
    state["reply"] = OSError("script unreadable")
    reply, _ = invoke()
    assert reply["run_id"] == RUN and "fire_params" not in reply and "script unreadable" in reply["fire_error"]


def test_a_normal_script_is_not_restarted(invoke, tmp_path):
    reply, state = invoke()
    state["started"].clear()
    state["script"] = str(tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs")
    reply, _ = invoke()
    assert not state["started"]
    assert reply["fire_params"]["script_path"] == state["script"] and reply["fire_params"]["expected"] == NOTICE_SHA
