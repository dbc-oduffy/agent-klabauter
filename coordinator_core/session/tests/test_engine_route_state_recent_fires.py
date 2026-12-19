"""The engine-worker proof reads one pointer per worker; the headless fires dir is listed at most once per process."""
import json
import os

import pytest

from coordinator_core.session import engine_route_state as ers
from coordinator_core.session import worker_pointers


def _fire(base, name, mtime, receipt=None, point=False):
    fire = base / name
    agent = fire / "agents" / "1"
    agent.mkdir(parents=True)
    (fire / "journal.jsonl").write_text("", encoding="utf-8")
    os.utime(fire / "journal.jsonl", (mtime, mtime))
    if receipt is not None:
        (agent / "process.json").write_text(json.dumps(receipt), encoding="utf-8")
        if point:
            worker_pointers.write_pointer(agent, worker_pointers.KIND_SESSION, receipt["native_thread_id"])
    return agent


@pytest.fixture
def listings(monkeypatch):
    worker_pointers._BACKFILLED.clear()
    calls: list[str] = []
    real = ers._recent_headless_agent_files

    def spy(base, name, limit=64):
        calls.append(name)
        return real(base, name, limit)

    monkeypatch.setattr(ers, "_recent_headless_agent_files", spy)
    return calls


def _base(tmp_path):
    return tmp_path / ".coordinator-local" / "coordinator-sessions" / "workflow-fires" / "headless"


PAYLOAD = {"session_id": "worker-sid", "env": {}}


def test_a_worker_of_an_older_live_fire_is_proven_by_its_pointer(tmp_path, listings):
    base = _base(tmp_path)
    _fire(base, "live", 1_000_000, {"native_thread_id": "worker-sid", "broker_root_session_id": "em-sid"}, point=True)
    for i in range(40):
        _fire(base, f"newer{i:03d}", 2_000_000 + i)
    assert ers.is_non_em_worker_payload({**PAYLOAD, "cwd": str(tmp_path)}) is True
    assert listings == []


def test_the_second_call_without_a_pointer_lists_nothing(tmp_path, listings):
    base = _base(tmp_path)
    _fire(base, "f", 1_000_000, {"native_thread_id": "other", "broker_root_session_id": "em-sid"})
    payload = {**PAYLOAD, "cwd": str(tmp_path)}
    assert ers.is_non_em_worker_payload(payload) is False
    first = len(listings)
    assert first >= 1
    assert ers.is_non_em_worker_payload(payload) is False
    assert len(listings) == first


def test_workers_running_at_upgrade_are_filled_from_one_scan(tmp_path, listings):
    base = _base(tmp_path)
    _fire(base, "live", 2_000_000, {"native_thread_id": "worker-sid", "broker_root_session_id": "em-sid"})
    payload = {**PAYLOAD, "cwd": str(tmp_path)}
    assert ers.is_non_em_worker_payload(payload) is True
    after_first = len(listings)
    assert ers.is_non_em_worker_payload(payload) is True
    assert len(listings) == after_first


def test_a_stale_pointer_proves_nothing(tmp_path, listings):
    base = _base(tmp_path)
    agent = _fire(base, "f", 1_000_000, {"native_thread_id": "someone-else", "broker_root_session_id": "em-sid"})
    worker_pointers.write_pointer(agent, worker_pointers.KIND_SESSION, "worker-sid")
    assert ers.is_non_em_worker_payload({**PAYLOAD, "cwd": str(tmp_path)}) is False


def test_a_receipt_naming_its_own_session_as_broker_is_no_proof(tmp_path, listings):
    base = _base(tmp_path)
    _fire(base, "f", 1_000_000, {"native_thread_id": "worker-sid", "broker_root_session_id": "worker-sid"}, point=True)
    assert ers.is_non_em_worker_payload({**PAYLOAD, "cwd": str(tmp_path)}) is False
