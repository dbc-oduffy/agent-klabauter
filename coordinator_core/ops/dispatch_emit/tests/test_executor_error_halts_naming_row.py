"""A row whose executor throws or answers nothing halts the run naming the row and the error."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_HALT_OPEN = "  let _stoppedRows = [];\n"
_HALT_CLOSE = "  if (_halted && typeof _halted !== 'object') { _halted = { halted: "
_NEXT_ACTION_OPEN = "  if (_halted && typeof _halted === 'object' && !_halted.next_action"
_NEXT_ACTION_CLOSE = "{ _halted.next_action = _nextAction; }"

_HARNESS = r"""
(async () => {
  const log = () => {};
  const agent = () => { throw new Error('no agent'); };
%(helper)s
  let reviewPrepCalls = 0;
  const calls = [];
  const ok = (id) => async () => { calls.push(id); return 'DONE: ' + id; };
  const _rows = {};
  %(rows)s
  const results = {};
  for (const id of Object.keys(_rows)) results[id] = await _rows[id];
  if (!_halted) reviewPrepCalls++;
  console.log(JSON.stringify({
    calls, results, halted: _halted, reviewPrepCalls, stoppedBy: _stoppedBy,
    blocked: _blockedChunks, notStarted: _notStarted, reason: _chunkReason, meta: _rowFailMeta,
  }));
})();
"""


def _go(rows):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "-"], input=_HARNESS % {"helper": ask_compose._row_runner_js(), "rows": rows},
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_throwing_executor_halts_naming_row_and_error_before_review_prep():
    out = _go(
        "_rows.C1 = _runRow('C1', [], null, async () => { throw new Error('unknown agent type example-game-repo:ue-x'); });"
    )
    assert "C1" in out["halted"] and "unknown agent type example-game-repo:ue-x" in out["halted"]
    assert out["stoppedBy"] == ["C1"] and out["blocked"] == ["C1"]
    assert out["reviewPrepCalls"] == 0


@pytest.mark.parametrize("empty", ["null", "undefined"])
def test_executor_with_no_result_halts_naming_row(empty):
    out = _go(f"_rows.C1 = _runRow('C1', [], null, async () => {empty});")
    assert "C1" in out["halted"] and "no result" in out["halted"]
    assert out["reviewPrepCalls"] == 0


def test_dependent_of_failed_row_is_not_started():
    out = _go(
        "_rows.A = _runRow('A', [], null, async () => { throw new Error('boom'); });"
        "_rows.B = _runRow('B', [_rows.A], null, ok('B'));"
    )
    assert out["calls"] == [] and "B" in out["notStarted"]
    assert "A" in out["halted"] and "boom" in out["halted"]


def test_done_row_does_not_halt_and_review_prep_runs():
    out = _go("_rows.C1 = _runRow('C1', [], null, ok('C1'));")
    assert out["halted"] is None and out["stoppedBy"] == []
    assert out["reviewPrepCalls"] == 1
    assert out["meta"] == {}


_AGENT_FAILED = "AgentFailed: codex agent exited 1; see D:/runs/x/agents/11/stderr.txt"


def test_row_fail_meta_names_the_runrow_id_and_the_spawn_index_separately():
    out = _go(f"_rows.C9 = _runRow('C9', [], null, async () => {{ throw new Error({json.dumps(_AGENT_FAILED)}); }});")
    meta = out["meta"]["C9"]
    assert meta["row"] == "C9" and meta["agent_index"] == 11
    assert "agents/11/stderr.txt" in meta["error"] and meta["reason"] == out["halted"]
    assert "executor error on row C9" in out["halted"]


def test_error_without_an_agent_dir_has_a_null_agent_index_and_no_result_has_no_error():
    out = _go("_rows.C1 = _runRow('C1', [], null, async () => { throw new Error('boom'); });")
    assert out["meta"]["C1"]["agent_index"] is None and out["meta"]["C1"]["row"] == "C1"
    out = _go("_rows.C2 = _runRow('C2', [], null, async () => null);")
    assert out["meta"]["C2"]["error"] is None and out["meta"]["C2"]["agent_index"] is None


def test_a_row_named_in_the_error_text_is_never_taken_for_the_failing_row():
    err = "AgentFailed: codex agent exited 1; see D:/runs/x/agents/3/stderr.txt C13 scratch test path"
    out = _go(f"_rows.C9 = _runRow('C9', [], null, async () => {{ throw new Error({json.dumps(err)}); }});")
    assert out["meta"]["C9"]["row"] == "C9" and "C13" not in out["meta"]
    assert out["meta"]["C9"]["agent_index"] == 3


def _compose_halt(monkeypatch, meta: dict, stopped: list, halted: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    script = compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        in_run_commit=True, **REVIEW_KW,
    )
    start = script.index(_HALT_OPEN)
    end = script.index("\n", script.index(_HALT_CLOSE, start))
    wrap = script[start:end]
    na = script.index(_NEXT_ACTION_OPEN)
    tail = script[na : script.index(_NEXT_ACTION_CLOSE, na) + len(_NEXT_ACTION_CLOSE)]
    prog = (
        "(async () => {\n"
        f"const _stoppedBy = {json.dumps(stopped)}; const _haltedByHold = false; const _stoppedText = {{}};\n"
        f"const _rowFailMeta = {json.dumps(meta)};\n"
        f"let _halted = {json.dumps(halted)}; let _consumedReturns = {{}}; const _rows = {{}};\n"
        "const _sizingRel = 's.yaml', _runId = 'r'; const _nextAction = { route: 'refire' };\n"
        + ask_compose._usage_limit_helper_js()
        + "\n"
        + wrap
        + "\n"
        + tail
        + "\nconsole.log(JSON.stringify({ halted: _halted }));\n})();"
    )
    proc = subprocess.run(
        [node, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags()
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.splitlines()[-1])["halted"]


def test_the_halt_object_of_a_failed_row_is_executor_error_with_row_agent_index_and_next_action(monkeypatch):
    reason = "executor error on row C9: " + _AGENT_FAILED
    meta = {"C9": {"row": "C9", "agent_index": 11, "error": _AGENT_FAILED, "reason": reason}}
    h = _compose_halt(monkeypatch, meta, ["C9"], reason)
    assert h["halted"] == ask_compose.HALT_EXECUTOR_ERROR == "executor_error"
    assert h["row"] == "C9" and h["agent_index"] == 11 and h["error"] == _AGENT_FAILED
    assert h["reason"] == reason and h["stopped_rows"] == ["C9"]
    assert h["next_action"] == {"route": "refire"}


def test_a_stop_rule_halt_without_failure_meta_stays_stop_rule(monkeypatch):
    h = _compose_halt(monkeypatch, {}, ["C1"], "C1")
    assert h["halted"] == "stop_rule" and "row" not in h and "agent_index" not in h
    assert h["next_action"] == {"route": "refire"}
    other = {"C9": {"row": "C9", "agent_index": 2, "error": "x", "reason": "executor error on row C9: x"}}
    assert _compose_halt(monkeypatch, other, ["C1"], "C1")["halted"] == "stop_rule"
