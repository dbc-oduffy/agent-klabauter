"""Ops that run a test subprocess hold the long-op pool, never a dispatch-pool slot.

Held `review.reverify` calls fill the long-op lane while a `ping` through the default dispatch path is
served by the dispatch pool inside its budget. A ratchet over the registered op modules fails when an op
spawns a pytest subprocess and is missing from `_LONG_OP_OPS`. A long-op holder killed past its deadline,
or a dead long-op worker, drops and heals only the long-op pool.
"""

from __future__ import annotations

import concurrent.futures
import json
import multiprocessing
import os
import re
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import _engine_landing
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.warm import dispatch_ack, server, telemetry

_REVERIFY = "review.reverify"
_PING = "ping"
_PING_BUDGET_SECS = 0.5
_HOLD_SECS = 20.0
_ENGINE_ROOT = Path(server.__file__).resolve().parents[2]


class _VersionState:
    server_sha = "deadbeef"

    def is_skewed(self, client_token: str) -> bool:
        return False

    def is_token_skewed(self, client_token: str) -> bool:
        return False


class _FakeIO:
    def __init__(self, method: str, request_id: int) -> None:
        frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}, "_engine_token": "t"}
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


def _record_submits(pool: concurrent.futures.Executor, seen: list) -> None:
    """Append `(method, future)` for every `_pool_dispatch_worker` submit on `pool`."""
    real_submit = pool.submit

    def submit(fn, *args, **kwargs):
        future = real_submit(fn, *args, **kwargs)
        msg = args[0] if args and isinstance(args[0], dict) else {}
        seen.append((msg.get("method"), future))
        return future

    pool.submit = submit  # type: ignore[method-assign]


@pytest.fixture
def lane_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A `_ServerContext` over thread-backed dispatch and long-op pools whose op body parks `review.reverify` on an event."""
    release = threading.Event()

    def _body(msg, caller):
        if msg["method"] == _REVERIFY:
            release.wait(_HOLD_SECS)
        return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": msg["method"]}}

    monkeypatch.setattr(_engine_landing, "_import_identity", None, raising=False)
    monkeypatch.setattr(server, "_pool_dispatch_worker_body", _body)
    monkeypatch.setattr(server, "_journal_landed", lambda *_a, **_k: None)
    monkeypatch.setattr(telemetry, "flush_requests", lambda *_a, **_k: None)
    telemetry._REQUESTS.clear()
    ctx = server._ServerContext(name="pipe-long", sid="sid-long", version_state=_VersionState(), engine_root=tmp_path)
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    heavy = server._dispatch_pool_size()
    ctx._dispatch_pool = concurrent.futures.ThreadPoolExecutor(max_workers=heavy + server._LIGHT_RESERVE_WORKERS + 2)
    ctx._long_op_pool = concurrent.futures.ThreadPoolExecutor(max_workers=server._long_op_pool_workers())
    dispatch_seen: list = []
    long_seen: list = []
    _record_submits(ctx._dispatch_pool, dispatch_seen)
    _record_submits(ctx._long_op_pool, long_seen)
    threads: list = []
    try:
        yield ctx, release, threads, dispatch_seen, long_seen
    finally:
        release.set()
        for thread in threads:
            thread.join(10.0)
        ctx._dispatch_pool.shutdown(wait=True, cancel_futures=True)
        if ctx._long_op_pool is not None:
            ctx._long_op_pool.shutdown(wait=True, cancel_futures=True)


def _serve_async(ctx, io) -> threading.Thread:
    thread = threading.Thread(target=ctx._serve_queued, args=(io, (time.time(), 0)), daemon=True)
    thread.start()
    return thread


def test_held_reverify_calls_sit_on_the_long_op_pool_and_ping_is_served_by_the_dispatch_pool(lane_ctx) -> None:
    ctx, release, threads, dispatch_seen, long_seen = lane_ctx
    held = server._long_op_pool_workers()
    holders = [_FakeIO(_REVERIFY, i) for i in range(held)]
    threads.extend(_serve_async(ctx, io) for io in holders)
    assert _wait(lambda: len(long_seen) >= held and all(not f.done() for _m, f in long_seen), 5.0), "reverify never held the lane"

    ping_io = _FakeIO(_PING, 9000)
    cpu0 = time.process_time()
    ctx._serve_queued(ping_io, (time.time(), 0))
    ping_cpu = time.process_time() - cpu0

    assert ping_cpu < _PING_BUDGET_SECS, ping_cpu
    assert json.loads(ping_io.written[0])["result"]["ok"] == _PING
    assert [m for m, _f in long_seen] == [_REVERIFY] * held
    assert all(f in ctx._long_futs for _m, f in long_seen)
    assert [m for m, _f in dispatch_seen] == [_PING]
    assert not any(f in ctx._long_futs for _m, f in dispatch_seen)
    assert ctx._admission_gate()._heavy_held == 0, "a reverify call took a dispatch-pool slot"
    assert not any(io.written for io in holders)
    release.set()


def test_a_reverify_past_the_full_long_op_lane_queues_and_never_spills_into_the_dispatch_pool(lane_ctx) -> None:
    ctx, release, threads, dispatch_seen, long_seen = lane_ctx
    held = server._long_op_pool_workers()
    threads.extend(_serve_async(ctx, _FakeIO(_REVERIFY, i)) for i in range(held))
    assert _wait(lambda: len(long_seen) >= held, 5.0)
    extra = _FakeIO(_REVERIFY, 500)
    threads.append(_serve_async(ctx, extra))
    time.sleep(0.3)
    assert not extra.written
    assert dispatch_seen == []
    assert ctx._admission_gate()._heavy_held == 0
    release.set()


@pytest.mark.parametrize(
    "op", ["review.reverify", "dispatch.test_leg", "cutover.gate", "repo_setup.copy_console_subprocess_tripwire"]
)
def test_every_test_subprocess_op_is_a_long_op(op: str) -> None:
    assert server._is_long_op(op)


@pytest.mark.parametrize("op", ["ping", "memo.send", "hooks.preuse_bash_dispatch", "dispatch.ask_stage", None, 7])
def test_a_cheap_or_malformed_method_is_not_a_long_op(op) -> None:
    assert not server._is_long_op(op)


_DEF_MARKERS = (re.compile(r"def\s+_run_pytest\w*\("), re.compile(r"test_leg_run\._pytest"))
_ARGV_MARKERS = (
    re.compile(r"""["']-m["']\s*,\s*["']pytest["']"""),
    re.compile(r"""["']-m["']\s*,\s*["']coordinator_core\.ops\.test_leg_run["']"""),
)
_DETACHED_LEG_MARKER = re.compile(r"def\s+_spawn_detached\(")


