"""refire_next_action (Python) and refire_next_action_js agree on the stop_after envelope; with_lineage_stop_after."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.win_portability import no_console_creationflags

CALL = 'Workflow({name: "coordinator:engine-ask", args: {"sizing": "s.yaml", "resume_run_id": "r"}})'


def _py(stop_after, host=None):
    return hr.refire_next_action(
        call=CALL, run_id="r", sizing="s.yaml", halted="rag_corpus_down", host=host, stop_after=stop_after
    )


def test_python_stop_after_lands_in_call_and_envelope() -> None:
    env = _py("plan")
    assert env["stop_after"] == "plan"
    assert env["call"].endswith('"resume_run_id": "r", "stop_after": "plan"}})')
    assert hr.is_refire_next_action(env)


def test_python_without_stop_after_is_unchanged() -> None:
    env = _py(None)
    assert "stop_after" not in env and env["call"] == CALL
    assert env == hr.refire_next_action(call=CALL, run_id="r", sizing="s.yaml", halted="rag_corpus_down", host=None)


def test_python_native_host_call_carries_stop_after() -> None:
    env = _py("plan", host="codex")
    assert env["call"].startswith(hr.INVOKE_SUBMIT)
    args = json.loads(env["call"].split(" '", 1)[1].rstrip("'"))
    assert args["stop_after"] == "plan"
    assert hr.is_refire_next_action(env, host="codex")


def test_non_engine_ask_op_is_not_stamped() -> None:
    env = hr.refire_next_action(
        call="x resumeFromRunId", run_id="r", sizing="s", halted="usage_limit", op=hr.OP_WORKFLOW_RESUME, stop_after="plan"
    )
    assert "stop_after" not in env and env["call"] == "x resumeFromRunId"


def _marker_run(root: Path, run_id: str, stop_after: bool) -> Path:
    d = ac.record_dir(root, run_id)
    d.mkdir(parents=True, exist_ok=True)
    if stop_after:
        (d / ac.STOP_AFTER_FILE).write_text(json.dumps({"stop_after": "plan", "from": "dispatch.emit"}), encoding="utf-8")
    return d


def test_with_lineage_stop_after_stamps_marked_run_both_sides(tmp_path: Path) -> None:
    _marker_run(tmp_path, "run-a", True)
    _marker_run(tmp_path, "run-b", False)
    env = _py(None)
    stamped = ac.with_lineage_stop_after(tmp_path, "run-a", env)
    assert stamped["stop_after"] == "plan" and '"stop_after": "plan"' in stamped["call"]
    assert "stop_after" not in env
    assert ac.with_lineage_stop_after(tmp_path, "run-a", stamped) == stamped
    assert ac.with_lineage_stop_after(tmp_path, "run-b", env) is env
    exit_obj = {"kind": "exit", "reason": "r", "route": "x", "call": "c"}
    assert ac.with_lineage_stop_after(tmp_path, "run-a", exit_obj) is exit_obj
    assert ac.with_lineage_stop_after(tmp_path, "run-a", "text") == "text"


def _node(tmp_path: Path, stop_after_js: str | None, setup: str = "") -> dict:
    kw = {} if stop_after_js is None else {"stop_after_js": stop_after_js}
    js = hr.refire_next_action_js("'" + CALL.replace("'", "\\'") + "'", "'why'", "_halted.halted", "null", host=None, **kw)
    script = (
        "let _runId='r', _sizingRel='s.yaml';\n" + setup + "\nlet _halted={halted:'rag_corpus_down'};\n" + js
        + "\n_refireNextAction(); console.log(JSON.stringify(_halted.next_action));"
    )
    f = tmp_path / "t.js"
    f.write_text(script)
    out = subprocess.run(["node", str(f)], capture_output=True, text=True, check=True, **no_console_creationflags()).stdout
    return json.loads(out)


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_js_envelope_matches_python_for_plan_and_absent(tmp_path: Path) -> None:
    for sa in ("plan", None):
        got = _node(tmp_path, "'plan'" if sa else None)
        want = _py(sa)
        assert got["call"] == want["call"]
        assert got.get("stop_after") == want.get("stop_after")
        assert ("stop_after" in got) == (sa is not None)


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_js_null_expression_is_byte_identical_to_default(tmp_path: Path) -> None:
    assert hr.refire_next_action_js("'c'", "'l'", "_halted.halted", "null") == hr.refire_next_action_js(
        "'c'", "'l'", "_halted.halted", "null", stop_after_js="null"
    )
    got = _node(tmp_path, "(typeof _sa0 === 'string' ? _sa0 : null)", setup="let _sa0;")
    assert "stop_after" not in got and got["call"] == CALL
