"""A held guard lane answers a DR-402 allow-and-say-so verdict, and one hook op cannot take every worker.

Drives the real `_ServerContext._serve_queued` -> `_pool_dispatch` path with a thread-backed guard pool.
A held guard is a body parked on an event whose caller gave up at the (shortened) hook-lane budget, which
is what makes its future overdue.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import _engine_landing
from coordinator_core.warm import hook_http, server, telemetry
from coordinator_core.warm import warm_guard_result

_HELD_OP = "hooks.preuse_bash_dispatch"
_OTHER_OP = "hooks.preuse_write_dispatch"
_THIRD_OP = "hooks.guard_editor_python_direct"
_BUDGET_SECS = 0.2


class _VersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


class _FakeIO:
    def __init__(self, method: str, request_id: int, event: str = "PreToolUse") -> None:
        params = {"payload": {"hook_event_name": event, "session_id": "s-held"}}
        frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params, "_engine_token": "t"}
        self._lines = [(json.dumps(frame) + "\n").encode("utf-8")]
        self.written: list = []

    def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    def write(self, data: bytes) -> None:
        self.written.append(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


def _wait(predicate, secs: float) -> bool:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


@pytest.fixture
def lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    release = threading.Event()
    held_ops = {_HELD_OP}

    def _body(msg, caller):
        if msg["method"] in held_ops:
            release.wait(30.0)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ran": msg["method"]}}

    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _body)
    monkeypatch.setattr(_engine_landing, "_import_identity", None, raising=False)
    monkeypatch.setattr(server, "_journal_landed", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_op_may_mutate", lambda method: method == "memo.send")
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _BUDGET_SECS)
    monkeypatch.setattr(telemetry, "flush_requests", lambda *_a, **_k: None)
    ctx = server._ServerContext(name="pipe-held", sid="sid-held", version_state=_VersionState(), engine_root=tmp_path)
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    ctx._dispatch_pool = concurrent.futures.ThreadPoolExecutor(max_workers=server._dispatch_pool_size() + 4)
    ctx._guard_pool = concurrent.futures.ThreadPoolExecutor(max_workers=server._guard_pool_workers())
    monkeypatch.setattr(ctx, "_recycle_wedged_guard_pool", lambda _pool: False)
    monkeypatch.setattr(ctx, "_start_guard_standby", lambda *_a, **_k: None)
    try:
        yield ctx, release, held_ops
    finally:
        release.set()
        ctx._dispatch_pool.shutdown(wait=True, cancel_futures=True)
        ctx._guard_pool.shutdown(wait=True, cancel_futures=True)


def _context(reply: dict) -> str:
    return reply["result"]["hookSpecificOutput"]["additionalContext"]


def _call(ctx, op: str, request_id: int, event: str = "PreToolUse") -> dict:
    io = _FakeIO(op, request_id, event)
    ctx._serve_queued(io, (time.time(), 0), lane="guard")
    return json.loads(io.written[0])


def _hold(ctx, op: str, count: int, first_id: int) -> None:
    for i in range(count):
        _call(ctx, op, first_id + i)
    assert _wait(lambda: len([h for h in ctx._guard_overdue_holders() if h[0] == op]) == count, 5.0)


def test_over_cap_hook_op_gets_a_verdict_and_another_hook_op_still_runs(lane) -> None:
    ctx, _release, _held = lane
    cap = server._guard_held_per_op_cap()
    assert cap == server._guard_pool_workers() - 1
    _hold(ctx, _HELD_OP, cap, 100)

    over = _call(ctx, _HELD_OP, 200)
    assert "error" not in over, over
    assert "permissionDecision" not in json.dumps(over)
    assert _HELD_OP in _context(over)
    assert "allowed, not evaluated" in _context(over)
    assert "guard did not run" in over["result"]["systemMessage"]
    assert _HELD_OP not in over["result"]["systemMessage"]
    assert "busy" in over["result"]["systemMessage"]
    assert "did not answer in time" not in over["result"]["systemMessage"]
    disposition, _reason = warm_guard_result.interpret(True, over)
    assert disposition == warm_guard_result.NO_OBJECTION

    other = _call(ctx, _OTHER_OP, 201)
    assert other["result"] == {"ran": _OTHER_OP}


def test_under_cap_hook_op_is_still_submitted_not_answered_with_the_verdict(lane) -> None:
    ctx, release, held = lane
    cap = server._guard_held_per_op_cap()
    _hold(ctx, _HELD_OP, cap - 1, 300)
    held.discard(_HELD_OP)
    reply = _call(ctx, _HELD_OP, 400)
    assert reply["result"] == {"ran": _HELD_OP}


def test_every_worker_held_gives_a_hook_op_the_verdict_naming_holders(lane) -> None:
    ctx, _release, held = lane
    held.add(_OTHER_OP)
    cap = server._guard_held_per_op_cap()
    _hold(ctx, _HELD_OP, cap, 500)
    _hold(ctx, _OTHER_OP, server._guard_pool_workers() - cap, 600)
    assert len(ctx._guard_overdue) >= server._guard_pool_workers()

    reply = _call(ctx, _THIRD_OP, 700)
    assert "error" not in reply, reply
    text = _context(reply)
    assert _HELD_OP in text and _OTHER_OP in text
    assert "every guard worker is held" in text
    assert "permissionDecision" not in json.dumps(reply)


@pytest.mark.parametrize("event", ["Stop", "SubagentStop"])
def test_a_held_verdict_on_a_continuation_event_carries_no_context(lane, event) -> None:
    ctx, _release, held = lane
    held.add(_OTHER_OP)
    cap = server._guard_held_per_op_cap()
    _hold(ctx, _HELD_OP, cap, 1100)
    _hold(ctx, _OTHER_OP, server._guard_pool_workers() - cap, 1200)

    reply = _call(ctx, _THIRD_OP, 1300, event)
    assert "additionalContext" not in json.dumps(reply)
    assert "guard did not run" in reply["result"]["systemMessage"]
    body = hook_http.interpret_result(event, json.dumps(reply).encode("utf-8"))
    assert "additionalContext" not in json.dumps(body)
    assert "guard did not run" in body["systemMessage"]


def test_every_worker_held_still_refuses_a_light_mutating_op_determinately(lane) -> None:
    ctx, _release, held = lane
    held.add(_OTHER_OP)
    cap = server._guard_held_per_op_cap()
    _hold(ctx, _HELD_OP, cap, 800)
    _hold(ctx, _OTHER_OP, server._guard_pool_workers() - cap, 900)

    reply = _call(ctx, "memo.send", 1000)
    assert "result" not in reply, reply
    assert reply["error"]["message"] == server._POOL_NOT_STARTED_MESSAGE


_FAST_VERDICT_SECS = 0.5
_LONG_BUDGET_SECS = 3.0


def _timed_call(ctx, op: str, request_id: int) -> "tuple[dict, float]":
    t0 = time.monotonic()
    reply = _call(ctx, op, request_id)
    return reply, time.monotonic() - t0


def test_gate_full_of_not_overdue_holders_answers_the_verdict_inside_the_doors_first_read(lane, monkeypatch) -> None:
    ctx, _release, _held = lane
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _LONG_BUDGET_SECS)
    workers = server._guard_pool_workers()
    threads = [
        threading.Thread(target=_call, args=(ctx, _HELD_OP, 2000 + i), daemon=True) for i in range(workers)
    ]
    for t in threads:
        t.start()
    gate = ctx._guard_gate()
    assert _wait(lambda: gate._free == 0, 5.0)
    assert not ctx._guard_overdue_holders()

    reply, took = _timed_call(ctx, _OTHER_OP, 2100)
    assert took < _FAST_VERDICT_SECS, took
    assert "every guard worker is held" in _context(reply)
    assert _HELD_OP in _context(reply)
    assert "permissionDecision" not in json.dumps(reply)


def test_free_gate_slot_but_every_worker_still_held_answers_the_verdict_inside_the_doors_first_read(lane, monkeypatch) -> None:
    ctx, release, _held = lane
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _LONG_BUDGET_SECS)
    pool = ctx._ensure_guard_pool()
    for i in range(server._guard_pool_workers()):
        fut = pool.submit(release.wait, 30.0)
        ctx._track_pool_task(fut, _HELD_OP, f"k{i}", guard=True)
    assert ctx._guard_gate()._free == server._guard_pool_workers()

    reply, took = _timed_call(ctx, _OTHER_OP, 2200)
    assert took < _FAST_VERDICT_SECS, took
    assert "every guard worker is held" in _context(reply)
    assert _HELD_OP in _context(reply)


def test_a_hook_op_is_still_submitted_while_one_guard_worker_is_idle(lane, monkeypatch) -> None:
    ctx, release, _held = lane
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _LONG_BUDGET_SECS)
    pool = ctx._ensure_guard_pool()
    for i in range(server._guard_pool_workers() - 1):
        fut = pool.submit(release.wait, 30.0)
        ctx._track_pool_task(fut, _HELD_OP, f"k{i}", guard=True)

    reply, took = _timed_call(ctx, _OTHER_OP, 2300)
    assert reply["result"] == {"ran": _OTHER_OP}
    assert took < _FAST_VERDICT_SECS, took


class _ColdPool:
    """A guard pool whose workers never come up: every submit returns a future no worker picks up."""

    def __init__(self) -> None:
        self.futures: list = []

    def submit(self, *_a, **_k):
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self.futures.append(fut)
        return fut

    def shutdown(self, *_a, **_k) -> None:
        pass


def test_a_hook_op_on_a_cold_guard_pool_answers_the_verdict_at_its_own_deadline(lane, monkeypatch) -> None:
    ctx, _release, _held = lane
    cold = _ColdPool()
    ctx._guard_pool.shutdown(wait=True, cancel_futures=True)
    ctx._guard_pool = cold

    reply, took = _timed_call(ctx, _OTHER_OP, 2400)
    assert "error" not in reply, reply
    assert "every guard worker is held" in _context(reply) or "allowed, not evaluated" in _context(reply)
    assert "permissionDecision" not in json.dumps(reply)
    assert took < _BUDGET_SECS + _FAST_VERDICT_SECS, took
    assert len(cold.futures) == 1
    assert cold.futures[0].cancelled()


def test_an_invoke_from_argv_hook_frame_gets_the_exit_zero_stderr_notice() -> None:
    msg = {"jsonrpc": "2.0", "id": 5, "method": "invoke.from_argv", "params": {}}
    reply = server._guard_held_verdict(msg, [(_HELD_OP, 12.0)], over_cap=True)
    assert reply["result"]["exit_code"] == 0
    assert "allowed, not evaluated" in reply["result"]["stderr"]
    assert _HELD_OP in reply["result"]["stderr"]


def test_the_verdict_text_is_read_by_the_door_as_no_objection_with_the_notice() -> None:
    msg = {"id": 1, "method": _HELD_OP, "params": {"payload": {"hook_event_name": "PreToolUse"}}}
    reply = server._guard_held_verdict(msg, [], over_cap=False)
    body = hook_http.interpret_result("PreToolUse", json.dumps(reply).encode("utf-8"))
    assert "permissionDecision" not in json.dumps(body)
    assert "allowed, not evaluated" in json.dumps(body)
