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
    monkeypatch.setattr(op, "_progress_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(op, "_mid_turn_sessions", set())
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


PROGRESS_BUDGET_S = 1.0


@pytest.mark.deliberate_wall_clock(reason="four refreshes sleep; the title must not wait for them")
def test_progress_title_is_not_delayed_by_four_cold_lifecycle_refreshes_and_terminal_title_survives(monkeypatch):
    cold = [f"00000000-0000-0000-0000-00000000004{i}" for i in range(4)]
    progress_sid = "00000000-0000-0000-0000-000000000049"
    titles = {}
    set_at = {}
    cold_started = threading.Barrier(5, timeout=5)
    release_cold = threading.Event()

    def handle(payload, event):
        sid = payload["session_id"]
        if event == "WorkflowProgress":
            titles[sid] = "completed"
            set_at[sid] = time.monotonic()
            return {"updated": True}
        captured = titles.get(sid, "running")
        if sid in cold:
            cold_started.wait()
            assert release_cold.wait(10)
        titles[sid] = captured
        return {"updated": True}

    monkeypatch.setattr(hook, "handle", handle)
    for sid in cold:
        assert op.refresh(_req("Stop", sid)) == {"accepted": True}
    cold_started.wait()
    assert op.refresh(_req("Stop", progress_sid)) == {"accepted": True, "skipped": "busy"}

    emitted = time.monotonic()
    ack = op.refresh(_req("WorkflowProgress", progress_sid))
    ack_elapsed = time.monotonic() - emitted
    assert ack == {"accepted": True}
    assert _wait(lambda: progress_sid in set_at)
    assert set_at[progress_sid] - emitted < PROGRESS_BUDGET_S
    assert ack_elapsed < PROGRESS_BUDGET_S

    assert op.refresh(_req("WorkflowProgress", cold[0])) == {"accepted": True, "queued": True}
    release_cold.set()
    assert _wait(lambda: not op._active_sessions and not op._pending_refreshes)
    assert titles[progress_sid] == "completed"
    assert titles[cold[0]] == "completed"
    assert all(titles[sid] == "running" for sid in cold[1:])


def test_a_lifecycle_refresh_queued_behind_the_progress_slot_still_runs(monkeypatch):
    cold = [f"00000000-0000-0000-0000-00000000005{i}" for i in range(4)]
    sid = "00000000-0000-0000-0000-000000000059"
    seen = []
    cold_started = threading.Barrier(5, timeout=5)
    release_cold, progress_started, release_progress = threading.Event(), threading.Event(), threading.Event()

    def handle(payload, event):
        if payload["session_id"] in cold:
            cold_started.wait()
            assert release_cold.wait(10)
        elif event == "WorkflowProgress":
            progress_started.set()
            assert release_progress.wait(10)
        seen.append((payload["session_id"], event))
        return {"updated": True}

    monkeypatch.setattr(hook, "handle", handle)
    for other in cold:
        op.refresh(_req("Stop", other))
    cold_started.wait()
    op.refresh(_req("WorkflowProgress", sid))
    assert progress_started.wait(5)
    assert op.refresh(_req("SubagentStop", sid)) == {"accepted": True, "queued": True}
    release_cold.set()
    assert _wait(lambda: op._active_sessions == {sid})
    release_progress.set()
    assert _wait(lambda: (sid, "SubagentStop") in seen)
    assert _wait(lambda: not op._active_sessions)
    assert op._progress_slots.acquire(blocking=False)
    op._progress_slots.release()


def test_refresh_without_session_id_is_refused():
    from coordinator_core.ipc import CallerFacingValidationError
    with pytest.raises(CallerFacingValidationError, match="session_id is required"):
        op.refresh({"event": "Stop", "cwd": "/tmp"})
    assert op._active_sessions == set() and op._pending_refreshes == []


def _gated(monkeypatch):
    gate = threading.Event()
    seen = []

    def handle(payload, event):
        assert gate.wait(5)
        seen.append((payload["session_id"], event, payload.get("transcript_path")))
        return {"updated": True}

    monkeypatch.setattr(hook, "handle", handle)
    return gate, seen


def test_one_mid_turn_waits_per_session_with_the_newest_payload(monkeypatch):
    sid = "00000000-0000-0000-0000-000000000050"
    gate, seen = _gated(monkeypatch)
    op.refresh(_req("Stop", sid))
    for name in ("a", "b", "c"):
        assert op.refresh({**_req("PostToolUse", sid), "transcript_path": name}) == {"accepted": True, "queued": True}
    gate.set()
    assert _wait(lambda: len(seen) == 2)
    time.sleep(0.05)
    assert [(event, path) for _, event, path in seen] == [("Stop", None), ("PostToolUse", "c")]


def test_mid_turn_is_dropped_when_every_worker_is_busy(monkeypatch):
    sids = [f"00000000-0000-0000-0000-00000000006{i}" for i in range(5)]
    gate, seen = _gated(monkeypatch)
    for sid in sids[:4]:
        op.refresh(_req("Stop", sid))
    assert op.refresh(_req("PostToolUse", sids[4])) == {"accepted": True, "skipped": "busy"}
    assert op._pending_refreshes == []
    gate.set()
    assert _wait(lambda: len(seen) == 4)


def test_lifecycle_refresh_is_queued_not_skipped_while_mid_turns_hold_workers(monkeypatch):
    sids = [f"00000000-0000-0000-0000-00000000007{i}" for i in range(5)]
    gate, seen = _gated(monkeypatch)
    for sid in sids[:4]:
        assert op.refresh(_req("PostToolUse", sid)) == {"accepted": True}
    assert op.refresh(_req("Stop", sids[4])) == {"accepted": True, "queued": True}
    gate.set()
    assert _wait(lambda: len(seen) == 5)
    assert (sids[4], "Stop", None) in seen


def test_mid_turn_never_displaces_or_outranks_queued_lifecycle_work(monkeypatch):
    sid = "00000000-0000-0000-0000-000000000080"
    other = "00000000-0000-0000-0000-000000000081"
    gate, seen = _gated(monkeypatch)
    monkeypatch.setattr(op, "MAX_PENDING_LIFECYCLE", 2)
    monkeypatch.setattr(op, "_refresh_slots", threading.BoundedSemaphore(1))
    op.refresh(_req("Stop", sid))
    op.refresh(_req("PostToolUse", sid))
    for event in ("SubagentStop", "SubagentStop"):
        assert op.refresh(_req(event, other)) == {"accepted": True, "queued": True}
    op.refresh(_req("WorkflowProgress", sid))
    op.refresh(_req("PostToolUse", sid))
    gate.set()
    assert _wait(lambda: len(seen) == 5)
    assert [event for _, event, _ in seen] == ["Stop", "SubagentStop", "SubagentStop", "WorkflowProgress", "PostToolUse"]
