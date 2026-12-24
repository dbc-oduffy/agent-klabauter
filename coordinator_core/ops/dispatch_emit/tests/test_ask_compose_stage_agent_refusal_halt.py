"""A stage agent's tool denial ends in a durable `stage_agent_refused` halt, never an uncaught throw."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path, PurePath

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire, run_terminality
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import (
    HALT_STAGE_AGENT_REFUSED,
    HALT_USAGE_LIMIT,
    compose_ask_script,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import _BLITZ_FN
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.session.record_homes import record_path

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_DENIAL = "PreToolUse hook denied StructuredOutput"
_LIMIT = "You've hit your weekly limit - resets Nov 17, 3am (Europe/London)"

_PROGRAM = """
import fs from 'node:fs';
import {pathToFileURL} from 'node:url';
const input = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const {executeWorkflow} = await import(pathToFileURL(input.runtime));
const calls = [], prompts = {};
let result = null, thrown = null;
try {
  result = await executeWorkflow(fs.readFileSync(input.script, 'utf8'), (p, o) => {
    calls.push(o.label);
    prompts[o.label] = p;
    if (o.label === 'halt-commit') return {committed: false};
    throw new Error(input.message);
  }, () => {}, input.args, {depth: 0, cwd: input.root, scriptPath: input.script});
} catch (e) { thrown = String(e && e.message || e); }
console.log(JSON.stringify({calls, prompts, result, thrown}));
"""


@pytest.fixture(autouse=True)
def _readable_composed_script(monkeypatch: pytest.MonkeyPatch) -> None:
    """The assertions read the composed script's formatted text, which the composer minifies past its byte ceiling."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


def _compose(monkeypatch, root: Path, token: bool) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return compose_ask_script(
        **({"in_run_commit": True, "script_path": "x.mjs"} if token else {}),
        repo_root=str(root),
        prompt=None,
        sizing_rel=REL,
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        **REVIEW_KW,
    )


def _drive(monkeypatch, tmp_path: Path, message: str, token: bool = False) -> dict:
    (tmp_path / ".git").mkdir(exist_ok=True)
    _put(tmp_path, tshirt="S", accepted=ACCEPTED)
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    script = tmp_path / "ask.workflow.mjs"
    script.write_text(_compose(monkeypatch, tmp_path, token), encoding="utf-8")
    program = tmp_path / "drive.mjs"
    program.write_text(_PROGRAM, encoding="utf-8")
    data = tmp_path / "input.json"
    data.write_text(json.dumps({
        "runtime": str(Path(headless.__file__).with_name("runtime.mjs")),
        "script": str(script), "root": str(tmp_path), "message": message,
        "args": {"runToken": "a" * 32} if token else {},
    }), encoding="utf-8")
    proc = subprocess.run(
        [node, str(program), str(data)], capture_output=True, text=True, timeout=60, cwd=tmp_path,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_stage_agent_denial_halts_stage_agent_refused_with_next_action(monkeypatch, repo):
    out = _drive(monkeypatch, repo, _DENIAL)

    assert out["thrown"] is None, out
    halted = out["result"]["halted_by"]
    assert halted["halted"] == HALT_STAGE_AGENT_REFUSED
    assert _DENIAL in halted["detail"]
    na = halted["next_action"]
    assert na and _DENIAL in json.dumps(na)
    assert out["calls"] and "gate" not in out["calls"]


def test_stage_agent_denial_with_run_token_writes_the_halt_record(monkeypatch, repo):
    out = _drive(monkeypatch, repo, _DENIAL, token=True)

    assert out["thrown"] is None, out
    assert out["result"]["halted_by"]["halted"] == HALT_STAGE_AGENT_REFUSED
    assert out["calls"][-1] == "halt-commit" and "gate" not in out["calls"], out["calls"]
    assert out["result"]["halt_commit"] == {"committed": False}


def test_stage_agent_usage_limit_still_halts_usage_limit(monkeypatch, repo):
    out = _drive(monkeypatch, repo, _LIMIT)

    assert out["thrown"] is None, out
    assert out["result"]["halted_by"]["halted"] == HALT_USAGE_LIMIT


def test_stage_agent_refused_is_terminal_not_resumable_and_never_replanned(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run

    marker = {"status": halted_run.STATUS_HALTED, "halted": HALT_STAGE_AGENT_REFUSED}
    reply = run_terminality._classify_marker(tmp_path, "r1", marker)
    assert reply["terminal"] is True and reply["resumable"] is False
    assert run_terminality._classify_marker(tmp_path, "r1", {**marker, "halted": HALT_USAGE_LIMIT})["resumable"] is True
    assert HALT_STAGE_AGENT_REFUSED in halt_refire.NO_REPLAN_HALTS
    assert HALT_USAGE_LIMIT in halt_refire.NO_REPLAN_HALTS
    assert halt_refire.HALT_STAGE_AGENT_REFUSED == HALT_STAGE_AGENT_REFUSED


_NULL_PROGRAM = """
const fs = require('node:fs');
const input = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
let _halted = null;
const _runId = 'run-1';
const _cancelCheck = async () => false;
eval(input.helper + `
(async () => {
  const replies = input.replies.slice();
  let calls = 0;
  const out = await _execRetryNull('C1', async () => { calls++; return replies.shift(); });
  console.log(JSON.stringify({out, calls, halted: _halted}));
})();`);
"""


def _drive_null(tmp_path: Path, replies: list) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = tmp_path / "null.cjs"
    program.write_text(_NULL_PROGRAM, encoding="utf-8")
    data = tmp_path / "null.json"
    data.write_text(json.dumps({"helper": ask_compose._EXEC_NULL_REPLY_JS, "replies": replies}), encoding="utf-8")
    proc = subprocess.run(
        [node, str(program), str(data)], capture_output=True, text=True, timeout=60, cwd=tmp_path,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("empty", [None, "", "  \n"])
def test_executor_null_or_empty_reply_twice_halts_executor_null_reply(tmp_path, empty):
    out = _drive_null(tmp_path, [empty, empty])

    assert out["calls"] == 2
    assert out["out"].startswith("BLOCKED:")
    halted = out["halted"]
    assert halted["halted"] == ask_compose.HALT_EXECUTOR_NULL_REPLY == "executor_null_reply"
    assert halted["halted"] != HALT_STAGE_AGENT_REFUSED
    blob = json.dumps(halted).lower()
    assert "permission denied" not in blob and "refused:" not in blob


def test_executor_null_reply_then_real_reply_retries_once_without_halting(tmp_path):
    out = _drive_null(tmp_path, [None, "DONE: C1"])

    assert out["calls"] == 2 and out["out"] == "DONE: C1" and out["halted"] is None


def test_executor_real_reply_is_not_retried(tmp_path):
    out = _drive_null(tmp_path, ["DONE: C1", "DONE: C1"])

    assert out["calls"] == 1 and out["halted"] is None


def test_composed_executor_row_runs_through_the_null_retry(monkeypatch, repo):
    script = _compose(monkeypatch, repo, False)

    assert "_execRetryNull(r.id, () => _placeLeg('executor'" in script


def test_executor_null_reply_is_mechanical_not_irreversible():
    from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc

    assert hrc.HALT_REMEDY["executor_null_reply"][0] == hrc.MECHANICAL
    assert "executor_null_reply" not in hrc.IRREVERSIBLE_KINDS
    assert hrc.HALT_REMEDY["stage_agent_refused"][0] == hrc.DECISION
