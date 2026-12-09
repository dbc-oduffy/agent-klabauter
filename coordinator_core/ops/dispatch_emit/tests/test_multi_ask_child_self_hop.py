"""A multi-ask child whose first leg ran under a recompose id chains into its own minted, never-started run id, and a hand-off naming the child's own started script emits a fresh chained run; the loop guard still refuses a run already started in the chain."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit import fan_launcher as fl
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

_RECOMPOSE = "warp-s-20261208T114000-abc123"


def _script_started_under_recompose(tmp_path: Path) -> str:
    child = fl.LaunchChild("ask-r1", _SIZING, {"ask": True, "sizing_path": _SIZING, "reserved_run_id": "ask-r1"})
    reply = {"path": f"scratch/warp/{_RECOMPOSE}.workflow.mjs", "run_id": _RECOMPOSE, "fire_args": {"repoRoot": "/r"}}
    return fl.write_launcher(tmp_path, "ask-parent", [child], "sess-1", [reply]).read_text(encoding="utf-8")


@pytest.mark.spawns_process
def test_a_hand_off_naming_the_childs_own_unstarted_run_chains_into_it(tmp_path):
    done = {"route": "dispatch", "done": True}
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS, done], _good_chain(tmp_path, "ask-r1"))
    assert out["r"]["status"] == "ok", out["r"]
    assert "already started in this chain" not in str(out["r"])
    assert [Path(c["scriptPath"]).name for c in out["calls"]] == [f"{_RECOMPOSE}.workflow.mjs", "ask-r1.workflow.mjs"]


@pytest.mark.spawns_process
def test_a_second_hop_naming_the_run_the_first_hop_started_is_still_refused(tmp_path):
    chains = [_good_chain(tmp_path, "ask-r1"), _good_chain(tmp_path, "ask-r1")]
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS, _CHILD_M_PLUS], chains)
    assert out["r"]["status"] == "failed"
    assert "not a fresh run id" in out["r"]["error"] or "already started in this chain" in out["r"]["error"]
    assert _REFIRE in out["r"]["error"]
    assert len(out["calls"]) == 2


@pytest.mark.spawns_process
def test_a_hop_naming_the_run_the_first_leg_started_is_still_refused(tmp_path):
    out = _drive(_script_started_under_recompose(tmp_path), [_CHILD_M_PLUS], _good_chain(tmp_path, _RECOMPOSE))
    assert out["r"]["status"] == "failed"
    assert _REFIRE in out["r"]["error"]
    assert len(out["calls"]) == 1


@pytest.mark.spawns_process
def test_a_launcher_hand_off_naming_the_childs_own_started_script_emits_its_own_chained_run(tmp_path):
    own = {CHAIN_HANDOFF_KEY: {**_HANDOFF, "path": f"{tmp_path.as_posix()}/scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1"}}
    out = _drive(_script(tmp_path), [own, {"done": True}], _good_chain(tmp_path, "ask-r2"))
    assert out["r"]["status"] == "ok", out["r"]
    assert [Path(c["scriptPath"]).name for c in out["calls"]] == ["ask-r1.workflow.mjs", "ask-r2.workflow.mjs"]
    assert len(out["emits"]) == 1 and '"chain_parent":"ask-r1"' in out["emits"][0]["prompt"]


@pytest.mark.spawns_process
def test_a_launcher_hand_off_naming_its_own_script_whose_emit_names_it_again_is_still_refused(tmp_path):
    own = {CHAIN_HANDOFF_KEY: {**_HANDOFF, "path": f"{tmp_path.as_posix()}/scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1"}}
    out = _drive(_script(tmp_path), [own], _good_chain(tmp_path, "ask-r1"))
    assert out["r"]["status"] == "failed"
    assert "not a fresh run id" in out["r"]["error"] and _REFIRE in out["r"]["error"]
    assert len(out["calls"]) == 1


def _fold(result: dict, leg: str) -> object:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    program = des.NESTED_HALT_JS + f"\nconsole.log(JSON.stringify(_nestedHalt(JSON.parse(process.argv[1]), {json.dumps(leg)})));\n"
    out = subprocess.run([node, "-e", program, json.dumps(result)], capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return json.loads(out.stdout)


@pytest.mark.spawns_process
@pytest.mark.parametrize("leg", ["emit", "chain-emit"])
def test_an_emit_reply_naming_a_hand_off_doc_at_exit_zero_is_not_a_nested_refusal(leg):
    reply = {"path": "docs/handoffs/ask-r1-handoff.md", "run_id": "ask-r1", "exit_code": 0, "committed": False}
    assert _fold(reply, leg) is None


@pytest.mark.spawns_process
@pytest.mark.parametrize("leg", ["emit", "chain-emit"])
def test_an_emit_reply_naming_a_path_at_a_nonzero_exit_is_still_a_nested_refusal(leg):
    halt = _fold({"path": "docs/handoffs/ask-r1-handoff.md", "exit_code": 3, "committed": False}, leg)
    assert halt["halted"] == "nested_refused" and halt["exit_code"] == 3
