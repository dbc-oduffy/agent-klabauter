"""A guard denial's exact command and deny text reach the booked owed row and the typed halt, a target-only
marker is booked but incomplete, and the test commands a brief tells an executor are admitted by both guards."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import types
from pathlib import Path

import pytest

from coordinator_core.bash_guards import check_test_suite_invocation as suite
from coordinator_core.bash_guards import guard_heavy_command_admission as heavy
from coordinator_core.ops.dispatch_emit import emit, gate_owed
from coordinator_core.session import touch_record
from coordinator_core.win_portability import no_console_creationflags

_REPO = Path(__file__).resolve().parents[3]

PY_TARGET = "tests/batch_capture/test_ue_backend_missing_summary.py"
NODE_TARGET = (
    "tools/likeness-prototype/tests/test_pipeline_dense_gate.py::"
    "test_finish_accepts_a_not_applicable_judge_only_for_its_genuine_or_codeless_gate"
)
TS_TARGET = "control/server/src/headless/cli-severity.test.ts"
TARGETS = [PY_TARGET, NODE_TARGET, TS_TARGET]

_COMMAND = "python3 -m pytest tests/x.py"
_DENY = "BLOCKED: bare pytest is denied for a subagent"
_COMPLETE = f"gate-blocker: guard-denied: {_COMMAND} (check-test-suite-invocation): {_DENY}"
_TARGET_ONLY = f"gate-blocker: guard-denied: {PY_TARGET} (check-test-suite-invocation)"


def test_a_complete_marker_round_trips_command_guard_and_deny_text():
    detail = gate_owed.guard_denied_detail(_COMMAND, "check-test-suite-invocation", f"{_DENY}\nsecond line")
    line = gate_owed.report_line(gate_owed.KIND_GUARD_DENIED, detail)
    kind, rest = gate_owed.match(f"PARTIAL: r.md\n{line}\n")
    assert kind == gate_owed.KIND_GUARD_DENIED
    parsed = gate_owed.parse_guard_denied(rest)
    assert parsed == {
        "command": _COMMAND,
        "guard": "check-test-suite-invocation",
        "deny_text": f"{_DENY} second line",
        "complete": True,
    }


def test_a_target_only_marker_parses_but_is_incomplete():
    kind, rest = gate_owed.match(f"PARTIAL: r.md\n{_TARGET_ONLY}\n")
    assert kind == gate_owed.KIND_GUARD_DENIED
    parsed = gate_owed.parse_guard_denied(rest)
    assert parsed["command"] == PY_TARGET and parsed["deny_text"] == "" and parsed["complete"] is False


def test_a_live_witness_marker_needs_no_deny_text():
    parsed = gate_owed.parse_guard_denied(": an installed-CLI replay (live-witness)")
    assert parsed["complete"] is True and parsed["guard"] == "live-witness"


def test_a_detail_naming_no_guard_is_not_a_denial():
    assert gate_owed.parse_guard_denied(": pytest owed to coordinator:test-runner") is None


def test_the_row_return_contract_asks_for_command_guard_and_deny_text():
    clause = emit._GUARD_DENIED_VERIFICATION_CLAUSE
    assert "gate-blocker: guard-denied: <command> (<guard>): <deny text>" in clause


_HARNESS = r"""
(async () => {
  const _incompleteChunks = [], _blockedChunks = [], _unansweredBriefs = [], _stoppedBy = [],
    _notStarted = [], _verifications = [], _landed = {};
  const _gateOwed = {}, _chunkReason = {};
  let _halted = null, _haltedByHold = false;
  const _rowPlan = {};
  const _haltedPlans = new Set(), _haltedPlanReasons = new Map();
  const _ROW_VERIFY_SCHEMA = {};
  const _runId = 'run-1', _sizingRel = 's.yaml';
  const agent = () => { throw new Error('no agent'); };
  const log = () => {};
%(helper)s
  const run = (id, reply) => async () => reply;
  const _rows = {};
  _rows.B = _runRow('B', [], null, run('B', %(reply)s));
  _rows.E = _runRow('E', [], null, run('E', 'BLOCKED: held'));
  _rows.D = _runRow('D', [_rows.B, _rows.E], null, run('D', 'DONE: D'));
  for (const id of Object.keys(_rows)) await _rows[id];
  const _reason = _heldDependentsReason();
  if (_reason) { _halted = _reason; _haltedByHold = true; }
%(record)s
  console.log(JSON.stringify({ owed: _gateOwed, halted: _halted }));
})();
"""


def _go(reply: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _HARNESS % {
        "helper": emit._run_row_helper_js(),
        "record": emit._held_halt_record_js(),
        "reply": json.dumps(reply),
    }
    proc = subprocess.run(
        [node, "-"], input=script, capture_output=True, text=True, encoding="utf-8", timeout=60,
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.spawns_process
def test_the_halt_carries_the_denied_command_and_deny_text():
    out = _go(f"PARTIAL: source done\n{_COMPLETE}\n")
    assert out["owed"]["B"] == _COMPLETE
    denial = out["halted"]["guard_denials"]["B"]
    assert denial["command"] == _COMMAND
    assert denial["guard"] == "check-test-suite-invocation"
    assert denial["deny_text"] == _DENY
    assert denial["complete"] is True


@pytest.mark.spawns_process
def test_a_target_only_marker_is_booked_and_the_halt_flags_it_incomplete():
    out = _go(f"PARTIAL: source done\n{_TARGET_ONLY}\n")
    assert out["owed"]["B"] == _TARGET_ONLY
    denial = out["halted"]["guard_denials"]["B"]
    assert denial["complete"] is False and denial["deny_text"] == ""


@pytest.mark.spawns_process
def test_a_halt_with_no_guard_denial_carries_no_denial_record():
    out = _go("PARTIAL: source done\ngate-blocker: outside-footprint: peer WIP\n")
    assert "guard_denials" not in out["halted"]


_RUN_TRANSCRIPT = "projects/p/sess/subagents/workflows/wf_abc/agent-a1.jsonl"
_AD_HOC_TRANSCRIPT = "projects/p/sess/subagents/agent-a1.jsonl"


@pytest.fixture
def healthy_box(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(heavy, "_read_config", lambda: {"heavy_admission.free_ram_floor_mb": "4096"})
    monkeypatch.setattr(
        heavy, "_read_available", lambda: types.SimpleNamespace(trusted=True, avail_mb=32000, source="t")
    )
    monkeypatch.setattr(heavy, "_read_box_hold", lambda: None)
    monkeypatch.setattr(heavy, "_append_log", lambda *a, **k: None)
    monkeypatch.setattr(
        touch_record,
        "project_live_claims",
        lambda *a, **k: touch_record.TouchProjection(claims={}, degraded=False),
    )
    return tmp_path


def _payload(repo, command, transcript):
    return {
        "tool_name": "Bash",
        "session_id": "sess-A",
        "agent_id": "a1",
        "agent_type": "coordinator:executor",
        "cwd": str(repo),
        "transcript_path": transcript,
        "tool_input": {"command": command},
    }


def _denied(result) -> bool:
    return result is not None and getattr(result, "verdict_kind", None) == "deny"


def _first_code_span(text: str) -> str:
    return re.search(r"`([^`]+)`", text).group(1)


def _told_commands() -> dict:
    return {
        "row test clause": _first_code_span(emit._launcher_run_clause(TARGETS, _REPO)),
        "owed build gate": emit._owed_pytest_gate_command(TARGETS, _REPO),
        "seam template": _first_code_span(emit._launcher_template_clause(_REPO)).replace("<test path>", PY_TARGET),
        "vitest": f"pnpm --dir control/server vitest run --maxWorkers=2 {TS_TARGET.split('control/server/')[1]}",
    }


@pytest.mark.parametrize("transcript", [_RUN_TRANSCRIPT, _AD_HOC_TRANSCRIPT])
@pytest.mark.parametrize("name", sorted(_told_commands()))
def test_a_told_test_command_is_admitted_by_both_guards_for_an_executor(healthy_box, name, transcript):
    payload = _payload(healthy_box, _told_commands()[name], transcript)
    assert not _denied(suite.check(payload)), name
    assert not _denied(heavy.check(payload)), name


def test_the_told_launcher_command_names_every_target_literally():
    command = _told_commands()["row test clause"]
    for target in TARGETS:
        assert command.count(target) == 2
    assert "$" not in command


@pytest.mark.parametrize(
    "command",
    [
        f"python3 -m pytest {PY_TARGET}",
        "python3 -m pytest tests/batch_capture/",
        f"python3 -m pytest {NODE_TARGET}",
    ],
)
def test_the_suite_guard_still_acts_on_a_bare_pytest_run(healthy_box, command):
    assert suite.check(_payload(healthy_box, command, _AD_HOC_TRANSCRIPT)) is not None


def test_the_heavy_guard_still_denies_an_uncapped_npx_vitest(healthy_box):
    command = f"npx vitest run {TS_TARGET}"
    assert _denied(heavy.check(_payload(healthy_box, command, _AD_HOC_TRANSCRIPT)))
