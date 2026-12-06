"""codex_status.refresh runs one session's requests in arrival order and never drops a SubagentStop."""
import threading
import time

import pytest

from coordinator_core.codex_status import hook
from coordinator_core.ops import codex_status as op


def _wait(predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(op, "_refresh_slots", threading.BoundedSemaphore(op.MAX_CONCURRENT_REFRESHES))
    monkeypatch.setattr(op, "_active_sessions", set())
    monkeypatch.setattr(op, "_pending_refreshes", [])
    monkeypatch.setattr(hook, "record_result", lambda *a, **k: None)
    yield
    assert _wait(lambda: not op._active_sessions and not op._pending_refreshes)


def _req(event, sid):
    return {"event": event, "session_id": sid, "cwd": "/tmp"}


def test_stop_captures_running_workflow_completed_stop_publishes_last(monkeypatch):
    sid = "00000000-0000-0000-0000-000000000001"
    state = {"title": "running"}
    published = []
    stop_captured = threading.Event()
    release_stop = threading.Event()

    def handle(payload, event):
        if event == "Stop":
            captured = state["title"]
            stop_captured.set()
            assert release_stop.wait(5)
            published.append(captured)
        else:
            state["title"] = "completed"
            published.append(state["title"])
        return {"updated": True}

    monkeypatch.setattr(hook, "handle", handle)
    op.refresh(_req("Stop", sid))
    assert stop_captured.wait(5)
    op.refresh(_req("WorkflowProgress", sid))
    time.sleep(0.1)
    assert published == []
    release_stop.set()
    assert _wait(lambda: len(published) == 2)
    assert published == ["running", "completed"]


def test_same_session_requests_run_in_arrival_order_and_none_coalesced(monkeypatch):
    sid = "00000000-0000-0000-0000-000000000002"
    seen = []
    gate = threading.Event()

    def handle(payload, event):
        if not seen:
            assert gate.wait(5)
        seen.append(event)
        return {"updated": True}

    monkeypatch.setattr(hook, "handle", handle)
    order = ["Stop", "SubagentStop", "SubagentStop", "WorkflowProgress", "SubagentStop"]
    for n, event in enumerate(order):
        assert op.refresh(_req(event, sid)) == ({"accepted": True} if n == 0 else {"accepted": True, "queued": True})
    gate.set()
    assert _wait(lambda: len(seen) == len(order))
    assert seen == order


def test_four_sessions_busy_fifth_subagent_stop_is_queued_not_lost_and_stop_is_skipped(monkeypatch):
    sids = [f"00000000-0000-0000-0000-00000000001{i}" for i in range(5)]
    gate = threading.Event()
    done = []

    def handle(payload, event):
        assert gate.wait(5)
        done.append((payload["session_id"], event))
        return {"updated": True}

    monkeypatch.setattr(hook, "handle", handle)
    for sid in sids[:4]:
        assert op.refresh(_req("Stop", sid)) == {"accepted": True}
    assert op.refresh(_req("Stop", sids[4])) == {"accepted": True, "skipped": "busy"}
    assert op.refresh(_req("SubagentStop", sids[4])) == {"accepted": True, "queued": True}
    gate.set()
    assert _wait(lambda: len(done) == 5)
    assert (sids[4], "SubagentStop") in done
    assert (sids[4], "Stop") not in done


def test_different_sessions_run_concurrently(monkeypatch):
    sids = [f"00000000-0000-0000-0000-00000000002{i}" for i in range(4)]
    barrier = threading.Barrier(4, timeout=5)
    done = []

    def handle(payload, event):
        barrier.wait()
        done.append(payload["session_id"])
        return {"updated": True}

    monkeypatch.setattr(hook, "handle", handle)
    for sid in sids:
        op.refresh(_req("Stop", sid))
    assert _wait(lambda: len(done) == 4)


def test_failed_request_does_not_strand_the_rest_of_the_session_queue(monkeypatch):
    sid = "00000000-0000-0000-0000-000000000003"
    seen = []

    def handle(payload, event):
        seen.append(event)
        if event == "Stop":
            raise RuntimeError("boom")
        return {"updated": True}

    monkeypatch.setattr(hook, "handle", handle)
    op.refresh(_req("Stop", sid))
    op.refresh(_req("SubagentStop", sid))
    assert _wait(lambda: len(seen) == 2)


def test_refresh_without_session_id_is_refused():
    from coordinator_core.ipc import CallerFacingValidationError
    with pytest.raises(CallerFacingValidationError, match="session_id is required"):
        op.refresh({"event": "Stop", "cwd": "/tmp"})
    assert op._active_sessions == set() and op._pending_refreshes == []
