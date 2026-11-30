"""engine_ask.submit at default arguments from a fresh top-level `codex exec` EM."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.hooks import submit_engine_ask as hook
from coordinator_core.hooks._envelope import rewrite_input
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.ops.workflow_fire.op import _workflow_fire_status
from coordinator_core.session import core, external_registry

THREAD_ID = "01a223e7-4e18-7972-9314-d23bcbc2244b"
RUN_ID = "run-abc123"
_IDENTITY_VARS = (
    "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID",
    "GROK_SESSION_ID", "COORDINATOR_AGENT_SESSION", "COORDINATOR_PARENT_SESSION_ID", "COORDINATOR_AGENT_ROLE",
    "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_PROVIDER",
    "COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", "CODEX_SESSION_ID",
)
_ASK = {"ask": "build the thing", "ask_source": "pm"}


@pytest.fixture
def codex_em(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A top-level codex host: thread id set, no role, no parent, an observed codex process."""
    import psutil

    for var in _IDENTITY_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CODEX_THREAD_ID", THREAD_ID)
    monkeypatch.setattr(core, "stable_pid_alive", lambda *a, **k: True)
    monkeypatch.setattr(core, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(external_registry, "lookup", lambda s: None)
    proc = SimpleNamespace(pid=701, name=lambda: "node", cmdline=lambda: ["node", "codex.js"],
                           create_time=lambda: 1.0, is_running=lambda: True, parent=lambda: None)
    monkeypatch.setattr(psutil, "Process", lambda *a, **k: proc)

    script = tmp_path / "run.mjs"
    script.write_bytes(b"export const meta = {}\n")
    payloads: list[dict] = []

    def evaluate(payload):
        payloads.append(payload)
        envelope = rewrite_input("PreToolUse", {"scriptPath": str(script)}, f"Submitted to the engine as run {RUN_ID}. It runs.")
        envelope["hookSpecificOutput"]["permissionDecision"] = "allow"
        return envelope

    monkeypatch.setattr(hook, "evaluate", evaluate)
    started: list[dict] = []
    monkeypatch.setattr(headless, "start", lambda *a, **k: started.append(k) or {"fire_id": "f" * 32, "state": "running"})
    return SimpleNamespace(root=tmp_path, payloads=payloads, started=started, monkeypatch=monkeypatch)


def _submit_default(em: SimpleNamespace) -> dict:
    staged = em.root / ".coordinator-local" / "em-submit.json"
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_text(json.dumps(_ASK), encoding="utf-8")
    return op._engine_ask_submit({}, em.root)


def _submit_as_worker(em: SimpleNamespace) -> dict:
    em.monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "worker")
    return op._engine_ask_submit({**_ASK, "session_id": THREAD_ID, "caller": "codex-em", "backend": "codex", "cwd": str(em.root)}, em.root)


def test_default_invocation_resolves_session_id_from_the_codex_thread(codex_em) -> None:
    result = _submit_default(codex_em)
    assert "refused" not in result, result
    assert codex_em.payloads[0]["session_id"] == THREAD_ID


def test_explicit_codex_session_id_is_accepted(codex_em) -> None:
    codex_em.monkeypatch.setenv("CODEX_SESSION_ID", THREAD_ID)
    result = op._engine_ask_submit({**_ASK, "session_id": THREAD_ID}, codex_em.root)
    assert "refused" not in result, result
    assert codex_em.started[0]["caller_session_id"] == THREAD_ID


def test_default_invocation_resolves_backend_codex(codex_em) -> None:
    result = _submit_default(codex_em)
    assert "refused" not in result, result
    assert result["fire_params"]["backend"] == "codex"
    assert codex_em.started[0]["backend"] == "codex"


def test_default_invocation_passes_fire_authority_and_returns_a_fire_id(codex_em) -> None:
    result = _submit_default(codex_em)
    assert "fire_error" not in result, result
    assert result["fire"]["fire_id"] == "f" * 32
    assert codex_em.started[0]["caller_session_id"] == THREAD_ID


def test_role_worker_is_still_refused_at_fire(codex_em) -> None:
    result = _submit_as_worker(codex_em)
    assert "verified EM" in result["fire_error"]
    assert codex_em.started == []


def test_a_refused_launch_returns_a_run_id_that_fire_status_accepts(codex_em) -> None:
    result = _submit_as_worker(codex_em)
    assert result["run_id"] == RUN_ID
    status = _workflow_fire_status({"run_id": result["run_id"]}, codex_em.root)
    assert isinstance(status, dict) and status.get("run_id") == RUN_ID


def test_a_refused_launch_disposes_the_minted_run(codex_em) -> None:
    result = _submit_as_worker(codex_em)
    halted = codex_em.root / RECORD_DIR_ROOT / RUN_ID / "halted.json"
    assert "disposed" in result and RUN_ID in result["fire_error"]
    if halted.is_file():
        assert json.loads(halted.read_text(encoding="utf-8")).get("halted") == "cancelled"
    else:
        assert "workflow.cancel" in result["fire_error"]
