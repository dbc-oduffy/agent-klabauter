"""Terminal receipt writer and exact-worker dead reader."""
import json
import os
import subprocess
import sys

import psutil
import pytest

from coordinator_core.session import host_session_registry as registry

SID = "00000000-0000-4000-8000-0000000000e1"


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    return tmp_path / "receipts", tmp_path / "hosts"


def _dead_pid_birth():
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    birth = psutil.Process(proc.pid).create_time()
    proc.wait()
    return proc.pid, birth


def _live():
    return os.getpid(), psutil.Process(os.getpid()).create_time()


def _record(dirs, pid, birth, exit_code=0):
    return registry.record_terminal_receipt(SID, pid=pid, start_epoch=birth, exit_code=exit_code, directory=dirs[0])


def _dead(dirs, sid=SID):
    return registry.terminal_receipt_dead(sid, dirs[0], host_directory=dirs[1])


def test_dead_pid_with_exit_and_no_host_row_is_dead(dirs):
    pid, birth = _dead_pid_birth()
    assert _record(dirs, pid, birth) is True
    assert _dead(dirs) is True


def test_live_pid_is_held(dirs):
    pid, birth = _live()
    _record(dirs, pid, birth)
    assert _dead(dirs) is False


def test_reused_pid_with_other_birth_reads_dead_only_because_recorded_birth_is_gone(dirs):
    pid, birth = _live()
    _record(dirs, pid, birth - 1000)
    assert _dead(dirs) is True
    _record(dirs, pid, birth)
    assert _dead(dirs) is False


def test_live_unended_host_row_holds(dirs):
    pid, birth = _dead_pid_birth()
    _record(dirs, pid, birth)
    lpid, lbirth = _live()
    dirs[1].mkdir(parents=True)
    row = {"schema_version": 1, "provider": "codex", "session_id": SID, "pid": lpid, "start_epoch": lbirth}
    (dirs[1] / f"{SID}.json").write_text(json.dumps(row), encoding="utf-8")
    assert _dead(dirs) is False
    row["ended_at"] = 1.0
    (dirs[1] / f"{SID}.json").write_text(json.dumps(row), encoding="utf-8")
    assert _dead(dirs) is True


def test_invalid_values_write_nothing(dirs):
    pid, birth = _dead_pid_birth()
    assert registry.record_terminal_receipt(SID, pid=pid, start_epoch=None, exit_code=0, directory=dirs[0]) is False
    assert registry.record_terminal_receipt(SID, pid=pid, start_epoch=birth, exit_code=None, directory=dirs[0]) is False
    assert registry.record_terminal_receipt(SID, pid=pid, start_epoch=birth, exit_code=True, directory=dirs[0]) is False
    assert registry.record_terminal_receipt(SID, pid=0, start_epoch=birth, exit_code=0, directory=dirs[0]) is False
    assert not dirs[0].exists() or not list(dirs[0].iterdir())


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("exit_code"),
    lambda r: r.pop("start_epoch"),
    lambda r: r.update(session_id="00000000-0000-4000-8000-0000000000e2"),
    lambda r: r.update(exit_code="0"),
])
def test_unproven_receipts_are_held(dirs, mutate):
    pid, birth = _dead_pid_birth()
    _record(dirs, pid, birth)
    path = dirs[0] / f"{SID}.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    mutate(row)
    path.write_text(json.dumps(row), encoding="utf-8")
    assert _dead(dirs) is False


def test_missing_and_malformed_receipt_are_held(dirs):
    assert _dead(dirs) is False
    dirs[0].mkdir(parents=True)
    (dirs[0] / f"{SID}.json").write_text("{not json", encoding="utf-8")
    assert _dead(dirs) is False


def test_receipt_dir_is_not_a_provider_search_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    assert registry.terminal_receipt_dir() not in registry._search_dirs()
    assert "codex-terminal" not in registry.PROVIDERS
    assert registry.terminal_receipt_dir() == tmp_path / "home" / "host-sessions" / "codex-terminal"
