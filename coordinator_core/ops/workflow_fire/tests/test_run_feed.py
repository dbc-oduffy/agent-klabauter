"""run_view: freshness comes from a positive death witness, never a recency window."""
import json
import os
import subprocess
import sys

import pytest

from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.run_feed import run_view


def _stage(tmp_path, run_id, stage, last="2020-01-01T00:00:00Z", **extra):
    d = tmp_path / "state" / "warp" / run_id
    d.mkdir(parents=True, exist_ok=True)
    body = {"session_id": "s", "started_at": "2020-01-01T00:00:00Z", "stage": stage,
            "last_activity_at": last, "steps_planned": None, "fire_id": "f1", **extra}
    if body["fire_id"] is None:
        del body["fire_id"]
    (d / "run-stage.json").write_text(json.dumps(body), encoding="utf-8")


def _record(**extra):
    return {"fire_id": "f1", "run_id": "r1", "state": "running", "backend": "codex", **extra}


@pytest.fixture
def dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    child.wait()
    return child.pid


def test_dead_owner_is_stale_with_a_reconcile_action(tmp_path, dead_pid):
    _stage(tmp_path, "r1", "staged", phase="executing")
    view = run_view(tmp_path, _record(pid=dead_pid))
    assert view["freshness"] == "stale"
    assert "workflow.fire_status" in view["next_action"] and '"fire_id":"f1"' in view["next_action"]
    assert (view["stage"], view["phase"], view["worker_family"]) == ("staged", "executing", "codex")


def test_old_timestamp_with_a_live_owner_stays_live(tmp_path):
    _stage(tmp_path, "r1", "staged", last="2001-01-01T00:00:00Z")
    view = run_view(tmp_path, _record(pid=os.getpid(), pid_birth=fire._pid_birth(os.getpid())))
    assert view["freshness"] == "live"
    assert "workflow.fire_wait" in view["next_action"]
    assert view["observed_at"] == "2001-01-01T00:00:00Z"


def test_reborn_pid_is_a_death_witness(tmp_path):
    _stage(tmp_path, "r1", "staged")
    birth = fire._pid_birth(os.getpid())
    view = run_view(tmp_path, _record(pid=os.getpid(), pid_birth=birth - 3600))
    assert view["freshness"] == "stale"


def test_no_recorded_pid_is_not_a_death_witness(tmp_path):
    _stage(tmp_path, "r1", "staged")
    assert run_view(tmp_path, _record())["freshness"] == "live"


def test_landed_is_terminal_with_a_landing_sha_action(tmp_path, dead_pid):
    _stage(tmp_path, "r1", "landed")
    view = run_view(tmp_path, _record(state="exited", exit_code=0, outcome="clean", pid=dead_pid))
    assert view["freshness"] == "terminal" and view["terminal_outcome"] == "landed"
    assert view["next_action"].startswith("git log -1 --format=%H") and "r1" in view["next_action"]


def test_failed_fire_reports_failed_even_when_the_run_halted(tmp_path):
    _stage(tmp_path, "r1", "halted")
    view = run_view(tmp_path, _record(state="exited", exit_code=1, outcome="failed"))
    assert (view["freshness"], view["terminal_outcome"], view["exit_code"]) == ("terminal", "failed", 1)
    assert "workflow.fire_status" in view["next_action"]


def test_newer_fire_does_not_inherit_a_prior_fires_halted_stage(tmp_path):
    _stage(tmp_path, "r1", "halted", fire_id="f-old")
    view = run_view(tmp_path, _record(fire_id="f-new"))
    assert (view["stage"], view["freshness"], view["terminal_outcome"]) == (None, "live", None)
    assert "workflow.fire_wait" in view["next_action"] and '"fire_id":"f-new"' in view["next_action"]


def test_unbound_legacy_terminal_row_is_not_promoted_onto_a_live_fire(tmp_path):
    _stage(tmp_path, "r1", "landed", fire_id=None)
    view = run_view(tmp_path, _record())
    assert (view["stage"], view["freshness"], view["terminal_outcome"]) == (None, "live", None)
    assert "workflow.fire_wait" in view["next_action"]


def test_stage_bound_to_the_exact_fire_is_still_read(tmp_path):
    _stage(tmp_path, "r1", "halted")
    view = run_view(tmp_path, _record())
    assert (view["stage"], view["freshness"], view["terminal_outcome"]) == ("halted", "terminal", "halted")


def test_missing_run_stage_reads_stage_null_without_raising(tmp_path):
    view = run_view(tmp_path, _record())
    assert view["stage"] is None and view["phase"] is None and view["observed_at"] is None
    assert view["freshness"] == "live" and view["run_id"] == "r1"


