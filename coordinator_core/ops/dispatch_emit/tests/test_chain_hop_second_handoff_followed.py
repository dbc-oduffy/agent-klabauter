"""Incident: the launchers of ask-20261130T222756-b98155 and e6de98-2 ended "the chained run returned a second hand-off"; both launchers now follow it, capped at two."""

from __future__ import annotations

import json

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY
from coordinator_core.ops.dispatch_emit.tests.test_launcher_child_m_plus_chains_incident import (
    _CHILD_M_PLUS,
    _HANDOFF,
    _REFIRE,
    _SIZING,
    _drive,
    _good_chain,
    _script,
)


def test_both_launcher_scripts_render_the_same_two_hop_cap(tmp_path):
    deferred = mod._write_deferred_script(tmp_path, {"ask": "x", "session_id": ""}).read_text(encoding="utf-8")
    launcher = _script(tmp_path)
    for text in (deferred, launcher):
        assert "const MAX_CHAIN_HOPS = 2;" in text
        assert "the chained run returned a third hand-off" in text
        assert "the chained run returned a second hand-off" not in text


@pytest.mark.spawns_process
def test_the_second_hop_emits_with_the_chained_run_as_its_parent(tmp_path):
    chains = [_good_chain(tmp_path), _good_chain(tmp_path, "ask-r3")]
    out = _drive(_script(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS, {"done": True}], chains)
    assert out["r"]["status"] == "ok"
    first, second = (e["prompt"] for e in out["emits"])
    assert '"chain_parent":"ask-r1"' in first
    assert '"chain_parent":"ask-r2"' in second and '"launcher_child":true' in second


@pytest.mark.spawns_process
def test_a_second_hop_naming_a_run_already_started_in_the_chain_is_refused(tmp_path):
    out = _drive(_script(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS], [_good_chain(tmp_path), _good_chain(tmp_path)])
    assert out["r"]["status"] == "failed"
    assert "fresh" in out["r"]["error"] or "already started in this chain" in out["r"]["error"]
    assert _REFIRE in out["r"]["error"]
    assert len(out["calls"]) == 2


@pytest.mark.spawns_process
def test_a_second_hand_off_that_already_carries_a_script_path_is_started_without_an_emit(tmp_path):
    carried = {CHAIN_HANDOFF_KEY: {**_HANDOFF, "path": _good_chain(tmp_path, "ask-r3")["path"]}}
    out = _drive(_script(tmp_path), [_CHILD_M_PLUS, carried, {"done": True}], _good_chain(tmp_path))
    assert out["r"]["status"] == "ok"
    assert [c["scriptPath"].rsplit("/", 1)[1] for c in out["calls"]] == [
        "ask-r1.workflow.mjs", "ask-r2.workflow.mjs", "ask-r3.workflow.mjs",
    ]
    assert len(out["emits"]) == 1


@pytest.mark.spawns_process
def test_a_second_hop_whose_emit_fails_names_the_refire(tmp_path):
    out = _drive(_script(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS], [_good_chain(tmp_path), {"__throw": True}])
    assert out["r"]["status"] == "failed"
    assert "emit threw" in out["r"]["error"] and _REFIRE in out["r"]["error"]
    assert len(out["calls"]) == 2


def _deferred_chain_calls(started_path: str, ask_run_id: str, chain_run: str, handoff_extra: dict | None = None) -> dict:
    """Run the deferred script's real chain-hop template under node; the first leg started `started_path`, the chain emit names `chain_run`, and `handoff_extra` rides the first hand-off."""
    import re
    import shutil
    import subprocess

    from coordinator_core.ops.dispatch_emit import deferred_emit_script as des

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    values = des._chain_follow_values("")
    values["__RUN_SCRIPT_SUFFIX__"] = json.dumps(".workflow.mjs")
    chain_js = re.sub("|".join(values), lambda m: values[m.group(0)], des._EMIT_RELAY_JS + des._CHAIN_FOLLOW_JS)
    chain_path = f"scratch/warp/{chain_run}.workflow.mjs"
    code = (
        "const REPO_ROOT = '/r';\nconst RUN_SCRIPT_SUFFIX = '.workflow.mjs';\n"
        f"const ASK_RUN_ID = {json.dumps(ask_run_id)};\nconst ASK_SCRIPT_PATH = {json.dumps(started_path)};\n"
        f"const first = {{ ok: true, result: {{ {json.dumps(CHAIN_HANDOFF_KEY)}: {json.dumps({'ask': True, 'sizing_path': _SIZING, **(handoff_extra or {})})} }} }};\n"
        "const started = [];\nconst _normPath = (p) => p;\n"
        "const _startLoop = async (p) => { started.push(p); return { ok: true, result: { done: true } }; };\n"
        f"const agent = async () => ({{ path: {json.dumps(chain_path)}, run_id: {json.dumps(chain_run)}, fire_args: {{}} }});\n"
        "(async () => {\n" + chain_js + "\n})().then((r) => console.log(JSON.stringify({ r, started })));\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_a_sized_ask_started_under_another_id_chains_into_its_own_unstarted_run():
    out = _deferred_chain_calls("scratch/warp/warp-s-20261208T114000-abc123.workflow.mjs", "ask-r1", "ask-r1")
    assert "already started" not in json.dumps(out["r"]) and "not a fresh run id" not in json.dumps(out["r"])
    assert out["started"][-1] == "scratch/warp/ask-r1.workflow.mjs"


@pytest.mark.spawns_process
def test_a_sized_ask_whose_hand_off_names_its_own_script_emits_a_fresh_chained_run():
    own = {"path": "scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1"}
    out = _deferred_chain_calls("scratch/warp/ask-r1.workflow.mjs", "ask-r1", "warp-s-20261208T114340-858d34", own)
    assert "not a fresh run id" not in json.dumps(out["r"])
    assert out["started"] == ["scratch/warp/warp-s-20261208T114340-858d34.workflow.mjs"]


@pytest.mark.spawns_process
def test_a_sized_ask_whose_chain_names_the_script_it_started_is_still_refused():
    out = _deferred_chain_calls("scratch/warp/ask-r1.workflow.mjs", "ask-r1", "ask-r1")
    assert "not a fresh run id" in json.dumps(out["r"])
    assert out["started"] == []
