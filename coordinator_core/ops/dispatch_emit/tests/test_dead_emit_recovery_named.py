"""A dead post-mint emit's refusal names the exact recovery, and lands in `state/housekeeping-failures.log`."""

from __future__ import annotations

import json

import pytest

from coordinator_core.group_em import session_registry
from coordinator_core.ops.ceremony.detached_spawn import housekeeping_failures_log_path
from coordinator_core.ops.dispatch_emit import emit_failure, emit_status, halted_run, minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

RUN = "warp-x-9929be-20261208T131836-5161eb"
SIZING = "state/sizings/2026-12/x-9929be.yaml"
DEAD_PID = 434343


@pytest.fixture(autouse=True)
def _dead_pid(monkeypatch):
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: False)


def _repo(tmp_path):
    (tmp_path / ".git").mkdir(exist_ok=True)
    record_dir(tmp_path, RUN).mkdir(parents=True, exist_ok=True)
    return tmp_path


def _dead_record(root):
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": DEAD_PID, "tid": 1, "run_id": RUN, "token": "t"}), encoding="utf-8")
    return path


def _log_lines(root):
    log = housekeeping_failures_log_path(str(root))
    return log.read_text(encoding="utf-8").splitlines() if log.is_file() else []


def test_recovery_text_names_status_abandon_resume_paused_and_the_refire():
    text = minted_run.dead_emit_recovery(RUN)
    assert f'dispatch.emit_status {{"run_id":"{RUN}"}}' in text
    assert f'dispatch.minted_run {{"run_id":"{RUN}","action":"abandon"}}' in text
    assert "resume_paused" in text and "re-submit the sizing refire" in text


def test_dead_emit_refusal_names_the_pid_and_ends_with_the_recovery():
    text = minted_run.dead_emit_refusal(RUN, DEAD_PID)
    assert f"pid {DEAD_PID}" in text and text.endswith(minted_run.dead_emit_recovery(RUN))


def test_dead_holder_start_replies_the_recovery_and_logs_one_housekeeping_line(tmp_path):
    root = _repo(tmp_path)
    _dead_record(root)
    out = minted_run.start_args(root, RUN, wait=True, mint=False)
    assert out["ok"] is False and out["refusal"].startswith("emit-failed:")
    assert minted_run.dead_emit_recovery(RUN) in out["refusal"] and "script-missing" not in out["refusal"]
    lines = _log_lines(root)
    assert len(lines) == 1 and "CHILD FAILED" in lines[0] and RUN in lines[0] and "resume_paused" in lines[0]
    again = minted_run.start_args(root, RUN, wait=True, mint=False)
    assert again["refusal"] == out["refusal"] and len(_log_lines(root)) == 1


def test_emit_status_reports_the_same_recovery_and_the_recorded_refusal(tmp_path):
    root = _repo(tmp_path)
    minted_run._record_dead_emit(root, RUN, {"pid": DEAD_PID})
    out = emit_status._handler({"run_id": RUN}, root)
    assert out["state"] == "dead-with-refusal" and out["refusal"] == emit_failure.read(root, RUN)
    assert out["recovery"] == minted_run.dead_emit_recovery(RUN)


def test_a_script_on_disk_or_a_halt_marker_logs_nothing(tmp_path):
    root = _repo(tmp_path)
    script = root / RUN_DIR_ROOT / f"{RUN}{minted_run.RUN_SCRIPT_SUFFIX}"
    script.parent.mkdir(parents=True)
    script.write_text("// script\n", encoding="utf-8")
    minted_run._record_dead_emit(root, RUN, {"pid": DEAD_PID})
    assert _log_lines(root) == [] and emit_failure.read(root, RUN) is None
    script.unlink()
    halted_run.write_halt_marker(record_dir(root, RUN), halted="abandoned", sizing_rel=SIZING, reason="PM abandoned it")
    minted_run._record_dead_emit(root, RUN, {"pid": DEAD_PID})
    assert _log_lines(root) == []


def test_a_pre_mint_refusal_keeps_its_destination_and_writes_no_housekeeping_line(tmp_path):
    root = _repo(tmp_path)
    assert emit_failure.record(root, RUN, sizing_rel=SIZING, refusal="ValueError: plan state broke", session_id=None)
    assert _log_lines(root) == []
    assert (root / emit_failure.REFUSAL_LOG_REL).is_file()


def test_an_unwritable_housekeeping_log_never_fails_the_record(tmp_path, monkeypatch):
    root = _repo(tmp_path)

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("coordinator_core.ops.ceremony.detached_spawn.record_child_failure", broken)
    minted_run._record_dead_emit(root, RUN, {"pid": DEAD_PID})
    assert "pid 434343" in emit_failure.read(root, RUN)
