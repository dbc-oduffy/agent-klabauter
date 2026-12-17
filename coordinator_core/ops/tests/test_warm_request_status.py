"""
coordinator_core.ops.tests.test_warm_request_status

Coverage for the "warm.request_status" op registration (C4,
docs/plans/2026-09-23-warm-dispatch-reconcile.md):

  - the op is registered (importing the module populates the IPC registry);
  - it is COMPUTE_ONLY in classification.py;
  - its key scope is "none" in op_scopes.py;
  - it is present in OP_MODULE_MAP, pointing at its own module;
  - the registered handler (cold/pool path) answers unknowable(no-resident-engine)
    only when no engine answers and no journal knows the key, and never
    not_received (resident-engine and journal answers: test_warm_request_status_resident);
  - a missing/blank `key` param is a ValueError (never a silent no-op).

Negative-spec: this suite does NOT exercise `dispatch_ack.AckStore` or the
`_serve_line` poll intercept — those are C3's surface. This handler is, by
contract (§ 9), never reached when a resident engine's store is visible.

Spec backlink: docs/plans/2026-09-23-warm-dispatch-reconcile.md § C4
"""

from __future__ import annotations

import pytest

import coordinator_core.ops.warm_request_status as wrs
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.op_scopes import OP_KEY_SCOPE
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.ipc import _REGISTRY


@pytest.fixture(autouse=True)
def _isolated_runtime_base(tmp_path, monkeypatch):
    """No resident engine and an empty journal: the handler sees only this temp base."""
    monkeypatch.setenv("COORDINATOR_WARM_RUNTIME_BASE", str(tmp_path / "rt"))


def test_op_is_registered():
    assert "warm.request_status" in _REGISTRY
    assert _REGISTRY["warm.request_status"] is wrs._warm_request_status


def test_classified_compute_only():
    assert OP_CLASSIFICATION["warm.request_status"] is OpClass.COMPUTE_ONLY


def test_key_scope_is_none():
    assert OP_KEY_SCOPE["warm.request_status"] == "none"


def test_registry_map_points_at_own_module():
    assert OP_MODULE_MAP["warm.request_status"] == "coordinator_core.ops.warm_request_status"


def test_handler_answers_unknowable_no_resident_engine_when_nothing_knows_the_key():
    result = wrs._warm_request_status({"key": "1234-5678"}, repo_root=None)
    assert result["state"] == "unknowable"
    assert result["reason"] == "no-resident-engine"
    assert result["engine_boot_ns"] is None
    assert result["engine_pid"] is None


def test_handler_never_answers_not_received():
    result = wrs._warm_request_status({"key": "1234-5678"}, repo_root=None)
    assert result["state"] != "not_received"


def test_handler_answers_under_process_budget():
    import time

    start = time.process_time()
    wrs._warm_request_status({"key": "1234-5678"}, repo_root=None)
    assert time.process_time() - start < 0.5


def test_poll_after_timeout_answers_from_store_without_waiting_on_the_op():
    """Production poll path: an admitted record past its deadline answers at once,
    while the op's own thread is still running and the store lock is free."""
    import time

    from coordinator_core.warm import dispatch_ack, server

    store = dispatch_ack.AckStore(executing_bound=lambda _m: 0.02, boot_ns=0)
    key = dispatch_ack.mint_key()
    assert store.admit(key, "ceremony.commit_v2")
    time.sleep(0.08)  # overdue window is [0.02, 0.2): bound and 10x bound
    original = server._ack_store
    server._ack_store = store
    try:
        start_wall = time.perf_counter()
        start_cpu = time.process_time()
        answer = server._store_poll({"key": key})
        wall = time.perf_counter() - start_wall
        cpu = time.process_time() - start_cpu
    finally:
        server._ack_store = original
    assert answer["state"] == dispatch_ack.STATE_EXECUTING
    assert answer["overdue"] is True
    assert cpu < 0.5
    assert wall < 0.5


def test_dispatch_key_alias_answers_like_key():
    assert wrs._warm_request_status({"dispatch_key": "1234-5678"}, repo_root=None) == wrs._warm_request_status(
        {"key": "1234-5678"}, repo_root=None
    )


