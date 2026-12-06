"""A completion notice reaches the firing EM even when its identity had no prior roster binding."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.agent_pipe import roster
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.notify import ensure_firer_binding, notify_terminal


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


def _record(**kw) -> dict:
    rec = {"fire_id": "f-route", "state": "exited", "exit_code": 0, "log_path": "/tmp/f.log",
           "notify_to": "em-session-1"}
    rec.update(kw)
    return rec


def test_bound_firer_gets_notice_after_ensure() -> None:
    assert roster.resolve("em-session-1") is None
    assert ensure_firer_binding("em-session-1") is True
    done = notify_terminal(_record())
    assert done["notify_status"] == "delivered"
    assert done["notified_at"] and "notify_error" not in done
    binding = roster.resolve("em-session-1")
    assert binding["kind"] == "claude" and binding["id"] == "em-session-1"


def test_never_bound_identity_stays_unroutable_and_owed() -> None:
    done = notify_terminal(_record(notify_to="ghost"))
    assert done["notify_status"] == "unroutable"
    assert "notified_at" not in done and done["notify_error"]


def test_existing_binding_is_not_replaced() -> None:
    roster.bind("em-session-1", "claude", "other-session")
    assert ensure_firer_binding("em-session-1") is True
    assert roster.resolve("em-session-1")["id"] == "other-session"


def test_empty_identity_is_not_bound() -> None:
    assert ensure_firer_binding("") is False
    assert ensure_firer_binding(None) is False


def test_fire_stamps_submitter_and_binds_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    script = tmp_path / "flow.mjs"
    script.write_text("// emitted flow\n", encoding="utf-8")
    monkeypatch.setattr(fire, "_resolve_target_repo", lambda *a: str(tmp_path))
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: tmp_path / "fires")
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(tmp_path))
    monkeypatch.setattr(fire, "_publish_lag_message", lambda *a: None)
    monkeypatch.setattr(fire, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(fire, "_birth_matches", lambda pid, birth: True)
    monkeypatch.setattr(fire.time, "sleep", lambda *a: None)

    class Child:
        pid = 4242

        def __init__(self, *a, **kw) -> None:
            pass

        def poll(self) -> None:
            return None

    monkeypatch.setattr(fire.subprocess, "Popen", Child)
    monkeypatch.setattr(failed_fire_halt, "submitter_of", lambda root, run_id: "em-session-2")
    assert roster.resolve("em-session-2") is None
    out = fire.fire_workflow(str(script), cwd=str(tmp_path), run_id="run-x")
    assert out["notify_to"] == "em-session-2"
    assert roster.resolve("em-session-2")["kind"] == "claude"
