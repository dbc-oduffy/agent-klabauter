"""workflow.fire_wait client leg: the cold CLI loops, the warm server refuses so the door runs it cold."""

from __future__ import annotations

import json
from io import StringIO
import time
from io import StringIO
from pathlib import Path

import pytest

from coordinator_core import ipc
from coordinator_core.invoke import __main__ as invoke_main
from coordinator_core.invoke import dispatch as invoke_dispatch

REPO = str(Path(__file__).resolve().parents[3])
FIRE_ID = "fire-test-1"


def _reply(state, *, timed_out=False, timeout_s=7200, found=True, deadline_at=None):
    exited = state == "exited"
    return {
        "fire_id": FIRE_ID,
        "found": found,
        "state": state,
        "outcome": "landed" if exited else None,
        "run_id": "run-1" if exited else None,
        "commit_sha": "abc123" if exited else None,
        "commit_sha_reason": None if exited else "run not exited",
        "timed_out": timed_out,
        "exit_code": 0 if exited else None,
        "timeout_s": timeout_s,
        "deadline_at": deadline_at,
    }


def _install_fake_engine(monkeypatch, replies):
    calls = []
    queue = list(replies)

    async def fake_dispatch(msg, caller=None):
        calls.append(msg)
        return {"jsonrpc": "2.0", "id": msg["id"], "result": queue.pop(0) if len(queue) > 1 else queue[0]}

    monkeypatch.setattr(invoke_dispatch, "dispatch_message", fake_dispatch)
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return calls, sleeps


def _run(params: dict, *, allow_warm=True, stream=False):
    flags = ["--stream"] if stream else []
    return invoke_main._dispatch_argv(
        [invoke_main._FIRE_WAIT_OP, json.dumps(params), *flags], REPO, allow_warm=allow_warm
    )


def test_default_invocation_blocks_through_running_then_prints_one_final_json_line(monkeypatch):
    calls, sleeps = _install_fake_engine(
        monkeypatch, [_reply("running"), _reply("running"), _reply("exited")]
    )

    stdout, _stderr, code = _run({"fire_id": FIRE_ID})

    assert code == 0
    assert len(calls) == 3
    assert sleeps == [5.0, 5.0]
    lines = stdout.strip().splitlines()
    assert len(lines) == 1
    final = json.loads(lines[0])
    assert (final["state"], final["outcome"], final["run_id"], final["commit_sha"]) == (
        "exited", "landed", "run-1", "abc123",
    )


def test_failed_fire_returns_nonzero_with_terminal_receipt(monkeypatch):
    failed = dict(_reply("exited"), outcome="failed", exit_code=1, commit_sha=None,
                  reason="criterion not_met: The specified rebase was not observed.")
    calls, sleeps = _install_fake_engine(monkeypatch, [_reply("running"), failed])

    stdout, _stderr, code = _run({"fire_id": FIRE_ID})

    assert code == 1
    assert json.loads(stdout) == failed
    assert len(calls) == 2 and len(sleeps) == 1


@pytest.mark.parametrize("stream", [False, True])
def test_headless_views_stream_on_the_requested_channel_and_refresh_the_owned_title(monkeypatch, stream):
    from coordinator_core.codex_status import hook
    from coordinator_core.tui_status.session_status import SessionStatusStore

    session_id = "test-codex-session"
    monkeypatch.setenv("CODEX_SESSION_ID", session_id)
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda _self, _sid, _cwd: (None, "run-1", FIRE_ID), raising=False)
    refreshes = []
    monkeypatch.setattr(hook, "refresh_on_change", lambda event, cwd: refreshes.append((event["run_id"], cwd)))
    identity = {"fire_id": FIRE_ID, "run_id": "run-1"}
    working = dict(_reply("running"), run_view={**identity, "stage": "staged", "phase": "review"})
    failed = dict(
        _reply("exited"), outcome="failed", exit_code=1, commit_sha=None,
        run_view={**identity, "stage": "exited", "terminal_outcome": "failed"},
    )
    calls, sleeps = _install_fake_engine(monkeypatch, [working, working, failed])

    stdout, stderr, code = _run({"fire_id": FIRE_ID}, stream=stream)

    assert code == 1
    assert len(calls) == 3 and sleeps == [5.0, 5.0]
    stdout_rows = [json.loads(line) for line in stdout.splitlines()]
    stderr_events = [json.loads(line) for line in stderr.splitlines() if line.startswith('{"event": "stage"')]
    started, terminal = stdout_rows[:-1] if stream else stderr_events
    assert (started["event"], started["lookup"], started["phase"]) == ("stage", "ok", "review")
    assert (terminal["event"], terminal["stage"], terminal["terminal_outcome"]) == ("stage", "exited", "failed")
    assert all(event["fire_id"] == FIRE_ID and event["run_id"] == "run-1" for event in (started, terminal))
    assert stdout_rows[-1] == failed
    if stream:
        assert stderr_events == []
    else:
        assert stdout_rows == [failed]
    assert refreshes == [("run-1", REPO)] * 2


