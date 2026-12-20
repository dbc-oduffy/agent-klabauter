"""Incident pin: a multi-repo `asks` submission starts every repo's runs from one script at nesting depth one.

The runtime refuses `workflow()` from a child workflow. The multi-repo script used to start each per-repo launcher
through `workflow()`, and each launcher called `workflow()` again to start its runs. The harness executes scripts for
real: `workflow()` runs the named script as a child and throws the refusal when called from one."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests.test_submit_engine_ask_multi_ask_repo import (  # noqa: F401  (fixtures)
    _env,
    _Fanout,
    _Launch,
    _payload,
    repos,
)

NESTING = "nesting is limited to one level"

_HARNESS = """
const fs = require('fs');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const calls = [];
const parallel = async (thunks) => Promise.all(thunks.map((t) => t().catch(() => null)));
const agent = async () => ({});
async function runScript(path, args, depth) {
  const src = fs.readFileSync(path, 'utf8').replace(/^export const meta[^\\n]*\\n/, '');
  const workflow = async (spec) => {
    calls.push({ depth, scriptPath: spec.scriptPath });
    if (depth >= 1) throw new Error(process.argv[3]);
    return runScript(spec.scriptPath, spec.args, depth + 1);
  };
  return new AsyncFunction('workflow', 'parallel', 'agent', 'args', src)(workflow, parallel, agent, args);
}
runScript(process.argv[2], {}, 0).then(
  (out) => console.log(JSON.stringify({ out, calls })),
  (err) => console.log(JSON.stringify({ error: String(err && err.message), calls })),
);
"""


def _run(script: Path, tmp_path: Path) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path / "nesting-harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness), str(script), NESTING],
        capture_output=True, text=True, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout)


def _submit(repos, child_bodies: dict | None = None):
    """(entry script, repo a, repo b, run ids by repo) of a default two-repo asks submission; each run's script returns a canned value."""
    a, b, c = repos
    fan, launch = _Fanout(), _Launch()
    args = {
        "asks": [{"ask": "in a", "label": "ea", "repo": str(a)}, {"ask": "in b", "label": "eb", "repo": str(b)}],
        "cross_repo_approved": True,
    }
    out = mod.evaluate(_payload(c, args), emit=lambda *_a: {}, fanout=fan, launch=launch)
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow", out
    ids = {}
    for (_params, root), (_root, run_ids) in zip(fan.calls, launch.calls):
        ids[Path(root).resolve()] = run_ids
        for run_id in run_ids:
            body = (child_bodies or {}).get(run_id, f"return {{ done: {json.dumps(run_id)} }};")
            (Path(root) / "scratch" / "warp" / f"{run_id}.workflow.mjs").write_text(body + "\n", encoding="utf-8")
    entry = Path(out["hookSpecificOutput"]["updatedInput"]["scriptPath"])
    return entry, a, b, ids


def _by_repo(out: dict) -> dict:
    return {Path(l["repo"]).resolve(): l for l in out["launchers"]}


@pytest.mark.spawns_process
def test_a_two_repo_submission_starts_every_run_once_at_depth_zero(repos, tmp_path):
    entry, a, b, ids = _submit(repos)
    got = _run(entry, tmp_path)
    assert "error" not in got, got
    assert sorted(c["depth"] for c in got["calls"]) == [0, 0]
    assert sorted(Path(c["scriptPath"]).name for c in got["calls"]) == ["r0x0.workflow.mjs", "r1x0.workflow.mjs"]
    launchers = _by_repo(got["out"])
    assert set(launchers) == {a.resolve(), b.resolve()}
    for root, run_ids in ids.items():
        entry_for = launchers[root]
        assert entry_for["run_ids"] == run_ids and entry_for["parent_id"].startswith("ask-parent-")
        assert Path(entry_for["scriptPath"]).name == f"{entry_for['parent_id']}.launcher.workflow.mjs"
        assert [(r["run_id"], r["status"]) for r in entry_for["result"]["runs"]] == [(rid, "ok") for rid in run_ids]
    assert "halted_by" not in got["out"]