def test_malformed_run_stage_and_unsafe_run_id_never_raise(tmp_path):
    d = tmp_path / "state" / "warp" / "r1"
    d.mkdir(parents=True)
    (d / "run-stage.json").write_text("{not json", encoding="utf-8")
    assert run_view(tmp_path, _record())["stage"] is None
    assert run_view(tmp_path, _record(run_id="../x"))["stage"] is None
    assert run_view(tmp_path, {"fire_id": "f2", "state": "pending"})["run_id"] is None


def test_observed_failed_fire_is_a_view_not_a_lookup_failure(tmp_path):
    """A successful lookup of a failed fire returns the failure in the payload; it never raises."""
    view = run_view(tmp_path, _record(state="exited", exit_code=1))
    assert (view["terminal_outcome"], view["exit_code"], view["freshness"]) == ("failed", 1, "terminal")
    running = run_view(tmp_path, _record())
    assert running["terminal_outcome"] is None and running["exit_code"] is None


def test_concurrent_runs_keep_their_own_fire_in_the_readback_action(tmp_path):
    first = run_view(tmp_path, _record(fire_id="fA", run_id="rA", state="exited", exit_code=1))
    second = run_view(tmp_path, _record(fire_id="fB", run_id="rB", state="exited", exit_code=0, outcome="clean"))
    assert '"fire_id":"fA"' in first["next_action"] and '"fire_id":"fB"' in second["next_action"]
    assert (first["fire_id"], second["fire_id"]) == ("fA", "fB")
    assert (first["terminal_outcome"], second["terminal_outcome"]) == ("failed", "clean")


@pytest.fixture
def registry(tmp_path, monkeypatch):
    reg = tmp_path / "fires"
    reg.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: reg)
    monkeypatch.setattr(fire, "_refresh_record_state", lambda record, *a: record)
    return reg


def _ops():
    from coordinator_core.ops.workflow_fire import op, wait

    return op._workflow_fire_status, wait._workflow_fire_wait


def test_unknown_fire_is_a_lookup_failure_for_status_and_wait(registry):
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code
    from coordinator_core.invoke.__main__ import _in_band_failure_line as line

    status, wait_op = _ops()
    for method, handler, exit_expected in (("workflow.fire_status", status, 1), ("workflow.fire_wait", wait_op, 0)):
        reply = handler({"fire_id": "nope"})
        assert reply["found"] is False and reply["fire_id"] == "nope"
        assert reply.get("run_view") is None
        assert code({"result": reply}, 99, method) == exit_expected
    assert "LOOKUP FAILED" in line({"result": status({"fire_id": "nope"})}, "workflow.fire_status", "")


def test_snapshot_tail_for_a_newer_fire_is_live_wait_not_the_prior_fires_status(registry, tmp_path):
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun
    from coordinator_core.tui_status.session_status import _with_run_view

    _stage(tmp_path, "r1", "halted", fire_id="f-old")
    record = {"fire_id": "f-new", "run_id": "r1", "state": "running", "backend": "codex"}
    (registry / "f-new.json").write_text(json.dumps(record), encoding="utf-8")
    tail = _with_run_view(tmp_path, SessionRun("r1", "running", fire_id="f-new"))
    assert tail.freshness == "live"
    assert "workflow.fire_wait" in tail.next_action and '"fire_id":"f-new"' in tail.next_action


def test_in_band_failed_text_matches_the_json_for_status_and_wait(registry):
    from coordinator_core.invoke.__main__ import _exit_code_for_response as code
    from coordinator_core.invoke.__main__ import _in_band_failure_line as line

    record = {"fire_id": "f1", "run_id": "r1", "state": "exited", "exit_code": 1, "outcome": "failed",
              "backend": "codex", "started_at": 0, "timeout_s": 600}
    (registry / "f1.json").write_text(json.dumps(record), encoding="utf-8")
    status, wait_op = _ops()
    for method, handler, exit_expected in (("workflow.fire_status", status, 0), ("workflow.fire_wait", wait_op, 1)):
        reply = handler({"fire_id": "f1"})
        assert reply["exit_code"] == 1 and reply.get("found", True) is not False
        assert code({"result": reply}, 99, method) == exit_expected
        text = line({"result": reply}, method, "")
        assert f"FAILED in-band: result exit_code={reply['exit_code']}" in text
        assert "LOOKUP FAILED" not in text
        assert f"process exit {exit_expected}" in text
