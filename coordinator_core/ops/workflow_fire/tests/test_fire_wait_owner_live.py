"""fire_wait never replies terminal while the owner's PID+birth match, and observed_at never steps back."""
import json
import os
import time

import pytest

from coordinator_core.locked_write import LockTimeout
from coordinator_core.ops.workflow_fire import fire, notify, run_feed, wait

BIRTH = 1_000_000.0


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "fires"
    reg.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: reg)
    monkeypatch.setattr(fire, "_refresh_record_state", lambda record, *a: record)
    monkeypatch.setattr(fire, "_pid_birth", lambda pid: BIRTH)
    return reg


@pytest.fixture
def lock_timeout(monkeypatch):
    def refuse(*a, **kw):
        raise LockTimeout("busy")

    monkeypatch.setattr("coordinator_core.locked_write.held_lock", refuse)


def put_dead_owner_settle(registry, tmp_path, birth=BIRTH):
    record = {
        "fire_id": "f1", "state": "exited", "outcome": "failed", "exit_code": 1, "run_id": "r1",
        "executor": "headless", "repo_root": str(tmp_path), "started_at": time.time(), "timeout_s": 600,
        "outcome_basis": notify.DEAD_OWNER_BASIS, "notify_owner_pid": os.getpid(), "notify_owner_birth": birth,
        "owner_death_settled_at": time.time(),
    }
    (registry / "f1.json").write_text(json.dumps(record), encoding="utf-8")


def call():
    return wait._workflow_fire_wait({"fire_id": "f1"})


def test_live_owner_with_lock_timeout_never_replies_exited(registry, tmp_path, lock_timeout):
    put_dead_owner_settle(registry, tmp_path)
    reply = call()
    assert reply["state"] == "running"
    assert reply["outcome"] is None and reply["outcome_basis"] is None and reply["exit_code"] is None
    assert reply["reason"] is None and reply["commit_sha"] is None
    assert reply["run_view"]["terminal_outcome"] is None


def test_birth_mismatch_still_replies_exited(registry, tmp_path, lock_timeout):
    put_dead_owner_settle(registry, tmp_path, birth=5.0)
    reply = call()
    assert reply["state"] == "exited" and reply["outcome_basis"] == notify.DEAD_OWNER_BASIS


def test_running_fire_pays_no_owner_probe(registry, tmp_path, monkeypatch):
    record = {"fire_id": "f1", "state": "running", "run_id": "r1", "executor": "headless",
              "repo_root": str(tmp_path), "started_at": time.time()}
    (registry / "f1.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(notify, "_headless_owner_verdict", lambda rec: pytest.fail("probed a running fire"))
    monkeypatch.setattr(notify, "_headless_owner_live", lambda rec: True)
    assert call()["state"] == "running"


@pytest.mark.parametrize(
    "first, second, expected",
    [
        ("2026-12-16T10:00:00+00:00", "2026-12-16T10:05:00+00:00", "2026-12-16T10:05:00+00:00"),
        ("2026-12-16T10:05:00+00:00", "2026-12-16T10:00:00+00:00", "2026-12-16T10:05:00+00:00"),
        ("2026-12-16T10:05:00Z", "2026-12-16T10:00:00+00:00", "2026-12-16T10:05:00Z"),
        (None, "2026-12-16T10:00:00+00:00", "2026-12-16T10:00:00+00:00"),
        ("2026-12-16T10:00:00+00:00", None, "2026-12-16T10:00:00+00:00"),
        ("garbage", "2026-12-16T10:00:00+00:00", "2026-12-16T10:00:00+00:00"),
        (None, None, None),
    ],
)
def test_later_stamp(first, second, expected):
    assert wait._later_stamp(first, second) == expected


def test_observed_at_is_non_decreasing_across_two_calls(registry, tmp_path, monkeypatch):
    record = {"fire_id": "f1", "state": "running", "run_id": "r1", "executor": "headless",
              "repo_root": str(tmp_path), "started_at": time.time(), "timeout_s": 600,
              "status_checked_at_iso": "2026-12-16T10:05:00+00:00"}
    (registry / "f1.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(notify, "_headless_owner_live", lambda rec: False)
    monkeypatch.setattr(notify, "_headless_owner_verdict", lambda rec: "doubt")
    stage_stamp = {"value": "2026-12-16T10:00:00+00:00"}
    monkeypatch.setattr(run_feed, "run_view", lambda root, rec: {
        "run_id": "r1", "fire_id": "f1", "stage": "build", "phase": None, "terminal_outcome": None,
        "observed_at": stage_stamp["value"]})
    monkeypatch.setattr(wait, "_headless_view", lambda rec: {
        "stage": "build", "phase": None, "terminal_outcome": None, "observed_at": rec.get("status_checked_at_iso")})
    first = call()["run_view"]["observed_at"]
    stage_stamp["value"] = "2026-12-16T10:01:00+00:00"
    second = call()["run_view"]["observed_at"]
    assert first > stage_stamp["value"]
    assert second >= first
