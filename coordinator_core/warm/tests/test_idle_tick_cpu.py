import json
from pathlib import Path

from coordinator_core.warm import idle_tick_cpu


class _Clock:
    def __init__(self) -> None:
        self.wall = 0.0
        self.cpu = 0.0


def _ledger(clock: _Clock, window: float = 300.0) -> idle_tick_cpu.TickCpu:
    return idle_tick_cpu.TickCpu(window_secs=window, clock=lambda: clock.wall, cpu=lambda: clock.cpu)


def test_each_arm_is_booked_the_cpu_since_the_previous_lap(tmp_path: Path) -> None:
    clock = _Clock()
    cpu = _ledger(clock)
    path = tmp_path / idle_tick_cpu.FILENAME
    for _ in range(2):
        cpu.start_tick()
        clock.cpu += 0.010
        cpu.lap("roots")
        clock.cpu += 0.200
        cpu.lap("atlas_catchup")
        clock.wall += 150.0
        row = cpu.end_tick(path)
    assert row is not None
    assert json.loads(path.read_text().splitlines()[0]) == row
    assert row["ticks"] == 2
    assert row["tick_cpu_ms"] == 420.0
    assert row["tick_max_ms"] == 210.0
    assert list(row["arms"]) == ["atlas_catchup", "roots"]
    assert row["arms"]["atlas_catchup"] == {"calls": 2, "cpu_ms": 400.0, "max_ms": 200.0}


def test_no_row_before_the_window_closes_and_a_new_window_starts_empty(tmp_path: Path) -> None:
    clock = _Clock()
    cpu = _ledger(clock)
    path = tmp_path / idle_tick_cpu.FILENAME
    cpu.start_tick()
    clock.cpu += 0.050
    cpu.lap("roots")
    clock.wall += 299.0
    assert cpu.end_tick(path) is None
    assert not path.exists()
    clock.wall += 1.0
    cpu.start_tick()
    assert cpu.end_tick(path)["arms"] == {"roots": {"calls": 1, "cpu_ms": 50.0, "max_ms": 50.0}}
    clock.wall += 300.0
    cpu.start_tick()
    assert cpu.end_tick(path)["arms"] == {}


def test_a_tick_books_the_unlanded_pass_to_its_own_arm_apart_from_stranded_wait(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import stranded_wait

    clock = _Clock()
    cpu = _ledger(clock)
    path = tmp_path / idle_tick_cpu.FILENAME

    def unlanded_pass(roster, now):
        clock.cpu += 0.300
        return False

    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset())
    monkeypatch.setattr(stranded_wait, "_roster", lambda served, registered: [])
    monkeypatch.setattr(stranded_wait, "_unlanded_pass", unlanded_pass)
    cpu.start_tick()
    clock.cpu += 0.020
    assert stranded_wait.on_idle_tick([], after_sweep=lambda: cpu.lap("stranded_wait")) is False
    cpu.lap("unlanded_ask")
    clock.wall += 300.0
    row = cpu.end_tick(path)
    assert row["arms"]["unlanded_ask"] == {"calls": 1, "cpu_ms": 300.0, "max_ms": 300.0}
    assert row["arms"]["stranded_wait"]["cpu_ms"] == 20.0


def test_a_failing_after_sweep_hook_does_not_stop_the_unlanded_pass(monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import stranded_wait

    seen = []
    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset())
    monkeypatch.setattr(stranded_wait, "_roster", lambda served, registered: [])
    monkeypatch.setattr(stranded_wait, "_unlanded_pass", lambda roster, now: seen.append(1) or True)

    def boom() -> None:
        raise RuntimeError("hook")

    assert stranded_wait.on_idle_tick([], after_sweep=boom) is True
    assert seen == [1]


def test_the_server_idle_tick_laps_every_arm() -> None:
    source = (Path(idle_tick_cpu.__file__).with_name("server.py")).read_text(encoding="utf-8")
    tick = source.split("    def _idle_tick(self)", 1)[1].split("\n    def ", 1)[0]
    for arm in ("roots", "fire_owners", "completion", "atlas_catchup", "land_resume", "staged_stall",
                "stranded_wait", "unlanded_ask", "held_asks", "pending_spool", "pending_oracle", "git_maintenance",
                "notifications", "demotion", "push_cadence", "telemetry"):
        assert f'lap("{arm}")' in tick, arm
    loop = source.split("    def _idle_watchdog_loop(self)", 1)[1].split("\n    def ", 1)[0]
    assert "cpu.start_tick()" in loop and "cpu.end_tick(cpu_path)" in loop
