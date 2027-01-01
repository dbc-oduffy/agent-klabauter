"""The `start_call` dispatch.stage_wait_status prints for a woken, unstarted run starts that run when fired as printed."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool import record as spool
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.ops.dispatch_emit import halted_run, resume_gate, run_token, stage_wait, stage_wait_status
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at
from coordinator_core.ops.dispatch_emit.tests import _same_id_refire_fixture as fx
from coordinator_core.warm import live_runs
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.timeout(180)]

PEER = "warp-peer-20261217T000000-abcdef"
ENGINE_ROOT = Path(__file__).resolve().parents[4]
_HOST_ENV = ("COORDINATOR_SESSION_ID", "COORDINATOR_AGENT_SESSION", "COORDINATOR_AGENT_VENDOR",
             "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID")


@pytest.fixture
def woken(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> fx.Parked:
    """A parked run whose blocker run ended through the real wake path: its refire is spooled, not started."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for name in _HOST_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: False)
    parked = fx.parked_run(tmp_path / "repo")
    run_token.mint(parked.repo, PEER, "scratch/warp/peer.workflow.mjs", sizing_rel="state/sizings/peer.yaml")
    stage_wait.park(parked.repo, parked.run_id, [PEER], [], session_id=fx.SESSION)
    run_token.discard(parked.repo, PEER)
    return parked


