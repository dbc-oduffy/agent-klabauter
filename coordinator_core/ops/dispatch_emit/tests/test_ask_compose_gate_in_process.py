"""The gate verdict reaches the emitted script as an engine-computed literal; no gate agent relays it."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_gate
from coordinator_core.ops.dispatch_emit import leg_register as lr
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.warp_fire import fire_command
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import _BLITZ_FN
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401

pytestmark = pytest.mark.complete

_NO_ENGINE_HALT = "no gate verdict: this script has no engine op bound"


def _compose(repo, **over) -> str:
    kw = dict(
        repo_root=repo.as_posix(), prompt=None, sizing_rel=REL, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", **REVIEW_KW,
    )
    kw.update(over)
    return compose_ask_script(**kw)


def _literal(script: str) -> dict:
    """The object literal inside the first `_gateReplyOk({...})` call."""
    start = script.index("_gateReplyOk({", script.index("function _gateReplyOk")) + len("_gateReplyOk(")
    depth = 0
    for i in range(start, len(script)):
        depth += {"{": 1, "}": -1}.get(script[i], 0)
        if depth == 0:
            return json.loads(script[start : i + 1])
    raise AssertionError("unbalanced gate literal")


def _spawns_no_gate_agent(script: str) -> None:
    assert "label: 'gate'" not in script
    for leg in lr.emitted_legs(script):
        assert leg.label != "gate"
        assert ask_compose.OP_ASK_GATE not in (leg.prompt or ""), leg.label


def test_an_existing_sizing_embeds_the_engine_verdict_and_spawns_no_gate_agent(repo, monkeypatch):
    (repo / ".git").mkdir(exist_ok=True)
    _put(repo, tshirt="S", accepted=ACCEPTED)
    expected = ask_gate.gate(repo, REL, run_id="run-1").to_json()
    script = _compose(repo)
    _spawns_no_gate_agent(script)
    literal = _literal(script)
    assert literal["arm"] == expected["arm"] == "s"
    assert literal["halt"] is None and literal["tshirt"] == "S"


def test_the_handler_runs_in_process_once_at_compose_time_with_the_run_binding(repo, monkeypatch):
    _put(repo, tshirt="S", accepted=ACCEPTED)
    seen: list[dict] = []

    def handler(params, repo_root=None):
        seen.append(params)
        return {"arm": "s", "halt": None, "run_id": params["run_id"], "sizing_path": params["sizing_path"]}

    monkeypatch.setattr(ask_gate, "_handler", handler)
    script = _compose(repo, writes=["a.py"], em_size="S", family="claude")
    assert len(seen) == 1
    assert seen[0]["sizing_path"] == REL and seen[0]["run_id"] == "run-1" and seen[0]["writes"] == ["a.py"]
    assert seen[0]["em_size"] == "S" and seen[0]["family"] == "claude"
    assert "stage_act" not in seen[0] and "chain_emit" not in seen[0]
    assert _literal(script)["arm"] == "s"


def test_an_injected_verdict_is_embedded_and_the_handler_is_not_run(repo, monkeypatch):
    _put(repo, tshirt="S", accepted=ACCEPTED)

    def handler(*_a, **_k):
        raise AssertionError("the handler ran")

    monkeypatch.setattr(ask_gate, "_handler", handler)
    refused = {"arm": None, "halt": {"kind": "refusal", "reason": "the sizing is not accepted"}}
    assert _literal(_compose(repo, gate_reply=refused)) == refused


def test_a_held_or_failed_handler_becomes_a_refusal_halt_never_a_throw(repo, monkeypatch):
    params = {"sizing_path": REL, "run_id": "run-1", "writes": []}
    monkeypatch.setattr(ask_gate, "_handler", lambda p, repo_root=None: {"held": "peer-merge-open", "held_by": "run-9"})
    held = ask_compose.compose_time_gate_reply(repo.as_posix(), params, sizing_rel=REL)
    assert held["arm"] is None and held["halt"]["kind"] == "refusal"
    assert "run-9" in held["halt"]["reason"] and REL in held["halt"]["reason"]

    def boom(p, repo_root=None):
        raise RuntimeError("store down")

    monkeypatch.setattr(ask_gate, "_handler", boom)
    failed = ask_compose.compose_time_gate_reply(repo.as_posix(), params, sizing_rel=REL)
    assert failed["halt"]["kind"] == "refusal" and "store down" in failed["halt"]["reason"]
    monkeypatch.setattr(ask_gate, "_handler", lambda p, repo_root=None: {"error": "bad params"})
    errored = ask_compose.compose_time_gate_reply(repo.as_posix(), params, sizing_rel=REL)
    assert errored["halt"]["kind"] == "refusal" and "bad params" in errored["halt"]["reason"]


def test_an_xs_sizing_owing_its_footprint_embeds_the_no_engine_halt_not_a_guess(repo, monkeypatch):
    _put(repo, tshirt="XS", route="dispatch", accepted=ACCEPTED)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    called: list = []
    monkeypatch.setattr(ask_gate, "_handler", lambda *a, **k: called.append(a) or {"arm": "xs", "halt": None})
    script = _compose(repo, xs_minimal=False)
    assert not called
    halt = _literal(script)["halt"]
    assert halt["kind"] == "refusal" and _NO_ENGINE_HALT in halt["reason"]
    assert "resume: " in halt["reason"] and fire_command(REL) in halt["reason"]
    assert "_xsNoLeg('footprint')" in script
    _spawns_no_gate_agent(script)


def test_a_raw_ask_with_no_arm_halts_a_refusal_naming_the_refire_instead_of_spawning_a_gate_agent():
    script = compose_ask_script(
        repo_root="REPO", prompt="do the thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", **REVIEW_KW,
    )
    region = script[script.index("// no-arm-recovery:begin") : script.index("// no-arm-recovery:end")]
    assert "agent(" not in region and "label: 'gate'" not in region
    assert "_gateReplyOk(" in region and _NO_ENGINE_HALT in region
    _spawns_no_gate_agent(script)


def _node_gate_reply_ok(reply, run_id="run-1"):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    start = ask_compose._HOST_GATE_JS.index("function _gateReplyOk")
    body = ask_compose._HOST_GATE_JS[start:]
    program = f"const _runId = {json.dumps(run_id)};\n{body}\nprocess.stdout.write(JSON.stringify(_gateReplyOk({json.dumps(reply)})));"
    done = subprocess.run(
        [node, "-e", program], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    "reply,arm,halt_kind",
    [
        ({"arm": "s", "halt": None, "run_id": "run-1"}, "s", None),
        ({"arm": None, "halt": {"kind": "refusal", "reason": "x"}}, None, "refusal"),
        ({"arm": "s", "halt": None, "run_id": "run-2"}, None, "gate-reply-invalid"),
        ({"arm": None, "halt": None, "run_id": "run-1"}, None, "gate-reply-invalid"),
        ({"arm": "s", "halt": None}, None, "gate-reply-invalid"),
    ],
)
def test_the_literal_passes_the_same_validation_as_the_host_reply(reply, arm, halt_kind):
    got = _node_gate_reply_ok(reply)
    assert got["arm"] == arm and (got["halt"] or {}).get("kind") == halt_kind
