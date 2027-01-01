"""A held guard lane answers a PreToolUse question in the server; without that answer only an irreversible
command goes cold. Any other hook call gets a verdict that says the guard did not run, and one hook op cannot
take every worker.

Drives the real `_ServerContext._serve_queued` -> `_pool_dispatch` path with a thread-backed guard pool.
A held guard is a body parked on an event whose caller gave up at the (shortened) hook-lane budget, which
is what makes its future overdue.
"""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import _engine_landing
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.warm import dispatch_ack, hook_http, server, telemetry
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
    def __init__(self, method: str, request_id: int, event: str = "PostToolUse", tool: str = "Bash",
                 command: str = "ls") -> None:
        params = {"payload": {"hook_event_name": event, "session_id": "s-held", "tool_name": tool,
                              "tool_input": {"command": command}}}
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


def _call(ctx, op: str, request_id: int, event: str = "PostToolUse", tool: str = "Bash",
          command: str = "ls") -> dict:
    io = _FakeIO(op, request_id, event, tool, command)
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


def _timed_call(ctx, op: str, request_id: int, event: str = "PostToolUse") -> "tuple[dict, float]":
    t0 = time.monotonic()
    reply = _call(ctx, op, request_id, event)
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


def test_a_held_foreign_hook_is_answered_by_state_so_the_door_starts_the_script() -> None:
    msg = {"jsonrpc": "2.0", "id": 6, "method": "hooks.foreign_hook", "params": {"ticket": "t"}}
    reply = server._guard_held_verdict(msg, [(_HELD_OP, 12.0)], over_cap=False)
    held = {"state": "held", "exit_code": 0, "stdout": "", "stderr": ""}
    assert reply == {"jsonrpc": "2.0", "id": 6, "result": held}


def test_the_verdict_text_is_read_by_the_door_as_no_objection_with_the_notice() -> None:
    msg = {"id": 1, "method": _HELD_OP, "params": {"payload": {"hook_event_name": "PreToolUse"}}}
    reply = server._guard_held_verdict(msg, [], over_cap=False)
    body = hook_http.interpret_result("PreToolUse", json.dumps(reply).encode("utf-8"))
    assert "permissionDecision" not in json.dumps(body)
    assert "allowed, not evaluated" in json.dumps(body)


def test_any_number_of_slow_foreign_hooks_leaves_a_worker_for_dispatch_event(lane, monkeypatch) -> None:
    ctx, release, held_ops = lane
    monkeypatch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _LONG_BUDGET_SECS)
    held_ops.add("hooks.foreign_hook")
    replies: list = []
    threads = [
        threading.Thread(target=lambda n=n: replies.append(_call(ctx, "hooks.foreign_hook", 300 + n)))
        for n in range(4 * server._guard_pool_workers())
    ]
    for thread in threads:
        thread.start()
    refused = len(threads) - server._foreign_hook_cap()
    assert _wait(lambda: len(replies) == refused, 5.0)
    assert all(r["result"]["state"] == "held" for r in replies)

    other = _call(ctx, "hooks.dispatch_event", 400)
    assert other["result"] == {"ran": "hooks.dispatch_event"}
    release.set()
    for thread in threads:
        thread.join(30.0)


@pytest.fixture
def here(monkeypatch):
    """Stands in for the run in the server process; the list holds each frame it was handed."""
    frames: list = []
    monkeypatch.setattr(
        server, "_run_dispatch",
        lambda msg, **_k: (frames.append(msg), {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"here": True}})[1],
    )
    return frames


def _overdue_cap(ctx, _held, _patch) -> str:
    _hold(ctx, _HELD_OP, server._guard_held_per_op_cap(), 3000)
    return _HELD_OP


def _overdue_all(ctx, held, _patch) -> str:
    held.add(_OTHER_OP)
    cap = server._guard_held_per_op_cap()
    _hold(ctx, _HELD_OP, cap, 3100)
    _hold(ctx, _OTHER_OP, server._guard_pool_workers() - cap, 3200)
    return _THIRD_OP


def _busy_all(ctx, _held, patch) -> str:
    patch.setattr(server, "_HOOK_LANE_BUDGET_SECS", _LONG_BUDGET_SECS)
    for i in range(server._guard_pool_workers()):
        ctx._track_pool_task(ctx._guard_pool.submit(_held_forever, ctx), _HELD_OP, f"b{i}", guard=True)
    return _OTHER_OP


def _held_forever(ctx) -> None:
    ctx._test_release.wait(30.0)


def _never_picked_up(ctx, _held, _patch) -> str:
    ctx._guard_pool.shutdown(wait=True, cancel_futures=True)
    ctx._guard_pool = _ColdPool()
    return _OTHER_OP


_FULL = pytest.mark.parametrize("fill", [_overdue_cap, _overdue_all, _busy_all, _never_picked_up])


@_FULL
def test_a_question_is_answered_in_the_server_when_no_worker_can_take_it(lane, here, monkeypatch, fill) -> None:
    ctx, ctx._test_release, held = lane
    op = fill(ctx, held, monkeypatch)
    reply, took = _timed_call(ctx, op, 3300, "PreToolUse")
    assert reply["result"] == {"here": True}, reply
    assert [frame["method"] for frame in here] == [op] and took < _FAST_VERDICT_SECS


