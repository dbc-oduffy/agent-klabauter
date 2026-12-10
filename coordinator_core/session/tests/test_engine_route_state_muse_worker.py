"""A Muse executor's `edit_file` under an engine-fired run is classified a worker, one proof at a time.

Each case builds the disk precondition of one worker proof in `tmp_path`, pipes the recorded Muse
`edit_file` payload through `shim.main(["--host", "muse"])` and asserts the answer never carries the EM
hand-write deny. The EM leg (no proof on disk) must still be refused.
"""
from __future__ import annotations

import io
import json
import os
import tempfile
from pathlib import Path

import pytest

from coordinator_core import warp_fire
from coordinator_core.host_hooks import shim
from coordinator_core.host_hooks.tests import _host_parity_matrix as matrix
from coordinator_core.hooks import _em_write_budget as leaf
from coordinator_core.hooks import nudge_em_code_dispatch as nudge_mod

SID = "00000000-0000-4000-8000-0000000000d1"
BROKER_SID = "00000000-0000-4000-8000-0000000000e1"
EM_REFUSAL = ("No sizing this session.", "Engine-first reminder")


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    from coordinator_core.session import core
    from coordinator_core.session_baton import store
    from coordinator_core.warm import telemetry

    sys_tmp = tmp_path / "sys-tmp"
    sys_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(sys_tmp))
    for mod in (nudge_mod, leaf):
        monkeypatch.setattr(mod, "_is_bootstrap_or_out_of_repo", lambda file_path: False)
        monkeypatch.setattr(mod, "_session_sizing_state", lambda payload, sid: (False, False))
    monkeypatch.setattr(store, "baton_dir", lambda sid, cwd=None: tmp_path / "hub" / sid)
    monkeypatch.setattr(warp_fire, "_counter_dir", lambda: tmp_path / "nag-counters")
    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: None)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    matrix.clear_host_env(monkeypatch)
    monkeypatch.setattr(shim, "_cold_verdict", lambda event, engine_event: None)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    return tmp_path


def _recorded_payload(repo: Path) -> dict:
    """The Muse `edit_file` PreToolUse call recorded in the hnd-muse-compaction-cap C1 report."""
    target = repo / "pkg" / "parser.py"
    return {"hook_event_name": "PreToolUse", "session_id": SID, "cwd": str(repo), "tool_name": "edit_file",
            "tool_input": {"path": str(target), "find": "    return x\n", "replace": "    return normalize(x).strip()\n"}}


def _fire(monkeypatch: pytest.MonkeyPatch, capsys, repo: Path) -> str:
    matrix.seed_goal_turn(repo.parent / "hub", SID)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_recorded_payload(repo))))
    assert shim.main(["--host", "muse"]) == 0
    return capsys.readouterr().out


def _headless(repo: Path, agent: str = "0") -> Path:
    path = repo / ".coordinator-local" / "coordinator-sessions" / "workflow-fires" / "headless" / "fire-1" / "agents" / agent
    path.mkdir(parents=True)
    return path


def _role_env(monkeypatch, repo):
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "workflow-agent")


def _registry_row(monkeypatch, repo):
    reg_cwd = repo.parent / "repo-reg"
    reg_cwd.mkdir()
    monkeypatch.setenv("COORDINATOR_PARENT_SESSION_ID", matrix.PARENT_SID)
    matrix.register_session("muse", SID, reg_cwd, worker=True, monkeypatch=monkeypatch, parent=matrix.PARENT_SID)
    monkeypatch.delenv("COORDINATOR_PARENT_SESSION_ID")


def _admission_attempts(monkeypatch, repo):
    native = Path(os.environ["XDG_DATA_HOME"]) / "muse" / "runtime" / "muse" / "sessions" / f"{SID}.json"
    native.parent.mkdir(parents=True)
    native.write_text(json.dumps({"process_generation_hint": "pid=4242"}), encoding="utf-8")
    agent = _headless(repo)
    (agent / "attempts.json").write_text(json.dumps([{"attempt": 0, "pid": 4242}]), encoding="utf-8")
    (agent / "admission.json").write_text(json.dumps({"session_id": BROKER_SID}), encoding="utf-8")


def _broker_receipt(monkeypatch, repo):
    agent = _headless(repo)
    (agent / "process.json").write_text(
        json.dumps({"native_thread_id": SID, "broker_root_session_id": BROKER_SID}), encoding="utf-8")


PROOFS = {
    "env-role": _role_env,
    "registry-row-parent": _registry_row,
    "admission-attempts-pid": _admission_attempts,
    "broker-receipt": _broker_receipt,
}


@pytest.mark.parametrize("proof", sorted(PROOFS))
def test_an_engine_fired_muse_executor_edit_is_admitted(tmp_path, monkeypatch, capsys, proof):
    repo = matrix.make_repo(tmp_path / "repo")
    PROOFS[proof](monkeypatch, repo)
    text = _fire(monkeypatch, capsys, repo)
    assert "No sizing this session" not in text and '"deny"' not in text, text


def test_a_muse_em_edit_with_no_worker_proof_is_still_refused(tmp_path, monkeypatch, capsys):
    from coordinator_core.session.engine_route_state import is_non_em_worker_payload

    repo = matrix.make_repo(tmp_path / "repo")
    assert is_non_em_worker_payload({**_recorded_payload(repo), "env": {}}) is False
    text = _fire(monkeypatch, capsys, repo)
    assert any(marker in text for marker in EM_REFUSAL), text
