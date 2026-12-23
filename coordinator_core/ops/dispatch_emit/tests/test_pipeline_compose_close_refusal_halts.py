"""The emitted chain script returns halted_by naming the research-close leg when the nested close refused, never clean."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core import warp_live, workflow_watch
from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, returned_halt
from coordinator_core.ops.dispatch_emit.fan_launcher import DEFERRED_EMIT_KEY, LaunchChild, write_launcher
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY
from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script
from coordinator_core.ops.dispatch_emit.rag_use import HALT_PROJECT_RAG_UNUSED
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_brief_and_halt import (
    GATE_SCHEMA,
    _segment,
    _stage,
)

CLOSE = {"op": "research.close", "params": {"run_id": "r1"}}
RAG_HALT = {
    "committed": False,
    "halted_by": {"halted": HALT_PROJECT_RAG_UNUSED},
    "next_action": {"op": "engine-ask refire", "fire": "f"},
}


def _run(
    script: str, close_reply: str | None, exit_code: int = 0, close_throws: bool = False, *, gate_ok: bool = True
) -> dict:
    """Execute the emitted script under node; the close relay agent call answers `close_reply` or throws."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    body = script.replace("export const meta", "const meta", 1)
    close_result = None if close_reply is None else {"exit_code": exit_code, "reply": close_reply}
    js = (
        "const phase = () => {};\n"
        "const agent = async (prompt, opts) => {\n"
        "  if (opts && opts.label === 'research-close') {\n"
        f"    if ({json.dumps(close_throws)}) throw new Error('relay died');\n"
        f"    return {json.dumps(close_result)};\n"
        "  }\n"
        f"  if (opts?.schema?.properties?.ok) return {{ ok: {json.dumps(gate_ok)}, remedy: [] }};\n"
        "  return 'stage output';\n"
        "};\n"
        f"const main = async () => {{\n{body}\n}};\n"
        "console.log(JSON.stringify(await main()));\n"
    )
    out = subprocess.run(
        [node, "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _unscoped(tmp_path: Path) -> str:
    return compose_chain_script(
        [_segment(tmp_path, "main", [_stage("work")])], run_id="r1", agent_type_host=None, next_action=CLOSE
    )


def _scoped(tmp_path: Path) -> str:
    return compose_chain_script(
        [_segment(tmp_path, "pre", [_stage("gate", halts_unless="ok", schema=GATE_SCHEMA)]),
         _segment(tmp_path, "main", [_stage("work")])],
        run_id="r1", agent_type_host=None, next_action=CLOSE,
    )


REFUSED = json.dumps({"committed": False, "refused": "dirty tree"})


@pytest.mark.parametrize("exit_code", [0, 1])
def test_a_refused_close_halts_naming_the_research_close_leg(tmp_path: Path, exit_code: int) -> None:
    for script in (_unscoped(tmp_path), _scoped(tmp_path)):
        ret = _run(script, REFUSED, exit_code=exit_code)
        assert ret["halted_by"] == {
            "leg": "research-close",
            "halted": "close_refused",
            "exit_code": exit_code,
            "committed": False,
            "reply": REFUSED,
        }
        assert ret["next_action"] == CLOSE


def test_a_non_zero_exit_close_halts_even_when_it_reports_committed(tmp_path: Path) -> None:
    reply = json.dumps({"committed": True, "exit_code": 0})
    ret = _run(_unscoped(tmp_path), reply, exit_code=2)
    hb = ret["halted_by"]
    assert hb["leg"] == "research-close" and hb["exit_code"] == 2 and hb["committed"] is True
    assert hb["reply"] == reply and "next_action" not in ret


def test_a_non_zero_exit_in_the_parsed_close_also_halts(tmp_path: Path) -> None:
    reply = json.dumps({"committed": True, "exit_code": 2})
    hb = _run(_unscoped(tmp_path), reply)["halted_by"]
    assert hb["leg"] == "research-close" and hb["exit_code"] == 2 and hb["committed"] is True


def test_a_non_zero_exit_in_a_wrapped_close_is_not_lost_to_the_inner_result(tmp_path: Path) -> None:
    reply = json.dumps({"exit_code": 2, "result": {"committed": True, "exit_code": 0}})
    for script in (_unscoped(tmp_path), _scoped(tmp_path)):
        hb = _run(script, reply)["halted_by"]
        assert hb["leg"] == "research-close" and hb["exit_code"] == 2 and hb["committed"] is True
        assert hb["reply"] == reply


def test_an_unparseable_close_reply_halts_with_the_raw_exit_code(tmp_path: Path) -> None:
    hb = _run(_unscoped(tmp_path), "refused: boom", exit_code=1)["halted_by"]
    assert hb["leg"] == "research-close"
    assert hb["exit_code"] == 1 and hb["committed"] is False and hb["reply"] == "refused: boom"


@pytest.mark.parametrize("reply", ['refused: {"committed": true, invalid}', 'refused: "committed": true'])
def test_a_commit_token_in_a_refusal_does_not_make_it_clean(tmp_path: Path, reply: str) -> None:
    hb = _run(_unscoped(tmp_path), reply)["halted_by"]
    assert hb["leg"] == "research-close"
    assert hb["exit_code"] == 0 and hb["committed"] is False and hb["reply"] == reply


def test_a_close_that_throws_halts(tmp_path: Path) -> None:
    for script in (_unscoped(tmp_path), _scoped(tmp_path)):
        hb = _run(script, None, close_throws=True)["halted_by"]
        assert hb["leg"] == "research-close" and hb["committed"] is False and hb["reply"] == "relay died"


def test_a_close_that_returns_nothing_halts(tmp_path: Path) -> None:
    for script in (_unscoped(tmp_path), _scoped(tmp_path)):
        assert _run(script, None)["halted_by"] == {
            "leg": "research-close",
            "halted": "close_refused",
            "exit_code": None,
            "committed": False,
            "reply": None,
        }


def test_a_skipped_close_preserves_the_scoped_stage_halt(tmp_path: Path) -> None:
    script = compose_chain_script(
        [_segment(tmp_path, "pre", [_stage("gate", halts_unless="ok", schema=GATE_SCHEMA)])],
        run_id="r1", agent_type_host=None, next_action=CLOSE, legs={},
    )
    ret = _run(script, REFUSED, exit_code=1, gate_ok=False)
    assert ret["closed"] is None
    assert ret["segment_halts"][0]["leg"] == "pre"
    assert "halted_by" not in ret and "next_action" not in ret


@pytest.mark.parametrize("exit_code", [0, 1])
def test_a_refused_close_returns_its_response_in_the_closed_field(tmp_path: Path, exit_code: int) -> None:
    for script in (_unscoped(tmp_path), _scoped(tmp_path)):
        closed = _run(script, REFUSED, exit_code=exit_code)["closed"]
        assert closed["committed"] is False
        assert closed["exit_code"] == exit_code
        assert closed["reply"] == REFUSED


def test_an_unparseable_close_response_is_carried_in_the_closed_field(tmp_path: Path) -> None:
    closed = _run(_unscoped(tmp_path), "refused: boom", exit_code=1)["closed"]
    assert closed == {"committed": False, "exit_code": 1, "reply": "refused: boom"}


def test_a_committed_close_returns_clean(tmp_path: Path) -> None:
    closed = {"committed": True, "sha": "abc"}
    for script in (_unscoped(tmp_path), _scoped(tmp_path)):
        ret = _run(script, json.dumps(closed))
        assert "halted_by" not in ret and "next_action" not in ret
        assert ret["closed"] == closed


def test_a_criterion_not_met_close_keeps_its_own_shape(tmp_path: Path) -> None:
    halt = {"committed": True, "halted": "criterion_not_met", "open_rows": ["T1"], "next_action": {"op": "x"}}
    assert _run(_unscoped(tmp_path), json.dumps(halt))["halted_by"] == halt


def test_a_criterion_halt_retains_the_nonzero_relay_exit_and_refire(tmp_path: Path) -> None:
    halt = {"committed": True, "halted": "criterion_not_met", "next_action": {"op": "x"}}
    reply = json.dumps(halt)
    hb = _run(_unscoped(tmp_path), reply, exit_code=1)["halted_by"]
    assert hb == {**halt, "leg": "research-close", "exit_code": 1, "reply": reply}


@pytest.mark.parametrize("exit_code", [0, 1])
def test_a_rag_halt_keeps_its_route_and_names_the_close_refusal(tmp_path: Path, exit_code: int) -> None:
    rag_use = {"verdict": "rag_not_used"}
    reply = json.dumps({**RAG_HALT, "rag_use": rag_use})
    expected = {
        **RAG_HALT["halted_by"],
        "rag_use": rag_use,
        "next_action": RAG_HALT["next_action"],
        "leg": "research-close",
        "exit_code": exit_code,
        "committed": False,
        "reply": reply,
    }
    for script in (_unscoped(tmp_path), _scoped(tmp_path)):
        ret = _run(script, reply, exit_code=exit_code)
        assert ret["halted_by"] == expected
        assert ret["results"][-1] == {"scope": "close", "halted": expected}


def _run_outer(script: Path, workflows: dict, emit_reply: dict, *, chain_emit_reply: dict | None = None) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    js = (
        f"const replies = {json.dumps(workflows)};\n"
        "const workflow = async ({scriptPath}) => replies[scriptPath.split('/').pop()];\n"
        "const parallel = async (tasks) => Promise.all(tasks.map((task) => task()));\n"
        f"const emitReply = {json.dumps(emit_reply)};\n"
        f"const chainEmitReply = {json.dumps(chain_emit_reply)};\n"
        "const agent = async (_, opts) => opts.label.startsWith('chain-emit') ? chainEmitReply : emitReply;\n"
        f"const main = async () => {{\n{body}\n}};\n"
        "console.log(JSON.stringify(await main()));"
    )
    out = subprocess.run(
        [node, "--input-type=module", "-"], input=js, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _emit_reply(run_id: str) -> dict:
    path = f"scratch/warp/{run_id}.workflow.mjs"
    return {"run_id": run_id, "path": path, "fire_args": {}, "receipt_verdict": {"verdict": "MATCH", "path": path}}


@pytest.mark.parametrize("outer", ["fan"])
@pytest.mark.parametrize("chained", [False, True])
@pytest.mark.parametrize("mode", ["research-close", "exit-code", "commitment", "emit", "clean"])
def test_outer_workflow_reports_and_records_nested_refusals(tmp_path, outer, chained, mode):
    run_id = "ask-refusal"
    sibling_id = "ask-clean"
    emit = _emit_reply(run_id)
    refusal = {"exit_code": 9, "committed": False, "reply": "nested reply"}
    if mode == "emit" and not chained:
        emit.update(refusal)
    if outer == "fan":
        children = [LaunchChild(child, "", {}) for child in (run_id, sibling_id)]
        script = write_launcher(tmp_path, "ask-parent", children, None, [emit, _emit_reply(sibling_id)])
    for child in (run_id, sibling_id) if outer == "fan" else (run_id,):
        warp_live.record_submission(
            tmp_path, child, session_id=None, transcript_path=None, script_path=str(script), sizing_rel=None,
        )

    if mode == "research-close":
        nested = _run(_unscoped(tmp_path), REFUSED, exit_code=1)
        expected = nested["halted_by"]
    elif mode == "emit":
        nested = {"committed": True}
        expected = {"halted": "nested_refused", "leg": "chain-emit" if chained else "emit", **refusal}
    else:
        nested = {"exit_code": 9 if mode == "exit-code" else 0, "committed": mode != "commitment", "reply": "nested reply"}
        expected = {"halted": "nested_refused", "leg": "chain-start" if chained else "start", **nested}
    workflows = {f"{sibling_id}.workflow.mjs": {"committed": True}}
    if chained:
        handoff = _emit_reply("warp-chain")
        if mode == "emit":
            handoff.update(refusal)
        workflows[f"{run_id}.workflow.mjs"] = {CHAIN_HANDOFF_KEY: handoff}
        workflows["warp-chain.workflow.mjs"] = nested
    else:
        workflows[f"{run_id}.workflow.mjs"] = nested

    result = _run_outer(script, workflows, emit)
    if outer == "fan":
        assert result["runs"][0]["status"] == ("ok" if mode == "clean" else "halted")
        assert result["runs"][1]["status"] == "ok"
    workflow_watch._write_returned_halt(json.dumps(result), str(script), root=tmp_path)
    marker = ask_contract.record_dir(tmp_path, run_id) / "halted.json"
    assert not (ask_contract.record_dir(tmp_path, sibling_id) / "halted.json").exists()
    if mode == "clean":
        assert "halted_by" not in result
        assert not marker.exists()
        return
    assert result["halted_by"] == expected
    recorded = json.loads(marker.read_text(encoding="utf-8"))
    assert recorded["status"] == "halted"
    assert {field: recorded[field] for field in expected} == expected
    assert json.loads(marker.with_name("run-stage.json").read_text(encoding="utf-8"))["stage"] == "halted"
    halted_run.write_halt_marker(marker.parent, halted=expected["halted"], sizing_rel=None)
    rewritten = json.loads(marker.read_text(encoding="utf-8"))
    assert {field: rewritten[field] for field in expected} == expected


def test_returned_refusal_adds_evidence_to_an_already_recorded_halt(tmp_path):
    rd = ask_contract.record_dir(tmp_path, "ask-refusal")
    marker = halted_run.write_halt_marker(rd, halted="close_refused", sizing_rel=None, reason="kept")
    before = json.loads(marker.read_text(encoding="utf-8"))
    evidence = {"leg": "research-close", "exit_code": None, "committed": False, "reply": None}
    result = {"halted_by": {"halted": "close_refused", **evidence}, "halt_commit": {"committed": True}}
    assert returned_halt.land_returned_halt(rd, result, launched_at=marker.stat().st_mtime) is None
    after = json.loads(marker.read_text(encoding="utf-8"))
    assert after.pop("halted_at") >= before.pop("halted_at")
    assert after == {**before, **evidence}


@pytest.mark.parametrize(("outer", "leg"), [("fan", "chain-emit"), ("fan", "emit")])
def test_a_relay_refusal_without_a_script_path_lands_on_the_refusing_run(tmp_path, outer, leg):
    run_id, sibling_id = "ask-refused", "ask-first-clean"
    refusal = {"path": "", "run_id": "", "fire_args": {}, "exit_code": 7, "committed": False, "reply": "emit refused"}
    emit = _emit_reply(run_id)
    first_result = {CHAIN_HANDOFF_KEY: {"ask": True, "sizing_path": "unused.yaml"}}
    if leg == "emit":
        first_result = {DEFERRED_EMIT_KEY: refusal}
    if outer == "fan":
        children = [LaunchChild(child, "", {}) for child in (sibling_id, run_id)]
        script = write_launcher(tmp_path, "ask-parent", children, None, [_emit_reply(sibling_id), emit])
    for child in (sibling_id, run_id) if outer == "fan" else (run_id,):
        warp_live.record_submission(
            tmp_path, child, session_id=None, transcript_path=None, script_path=str(script), sizing_rel=None,
            tool_use_id="toolu_replay",
        )
    workflows = {f"{run_id}.workflow.mjs": first_result, f"{sibling_id}.workflow.mjs": {"committed": True}}

    result = _run_outer(script, workflows, emit, chain_emit_reply=refusal)
    expected = {"halted": "nested_refused", "leg": leg, "exit_code": 7, "committed": False, "reply": "emit refused"}
    assert result["halted_by"] == expected
    if outer == "fan":
        assert [(run["run_id"], run["status"]) for run in result["runs"]] == [
            (sibling_id, "ok"), (run_id, "halted"),
        ]
    workflow_watch._write_returned_halt(json.dumps(result), str(script), root=tmp_path)
    assert halted_run.read_strict(ask_contract.record_dir(tmp_path, sibling_id)) is None
    marker = halted_run.read_strict(ask_contract.record_dir(tmp_path, run_id))
    assert marker["status"] == "halted"
    assert {key: marker[key] for key in expected} == expected
