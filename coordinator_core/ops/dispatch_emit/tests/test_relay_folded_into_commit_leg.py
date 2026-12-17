"""A deferred-emit chain hop and an ask-script chain-emit run `dispatch.emit` in-process where the host runs ops
directly, and keep the op-relay agent (with its relay_argv MATCH check) where it does not.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_relay_folded_into_commit_leg.py -q
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

_ASK = "ask-r1"
_CHAIN = "warp-chain-2-20261101T202113-c742fc"


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    return node


def _node_run(code: str) -> dict:
    out = subprocess.run([_node(), "--input-type=commonjs", "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _drive_deferred(tmp_path: Path, direct: bool, mismatch_stamp: bool = False) -> dict:
    """Run the deferred script with a hand-off result; the ask emit answers via engineOp, the chain hop via
    engineOp when `direct` (engineOp.directRunUnrestricted) else via the op-relay agent."""
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x"})
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    base = (tmp_path / "scratch" / "warp").as_posix()

    def _reply(run: str) -> dict:
        path = f"{base}/{run}.workflow.mjs"
        return {"path": path, "run_id": run, "fire_args": {},
                "receipt_verdict": {"path": path, "sha256": "ab" * 32, "verdict": "MATCH"}}

    code = (
        f"const ASK = {json.dumps(_reply(_ASK))};\nconst CHAIN = {json.dumps(_reply(_CHAIN))};\n"
        f"const HANDOFF = {json.dumps({CHAIN_HANDOFF_KEY: {'ask': True, 'sizing_path': 'docs/x.yaml'}})};\n"
        f"const DIRECT = {json.dumps(direct)}; const STAMP = {json.dumps(not mismatch_stamp)};\n"
        "const agents = []; const ops = []; const starts = [];\n"
        "const agent = async (p) => { agents.push(p); return { ...CHAIN, relay_argv: STAMP ? { verdict: 'MATCH', params_sha256: (/\"params_sha256\":\"([0-9a-f]{64})\"/.exec(p) || [])[1] } : undefined }; };\n"
        "const workflow = async (o) => { starts.push(o.scriptPath); return starts.length === 1 ? HANDOFF : { ok: 1 }; };\n"
        "const engineOp = async (op, params) => { ops.push({ op, params }); return ops.length === 1 ? ASK : CHAIN; };\n"
        "engineOp.directRunUnrestricted = DIRECT;\n"
        f"(async () => {{\n{body}\n}})().then((r) => console.log(JSON.stringify({{ out: r, starts, agents: agents.length, ops }})));\n"
    )
    return _node_run(code)


def test_a_direct_host_runs_the_chain_hop_emit_in_process_with_no_relay_agent(tmp_path: Path) -> None:
    got = _drive_deferred(tmp_path, direct=True)
    assert got["agents"] == 0
    assert len(got["ops"]) == 2 and got["ops"][1]["op"] == "dispatch.emit"
    assert "_relay_expect" not in got["ops"][1]["params"]
    assert "_chain_carry" in got["ops"][1]["params"]
    assert got["starts"][-1].endswith(f"{_CHAIN}.workflow.mjs")


def test_a_host_without_direct_run_keeps_the_relay_agent_and_its_argv_check(tmp_path: Path) -> None:
    got = _drive_deferred(tmp_path, direct=False)
    assert got["agents"] == 1 and len(got["ops"]) == 1
    refused = _drive_deferred(tmp_path, direct=False, mismatch_stamp=True)
    assert refused["out"]["status"] == "relay-argv-mismatch"
    assert refused["starts"] == [refused["starts"][0]]


def test_the_ask_script_chain_emit_stays_an_op_relay_agent_call() -> None:
    call = ask_compose._chain_emit_agent_call(sizing_js="_sizingRel", head="head", anchor="anchor", run_id="run-1")
    assert call.startswith("agent(") and "label: 'chain-emit'" in call and "coordinator:op-relay" in call
