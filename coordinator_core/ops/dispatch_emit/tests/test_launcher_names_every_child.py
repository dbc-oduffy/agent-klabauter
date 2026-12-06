"""Pins that the launcher names a start_handoff child as not_started, with the one call that starts it."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import fan_launcher as fl
from coordinator_core.ops.dispatch_emit.ask_contract import OUTPUT_PATH_REDIRECT_KEY
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

pytestmark = pytest.mark.complete

HANDED_BACK = "scratch/warp/handed-back.workflow.mjs"
HANDED_ARGS = {"repoRoot": "/r", "runToken": "a" * 32}


def _launcher(tmp_path: Path, emitted: list, child_ids: list | None = None) -> str:
    children = [
        fl.LaunchChild(
            run_id=i,
            sizing_rel=f"state/sizings/{i}.yaml",
            emit_params={"ask": True, "sizing_path": f"state/sizings/{i}.yaml", "reserved_run_id": i},
        )
        for i in (child_ids or [r["run_id"] for r in emitted])
    ]
    return fl.write_launcher(tmp_path, "ask-parent", children, "sess-1", emitted).read_text(encoding="utf-8")


def _run_launcher(script: str, workflow_js: str, chain_emit: dict | None = None) -> dict:
    """Run the rendered launcher body under node; returns {runs, abandon_prompts}."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    body = script.split("\n", 1)[1].split("const _settled", 1)[0].replace("export const meta", "const meta")
    root = re.search(r"const REPO_ROOT = (\".*?\");", body).group(1)
    code = (
        "const abandons = [];\n"
        f"const CHAIN_EMIT = {json.dumps(chain_emit)};\n"
        f"const ROOT = {root};\n"
        "const agent = async (p, o) => { if (o.label === 'abandon-batch') { abandons.push(p); return { replies: [] }; } return { ...CHAIN_EMIT, path: ROOT + CHAIN_EMIT.path }; };\n"
        f"const workflow = async (o) => {{ const p = o.scriptPath; return ({workflow_js}); }};\n"
        "const parallel = async (thunks) => Promise.all(thunks.map((t) => t().catch(() => null)));\n"
        "(async () => {\n"
        + body
        + "\nconst s = await _startAll(); await _abandonAll();\n"
        "console.log(JSON.stringify({ runs: _settleRuns(s), abandon_prompts: abandons }));\n"
        "})();\n"
    )
    out = subprocess.run(
        [node, "-e", code], capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _handoff_reply(run_id: str) -> str:
    return (
        f"{{ status: 'start_handoff', run_id: {json.dumps(run_id)}, script_path: {json.dumps(HANDED_BACK)}, "
        f"fire_args: {json.dumps(HANDED_ARGS)}, note: 'n' }}"
    )


def _by_id(runs: list) -> dict:
    return {r["run_id"]: r for r in runs}


@pytest.mark.spawns_process
def test_a_start_handoff_child_is_not_started_with_the_start_call_and_never_abandoned(tmp_path: Path) -> None:
    redirect = {"halted_run": "ask-r2", "to": "scratch/warp/warp-new.workflow.mjs"}
    emitted = [
        {"path": "scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1", "fire_args": {}},
        {"path": "scratch/warp/warp-new.workflow.mjs", "run_id": "warp-new", "fire_args": {}, OUTPUT_PATH_REDIRECT_KEY: redirect},
    ]
    script = _launcher(tmp_path, emitted, ["ask-r1", "ask-r2"])
    out = _run_launcher(script, f"p.endsWith('/ask-r1.workflow.mjs') ? {{ done: true }} : {_handoff_reply('warp-new')}")
    runs = _by_id(out["runs"])
    assert sorted(runs) == ["ask-r1", "ask-r2"]
    assert runs["ask-r1"]["status"] == "ok"
    handed = runs["ask-r2"]
    assert handed["status"] == "not_started"
    assert "start leg" in handed["reason"] and "warp-new" in handed["reason"]
    assert HANDED_BACK in handed["reason"] and "Workflow({scriptPath:" in handed["reason"]
    assert handed["script_path"] == HANDED_BACK and handed["fire_args"] == HANDED_ARGS
    assert not any("warp-new" in p for p in out["abandon_prompts"])


@pytest.mark.spawns_process
def test_a_start_handoff_from_a_chained_run_is_not_started_never_failed(tmp_path: Path) -> None:
    emitted = [
        {"path": "scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1", "fire_args": {}},
        {"path": "scratch/warp/ask-r2.workflow.mjs", "run_id": "ask-r2", "fire_args": {}},
    ]
    script = _launcher(tmp_path, emitted)
    chain = {"path": "/scratch/warp/warp-chained-20261201T000000-abcdef.workflow.mjs", "run_id": "", "fire_args": {}}
    handoff = {"sizing_path": "state/sizings/ask-r2.yaml", "ask": True}
    workflow_js = (
        "p.endsWith('/ask-r1.workflow.mjs') ? { done: true } : "
        f"p.endsWith('/ask-r2.workflow.mjs') ? {{ {CHAIN_HANDOFF_KEY}: {json.dumps(handoff)} }} : "
        f"{_handoff_reply('warp-chained-20261201T000000-abcdef')}"
    )
    out = _run_launcher(script, workflow_js, chain_emit=chain)
    runs = _by_id(out["runs"])
    assert sorted(runs) == ["ask-r1", "ask-r2"]
    assert runs["ask-r1"]["status"] == "ok"
    handed = runs["ask-r2"]
    assert handed["status"] == "not_started"
    assert "start leg" in handed["reason"] and "warp-chained-20261201T000000-abcdef" in handed["reason"]
    assert handed["script_path"] == HANDED_BACK and handed["fire_args"] == HANDED_ARGS
    assert not any("warp-chained" in p for p in out["abandon_prompts"])


@pytest.mark.spawns_process
def test_a_child_whose_start_never_returns_is_named_not_started_not_dropped(tmp_path: Path) -> None:
    emitted = [
        {"path": "scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1", "fire_args": {}},
        {"path": "scratch/warp/ask-r2.workflow.mjs", "run_id": "ask-r2", "fire_args": {}},
    ]
    script = _launcher(tmp_path, emitted)
    out = _run_launcher(script, "p.endsWith('/ask-r1.workflow.mjs') ? { done: true } : await Promise.reject(new Error('boom'))")
    runs = _by_id(out["runs"])
    assert sorted(runs) == ["ask-r1", "ask-r2"]
    assert runs["ask-r1"]["status"] == "ok"
    assert runs["ask-r2"]["status"] in {"not_started", "failed"}
    assert runs["ask-r2"].get("reason") or runs["ask-r2"].get("error")


@pytest.mark.spawns_process
def test_a_plain_ok_result_that_is_not_a_handoff_stays_ok(tmp_path: Path) -> None:
    emitted = [{"path": "scratch/warp/ask-r1.workflow.mjs", "run_id": "ask-r1", "fire_args": {}}]
    script = _launcher(tmp_path, emitted)
    out = _run_launcher(script, "{ status: 'complete', script_path: 'x' }")
    assert out["runs"][0]["status"] == "ok"
