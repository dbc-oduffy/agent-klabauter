"""Receipt contract of the detached test leg: paths, round trip, state refusal, liveness."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from coordinator_core.ops import test_leg_job as job


def _receipt(**over):
    base = {
        "state": "started", "job_id": "j", "pid": 1, "started_at": "t0", "ended_at": None, "plan_path": "p",
        "run_base_sha": "abc1234", "targets": ["t"], "result_path": "r", "verdict": None,
    }
    return {**base, **over}


def _manifest(tmp_path, run_id="ask-20261214T100000-aaaaaa"):
    run = tmp_path / "scratch" / "warp" / run_id
    run.mkdir(parents=True)
    plan = run / "manifest.json"
    plan.write_text(json.dumps({"run_id": run_id, "plan_id": "pln-x"}), encoding="utf-8")
    return plan


def test_receipt_lands_beside_manifest_and_in_record_dir(tmp_path):
    plan = _manifest(tmp_path)
    written = job.write_receipt(plan, tmp_path, _receipt())
    assert plan.parent / job.RECEIPT_FILE in written
    assert all(p.is_file() and p.name == "test-leg.receipt.json" for p in written)
    assert job.read_receipt(plan, tmp_path) == _receipt()


def test_non_manifest_plan_has_no_receipt(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text("x", encoding="utf-8")
    assert job.write_receipt(plan, tmp_path, _receipt()) == []
    assert job.read_receipt(plan, tmp_path) is None


def test_a_non_manifest_plan_with_a_plan_id_has_a_receipt_home_under_the_scratch_root(tmp_path, monkeypatch):
    from coordinator_core import temp_layout

    scratch = tmp_path / "scratch-root"
    monkeypatch.setattr(temp_layout, "scratch_root", lambda *_a, **_k: scratch)
    plan = tmp_path / "plan.md"
    plan.write_text("---\nplan_id: pln-home-1\n---\n\n# p\n", encoding="utf-8")
    assert job.receipt_paths(plan, tmp_path) == [scratch / "test-leg" / "pln-home-1" / job.RECEIPT_FILE]
    written = job.write_receipt(plan, tmp_path, _receipt())
    assert written and all(p.is_file() for p in written)
    assert job.read_receipt(plan, tmp_path) == _receipt()
    assert job.claim_receipt(plan, tmp_path, _receipt(job_id="other")) is False


def test_unknown_state_and_missing_field_are_refused(tmp_path):
    plan = _manifest(tmp_path)
    with pytest.raises(ValueError, match="state"):
        job.write_receipt(plan, tmp_path, _receipt(state="weird"))
    bad = _receipt()
    del bad["verdict"]
    with pytest.raises(ValueError, match="verdict"):
        job.write_receipt(plan, tmp_path, bad)
    assert job.read_receipt(plan, tmp_path) is None


def test_claim_is_exclusive_and_mirrors_the_record_dir(tmp_path):
    plan = _manifest(tmp_path)
    assert job.claim_receipt(plan, tmp_path, _receipt()) is True
    assert job.claim_receipt(plan, tmp_path, _receipt(job_id="other")) is False
    assert job.read_receipt(plan, tmp_path)["job_id"] == "j"
    assert all(p.is_file() for p in job.receipt_paths(plan, tmp_path))


def test_claim_refuses_non_started_state_and_planless_run(tmp_path):
    plan = _manifest(tmp_path)
    with pytest.raises(ValueError, match="started"):
        job.claim_receipt(plan, tmp_path, _receipt(state="done"))
    loose = tmp_path / "plan.md"
    loose.write_text("x", encoding="utf-8")
    assert job.claim_receipt(loose, tmp_path, _receipt()) is False


def test_set_pid_writes_only_while_started(tmp_path):
    plan = _manifest(tmp_path)
    assert job.set_pid(plan, tmp_path, 7) is False
    job.claim_receipt(plan, tmp_path, _receipt(pid=0))
    assert job.set_pid(plan, tmp_path, 7) is True
    assert job.read_receipt(plan, tmp_path)["pid"] == 7
    job.write_receipt(plan, tmp_path, _receipt(state="done", pid=0, ended_at="t1", verdict="APPROVED"))
    assert job.set_pid(plan, tmp_path, 9) is False
    done = job.read_receipt(plan, tmp_path)
    assert (done["state"], done["pid"]) == ("done", 0)


def test_job_id_is_stable_per_plan_and_sha():
    assert job.job_id("p", "abc") == job.job_id("p", "abc")
    assert job.job_id("p", "abc") != job.job_id("p", "abd")
    assert job.job_id("p", "abc") != job.job_id("q", "abc")


def test_live_means_live_state_no_end_and_pid_alive():
    assert job.receipt_is_live(_receipt(pid=os.getpid())) is True
    assert job.receipt_is_live(_receipt(pid=os.getpid(), state="running")) is True
    assert job.receipt_is_live(_receipt(pid=os.getpid(), ended_at="t1")) is False
    assert job.receipt_is_live(_receipt(pid=os.getpid(), state="done")) is False
    assert job.receipt_is_live(None) is False


def test_dead_pid_is_not_live_and_probe_does_not_kill_it():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        assert job.receipt_is_live(_receipt(pid=proc.pid)) is True
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()
    assert job.receipt_is_live(_receipt(pid=proc.pid)) is False


def test_journaled_verdict_returns_ended_receipt_only(tmp_path):
    plan = _manifest(tmp_path)
    assert job.journaled_verdict(plan, tmp_path) is None
    job.write_receipt(plan, tmp_path, _receipt(state="running", pid=os.getpid()))
    assert job.journaled_verdict(plan, tmp_path) is None
    job.write_receipt(plan, tmp_path, _receipt(state="done", pid=0, ended_at="t1", verdict="APPROVED"))
    assert job.journaled_verdict(plan, tmp_path) == {
        "state": "done", "verdict": "APPROVED", "job_id": "j", "ended_at": "t1"}
    job.write_receipt(plan, tmp_path, _receipt(state="done", pid=0, ended_at=None, verdict="APPROVED"))
    assert job.journaled_verdict(plan, tmp_path) is None


def test_spawn_detached_breakaway_then_downgrade(tmp_path, monkeypatch):
    from coordinator_core.ops import test_leg_remote as remote

    seen = []

    class _P:
        pid = 7

    def fake_popen(argv, **kw):
        seen.append(kw.get("creationflags", 0))
        if len(seen) == 1 and (kw.get("creationflags", 0) & 0x01000000):
            raise OSError("no breakaway")
        return _P()

    monkeypatch.setattr(remote.os, "name", "nt")
    # trap: with os.name "nt", pathlib builds a WindowsPath, which a POSIX host refuses.
    monkeypatch.setattr(remote, "_engine_env", dict)
    monkeypatch.setattr(remote, "no_console_creationflags", lambda: {"creationflags": 0x08000000})
    monkeypatch.setattr(remote, "_engine_env", lambda: {})
    monkeypatch.setattr(remote.subprocess, "Popen", fake_popen)
    assert remote._spawn_detached(["x"], tmp_path) == 7
    assert seen[0] == 0x08000000 | 0x200 | 0x01000000
    assert seen[1] == 0x08000000 | 0x200
    assert "breakaway" in (tmp_path / "wrap.log").read_text()


def test_durable_outcome_ended_absent_dead_and_live(tmp_path):
    plan = _manifest(tmp_path)
    assert job.durable_outcome(plan, tmp_path) == {"state": "not_run", "verdict": None, "job_id": None}
    job.write_receipt(plan, tmp_path, _receipt(state="running", pid=os.getpid()))
    assert job.durable_outcome(plan, tmp_path) is None
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    job.write_receipt(plan, tmp_path, _receipt(state="running", pid=proc.pid))
    assert job.durable_outcome(plan, tmp_path) == {"state": "not_run", "verdict": None, "job_id": "j"}
    job.write_receipt(plan, tmp_path, _receipt(state="failed", pid=0, ended_at="t1", verdict="RED"))
    assert job.durable_outcome(plan, tmp_path) == {"state": "failed", "verdict": "RED", "job_id": "j"}


@pytest.mark.parametrize("existing", [False, True])
def test_failed_job_points_to_the_available_result(tmp_path, monkeypatch, existing):
    from coordinator_core.ops import dispatch_test_leg as dtl

    plan = _manifest(tmp_path)

    def measure(*args):
        if existing:
            plan.with_name(job.RESULT_FILE).write_text("{}", encoding="utf-8")
        result = {"tests_run": 0, "zero_run_cause": "interpreter-pin-defect"}
        plan.with_name("test-leg.measure.json").write_text(json.dumps(result), encoding="utf-8")
        return result

    monkeypatch.setattr(dtl, "_RUN_LEG", measure)
    monkeypatch.setattr(dtl, "_plan_test_targets", lambda *_: ["tests/test_one.py"])
    assert job.main([str(tmp_path), str(plan), "1" * 40]) == 1
    for path in job.receipt_paths(plan, tmp_path):
        receipt = json.loads(path.read_text(encoding="utf-8"))
        assert receipt["state"] == "failed"
        assert receipt["result_path"] == (job.RESULT_FILE if existing else "test-leg.measure.json")
        assert plan.with_name(receipt["result_path"]).is_file()
