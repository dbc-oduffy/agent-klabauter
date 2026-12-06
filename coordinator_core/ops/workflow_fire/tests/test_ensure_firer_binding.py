"""fire.py binds the submitting EM before reserving a fire; the binding never replaces an existing one."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.agent_pipe import roster
from coordinator_core.ops.workflow_fire.notify import ensure_firer_binding


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))


def test_unbound_firer_is_bound_as_its_claude_session() -> None:
    assert roster.resolve("em-session-1") is None
    assert ensure_firer_binding("em-session-1") is True
    binding = roster.resolve("em-session-1")
    assert binding["kind"] == "claude" and binding["id"] == "em-session-1"


def test_existing_binding_is_not_replaced() -> None:
    roster.bind("em-session-1", "claude", "other-session")
    assert ensure_firer_binding("em-session-1") is True
    assert roster.resolve("em-session-1")["id"] == "other-session"


def test_empty_identity_is_not_bound() -> None:
    assert ensure_firer_binding("") is False
    assert ensure_firer_binding(None) is False