def _spawns_pytest(source: str) -> bool:
    """True when `source` runs a pytest subprocess: `test_leg_run._pytest`, a module-local `_run_pytest*`
    helper, or an argv naming `-m pytest` / `-m coordinator_core.ops.test_leg_run` that is spawned
    rather than compared (a line with `==`, `!=` or ` in ` only inspects an argv)."""
    if any(marker.search(source) for marker in _DEF_MARKERS):
        return True
    for line in source.splitlines():
        if any(marker.search(line) for marker in _ARGV_MARKERS) and not re.search(r"==|!=|\sin\s", line):
            return True
    return False


def _hands_the_test_run_to_a_detached_process(source: str) -> bool:
    """A remote leg op starts the test run in a detached process and returns at once; it holds no worker."""
    return bool(_DETACHED_LEG_MARKER.search(source))


def _op_module_source(module: str) -> "str | None":
    base = _ENGINE_ROOT / module.replace(".", "/")
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8", errors="replace")
    return None


def _ops_that_hold_a_worker_on_a_test_subprocess() -> "dict[str, list[str]]":
    found: "dict[str, list[str]]" = {}
    for op, module in OP_MODULE_MAP.items():
        source = _op_module_source(module)
        if source is None or _hands_the_test_run_to_a_detached_process(source):
            continue
        if _spawns_pytest(source):
            found.setdefault(module, []).append(op)
    return found


def test_every_registered_op_that_runs_a_pytest_subprocess_is_in_long_op_ops() -> None:
    found = _ops_that_hold_a_worker_on_a_test_subprocess()
    assert "coordinator_core.ops.review_reverify" in found, found
    missing = sorted(op for ops in found.values() for op in ops if op not in server._LONG_OP_OPS)
    assert not missing, f"ops that run a pytest subprocess on a dispatch-pool worker, add to _LONG_OP_OPS: {missing}"


def test_the_ratchet_refuses_an_unrouted_pytest_op_and_exempts_only_a_detached_leg() -> None:
    sync_helper = "def _run_pytest(dest, cwd):\n    return subprocess.run([sys.executable, '-m', 'pytest', dest])\n"
    sync_argv = "done = subprocess.run([sys.executable, \"-m\", \"pytest\", str(dest)])\n"
    sync_module = 'subprocess.run([sys.executable, "-m", "coordinator_core.ops.test_leg_run", "--", *t])\n'
    reverify_shape = "rc, lines = test_leg_run._pytest(runnable, root, 120)\n"
    interpreter_check = 'if root is not None and argv[1:3] == ["-m", "pytest"]:\n    pass\n'
    for source in (sync_helper, sync_argv, sync_module, reverify_shape):
        assert _spawns_pytest(source), source
        assert not _hands_the_test_run_to_a_detached_process(source)
    assert not _spawns_pytest(interpreter_check)
    assert _hands_the_test_run_to_a_detached_process("def _spawn_detached(argv, jdir):\n    pass\n")
    exempt = {
        op
        for op, module in OP_MODULE_MAP.items()
        if (src := _op_module_source(module)) is not None
        and _spawns_pytest(src)
        and _hands_the_test_run_to_a_detached_process(src)
    }
    assert exempt <= {"test_leg.remote_run", "test_leg.remote_poll", "agent_leg.remote_run", "agent_leg.remote_poll"}, exempt


