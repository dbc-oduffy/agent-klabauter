"""Falsifier: a source-skew exit drains the requests it holds before the engine exits.

Each case spawns a real warm server child running the real `_ServerContext` accept, skew-evict and
drain path, with only `_pool_dispatch` replaced by a slow op that registers itself as an admitted
pool task under a minted dispatch key. A second request carrying a skewed token fires the eviction.
"""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, dispatch_ack, telemetry

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BOOT_DEADLINE_SECS = 90.0
_REPLY_DEADLINE_SECS = 30.0
_EXIT_DEADLINE_SECS = 30.0
_SKEW_TOKEN = "skew-now"

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_SERVER_CHILD = r'''
import concurrent.futures, os, sys, time
from pathlib import Path

repo, root = sys.argv[1], Path(sys.argv[2])
sleep_secs, ceiling_secs, skew_token = float(sys.argv[3]), float(sys.argv[4]), sys.argv[5]
sys.path.insert(0, repo)
from coordinator_core import _engine_landing
from coordinator_core.warm import breadcrumb, dispatch_ack, lifecycle, server

_engine_landing._import_identity = None
server._executing_bound_secs = lambda method: 0.0
lifecycle._drain_ceiling_secs = lambda: ceiling_secs


class _Version:
    server_sha = "skew-drain-falsifier"
    last_skew_axes = ("source",)

    def is_skewed(self, client_token):
        return client_token == skew_token

    def is_token_skewed(self, client_token):
        return self.is_skewed(client_token)


def _slow_dispatch(self, msg, *, caller=None, isolated=False):
    key = dispatch_ack.mint_key()
    future = concurrent.futures.Future()
    self._pool_outstanding.enter()
    future.add_done_callback(lambda _f: self._pool_outstanding.exit())
    self._track_pool_task(future, "slow.op", key)
    (root / "dispatch-key.txt").write_text(key)
    time.sleep(sleep_secs)
    journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(root))
    dispatch_ack.record_outcome(journal, key, dispatch_ack.OUTCOME_RESULT, result="served")
    future.set_result(None)
    return {"jsonrpc": "2.0", "id": msg["id"], "result": "served"}


server._ServerContext._pool_dispatch = _slow_dispatch
on_windows = sys.platform == "win32"
token = "skew-drain-falsifier-token"
elected = (
    server._elect_windows_pipe(root, token) if on_windows else server._elect_unix_socket_endpoint(root, token)
)
ctx = server._ServerContext(
    name=elected.endpoint,
    sid=elected.identity,
    version_state=_Version(),
    engine_root=root,
    listen_socket=elected.listen_socket,
    endpoint_path=elected.endpoint_path,
)
breadcrumb.write_breadcrumb(
    pipe=elected.endpoint,
    pid=os.getpid(),
    stable_pid_start_epoch=server._self_stable_pid_start_epoch() or 0,
    engine_sha=_Version.server_sha,
    engine_root=root,
    transport=breadcrumb.TRANSPORT_PIPE if on_windows else breadcrumb.TRANSPORT_UNIX,
)
if elected.first_handle is not None:
    ctx.serve_forever(elected.first_handle)
else:
    ctx.serve_forever_unix(elected.listen_socket)
'''


@pytest.fixture()
def engine_root(tmp_path: Path) -> Path:
    root = tmp_path / "eng"
    (root / "coordinator_core" / "warm").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "coordinator_core" / "_engine_stamp").write_text("sha:skew-drain\n", encoding="utf-8")
    (root / "coordinator_core" / "_engine_source_head").write_text("sha:skew-drain\n", encoding="utf-8")
    return root


@pytest.fixture()
def spawned():
    procs: list = []
    yield procs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def _repo_dir() -> str:
    import coordinator_core

    return str(Path(coordinator_core.__file__).resolve().parents[1])


def _wait_for(predicate, what: str, *, deadline_secs: float, proc=None):
    deadline = time.monotonic() + deadline_secs
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        if proc is not None and proc.poll() is not None:
            pytest.fail(f"{what}: child exited with {proc.returncode} before it was ready")
        time.sleep(0.1)
    pytest.fail(f"{what}: not ready within {deadline_secs}s")


