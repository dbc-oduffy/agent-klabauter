"""
coordinator_core.ops.dispatch_emit.tests.test_grind_co_file_rows_one_commit

Purpose: end-to-end pin that several grind rows declaring one shared file land in ONE terminal-commit params
payload, with no ``overlap-deferred`` or ``entangled`` hand-back.

The emitted script (default arguments, the one the queue emitter fires) runs under node with stubbed agent
legs: triage declares the same file for every row, each fix leg reports editing it, and the commit leg records
the prompt it was handed.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.queue_select import Manifest, ManifestEntry
from coordinator_core.tests.git_seed import seeded_repo

from .test_grind_compose import _FIXTURE_PROFILE_DIR, _compose

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_REPO_ROOT = Path(__file__).resolve().parents[4]
_RUN_ID = "20261208T000000Z"
_SHARED_FILE = "shared_target.py"
_ROW_IDS = ("row0", "row1", "row2")

_HARNESS_JS = r"""
import fs from 'node:fs';
const [,, scriptPath, sharedFile] = process.argv;
const src = fs.readFileSync(scriptPath, 'utf8').replace(/\r\n/g, '\n').replace(/export const meta = \{[\s\S]*?\n\};\n/, '');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const rowIdsIn = (prompt) => [...new Set([...prompt.matchAll(/"row_id":"(row\d+)"/g)].map((m) => m[1]))];
const commits = [];
const fixes = [];
const reply = async (opts, prompt) => {
  const label = opts.label || '';
  const rows = rowIdsIn(prompt);
  if (label === 'triage') {
    return { rows: rows.map((r) => ({ row: r, verdict: 'confirmed-bug', tshirt_size: 'S', has_tradeoff: false, evidence: 'e', fix_plan: 'p', declared_files: [sharedFile] })), stale: [] };
  }
  if (label === 'fix') { fixes.push(/row\d+/.exec(prompt)[0]); return { outcome: 'done', touched_files: [sharedFile] }; }
  if (label.startsWith('verify')) {
    const failRow = process.env.FAIL_ROW;
    if (failRow && /row\d+/.exec(prompt) && /row\d+/.exec(prompt)[0] === failRow) {
      await new Promise((resolve) => setTimeout(resolve, 600));
      return { outcome: 'fail', reason: 'bad', exit_code: 1, output: {}, undo: { outcome: 'undone' } };
    }
    return { outcome: 'pass', exit_code: 0, output: {}, undo: { outcome: 'undone' } };
  }
  if (label === 'commit') {
    commits.push({ prompt, rows });
    return { committed: true, sha: 'abc123', already_landed: true, rows: rows.map((r) => ({ row_id: r, outcome: 'settled', sha: 'abc123' })), unlanded: [] };
  }
  return {};
};
const agent = (prompt, opts = {}) => reply(opts, prompt);
const budget = { spent: () => 0, remaining: () => null, total: null };
const fn = new AsyncFunction('args', 'agent', 'phase', 'log', 'budget', 'parallel', src);
const result = await fn(
  { run_stamp: process.env.RUN_ID, script_path: 'x.mjs', profile_dir: process.env.PROFILE_DIR, repo_root: process.env.REPO_ROOT, run_token: 'tok' },
  agent, () => {}, () => {}, budget, async (xs) => Promise.all(xs),
);
console.log('RESULT ' + JSON.stringify({ commits, fixes, result: result === undefined ? null : result }));
"""


def _three_row_manifest() -> Manifest:
    entries = tuple(
        ManifestEntry(row_id=rid, path=f"state/bug-backlog/{rid}.yaml", digest=f"{i:064x}", batch_key="P0")
        for i, rid in enumerate(_ROW_IDS)
    )
    return Manifest(entries=entries, batch_sizes={"P0": 4}, source=None, digest="deadbeef")


def _run_grind(tmp_path: Path, fail_row: str = "") -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node absent")
    repo = tmp_path / "repo"
    repo.mkdir()
    seeded_repo(repo, readme="x")
    (repo / "state" / "bug-backlog").mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "grind.mjs").write_bytes(_compose(manifest=_three_row_manifest()).encode("utf-8"))
    (scratch / "harness.mjs").write_bytes(_HARNESS_JS.encode("utf-8"))
    env = {
        **os.environ,
        "RUN_ID": _RUN_ID, "PROFILE_DIR": str(_FIXTURE_PROFILE_DIR), "REPO_ROOT": repo.as_posix(),
        "PYTHONPATH": str(_REPO_ROOT), "PYTHONIOENCODING": "utf-8", "FAIL_ROW": fail_row,
    }
    proc = subprocess.run(
        [node, str(scratch / "harness.mjs"), str(scratch / "grind.mjs"), _SHARED_FILE],
        capture_output=True, text=True, encoding="utf-8", check=False, timeout=120, cwd=str(repo), env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.rsplit("RESULT ", 1)[1])


def test_three_rows_sharing_one_file_land_in_one_terminal_commit_with_no_hand_back(tmp_path):
    seen = _run_grind(tmp_path)

    assert sorted(seen["fixes"]) == list(_ROW_IDS), seen["fixes"]
    assert len(seen["commits"]) == 1, seen["commits"]
    commit = seen["commits"][0]
    assert sorted(commit["rows"]) == list(_ROW_IDS)
    assert "overlap-deferred" not in commit["prompt"]
    assert "entangled" not in commit["prompt"]
    assert "overlap-deferred" not in json.dumps(seen["result"])
    assert "entangled" not in json.dumps(seen["result"])


def test_the_run_record_lands_from_the_script_result_without_a_transcript_read(tmp_path, monkeypatch):
    from coordinator_core.backlog_grind_assemble import grind_rows
    from coordinator_core.ops.dispatch_emit import grind_bookkeep

    def _no_transcript(*_a, **_k):
        raise AssertionError("the run record must not be read from a transcript")

    monkeypatch.setattr(grind_rows, "_record_token_from_transcript", _no_transcript)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-co-file")
    seen = _run_grind(tmp_path)
    result = seen["result"]
    repo = tmp_path / "repo"
    record_file = repo / "state" / "queue-grind" / "fixture" / "runs" / f"{_RUN_ID}.json"
    assert result["run_record"]["run_id"] == _RUN_ID and not record_file.exists()

    notification = json.dumps({
        "message": "<task-notification><status>completed</status><result>" + json.dumps(result) + "</result></task-notification>"
    })
    (action,) = grind_bookkeep.completed_next_actions(notification)
    assert action["params"]["record"] == result["run_record"]
    out = grind_bookkeep.run_next_action(action)

    assert not out.get("error"), out
    landed = json.loads(record_file.read_text(encoding="utf-8"))
    assert {k: v for k, v in landed.items() if k not in ("usage", "usage_reason")} == result["run_record"]


def test_a_rejected_co_file_row_hands_its_queued_peers_back_entangled_not_reverts_them(tmp_path):
    seen = _run_grind(tmp_path, fail_row="row2")
    body = json.dumps(seen["result"])

    assert "rejected-after-retry" in body, body[:2000]
    assert "a co-file row's undo would revert paths this row queued" in body, body[:2000]
    assert "entangled" in body
