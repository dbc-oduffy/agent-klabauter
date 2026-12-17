"""An engine-fired headless driver never answers peer messages and is never fired for a run a live session drives."""
import hashlib
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit import resume_gate, run_token, staged_stall
from coordinator_core.ops.dispatch_emit import ask_contract
from coordinator_core.ops.workflow_fire import fire

RUN_ID = "warp-2026-12-11-review-prep-bind-0addc8-20261211T191320-7dabb8"
EM_SESSION = "7f441137-d197-47b2-9b8f-5740218c6b21"


@pytest.fixture
def target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / "scratch" / f"{RUN_ID}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// emitted flow\n", encoding="utf-8")
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: tmp_path / "fires")
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    monkeypatch.setattr(fire, "_publish_lag_message", lambda *a: None)
    monkeypatch.setattr(fire, "write_fire_intake", lambda *a, **k: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(fire, "_birth_matches", lambda pid, birth: True)
    monkeypatch.setattr(fire.time, "sleep", lambda *a: None)
    monkeypatch.setattr(ask_contract, "stamp_run_fire", lambda *a, **k: True)
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [])
    monkeypatch.setattr(run_token, "_read_rec", lambda *a, **k: None)
    started = []

    class Child:
        pid = 4242

        def __init__(self, *a, **kw) -> None:
            started.append(a)

        def poll(self) -> None:
            return None

    monkeypatch.setattr(fire.subprocess, "Popen", Child)
    return script, started


def _drivers(monkeypatch, stage_ids=(), token_session=None, live=()):
    monkeypatch.setattr(ask_contract, "read_run_stage", lambda root, run_id: {"driver_session_ids": list(stage_ids)})
    monkeypatch.setattr(run_token, "_read_rec", lambda *a, **k: {"session_id": token_session} if token_session else None)
    monkeypatch.setattr(resume_gate, "driver_verdict", lambda root, sid, run_id=None: {
        "session": sid, "live": sid in live, "basis": "harness-registry", "dead": sid not in live, "evidence": {}})


def _fire_default(script: Path, tmp_path: Path) -> dict:
    return drain._default_fire(tmp_path, RUN_ID, script=script, expected=hashlib.sha256(script.read_bytes()).hexdigest())


def test_prompt_forbids_answering_peer_messages() -> None:
    prompt = fire.render_prompt("D:/repo/scratch/flow.mjs")
    assert "never a peer" in prompt and "never reply to" in prompt and "SendMessage" in prompt


def test_live_run_stage_driver_refuses_the_default_fire(target, monkeypatch, tmp_path) -> None:
    script, started = target
    _drivers(monkeypatch, stage_ids=[EM_SESSION], live={EM_SESSION})
    handle = _fire_default(script, tmp_path)
    assert handle["refused"] == fire.REFUSED_LIVE_EM_DRIVER and handle["execution_started"] is False
    assert handle["driver_session_id"] == EM_SESSION and "fire_id" not in handle
    assert started == []


def test_live_run_token_session_refuses_the_default_fire(target, monkeypatch, tmp_path) -> None:
    script, started = target
    _drivers(monkeypatch, token_session=EM_SESSION, live={EM_SESSION})
    assert _fire_default(script, tmp_path)["refused"] == fire.REFUSED_LIVE_EM_DRIVER
    assert started == []


def test_dead_driver_session_does_not_block_the_fire(target, monkeypatch, tmp_path) -> None:
    script, started = target
    _drivers(monkeypatch, stage_ids=[EM_SESSION], token_session=EM_SESSION, live=())
    handle = _fire_default(script, tmp_path)
    assert "refused" not in handle and handle["state"] == "running" and len(started) == 1


def test_no_recorded_driver_fires(target, monkeypatch, tmp_path) -> None:
    script, started = target
    _drivers(monkeypatch)
    assert "refused" not in _fire_default(script, tmp_path) and len(started) == 1


def test_the_callers_own_session_and_the_runs_own_fired_driver_never_refuse(target, monkeypatch, tmp_path) -> None:
    script, started = target
    _drivers(monkeypatch, stage_ids=[EM_SESSION], live={EM_SESSION})
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    handle = fire.fire_workflow(str(script), cwd=str(tmp_path), run_id=RUN_ID, expected=digest, caller_session_id=EM_SESSION)
    assert "refused" not in handle and len(started) == 1
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: [(tmp_path, {"driver_session_id": EM_SESSION})])
    assert fire.live_em_driver(tmp_path, RUN_ID) is None
