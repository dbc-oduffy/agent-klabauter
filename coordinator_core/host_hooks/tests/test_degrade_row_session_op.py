"""Shim degrade rows carry the caller's session id and op."""
from __future__ import annotations

import json

import pytest

from coordinator_core.host_hooks import shim
from coordinator_core.warm import telemetry

CODEX_LS = {"hook_event_name": "PreToolUse", "session_id": "sess-42", "cwd": "/nonexistent-shim-cwd",
            "tool_name": "exec_command", "tool_input": {"command": "ls"}}


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("COORDINATOR_SESSION_ID", raising=False)


def test_shim_passes_session_and_op_to_record_degrade(monkeypatch: pytest.MonkeyPatch) -> None:
    rows: list = []
    monkeypatch.setattr(telemetry, "record_degrade", lambda **kw: rows.append(kw))
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    shim.decide("codex", CODEX_LS)
    assert rows and all(r["session_id"] == "sess-42" and r["op"] == "PreToolUse:Bash" for r in rows)


def test_degrade_row_lands_on_disk_with_session_and_op(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "svc_dir", lambda engine_root=None: tmp_path)
    monkeypatch.setattr(shim, "_dial", lambda request: None)
    shim.decide("codex", CODEX_LS)
    row = json.loads((tmp_path / telemetry.DEGRADE_FILENAME).read_text(encoding="utf-8").splitlines()[0])
    assert row["session_id"] == "sess-42" and row["op"] == "PreToolUse:Bash"


def test_row_without_session_or_op_omits_the_fields(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telemetry, "svc_dir", lambda engine_root=None: tmp_path)
    telemetry.record_degrade(kind=telemetry.KIND_COLD_RUN, cause="c")
    row = json.loads((tmp_path / telemetry.DEGRADE_FILENAME).read_text(encoding="utf-8").splitlines()[0])
    assert "session_id" not in row and "op" not in row
