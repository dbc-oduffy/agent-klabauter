"""A recorded emit failure answers the deferred start as `emit-failed: <text>`, never `script-missing`."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import emit_failure, minted_run

RUN = "ask-20261208T131836-5161eb"
SIZING = "state/sizings/2026-12/x.yaml"


def _repo(tmp_path, script=False):
    (tmp_path / ".git").mkdir(exist_ok=True)
    (tmp_path / "state" / "warp" / RUN).mkdir(parents=True)
    if script:
        scr = tmp_path / "scratch" / "warp" / f"{RUN}.workflow.mjs"
        scr.parent.mkdir(parents=True)
        scr.write_text("// script\n", encoding="utf-8")


def test_recorded_failure_replies_emit_failed_for_both_wait_modes(tmp_path):
    _repo(tmp_path)
    assert emit_failure.record(tmp_path, RUN, sizing_rel=SIZING, refusal="ValueError: plan state broke", session_id="s1")
    for wait in (True, False):
        out = minted_run.start_args(tmp_path, RUN, wait=wait, mint=False)
        assert out["ok"] is False
        assert out["refusal"].startswith("emit-failed:")
        assert "ValueError: plan state broke" in out["refusal"]
        assert "script-missing" not in out["refusal"]


def test_handler_start_surfaces_the_recorded_failure(tmp_path):
    _repo(tmp_path)
    emit_failure.record(tmp_path, RUN, sizing_rel=SIZING, refusal="boom", session_id=None)
    out = minted_run._handler({"run_id": RUN, "action": "start"}, tmp_path)
    assert out["ok"] is False and out["refusal"] == "emit-failed: boom"


def test_record_appends_one_log_line_naming_the_run(tmp_path):
    _repo(tmp_path)
    emit_failure.record(tmp_path, RUN, sizing_rel=SIZING, refusal="boom", session_id="s9")
    lines = (tmp_path / emit_failure.REFUSAL_LOG_REL).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["run_id"] == RUN and row["refusal"] == "boom" and row["session_id"] == "s9"
    assert row["source"] == "dispatch.emit" and row["ts"]


def test_no_recorded_failure_still_refuses_script_missing(tmp_path, monkeypatch):
    _repo(tmp_path)
    monkeypatch.setattr(minted_run, "_wait_for_script", lambda script: False)
    out = minted_run.start_args(tmp_path, RUN, wait=True, mint=False)
    assert out["ok"] is False and out["refusal"].startswith("script-missing:")
    assert emit_failure.read(tmp_path, RUN) is None


def test_present_script_starts_despite_a_stale_failure_marker(tmp_path):
    _repo(tmp_path, script=True)
    emit_failure.record(tmp_path, RUN, sizing_rel=SIZING, refusal="old", session_id=None)
    out = minted_run.start_args(tmp_path, RUN, wait=False, mint=False)
    assert out["ok"] is True


def test_log_trims_past_the_cap_keeping_whole_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(emit_failure, "REFUSAL_LOG_CAP_BYTES", 400)
    log = tmp_path / emit_failure.REFUSAL_LOG_REL
    log.parent.mkdir(parents=True)
    log.write_bytes(b'{"refusal": "old"}\n' * 40)
    emit_failure.append_refusal_log(tmp_path, {"refusal": "new"})
    text = log.read_text(encoding="utf-8")
    assert len(text) < 400 and all(json.loads(x) for x in text.splitlines())
    assert text.splitlines()[-1] == json.dumps({"refusal": "new"})


def test_dead_emit_record_keeps_an_existing_non_run_failed_halt_marker(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    _repo(tmp_path)
    halted_run.write_halt_marker(record_dir(tmp_path, RUN), halted="abandoned", sizing_rel=SIZING, reason="PM abandoned it")
    minted_run._record_dead_emit(tmp_path, RUN, {"pid": 1})
    marker = halted_run._read(record_dir(tmp_path, RUN))
    assert marker["halted"] == "abandoned"
    assert emit_failure.read(tmp_path, RUN) is None


def test_dead_emit_record_on_a_run_with_no_marker_still_records_the_failure(tmp_path):
    _repo(tmp_path)
    minted_run._record_dead_emit(tmp_path, RUN, {"pid": 1})
    recorded = emit_failure.read(tmp_path, RUN)
    assert "pid 1" in recorded and recorded.endswith(minted_run.dead_emit_recovery(RUN))
    assert "resume_paused" in recorded and "dispatch.emit_status" in recorded
