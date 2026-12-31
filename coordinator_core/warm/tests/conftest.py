"""Warm-test hermeticity: the session's COORDINATOR_CLONE_ROOT must not steer the client."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clear_clone_root_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_CLONE_ROOT", raising=False)


@pytest.fixture(autouse=True)
def _clear_hang_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trap: any in-process server test calls `hang_restart.note_progress()`, and the module-global
    stamp then reads as live progress in a later test, so its restart verdict flips to
    `suppressed reason=progress` depending on how fast the run is."""
    from coordinator_core.warm import hang_restart

    monkeypatch.setattr(hang_restart, "_progress_last", None)


@pytest.fixture(autouse=True)
def _no_engine_in_the_test_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trap: a worker init or a server boot run in the test process marks it as the engine for good, and a later test of
    a caller without an engine then gets the engine's refusals."""
    from coordinator_core.warm import residency

    monkeypatch.setattr(residency, "_resident", False)
    monkeypatch.setattr(residency, "_serving", False)


@pytest.fixture(autouse=True)
def _no_worker_environment_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trap: a worker init run in the test process keeps that test's environment, and every later dispatch in the
    process puts it back."""
    from coordinator_core.warm import server

    monkeypatch.setattr(server, "_worker_pristine_environ", None)


@pytest.fixture(autouse=True)
def _every_engine_thought_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trap: the tests share one fake engine token, so a mark one of them leaves sends the next one's request nowhere."""
    from coordinator_core.warm import client

    monkeypatch.setattr(client, "_unhealthy_mark", None)
