"""A failed emit of an announced or minted run is recorded, so `dispatch.minted_run start` names it instead of `script-missing`."""

from __future__ import annotations

import subprocess
import json

import pytest

from coordinator_core.ops.dispatch_emit import emit_failure, minted_run, op

SIZING = "state/sizings/2026-12/x-9929be.yaml"
PREMINT = "warp-x-9929be-20261208T131836-5161eb"
MINTED = "warp-x-9929be-20261208T131924-a6e95c"


def _root(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _params(root, **extra):
    return {"ask": True, "sizing_path": SIZING, "target_root": str(root), "session_id": "s-1", **extra}


def _start(root, run_id):
    return minted_run.start_args(root, run_id, wait=False, mint=False)


def _log_lines(root):
    log = root / emit_failure.REFUSAL_LOG_REL
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


def test_premint_body_raise_is_recorded_and_start_names_it(tmp_path, monkeypatch):
    root = _root(tmp_path)

    def body(*_a, **_k):
        raise ValueError("plan state broke")

    monkeypatch.setattr(op, "_dispatch_emit_body", body)
    with pytest.raises(ValueError, match="plan state broke"):
        op._dispatch_emit(_params(root, preminted_run_id=PREMINT), root)
    out = _start(root, PREMINT)
    assert out["ok"] is False
    assert out["refusal"].startswith("emit-failed:") and "ValueError: plan state broke" in out["refusal"]
    rows = _log_lines(root)
    assert len(rows) == 1 and rows[0]["run_id"] == PREMINT and "plan state broke" in rows[0]["refusal"]


def test_premint_refusal_is_not_written_to_the_housekeeping_log(tmp_path, monkeypatch):
    root = _root(tmp_path)

    def body(*_a, **_k):
        raise ValueError("plan state broke")

    monkeypatch.setattr(op, "_dispatch_emit_body", body)
    with pytest.raises(ValueError, match="plan state broke"):
        op._dispatch_emit(_params(root, preminted_run_id=PREMINT), root)
    assert not (root / "state" / "housekeeping-failures.log").exists()


def test_premint_error_reply_is_recorded_and_returned_unchanged(tmp_path, monkeypatch):
    root = _root(tmp_path)
    monkeypatch.setattr(op, "_dispatch_emit_body", lambda *_a, **_k: {"error": "sizing gate refused"})
    reply = op._dispatch_emit(_params(root, preminted_run_id=PREMINT), root)
    assert reply == {"error": "sizing gate refused"}
    assert "sizing gate refused" in _start(root, PREMINT)["refusal"]
    assert len(_log_lines(root)) == 1


def test_retry_safe_error_reply_records_nothing(tmp_path, monkeypatch):
    root = _root(tmp_path)
    monkeypatch.setattr(op, "_dispatch_emit_body", lambda *_a, **_k: {"error": "busy", "retry_safe": True})
    op._dispatch_emit(_params(root, preminted_run_id=PREMINT), root)
    assert emit_failure.read(root, PREMINT) is None
    assert _log_lines(root) == []


def test_no_premint_run_minted_by_the_body_then_raised_is_recorded(tmp_path, monkeypatch):
    root = _root(tmp_path)

    def body(*_a, **_k):
        op.FRESH_RUN_ID.set(MINTED)
        raise RuntimeError("resume gate broke")

    monkeypatch.setattr(op, "_dispatch_emit_body", body)
    with pytest.raises(RuntimeError):
        op._dispatch_emit(_params(root), root)
    out = _start(root, MINTED)
    assert out["refusal"].startswith("emit-failed:") and "RuntimeError: resume gate broke" in out["refusal"]
    assert [row["run_id"] for row in _log_lines(root)] == [MINTED]


def test_reserved_run_id_body_raise_is_recorded(tmp_path, monkeypatch):
    root = _root(tmp_path)

    def body(*_a, **_k):
        raise ValueError("reserved run refused")

    monkeypatch.setattr(op, "_dispatch_emit_body", body)
    with pytest.raises(ValueError):
        op._dispatch_emit(_params(root, reserved_run_id=PREMINT), root)
    assert "reserved run refused" in _start(root, PREMINT)["refusal"]


def test_ok_reply_without_a_script_file_records_no_script(tmp_path, monkeypatch):
    root = _root(tmp_path)
    monkeypatch.setattr(
        op, "_dispatch_emit_body", lambda *_a, **_k: {"run_id": PREMINT, "path": f"scratch/warp/{PREMINT}.workflow.mjs"}
    )
    op._dispatch_emit(_params(root, preminted_run_id=PREMINT), root)
    assert f"emit returned no script for {PREMINT}" in _start(root, PREMINT)["refusal"]


def test_ok_reply_with_its_script_file_records_nothing(tmp_path, monkeypatch):
    root = _root(tmp_path)
    script = root / "scratch" / "warp" / f"{PREMINT}.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_text("// script\n", encoding="utf-8")
    monkeypatch.setattr(op, "_dispatch_emit_body", lambda *_a, **_k: {"run_id": PREMINT, "path": str(script)})
    op._dispatch_emit(_params(root, preminted_run_id=PREMINT), root)
    assert emit_failure.read(root, PREMINT) is None
    assert _log_lines(root) == []


def test_plain_plan_emit_failure_names_no_run_and_records_nothing(tmp_path, monkeypatch):
    root = _root(tmp_path)
    monkeypatch.setattr(op, "_dispatch_emit_body", lambda *_a, **_k: {"error": "plan refused"})
    assert op._dispatch_emit({"plan_path": "docs/plans/x.md", "target_root": str(root)}, root) == {"error": "plan refused"}
    assert _log_lines(root) == []


def _detached(root, emit):
    import subprocess
    import sys

    from coordinator_core.ops.dispatch_emit import detached_emit

    gone = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    gone.wait()
    params = root / "params.json"
    params.write_text(json.dumps({"ask": True, "sizing_path": SIZING, "target_root": str(root)}), encoding="utf-8")
    return detached_emit.run(root, MINTED, gone.pid, params, emit=emit, wait_cap_s=2.0, poll_s=0.01)


def test_detached_emit_exception_is_typed_with_its_stderr_and_a_repeat_names_an_emit_defect(tmp_path):
    from coordinator_core.ops.dispatch_emit import detached_emit

    root = _root(tmp_path)
    log = detached_emit._run_dir(root, MINTED) / detached_emit.STDERR_FILE
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("Traceback: _OverCap sentinel-line\n", encoding="utf-8")

    def boom(_params, _root):
        raise ValueError("over cap: 629906 bytes against 524288")

    assert _detached(root, boom) == 1
    first = emit_failure.read(root, MINTED)
    assert "sentinel-line" in first
    assert "ValueError" in first and "over cap: 629906" in first and "emit defect" in first
    assert "re-submitting repeats it" in first and "outran" not in first
    assert _detached(root, boom) == 1
    assert "failed again" in emit_failure.read(root, MINTED)


def test_detached_emit_nondeterministic_failure_keeps_the_resubmit_recovery(tmp_path):
    root = _root(tmp_path)
    assert _detached(root, lambda _p, _r: {"run_id": MINTED}) == 1
    text = emit_failure.read(root, MINTED)
    assert "without writing the run script" in text and "emit defect" not in text
    assert minted_run.dead_emit_recovery(MINTED) in text


def test_a_detached_emit_failure_halt_carries_the_detached_emit_origin(tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = _root(tmp_path)
    assert _detached(root, lambda _p, _r: {"run_id": MINTED}) == 1
    marker = halted_run._read(record_dir(root, MINTED))
    assert marker["halted"] == "run_failed"
    assert marker[emit_failure.FAILURE_ORIGIN_FIELD] == emit_failure.ORIGIN_DETACHED_EMIT == "detached-emit"


def test_detached_emit_error_reply_over_cap_is_an_emit_defect(tmp_path):
    root = _root(tmp_path)
    assert _detached(root, lambda _p, _r: {"error": "composed script is over cap: 629906 bytes"}) == 1
    assert "emit defect" in emit_failure.read(root, MINTED)
