"""The pre-pytest co-tenant reads (`foreign_untracked`, `key_for`) read each holder's liveness and the claim index once per scan."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.git import call_io_scope
from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_run, test_result_reuse

pytestmark = pytest.mark.complete


def test_holder_liveness_is_computed_once_per_holder_inside_a_scope(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(co_tenant_owner, "_probe_liveness", lambda root, rid: calls.append(rid) or co_tenant_owner.LIVE)
    with call_io_scope.call_io_scope():
        for _ in range(5):
            assert co_tenant_owner.holder_liveness(tmp_path, "run-a") == co_tenant_owner.LIVE
        co_tenant_owner.holder_liveness(tmp_path, "run-b")
    assert calls == ["run-a", "run-b"]


def test_holder_liveness_outside_a_scope_reads_fresh_every_call(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(co_tenant_owner, "_probe_liveness", lambda root, rid: calls.append(rid) or co_tenant_owner.NOT_LIVE)
    co_tenant_owner.holder_liveness(tmp_path, "run-a")
    co_tenant_owner.holder_liveness(tmp_path, "run-a")
    assert calls == ["run-a", "run-a"]


def test_foreign_untracked_builds_the_claim_index_once_for_many_paths(tmp_path, monkeypatch):
    builds: list = []
    monkeypatch.setattr(co_tenant_owner, "_claim_index", lambda root, rid: builds.append(rid) or {"z.py": ("run-z",)})
    for paths in (["a.py", "b.py", "c.py"], ["d.py"]):
        co_tenant_owner.foreign_untracked(tmp_path, "run-x", paths)
    assert builds == ["run-x", "run-x"]  # one per scan; the scan opens its own scope
    builds.clear()
    with call_io_scope.call_io_scope():
        co_tenant_owner.foreign_untracked(tmp_path, "run-x", ["a.py"])
        co_tenant_owner.foreign_untracked(tmp_path, "run-x", ["b.py"])
    assert builds == ["run-x"]


def test_foreign_untracked_scope_does_not_leak_to_the_caller(tmp_path, monkeypatch):
    monkeypatch.setattr(co_tenant_owner, "_claim_index", lambda root, rid: {})
    assert not call_io_scope.scope_open()
    co_tenant_owner.foreign_untracked(tmp_path, "run-x", ["a.py"])
    assert not call_io_scope.scope_open()


def test_key_for_runs_the_overlay_split_inside_one_scope(tmp_path, monkeypatch):
    seen: list = []

    def overlay(root, run_id):
        seen.append(call_io_scope.scope_open())
        return {}

    monkeypatch.setattr(test_result_reuse, "overlay_blob_shas", overlay)
    key = test_result_reuse.key_for(tmp_path, "run-x", ["tests/test_a.py"], head_sha="a" * 40)
    assert key and seen == [True]
    assert not call_io_scope.scope_open()


def test_fire_records_are_listed_once_per_scope(tmp_path, monkeypatch):
    listed: list = []
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: listed.append(root) or [])
    with call_io_scope.call_io_scope():
        for rid in ("a", "b", "c"):
            assert halted_run.fire_live(tmp_path, rid) is False
    assert len(listed) == 1
    halted_run.fire_live(tmp_path, "a")
    halted_run.fire_live(tmp_path, "a")
    assert len(listed) == 3


def test_fire_live_reads_a_live_record_through_the_memoised_listing(tmp_path, monkeypatch):
    record = {"run_id": "run-live", "state": "pending"}
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: [record])
    monkeypatch.setattr(halted_run, "fire_record_matches_run", lambda rec, rid: rec.get("run_id") == rid)
    monkeypatch.setattr(halted_run, "fire_record_attached", lambda rec: rec is record)
    with call_io_scope.call_io_scope():
        assert halted_run.fire_live(tmp_path, "run-live") is True
        assert halted_run.fire_live(tmp_path, "run-other") is False


def test_fire_live_a_missing_registry_is_not_live_and_an_unlistable_one_is(tmp_path, monkeypatch):
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: None)
    assert halted_run.fire_live(tmp_path, "r") is False
    monkeypatch.setattr(halted_run, "_fire_records", lambda root: True)
    assert halted_run.fire_live(tmp_path, "r") is True


@pytest.mark.parametrize("stage,expected", [("halted", False), ("landed", False), ("resuming", True)])
def test_recent_heartbeat_with_no_activity_stamp_refuses_a_terminal_stage(tmp_path, monkeypatch, stage, expected):
    monkeypatch.setattr(co_tenant_owner.ask_contract, "read_run_stage", lambda root, rid: {"stage": stage})
    assert co_tenant_owner._recent_heartbeat(tmp_path, "run-x") is expected
