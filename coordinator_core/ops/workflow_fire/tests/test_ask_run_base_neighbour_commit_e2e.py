"""A single-ask run is not halted when a neighbour's commit lands between its submission and its staging.

Real: the CLI submission, the composed script and its base, the base record, the stage op, the manifest, the base
check, both host test legs with their pytest children, and the composed empty-verdict halt under node.
Stubbed: the sizing agent (its sizing file is written here), the executor (its two files are written here) and the
reviewer (`review.reverify`, the inventory of reviewer edits). Every other engine op a leg calls runs in this
process, because an unstamped test tree has no warm engine. String hoisting is off so the script names its base inline.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_stage, cli, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import run_base_rel
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_seed import REL, _put
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.testing.tmp_git_repo import init_tmp_git_repo, tmp_git
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(shutil.which("node") is None or shutil.which("git") is None, reason="needs git and node"),
]

_WRITES = ["pkg/x.py", "pkg/test_x.py"]
_BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
_LEG_SECS = 120

_HALT_PROGRAM = """
const _legs = __LEGS__;
let _halted = null, _runId = 'r', _testResult = _legs.verify;
const _reviewReverify = _legs.reverify;
const _testRan = () => __RAN__;
const _selMissingPaths = __MISSING__;
__HALT__
console.log(JSON.stringify(_halted));
"""


def _inlined(script):
    """`script` with a hoisted sha put back: the shortener may write `const _k='<sha>'; let _runBase = _k;`."""
    for name, sha in re.findall(r"const ([\w$]+) ?= ?[\"']([0-9a-f]{40})[\"']", script):
        script = re.sub(rf"let _runBase ?= ?{re.escape(name)}(?![\w$])", f"let _runBase = '{sha}'", script)
    return script


def _commit(root, *paths):
    tmp_git(root, "add", "--", *paths)
    tmp_git(root, "commit", "-q", "-m", paths[0])
    return tmp_git(root, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "product"
    (root / "state" / "sizings").mkdir(parents=True)
    (root / "pkg").mkdir()
    init_tmp_git_repo(root)
    (root / ".gitignore").write_text("scratch/\n.coordinator-local/\n__pycache__/\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(
        f"---\ntargeted_test_python: {sys.executable}\n---\n", encoding="utf-8")
    (root / "pkg" / "x.py").write_text("VALUE = 1\n", encoding="utf-8")
    _commit(root, ".gitignore", "coordinator.local.md", "pkg/x.py")
    monkeypatch.chdir(root)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: _BLITZ)
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    return root


def _submit(repo):
    """`(run_id, base)`: the raw ask's run and the base its composed script carries."""
    assert cli.main(["--ask", "set VALUE to 2", "--repo-root", str(repo)]) == 0
    (run_id,) = [p.name for p in (repo / RECORD_DIR_ROOT).iterdir() if p.is_dir()]
    (script,) = repo.rglob(f"{run_id}.workflow.mjs")
    (base,) = set(re.findall(r"let _runBase ?= ?[\"']([0-9a-f]{40})[\"']", _inlined(script.read_text(encoding="utf-8"))))
    return run_id, base


def _stage(repo, run_id):
    _put(repo)
    reply = ask_stage._handler(
        {"run_id": run_id, "sizing_path": REL, "writes": _WRITES}, repo_root=repo)
    assert "error" not in reply, reply
    return json.loads((repo / RECORD_DIR_ROOT / run_id / "manifest.json").read_text(encoding="utf-8"))


def _engine_op(op, params, repo, _artifacts, _timeout, **_kw):
    from coordinator_core.ipc import get_op_handler

    if op == "review.reverify":
        return {"inventories": [{"edited": ["pkg/x.py"], "owned": ["pkg/test_x.py"]}]}
    return get_op_handler(op)(params, repo_root=Path(repo))


def _legs(repo, tmp_path, monkeypatch, run_id, base, manifest):
    monkeypatch.setattr(headless, "_invoke_source", _engine_op)
    verify = headless._verify_test_leg(
        {"targets": manifest["test_targets"], "base": base, "out_path": f"{RECORD_DIR_ROOT}/{run_id}/test-leg.json"},
        str(repo), tmp_path / "ops-verify", _LEG_SECS, run_id=run_id)
    reverify = headless._reverify_test_leg(
        {"run_key": run_id, "slice_prefixes": ["prep"], "base": base, "verify_scope_targets": {}},
        str(repo), tmp_path / "ops-reverify", _LEG_SECS, run_id=run_id)
    return {"verify": verify, "reverify": reverify}


def _halt(legs):
    program = _HALT_PROGRAM
    for key, value in {
        "__LEGS__": json.dumps(legs),
        "__RAN__": ask_compose._TEST_RAN_JS,
        "__MISSING__": ask_compose._SELECTED_MISSING_PATHS_JS,
        "__HALT__": ask_compose._test_verdict_empty_halt_js(REL).replace("TEST_GUARD", "true"),
    }.items():
        program = program.replace(key, value)
    proc = subprocess.run(
        [shutil.which("node"), "-"], input=program, capture_output=True, text=True,
        creationflags=no_console_creationflags().get("creationflags", 0))
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded-base", "older-engine-no-record"])
def test_a_neighbours_commit_before_staging_does_not_halt_a_passing_run(repo, tmp_path, monkeypatch, capsys, recorded):
    run_id, base = _submit(repo)
    (repo / "neighbour.txt").write_text("theirs\n", encoding="utf-8")
    neighbour = _commit(repo, "neighbour.txt")
    manifest = _stage(repo, run_id)
    assert manifest["head_sha"] == neighbour != base
    if not recorded:
        (repo / run_base_rel(run_id)).unlink()
    (repo / "pkg" / "x.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "pkg" / "test_x.py").write_text(
        "from pathlib import Path\n\n\ndef test_value():\n"
        "    assert Path(__file__).with_name('x.py').read_text(encoding='utf-8') == 'VALUE = 2\\n'\n",
        encoding="utf-8")

    legs = _legs(repo, tmp_path, monkeypatch, run_id, base, manifest)

    assert legs["verify"]["status"] == "pass" and legs["verify"]["tests_run"] > 0, legs["verify"]
    assert legs["reverify"]["status_before"] == "pass" and legs["reverify"]["tests_run"] > 0, legs["reverify"]
    assert "run_base_mismatch" not in json.dumps(legs)
    assert _halt(legs) is None