@pytest.mark.parametrize("stream", [False, True])
def test_cli_stage_stream_is_live_before_the_poll_finishes(monkeypatch, stream):
    stage_stderr = StringIO()
    stage_stdout = StringIO()
    stage_stream = stage_stdout if stream else stage_stderr
    running = dict(_reply("running"), run_view={"run_id": "run-1", "stage": "staged"})
    final = _reply("exited")
    _install_fake_engine(monkeypatch, [running, final])

    def observe_during_sleep(_seconds):
        assert json.loads(stage_stream.getvalue())["stage"] == "staged"

    monkeypatch.setattr(time, "sleep", observe_during_sleep)
    args = [invoke_main._FIRE_WAIT_OP, json.dumps({"fire_id": FIRE_ID})]
    if stream:
        args.append("--stream")
    stdout, stderr, code = invoke_main._dispatch_argv(
        args, REPO, stage_stderr=stage_stderr, stage_stdout=stage_stdout,
    )
    assert code == 0
    assert json.loads(stdout) == final
    assert '"event": "stage"' not in stderr
    assert not (stage_stderr if stream else stage_stdout).getvalue()


@pytest.mark.parametrize(("outcome", "reason", "expected"), [
    ("not_landed", "run stopped at staged", 1),
    ("denied", "driver refused", 1),
    ("truncated", "driver stopped early", 1),
    ("clean", None, 0),
])
def test_terminal_disposition_without_driver_exit(monkeypatch, outcome, reason, expected):
    terminal = dict(_reply("exited"), outcome=outcome, reason=reason, commit_sha=None, exit_code=None)
    _install_fake_engine(monkeypatch, [terminal])

    stdout, _, code = _run({"fire_id": FIRE_ID})

    assert json.loads(stdout) == terminal
    assert code == expected


def test_terminal_failure_sets_process_exit_and_keeps_final_receipt(monkeypatch):
    failed = {**_reply("exited"), "exit_code": 7, "outcome": "failed", "commit_sha": None}
    calls, sleeps = _install_fake_engine(monkeypatch, [failed])
    stdout, stderr, code = _run({"fire_id": FIRE_ID})
    assert code == 1
    assert json.loads(stdout) == failed
    assert "process exit 1" in stderr
    assert len(calls) == 1 and not sleeps


def test_poll_interval_is_clamped_to_one_to_sixty(monkeypatch):
    _calls, sleeps = _install_fake_engine(monkeypatch, [_reply("running"), _reply("running"), _reply("exited")])
    _run({"fire_id": FIRE_ID, "poll_interval_s": 0.01})
    assert sleeps == [1.0, 1.0]

    _calls, sleeps = _install_fake_engine(monkeypatch, [_reply("running"), _reply("exited")])
    _run({"fire_id": FIRE_ID, "poll_interval_s": 9999})
    assert sleeps == [60.0]


def test_engine_reported_timeout_returns_timed_out_true_and_exit_one(monkeypatch):
    calls, _sleeps = _install_fake_engine(
        monkeypatch, [_reply("running"), _reply("running", timed_out=True)]
    )

    stdout, _stderr, code = _run({"fire_id": FIRE_ID})

    assert code == 1
    assert len(calls) == 2
    final = json.loads(stdout)
    assert final["timed_out"] is True
    assert final["state"] == "running"


