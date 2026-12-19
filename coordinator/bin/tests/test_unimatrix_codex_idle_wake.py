"""An idle TUI-held Codex thread gets a turn started through its private session server, not an item queued.

A running turn keeps the steer and queue routes; a thread proven idle whose `turn/start` fails is a typed
TurnNotStarted, never a queued-and-ok result.
"""
import asyncio
import importlib.util
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
THREAD = "01a1b6aa-0000-7000-8000-0000000000ee"


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pc = _load("unimatrix-peer-codex.py", "unimatrix_peer_codex_idle_wake")


class _Writer:
    def close(self):
        pass


class FakeWs:
    """A private-session client: `status` is the latest turn's status; `start_error` makes turn/start fail."""

    def __init__(self, status="completed", start_error=None):
        self.status, self.start_error = status, start_error
        self.calls, self.writer = [], _Writer()
        self._events = []

    async def call(self, method, params, timeout=None):
        self.calls.append((method, params))
        if method == "initialize":
            return {}
        if method == "thread/turns/list":
            return {"data": [{"id": "t0", "status": self.status}]}
        if method == "turn/start":
            if self.start_error:
                raise pc.RpcError("turn/start", {"code": -32000, "message": self.start_error})
            self._events = [
                {"method": "item/completed", "params": {"threadId": THREAD, "turnId": "t1",
                                                        "item": {"type": "agentMessage", "phase": "final_answer",
                                                                 "text": "idle-reply-nonce"}}},
                {"method": "turn/completed", "params": {"threadId": THREAD, "turn": {"id": "t1", "status": "completed"}}},
            ]
            return {"turn": {"id": "t1"}}
        raise AssertionError(method)

    async def send(self, payload):
        self.calls.append(("send", payload))

    async def recv(self):
        import json
        return json.dumps(self._events.pop(0))


@pytest.fixture
def seam(monkeypatch):
    state = {"ws": FakeWs(), "queued": [], "connect_error": None, "socket": "/private/session.sock"}

    async def connect(sock, path=None):
        state["connected"] = (sock, path)
        if state["connect_error"]:
            raise state["connect_error"]
        return state["ws"]

    async def queue_turn(thread_id, text, timeout=None, **kw):
        state["queued"].append(text)
        return "queued-reply"

    monkeypatch.setattr(pc.WsClient, "connect", staticmethod(connect))
    monkeypatch.setattr(pc, "queue_turn", queue_turn)
    monkeypatch.setattr(pc, "_private_session_socket", lambda thread_id: state["socket"])
    monkeypatch.setattr(pc, "_native_sender_thread", lambda text: None)
    monkeypatch.setattr(pc.sys, "platform", "darwin")
    return state


def _run(**kw):
    return asyncio.run(pc.codex_turn("/daemon.sock", THREAD, "reply-body", tui_held=True, timeout=5, **kw))


def test_an_idle_tui_held_thread_gets_a_turn_started_not_a_queued_item(seam):
    events = []
    out = _run(on_queued=lambda: events.append("queued"), on_echoed=lambda: events.append("echoed"))
    assert out == "idle-reply-nonce"
    assert seam["queued"] == []
    assert seam["connected"] == ("/private/session.sock", "/rpc")
    starts = [c for c in seam["ws"].calls if c[0] == "turn/start"]
    assert len(starts) == 1 and starts[0][1]["threadId"] == THREAD
    assert starts[0][1]["input"][0]["text"] == "reply-body"
    assert events == ["queued", "echoed"]


def test_a_thread_with_a_running_turn_keeps_the_queue_route(seam):
    seam["ws"] = FakeWs(status="inProgress")
    assert _run() == "queued-reply"
    assert seam["queued"] == ["reply-body"]
    assert not [c for c in seam["ws"].calls if c[0] == "turn/start"]


def test_an_idle_thread_whose_turn_start_fails_is_a_typed_not_started_never_queued(seam):
    seam["ws"] = FakeWs(start_error="thread not loaded")
    with pytest.raises(pc.TurnNotStarted, match="did not start the turn"):
        _run()
    assert seam["queued"] == []


def test_a_thread_with_no_private_session_socket_keeps_the_queue_route(seam):
    seam["socket"] = None
    assert _run() == "queued-reply"
    assert seam["queued"] == ["reply-body"] and "connected" not in seam


def test_an_unreachable_private_session_keeps_the_queue_route(seam):
    seam["connect_error"] = OSError("refused")
    assert _run() == "queued-reply"
    assert seam["queued"] == ["reply-body"]


