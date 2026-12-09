"""walk_leg.run: hosted BLOCKED, PASS discharges once, FAIL records evidence only, server ownership, door refusal."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.walk_leg import run as walk_run
from coordinator_core.walk_leg.contract import WalkSettingMissing
from coordinator_core.walk_leg.lease import WalkLease
from coordinator_core.walk_leg.repo_setting import load_walk_setting

SETTING = {
    "debug_login": ["tool", "login", "--as", "{role}"],
    "dev_server": ["tool", "serve"],
    "base_url": "http://localhost:3999",
    "spec_runner": ["tool", "run", "{spec}"],
}


class _Mutator:
    def __init__(self):
        self.evidence = []
        self.discharges = []

    def evidence_append(self, plan, row_id, text):
        self.evidence.append((row_id, text))
        return {"applied": True}

    def em_discharge(self, plan, row_id, text):
        self.discharges.append((row_id, text))
        return {"applied": True}


class _Runner:
    def __init__(self, login=0, spec=0):
        self.calls = []
        self.codes = {"login": login, "tool_run": spec}

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        code = self.codes["login"] if "login" in argv else self.codes["tool_run"]
        return SimpleNamespace(returncode=code, stdout=b"out", stderr=b"err")


class _Popen:
    def __init__(self):
        self.started = []
        self.stopped = 0
        self.exit_code = None

    def __call__(self, argv, **kw):
        self.started.append(list(argv))
        outer = self

        class _P:
            def terminate(self):
                outer.stopped += 1

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return outer.exit_code

        return _P()


def _setting(_root):
    return load_walk_setting_from(SETTING)


def load_walk_setting_from(raw):
    from coordinator_core.walk_leg.repo_setting import WalkSetting

    return WalkSetting(tuple(raw["debug_login"]), tuple(raw["dev_server"]), raw["base_url"], tuple(raw["spec_runner"]))


def _walk(tmp_path, row, *, runner=None, popen=None, probe=lambda url: True, mutator=None, lease=None, **extra):
    spec = tmp_path / "spec.ts"
    spec.write_text("test")
    lease = lease or WalkLease("r", "C", path=tmp_path / "lease")
    mutator = mutator or _Mutator()
    result = walk_run.run_walk(
        plan="plan.md",
        row_id=row.get("id", "CLICK1"),
        row=row,
        spec=spec,
        run_dir=tmp_path / "run",
        repo_root=tmp_path,
        role="admin",
        lease=lease,
        load_setting=_setting,
        mutator=mutator,
        run=runner or _Runner(),
        popen=popen or _Popen(),
        probe=probe,
        sleep=lambda s: None,
        **{"server_wait": 0.0, **extra},
    )
    return result, mutator


def test_hosted_row_is_blocked_without_running_or_discharging(tmp_path):
    runner, popen = _Runner(), _Popen()
    result, mut = _walk(tmp_path, {"id": "CLICK1", "hosted": True}, runner=runner, popen=popen)
    assert result.verdict == "BLOCKED" and not result.discharged
    assert runner.calls == [] and popen.started == []
    assert len(mut.evidence) == 1 and mut.discharges == []
    assert not (tmp_path / "lease").exists()


def test_passing_spec_passes_with_one_evidence_and_one_discharge(tmp_path):
    runner = _Runner()
    result, mut = _walk(tmp_path, {"id": "CLICK1"}, runner=runner)
    assert result.verdict == "PASS" and result.discharged
    assert len(mut.evidence) == 1 and len(mut.discharges) == 1
    assert runner.calls[0] == ["tool", "login", "--as", "admin"]
    spec_copy = tmp_path / "run" / "walks" / "CLICK1" / "spec.ts"
    assert runner.calls[1] == ["tool", "run", str(spec_copy)]
    assert spec_copy.exists()


def test_failing_spec_fails_with_evidence_and_no_discharge(tmp_path):
    result, mut = _walk(tmp_path, {"id": "CLICK1"}, runner=_Runner(spec=1))
    assert result.verdict == "FAIL" and not result.discharged
    assert len(mut.evidence) == 1 and mut.discharges == []


def test_failed_login_fails_without_running_spec(tmp_path):
    runner = _Runner(login=3)
    result, mut = _walk(tmp_path, {"id": "CLICK1"}, runner=runner)
    assert result.verdict == "FAIL" and mut.discharges == []
    assert len(runner.calls) == 1


def test_dev_server_started_only_when_down_and_stopped_after(tmp_path):
    answers = iter([False, True, True])
    popen = _Popen()
    result, _ = _walk(tmp_path, {"id": "CLICK1"}, popen=popen, probe=lambda url: next(answers))
    assert result.verdict == "PASS"
    assert popen.started == [["tool", "serve"]] and popen.stopped == 1


def test_running_dev_server_is_left_alone(tmp_path):
    popen = _Popen()
    _walk(tmp_path, {"id": "CLICK1"}, popen=popen, probe=lambda url: True)
    assert popen.started == [] and popen.stopped == 0


def test_lease_released_after_a_failure(tmp_path):
    _walk(tmp_path, {"id": "CLICK1"}, runner=_Runner(spec=1))
    assert not (tmp_path / "lease").exists()


def test_main_names_the_missing_setting_key(tmp_path, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text("# P\n\n## Tasks\n\n```yaml plan-tasks\n- id: CLICK1\n  title: t\n```\n")
    rc = walk_run.main(
        ["run", "--plan", str(plan), "--row", "CLICK1", "--spec", str(plan), "--run-dir", str(tmp_path / "r"),
         "--repo-root", str(tmp_path)]
    )
    assert rc == 2
    assert "debug_login" in capsys.readouterr().err


def test_main_hosted_row_prints_blocked_exit_zero(tmp_path, capsys, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text("# P\n\n## Tasks\n\n```yaml plan-tasks\n- id: CLICK1\n  title: t\n  hosted: true\n```\n")
    monkeypatch.setattr(walk_run, "PlanMutator", lambda root: _Mutator())
    rc = walk_run.main(
        ["run", "--plan", str(plan), "--row", "CLICK1", "--spec", str(plan), "--run-dir", str(tmp_path / "r"),
         "--repo-root", str(tmp_path)]
    )
    assert rc == 0
    assert capsys.readouterr().out.startswith("BLOCKED: CLICK1")


class _NoLease:
    released = 0

    def acquire(self, timeout=None):
        return False

    def release(self):
        type(self).released += 1


def test_lease_acquire_false_fails_with_evidence_without_walking(tmp_path):
    runner = _Runner()
    result, mut = _walk(tmp_path, {"id": "CLICK1"}, runner=runner, lease=_NoLease())
    assert result.verdict == "FAIL" and not result.discharged
    assert runner.calls == [] and mut.discharges == []
    assert len(mut.evidence) == 1
    assert _NoLease.released == 0


class _BusyLease:
    seen_timeout = None

    def acquire(self, timeout=None):
        type(self).seen_timeout = timeout
        raise walk_run.WalkLeaseBusy({"run": "other-run", "row": "V7", "pid": 42})

    def release(self):
        raise AssertionError("never held")


def test_busy_lease_fails_naming_holder_and_passes_the_timeout(tmp_path):
    runner = _Runner()
    result, mut = _walk(tmp_path, {"id": "CLICK1"}, runner=runner, lease=_BusyLease(), lease_timeout=5.0)
    assert result.verdict == "FAIL" and not result.discharged
    assert "other-run" in result.reason and "V7" in result.reason
    assert runner.calls == [] and mut.discharges == []
    assert len(mut.evidence) == 1 and "other-run" in mut.evidence[0][1]
    assert _BusyLease.seen_timeout == 5.0


def test_main_busy_lease_exits_nonzero_and_prints_fail(tmp_path, capsys, monkeypatch):
    plan = tmp_path / "plan.md"
    plan.write_text("# P\n\n## Tasks\n\n```yaml plan-tasks\n- id: CLICK1\n  title: t\n```\n")
    spec = tmp_path / "spec.ts"
    spec.write_text("t")
    (tmp_path / ".coordinator").mkdir()
    (tmp_path / ".coordinator" / "walk-leg.json").write_text(json.dumps(SETTING))
    mut = _Mutator()
    monkeypatch.setattr(walk_run, "PlanMutator", lambda root: mut)
    seen = {}

    class _Lease(_BusyLease):
        def __init__(self, run_id, row):
            pass

        def acquire(self, timeout=None):
            seen["timeout"] = timeout
            return super().acquire(timeout)

    monkeypatch.setattr("coordinator_core.walk_leg.lease.WalkLease", _Lease)
    rc = walk_run.main(
        ["run", "--plan", str(plan), "--row", "CLICK1", "--spec", str(spec), "--run-dir", str(tmp_path / "r"),
         "--repo-root", str(tmp_path), "--lease-timeout", "9"]
    )
    assert rc == 1 and seen["timeout"] == 9.0
    assert capsys.readouterr().out.startswith("FAIL: CLICK1")
    assert len(mut.evidence) == 1 and mut.discharges == []


def test_hung_spec_fails_instead_of_holding_the_lease(tmp_path):
    import subprocess

    seen = {}

    def runner(argv, **kw):
        seen.setdefault("timeouts", []).append(kw.get("timeout"))
        if "login" in argv:
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    result, mut = _walk(tmp_path, {"id": "CLICK1"}, runner=runner, child_timeout=7.0)
    assert result.verdict == "FAIL" and "timed out" in result.reason and mut.discharges == []
    assert seen["timeouts"] == [7.0, 7.0]
    assert not (tmp_path / "lease").exists()


def test_main_malformed_plan_yaml_exits_2(tmp_path, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text("# P\n\n## Tasks\n\n```yaml plan-tasks\n- id: [unclosed\n```\n")
    rc = walk_run.main(
        ["run", "--plan", str(plan), "--row", "CLICK1", "--spec", str(plan), "--run-dir", str(tmp_path / "r"),
         "--repo-root", str(tmp_path)]
    )
    assert rc == 2


def test_main_malformed_walk_setting_json_exits_2(tmp_path, capsys):
    plan = tmp_path / "plan.md"
    plan.write_text("# P\n\n## Tasks\n\n```yaml plan-tasks\n- id: CLICK1\n  title: t\n```\n")
    (tmp_path / ".coordinator").mkdir()
    (tmp_path / ".coordinator" / "walk-leg.json").write_text("{not json")
    rc = walk_run.main(
        ["run", "--plan", str(plan), "--row", "CLICK1", "--spec", str(plan), "--run-dir", str(tmp_path / "r"),
         "--repo-root", str(tmp_path)]
    )
    assert rc == 2
    assert "walk-leg.json" in capsys.readouterr().err


def test_dev_server_that_exits_fails_without_waiting_out_the_deadline(tmp_path):
    popen = _Popen()
    popen.exit_code = 3
    runner = _Runner()
    result, _ = _walk(tmp_path, {"id": "CLICK1"}, runner=runner, popen=popen, probe=lambda url: False, server_wait=120.0)
    assert result.verdict == "FAIL" and "exited" in result.reason and "3" in result.reason
    assert runner.calls == [] and popen.stopped == 1


def test_dev_server_that_never_answers_fails_at_the_deadline(tmp_path):
    popen = _Popen()
    result, _ = _walk(tmp_path, {"id": "CLICK1"}, popen=popen, probe=lambda url: False, server_wait=1.0)
    assert result.verdict == "FAIL" and "did not answer" in result.reason and popen.stopped == 1
