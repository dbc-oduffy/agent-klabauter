"""close_halted_run_superseded closes a marker-less orphan whose every fire is terminal, and refuses one a fire may still drive."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, blocker_check, co_tenant_owner, halted_run, run_token
from coordinator_core.ops.dispatch_emit import halted_run_superseded as op
from coordinator_core.session_hub_path import hub_for_common

pytestmark = pytest.mark.complete

RUN = "warp-x-20261214T000000-42c933"


@pytest.fixture
def orphan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    record = root / ask_contract.RECORD_DIR_ROOT / RUN
    record.mkdir(parents=True)
    (record / "resume-script.workflow.mjs").write_text("//", encoding="utf-8")
    (record / ".emitted.json").write_text("{}", encoding="utf-8")
    run_token.mint(root, RUN, "ask.mjs", session_id=None)
    blocker_check._VERDICTS.clear()
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, o: False)
    from coordinator_core.ops.dispatch_emit import halted_run_close_commit

    monkeypatch.setattr(halted_run_close_commit, "commit_close_records", lambda *a, **k: {})
    return root, record


def _fire(root: Path, fire_id: str, state: str, pid: int = 2**30) -> None:
    registry = hub_for_common(root / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    from coordinator_core.ops.workflow_fire import fire

    rec = {"fire_id": fire_id, "run_id": RUN, "state": state, "pid": pid, "pid_birth": fire._pid_birth(pid), "reserved_at": time.time()}
    (registry / f"{fire_id}.json").write_text(json.dumps(rec), encoding="utf-8")


def test_orphan_with_every_fire_terminal_closes_and_reads_terminal(orphan) -> None:
    root, record = orphan
    _fire(root, "a7a973fb", "exited")
    _fire(root, "e32fb527", "exited")
    reply = op._handler({"run_id": RUN}, root)
    assert reply["ok"] is True and reply["dispositions"] == {}
    marker = halted_run._read(record)
    assert marker["status"] == halted_run.STATUS_CLOSED
    assert marker["closed"]["reason"] == "all-fires-terminal"
    assert ask_contract.read_run_stage(root, RUN)["stage"] == "halted"
    from coordinator_core.ops.dispatch_emit import run_terminality

    verdict = run_terminality._classify_marker(root, RUN, marker)
    assert verdict["terminal"] is True


def test_orphan_with_a_live_fire_still_refuses(orphan) -> None:
    root, record = orphan
    _fire(root, "a7a973fb", "exited")
    _fire(root, "e32fb527", "running", pid=os.getpid())
    reply = op._handler({"run_id": RUN}, root)
    assert reply["ok"] is False and "no halt record" in reply["error"]
    assert not (record / halted_run.HALTED_FILE).exists()


def test_orphan_with_no_fire_record_still_refuses(orphan) -> None:
    root, record = orphan
    assert op._handler({"run_id": RUN}, root)["ok"] is False
    assert not (record / halted_run.HALTED_FILE).exists()


def test_orphan_with_a_live_successor_refuses(orphan, monkeypatch: pytest.MonkeyPatch) -> None:
    root, record = orphan
    _fire(root, "a7a973fb", "exited")
    from coordinator_core.ops.dispatch_emit import halted_run_landed

    monkeypatch.setattr(halted_run_landed, "_live_successor", lambda r, rid: "warp-x-successor")
    assert op._handler({"run_id": RUN}, root)["ok"] is False
    assert not (record / halted_run.HALTED_FILE).exists()


def test_unreadable_fire_registry_fails_closed(orphan, monkeypatch: pytest.MonkeyPatch) -> None:
    root, record = orphan
    _fire(root, "a7a973fb", "exited")
    from coordinator_core.ops.dispatch_emit import staged_stall

    def boom(*a, **k):
        raise OSError("registry unreadable")

    monkeypatch.setattr(staged_stall, "fire_records_for_run", boom)
    assert op._handler({"run_id": RUN}, root)["ok"] is False
    assert not (record / halted_run.HALTED_FILE).exists()