def test_client_deadline_bounds_a_record_the_engine_never_times_out():
    clock = [0.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    ticks = []

    def tick(msg):
        ticks.append(1)
        return {"result": _reply("running", timeout_s=12)}

    response, code = invoke_main._wait_for_fire(
        {"id": 1, "params": {"fire_id": FIRE_ID, "poll_interval_s": 5}},
        dispatch_tick=tick,
        sleep=sleep,
        monotonic=lambda: clock[0],
    )

    assert code == 1
    assert response["result"]["timed_out"] is True
    assert sleeps == [5.0, 5.0, 2.0]
    assert len(ticks) == 4


@pytest.mark.parametrize("stream", [False, True])
def test_unknown_fire_returns_at_once_with_exit_one(monkeypatch, stream):
    calls, sleeps = _install_fake_engine(monkeypatch, [_reply(None, found=False)])

    stdout, stderr, code = _run({"fire_id": FIRE_ID}, stream=stream)

    assert code == 1
    assert len(calls) == 1
    assert sleeps == []
    if stream:
        lookup, result = map(json.loads, stdout.splitlines())
        assert '"event": "stage"' not in stderr
    else:
        lookup, = (json.loads(line) for line in stderr.splitlines() if line.startswith('{"event": "stage"'))
        result = json.loads(stdout)
    assert (lookup["event"], lookup["lookup"], lookup["fire_id"]) == (
        "stage", "error: fire not found", FIRE_ID,
    )
    assert lookup["terminal_outcome"] is None
    assert result == _reply(None, found=False)


def test_wait_rpc_error_prints_one_final_json_line(monkeypatch):
    error = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "invalid params"}}

    async def invalid_wait(_msg, caller=None):
        return error

    monkeypatch.setattr(invoke_dispatch, "dispatch_message", invalid_wait)
    stdout, _stderr, code = _run({})
    assert code == 1
    assert len(stdout.splitlines()) == 1
    assert json.loads(stdout) == error


def test_warm_server_leg_refuses_so_the_door_runs_it_cold(monkeypatch):
    calls, sleeps = _install_fake_engine(monkeypatch, [_reply("exited")])

    with pytest.raises(invoke_main.FireWaitNotWarmServedError) as excinfo:
        _run({"fire_id": FIRE_ID}, allow_warm=False)

    assert ipc._handler_exception_error(excinfo.value)["code"] == ipc.ENTRYPOINT_NOT_WARM_LOADABLE_ERROR
    assert calls == []
    assert sleeps == []


def test_invoke_from_argv_op_propagates_the_refusal_marker():
    from coordinator_core.ops.invoke_from_argv import _invoke_from_argv

    with pytest.raises(invoke_main.FireWaitNotWarmServedError):
        _invoke_from_argv(
            {"argv": [invoke_main._FIRE_WAIT_OP, json.dumps({"fire_id": FIRE_ID})], "cwd": REPO}
        )


