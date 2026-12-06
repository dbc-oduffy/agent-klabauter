"""Tests for coordinator_core.warm.boot_death."""

from __future__ import annotations

import json

from coordinator_core.warm import boot_death as bd


def _death(path, n=1, **kw):
    for i in range(n):
        assert bd.record_boot_death(path, stage="import", reason="boom", exit_code=1, pid=100 + i, **kw)


def test_paths_under_svc(tmp_path):
    assert bd.boot_death_path(tmp_path) == tmp_path / "server-boot-death.jsonl"
    assert bd.boot_stderr_path(tmp_path).parent == tmp_path


def test_record_and_latest(tmp_path):
    p = bd.boot_death_path(tmp_path / "nested")
    assert bd.latest(p) is None
    _death(p)
    row = bd.latest(p)
    assert row["stage"] == "import" and row["reason"] == "boom"
    assert row["exit_code"] == 1 and row["pid"] == 100


def test_record_never_raises(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    assert bd.record_boot_death(blocker / "sub" / "r.jsonl", stage="s", reason="r", exit_code=None, pid=None) is False
    assert bd.latest(blocker / "sub" / "r.jsonl") is None


def test_streak_and_served_clear(tmp_path):
    p = bd.boot_death_path(tmp_path)
    _death(p, 3)
    assert bd.consecutive_deaths(p) == 3
    assert bd.record_served(p)
    assert bd.consecutive_deaths(p) == 0
    assert bd.latest(p) is None
    assert bd.respawn_wait_secs(p, 0.0) == 0.0
    _death(p)
    assert bd.consecutive_deaths(p) == 1


def test_row_cap(tmp_path):
    p = bd.boot_death_path(tmp_path)
    _death(p, bd.MAX_ROWS + 7)
    lines = p.read_text().splitlines()
    assert len(lines) == bd.MAX_ROWS
    assert json.loads(lines[-1])["pid"] == 100 + bd.MAX_ROWS + 6


def test_backoff_doubles_then_caps(tmp_path):
    p = bd.boot_death_path(tmp_path)
    waits = []
    for _ in range(6):
        _death(p)
        ts = bd.latest(p)["ts"]
        waits.append(bd.respawn_wait_secs(p, ts))
    assert waits[:4] == [5.0, 10.0, 20.0, 40.0]
    assert waits[4:] == [60.0, 60.0]


def test_backoff_expires_with_time(tmp_path):
    p = bd.boot_death_path(tmp_path)
    _death(p)
    ts = bd.latest(p)["ts"]
    assert bd.respawn_wait_secs(p, ts + 2.0) == 3.0
    assert bd.respawn_wait_secs(p, ts + 5.0) == 0.0
    assert bd.respawn_wait_secs(p, ts + 500.0) == 0.0


def test_corrupt_rows_ignored(tmp_path):
    p = bd.boot_death_path(tmp_path)
    p.write_text("not json\n[1]\n{\"kind\":\"other\"}\n", encoding="utf-8")
    assert bd.consecutive_deaths(p) == 0
    _death(p)
    assert bd.consecutive_deaths(p) == 1


def test_cap_is_not_hang_restart_cap():
    from coordinator_core.warm import hang_restart

    assert bd.RESPAWN_BACKOFF_CAP_SECS < hang_restart.RESTART_BACKOFF_CAP_SECS


def test_trim_lands_through_the_atomic_writer(tmp_path, monkeypatch):
    from coordinator_core import atomic_replace

    calls = []
    real = atomic_replace.atomic_write_bytes

    def spy(target, data, **kw):
        calls.append(target)
        return real(target, data, **kw)

    monkeypatch.setattr(atomic_replace, "atomic_write_bytes", spy)
    p = bd.boot_death_path(tmp_path)
    _death(p, bd.MAX_ROWS)
    assert calls == []
    _death(p)
    assert calls == [p], "trim bypassed atomic_write_bytes"
    assert len(p.read_text().splitlines()) == bd.MAX_ROWS
    assert [f.name for f in tmp_path.iterdir()] == [p.name]
