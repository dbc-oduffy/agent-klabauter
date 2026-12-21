"""The composed ask script asks `workflow.cancelled_check` before every row agent and exits on a cancel."""

from __future__ import annotations

import json
import re

from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose

_RETURN = "if(_cancelled){return{cancelled:true,run_id:_runId,error:_cancelled.error};}"


def _aliases(script: str) -> str:
    """The script's `_Z*` idiom consts, which the cut-out helpers call."""
    return "\n".join(re.findall(r"const _Z[A-Z]=.*?;(?=const |\n|/)", script)) + "\n"


def _row_runner(script: str) -> str:
    return script.split("async function _runRowInner(", 1)[1].split("let _rowFailed", 1)[0]


def test_cancel_check_guards_a_runner_without_engine_op() -> None:
    script = _compose()
    helper = script.split("async function _cancelCheck(rowId){", 1)[1].split("const _needsDownstream", 1)[0]
    assert "!_ZG('function')" in helper and "const _ZG=(t)=>typeof engineOp===t;" in script
    assert "engineOp('workflow.cancelled_check'," in helper
    assert "{run_id:_runId}" in helper
    assert "catch(e){}" in helper
    assert "_cc.cancelled===true" in helper


def test_every_row_dispatch_follows_a_cancel_check() -> None:
    body = _row_runner(_compose())
    dispatches = [m.start() for m in re.finditer(r"await (?:run|reroute)\(\)", body)]
    assert len(dispatches) == 4
    assert body.index("await _cancelCheck(") < dispatches[0]
    for at in dispatches[1:]:
        assert "_cancelCheck()" in body[max(0, at - 700):at]


def test_reviewer_rows_dispatch_through_the_checked_row_runner() -> None:
    script = _compose()
    branch = script.split("r.agent_type==='coordinator:falsifier-integrity-reviewer')_rows[r.id]=", 1)[1].split("else _rows", 1)[0]
    assert branch.startswith("_runRow(r.id,")
    assert "agent(_p+" in branch


def test_cancelled_branch_returns_before_the_script_result() -> None:
    script = _compose()
    assert _RETURN in script
    assert script.index(_RETURN) < script.index("return{arm:_gate.arm")
    assert "await _cancelCheck();" + _RETURN in script


def test_cancelled_branch_precedes_every_commit_stage_when_the_run_commits() -> None:
    script = _compose(in_run_commit=True, script_path="scratch/warp/x.mjs")
    at = script.index(_RETURN)
    assert at < script.index("_haltCommit=await _commitHaltRecord()")
    assert at < script.index("_commit=await _commitStage()")


def test_cancel_check_fails_open_when_engine_op_throws() -> None:
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = _compose()
    helper = "async function _cancelCheck(rowId){" + script.split("async function _cancelCheck(rowId){", 1)[1].split("const _needsDownstream", 1)[0]
    harness = (
        _aliases(script) + "let _cancelled=null,_halted=null;const _runId='r1';\n"
        "const engineOp=async()=>{throw new Error('transport down');};\n"
        + helper
        + "\n_cancelCheck().then((v)=>{console.log(JSON.stringify({v,c:_cancelled}));});"
    )
    done = subprocess.run(
        [node, "-e", harness], capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"v": False, "c": None}


def _run_two_row_chain(cancel_after_calls: int) -> dict:
    """Run the composed `_cancelCheck` and `_runRowInner` in node over a two-row chain (B depends on A)."""
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = _compose()
    helper = "async function _cancelCheck(rowId){" + script.split("async function _cancelCheck(rowId){", 1)[1].split("const _needsDownstream", 1)[0]
    runner = "async function _runRowInner(" + _row_runner(script) + "return result;}\n"
    harness = (
        _aliases(script) + "let _cancelled=null,_halted=null;const _runId='outer';\n"
        "const _rowPlan={},_haltedPlans=new Set(),_haltedPlanReasons=new Map(),_notStarted=[],_planHeld={},"
        "_blockedChunks=[],_heldBy={},_routedOut=[],_chunkReason={},_commitRefused={},_contOf={},_widenOf={},"
        "_commitOf={},_widened=[];\n"
        "const _CHECKPOINT_RE=/$^/,_REFUSAL_RE=/$^/,_RAN_FAIL_RE=/$^/;\n"
        + "".join(f"const {n}=/$^/;\n" for n in sorted(set(re.findall(r"\b_RX\d+\b", runner))))
        + "const _depBlocker=async()=>null,_captureWork=(i,r)=>r,_headOf=(t)=>t,_trVerdictOf=()=>'',log=()=>{};\n"
        "let _rowSeq=0,_ops=0;\n"
        f"const engineOp=async(op,a)=>{{_ops++;return op==='workflow.cancelled_check'&&_ops>{cancel_after_calls}"
        "?{cancelled:true,error:'superseded'}:{cancelled:false};};\n"
        + helper + runner
        + "const calls=[];\n"
        "const mk=(id)=>async()=>{calls.push(id);return 'DONE: '+id;};\n"
        "(async()=>{\n"
        "  const a=_runRowInner('A',[],null,mk('A'),null,undefined);\n"
        "  const b=_runRowInner('B',[a],null,mk('B'),null,undefined);\n"
        "  const ra=await a,rb=await b;\n"
        "  console.log(JSON.stringify({calls,ra,rb,c:_cancelled,notStarted:_notStarted}));\n"
        "})();"
    )
    done = subprocess.run(
        [node, "-e", harness], capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_superseded_outer_fire_starts_no_row_after_cancel_answers_cancelled() -> None:
    out = _run_two_row_chain(cancel_after_calls=1)
    assert out["calls"] == ["A"]
    assert out["ra"] == "DONE: A"
    assert out["rb"].startswith("BLOCKED: run cancelled, row B not started")
    assert out["c"]["cancelled"] is True and out["c"]["error"] == "superseded"
    assert out["notStarted"] == ["B"]


def test_uncancelled_outer_fire_runs_every_row() -> None:
    out = _run_two_row_chain(cancel_after_calls=99)
    assert out["calls"] == ["A", "B"]
    assert out["c"] is None
    assert out["notStarted"] == []