def test_store_poll_dispatch_key_alias_matches_key():
    from coordinator_core.warm import dispatch_ack, server

    original = server._ack_store
    store = dispatch_ack.AckStore(boot_ns=0)
    server._ack_store = store
    try:
        key = dispatch_ack.mint_key()
        assert store.admit(key, "ceremony.commit_v2")
        by_key = server._store_poll({"key": key})
        by_alias = server._store_poll({"dispatch_key": key})
    finally:
        server._ack_store = original
    assert by_alias is not None and by_alias == by_key


@pytest.mark.parametrize("params", [{}, {"key": ""}, {"key": None}, {"dispatch_key": ""}])
def test_missing_or_blank_key_is_value_error(params):
    with pytest.raises(ValueError):
        wrs._warm_request_status(params, repo_root=None)


def _leg_fixture(tmp_path, monkeypatch, receipt, owner_alive=False):
    import json

    from coordinator_core.ops import test_leg_job as job
    from coordinator_core.warm import breadcrumb, dispatch_ack

    run = tmp_path / "scratch" / "warp" / "ask-20261214T100000-aaaaaa"
    run.mkdir(parents=True)
    plan = run / "manifest.json"
    plan.write_text(json.dumps({"run_id": run.name}), encoding="utf-8")
    if receipt is not None:
        job.write_receipt(plan, tmp_path, receipt)
    engine = tmp_path / "engine"
    journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(engine))
    subject = {"plan_path": str(plan), "run_base_sha": "abc1234"}
    assert dispatch_ack.record_pool_intent(
        journal, "k-leg", "dispatch.test_leg", repo_root=tmp_path, subject=subject)
    monkeypatch.setattr(dispatch_ack, "_intent_owner_alive", lambda intent: owner_alive)
    monkeypatch.setattr(wrs, "_may_reach_shared_engine", lambda: True)
    monkeypatch.setattr(wrs, "_candidate_roots", lambda: [engine])
    return engine


def _ended(**over):
    base = {
        "state": "done", "job_id": "j", "pid": 0, "started_at": "t0", "ended_at": "t1", "plan_path": "p",
        "run_base_sha": "abc1234", "targets": ["t"], "result_path": "r", "verdict": "APPROVED",
    }
    return {**base, **over}


def test_resident_unknowable_for_a_test_leg_key_answers_the_receipt_verdict(tmp_path, monkeypatch):
    _leg_fixture(tmp_path, monkeypatch, _ended())
    foreign = {"state": "unknowable", "reason": "foreign-engine", "engine_boot_ns": 1, "engine_pid": 2}
    monkeypatch.setattr(wrs, "_dial_resident_engine", lambda root, key, expect: dict(foreign))
    result = wrs._warm_request_status({"key": "k-leg"}, repo_root=None)
    assert result["state"] == "finished"
    assert result["test_leg"] == {"state": "done", "verdict": "APPROVED", "job_id": "j"}


def test_resident_unknowable_for_a_key_without_a_test_leg_intent_stays_unknowable(tmp_path, monkeypatch):
    _leg_fixture(tmp_path, monkeypatch, _ended())
    foreign = {"state": "unknowable", "reason": "foreign-engine", "engine_boot_ns": 1, "engine_pid": 2}
    monkeypatch.setattr(wrs, "_dial_resident_engine", lambda root, key, expect: dict(foreign))
    assert wrs._warm_request_status({"key": "other-key"}, repo_root=None) == foreign


def test_journal_answers_not_run_when_no_receipt_and_never_a_pass(tmp_path, monkeypatch):
    _leg_fixture(tmp_path, monkeypatch, None)
    monkeypatch.setattr(wrs, "_dial_resident_engine", lambda root, key, expect: None)
    result = wrs._warm_request_status({"key": "k-leg"}, repo_root=None)
    assert result["state"] == "not_received"
    assert result["outcome"] == "not-dispatched"
    assert result["test_leg"]["state"] == "not_run"


def test_live_owner_or_live_receipt_leaves_the_journal_answer_unset(tmp_path, monkeypatch):
    import os

    engine = _leg_fixture(tmp_path, monkeypatch, _ended(state="running", ended_at=None, pid=os.getpid()))
    from coordinator_core.warm import breadcrumb, dispatch_ack

    journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(engine))
    assert wrs._test_leg_answer(journal, "k-leg") is None
    monkeypatch.setattr(dispatch_ack, "_intent_owner_alive", lambda intent: True)
    assert wrs._test_leg_answer(journal, "k-leg") is None
