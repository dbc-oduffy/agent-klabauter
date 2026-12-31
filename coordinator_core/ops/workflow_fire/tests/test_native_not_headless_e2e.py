"""End to end: the spool drain, the submit op and the stall recovery (idle tick, then resume) hand a Claude EM the native Workflow call and never spawn headless; each Workflow-less host is named."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.agent_pipe import bridge, roster
from coordinator_core.ask_spool import drain, record
from coordinator_core.ask_spool.tests.test_drain_held import (  # noqa: F401 - fixtures and helpers
    Engine, Start, _hold, _isolated, _read, _spec, gate,
)
from coordinator_core.git.agent_provenance import VENDOR_ENV
from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.ipc import dispatch_message
from coordinator_core.ops import engine_ask_submit
from coordinator_core.ops.dispatch_emit import blocker_check, halt_pauses, halt_resume_build, halted_run, requirements_ledger, staged_stall
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.ops.workflow_fire import fire, headless, headless_agents, native_route, op
from coordinator_core.ops.workflow_fire.notify import ensure_firer_binding, notify_terminal
from coordinator_core.session import liveness

HOSTS = sorted(warp_fire.NO_WORKFLOW_HOSTS)
STALL_RUN = "warp-2026-11-05-stale-aaaaaa-20261105T193635-85710d"
SIZING = "state/sizings/2026-11-05-stale.yaml"


@pytest.fixture(autouse=True)
def _tmp_path_is_a_checkout(tmp_path):
    write_checkout_head(tmp_path)


def _bind(monkeypatch, kind):
    monkeypatch.setattr(roster, "resolve", lambda name: {"kind": kind, "id": "s", "token": None, "argv": None} if name == "peer" else None)


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    monkeypatch.setattr("coordinator_core.agent_pipe.contract._pipe_root", lambda: tmp_path / "pipe")
    sent: list = []
    real = bridge.route

    def route(message, *, workflow_only=False):
        sent.append(message)
        return real(message, workflow_only=workflow_only)

    monkeypatch.setattr(bridge, "route", route)
    return sent


@pytest.fixture
def no_headless(monkeypatch):
    """Every path that starts a headless `claude -p` child fails the test."""
    def boom(*a, **k):
        raise AssertionError("a headless run was started")

    for owner, name in ((fire, "fire_workflow"), (headless, "start"), (op, "_fire_authorized"), (op, "_workflow_fire")):
        monkeypatch.setattr(owner, name, boom)


def _notice_texts(sent):
    return [m.content for m in sent]


def test_drain_hands_a_claude_em_the_native_call_through_the_mailbox(tmp_path, gate, monkeypatch, mailbox, no_headless):
    gate["state"] = blocker_check.CLEARED
    _bind(monkeypatch, "claude")
    sid = _hold(tmp_path, fire=_spec(backend="claude"))
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["native_handoff"]["notify_to"] == "peer"
    assert minted["fired"] == f"native-handoff:{minted['run_id']}"
    texts = _notice_texts(mailbox)
    assert len(texts) == 1 and native_route.minted_start_command(minted["run_id"]) in texts[0]
    assert "Workflow(" not in texts[0]
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    assert len(_notice_texts(mailbox)) == 1


@pytest.mark.parametrize("host", HOSTS)
def test_drain_names_each_workflow_less_host_and_keeps_its_headless_route(tmp_path, gate, monkeypatch, mailbox, host):
    gate["state"] = blocker_check.CLEARED
    start = Start()
    monkeypatch.setattr(headless, "start", start)
    _bind(monkeypatch, host)
    sid = _hold(tmp_path, fire=_spec(backend=host))
    drain.run(str(tmp_path), evaluate=Engine(tmp_path))
    minted = _read(tmp_path, sid, record.MINTED_SUFFIX)
    assert minted["no_native_path"] == f"no_native_path: {host}"
    assert len(start.calls) == 1 and mailbox == [] and "native_handoff" not in minted


@pytest.fixture
def env(monkeypatch):
    box: dict = {}
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: dict(box))
    from coordinator_core.ops.workflow_fire import authority

    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal("sess-1", "em", {}))
    monkeypatch.setattr(engine_ask_submit, "_interactive_em_family", lambda *a: ("sess-1", box.get(VENDOR_ENV, "claude")))
    return box


@pytest.fixture
def seen(monkeypatch, tmp_path):
    script = tmp_path / "run.mjs"
    script.write_bytes(b"export const meta = {}\n")

    def evaluate(payload):
        envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, "Submitted to the engine as run run-abc123. It runs.")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)


def _submit(tmp_path, **extra):
    params = {"ask": "build it", "ask_source": "pm", "session_id": "sess-1", "cwd": str(tmp_path), **extra}
    msg = {"jsonrpc": "2.0", "id": 1, "method": "engine_ask.submit", "params": params,
           "_origin_worktree": str(Path(__file__).resolve().parents[4])}
    return asyncio.run(dispatch_message(msg))["result"]


def test_submit_at_default_args_for_a_claude_em_returns_the_native_call(tmp_path, env, seen, no_headless):
    env["CLAUDECODE"] = "1"
    reply = _submit(tmp_path, caller="claude-em")
    assert reply["native"] is True and reply["native_call"].startswith("Workflow(")
    assert "fire" not in reply and "fire_error" not in reply and reply.get("fire_id") is None


@pytest.mark.parametrize("host", HOSTS)
def test_submit_names_each_workflow_less_host_and_fires_through_its_headless_route(tmp_path, env, seen, monkeypatch, host):
    fired: list = []
    monkeypatch.setattr(op, "_workflow_fire", lambda p, cwd: fired.append(p) or {"fire_id": "fire-1"})
    env[VENDOR_ENV] = host
    env["CODEX_THREAD_ID"] = "sess-1" if host == "codex" else ""
    reply = _submit(tmp_path, caller=f"{host}-em", backend=host)
    assert reply["no_native_path"] == f"no_native_path: {host}"
    assert len(fired) == 1 and "native" not in reply


def _stall(tmp_path, monkeypatch, host):
    monkeypatch.setattr(staged_stall, "checkout_epoch", lambda root: None)
    monkeypatch.setattr(liveness, "session_live", lambda sid, cwd=None: sid == "sess-A")
    requirements_ledger.start(tmp_path, STALL_RUN, verified_em_route={"version": 1, "session_id": "sess-A", "provider": host})
    monkeypatch.setattr(staged_stall, "session_epoch", lambda stage: None)
    monkeypatch.setattr(staged_stall.live_run_index, "read", lambda root, ms, **kw: {STALL_RUN: frozenset()})
    monkeypatch.setattr(staged_stall, "_notify", lambda target, text: "handed-off")
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    rdir = record_dir(tmp_path, STALL_RUN)
    rdir.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rdir, "staged", session_id="sess-A")
    old = time.time() - (staged_stall.STAGED_STALL_BOUND_SECS + 300)
    for path in [rdir, *rdir.rglob("*")]:
        os.utime(path, (old, old))
    assert staged_stall.on_idle_tick([tmp_path], time.time()) is True
    assert json.loads((rdir / halted_run.HALTED_FILE).read_text())["halted"] == staged_stall.HALT_STAGED_STALL
    (tmp_path / ".git").mkdir(exist_ok=True)
    monkeypatch.setattr(halted_run, "bound_sizing_rel", lambda root, run_id: SIZING, raising=False)
    marker = json.loads((rdir / halted_run.HALTED_FILE).read_text())
    marker["sizing_rel"] = SIZING
    (rdir / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// s\n", encoding="utf-8")
        return "// s\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halted_run, "halted_run_named", lambda base, run_id, sizing: run_id)
    from coordinator_core.ops.dispatch_emit import halt_resume_record
    (rdir / halt_pauses.JOURNAL_PROVIDER_PIN_FILE).write_text(
        json.dumps({"hash": halt_resume_record.provider_prompt_sha256()}), encoding="utf-8")


def test_a_stalled_run_resumes_as_a_native_call_for_a_claude_em(tmp_path, monkeypatch, no_headless):
    monkeypatch.chdir(tmp_path)
    _stall(tmp_path, monkeypatch, "claude")
    monkeypatch.setenv(VENDOR_ENV, "claude")
    reply = halt_pauses.resume_paused({"run_id": STALL_RUN, "session_id": "sess-A"}, tmp_path)
    assert reply["exit_code"] == 0, reply
    assert reply["native"] is True and reply["native_call"].startswith("Workflow(")
    assert STALL_RUN in reply["native_call"] or reply["script_path"] in reply["native_call"]


@pytest.mark.parametrize("host", HOSTS)
def test_a_stalled_run_names_each_workflow_less_host(tmp_path, monkeypatch, host):
    monkeypatch.chdir(tmp_path)
    _stall(tmp_path, monkeypatch, host)
    monkeypatch.setenv(VENDOR_ENV, host)
    reply = halt_pauses.resume_paused({"run_id": STALL_RUN, "session_id": "sess-A"}, tmp_path)
    assert reply["native"] is False and reply[native_route.NO_NATIVE_PATH] == host and "native_call" not in reply


def test_windows_claude_submit_is_native_and_its_notice_reaches_the_firing_em(tmp_path, env, seen, monkeypatch, mailbox, no_headless):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(headless_agents, "_host_os_name", lambda: "nt")
    env["CLAUDECODE"] = "1"
    reply = _submit(tmp_path, caller="claude-em")
    assert reply["native"] is True and reply["native_call"].startswith("Workflow(")
    assert reply.get("fire_id") is None and "fire" not in reply
    assert ensure_firer_binding("em-session-win") is True
    done = notify_terminal({"fire_id": "f-win", "state": "exited", "exit_code": 0, "log_path": "/tmp/f.log", "notify_to": "em-session-win"})
    assert done["notify_status"] == "delivered" and "notify_error" not in done
    assert [m.to_identity for m in mailbox] == ["em-session-win"]
