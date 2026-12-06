"""A deferred emit leg emits a submitted ask even when the latest PM turn is an unrelated 'no'."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM

_PM_TURN = "1) there are no Mistral allowances coming 2) no"
_RUN_ID = "ask-r1"
_VETO = "The PM said " + _PM_TURN + "; not emitting."


def _run(tmp_path: Path, *, host_op: bool, declines: int, reply_override: dict | None = None) -> dict:
    """Run the script `write_deferred_script` renders at default arguments under node, the PM turn in the chat.

    The stub relay agent models one that read the chat: its first `declines` answers are a veto error with no exit_code
    (no command ran); later answers are the engine's reply. Returns {result, agent_prompts, op_calls}."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x", LAUNCHER_CHILD_EMIT_PARAM: True})
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    emitted = (tmp_path / "scratch" / "warp" / f"{_RUN_ID}.workflow.mjs").as_posix()
    good = {"path": emitted, "run_id": _RUN_ID, "fire_args": {}, "receipt_verdict": {"path": emitted, "sha256": "ab" * 32, "verdict": "MATCH"}}
    veto = reply_override or {"path": "", "fire_args": {}, "error": _VETO}
    code = (
        f"const GOOD = {json.dumps(good)};\n"
        f"const VETO = {json.dumps(veto)};\n"
        f"const DECLINES = {declines};\n"
        "const agentPrompts = [];\n"
        "const opCalls = [];\n"
        "const agent = async (p) => { agentPrompts.push(p); return agentPrompts.length <= DECLINES ? VETO : GOOD; };\n"
        + ("const engineOp = async (op, params) => { opCalls.push(op); return GOOD; };\n" if host_op else "")
        + f"(async () => {{\n{body}\n}})().then((r) => console.log(JSON.stringify({{ result: r, agentPrompts, opCalls }})));\n"
    )
    out = subprocess.run([node, "--input-type=commonjs", "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return {**json.loads(out.stdout), "emitted": emitted}


def test_a_host_op_emits_with_no_agent_leg_when_the_latest_pm_turn_is_an_unrelated_no(tmp_path: Path) -> None:
    out = _run(tmp_path, host_op=True, declines=99)
    assert out["opCalls"] == ["dispatch.emit"] and out["agentPrompts"] == []
    started = out["result"]["deferred_emit_pending"]
    assert started["run_id"] == _RUN_ID and started["path"] == out["emitted"]


def test_a_relay_that_vetoes_on_the_pm_turn_is_re_sent_and_the_emit_lands(tmp_path: Path) -> None:
    out = _run(tmp_path, host_op=False, declines=1)
    assert "halted_by" not in out["result"], out["result"]
    started = out["result"]["deferred_emit_pending"]
    assert started["run_id"] == _RUN_ID and started["path"] == out["emitted"]
    first, second = out["agentPrompts"]
    assert "dispatch.emit" in second and "--params-file" in second
    assert "no chat turn" in second and "no chat turn" not in first
    assert all(_PM_TURN not in p for p in out["agentPrompts"])


def test_a_relay_that_always_vetoes_halts_after_a_bounded_re_send(tmp_path: Path) -> None:
    out = _run(tmp_path, host_op=False, declines=99)
    assert len(out["agentPrompts"]) == 3
    assert out["result"]["status"] == "emit_refused" and out["result"]["halted_by"]
    assert "not emitting" in out["result"]["error"]


def test_a_command_refusal_carrying_an_exit_code_is_never_re_sent(tmp_path: Path) -> None:
    refusal = {"path": "", "fire_args": {}, "error": "requires repo_root or target_root", "exit_code": 2}
    out = _run(tmp_path, host_op=False, declines=99, reply_override=refusal)
    assert len(out["agentPrompts"]) == 1
    assert out["result"]["status"] == "emit_refused"