def test_other_ops_on_the_warm_server_leg_are_still_served(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stdout, _stderr, code = invoke_main._dispatch_argv(["ping"], str(tmp_path), allow_warm=False)

    assert code == 0
    assert stdout.strip()


def _view(stage, freshness="live", terminal_outcome=None):
    return {
        "run_id": "run-1", "fire_id": FIRE_ID, "stage": stage, "phase": None,
        "freshness": freshness, "terminal_outcome": terminal_outcome,
        "next_action": f"after {stage}", "observed_at": None,
    }


def _stage_events(stderr):
    return [json.loads(line) for line in stderr.splitlines() if line.startswith('{"event": "stage"')]


def test_stage_sequence_writes_one_stderr_line_per_transition_then_one_final_reply(monkeypatch):
    stages = ["sizing", "scouting", "scouting", "review"]
    replies = [dict(_reply("running"), run_view=_view(s)) for s in stages] + [
        dict(_reply("exited"), run_view=_view("landed", "terminal", "landed"))
    ]
    _install_fake_engine(monkeypatch, replies)

    stdout, stderr, code = _run({"fire_id": FIRE_ID})

    assert code == 0
    assert [e["stage"] for e in _stage_events(stderr)] == ["sizing", "scouting", "review", "landed"]
    assert len(stdout.strip().splitlines()) == 1 and "event" not in json.loads(stdout)


def test_restarted_wait_names_the_current_stage_first(monkeypatch):
    _install_fake_engine(monkeypatch, [dict(_reply("running"), run_view=_view("review")), _reply("exited")])

    _stdout, stderr, _code = _run({"fire_id": FIRE_ID})

    assert _stage_events(stderr)[0]["stage"] == "review"


def test_stream_puts_stage_lines_and_the_final_reply_on_stdout_in_order(monkeypatch):
    _install_fake_engine(
        monkeypatch,
        [dict(_reply("running"), run_view=_view("review")),
         dict(_reply("exited"), run_view=_view("landed", "terminal", "landed"))],
    )

    stdout, stderr, code = _run({"fire_id": FIRE_ID}, stream=True)

    assert code == 0
    rows = [json.loads(line) for line in stdout.splitlines()]
    assert [r.get("event") for r in rows] == ["stage", "stage", None]
    assert rows[-1]["state"] == "exited"
    assert _stage_events(stderr) == []


def test_on_transition_callback_replaces_the_default_stage_writer():
    seen = []
    ticks = iter([
        {"result": dict(_reply("running"), run_view=_view("sizing"))},
        {"result": dict(_reply("exited"), run_view=_view("landed", "terminal", "landed"))},
    ])

    invoke_main._wait_for_fire(
        {"id": 1, "params": {"fire_id": FIRE_ID}},
        dispatch_tick=lambda _m: next(ticks),
        sleep=lambda _s: None,
        on_transition=seen.append,
    )

    assert [e["stage"] for e in seen] == ["sizing", "landed"]


def test_failed_fire_stage_line_is_lookup_ok_with_failed_outcome_and_final_exit_one(monkeypatch):
    failed = dict(
        _reply("exited"), outcome="failed", exit_code=1, commit_sha=None, reason="boom",
        run_view=_view("review", "terminal", "failed"),
    )
    _install_fake_engine(monkeypatch, [failed])

    stdout, stderr, code = _run({"fire_id": FIRE_ID})

    stage_line, = _stage_events(stderr)
    assert code == 1
    assert stage_line["lookup"] == "ok" and stage_line["terminal_outcome"] == "failed"
    assert json.loads(stdout)["exit_code"] == 1


@pytest.mark.parametrize(("binding", "event_fire", "event_run", "refreshes"), [
    ((None, "run-1", FIRE_ID), FIRE_ID, "run-1", 1),
    ((None, "run-other", "fire-other"), FIRE_ID, "run-1", 0),
    ((None, "run-1", "fire-other"), FIRE_ID, "run-1", 0),
    ((None, "run-other", FIRE_ID), FIRE_ID, "run-1", 0),
    ((None, "run-1", FIRE_ID), None, "run-1", 0),
    (None, FIRE_ID, "run-1", 0),
], ids=["owned", "foreign-pair", "same-run-other-fire", "other-run-same-fire", "no-fire", "unbound"])
def test_title_repaints_only_for_the_bound_run_and_fire_and_the_stage_line_always_lands(
    monkeypatch, binding, event_fire, event_run, refreshes
):
    from coordinator_core.codex_status import hook
    from coordinator_core.tui_status.session_status import SessionStatusStore

    monkeypatch.setenv("CODEX_SESSION_ID", "test-codex-session")
    monkeypatch.setattr(SessionStatusStore, "bound_run", lambda _self, _sid, _cwd: binding, raising=False)
    painted = []
    monkeypatch.setattr(hook, "refresh_on_change", lambda event, cwd: painted.append(event))
    sink = StringIO()
    event = {"event": "stage", "lookup": "ok", "fire_id": event_fire, "run_id": event_run, "stage": "review"}

    invoke_main._stage_line_and_title(REPO, sink)(event)

    assert json.loads(sink.getvalue()) == event
    assert len(painted) == refreshes


class _BrokenStream:
    def write(self, _text):
        raise BrokenPipeError("stage stream closed")

    def flush(self):
        raise BrokenPipeError("stage stream closed")


def test_broken_stage_stream_drops_the_stage_line_and_the_final_receipt_still_prints(monkeypatch):
    _install_fake_engine(monkeypatch, [_reply("running"), _reply("exited")])
    monkeypatch.setattr(invoke_main.sys, "stderr", _BrokenStream())
    invoke_main._write_stage_line({"event": "stage"})
    stdout, _stderr, code = _run({"fire_id": FIRE_ID})
    lines = stdout.strip().splitlines()
    assert code == 0 and len(lines) == 1 and json.loads(lines[0])["fire_id"] == FIRE_ID
