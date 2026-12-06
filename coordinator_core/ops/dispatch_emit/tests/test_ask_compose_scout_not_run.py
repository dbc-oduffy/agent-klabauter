"""ask_compose: a scout that never ran sizing-assemble is a named refusal; every gate halt carries a reason."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.warp_fire import fire_command
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _stub_wrap(text):
    return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]


def _compose(**over) -> str:
    kw = dict(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=_stub_wrap, plan_blitz_text="stub", **REVIEW_KW,
    )
    kw.update(over)
    return compose_ask_script(**kw)


def _line(script: str, marker: str) -> str:
    return next(ln for ln in script.splitlines() if marker in ln)


def _decision_lines(script: str) -> list[str]:
    """The parse helper, the decision assignment, the did-not-run check, the sizing-file probe and the
    halt, in composed order."""
    return [_line(script, m) for m in (_PARSE_MARK, _ASSIGN_MARK, _NOT_RUN_MARK, _PROBE_MARK, _HALT_MARK)]


def _run(lines: list[str], setup: str, tmp_path, sizing_present: bool = False) -> dict:
    """Runs `lines` with `agent` stubbed as the sizing-file probe answering `sizing_present`."""
    if not shutil.which("node"):
        pytest.skip("node not installed")
    stub = (
        f"const agent = async () => ({{ present: {json.dumps(sizing_present)} }}); "
        "const _hostGateOwner = () => false; "
        "const _PFC1 = ''; const _sizingPath = 'REPO/state/sizings/x.yaml'; "
        "const _refireCmd = () => 'Workflow({name: \"coordinator:engine-ask\", args: {\"sizing\": \"s.yaml\"}})';"
    )
    prog = (
        stub + "\n(async () => {\n" + setup + "\n" + "\n".join(lines)
        + "\nconsole.log(JSON.stringify(_halted));\n})();\n"
    )
    f = tmp_path / "t.js"
    f.write_text(prog, encoding="utf-8")
    out = subprocess.run(
        ["node", str(f)], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    return json.loads(out)


_PARSE_MARK = "const _try = "
_ASSIGN_MARK = "_decision = _parseDecision("
_NOT_RUN_MARK = "_decision === null"
_PROBE_MARK = "const _sizingOnDisk = "
_HALT_MARK = "if (_assembleUnproven && !_sizingOnDisk)"
_GATE_MARK = "if (_gate.halt || !_gate.arm)"


def test_scout_not_run_check_is_composed_after_the_decision_parse() -> None:
    script = _compose()
    assert script.index(_PARSE_MARK) < script.index(_ASSIGN_MARK) < script.index(_NOT_RUN_MARK) < script.index("const _pmExit")
    assert "sizing-assemble did not run" in script


@pytest.mark.spawns_process
@pytest.mark.parametrize("stdout", ["not run", "", "[1, 2]", '{"no_route": true}'])
def test_exit_zero_with_a_non_decision_stdout_halts_with_a_named_refusal(stdout, tmp_path: Path) -> None:
    script = _compose()
    setup = (
        "let _halted = null; let _decision = null; const _runId = 'run-1';\n"
        f"const _scouted = {{ exit_code: 0, stdout: {json.dumps(stdout)}, stderr: '' }};"
    )
    halted = _run(_decision_lines(script), setup, tmp_path)
    assert halted["halted"] == "refusal"
    assert "sizing-assemble did not run" in halted["reason"]
    assert halted["reason"].startswith("scout failure:")
    assert halted["detail"] == stdout.strip()
    assert halted["run_id"] == "run-1"


@pytest.mark.spawns_process
def test_a_paraphrased_stdout_with_the_sizing_on_disk_does_not_halt(tmp_path: Path) -> None:
    """Run 6467a3: the scout wrote the sizing, then replied with a summary line, not the decision."""
    script = _compose()
    setup = (
        "let _halted = null; let _decision = null; const _runId = 'run-1';\n"
        "const _scouted = { exit_code: 0, stdout: 'sizing-assemble exit 0: route=plan, tshirt=M', stderr: '', sizing_present: true };"
    )
    assert _run(_decision_lines(script), setup, tmp_path, sizing_present=True) is None


@pytest.mark.spawns_process
def test_the_scout_failure_detail_leads_with_stdout_over_stderr(tmp_path: Path) -> None:
    script = _compose()
    setup = (
        "let _halted = null; let _decision = null; const _runId = 'run-1';\n"
        "const _scouted = { exit_code: 0, stdout: 'I could not run it', stderr: 'E'.repeat(700) };"
    )
    halted = _run(_decision_lines(script), setup, tmp_path)
    assert halted["detail"].startswith("I could not run it\n")
    assert len(halted["detail"]) == 600


@pytest.mark.spawns_process
def test_exit_zero_with_a_real_decision_does_not_halt(tmp_path: Path) -> None:
    script = _compose()
    decision = json.dumps({"route": "plan"}, indent=2) + "\nderived 1 row\n"
    setup = (
        "let _halted = null; let _decision = null; const _runId = 'run-1';\n"
        f"const _scouted = {{ exit_code: 0, stdout: {json.dumps(decision)}, stderr: '' }};"
    )
    assert _run(_decision_lines(script), setup, tmp_path) is None


@pytest.mark.spawns_process
@pytest.mark.parametrize("gate", ["arm: 's', halt: null", "arm: null, halt: { kind: 'room' }"])
def test_an_abridged_stdout_with_a_gate_reply_does_not_halt(gate, tmp_path: Path) -> None:
    # The scout summarised assemble's stdout; the gate reply proves the sizing was on disk.
    script = _compose()
    setup = (
        "let _halted = null; let _decision = null; const _runId = 'run-1';\n"
        f"const _scouted = {{ exit_code: 0, stdout: 'route spec-dispatch, tshirt S (abridged)', stderr: '', {gate} }};"
    )
    assert _run(_decision_lines(script), setup, tmp_path) is None


@pytest.mark.spawns_process
@pytest.mark.parametrize("sized_in_run", [True, False])
@pytest.mark.parametrize(
    "gate, expect",
    [
        ({"arm": None, "halt": None}, "no arm and no halt; resume to re-run the gate: "),
        ({"arm": None, "halt": {"kind": "room"}}, "the gate halted (room) without a reason"),
        ({"arm": None, "halt": {"kind": "room", "reason": "no room"}}, "no room"),
    ],
)
def test_every_gate_halt_carries_a_non_empty_reason(gate, expect, sized_in_run, tmp_path: Path) -> None:
    script = _compose() if sized_in_run else _compose(prompt=None, sizing_rel="state/sizings/x.yaml")
    setup = (
        "let _halted = null; const _runId = 'run-1'; const _sizingRel = 's.yaml'; const _pmExit = null;\n"
        "const _scouted = { stdout: 'not run' };\n"
        f"let _gate = {json.dumps(gate)};"
    )
    halted = _run([_line(script, _GATE_MARK)], setup, tmp_path)
    assert halted["reason"].strip() and expect in halted["reason"]
    assert halted["halted"] == (gate["halt"] or {}).get("kind", "refusal")


_RERUN_CLAUSE = "run the same gate command once more and return that second reply in its place"


def _use_position(script: str, needle: str) -> int:
    """Where `needle` is used: a shared `_BBn` body-block declaration sorts by name, not by use, so a needle
    inside one counts at its first reference outside the declarations."""
    decls = re.findall(r"^const (_BB\d+) = `(.*)`;$", script, flags=re.M)
    body = re.sub(r"^const _BB\d+ = `.*`;$", "", script, flags=re.M)
    hits = [body.find(needle)] + [m.start() for n, text in decls if needle in text for m in re.finditer(rf"\b{n}\b", body)]
    return min(h for h in hits if h >= 0)


def test_the_gate_rerun_is_the_scouts_closing_act_not_a_leg_of_its_own() -> None:
    script = _compose()
    assert "gate-recover" not in script and "_regate" not in script
    assert _use_position(script, "dispatch.ask_gate") < _use_position(script, _RERUN_CLAUSE)


def test_the_rerun_is_scouted_only_when_sized_in_run() -> None:
    assert _RERUN_CLAUSE not in _compose(prompt=None, sizing_rel="state/sizings/x.yaml")


def test_an_empty_gate_reply_after_the_rerun_still_halts_as_a_refusal(tmp_path: Path) -> None:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    script = _compose()
    setup = (
        "let _halted = null; const _runId = 'run-1'; const _sizingRel = 's.yaml'; const _pmExit = null;\n"
        "const _scouted = { stdout: 'x' };\n"
        "let _gate = { arm: null, halt: null };"
    )
    halted = _run([_line(script, _GATE_MARK)], setup, tmp_path)
    assert halted["halted"] == "refusal" and "the gate returned no arm and no halt" in halted["reason"]
    assert fire_command("s.yaml") in halted["reason"]


def test_no_arm_reason_cites_the_scout_stdout_when_sized_in_run() -> None:
    assert "scout stdout:" in _line(_compose(), _GATE_MARK)
    assert "scout stdout:" not in _line(_compose(prompt=None, sizing_rel="state/sizings/x.yaml"), _GATE_MARK)


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "stdout",
    [
        '{"route":"plan","tshirt":"L","write":{"path":"s.yaml","status":"written"}}',
        '{"route":"plan","tshirt":"L","write":{"status":"written"}}\n',
        'note {x}\n{"route":"plan","write":{"status":"written"}}\nderived 1 row {done}\n',
    ],
)
def test_a_compact_one_line_decision_is_a_decision_not_a_scout_that_never_ran(stdout, tmp_path: Path) -> None:
    script = _compose()
    setup = (
        "let _halted = null; let _decision = null; const _runId = 'run-1';\n"
        f"const _scouted = {{ exit_code: 0, stdout: {json.dumps(stdout)}, stderr: '' }};"
    )
    assert _run(_decision_lines(script), setup, tmp_path) is None


@pytest.mark.spawns_process
@pytest.mark.parametrize(
    "stdout, expect",
    [
        ('{"warn": "stderr json"}', None),
        ('{"warn": "x"}\n{"route": "plan"}', {"route": "plan"}),
        ('{\n  "route": "plan"\n}\n{"note": "stderr"}\n', {"route": "plan"}),
    ],
)
def test_only_an_object_with_a_string_route_is_the_decision(stdout, expect, tmp_path: Path) -> None:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    script = _compose()
    prog = (
        f"let _halted = null; let _decision; const _scouted = {{ exit_code: 0, stdout: {json.dumps(stdout)}, stderr: '' }};\n"
        + "\n".join(_decision_lines(script)[:2])
        + "\nconsole.log(JSON.stringify(_decision));\n"
    )
    f = tmp_path / "t.js"
    f.write_text(prog, encoding="utf-8")
    out = subprocess.run(
        ["node", str(f)], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    assert json.loads(out) == expect