@_FULL
@pytest.mark.parametrize("command, cold", [("git push origin main", True), ("git stash", False), ("ls", False)])
def test_without_room_in_the_server_only_an_irreversible_command_goes_cold(
    lane, here, monkeypatch, fill, command, cold
) -> None:
    ctx, ctx._test_release, held = lane
    op = fill(ctx, held, monkeypatch)
    monkeypatch.setattr(server, "_ANSWERS_HERE", threading.BoundedSemaphore(1))
    server._ANSWERS_HERE.acquire()
    reply = _call(ctx, op, 3400, "PreToolUse", command=command)
    if cold:
        assert reply["error"]["code"] == -32007
    else:
        assert "allowed, not evaluated" in _context(reply), reply
    assert not here


@_FULL
def test_a_workflow_question_is_never_run_in_the_server_from_a_held_lane(lane, here, monkeypatch, fill) -> None:
    ctx, ctx._test_release, held = lane
    op = fill(ctx, held, monkeypatch)
    assert "allowed, not evaluated" in _context(_call(ctx, op, 3500, "PreToolUse", "Workflow"))
    assert not here


def test_the_longest_way_to_an_answer_fits_the_doors_read() -> None:
    """A question that spent its whole budget unstarted, then ran out of time in the server, still leaves the
    door its cold run."""
    import re

    text = Path(server.__file__).with_name("door").joinpath("door_core.h").read_text(encoding="utf-8")
    live, cold = (int(re.search(rf"#define {name}\s+(\d+)", text)[1]) / 1000 for name in ("DOOR_HOOK_LIVE_READ_MS", "DOOR_HOOK_PROBE_MS"))
    assert server._HOOK_LANE_BUDGET_SECS + server._ANSWER_HERE_SECS + cold < live


def test_a_question_that_already_cost_a_worker_is_not_run_in_the_server(lane, here, monkeypatch) -> None:
    ctx, ctx._test_release, held = lane
    op = _busy_all(ctx, held, monkeypatch)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git push"}}
    msg = {"jsonrpc": "2.0", "id": 1, "method": op, "params": {"payload": payload}}
    assert ctx._pool_dispatch_untimed(msg, _healed_retry=True)["error"]["code"] == -32007
    payload["tool_input"]["command"] = "git stash"
    assert "allowed, not evaluated" in _context(ctx._pool_dispatch_untimed(msg, _healed_retry=True))
    assert not here


def test_a_withdrawn_question_gets_the_real_answer_and_its_key_tells_the_same(lane, here, monkeypatch) -> None:
    ctx, ctx._test_release, held = lane
    op = _never_picked_up(ctx, held, monkeypatch)
    store = dispatch_ack.AckStore()
    monkeypatch.setattr(server, "_ack_store", store)
    key = dispatch_ack.mint_key()
    assert store.admit(key, op)
    msg = {"jsonrpc": "2.0", "id": 1, "method": op, "params": {"payload": {"hook_event_name": "PreToolUse"}}}
    assert ctx._pool_dispatch_untimed(msg, dispatch_key=key)["result"] == {"here": True}
    assert store.status(key)["result"] == {"here": True}


_DANGEROUS = ("git stash", "git clean -fd", "rm -rf state", "git reset --hard")


@pytest.mark.cadence
@pytest.mark.spawns_process
@pytest.mark.parametrize("count", [24, 40, 60])
def test_a_burst_on_a_full_pool_is_judged_with_real_guards_and_nothing_goes_cold(lane, monkeypatch, tmp_path, count) -> None:
    ctx, ctx._test_release, held = lane
    _busy_all(ctx, held, monkeypatch)
    repo = tmp_path / "repo"
    (repo / "state").mkdir(parents=True)
    (repo / "state" / "kept.md").write_text("kept", encoding="utf-8")
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    for args in (["init", "-q"], ["add", "state"], [*identity, "commit", "-q", "--no-verify", "-m", "state"]):
        git_setup.run(["git", *args], cwd=repo, check=True, capture_output=True, **no_console_creationflags())
    for loose in (repo / "loose.md", repo / "state" / "loose.md"):
        loose.write_text("not committed", encoding="utf-8")
    (tmp_path / "third").mkdir()
    monkeypatch.chdir(tmp_path / "third")
    replies: dict = {}
    gate = threading.Barrier(count)

    def _ask(i: int) -> None:
        command = _DANGEROUS[i % len(_DANGEROUS)]
        payload = {"hook_event_name": "PreToolUse", "session_id": "s-burst", "cwd": str(repo), "tool_name": "Bash",
                   "tool_input": {"command": command}}
        msg = {"jsonrpc": "2.0", "id": i, "method": "invoke.from_argv",
               "params": {"argv": ["hooks.dispatch_event"], "entrypoint": "hook-run", "stdin": json.dumps(payload),
                          "cwd": str(repo)}}
        gate.wait(30.0)
        began = time.monotonic()
        reply = ctx._pool_dispatch_untimed(msg)
        replies[i] = (command, time.monotonic() - began, reply)

    threads = [threading.Thread(target=_ask, args=(i,), daemon=True) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60.0)
    assert len(replies) == count
    unjudged = [(c, round(s, 2), json.dumps(r)[:300]) for c, s, r in replies.values() if '\\"deny\\"' not in json.dumps(r)]
    slowest = max(s for _c, s, _r in replies.values())
    print(f"burst {count}: slowest {slowest * 1000:.0f} ms, unjudged {len(unjudged)}")
    assert not unjudged, unjudged[:4]