def test_the_idle_wake_input_is_only_the_held_message_never_a_borrowed_user_turn(seam):
    _run()
    starts = [c for c in seam["ws"].calls if c[0] == "turn/start"]
    assert [i["text"] for i in starts[0][1]["input"]] == ["reply-body"]
    assert not [c for c in seam["ws"].calls if c[0] in ("turn/steer", "thread/resume")]


def test_on_windows_there_is_no_private_session_so_the_wake_is_not_attempted_and_the_queue_route_holds(seam, monkeypatch):
    # The wake gap on win32: no private session socket is read, so an idle held thread is queued until its next
    # turn; the sender sees deliver_when. A live Machine-a check is owed.
    monkeypatch.setattr(pc.sys, "platform", "win32")
    assert _run() == "queued-reply"
    assert seam["queued"] == ["reply-body"] and "connected" not in seam


def test_a_thread_not_held_by_a_tui_never_starts_through_the_private_session(seam, monkeypatch):
    async def native(sock, thread_id, text):
        return "native-reply"

    monkeypatch.setattr(pc, "attempt_native_slot", native)
    out = asyncio.run(pc.codex_turn("/daemon.sock", THREAD, "reply-body", tui_held=False, timeout=5))
    assert out == "native-reply" and "connected" not in seam


def test_the_held_line_says_held_not_yet_read_and_never_delivers():
    send = _load("unimatrix-send.py", "unimatrix_send_idle_wake")
    by = time.mktime(time.strptime("2026-12-03 21:30:15", "%Y-%m-%d %H:%M:%S"))
    line = send.held_line("codex-a", {"pending": 2, "oldest_age_s": 5, "deliver_by": by})
    assert line == ("held for codex-a: 2 pending, oldest 5s, not yet read; hold ages out at 21:30:15"
                    "; stays tracked to the 900s inflight bound, a late echo reads delivered")
    head = line.split("; stays tracked")[0]
    assert "deliver" not in head and "next turn start" not in head


def test_a_turn_start_that_times_out_names_that_the_turn_may_have_started(seam):
    class SlowWs(FakeWs):
        async def call(self, method, params, timeout=None):
            if method == "turn/start":
                await asyncio.sleep(5)
            return await super().call(method, params, timeout)

    seam["ws"] = SlowWs()
    with pytest.raises(pc.TurnNotStarted, match="may have started"):
        asyncio.run(pc.codex_turn("/daemon.sock", THREAD, "reply-body", tui_held=True, timeout=0.05))
    assert seam["queued"] == []


@pytest.fixture
def idle_sink():
    seen = []
    token = pc.IDLE_WAKE_SINK.set(seen.append)
    yield seen
    pc.IDLE_WAKE_SINK.reset(token)


def test_a_held_thread_with_no_private_session_server_reports_idle_not_woken_before_it_queues(seam, idle_sink):
    seam["socket"] = None
    order = []
    assert _run(on_queued=lambda: order.append(("queued", len(idle_sink)))) == "queued-reply"
    assert len(idle_sink) == 1 and idle_sink[0]["idle"] is True and idle_sink[0]["woke"]["woke"] is False
    assert "no private session server" in idle_sink[0]["woke"]["reason"]
    assert seam["queued"] == ["reply-body"]


def test_an_unreachable_private_session_reports_idle_not_woken_with_a_reason(seam, idle_sink):
    seam["connect_error"] = OSError("refused")
    assert _run() == "queued-reply"
    assert len(idle_sink) == 1 and idle_sink[0]["idle"] is True
    assert idle_sink[0]["woke"]["woke"] is False and "unreachable" in idle_sink[0]["woke"]["reason"]


def test_a_running_turn_is_not_reported_idle(seam, idle_sink):
    seam["ws"] = FakeWs(status="inProgress")
    assert _run() == "queued-reply"
    assert idle_sink == []


def test_a_started_turn_reports_woken_before_the_queued_callback_fires(seam, idle_sink):
    seen_at_queued = []
    assert _run(on_queued=lambda: seen_at_queued.append(list(idle_sink))) == "idle-reply-nonce"
    assert idle_sink == [{"idle": True, "woke": {"woke": True, "vendor": "codex"}}]
    assert seen_at_queued == [idle_sink]


def test_a_failed_turn_start_stays_a_typed_failure_and_reports_nothing(seam, idle_sink):
    seam["ws"] = FakeWs(start_error="thread not loaded")
    with pytest.raises(pc.TurnNotStarted):
        _run()
    assert idle_sink == []
