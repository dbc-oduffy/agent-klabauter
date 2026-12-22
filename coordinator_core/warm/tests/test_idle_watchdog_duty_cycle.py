from coordinator_core.warm import server


def test_a_short_tick_rests_the_poll() -> None:
    assert server._idle_watchdog_wait(0.1) == server._IDLE_WATCHDOG_POLL_SECS


def test_a_long_tick_rests_four_times_its_length() -> None:
    assert server._idle_watchdog_wait(10.0) == 40.0


def test_the_loop_rests_by_the_last_tick(monkeypatch, tmp_path) -> None:
    waits: list = []
    ticks = iter([0.0, 10.0])

    class Stop:
        def wait(self, secs):
            waits.append(secs)
            return len(waits) > 2

    clock = {"t": 0.0}
    monkeypatch.setattr(server.time, "monotonic", lambda: clock["t"])
    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx.engine_root = tmp_path
    ctx._idle_watchdog_stop = Stop()

    def tick():
        clock["t"] += next(ticks)

    ctx._idle_tick = tick
    server._ServerContext._idle_watchdog_loop(ctx)
    assert waits == [server._IDLE_WATCHDOG_POLL_SECS, server._IDLE_WATCHDOG_POLL_SECS, 40.0]


def test_a_failed_tick_does_not_end_the_watchdog(tmp_path) -> None:
    """An error outside a tick's own guarded arms ended the thread, and stalled runs were never halted again."""
    ticks: list = []

    class Stop:
        def wait(self, _secs):
            return len(ticks) >= 2

    ctx = server._ServerContext.__new__(server._ServerContext)
    ctx.engine_root = tmp_path
    ctx._idle_watchdog_stop = Stop()

    def tick():
        ticks.append(1)
        if len(ticks) == 1:
            raise RuntimeError("completion sweep failed")

    ctx._idle_tick = tick
    server._ServerContext._idle_watchdog_loop(ctx)
    assert len(ticks) == 2
