"""submission_state reads queue and recent turns for an enqueued message id, read-only."""
from contextlib import contextmanager

import pytest

from coordinator_core.agent_pipe import codex_app_server as cas


class Conn:
    def __init__(self, script):
        self.script = script
        self.calls = []

    def request(self, method, params, deadline, unreachable=False):
        self.calls.append((method, params))
        out = self.script[method]
        if isinstance(out, list):
            out = out.pop(0)
        if isinstance(out, Exception):
            raise out
        return out


def _patch(monkeypatch, conn):
    seen = {}

    @contextmanager
    def connect(argv, *, experimental=False, timeout=None):
        seen.update(argv=argv, experimental=experimental, timeout=timeout)
        yield conn

    monkeypatch.setattr(cas, "_connect", connect)
    return seen


def _turn_with(client_id):
    return {"data": [{"id": "u1", "items": [
        {"type": "agentMessage", "id": "a", "text": "x"},
        {"type": "userMessage", "id": "i", "clientId": client_id, "content": []},
    ]}]}


def test_present_in_queue_skips_turns(monkeypatch):
    conn = Conn({"thread/queue/list": {"data": [{"clientUserMessageId": "m1", "id": "q"}]}})
    seen = _patch(monkeypatch, conn)
    assert cas.submission_state(["p"], "t", "m1") is True
    assert seen == {"argv": ["p"], "experimental": True, "timeout": 0.2}
    assert [m for m, _ in conn.calls] == ["thread/queue/list"]


def test_queue_pages_are_followed(monkeypatch):
    conn = Conn({"thread/queue/list": [
        {"data": [{"clientUserMessageId": "other"}], "nextCursor": "c1"},
        {"data": [{"clientUserMessageId": "m1"}]},
    ]})
    _patch(monkeypatch, conn)
    assert cas.submission_state(["p"], "t", "m1") is True
    assert conn.calls[1] == ("thread/queue/list", {"threadId": "t", "cursor": "c1"})


def test_consumed_message_found_in_turns(monkeypatch):
    conn = Conn({"thread/queue/list": {"data": []}, "thread/turns/list": _turn_with("m1")})
    _patch(monkeypatch, conn)
    assert cas.submission_state(["p"], "t", "m1") is True
    assert conn.calls[1] == ("thread/turns/list", {
        "threadId": "t", "limit": 20, "sortDirection": "desc", "itemsView": "full"})


def test_absent_everywhere_is_false(monkeypatch):
    conn = Conn({"thread/queue/list": {"data": []}, "thread/turns/list": _turn_with("other")})
    _patch(monkeypatch, conn)
    assert cas.submission_state(["p"], "t", "m1") is False


@pytest.mark.parametrize("text", [
    "no rollout found for thread id T",
    "thread T is not materialized yet; thread/turns/list is unavailable before first user message",
])
def test_no_history_error_means_absent(monkeypatch, text):
    conn = Conn({"thread/queue/list": {"data": []},
                 "thread/turns/list": cas.AppServerError(-32600, text)})
    _patch(monkeypatch, conn)
    assert cas.submission_state(["p"], "t", "m1") is False


@pytest.mark.parametrize("exc", [
    cas.AppServerError(-32600, "invalid params"),
    cas.AppServerError(-32603, "no rollout found"),
    cas.AppServerError(-1, "timed out waiting for the app-server"),
    cas.AppServerError(-1, "app-server connection closed: eof"),
])
def test_other_turns_errors_raise(monkeypatch, exc):
    conn = Conn({"thread/queue/list": {"data": []}, "thread/turns/list": exc})
    _patch(monkeypatch, conn)
    with pytest.raises(cas.AppServerError):
        cas.submission_state(["p"], "t", "m1")


def test_queue_list_error_raises(monkeypatch):
    conn = Conn({"thread/queue/list": cas.AppServerError(-32600, "no rollout found")})
    _patch(monkeypatch, conn)
    with pytest.raises(cas.AppServerError):
        cas.submission_state(["p"], "t", "m1")


def test_unreachable_raises(monkeypatch):
    @contextmanager
    def connect(argv, *, experimental=False, timeout=None):
        raise cas.AppServerUnreachable(-1, "cannot spawn proxy")
        yield

    monkeypatch.setattr(cas, "_connect", connect)
    with pytest.raises(cas.AppServerUnreachable):
        cas.submission_state(["p"], "t", "m1")


def test_never_writes_to_the_thread(monkeypatch):
    conn = Conn({"thread/queue/list": {"data": []}, "thread/turns/list": _turn_with("x")})
    _patch(monkeypatch, conn)
    cas.submission_state(["p"], "t", "m1")
    assert {m for m, _ in conn.calls} <= {"thread/queue/list", "thread/turns/list"}
