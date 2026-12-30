"""After discovery settles, the completion and ceremony-notice legs open and list nothing; a change is acted on next tick."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core import session_ceremonies
from coordinator_core.ops.workflow_fire import completion, fire
from coordinator_core.warm import idle_watch

_AUDIT = {"on": False, "opens": [], "lists": []}


def _audit(event, args):
    if not _AUDIT["on"]:
        return
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        _AUDIT["opens"].append(os.fsdecode(args[0]))
    elif event in ("os.listdir", "os.scandir") and args and isinstance(args[0], (str, bytes, os.PathLike)):
        _AUDIT["lists"].append(os.fsdecode(args[0]))


sys.addaudithook(_audit)


class _Counted:
    def __enter__(self):
        _AUDIT["opens"], _AUDIT["lists"], _AUDIT["on"] = [], [], True
        return _AUDIT

    def __exit__(self, *exc):
        _AUDIT["on"] = False


def _age(*paths: Path) -> None:
    aged = time.time() - 600
    for path in paths:
        os.utime(path, (aged, aged))


@pytest.fixture
def registry(tmp_path, monkeypatch):
    registry = tmp_path / "workflow-fires"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    monkeypatch.setattr(completion, "_scans", {})
    monkeypatch.setattr(completion, "_scan_stamps", {})
    monkeypatch.setattr(completion, "_active", {})
    monkeypatch.setattr(completion, "_repo_cursor", 0)
    monkeypatch.setattr(completion, "_next_tick", 0.0)
    idle_watch.GATE.reset_for_test()
    yield registry
    idle_watch.GATE.reset_for_test()


def _tick(repos, at: float) -> bool:
    completion._next_tick = 0.0
    return completion.on_idle_tick(repos, clock=lambda: at)


def _done(registry: Path, name: str) -> Path:
    path = registry / f"{name}.json"
    path.write_text(
        json.dumps({"fire_id": name, "state": "exited", "notify_to": "peer", "notified_at": "x"}), encoding="utf-8"
    )
    _age(path)
    return path


def test_a_settled_pass_over_unchanged_records_opens_and_lists_nothing(registry, tmp_path):
    repo = tmp_path / "repo"
    for i in range(5):
        _done(registry, f"r{i}")
    _age(registry)
    assert _tick([repo], 100) is False
    with _Counted() as seen:
        assert _tick([repo], 101) is False
        assert _tick([repo], 102) is False
    in_registry = [p for p in seen["opens"] + seen["lists"] if str(registry) in p]
    assert in_registry == []


def test_a_record_rewritten_in_place_is_read_again_at_the_next_tick(registry, tmp_path):
    repo = tmp_path / "repo"
    path = _done(registry, "r0")
    _age(registry)
    _tick([repo], 100)
    assert not completion._active
    path.write_text(
        json.dumps({"fire_id": "r0", "state": "exited", "notify_to": "peer", "pad": "x" * 40}), encoding="utf-8"
    )
    _age(path)
    pending_after = {"seen": False}
    real = completion._pending

    def spy(record):
        pending_after["seen"] = True
        return real(record)

    completion._pending = spy
    try:
        _tick([repo], 101)
    finally:
        completion._pending = real
    assert pending_after["seen"]
    assert path in completion._active


def test_a_new_record_is_found_at_the_next_tick(registry, tmp_path):
    repo = tmp_path / "repo"
    _done(registry, "r0")
    _age(registry)
    _tick([repo], 100)
    new = registry / "new.json"
    new.write_text(json.dumps({"fire_id": "new", "state": "pending", "notify_to": "peer"}), encoding="utf-8")
    _tick([repo], 101)
    assert new in completion._active


def test_the_turn_goes_to_the_repo_whose_watch_changed_not_to_the_next_in_line(tmp_path, monkeypatch):
    regs = {}
    for name in ("a", "b", "c"):
        regs[name] = tmp_path / name / "workflow-fires"
        regs[name].mkdir(parents=True)
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: regs[Path(cwd).name])
    monkeypatch.setattr(completion, "_scans", {})
    monkeypatch.setattr(completion, "_scan_stamps", {})
    monkeypatch.setattr(completion, "_active", {})
    monkeypatch.setattr(completion, "_repo_cursor", 0)
    idle_watch.GATE.reset_for_test()
    repos = [tmp_path / "a", tmp_path / "b", tmp_path / "c"]
    for repo in repos:
        _age(regs[repo.name])
    for at in (100, 101, 102, 103):
        _tick(repos, at)
    new = regs["c"] / "new.json"
    new.write_text(json.dumps({"fire_id": "new", "state": "pending", "notify_to": "peer"}), encoding="utf-8")
    _tick(repos, 104)
    assert new in completion._active
    idle_watch.GATE.reset_for_test()


def test_a_recipient_that_resumes_is_found_again(registry, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    row = tmp_path / "row.json"
    row.write_text("{}", encoding="utf-8")
    _age(row)
    ended = {"value": True}
    monkeypatch.setattr(completion, "recipient_ended", lambda target: ended["value"])
    monkeypatch.setattr(completion, "_note_recipient_rows", lambda target: idle_watch.note_path(row))
    path = registry / "r.json"
    path.write_text(json.dumps({"fire_id": "r", "state": "exited", "notify_to": "peer"}), encoding="utf-8")
    _age(path, registry)
    _tick([repo], 100)
    assert path not in completion._active
    _tick([repo], 101)
    assert path not in completion._active
    ended["value"] = False
    row.write_text('{"resumed": true}', encoding="utf-8")
    _age(row)
    _tick([repo], 102)
    assert path in completion._active


def test_a_run_process_that_dies_is_acted_on_at_the_next_tick(registry, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    refreshed: list = []
    monkeypatch.setattr(completion, "refresh_and_notify", lambda path: refreshed.append(path) or fire._read_record(path))
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        path = registry / "run.json"
        path.write_text(
            json.dumps(
                {"fire_id": "run", "state": "running", "pid": child.pid, "run_id": "run-1", "log_path": "l.log"}
            ),
            encoding="utf-8",
        )
        _age(path, registry)
        _tick([repo], 100)
        _tick([repo], 101)
        assert path not in completion._active and refreshed == []
        child.kill()
        child.wait()
        _tick([repo], 102)
        assert refreshed == [path]
    finally:
        child.kill()
        child.wait()


def test_a_discovery_pass_stopped_at_the_read_budget_runs_again_until_finished(registry, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    monkeypatch.setattr(completion, "DISCOVERY_BATCH", 2)
    for i in range(5):
        _done(registry, f"r{i}")
    _age(registry)
    for at in range(100, 110):
        _tick([repo], at)
    assert not completion._scans
    assert len(completion._scan_stamps) == 5
    with _Counted() as seen:
        _tick([repo], 120)
    assert [p for p in seen["opens"] + seen["lists"] if str(registry) in p] == []


@pytest.fixture
def notices(tmp_path, monkeypatch):
    from coordinator_core.ops import session_ceremonies as ops

    runs = tmp_path / "runs"
    pending = runs / "pending-notifications"
    pending.mkdir(parents=True)
    monkeypatch.setattr(ops, "_runs", lambda: runs)
    monkeypatch.setattr(session_ceremonies, "_pending_scan", None)
    monkeypatch.setattr(session_ceremonies, "_pending_active", {})
    monkeypatch.setattr(session_ceremonies, "_pending_seen", {})
    idle_watch.GATE.reset_for_test()
    yield runs, pending
    idle_watch.GATE.reset_for_test()


def test_ended_terminal_notices_settle_and_a_settled_tick_reads_nothing(notices, tmp_path, monkeypatch):
    runs, pending = notices
    row = tmp_path / "row.json"
    row.write_text("{}", encoding="utf-8")
    _age(row)
    monkeypatch.setattr(completion, "_note_recipient_rows", lambda target: idle_watch.note_path(row))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: True)
    for i in range(3):
        run_dir = runs / f"run-{i}"
        run_dir.mkdir()
        (run_dir / "result.json").write_text("{}", encoding="utf-8")
        _age(run_dir / "result.json", run_dir)
        marker = pending / f"run-{i}.json"
        marker.write_text(json.dumps({"run_dir": str(run_dir), "target": "peer"}), encoding="utf-8")
        _age(marker)
    _age(pending)
    for _ in range(3):
        assert session_ceremonies.retry_pending_notifications() is False
    with _Counted() as seen:
        assert session_ceremonies.retry_pending_notifications() is False
    assert [p for p in seen["opens"] + seen["lists"] if str(runs) in p] == []


def test_a_new_marker_is_found_and_a_failed_delivery_keeps_retrying(notices, tmp_path, monkeypatch):
    runs, pending = notices
    _age(pending)
    attempts = []
    monkeypatch.setattr(session_ceremonies, "_notify", lambda run_dir, target, marker: attempts.append(marker))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    assert session_ceremonies.retry_pending_notifications() is False
    assert session_ceremonies.retry_pending_notifications() is False
    marker = pending / "run-9.json"
    marker.write_text(json.dumps({"run_dir": str(runs / "run-9"), "target": "peer"}), encoding="utf-8")
    assert session_ceremonies.retry_pending_notifications() is True
    assert session_ceremonies.retry_pending_notifications() is True
    assert attempts == [marker]  # the second tick is inside the failed delivery's backoff
    later = time.time() + session_ceremonies._PENDING_RETRY_BASE_S + 1
    monkeypatch.setattr(time, "time", lambda: later)
    assert session_ceremonies.retry_pending_notifications() is True
    assert attempts == [marker, marker]


def test_a_delivery_that_keeps_failing_is_read_again_only_when_its_backoff_falls_due(notices, tmp_path, monkeypatch):
    runs, pending = notices
    row = tmp_path / "row.json"
    row.write_text("{}", encoding="utf-8")
    _age(row)
    monkeypatch.setattr(completion, "_note_recipient_rows", lambda target: idle_watch.note_path(row))
    monkeypatch.setattr(completion, "recipient_ended", lambda target: False)
    run_dir = runs / "run-1"
    run_dir.mkdir()
    (run_dir / "result.json").write_text("{}", encoding="utf-8")
    marker = pending / "run-1.json"
    marker.write_text(json.dumps({"run_dir": str(run_dir), "target": "peer"}), encoding="utf-8")
    _age(run_dir / "result.json", run_dir, marker, pending)
    attempts = []
    monkeypatch.setattr(session_ceremonies, "_notify", lambda run_dir, target, marker: attempts.append(marker))
    clock = {"now": time.time()}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    for _ in range(3):
        session_ceremonies.retry_pending_notifications()
        clock["now"] += 1.0
    assert attempts == [marker]
    with _Counted() as seen:
        assert session_ceremonies.retry_pending_notifications() is True
    assert [p for p in seen["opens"] + seen["lists"] if str(runs) in p] == []
    clock["now"] += session_ceremonies._PENDING_RETRY_BASE_S
    assert session_ceremonies.retry_pending_notifications() is True
    assert attempts == [marker, marker]
