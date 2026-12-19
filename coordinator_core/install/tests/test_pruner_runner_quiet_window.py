"""pruner_runner.main waits while a quiet window is open; a direct run_once call is never gated."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core import machine_resolver, quiet_window
from coordinator_core.install import pruner_runner
from coordinator_core.testing.registry_sandbox import sandbox_registry_dir


@pytest.fixture(autouse=True)
def _sandbox(monkeypatch, tmp_path):
    sandbox_registry_dir(monkeypatch, tmp_path / "reg")


def _window(minutes):
    expires = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
    machine_resolver.registry_set(quiet_window.KEY, json.dumps({"owner": "bench", "reason": "timing", "expires_at": expires}))


def test_open_window_returns_zero_before_run_once(monkeypatch, capsys):
    _window(10)
    monkeypatch.setattr(pruner_runner, "run_once", lambda *a, **k: pytest.fail("pruned during a quiet window"))
    assert pruner_runner.main() == 0
    out = capsys.readouterr().out
    assert "pruner held by quiet window" in out and "bench" in out and "timing" in out


def test_expired_window_prunes(monkeypatch, capsys):
    _window(-5)
    monkeypatch.setattr(pruner_runner, "run_once", lambda *a, **k: ["pruned x"])
    assert pruner_runner.main() == 0
    assert "pruned x" in capsys.readouterr().out


def test_no_window_prunes(monkeypatch, capsys):
    monkeypatch.setattr(pruner_runner, "run_once", lambda *a, **k: ["pruned y"])
    assert pruner_runner.main() == 0
    assert "pruned y" in capsys.readouterr().out


def test_direct_run_once_is_not_gated(monkeypatch):
    _window(10)
    monkeypatch.setattr(pruner_runner, "registered_repo_roots", lambda: [])
    assert pruner_runner.run_once() == []
