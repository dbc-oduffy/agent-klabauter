"""`fail_open_friction.drain` records each new door fail-open line once, with its class, into the
degrade sink and the repo's engine-friction log, and never raises."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.warm import fail_open_friction as fof
from coordinator_core.warm import swap_window_report as swr

pytestmark = pytest.mark.complete


def _line(epoch: float, klass: str | None, cause: str = "no response", session: str = "s1", op: str = "ping") -> str:
    stamp = datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cls = f" class={klass}" if klass else ""
    return (
        f"ts={stamp} session={session} kind=timeout deadline_ms=8000 elapsed_ms=8001 op={op} "
        f"door_pid=1 leg=read leg_ms=8000{cls} cause={cause} stall_dir=unknown\n"
    )


def _append(home: Path, *lines: str) -> None:
    log = swr.log_path(home)
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as fh:
        fh.write("".join(lines))


@pytest.fixture
def degrade_rows(monkeypatch):
    rows: list[dict] = []

    def fake(**kwargs):
        rows.append(kwargs)

    from coordinator_core.warm import telemetry

    monkeypatch.setattr(telemetry, "record_degrade", fake)
    return rows


def _friction(repo: Path) -> list[dict]:
    log = repo / fof.FRICTION_LOG_REL
    if not log.exists():
        return []
    return [json.loads(raw) for raw in log.read_text(encoding="utf-8").splitlines()]


def test_each_new_line_is_recorded_once_with_its_class(tmp_path, degrade_rows):
    home, repo = tmp_path / "home", tmp_path / "repo"
    now = time.time()
    _append(home, _line(now, "recoverable"), _line(now, "irreversible", "cold guard gave no verdict"))
    first = fof.drain(home, repo)
    assert (first.status, first.recorded, first.irreversible) == ("drained", 2, 1)
    rows = _friction(repo)
    assert [r["class"] for r in rows] == ["recoverable", "irreversible"]
    assert all(r["kind"] == "engine-friction" for r in rows)
    assert rows[0]["session_id"] == "s1" and rows[0]["op"] == "ping"
    assert len(degrade_rows) == 2
    assert degrade_rows[1]["cause"].startswith(f"{fof.DEGRADE_CAUSE_PREFIX} class=irreversible")
    assert degrade_rows[1]["session_id"] == "s1" and degrade_rows[1]["op"] == "ping"

    again = fof.drain(home, repo)
    assert again.recorded == 0
    assert len(_friction(repo)) == 2

    _append(home, _line(now + 1, None, "third"))
    third = fof.drain(home, repo)
    assert third.recorded == 1
    assert _friction(repo)[-1]["class"] == "recoverable"


def test_a_partial_trailing_line_waits_for_its_newline(tmp_path, degrade_rows):
    home, repo = tmp_path / "home", tmp_path / "repo"
    now = time.time()
    complete = _line(now, "recoverable")
    partial = _line(now + 1, "recoverable", "late")
    _append(home, complete, partial[:-10])
    assert fof.drain(home, repo).recorded == 1
    _append(home, partial[-10:])
    assert fof.drain(home, repo).recorded == 1
    assert len(_friction(repo)) == 2


def test_a_first_drain_skips_lines_older_than_the_age_floor(tmp_path, degrade_rows):
    home, repo = tmp_path / "home", tmp_path / "repo"
    now = time.time()
    _append(home, _line(now - fof.FIRST_DRAIN_MAX_AGE_SECS - 600, "recoverable"), _line(now, "recoverable"))
    assert fof.drain(home, repo, now=now).recorded == 1
    assert (home / "state" / fof.CURSOR_NAME).is_file()


def test_a_truncated_log_restarts_the_cursor(tmp_path, degrade_rows):
    home, repo = tmp_path / "home", tmp_path / "repo"
    now = time.time()
    _append(home, _line(now, "recoverable"), _line(now, "recoverable"))
    fof.drain(home, repo)
    swr.log_path(home).write_text(_line(now + 2, "irreversible"), encoding="utf-8")
    result = fof.drain(home, repo)
    assert (result.recorded, result.irreversible) == (1, 1)


def test_the_mirror_is_skipped_for_a_publish_clone_and_for_no_repo(tmp_path, degrade_rows):
    home = tmp_path / "home"
    _append(home, _line(time.time(), "recoverable"))
    assert fof.drain(home, tmp_path / "engine", engine_root=tmp_path / "engine").recorded == 1
    assert not (tmp_path / "engine" / ".coordinator-local").exists()
    assert len(degrade_rows) == 1


def test_a_failing_degrade_sink_does_not_block_the_friction_mirror(tmp_path, monkeypatch):
    from coordinator_core.warm import telemetry

    def boom(**_kwargs):
        raise OSError("disk")

    monkeypatch.setattr(telemetry, "record_degrade", boom)
    home, repo = tmp_path / "home", tmp_path / "repo"
    _append(home, _line(time.time(), "irreversible"))
    assert fof.drain(home, repo).recorded == 1
    assert len(_friction(repo)) == 1


def test_missing_inputs_are_typed_results_and_never_raise(tmp_path, monkeypatch):
    assert fof.drain(None, tmp_path).status == "no_settings_home"
    assert fof.drain(tmp_path / "absent", tmp_path).status == "no_log"
    _append(tmp_path / "home", _line(time.time(), "recoverable"))

    def boom(*_args, **_kwargs):
        raise RuntimeError("read failed")

    monkeypatch.setattr(swr, "read_new_lines", boom)
    assert fof.drain(tmp_path / "home", tmp_path / "repo").status == "error"


def test_the_handover_drain_records_new_lines_once_and_never_raises(tmp_path, degrade_rows, monkeypatch):
    from coordinator_core.warm import handover

    home, repo = tmp_path / "home", tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    _append(home, _line(time.time(), "irreversible"))
    monkeypatch.setattr(swr, "resolve_settings_home", lambda: home)
    monkeypatch.chdir(repo)
    handover._drain_fail_open_friction(tmp_path / "engine")
    handover._drain_fail_open_friction(tmp_path / "engine")
    assert [r["class"] for r in _friction(repo)] == ["irreversible"]

    def boom(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(fof, "drain", boom)
    handover._drain_fail_open_friction(tmp_path / "engine")


def test_find_repo_root_walks_up_to_the_git_entry(tmp_path):
    (tmp_path / ".git").mkdir()
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    assert fof.find_repo_root(nested) == tmp_path
