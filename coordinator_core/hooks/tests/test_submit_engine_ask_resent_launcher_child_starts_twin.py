"""A resubmission answered with a minted launcher child starts it through the stage loop."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_minted_stage_pending import _pending
from coordinator_core.ops.dispatch_emit import minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.fan_launcher import _twin_affixes
from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX, STAGE_PENDING_KEY

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

repo = real.repo
WRITES = ["pkg/mod.py"]


_HARNESS = """
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8').replace(/^export const meta[^\\n]*\\n/, '');
const results = JSON.parse(process.argv[3]);
const starts = [];
const workflow = async (spec, args) => { starts.push({ scriptPath: spec.scriptPath, args }); return results.shift(); };
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('workflow', 'agent', src)(workflow, async () => ({}))
  .then((out) => console.log(JSON.stringify({ out, starts })));
"""


def _run(script: Path, tmp_path: Path, results: list) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness), str(script), json.dumps(results)],
        capture_output=True, text=True, timeout=30, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout)


def _emit_child(root: Path) -> dict:
    real._put_sizing(root)
    first = mod._default_emit(
        {"ask": True, "sizing_path": real.REL, "launcher_child": True, "writes": WRITES,
         "session_id": "sess-real-emit"},
        root,
    )
    assert first["ok"] is not False, first
    assert not minted_run.holds_workflow_reader(root, Path(first["path"]).relative_to(root).as_posix())
    return first


def test_resent_launcher_child_starts_its_staged_twin(repo, tmp_path):
    first = _emit_child(repo)
    run_id = first["run_id"]

    env = mod.evaluate(real._payload(repo, {"sizing": real.REL, "writes": WRITES}))

    hso = env["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow", env
    assert run_id in hso["additionalContext"]
    assert [p.name for p in real._run_dirs(repo)] == [run_id]  # no second run
    updated = hso["updatedInput"]
    assert "args" not in updated

    got = _run(Path(updated["scriptPath"]), tmp_path, [_pending(), {"done": True}])
    prefix, middle, suffix = _twin_affixes()
    run_path = f"{repo.as_posix()}/{RUN_DIR_ROOT}/{run_id}{RUN_SCRIPT_SUFFIX}"
    starts = got["starts"]
    assert [s["scriptPath"] for s in starts] == [run_path, f"{repo.as_posix()}/{prefix}{run_id}{middle}{'a' * 64}{suffix}"]
    assert starts[0]["args"] == {"repoRoot": repo.as_posix(), "runToken": run_token.escrowed(repo, run_id)}
    assert got["out"] == {"done": True} and STAGE_PENDING_KEY not in got["out"]

    again = mod.evaluate(real._payload(repo, {"sizing": real.REL, "writes": WRITES}))
    assert again["hookSpecificOutput"]["permissionDecision"] == "deny", again
    assert run_id in again["hookSpecificOutput"]["permissionDecisionReason"]


def test_resent_run_holding_its_own_reader_starts_directly(repo):
    first = _emit_child(repo)
    Path(first["path"]).write_text(
        "export const meta = {}\nreturn await workflow({ scriptPath: 'r.js' });\n", encoding="utf-8"
    )

    updated = mod.evaluate(real._payload(repo, {"sizing": real.REL, "writes": WRITES}))["hookSpecificOutput"]["updatedInput"]

    assert updated["scriptPath"] == first["path"]
    assert updated["args"]["repoRoot"] == repo.as_posix() and updated["args"]["runToken"]
