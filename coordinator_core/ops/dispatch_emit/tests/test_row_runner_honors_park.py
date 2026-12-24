"""A row parked after the fire started is held by the row runner; each row start makes one cancelled_check call."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.tests.conftest import idiom_decls
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose


def _row_runner(script: str) -> str:
    return script.split("async function _runRowInner(", 1)[1].split("let _rowFailed", 1)[0]


def _run_chain(engine_op_js: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = _compose()
    helper = "async function _cancelCheck(rowId){" + script.split("async function _cancelCheck(rowId){", 1)[1].split("const _needsDownstream", 1)[0]
    runner = "async function _runRowInner(" + _row_runner(script) + "return result;}\n"
    harness = (
        "let _cancelled=null,_halted=null;const _runId='outer';\n"
        "const _rowPlan={},_haltedPlans=new Set(),_haltedPlanReasons=new Map(),_notStarted=[],_planHeld={},"
        "_blockedChunks=[],_heldBy={},_routedOut=[],_chunkReason={},_commitRefused={},_contOf={},_widenOf={},"
        "_commitOf={},_widened=[];\n"
        "const _CHECKPOINT_RE=/$^/,_REFUSAL_RE=/$^/,_RAN_FAIL_RE=/$^/;\n"
        + "".join(f"const {n}=/$^/;\n" for n in sorted(set(re.findall(r"\b_RX\d+\b", runner))))
        + "const _captureWork=(i,r)=>r,_headOf=(t)=>t,_trVerdictOf=()=>'',log=()=>{};\n"
        "const _depBlocker=async(deps,res,id)=>{res=await Promise.all(deps);for(const r of res){if(typeof r==='string'&&r.startsWith('BLOCKED'))return 'dep';}return null;};\n"
        "const ops=[];const calls=[];\n"
        + idiom_decls(script) + "\n"
        + engine_op_js
        + helper + runner
        + "const mk=(id)=>async()=>{calls.push(id);return 'DONE: '+id;};\n"
        "(async()=>{\n"
        "  const a=_runRowInner('A',[],null,mk('A'),null,undefined);\n"
        "  const b=_runRowInner('B',[a],null,mk('B'),null,undefined);\n"
        "  const c=_runRowInner('C',[b],null,mk('C'),null,undefined);\n"
        "  const ra=await a,rb=await b,rc=await c;\n"
        "  console.log(JSON.stringify({calls,ra,rb,rc,ops,c:_cancelled,notStarted:_notStarted,reason:_chunkReason}));\n"
        "})();"
    )
    done = subprocess.run(
        [node, "-e", harness], capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


_PARK_B_AFTER_A = (
    "const engineOp=async(op,a)=>{ops.push({op,a});"
    "return (a.row_id==='B'&&calls.includes('A'))?{cancelled:false,parked:{row:'B',reason:'revise parked'}}:{cancelled:false};};\n"
)


def test_row_parked_after_fire_start_is_not_dispatched_and_holds_its_dependent() -> None:
    out = _run_chain(_PARK_B_AFTER_A)
    assert out["calls"] == ["A"]
    assert out["ra"] == "DONE: A"
    assert out["rb"].startswith("BLOCKED: row B parked")
    assert "revise parked" in out["rb"]
    assert out["rc"].startswith("BLOCKED")
    assert out["notStarted"] == ["B", "C"]
    assert out["c"] is None


def test_each_row_start_makes_one_cancelled_check_call_carrying_row_id() -> None:
    out = _run_chain(_PARK_B_AFTER_A)
    checks = [o for o in out["ops"] if o["op"] == "workflow.cancelled_check"]
    assert len(checks) == len(out["ops"])
    assert [c["a"].get("row_id") for c in checks] == ["A", "B"]


def test_unparked_chain_runs_every_row() -> None:
    out = _run_chain("const engineOp=async(op,a)=>{ops.push({op,a});return {cancelled:false};};\n")
    assert out["calls"] == ["A", "B", "C"]
    assert out["notStarted"] == []


def test_engine_predating_row_id_is_re_asked_without_it_and_cancel_still_lands() -> None:
    out = _run_chain(
        "const engineOp=async(op,a)=>{ops.push({op,a});"
        "if(a.row_id)return {error:'unknown field row_id'};"
        "return {cancelled:true,error:'superseded'};};\n"
    )
    assert out["calls"] == []
    assert out["ra"].startswith("BLOCKED: run cancelled")
    assert out["c"]["cancelled"] is True
    assert [bool(o["a"].get("row_id")) for o in out["ops"][:2]] == [True, False]
