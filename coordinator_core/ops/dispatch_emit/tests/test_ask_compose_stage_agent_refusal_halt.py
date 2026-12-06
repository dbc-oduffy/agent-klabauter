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


def test_stage_agent_refused_is_terminal_not_resumable_and_never_replanned():
    from coordinator_core.ops.dispatch_emit import halted_run

    marker = {"status": halted_run.STATUS_HALTED, "halted": HALT_STAGE_AGENT_REFUSED}
    reply = run_terminality._classify_marker("r1", marker)
    assert reply["terminal"] is True and reply["resumable"] is False
    assert run_terminality._classify_marker("r1", {**marker, "halted": HALT_USAGE_LIMIT})["resumable"] is True
    assert HALT_STAGE_AGENT_REFUSED in halt_refire.NO_REPLAN_HALTS
    assert HALT_USAGE_LIMIT in halt_refire.NO_REPLAN_HALTS
    assert halt_refire.HALT_STAGE_AGENT_REFUSED == HALT_STAGE_AGENT_REFUSED
