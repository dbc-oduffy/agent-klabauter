import time

from coordinator_core.bash_guards import leg_attribution as la


def _burn(ms: float) -> None:
    # Wall must also reach `ms`: thread_time is coarse on Windows, so cpu alone can end early.
    end = time.thread_time() + ms / 1000.0
    wall_end = time.perf_counter() + ms / 1000.0
    while time.thread_time() < end or time.perf_counter() < wall_end:
        pass


def test_inactive_is_noop_and_shared():
    assert not la.active()
    assert la.leg("a") is la.leg("b")
    with la.leg("a"):
        pass
    assert la.summary() is None


def test_active_names_legs_over_floor_sorted_and_capped():
    token = la.begin()
    try:
        with la.leg("slow"):
            _burn(80)
        with la.leg("slower"):
            _burn(120)
        with la.leg("fast"):
            pass
        s = la.summary(top=3, floor_ms=50.0)
    finally:
        la.end(token)
    assert [r["name"] for r in s] == ["slower", "slow"]
    assert all(set(r) == {"name", "ms", "cpu_ms", "wall_ms"} for r in s)
    assert all(r["ms"] == r["cpu_ms"] for r in s)
    # thread_time and perf_counter tick on different clocks (thread_time is ~15.6ms-granular on
    # Windows), so cpu can read a tick above wall; only a gross excess is a defect.
    assert all(r["wall_ms"] >= r["cpu_ms"] - 20.0 for r in s)


def test_blocked_leg_ranks_by_wall_with_near_zero_cpu():
    token = la.begin()
    try:
        started = time.perf_counter()
        with la.leg("busy"):
            _burn(60)
        busy_s = time.perf_counter() - started
        with la.leg("blocked"):
            # outlasts however long the busy leg was held off the cpu
            time.sleep(max(0.2, busy_s + 0.1))
        s = la.summary(top=3, floor_ms=50.0)
    finally:
        la.end(token)
    assert [r["name"] for r in s] == ["blocked", "busy"]
    assert s[0]["wall_ms"] >= 190 and s[0]["cpu_ms"] < 30


def test_same_name_accumulates():
    token = la.begin()
    try:
        for _ in range(2):
            with la.leg("x"):
                _burn(60)
        assert la.summary(floor_ms=50.0)[0]["name"] == "x"
    finally:
        la.end(token)


def test_top_limits_rows():
    token = la.begin()
    try:
        for n in "abc":
            with la.leg(n):
                _burn(15)
        assert len(la.summary(top=2, floor_ms=10.0)) == 2
    finally:
        la.end(token)


def test_end_deactivates():
    token = la.begin()
    la.end(token)
    assert not la.active()
