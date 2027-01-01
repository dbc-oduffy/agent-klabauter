"""A recipient nothing reaches is asked seldom, and a notice for it ends instead of repeating for ever."""

from __future__ import annotations

import pytest

from coordinator_core.agent_pipe import bridge, unreached

DOWN = "codex queue: no upgrade reply from the app-server (code -1)"


@pytest.fixture(autouse=True)
def _fresh():
    unreached.reset()
    yield
    unreached.reset()


def test_a_session_nothing_binds_is_gone_at_once_and_asked_again_after_an_hour():
    assert unreached.record("s", "unroutable", bridge.NO_BINDING, now=0) == unreached.GONE
    assert unreached.state("s", now=unreached.ASK_AGAIN_S - 1) == unreached.GONE
    assert unreached.state("s", now=unreached.ASK_AGAIN_S) is None


def test_a_session_that_is_bound_again_is_asked_at_once(monkeypatch):
    from coordinator_core.agent_pipe import roster

    unreached.record("s", "unroutable", bridge.NO_BINDING, now=0)
    monkeypatch.setattr(roster, "resolve", lambda target: {"id": target})
    assert unreached.state("s", now=1) is None
    unreached.record("s", "unroutable", DOWN, now=1)
    assert unreached.state("s", now=2) == unreached.GONE  # bound, and not answering


def test_a_live_session_without_a_roster_row_counts_as_bound(monkeypatch):
    """`route` reaches such a session through the harness registry, so it must not stay given up."""
    from coordinator_core.agent_pipe import roster

    monkeypatch.setattr(roster, "resolve", lambda target: None)
    unreached.record("s", "unroutable", bridge.NO_BINDING, now=0)
    clock, asked = [100.0], []
    monkeypatch.setattr(unreached.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(bridge, "_live_session_binding", lambda name: asked.append(name))
    assert [unreached.state("s", now=1) for _ in range(5)] == [unreached.GONE] * 5 and asked == ["s"]
    clock[0] += unreached.BOUND_CHECK_S
    monkeypatch.setattr(bridge, "_live_session_binding", lambda name: {"kind": "claude", "id": name})
    assert unreached.state("s", now=1) is None


def test_a_bound_session_that_does_not_answer_is_asked_after_longer_and_longer_pauses():
    now = 0.0
    for pause in unreached.PAUSES_S:
        assert unreached.record("s", "unroutable", DOWN, now=now) == unreached.WAIT
        assert unreached.state("s", now=now + pause - 0.5) == unreached.WAIT
        assert unreached.state("s", now=now + pause) is None
        now += pause
    assert unreached.record("s", "unroutable", DOWN, now=now) == unreached.GONE


@pytest.mark.parametrize("status, after", [("queued", None), ("delivered", None), ("refused", unreached.WAIT)])
def test_a_delivery_clears_the_record_and_a_routing_refusal_does_not(status, after):
    unreached.record("s", "unroutable", DOWN, now=0)
    unreached.record("s", status, None, now=0.2)
    assert unreached.state("s", now=0.5) == after


def test_the_bridge_names_the_reason_the_record_reads(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    delivery = bridge.route(bridge.make_message("workflow.fire", "00000000-0000-4000-8000-00000000dead", "x"))
    assert (delivery.status, delivery.reason) == ("unroutable", bridge.NO_BINDING)
