"""A stage-wait run_end blocker whose owner's every fire is terminal and whose driver is gone clears; a fired, live or heartbeating run stays live."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import blocker_check, co_tenant_owner, run_token
from coordinator_core.session_hub_path import hub_for_common
from coordinator_core.warm import owner_liveness

pytestmark = pytest.mark.complete

OWNER = "warp-x-20261214T000000-42c933"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "state" / "warp" / OWNER).mkdir(parents=True)
    run_token.mint(root, OWNER, "ask.mjs", session_id=None)
    blocker_check._VERDICTS.clear()
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, o: False)
    return root


def _fire(root: Path, fire_id: str, state: str, pid: int = 2**30, **extra: object) -> None:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    record = {"fire_id": fire_id, "run_id": OWNER, "state": state, "pid": pid, "reserved_at": time.time(), **extra}
    (registry / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _eval(root: Path):
    return blocker_check.evaluate(root, {"kind": "run_end", "ref": OWNER})


def test_two_exited_fires_and_no_driver_clears_the_owner(repo) -> None:
    _fire(repo, "a7a973fb", "exited")
    _fire(repo, "e32fb527", "exited")
    assert run_token.is_live(repo, OWNER)
    assert blocker_check.orphan_fires_terminal(repo, OWNER) is True
    assert _eval(repo).state == "cleared"


def test_no_fire_record_is_not_an_orphan_verdict(repo) -> None:
    assert blocker_check.orphan_fires_terminal(repo, OWNER) is False
    assert _eval(repo).state == "live"


def test_a_running_fire_with_a_live_driver_stays_live(repo) -> None:
    _fire(repo, "a7a973fb", "exited")
    _fire(repo, "e32fb527", "running", pid=os.getpid(), pid_birth=owner_liveness._pid_birth(os.getpid()))
    assert blocker_check.orphan_fires_terminal(repo, OWNER) is False
    assert _eval(repo).state == "live"


def test_a_pending_fire_stays_live(repo) -> None:
    _fire(repo, "a7a973fb", "exited")
    _fire(repo, "e32fb527", "pending")
    assert blocker_check.orphan_fires_terminal(repo, OWNER) is False
    assert _eval(repo).state == "live"


def test_terminal_fires_with_a_fresh_heartbeat_stay_live(repo) -> None:
    _fire(repo, "a7a973fb", "exited")
    stage = {"stage": "halted", "last_activity_at": datetime.now(timezone.utc).isoformat()}
    (repo / "state" / "warp" / OWNER / "run-stage.json").write_text(json.dumps(stage), encoding="utf-8")
    assert blocker_check.orphan_fires_terminal(repo, OWNER) is False
    assert _eval(repo).state == "live"


def test_terminal_fires_with_an_executing_workflow_stay_live(repo, monkeypatch) -> None:
    _fire(repo, "a7a973fb", "exited")
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, o: True)
    assert blocker_check.orphan_fires_terminal(repo, OWNER) is False
    assert _eval(repo).state == "live"


def test_an_unreadable_registry_keeps_the_owner_live(repo, monkeypatch) -> None:
    _fire(repo, "a7a973fb", "exited")

    def boom(*a, **k):
        raise OSError("registry unreadable")

    from coordinator_core.ops.dispatch_emit import staged_stall

    monkeypatch.setattr(staged_stall, "fire_records_for_run", boom)
    assert blocker_check.orphan_fires_terminal(repo, OWNER) is False
    assert _eval(repo).state == "live"
