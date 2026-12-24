"""A hook op the engine has removed is answered silently on the two ways the plugin's dispatcher takes past both
launchers: the listener, and without one `reentrant_dispatch`. `test_hook_run_retired.py` holds the launchers' half."""

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from coordinator_core.hooks.production_leg_ledger import RETIRED_BESIDE_SUBMIT, RETIRED_HOOK_OPS
from coordinator_core.warm import cookie, hook_http, supervisor
from coordinator_core.warm.entry_seam import OpUnavailableError, reentrant_dispatch


class _InFlight:
    def enter(self) -> None: ...

    def exit(self) -> None: ...

    def __call__(self) -> int:
        return 0


class _Ctx:
    def __init__(self, engine_root) -> None:
        self.engine_root, self.engine_token = engine_root, "testtoken0000000"
        self.in_flight, self.last_admit_monotonic = _InFlight(), 0.0


@pytest.fixture
def post(tmp_path, monkeypatch):
    """Post one event to the real handler; an op that reaches dispatch is answered as an unknown one."""
    dispatched = []

    def collect(frame, *_rest):
        dispatched.append(json.loads(frame)["method"])
        return json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "Method not found"}}).encode()

    monkeypatch.setattr(supervisor, "_park_while_handover_pending", lambda _ctx: None)
    monkeypatch.setattr(supervisor, "_collect_response", collect)
    monkeypatch.setattr(supervisor, "_frame_from_request", lambda frame, _token: frame)
    monkeypatch.setattr(hook_http, "record_failure", lambda *_a, **_k: (None, False))
    for name in ("version_state", "server_sha", "close_listener", "drain", "record_invocation", "record_exit", "dispatch"):
        monkeypatch.setattr(_Ctx, name, None, raising=False)
    token = cookie.ensure(tmp_path)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), supervisor._make_handler(_Ctx(tmp_path)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def send(op, event):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s/%s" % (httpd.server_address[1], supervisor.HOOK_PATH, op),
            data=json.dumps(event).encode(), headers={cookie.COOKIE_HEADER: token},
        )
        with urllib.request.urlopen(request, timeout=10) as answer:
            return json.loads(answer.read()), list(dispatched)

    try:
        yield send
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.parametrize("op", sorted(RETIRED_HOOK_OPS))
@pytest.mark.parametrize("event", [
    {"hook_event_name": "UserPromptSubmit", "prompt": "x"},
    {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}},
])
def test_a_retired_op_is_answered_with_no_objection_and_no_note(post, op, event):
    assert post(op, event) == ({"hookSpecificOutput": {"hookEventName": event["hook_event_name"]}}, [])


def test_session_end_gets_no_wrapper(post):
    assert post("hooks.session_heartbeat", {"hook_event_name": "SessionEnd"}) == ({}, [])


_SUBMISSION = {"hook_event_name": "PreToolUse", "tool_name": "Workflow", "tool_input": {"name": "coordinator:engine-ask", "args": {"ask": "x"}}}


@pytest.mark.parametrize("op", sorted(RETIRED_HOOK_OPS))
def test_only_the_op_beside_the_submit_op_is_silent_about_a_submission(post, op):
    body, dispatched = post(op, _SUBMISSION)
    assert ("systemMessage" not in body) == (op in RETIRED_BESIDE_SUBMIT) == (dispatched == [])


def test_an_op_that_is_merely_unknown_still_says_it_did_not_run(post):
    body, dispatched = post("hooks.no_such_op", {"hook_event_name": "PreToolUse", "tool_name": "Bash"})
    assert "did not run" in body["systemMessage"] and dispatched == ["hooks.no_such_op"]


@pytest.mark.parametrize("op", sorted(RETIRED_HOOK_OPS))
def test_without_a_listener_a_retired_op_is_silent_too(op):
    assert reentrant_dispatch(op, {"tool_name": "Bash"}) == {}
    if op in RETIRED_BESIDE_SUBMIT:
        assert reentrant_dispatch(op, _SUBMISSION) == {}
    else:
        with pytest.raises(OpUnavailableError):
            reentrant_dispatch(op, _SUBMISSION)


def test_without_a_listener_an_unknown_op_still_raises():
    with pytest.raises(OpUnavailableError):
        reentrant_dispatch("hooks.no_such_op", {"tool_name": "Bash"})
