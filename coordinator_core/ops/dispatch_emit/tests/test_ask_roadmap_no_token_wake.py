"""A roadmap wake with no run token whose fanout already landed returns the released fire, not a commit halt."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_fanout
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.dispatch_emit.sibling_status import sibling_status
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.warp_fire import fire_command
from coordinator_core.ops.dispatch_emit.tests.test_ask_roadmap import _compose as _compose_standalone, _put, repo  # noqa: F401

PARENT = "ask-parent-20261203T223630-0e7ea1"
RUN_ID = "r1"


def _write_parent(root: Path) -> list[str]:
    runs = [
        contract.SiblingRun(
            run_id=f"ask-20261203T223630-{i:06x}", label=f"s{i}", slice_sizing=f"state/sizings/s{i}.yaml",
            status=contract.STATUS_READY if i == 0 else contract.STATUS_AFTER,
            after=() if i == 0 else (f"ask-20261203T223630-{0:06x}",),
        )
        for i in range(6)
    ]
    rec = root / contract.parent_record_rel(PARENT)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps(contract.ParentRecord(PARENT, tuple(runs)).to_json()), encoding="utf-8", newline="\n")
    return [r.slice_sizing for r in runs]


def _arm_js() -> str:
    lines = ask_compose.roadmap_commit_lines(head="h", anchor="a", repo_root="/r", run_id=RUN_ID)
    return "\n".join(lines)


def _run(reply_by_params: dict, commit: str, land: object = None, host: bool = True) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = (
        "(async () => {\n"
        "let _halted = null; const _runId = 'r1'; const _sizingRel = 's'; const _RUN_TOKEN = null;"
        f"let _commit = {commit}; let _nextAction = {{ kind: 'terminal_commit', op: 'dispatch.terminal_commit', params: {{ run_id: 'r1' }} }};\n"
        f"const _land = {json.dumps(land)}; const _calls = [];\n"
        f"const _replies = {json.dumps(reply_by_params)};\n"
        "const engineOp = async (op, p) => { _calls.push(op); if (op === 'dispatch.terminal_commit') return _land; "
        "if (op !== 'dispatch.sibling_status') throw new Error(op); "
        "return _replies[JSON.stringify(p)] ?? { exit_code: 1, error: 'no record' }; };\n"
        f"engineOp.hostGateOwned = {json.dumps(host)};\n"
        f"{_arm_js()}\n"
        "console.log(JSON.stringify({ halted: _halted, next: _nextAction, calls: _calls }));\n"
        "})();"
    )
    out = subprocess.run(
        [node, "-e", "eval(require('fs').readFileSync(process.env.PROG_FILE,'utf8'))"],
        env={**os.environ, "PROG_FILE": payload_file(program)},
        capture_output=True, text=True, timeout=30, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


@pytest.mark.spawns_process
def test_a_landed_fanout_without_a_token_returns_exactly_the_ready_childs_fire(tmp_path: Path) -> None:
    sizings = _write_parent(tmp_path)
    reply = sibling_status({"parent_id": PARENT}, tmp_path)
    assert reply["exit_code"] == 0 and len(reply["siblings"]) == 6
    ready_fire = [fire_command(sizings[0])]
    assert reply["ready"] == ready_fire
    replies = {json.dumps({"parent_id": PARENT}, separators=(",", ":")): reply}
    refusal = {"fanout": {"exit_code": 1, "error": ask_fanout.already_carries_message(0, "state/s0.yaml", f"{PARENT} ask-20261203T223630-000000")}}
    for land in ({"committed": True, "fanout": {"parent_id": PARENT}}, refusal):
        out = _run(replies, "null", land=land)
        assert out["halted"] is None
        assert out["next"]["kind"] == "close_job"
        assert out["next"]["params"]["fire"] == ready_fire
        assert out["next"]["params"]["parent_id"] == PARENT
        assert out["calls"][0] == "dispatch.terminal_commit"


@pytest.mark.spawns_process
def test_a_run_id_keyed_release_read_finds_the_fanout_through_the_fire_runs_parent_copy(tmp_path: Path) -> None:
    sizings = _write_parent(tmp_path)
    copy = tmp_path / contract.run_parent_copy_rel(RUN_ID)
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text((tmp_path / contract.parent_record_rel(PARENT)).read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    reply = sibling_status({"run_id": RUN_ID}, tmp_path)
    assert reply["exit_code"] == 0 and reply["parent_id"] == PARENT
    out = _run({json.dumps({"run_id": RUN_ID}, separators=(",", ":")): reply}, "null", host=False)
    assert out["halted"] is None
    assert out["next"]["params"]["fire"] == [fire_command(sizings[0])] == reply["ready"]
    assert out["calls"] == ["dispatch.sibling_status"]
    assert sibling_status({"run_id": "no-such-run"}, tmp_path)["exit_code"] != 0


@pytest.mark.spawns_process
def test_without_host_gate_ownership_the_null_commit_never_replays_the_land_and_halts() -> None:
    out = _run({}, "null", land={"committed": True, "fanout": {"parent_id": PARENT}}, host=False)
    assert "dispatch.terminal_commit" not in out["calls"]
    assert out["halted"]["reason"] == ask_compose.NO_RUN_TOKEN_COMMIT_REASON


@pytest.mark.spawns_process
def test_a_replay_that_names_no_parent_still_halts() -> None:
    out = _run({}, "null", land={"error": "ceremony.commit_v2 is not registered"})
    assert out["halted"]["reason"] == ask_compose.NO_RUN_TOKEN_COMMIT_REASON


@pytest.mark.spawns_process
def test_a_nothing_ready_release_view_is_an_empty_fire_not_a_halt() -> None:
    reply = {"exit_code": 0, "parent_id": PARENT, "siblings": [], "released": [], "blocked": []}
    out = _run({json.dumps({"run_id": RUN_ID}, separators=(",", ":")): reply}, "null")
    assert out["halted"] is None and out["next"]["params"]["fire"] == []


@pytest.mark.spawns_process
def test_no_parent_record_still_halts_with_the_no_run_token_reason(tmp_path: Path) -> None:
    out = _run({}, "null")
    assert out["halted"]["halted"] == "commit"
    assert out["halted"]["reason"] == ask_compose.NO_RUN_TOKEN_COMMIT_REASON
    assert out["next"]["kind"] == "terminal_commit"


def test_the_composed_roadmap_script_carries_the_release_arm(repo) -> None:
    _put(repo)
    script = _compose_standalone(repo)
    assert "engineOp('dispatch.sibling_status'" in script
    assert ask_compose.NO_RUN_TOKEN_COMMIT_REASON in script