def _boot_server(engine_root: Path, spawned: list, *, sleep_secs: float, ceiling_secs: float):
    script = engine_root / "coordinator_core" / "warm" / "server.py"
    script.write_text(_SERVER_CHILD, encoding="utf-8")
    log = open(engine_root / "server.log", "wb")
    proc = subprocess.Popen(
        [sys.executable, str(script), _repo_dir(), str(engine_root), str(sleep_secs), str(ceiling_secs), _SKEW_TOKEN],
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=_NO_WINDOW,
    )
    spawned.append(proc)
    crumb = _wait_for(
        lambda: breadcrumb.read_breadcrumb(engine_root),
        "server breadcrumb",
        deadline_secs=_BOOT_DEADLINE_SECS,
        proc=proc,
    )
    return proc, crumb


def _open_client(endpoint: str):
    if sys.platform == "win32":
        return open(endpoint, "r+b", buffering=0)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(_REPLY_DEADLINE_SECS)
    sock.connect(endpoint)
    return sock.makefile("rwb")


class _Request:
    """One JSON-RPC request on its own thread; `.line` is the raw reply (b"" on EOF), `.error` a transport failure."""

    def __init__(self, endpoint: str, request_id: str, token: str) -> None:
        self.line = None
        self.error = None
        self._endpoint, self._id, self._token = endpoint, request_id, token
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        frame = {"jsonrpc": "2.0", "id": self._id, "method": "ping", "params": {}, "_engine_token": self._token}
        try:
            fh = _open_client(self._endpoint)
            try:
                fh.write(json.dumps(frame).encode("utf-8") + b"\n")
                fh.flush()
                self.line = fh.readline()
            finally:
                fh.close()
        except OSError as exc:
            self.error = exc

    def join(self) -> None:
        self._thread.join(_REPLY_DEADLINE_SECS)
        assert not self._thread.is_alive(), f"request {self._id} never got an answer or an EOF"


def _skew_with_one_in_flight(engine_root: Path, spawned: list, *, sleep_secs: float, ceiling_secs: float):
    proc, crumb = _boot_server(engine_root, spawned, sleep_secs=sleep_secs, ceiling_secs=ceiling_secs)
    in_flight = _Request(crumb["pipe"], "in-flight", "client-ok")
    key_file = engine_root / "dispatch-key.txt"
    _wait_for(key_file.exists, "request reaching dispatch", deadline_secs=_REPLY_DEADLINE_SECS, proc=proc)
    key = key_file.read_text()
    skew = _Request(crumb["pipe"], "skew", _SKEW_TOKEN)
    skew.join()
    return proc, key, in_flight, skew


def _exit_line(engine_root: Path) -> dict:
    lines = []
    for raw in telemetry.telemetry_path(engine_root).read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("exit_reason") == "skew":
            lines.append(row)
    assert lines, "no skew exit line in the telemetry"
    return lines[-1]


def test_in_flight_request_is_answered_and_journaled_before_a_skew_exit(engine_root, spawned) -> None:
    proc, key, in_flight, skew = _skew_with_one_in_flight(engine_root, spawned, sleep_secs=3.0, ceiling_secs=30.0)

    assert json.loads(skew.line)["error"]["code"] is not None, "the skew request is answered ENGINE_SKEW"
    in_flight.join()
    assert in_flight.error is None and in_flight.line, "the in-flight request was cut instead of answered"
    assert json.loads(in_flight.line) == {"jsonrpc": "2.0", "id": "in-flight", "result": "served"}
    assert proc.wait(timeout=_EXIT_DEADLINE_SECS) == 0

    journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(engine_root))
    outcome = dispatch_ack.read_outcome(journal, key)
    assert outcome is not None and outcome["outcome"] == dispatch_ack.OUTCOME_RESULT
    drain = _exit_line(engine_root)["skew_drain"]
    assert drain["drained"] >= 1
    assert drain["cut"] == 0


def test_request_still_running_at_the_ceiling_is_journaled_cut_by_skew(engine_root, spawned) -> None:
    proc, key, in_flight, skew = _skew_with_one_in_flight(engine_root, spawned, sleep_secs=120.0, ceiling_secs=1.0)

    assert proc.wait(timeout=_EXIT_DEADLINE_SECS) == 0
    in_flight.join()

    journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(engine_root))
    outcome = dispatch_ack.read_outcome(journal, key)
    assert outcome is not None and outcome["outcome"] == dispatch_ack.OUTCOME_ERROR
    assert outcome["failure_text"] == "cut_by_skew"
    drain = _exit_line(engine_root)["skew_drain"]
    assert drain["cut"] >= 1

    successor = dispatch_ack.AckStore(journal_dir=journal)
    answer = successor.status(key)
    assert answer["state"] == dispatch_ack.STATE_FINISHED, answer
    assert answer["failure_text"] == "cut_by_skew"
