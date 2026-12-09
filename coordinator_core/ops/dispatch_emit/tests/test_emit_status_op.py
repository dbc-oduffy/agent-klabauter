"""`dispatch.emit_status` answers live, script-ready, dead-with-refusal or none from the emit record, script and refusal, and writes nothing."""

from __future__ import annotations

import json
import os
import time

import pytest

from coordinator_core.group_em import session_registry
from coordinator_core.ops.dispatch_emit import emit_failure, emit_status, minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

RUN = "warp-x-9929be-20261208T131836-5161eb"
SIZING = "state/sizings/2026-12/x-9929be.yaml"
LIVE_PID = 424242
DEAD_PID = 434343


@pytest.fixture(autouse=True)
def _fake_pids(monkeypatch):
    monkeypatch.setattr(session_registry, "pid_alive", lambda pid: pid == LIVE_PID)


def _root(tmp_path):
    (tmp_path / ".git").mkdir()
    return tmp_path


def _write_record(root, pid, age_s=0.0, run_id=RUN):
    path = minted_run._emit_record_path(root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": pid, "tid": 1, "run_id": run_id, "token": "t"}), encoding="utf-8")
    old = time.time() - age_s
    os.utime(path, (old, old))
    return path


def _script(root, run_id=RUN):
    path = root / RUN_DIR_ROOT / f"{run_id}{minted_run.RUN_SCRIPT_SUFFIX}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// script\n", encoding="utf-8")
    return path


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


def test_live_holder_reports_pid_and_age(tmp_path):
    root = _root(tmp_path)
    _write_record(root, LIVE_PID, age_s=30.0)
    out = emit_status._handler({"run_id": RUN}, root)
    assert out["ok"] is True and out["state"] == "live" and out["pid"] == LIVE_PID
    assert 29.0 <= out["age_s"] < 40.0 and out["refusal"] is None and out["recovery"] is None


def test_fresh_unreadable_record_is_live_with_a_null_pid(tmp_path):
    root = _root(tmp_path)
    path = minted_run._emit_record_path(root, RUN)
    path.parent.mkdir(parents=True)
    path.write_text("", encoding="utf-8")
    out = emit_status._handler({"run_id": RUN}, root)
    assert out["state"] == "live" and out["pid"] is None and out["age_s"] is not None


def test_script_on_disk_is_script_ready_even_with_a_dead_record(tmp_path):
    root = _root(tmp_path)
    _write_record(root, DEAD_PID)
    _script(root)
    out = emit_status._handler({"run_id": RUN}, root)
    assert out["state"] == "script-ready" and out["refusal"] is None and out["recovery"] is None


def test_live_wins_over_a_script(tmp_path):
    root = _root(tmp_path)
    _write_record(root, LIVE_PID)
    _script(root)
    assert emit_status._handler({"run_id": RUN}, root)["state"] == "live"


def test_dead_record_without_a_recorded_refusal_carries_the_dead_emit_text(tmp_path):
    root = _root(tmp_path)
    path = _write_record(root, DEAD_PID, age_s=90.0)
    before = _tree(root)
    out = emit_status._handler({"run_id": RUN}, root)
    assert out["ok"] is True and out["state"] == "dead-with-refusal" and out["pid"] == DEAD_PID
    assert out["age_s"] >= 89.0
    assert f"pid {DEAD_PID}" in out["refusal"] and out["recovery"] == minted_run.dead_emit_recovery(RUN)
    assert path.exists() and _tree(root) == before
    assert emit_failure.read(root, RUN) is None


def test_recorded_refusal_without_a_record_reports_the_recorded_text(tmp_path):
    root = _root(tmp_path)
    assert emit_failure.record(root, RUN, sizing_rel=SIZING, refusal="plan state broke", session_id=None)
    out = emit_status._handler({"run_id": RUN}, root)
    assert out["state"] == "dead-with-refusal" and out["refusal"] == "plan state broke"
    assert out["pid"] is None and out["age_s"] is None and out["recovery"] == minted_run.dead_emit_recovery(RUN)


def test_nothing_recorded_is_none(tmp_path):
    out = emit_status._handler({"run_id": RUN}, _root(tmp_path))
    assert out["ok"] is True and out["state"] == "none"
    assert out["pid"] is None and out["age_s"] is None and out["refusal"] is None and out["recovery"] is None


def test_git_dir_root_resolves_to_the_worktree(tmp_path):
    root = _root(tmp_path)
    _script(root)
    assert emit_status._handler({"run_id": RUN}, root / ".git")["state"] == "script-ready"


@pytest.mark.parametrize("params", [{}, {"run_id": ""}, {"run_id": 7}, {"run_id": "../x"}])
def test_bad_run_id_refuses_without_a_state(tmp_path, params):
    out = emit_status._handler(params, _root(tmp_path))
    assert out["ok"] is False and out["state"] is None and out["refusal"].startswith(emit_status.REFUSAL_BAD_PARAMS)


def test_no_repo_root_refuses(tmp_path):
    out = emit_status._handler({"run_id": RUN}, None)
    assert out["ok"] is False and out["refusal"].startswith(emit_status.REFUSAL_NO_REPO)


def test_op_is_registered_compute_only_and_common_dir_scoped():
    from coordinator_core import op_scopes
    from coordinator_core.authz.classification import OpClass, OP_CLASSIFICATION
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    assert OP_MODULE_MAP[emit_status.OP_NAME] == "coordinator_core.ops.dispatch_emit.emit_status"
    assert OP_CLASSIFICATION[emit_status.OP_NAME] is OpClass.COMPUTE_ONLY
    assert op_scopes._OP_KEY_SCOPE[emit_status.OP_NAME] == "common_dir"
