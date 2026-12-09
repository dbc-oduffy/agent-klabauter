"""A chain hop naming the child's own first-leg run resumes that child once and the parent result marks it resumed; any other started run, or the same run after its resume, still fails by name."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY
from coordinator_core.ops.dispatch_emit.tests.test_launcher_child_m_plus_chains_incident import (
    _CHILD_M_PLUS,
    _REFIRE,
    _SIZING,
    _drive,
    _good_chain,
)
from coordinator_core.ops.dispatch_emit.tests.test_multi_ask_child_self_hop import _RECOMPOSE, _script_started_under_recompose


@pytest.mark.spawns_process
def test_a_launcher_second_hop_naming_the_childs_first_leg_run_resumes_it_and_marks_it_resumed(tmp_path):
    chains = [_good_chain(tmp_path, "ask-r1"), _good_chain(tmp_path, _RECOMPOSE)]
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS, {"done": True}], chains)
    assert out["r"]["status"] == "ok", out["r"]
    assert out["r"]["result"]["resumed"] == [_RECOMPOSE]
    assert [c["scriptPath"].rsplit("/", 1)[1] for c in out["calls"]] == [
        f"{_RECOMPOSE}.workflow.mjs", "ask-r1.workflow.mjs", f"{_RECOMPOSE}.workflow.mjs",
    ]


@pytest.mark.spawns_process
def test_a_launcher_run_that_never_resumed_carries_no_resumed_mark(tmp_path):
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS, {"done": True}], _good_chain(tmp_path, "ask-r1"))
    assert out["r"]["status"] == "ok" and "resumed" not in out["r"]["result"]


@pytest.mark.spawns_process
def test_a_launcher_hop_naming_the_run_the_first_hop_started_still_fails_by_name(tmp_path):
    chains = [_good_chain(tmp_path, "ask-r1"), _good_chain(tmp_path, "ask-r1")]
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS], chains)
    assert out["r"]["status"] == "failed" and _REFIRE in out["r"]["error"]
    assert "ask-r1" in out["r"]["error"] and len(out["calls"]) == 2


def _deferred_two_hops(first_started: str, chain_runs: list) -> dict:
    """Run the deferred script's chain-follow template under node; `chain_runs` are the runs each hop's emit names, and every started chained run hands off again until the last."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    values = des._chain_follow_values("")
    values["__RUN_SCRIPT_SUFFIX__"] = json.dumps(".workflow.mjs")
    chain_js = re.sub("|".join(values), lambda m: values[m.group(0)], des._EMIT_RELAY_JS + des._CHAIN_FOLLOW_JS)
    chain_js = chain_js.replace("function _relayArgvVerdict(", "function _relayArgvVerdictRelay(") + "\nfunction _relayArgvVerdict() { return null; }\n"
    paths = [{"path": f"scratch/warp/{run}.workflow.mjs", "run_id": run, "fire_args": {}} for run in chain_runs]
    handoff = {CHAIN_HANDOFF_KEY: {"ask": True, "sizing_path": _SIZING}}
    code = (
        "const REPO_ROOT = '/r';\nconst RUN_SCRIPT_SUFFIX = '.workflow.mjs';\n"
        f"const ASK_RUN_ID = 'ask-r1';\nconst ASK_SCRIPT_PATH = {json.dumps(first_started)};\n"
        f"const first = {{ ok: true, result: {json.dumps(handoff)} }};\n"
        f"const PATHS = {json.dumps(paths)};\nconst HANDOFF = {json.dumps(handoff)};\n"
        "const started = [];\nlet emits = 0;\nconst _normPath = (p) => p;\n"
        "const _startLoop = async (p) => { started.push(p); return { ok: true, result: started.length < PATHS.length + 1 ? HANDOFF : { done: true } }; };\n"
        "const agent = async () => PATHS[Math.min(emits++, PATHS.length - 1)];\n"
        "(async () => {\n" + chain_js + "\n})().then((r) => console.log(JSON.stringify({ r, started })));\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_a_deferred_second_hop_naming_the_asks_first_leg_run_resumes_it_once():
    first = "scratch/warp/warp-s-20261208T114000-abc123.workflow.mjs"
    out = _deferred_two_hops(first, ["ask-r1", "warp-s-20261208T114000-abc123"])
    text = json.dumps(out["r"])
    assert "not a fresh run id" not in text, text
    assert out["started"] == ["scratch/warp/ask-r1.workflow.mjs", "scratch/warp/warp-s-20261208T114000-abc123.workflow.mjs"]


@pytest.mark.spawns_process
def test_a_deferred_hop_naming_the_run_the_first_hop_started_still_fails_by_name():
    first = "scratch/warp/warp-s-20261208T114000-abc123.workflow.mjs"
    out = _deferred_two_hops(first, ["ask-r1", "ask-r1"])
    assert "not a fresh run id" in json.dumps(out["r"])
    assert out["started"] == ["scratch/warp/ask-r1.workflow.mjs"]


@pytest.mark.spawns_process
def test_a_deferred_first_hop_naming_the_first_leg_run_is_still_refused_not_resumed():
    out = _deferred_two_hops("scratch/warp/ask-r1.workflow.mjs", ["ask-r1"])
    assert "not a fresh run id" in json.dumps(out["r"])
    assert out["started"] == []