def _status_cli(parked: fx.Parked) -> dict:
    env = {**os.environ, "PYTHONPATH": str(ENGINE_ROOT)}
    done = subprocess.run(
        [sys.executable, "-m", "coordinator_core.invoke", "dispatch.stage_wait_status",
         json.dumps({"run_id": parked.run_id}), "--repo", str(parked.repo)],
        cwd=str(ENGINE_ROOT), env=env, capture_output=True, text=True, **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    reply = json.loads(done.stdout)
    return reply.get("result", reply)


def _fire(parked: fx.Parked, call: str, tool_use_id: str) -> dict:
    """Hand the printed `Workflow(...)` string to the Workflow tool's submit hook."""
    match = re.fullmatch(r'Workflow\(\{name: "([^"]+)", args: (\{.*\})\}\)', call)
    assert match, call
    return hook.evaluate({
        "hook_event_name": "PreToolUse", "tool_name": "Workflow", "cwd": str(parked.repo),
        "session_id": fx.SESSION, "transcript_path": str(parked.repo / "t.jsonl"), "tool_use_id": tool_use_id,
        "tool_input": {"name": match.group(1), "args": json.loads(match.group(2))},
    })


def _launched(envelope: dict) -> bool:
    hso = envelope.get("hookSpecificOutput") or {}
    return hso.get("permissionDecision") == "allow" and bool(hso.get("updatedInput"))


def test_the_printed_call_starts_the_woken_run_once(woken, monkeypatch) -> None:
    spawned: list = []
    monkeypatch.setattr(hook, "_spawn_recompose", lambda root, run_id: spawned.append(run_id) or True)

    def emit_in_place(root, params, run_id) -> bool:
        hook._default_emit({**params, "preminted_run_id": run_id}, root)
        return True

    monkeypatch.setattr(hook, "_EMIT_HAND_OFF", emit_in_place)

    assert spool.list_pending(str(woken.repo)), "the wake must leave its refire spooled"
    reply = _status_cli(woken)

    assert reply["status"] == "waiting" and reply["note"] == "wake spooled, not started", reply
    assert "start_refusal" not in reply, reply
    first = _fire(woken, reply["start_call"], "toolu_manual")
    assert _launched(first), first
    assert woken.run_id in json.dumps(first)
    assert spawned in ([], [woken.run_id])

    after = stage_wait_status.stage_wait_status({"run_id": woken.run_id}, woken.repo)
    assert "start_call" not in after, after

    drained = drain.run(woken.repo)
    assert not drained["minted"], drained
    assert spawned in ([], [woken.run_id])


def test_a_pm_hold_is_named_instead_of_a_call(woken, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_hold

    monkeypatch.setattr(run_hold, "blocks_launch", lambda root, run_id: True)
    reply = stage_wait_status.stage_wait_status({"run_id": woken.run_id}, woken.repo)

    assert reply["note"] == "wake spooled, not started"
    assert "start_call" not in reply and "PM hold" in reply["start_refusal"]


def test_a_missing_sizing_is_named_instead_of_a_call(woken) -> None:
    (woken.repo / woken.sizing_rel).unlink()
    reply = stage_wait_status.stage_wait_status({"run_id": woken.run_id}, woken.repo)

    assert "start_call" not in reply and "missing" in reply["start_refusal"]


def test_a_live_run_is_named_instead_of_a_call(woken, monkeypatch) -> None:
    monkeypatch.setattr(live_runs, "run_is_live", lambda root, run_id: True)

    reply = stage_wait_status.stage_wait_status({"run_id": woken.run_id}, woken.repo)

    assert "start_call" not in reply and "already live" in reply["start_refusal"]


def test_a_resume_gate_refusal_is_named_instead_of_a_call(woken, monkeypatch) -> None:
    def refuse(*_args):
        raise resume_gate.ResumeRefused("test", "the gate says no")

    monkeypatch.setattr(resume_gate, "check_resume", refuse)

    reply = stage_wait_status.stage_wait_status({"run_id": woken.run_id}, woken.repo)

    assert "start_call" not in reply and reply["start_refusal"] == "the gate says no"


def test_a_workflowless_host_gets_the_cli_submit(woken, monkeypatch) -> None:
    monkeypatch.setenv("CODEX_THREAD_ID", fx.SESSION)

    reply = stage_wait_status.stage_wait_status({"run_id": woken.run_id}, woken.repo)

    assert reply["start_call"].startswith("coordinator-invoke engine_ask.submit "), reply
    assert fx.SESSION in reply["start_call"] and woken.run_id in reply["start_call"]


MINTED = "warp-2026-12-17-samid-20261217T000900-abc123"


@pytest.mark.parametrize("age_s", [0, 1000], ids=["inside-resend-window", "past-runner-grace"])
def test_the_printed_call_starts_a_woken_minted_run_under_its_id(tmp_path, monkeypatch, age_s) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for name in _HOST_ENV:
        monkeypatch.delenv(name, raising=False)
    parked = fx.parked_run(tmp_path / "repo")
    shutil.rmtree(parked.rd)
    script_rel = f"scratch/warp/{MINTED}.workflow.mjs"
    (parked.repo / script_rel).parent.mkdir(parents=True, exist_ok=True)
    (parked.repo / script_rel).write_text("// run script\n", encoding="utf-8")
    run_token.mint(parked.repo, MINTED, script_rel, session_id=fx.SESSION, sizing_rel=fx.SIZING)
    rd = record_dir(parked.repo, MINTED)
    rd.mkdir(parents=True)
    write_run_stage_at(rd, "minted", session_id=fx.SESSION)
    stage_wait.park(parked.repo, MINTED, [PEER], [], session_id=fx.SESSION)
    token_path = run_token._record_path(parked.repo, MINTED)
    held = json.loads(token_path.read_text(encoding="utf-8"))
    token_path.write_text(json.dumps({**held, "minted_at": held["minted_at"] - age_s}), encoding="utf-8")

    run_token._wake_stage_waiters(parked.repo, PEER)
    drained = drain.run(parked.repo)
    reply = stage_wait_status.stage_wait_status({"run_id": MINTED}, parked.repo)

    assert not drained["minted"], drained
    assert reply["note"] == "wake spooled, not started" and "start_call" in reply, reply
    envelope = _fire(parked, reply["start_call"], "toolu_minted")
    assert _launched(envelope), envelope
    script = Path(envelope["hookSpecificOutput"]["updatedInput"]["scriptPath"])
    assert f'RUN_ID = "{MINTED}"' in script.read_text(encoding="utf-8"), script
