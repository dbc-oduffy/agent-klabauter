"""The per-call step record: running step, bounds, per-thread binding, and the shim's guard names."""
from __future__ import annotations

import contextlib
import threading
import time

from coordinator_core.host_hooks import backstop, step_trace
from coordinator_core.host_hooks.contract import HostEvent


def _in_thread(fn) -> None:
    worker = threading.Thread(target=fn, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive()


def test_running_is_the_innermost_open_step_and_finished_steps_carry_ms():
    record: dict = {}
    seen: list = []

    def work():
        step_trace.bind(record)
        with step_trace.step("dial"):
            pass
        with step_trace.step("nag"):
            with step_trace.step("worker_check"):
                seen.append(step_trace.snapshot(record, time.perf_counter()))
            seen.append(step_trace.snapshot(record, time.perf_counter()))
        seen.append(step_trace.snapshot(record, time.perf_counter()))

    _in_thread(work)
    assert [s["running"] for s in seen] == ["worker_check", "nag", None]
    assert [name for name, _ in seen[2]["steps"]] == ["dial", "worker_check", "nag"]
    assert all(ms >= 0 for _, ms in seen[2]["steps"]) and seen[2]["running_ms"] == 0.0


def test_steps_past_the_bound_fold_into_other_and_names_are_cut():
    record: dict = {}

    def work():
        step_trace.bind(record)
        for i in range(40):
            with step_trace.step("x" * 100 + str(i)):
                pass

    _in_thread(work)
    steps = step_trace.snapshot(record, time.perf_counter())["steps"]
    assert len(steps) == step_trace.MAX_STEPS + 1 and steps[-1][0] == "other"
    assert all(len(name) <= step_trace.MAX_NAME for name, _ in steps)


def test_a_step_that_raises_is_closed_and_an_unbound_thread_records_nothing():
    record: dict = {}

    def work():
        step_trace.bind(record)
        with contextlib.suppress(ValueError), step_trace.step("adapt"):
            raise ValueError

    _in_thread(work)
    assert step_trace.snapshot(record, time.perf_counter())["running"] is None

    def unbound():
        with step_trace.step("adapt"):
            pass

    _in_thread(unbound)
    assert [n for n, _ in step_trace.snapshot(record, time.perf_counter())["steps"]] == ["adapt"]


def test_a_late_worker_never_writes_into_the_next_calls_record():
    first, second = {}, {}
    held, release = threading.Event(), threading.Event()

    def late():
        step_trace.bind(first)
        with step_trace.step("nag"):
            held.set()
            release.wait(5)
        with step_trace.step("render"):
            pass

    worker = threading.Thread(target=late, daemon=True)
    worker.start()
    assert held.wait(5)

    def following():
        step_trace.bind(second)
        with step_trace.step("adapt"):
            release.set()
            worker.join(5)

    _in_thread(following)
    names = lambda record: [n for n, _ in step_trace.snapshot(record, time.perf_counter())["steps"]]
    assert names(first) == ["nag", "render"] and names(second) == ["adapt"]


def test_backstop_names_each_guard_it_runs():
    record: dict = {}

    def work():
        step_trace.bind(record)
        backstop.match(HostEvent(host="codex", event="PreToolUse", session_id="s", tool_name="Bash",
                                 tool_input={"command": "ls"}, cwd="", metadata={}))
        backstop.match(HostEvent(host="codex", event="PreToolUse", session_id="s", tool_name="mcp__a__b",
                                 tool_input={}, cwd="", metadata={}))

    _in_thread(work)
    names = [n for n, _ in step_trace.snapshot(record, time.perf_counter())["steps"]]
    assert names == ["backstop:%s" % g for g in backstop.GUARD_MODULES] + [
        "backstop:force-push-main", "backstop:block-perforce-submit"]
