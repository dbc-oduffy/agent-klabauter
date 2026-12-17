"""A restricted caller reads a live headless owner as doubt, never dead; a live read retracts a stored dead-owner settle."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from coordinator_core.ask_spool import record as pid_record
from coordinator_core.ops.workflow_fire import fire, headless, notify
from coordinator_core.warm import owner_liveness

FID = "f1"
TERMINAL_FIELDS = ("exit_code", "outcome", "outcome_basis", "stderr_tail", "owner_death_cause", "exit_code_unrecoverable")


@pytest.fixture(autouse=True)
def _world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: tmp_path / "fires")
    monkeypatch.setattr(owner_liveness, "_live_descendant", lambda pid: False)


def _platform(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setattr(notify, "sys", SimpleNamespace(platform=name))


def _evidence(monkeypatch: pytest.MonkeyPatch, state, reason: str) -> None:
    monkeypatch.setattr(pid_record, "win_pid_evidence", lambda pid: (state, reason))


def _birth_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fire, "_pid_birth", lambda pid: None)


def _raise(exc: Exception):
    def probe(pid):
        raise exc
    return probe


def _headless_fire(tmp_path: Path, **extra) -> Path:
    log = tmp_path / "fires" / "logs" / f"{FID}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("worker log line\n", encoding="utf-8")
    os.utime(log, (1_000_000.0, 1_000_000.0))
    path = tmp_path / "fires" / f"{FID}.json"
    record = {"executor": "headless", "fire_id": FID, "state": "running", "pid": os.getpid(),
              "pid_birth": psutil.Process().create_time(), "log_path": str(log), "reserved_at": 1.0,
              "started_at": 1.0, **extra}
    headless._save_record(path, record)
    return path


def _dead_owner_settle(**extra) -> dict:
    return {"state": "exited", "exit_code": None, "outcome": "failed", "outcome_basis": notify.DEAD_OWNER_BASIS,
            "stderr_tail": "worker log line", "owner_death_cause": {"pid": 1, "text": "owner pid 1 gone"},
            "exit_code_unrecoverable": "no exit code", **extra}


def test_ac1_access_denied_unlisted_with_unreadable_birth_stays_running(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path)
    _platform(monkeypatch, "win32")
    _evidence(monkeypatch, False, "access-denied-unlisted")
    _birth_unreadable(monkeypatch)

    status = fire.fire_status(FID)

    assert status["state"] == "running"
    assert fire._read_record(path).get("outcome_basis") != notify.DEAD_OWNER_BASIS


def test_ac1_win32_access_denied_unlisted_with_psutil_blind_is_doubt(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path)
    _platform(monkeypatch, "win32")
    _evidence(monkeypatch, False, "access-denied-unlisted")
    monkeypatch.setattr(psutil, "Process", _raise(psutil.NoSuchProcess(1)))

    assert notify._headless_owner_verdict(fire._read_record(path)) == "doubt"
    assert fire.fire_status(FID)["state"] == "running"
    assert fire._read_record(path).get("outcome_basis") != notify.DEAD_OWNER_BASIS


def test_ac2_psutil_access_denied_reads_doubt_and_stays_running(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path)
    _platform(monkeypatch, "linux")
    _birth_unreadable(monkeypatch)
    monkeypatch.setattr(psutil, "Process", _raise(psutil.AccessDenied(1)))

    assert notify._headless_owner_verdict(fire._read_record(path)) == "doubt"
    assert fire.fire_status(FID)["state"] == "running"
    assert fire._read_record(path).get("outcome_basis") != notify.DEAD_OWNER_BASIS


def test_ac2_pid_present_with_unreadable_birth_stays_running(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path)
    _platform(monkeypatch, "linux")
    _birth_unreadable(monkeypatch)

    assert notify._headless_owner_verdict(fire._read_record(path)) == "doubt"
    assert fire.fire_status(FID)["state"] == "running"
    assert fire._read_record(path).get("outcome_basis") != notify.DEAD_OWNER_BASIS


@pytest.mark.parametrize("reason", ["invalid-pid", "exit-code"])
@pytest.mark.parametrize("psutil_sees_it", [False, True])
def test_ac3_positive_kernel_witness_still_settles_dead(tmp_path, monkeypatch, reason, psutil_sees_it) -> None:
    path = _headless_fire(tmp_path)
    _platform(monkeypatch, "win32")
    _evidence(monkeypatch, False, reason)
    _birth_unreadable(monkeypatch)
    if not psutil_sees_it:
        monkeypatch.setattr(psutil, "Process", _raise(psutil.NoSuchProcess(1)))

    status = fire.fire_status(FID)

    assert status["state"] == "exited" and status["outcome_basis"] == notify.DEAD_OWNER_BASIS
    assert fire._read_record(path)["outcome_basis"] == notify.DEAD_OWNER_BASIS


def test_ac3_kernel_witness_with_a_live_descendant_is_not_dead(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path)
    _platform(monkeypatch, "win32")
    _evidence(monkeypatch, False, "exit-code")
    monkeypatch.setattr(psutil, "Process", _raise(psutil.NoSuchProcess(1)))
    monkeypatch.setattr(owner_liveness, "_live_descendant", lambda pid: True)

    assert notify._headless_owner_verdict(fire._read_record(path)) == "live"


def test_ac3_readable_birth_mismatch_settles_dead(tmp_path, monkeypatch) -> None:
    _headless_fire(tmp_path, pid_birth=psutil.Process().create_time() - 100.0)
    _platform(monkeypatch, "linux")

    status = fire.fire_status(FID)

    assert status["state"] == "exited" and status["outcome_basis"] == notify.DEAD_OWNER_BASIS


def test_ac3_posix_missing_pid_settles_dead(tmp_path, monkeypatch) -> None:
    _headless_fire(tmp_path)
    _platform(monkeypatch, "linux")
    monkeypatch.setattr(psutil, "Process", _raise(psutil.NoSuchProcess(1)))

    assert fire.fire_status(FID)["outcome_basis"] == notify.DEAD_OWNER_BASIS


def test_a_fresh_heartbeat_upgrades_doubt_but_never_a_positive_witness(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path)
    _platform(monkeypatch, "win32")
    _birth_unreadable(monkeypatch)
    _evidence(monkeypatch, False, "access-denied-unlisted")
    assert notify._headless_owner_verdict(fire._read_record(path)) == "doubt"

    os.utime(tmp_path / "fires" / "logs" / f"{FID}.log")
    assert notify._headless_owner_verdict(fire._read_record(path)) == "live"

    _evidence(monkeypatch, False, "invalid-pid")
    assert notify._headless_owner_verdict(fire._read_record(path)) == "dead"


def test_ac4_live_owner_retracts_a_stored_dead_owner_settle(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path, **_dead_owner_settle(halt_notice_at="2026-12-16T00:00:00+00:00"))
    _platform(monkeypatch, "linux")

    status = fire.fire_status(FID)

    stored = fire._read_record(path)
    for view in (status, stored):
        assert view["state"] == "running"
        assert not any(field in view for field in TERMINAL_FIELDS)
        assert view["owner_death_retracted_at"]
        assert view["halt_notice_at"] == "2026-12-16T00:00:00+00:00"
    assert "terminal_checkpoint" not in stored


def test_live_owner_retracts_a_dead_owner_settle_whose_basis_was_overwritten(tmp_path, monkeypatch) -> None:
    _evidence(monkeypatch, True, "still-active")
    path = _headless_fire(tmp_path, **_dead_owner_settle(
        exit_code=None, outcome="unknown", outcome_basis="the child's log could not be read",
        owner_death_cause={"pid": os.getpid(), "text": "owner pid gone"}))

    status = fire.fire_status("f1", cwd=str(tmp_path))

    assert status["state"] == "running"
    assert status["owner_death_retracted_at"]
    assert "owner_death_cause" not in status


def test_ac4_doubt_leaves_a_stored_dead_owner_settle_untouched(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path, **_dead_owner_settle())
    _platform(monkeypatch, "linux")
    _birth_unreadable(monkeypatch)
    before = path.read_bytes()

    status = fire.fire_status(FID)

    assert status["state"] == "exited" and status["outcome_basis"] == notify.DEAD_OWNER_BASIS
    assert "owner_death_retracted_at" not in status
    assert path.read_bytes() == before


def _progress_after_death(tmp_path: Path, settled_at: float = 1_000_050.0, progress_at: float = 1_000_100.0) -> None:
    os.utime(tmp_path / "fires" / "logs" / f"{FID}.log", (progress_at, progress_at))
    journal = tmp_path / "fires" / "journal.jsonl"
    journal.write_text("{}\n", encoding="utf-8")
    os.utime(journal, (progress_at, progress_at))


def _settled_fire(tmp_path: Path, **extra) -> Path:
    path = _headless_fire(tmp_path, journal_path=str(tmp_path / "fires" / "journal.jsonl"),
                          **_dead_owner_settle(owner_death_settled_at=1_000_050.0, **extra))
    _progress_after_death(tmp_path)
    return path


def _reserve(path: Path, tmp_path: Path, refire: bool) -> dict:
    script = tmp_path / "scratch" / "ask-x.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("//", encoding="utf-8")
    fire._write_record(path, {**fire._read_record(path), "script_path": str(script), "sha256": "abc"})
    return fire.reserve_fire(script, str(tmp_path), "abc", expected="abc", refire=refire)[3]


def test_n1_lost_observation_then_progress_reads_unknown_and_offers_no_refire(tmp_path, monkeypatch) -> None:
    path = _settled_fire(tmp_path)
    _platform(monkeypatch, "linux")
    _birth_unreadable(monkeypatch)

    status = fire.fire_status(FID)

    stored = fire._read_record(path)
    for view in (status, stored):
        assert view["state"] == "running" and view["owner_state"] == "unknown"
        assert view["owner_unknown_reason"] and view["owner_unknown_at"]
        assert not any(field in view for field in TERMINAL_FIELDS)
    for refire in (False, True):
        reserved = _reserve(path, tmp_path, refire)
        assert reserved["already_fired"] is True and reserved["fire_id"] == FID
        assert "refire_hint" not in reserved


def test_n2_unknown_reconciles_back_to_live_once_the_birth_reads(tmp_path, monkeypatch) -> None:
    _settled_fire(tmp_path)
    _platform(monkeypatch, "linux")
    readable = fire._pid_birth
    _birth_unreadable(monkeypatch)
    assert fire.fire_status(FID)["owner_state"] == "unknown"

    monkeypatch.setattr(fire, "_pid_birth", readable)
    status = fire.fire_status(FID)

    assert status["state"] == "running"
    assert not any(field in status for field in ("owner_state", "owner_unknown_at", "owner_unknown_reason"))


def test_n2_unknown_reconciles_forward_to_dead_on_a_positive_witness(tmp_path, monkeypatch) -> None:
    _settled_fire(tmp_path)
    _platform(monkeypatch, "linux")
    _birth_unreadable(monkeypatch)
    assert fire.fire_status(FID)["owner_state"] == "unknown"

    monkeypatch.setattr(psutil, "Process", _raise(psutil.NoSuchProcess(1)))
    status = fire.fire_status(FID)

    assert status["state"] == "exited" and status["outcome_basis"] == notify.DEAD_OWNER_BASIS
    assert not any(field in status for field in ("owner_state", "owner_unknown_at", "owner_unknown_reason"))


def test_n2_genuine_owner_death_with_later_progress_stays_dead(tmp_path, monkeypatch) -> None:
    path = _settled_fire(tmp_path)
    _platform(monkeypatch, "win32")
    _evidence(monkeypatch, False, "invalid-pid")
    _birth_unreadable(monkeypatch)
    monkeypatch.setattr(psutil, "Process", _raise(psutil.NoSuchProcess(1)))
    before = path.read_bytes()

    status = fire.fire_status(FID)

    assert status["state"] == "exited" and "owner_state" not in status
    assert path.read_bytes() == before
    assert _reserve(path, tmp_path, True).get("already_fired") is not True


def test_n2_pid_reuse_with_later_progress_stays_dead(tmp_path, monkeypatch) -> None:
    path = _settled_fire(tmp_path, pid_birth=psutil.Process().create_time() - 100.0)
    _platform(monkeypatch, "linux")
    before = path.read_bytes()

    status = fire.fire_status(FID)

    assert status["state"] == "exited" and "owner_state" not in status
    assert path.read_bytes() == before


def test_n2_doubt_without_progress_after_the_settle_stays_dead(tmp_path, monkeypatch) -> None:
    path = _headless_fire(tmp_path, **_dead_owner_settle(owner_death_settled_at=2_000_000.0))
    _platform(monkeypatch, "linux")
    _birth_unreadable(monkeypatch)

    status = fire.fire_status(FID)

    assert status["state"] == "exited" and "owner_state" not in status


class _Kernel:
    def __init__(self, handle: int, code: int | None) -> None:
        self.handle, self.code = handle, code

    def OpenProcess(self, *_args):
        return self.handle

    def GetExitCodeProcess(self, _handle, out) -> int:
        if self.code is None:
            return 0
        out.value = self.code
        return 1

    def CloseHandle(self, _handle) -> None:
        return None


@pytest.mark.parametrize("handle,code,error,listed,expected", [
    (0, None, 87, None, (False, "invalid-pid")),
    (0, None, 5, False, (False, "access-denied-unlisted")),
    (0, None, 5, True, (None, "access-denied")),
    (0, None, 5, None, (None, "access-denied")),
    (0, None, 2, None, (None, "unreadable")),
    (1, 259, 0, None, (True, "still-active")),
    (1, 0, 0, None, (False, "exit-code")),
    (1, None, 0, None, (None, "unreadable")),
])
def test_ac5_win_pid_state_is_the_evidence_state_for_every_reason(monkeypatch, handle, code, error, listed, expected) -> None:
    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **k: _Kernel(handle, code), raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: error, raising=False)
    monkeypatch.setattr(ctypes, "byref", lambda value: value)
    monkeypatch.setattr(pid_record, "_win_pid_listed", lambda pid: listed)

    assert pid_record.win_pid_evidence(4242) == expected
    assert pid_record.win_pid_state(4242) is expected[0]


def test_ac5_win_pid_state_is_none_when_the_kernel_cannot_be_asked(monkeypatch) -> None:
    monkeypatch.setattr(ctypes, "WinDLL", _raise(OSError("no kernel")), raising=False)

    assert pid_record.win_pid_evidence(4242) == (None, "unreadable")
    assert pid_record.win_pid_state(4242) is None