def _answer_hang_or_die(msg, caller, dispatch_key=None, claim_dir=None, stall_secs: float = 10.0):
    """Module-level so the spawned worker can unpickle it. Takes the claim like the real worker."""
    claim = server._claim_path(claim_dir, dispatch_key)
    if claim is not None:
        server._take_claim(claim, os.getpid())
    params = msg.get("params") or {}
    if params.get("die"):
        os._exit(1)
    if params.get("hang"):
        time.sleep(120)
    return {"jsonrpc": "2.0", "id": msg.get("id"), "result": {"ok": msg.get("method")}}


def _serve_frame(ctx, method: str, params: dict, request_id: int) -> dict:
    frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params, "_engine_token": "t"}
    io_obj = _FakeIO(method, request_id)
    io_obj._lines = [(json.dumps(frame) + "\n").encode("utf-8")]
    server._handle_connection(
        io_obj,
        version_state=_VersionState(),
        server_sha="x",
        close_listener=lambda: None,
        drain=lambda: None,
        in_flight=server.InFlightCounter(),
        dispatch=ctx._pool_dispatch,
    )
    return json.loads(io_obj.written[0])


@pytest.fixture
def process_lane_ctx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A `_ServerContext` over a real long-op process pool and a thread-backed dispatch pool; heals are recorded."""
    monkeypatch.setattr(_engine_landing, "_import_identity", None, raising=False)
    monkeypatch.setattr(server, "_ack_store", dispatch_ack.AckStore(boot_ns=0))
    monkeypatch.setattr(telemetry, "flush_requests", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_pool_dispatch_worker", _answer_hang_or_die)
    monkeypatch.setattr(server, "_withdrawal_deadline_secs", lambda *_a, **_k: 3.0)
    ctx = server._ServerContext(name="pipe-long-p", sid="sid-long-p", version_state=_VersionState(), engine_root=tmp_path)
    ctx._claim_dir = tmp_path / "claims"
    ctx._claim_dir.mkdir()
    ctx._worker_stderr_dir = tmp_path / "pool-worker-stderr"
    ctx._stall_dir = tmp_path / "stall"
    dispatch_pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    ctx._dispatch_pool = dispatch_pool
    long_pool = concurrent.futures.ProcessPoolExecutor(
        max_workers=2,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=server._worker_process_init,
        initargs=(str(ctx._worker_stderr_dir),),
    )
    ctx._long_op_pool = long_pool
    long_pool.submit(os.getpid).result(60)  # trap: a cold worker can take longer to start than the 3 s deadline.
    heals: list = []
    ctx._heal_lost_pool = lambda broken, lane: heals.append((broken, lane))
    try:
        yield ctx, dispatch_pool, long_pool, heals
    finally:
        long_pool.shutdown(wait=False, cancel_futures=True)
        for proc in list((getattr(long_pool, "_processes", None) or {}).values()):
            try:
                proc.kill()
            except Exception:  # noqa: BLE001 -- an already-dead worker is the goal
                pass
        dispatch_pool.shutdown(wait=True, cancel_futures=True)


def _ping_is_served_under_budget(ctx) -> None:
    ping_io = _FakeIO(_PING, 9100)
    cpu0 = time.process_time()
    ctx._serve_queued(ping_io, (time.time(), 0))
    assert time.process_time() - cpu0 < _PING_BUDGET_SECS
    assert json.loads(ping_io.written[0])["result"]["ok"] == _PING


@pytest.mark.spawns_process
def test_a_long_op_holder_killed_past_its_deadline_drops_only_the_long_op_pool(process_lane_ctx) -> None:
    ctx, dispatch_pool, long_pool, heals = process_lane_ctx
    reply = _serve_frame(ctx, _REVERIFY, {"hang": True}, 1)
    assert reply["error"]["code"] == server.WARM_DISPATCH_INDETERMINATE, reply
    assert ctx._long_op_pool is None, "the overdue long-op pool was not dropped"
    assert ctx._dispatch_pool is dispatch_pool
    assert not any(lane is not server._LANE_LONG_OP for _broken, lane in heals)
    _ping_is_served_under_budget(ctx)
    assert ctx._dispatch_pool is dispatch_pool


@pytest.mark.spawns_process
def test_a_dead_long_op_worker_heals_the_long_op_lane_and_leaves_the_dispatch_pool_alone(process_lane_ctx) -> None:
    ctx, dispatch_pool, long_pool, heals = process_lane_ctx
    reply = _serve_frame(ctx, _REVERIFY, {"die": True}, 2)
    assert "error" in reply, reply
    assert [lane for _broken, lane in heals] == [server._LANE_LONG_OP], heals
    assert heals[0][0] is long_pool
    assert ctx._long_op_pool is None
    assert ctx._dispatch_pool is dispatch_pool
    _ping_is_served_under_budget(ctx)
    assert ctx._dispatch_pool is dispatch_pool
