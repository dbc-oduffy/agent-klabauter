"""A commit-class op never queues behind a test leg on a shared dispatch worker.

Where no long-op pool applies, `dispatch.test_leg` holds dispatch-pool workers; a commit-class op then
answers `lane_busy` naming the occupant instead of waiting out its deadline. With a long-op pool the test
leg never reaches the dispatch pool. A stall stub carries its own key's worker stack only, never the
episode's.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import _engine_landing
from coordinator_core.warm import server, stall_writer, telemetry

_TEST_LEG = "dispatch.test_leg"
_COMMIT = "ceremony.commit_v2"
_HOLD_SECS = 20.0


class _VersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


class _FakeIO:
    def __init__(self, method: str, request_id: int, params=None, entrypoint=None) -> None:
        frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}, "_engine_token": "t"}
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


def _make_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: threading.Event, with_long_pool: bool):
    def _body(msg, caller):
        if msg["method"] == _TEST_LEG:
            release.wait(_HOLD_SECS)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": msg["method"]}}

    monkeypatch.setattr(_engine_landing, "_import_identity", None, raising=False)
    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _body)
    monkeypatch.setattr(server, "_journal_landed", lambda *_a, **_k: None)
    monkeypatch.setattr(telemetry, "flush_requests", lambda *_a, **_k: None)
    telemetry._REQUESTS.clear()
    ctx = server._ServerContext(name="pipe-lane", sid="sid-lane", version_state=_VersionState(), engine_root=tmp_path)
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    heavy = server._dispatch_pool_size()
    ctx._dispatch_pool = concurrent.futures.ThreadPoolExecutor(max_workers=heavy + server._LIGHT_RESERVE_WORKERS + 2)
    if with_long_pool:
        ctx._long_op_pool = concurrent.futures.ThreadPoolExecutor(max_workers=server._long_op_pool_workers())
    return ctx, heavy


def _record(pool, seen: list) -> None:
    real = pool.submit

    def submit(fn, *args, **kwargs):
        future = real(fn, *args, **kwargs)
        msg = args[0] if args and isinstance(args[0], dict) else {}
        seen.append((msg.get("method"), future))
        return future

    pool.submit = submit  # type: ignore[method-assign]


@pytest.fixture
def fallback_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """No long-op pool applies: a test leg holds dispatch-pool workers."""
    release = threading.Event()
    ctx, heavy = _make_ctx(tmp_path, monkeypatch, release, with_long_pool=False)
    seen: list = []
    _record(ctx._dispatch_pool, seen)
    threads: list = []
    try:
        yield ctx, heavy, release, threads, seen
    finally:
        release.set()
        for thread in threads:
            thread.join(10.0)
        ctx._dispatch_pool.shutdown(wait=True, cancel_futures=True)


@pytest.fixture
def long_lane_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    release = threading.Event()
    ctx, heavy = _make_ctx(tmp_path, monkeypatch, release, with_long_pool=True)
    dispatch_seen: list = []
    long_seen: list = []
    _record(ctx._dispatch_pool, dispatch_seen)
    _record(ctx._long_op_pool, long_seen)
    threads: list = []
    try:
        yield ctx, release, threads, dispatch_seen, long_seen
    finally:
        release.set()
        for thread in threads:
            thread.join(10.0)
        ctx._dispatch_pool.shutdown(wait=True, cancel_futures=True)
        ctx._long_op_pool.shutdown(wait=True, cancel_futures=True)


def _serve_async(ctx, io) -> threading.Thread:
    thread = threading.Thread(target=ctx._serve_queued, args=(io, (time.time(), 0)), daemon=True)
    thread.start()
    return thread


@pytest.mark.deliberate_wall_clock(reason="the lane is full; the commit must be answered busy, not kept")
def test_a_commit_behind_test_legs_that_fill_the_dispatch_lane_answers_lane_busy_naming_the_occupant(fallback_ctx) -> None:
    ctx, heavy, release, threads, seen = fallback_ctx
    threads.extend(_serve_async(ctx, _FakeIO(_TEST_LEG, i)) for i in range(heavy))
    assert _wait(lambda: len(seen) >= heavy and all(not f.done() for _m, f in seen), 5.0), "test legs never held the lane"

    commit_io = _FakeIO(_COMMIT, 900)
    started = time.monotonic()
    ctx._serve_queued(commit_io, (time.time(), 0))
    waited = time.monotonic() - started

    reply = json.loads(commit_io.written[0])
    assert reply["error"]["code"] == server.POOL_NOT_STARTED_ERROR, reply
    assert "lane_busy" in reply["error"]["message"] and _TEST_LEG in reply["error"]["message"]
    diagnosis = reply["error"]["data"]["diagnosis"]
    assert diagnosis["phase"] == "lane_busy"
    assert {o["op"] for o in diagnosis["occupants"]} == {_TEST_LEG}
    assert len(diagnosis["occupants"]) == heavy
    for occupant in diagnosis["occupants"]:
        assert {"op", "key", "pid", "since"} <= set(occupant)
        assert occupant["op"] == _TEST_LEG and occupant["since"].endswith("Z")
    assert {o["key"] for o in diagnosis["occupants"]} == {key for _fut, (_op, _t, key, _r) in ctx._pool_tasks.items()}
    assert waited < 2.0, waited
    assert [m for m, _f in seen].count(_COMMIT) == 0, "the commit was submitted behind the test legs"


def test_a_commit_is_served_when_a_dispatch_worker_is_free_or_the_holders_are_no_long_op(fallback_ctx) -> None:
    ctx, heavy, release, threads, seen = fallback_ctx
    threads.extend(_serve_async(ctx, _FakeIO(_TEST_LEG, i)) for i in range(heavy - 1))
    assert _wait(lambda: len(seen) >= heavy - 1, 5.0)
    assert ctx._dispatch_lane_long_op_occupants() == []
    commit_io = _FakeIO(_COMMIT, 901)
    ctx._serve_queued(commit_io, (time.time(), 0))
    assert json.loads(commit_io.written[0])["result"]["ok"] == _COMMIT

    release.set()
    for thread in threads:
        thread.join(10.0)
    ctx._pool_tasks.clear()
    ctx._pool_tasks.update({f: ("dispatch.ask_stage", time.monotonic(), None, None) for f in _pending_futures(heavy)})
    assert ctx._dispatch_lane_long_op_occupants() == []


def _pending_futures(count: int) -> list:
    return [concurrent.futures.Future() for _ in range(count)]


def test_with_a_long_op_pool_the_test_leg_never_takes_a_dispatch_worker_and_the_commit_is_served(long_lane_ctx) -> None:
    ctx, release, threads, dispatch_seen, long_seen = long_lane_ctx
    held = server._long_op_pool_workers()
    threads.extend(_serve_async(ctx, _FakeIO(_TEST_LEG, i)) for i in range(held))
    assert _wait(lambda: len(long_seen) >= held, 5.0)
    commit_io = _FakeIO(_COMMIT, 902)
    ctx._serve_queued(commit_io, (time.time(), 0))
    assert json.loads(commit_io.written[0])["result"]["ok"] == _COMMIT
    assert [m for m, _f in dispatch_seen] == [_COMMIT]
    assert all(m == _TEST_LEG for m, _f in long_seen)


def test_a_door_frame_for_the_test_leg_resolves_to_the_long_op_and_the_safe_commit_entrypoint_is_commit_class() -> None:
    door = {"method": "invoke.from_argv", "params": {"argv": [_TEST_LEG, "--plan", "p"]}}
    assert server._is_long_op(server._effective_method(door))
    entry = {"method": "invoke.from_argv", "params": {"entrypoint": "coordinator-safe-commit", "argv": ["--dry-run"]}}
    assert server._is_commit_class(server._effective_method(entry))
    assert server._is_commit_class(_COMMIT) and server._is_commit_class("session.safe_commit_offer")
    assert not server._is_commit_class(_TEST_LEG) and not server._is_commit_class(None)


def test_a_stub_pulls_only_its_own_keys_worker_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stall_dir = tmp_path / "stall"
    claim = tmp_path / "claims" / "key-1"
    claim.parent.mkdir()
    claim.write_text("4321", encoding="ascii")
    pulled: list = []

    def _pull(stall, wait=0.0, pids=None):
        pulled.append(list(pids))
        return "--- pool workers ---\nworker-pid: 4321\nmine\n"

    monkeypatch.setattr(server, "_collect_worker_stacks", _pull)
    monkeypatch.setattr(server, "_WORKER_STALL_DIR", None)
    stub = server._write_stall_stub(stall_dir, None, key="pool-result-key-1", leg=None, key_claim=claim)
    text = stub.read_text(encoding="utf-8")
    assert pulled == [[4321]]
    assert "dump-key: pool-result-key-1" in text and "key-worker-pid: 4321" in text
    assert "--- key worker ---" in text and "mine" in text

    pulled.clear()
    other = server._write_stall_stub(stall_dir, None, key="pool-result-key-2", leg=None, key_claim=tmp_path / "absent")
    text = other.read_text(encoding="utf-8")
    assert pulled == [], "an unclaimed key pulled a worker stack"
    assert "key-worker-pid: none" in text and "--- key worker ---" not in text


def test_two_same_episode_keys_each_carry_their_own_distinct_worker_stack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stall_dir = tmp_path / "stall"
    claims = tmp_path / "claims"
    claims.mkdir()
    (claims / "key-a").write_text("111", encoding="ascii")
    (claims / "key-b").write_text("222", encoding="ascii")
    frames = {111: "frame_alpha_in_subprocess_communicate", 222: "frame_beta_in_commit_v2"}

    def _pull(stall, wait=0.0, pids=None):
        return "".join(f"--- pool workers ---\nworker-pid: {p}\n{frames[p]}\n" for p in pids)

    monkeypatch.setattr(server, "_collect_worker_stacks", _pull)
    monkeypatch.setattr(server, "_WORKER_STALL_DIR", None)
    first = server._write_stall_stub(stall_dir, None, key="key-a", leg=None, key_claim=claims / "key-a")
    second = server._write_stall_stub(stall_dir, None, key="key-b", leg=None, key_claim=claims / "key-b")
    a, b = first.read_text(encoding="utf-8"), second.read_text(encoding="utf-8")
    assert "frame_alpha" in a and "frame_beta" not in a
    assert "frame_beta" in b and "frame_alpha" not in b
    assert "key-worker-pid: 111" in a and "key-worker-pid: 222" in b


def test_land_run_runs_its_post_land_pytest_on_the_long_op_lane_not_a_commit_workers_lane() -> None:
    assert server._is_long_op("dispatch.land_run")
    assert not server._is_commit_class("dispatch.land_run")


def test_key_worker_header_names_the_pid_or_none() -> None:
    assert "key-worker-pid: 7" in stall_writer.key_worker_header("k", 7)
    assert "key-worker-pid: none" in stall_writer.key_worker_header("k", None)
