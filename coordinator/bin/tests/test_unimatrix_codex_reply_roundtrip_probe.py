"""The round-trip probe passes only on a returned nonce, fails at the stage that broke, and refuses where it cannot run."""
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent
SCRIPT = BIN / "unimatrix-codex-reply-roundtrip.py"


def _load():
    spec = importlib.util.spec_from_file_location("unimatrix_codex_reply_roundtrip", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


probe = _load()

LISTING = {
    "ok": True,
    "peers": ["codex-a", "codex-far", "claude-peer"],
    "ready": ["codex-a"],
    "details": {
        "codex-a": {"vendor": "codex", "box": "mac-mini"},
        "codex-far": {"vendor": "codex", "box": "machine-a"},
        "claude-peer": {"vendor": "claude", "box": "mac-mini"},
    },
}


class FakeListener:
    name = "codex-roundtrip-probe-fake"
    endpoint = "/fake/probe.sock"

    def __init__(self):
        self.reply_received = threading.Event()
        self.closed = False

    def close(self):
        self.closed = True


class FakeEnv:
    CLOSED = {"server_closed": True, "server_close_s": 0.1, "close_error": None}
    NOT_CLOSED = {"server_closed": False, "server_close_s": None,
                  "close_error": "server did not close the connection within the client timeout"}

    def __init__(self, listing=LISTING, listening=True, write_error=None, pending=(0,), reply_on_poll=None,
                 ack=None):
        self.ack = self.CLOSED if ack is None else ack
        self.listing, self.listening, self.write_error = listing, listening, write_error
        self.pending_seq = list(pending)
        self.reply_on_poll = reply_on_poll
        self.listener = FakeListener()
        self.written = []
        self.polls = 0
        self.router_down = False

    def list_peers(self):
        if self.router_down:
            raise probe.Refusal("router_unreachable", "no ctl socket")
        return self.listing

    def local_box(self):
        return "mac-mini"

    def box_id(self, value):
        return str(value).lower()

    def peer_endpoint(self, name):
        return f"/fake/{name}.sock"

    def is_listening(self, endpoint):
        return self.listening

    def open_listener(self, nonce):
        return self.listener

    def write_frame(self, listener, endpoint, text, close_timeout=None):
        if self.write_error:
            raise self.write_error
        self.written.append((endpoint, text))
        self.ack_timeouts = getattr(self, "ack_timeouts", []) + [close_timeout]
        return self.ack

    def pending(self, name):
        self.polls += 1
        if self.reply_on_poll is not None and self.polls >= self.reply_on_poll:
            self.listener.reply_received.set()
        return self.pending_seq.pop(0) if len(self.pending_seq) > 1 else self.pending_seq[0]


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _run(env, **kw):
    clock = Clock()
    return probe.run_probe(env, sleep=clock.sleep, clock=clock, **kw)


def test_pass_needs_the_nonce_back_and_every_stage_true():
    env = FakeEnv(pending=(0, 1, 0), reply_on_poll=4)
    out = _run(env, reply_timeout=30)
    assert out["peer"] == "codex-a"
    assert (out["endpoint_listening"], out["written"], out["turn_started"], out["reply_received"]) == (True,) * 4
    assert out["turn_started_s"] is not None and out["failed_stage"] is None
    endpoint, text = env.written[0]
    assert endpoint == "/fake/codex-a.sock" and out["nonce"] in text and env.listener.name in text
    assert env.listener.closed


def test_a_server_that_does_not_close_fails_stage_close_even_when_the_reply_arrives():
    env = FakeEnv(pending=(0, 1, 0), reply_on_poll=3, ack=FakeEnv.NOT_CLOSED)
    out = _run(env, reply_timeout=30)
    assert out["written"] is True and out["server_closed"] is False and out["server_close_s"] is None
    assert out["reply_received"] is True
    assert out["failed_stage"] == "close" and "close" in out["error"]


def test_a_server_that_does_not_close_with_no_reply_still_names_stage_close():
    out = _run(FakeEnv(pending=(0, 1, 0), ack=FakeEnv.NOT_CLOSED), reply_timeout=6)
    assert out["failed_stage"] == "close" and out["reply_received"] is False


def test_a_closed_pass_reports_close_and_passes_the_timeout_through():
    env = FakeEnv(pending=(0, 1, 0), reply_on_poll=3)
    out = _run(env, reply_timeout=30, close_timeout=7.5)
    assert out["server_closed"] is True and out["server_close_s"] == 0.1 and out["failed_stage"] is None
    assert env.ack_timeouts == [7.5]


def test_the_default_close_timeout_is_the_measured_client_bound():
    assert probe.CLIENT_CLOSE_TIMEOUT_S == 5.0
    env = FakeEnv(pending=(0, 1, 0), reply_on_poll=3)
    _run(env, reply_timeout=30)
    assert env.ack_timeouts == [5.0]


def test_main_exit_is_nonzero_when_the_reply_came_but_the_server_never_closed(capsys):
    env = FakeEnv(pending=(0, 1, 0), reply_on_poll=3, ack=FakeEnv.NOT_CLOSED)
    assert probe.main(["--json", "--close-timeout", "2"], env=env, sleep=lambda s: None) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["reply_received"] is True and out["failed_stage"] == "close"
    assert env.ack_timeouts == [2.0]


def test_judge_close_passes_only_a_close_inside_the_timeout():
    assert probe.judge_close(True, 0.2) == {"server_closed": True, "server_close_s": 0.2, "close_error": None}
    late = probe.judge_close(False, 5)
    assert late["server_closed"] is False and "close" in late["close_error"]


def _serve_once(path, behaviour):
    """A one-connection UDS server: reads to EOF, then `behaviour(conn)`; returns (thread, received list)."""
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen(1)
    got = []

    def run():
        conn, _ = srv.accept()
        buf = b""
        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
        got.append(buf)
        behaviour(conn)
        conn.close()
        srv.close()

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, got


@pytest.fixture
def sock_path():
    d = tempfile.mkdtemp(dir="/tmp" if sys.platform != "win32" else None)
    yield os.path.join(d, "p.sock")
    shutil.rmtree(d, ignore_errors=True)


@pytest.mark.skipif(sys.platform == "win32", reason="UDS exchange")
def test_wire_exchange_succeeds_when_the_endpoint_closes_before_the_turn(sock_path):
    t, got = _serve_once(sock_path, lambda c: None)
    response, closed = probe._unix_exchange(sock_path, b'{"type":"user"}\n', 5)
    t.join(5)
    assert closed is True and response == b"" and got == [b'{"type":"user"}\n']
    assert probe.judge_close(closed, 0.1)["server_closed"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="UDS exchange")
def test_wire_exchange_times_out_when_the_endpoint_closes_only_after_the_turn(sock_path):
    release = threading.Event()
    t, _ = _serve_once(sock_path, lambda c: release.wait(5))
    started = time.monotonic()
    response, closed = probe._unix_exchange(sock_path, b'{"type":"user"}\n', 0.5)
    release.set()
    t.join(5)
    assert (response, closed) == (b"", False) and time.monotonic() - started < 3
    assert probe.judge_close(closed, 0.5)["server_closed"] is False


@pytest.mark.skipif(sys.platform == "win32", reason="UDS exchange")
def test_wire_exchange_does_not_count_an_ok_line_as_the_close(sock_path):
    release = threading.Event()
    t, _ = _serve_once(sock_path, lambda c: (c.sendall(b'{"ok":true}\n'), release.wait(5)))
    response, closed = probe._unix_exchange(sock_path, b'{"type":"user"}\n', 0.5)
    release.set()
    t.join(5)
    assert closed is False and response == b'{"ok":true}\n'


@pytest.mark.skipif(sys.platform == "win32", reason="UDS exchange")
def test_wire_exchange_counts_a_close_after_a_written_line_as_closed(sock_path):
    t, _ = _serve_once(sock_path, lambda c: c.sendall(b'{"ok":false,"error":"stale"}\n'))
    response, closed = probe._unix_exchange(sock_path, b"x\n", 5)
    t.join(5)
    assert closed is True and b"stale" in response


def test_a_reply_with_no_observed_queue_still_counts_as_a_started_turn():
    env = FakeEnv(pending=(0,), reply_on_poll=2)
    out = _run(env, reply_timeout=30)
    assert out["reply_received"] and out["turn_started"]


def test_failure_at_endpoint_listening_writes_nothing():
    env = FakeEnv(listening=False)
    out = _run(env)
    assert out["failed_stage"] == "endpoint_listening"
    assert (out["endpoint_listening"], out["written"], out["reply_received"]) == (False, False, False)
    assert env.written == []


def test_failure_at_write_is_recorded_with_the_error():
    env = FakeEnv(write_error=RuntimeError("refused: auth"))
    out = _run(env)
    assert out["failed_stage"] == "written" and "refused: auth" in out["error"]
    assert out["endpoint_listening"] is True and out["written"] is False
    assert env.listener.closed


def test_a_written_frame_that_starts_no_turn_fails_at_turn_started():
    env = FakeEnv(pending=(0, 1))
    out = _run(env, reply_timeout=5)
    assert out["written"] is True and out["turn_started"] is False and out["reply_received"] is False
    assert out["failed_stage"] == "turn_started"


def test_a_started_turn_with_no_reply_fails_at_reply_received():
    env = FakeEnv(pending=(0, 1, 0))
    out = _run(env, reply_timeout=6)
    assert out["turn_started"] is True and out["reply_received"] is False
    assert out["failed_stage"] == "reply_received"


def test_no_same_box_codex_peer_is_a_typed_refusal():
    listing = {**LISTING, "peers": ["codex-far", "claude-peer"]}
    with pytest.raises(probe.Refusal) as exc:
        _run(FakeEnv(listing=listing))
    assert exc.value.reason == "no_same_box_codex_peer"


def test_a_named_peer_that_is_not_a_same_box_codex_is_refused():
    with pytest.raises(probe.Refusal) as exc:
        _run(FakeEnv(), peer="codex-far")
    assert exc.value.reason == "no_same_box_codex_peer"


def test_a_ready_peer_is_preferred_over_a_merely_listed_one():
    listing = {**LISTING, "peers": ["codex-a", "codex-b"], "ready": ["codex-b"],
               "details": {"codex-a": {"vendor": "codex", "box": "mac-mini"},
                           "codex-b": {"vendor": "codex", "box": "mac-mini"}}}
    assert probe.pick_peer(listing, "mac-mini", str.lower) == "codex-b"


def test_main_exit_codes_and_no_delivered_wording(capsys):
    ok = FakeEnv(pending=(0, 1, 0), reply_on_poll=3)
    assert probe.main(["--json"], env=ok, sleep=lambda s: None) == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["reply_received"] is True
    assert "delivered" not in (out.out + out.err).lower()

    failed = FakeEnv(listening=False)
    assert probe.main(["--json"], env=failed) == 1
    assert "delivered" not in capsys.readouterr().out.lower()

    down = FakeEnv()
    down.router_down = True
    assert probe.main(["--json"], env=down) == 2
    refused = capsys.readouterr()
    assert json.loads(refused.out)["refused"] == "router_unreachable"
    assert "delivered" not in (refused.out + refused.err).lower()


def test_timeout_flag_bounds_the_wait_and_defaults_above_the_turn_bar(capsys):
    assert probe.DEFAULT_REPLY_TIMEOUT == 90.0
    env = FakeEnv(pending=(0,))
    clock = Clock()
    assert probe.main(["--json", "--timeout", "3"], env=env, sleep=clock.sleep, clock=clock) == 1
    assert json.loads(capsys.readouterr().out)["failed_stage"] == "turn_started"


def test_help_exits_zero():
    done = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0
    assert "reply_received" in done.stdout
    assert "--close-timeout" in done.stdout and "--ack-timeout" not in done.stdout


@pytest.mark.skipif(sys.platform == "win32", reason="UDS exchange")
def test_write_frame_sends_one_ndjson_line_then_half_closes_and_judges_the_close(sock_path):
    class _Transport:
        @staticmethod
        def is_pipe(endpoint):
            return False

    class _Contract:
        @staticmethod
        def build_frame(endpoint, name, text, from_box=None):
            return {"msgV": 1, "type": "user", "message": {"role": "user", "content": text},
                    "priority": "next", "from": f"uds:{endpoint}"}

    class _Router:
        _contract = staticmethod(lambda: _Contract)
        _transport = staticmethod(lambda: _Transport)
        _wire_frame = staticmethod(lambda frame: json.dumps(frame).encode())

    env = probe.RouterEnv(_Router())
    env.local_box = lambda: "mac-mini"
    listener = FakeListener()
    t, got = _serve_once(sock_path, lambda c: None)
    out = env.write_frame(listener, sock_path, "hello", 5)
    t.join(5)
    assert out["server_closed"] is True and out["server_close_s"] < 5
    assert len(got) == 1 and got[0].endswith(b"\n") and got[0].count(b"\n") == 1
    assert json.loads(got[0])["type"] == "user"


@pytest.mark.skipif(sys.platform == "win32", reason="UDS exchange")
def test_a_server_that_writes_ok_then_holds_the_socket_is_not_closed(sock_path):
    release = threading.Event()
    t, _ = _serve_once(sock_path, lambda c: (c.sendall(b'{"ok": true}\n'), release.wait(5)))
    _, closed = probe._unix_exchange(sock_path, b"x\n", 0.5)
    release.set()
    t.join(5)
    assert closed is False
    assert probe.judge_close(closed, 0.5)["server_closed"] is False


def test_a_written_refusal_line_is_a_refusal_not_a_close():
    assert probe._written_refusal(b'{"ok":false,"error":"auth"}\n') == "auth"
    assert probe._written_refusal(b'{"ok":true}\n') == ""
    assert probe._written_refusal(b"") == ""


def test_no_router_endpoint_refuses_through_the_real_env(tmp_path):
    done = subprocess.run([sys.executable, str(SCRIPT), "--json", "--endpoint-dir", str(tmp_path)],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 2
    assert json.loads(done.stdout)["refused"] == "router_unreachable"