@pytest.mark.spawns_process
def test_the_launcher_files_stay_on_disk_for_reuse(repos):
    entry, a, b, _ids = _submit(repos)
    assert len(list((a / "scratch" / "warp").glob("*.launcher.workflow.mjs"))) == 1
    assert len(list((b / "scratch" / "warp").glob("*.launcher.workflow.mjs"))) == 1
    assert "workflow({ scriptPath: scriptPath })" in entry.read_text(encoding="utf-8")  # the run starts live in the shared body
    assert not re.search(r"parallel\(LAUNCHERS\.map\(\(scriptPath\) => \(\) => workflow\(", entry.read_text(encoding="utf-8"))


@pytest.mark.spawns_process
def test_a_child_that_throws_in_one_repo_leaves_the_other_repo_ok(repos, tmp_path):
    entry, a, b, ids = _submit(repos, {"r0x0": "throw new Error('child boom');"})
    got = _run(entry, tmp_path)
    launchers = _by_repo(got["out"])
    (bad,) = launchers[a.resolve()]["result"]["runs"]
    assert bad["status"] == "failed" and "child boom" in bad["error"]
    assert [r["status"] for r in launchers[b.resolve()]["result"]["runs"]] == ["ok"]


@pytest.mark.spawns_process
def test_a_repo_whose_whole_launch_throws_gives_a_failed_result_and_the_other_repo_stays_ok(repos, tmp_path):
    entry, a, b, _ids = _submit(repos)
    text = entry.read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith("const LAUNCHERS = "))
    literal = json.loads(line[len("const LAUNCHERS = "):].rstrip(";"))
    literal[1]["children"] = None
    broken = entry.with_name("broken-multi.workflow.mjs")
    broken.write_text(text.replace(line, "const LAUNCHERS = " + json.dumps(literal) + ";"), encoding="utf-8")
    got = _run(broken, tmp_path)
    assert "error" not in got, got
    first, second = got["out"]["launchers"]
    assert [r["status"] for r in first["result"]["runs"]] == ["ok"]
    assert second["result"]["status"] == "failed" and second["result"]["error"]
    assert second["run_ids"] == literal[1]["run_ids"]


@pytest.mark.spawns_process
def test_a_halted_child_sets_the_top_level_halted_by(repos, tmp_path):
    halt = "return { halted_by: { halted: 'stopped', exit_code: 1, committed: false } };"
    entry, a, b, _ids = _submit(repos, {"r1x0": halt})
    got = _run(entry, tmp_path)
    launchers = _by_repo(got["out"])
    assert [r["status"] for r in launchers[b.resolve()]["result"]["runs"]] == ["halted"]
    assert [r["status"] for r in launchers[a.resolve()]["result"]["runs"]] == ["ok"]
    assert got["out"]["halted_by"]["halted"] == "stopped"


@pytest.mark.spawns_process
def test_the_harness_refuses_the_old_shape_that_started_each_launcher_through_workflow(repos, tmp_path):
    entry, a, b, _ids = _submit(repos)
    launchers = sorted(p for r in (a, b) for p in (r / "scratch" / "warp").glob("*.launcher.workflow.mjs"))
    old = tmp_path / "old-shape.workflow.mjs"
    old.write_text(
        "export const meta = { name: 'old' }\n"
        f"const LAUNCHERS = {json.dumps([p.as_posix() for p in launchers])};\n"
        "const _settled = await parallel(LAUNCHERS.map((scriptPath) => () => workflow({ scriptPath: scriptPath })));\n"
        "return { settled: _settled };\n",
        encoding="utf-8",
    )
    got = _run(old, tmp_path)
    assert {c["depth"] for c in got["calls"]} == {0, 1}
    runs = [r for entry_result in got["out"]["settled"] for r in entry_result["runs"]]
    assert runs and all(r["status"] == "failed" and NESTING in r["error"] for r in runs)
