"""The scoped test leg passes a per-test timeout and names the hung test; a missing plugin is a typed stamp."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import dispatch_test_leg as dtl
from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt
from coordinator_core.ops.dispatch_emit import retest_targeted as rt
from coordinator_core.testing import git_setup

REPO = Path(__file__).resolve().parents[3]
TARGET = "tests/test_hang.py"
SHORT_S = 3
_STUB = "import time\n\n\ndef test_fast():\n    assert True\n\n\ndef test_hangs():\n    time.sleep(120)\n"
_RUNNER = ("import sys\n"
           "import coordinator_core.ops.test_leg_run as t\n"
           f"t.PER_TEST_TIMEOUT_S = {SHORT_S}\n"
           "sys.exit(t.main(sys.argv[1:]))\n")


def test_per_test_timeout_is_bounded_under_the_leg_budget():
    assert 0 < tlr.PER_TEST_TIMEOUT_S < tlr.TEST_LEG_MINUTES_BUDGET * 60


def test_timeout_flag_present_when_plugin_importable(monkeypatch):
    monkeypatch.setattr(rt, "_unimportable", lambda py, mods: [])
    monkeypatch.setattr(tlr, "_PLUGIN_GAP", [])
    assert tlr._timeout_flags("py") == [f"--timeout={tlr.PER_TEST_TIMEOUT_S}"]
    assert tlr._PLUGIN_GAP == []


def test_timeout_flag_absent_and_plugin_named_when_plugin_missing(monkeypatch):
    monkeypatch.setattr(rt, "_unimportable", lambda py, mods: list(mods))
    monkeypatch.setattr(tlr, "_PLUGIN_GAP", [])
    assert tlr._timeout_flags("py") == []
    result: dict = {}
    tlr._stamp_plugin_gap(result)
    assert result[tlr.PER_TEST_TIMEOUT_KEY] == {"enforced": False, "missing_plugin": "pytest-timeout"}


def test_unrunnable_interpreter_counts_as_missing_plugin(monkeypatch):
    monkeypatch.setattr(rt, "_unimportable", lambda py, mods: None)
    monkeypatch.setattr(tlr, "_PLUGIN_GAP", [])
    assert tlr._timeout_flags("py") == []
    assert tlr._PLUGIN_GAP == ["pytest-timeout"]


def test_argv_carries_the_timeout_flag_beside_rA(monkeypatch, tmp_path):
    monkeypatch.setattr(rt, "_unimportable", lambda py, mods: [])
    monkeypatch.setattr(tlr, "_PLUGIN_GAP", [])
    (tmp_path / "bt").mkdir()
    argv = tlr._argv(tmp_path, tmp_path, tmp_path / "bt" / "x", ["tests/test_a.py"])
    assert f"--timeout={tlr.PER_TEST_TIMEOUT_S}" in argv
    assert "-rap" in argv


def test_note_hung_reads_the_reporters_timeout_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(tlr, "_HUNG", [])
    events = tmp_path / "ev.jsonl"
    events.write_text(
        json.dumps({"k": "done", "id": "t.py::test_a", "outcome": "passed", "dur": 0.1, "msg": ""}) + "\n"
        + json.dumps({"k": "done", "id": "t.py::test_b", "outcome": "failed", "dur": 3.0,
                      "msg": "Failed: Timeout (>3s) from pytest-timeout."}) + "\n", encoding="utf-8")
    tlr._note_hung("", str(events))
    assert tlr._HUNG == ["t.py::test_b"]


def test_note_hung_names_the_started_unfinished_test_after_a_thread_kill(tmp_path, monkeypatch):
    monkeypatch.setattr(tlr, "_HUNG", [])
    events = tmp_path / "ev.jsonl"
    events.write_text(
        json.dumps({"k": "start", "id": "t.py::test_a", "t": 1}) + "\n"
        + json.dumps({"k": "done", "id": "t.py::test_a", "outcome": "passed", "dur": 0.1, "msg": ""}) + "\n"
        + json.dumps({"k": "start", "id": "t.py::test_hang", "t": 2}) + "\n", encoding="utf-8")
    tlr._note_hung("++++++++ Timeout ++++++++\nstack\n++++++++ Timeout ++++++++\n", str(events))
    assert tlr._HUNG == ["t.py::test_hang"]


def test_note_hung_ignores_ordinary_failures_and_a_timeout_free_run(tmp_path, monkeypatch):
    monkeypatch.setattr(tlr, "_HUNG", [])
    events = tmp_path / "ev.jsonl"
    events.write_text(
        json.dumps({"k": "start", "id": "t.py::test_a", "t": 1}) + "\n"
        + json.dumps({"k": "done", "id": "t.py::test_a", "outcome": "failed", "dur": 0.1, "msg": "assert 1 == 2"}) + "\n",
        encoding="utf-8")
    tlr._note_hung("FAILED t.py::test_a - assert 1 == 2\n", str(events))
    assert tlr._HUNG == []


def test_stamp_timeout_prefers_the_hung_node_over_the_progress_guess():
    result: dict = {"tests_run": 2}
    tlr._stamp_timeout(result, ltt.TIMEOUT_CAUSE_DEADLINE, "guess::node", 540.0, hung="real::hung")
    assert result[ltt.TIMEOUT_KEY]["hung_test"] == "real::hung"
    assert result[ltt.TIMEOUT_KEY]["node_in_progress"] == "real::hung"
    plain: dict = {}
    tlr._stamp_timeout(plain, ltt.TIMEOUT_CAUSE_DEADLINE, "guess::node", 540.0)
    assert "hung_test" not in plain[ltt.TIMEOUT_KEY]
    assert plain[ltt.TIMEOUT_KEY]["node_in_progress"] == "guess::node"


def test_dispatch_names_the_hung_test_in_the_judged_note():
    leg = {"status_after": "fail", "tests_run": 1, "tests_failed": 0, "failing": [],
           "timeout": {"cause": "per_test", "hung_test": "t.py::test_hang", "node_in_progress": "t.py::test_hang"}}
    tests = dtl._leg_tests(leg)
    assert tests["hung_test"] == "t.py::test_hang"
    verdict, _count, note = dtl._judge({"tests": tests, "record_path": "rec"})
    assert verdict == "REQUIRES_CHANGES"
    assert "t.py::test_hang" in note


def test_dispatch_judge_names_nothing_extra_without_a_hung_test():
    tests = dtl._leg_tests({"status_after": "fail", "tests_run": 1, "tests_failed": 1, "failing": ["a::b"]})
    assert "hung_test" not in tests
    assert "hung test" not in dtl._judge({"tests": tests, "record_path": "rec"})[2]


def test_dispatch_refusal_names_the_hung_test(monkeypatch, tmp_path):
    """A measured leg the matched-head recorder refuses to judge still names the hung node in the refusal."""
    from coordinator_core.ops.dispatch_emit import refire_noop

    leg = {"status_after": "fail", "tests_run": 0, "timeout": {"hung_test": "t.py::test_hang"},
           "measured_at": "2999-01-01T00:00:00+00:00"}
    plan = tmp_path / "plan.md"
    plan.write_text("---\nplan_id: pln-x\n---\n", encoding="utf-8")
    monkeypatch.setattr(dtl, "_committed_at", lambda root, sha: dtl.datetime(2000, 1, 1, tzinfo=dtl.timezone.utc))
    monkeypatch.setattr(dtl, "latest_tests_record", lambda *a, **k: None)
    monkeypatch.setattr(dtl, "_plan_test_targets", lambda *a, **k: ["t.py"])
    monkeypatch.setattr(dtl, "_plan_id", lambda p: "pln-x")
    monkeypatch.setattr(dtl, "_root", lambda params, repo_root: tmp_path)
    monkeypatch.setattr(dtl, "_record_matched_head_leg", lambda plan_file, result, root, targets: {"result": leg})
    monkeypatch.setattr(dtl, "_judge", lambda record: None)
    monkeypatch.setattr(refire_noop, "matched_head_leg", lambda *a, run_leg=None, record_verdict=None, **k: (
        record_verdict(run_leg(["t.py"])), {"ran": False, "reason": None})[1])
    monkeypatch.setattr(dtl, "_RUN_LEG", lambda root, plan_file, t: leg)
    with pytest.raises(dtl.CallerFacingValidationError) as raised:
        dtl._test_leg({"plan_path": str(plan), "run_base_sha": "a" * 40, "wait": True}, repo_root=tmp_path)
    assert "t.py::test_hang" in str(raised.value)


@pytest.fixture(scope="module")
def hung_leg(tmp_path_factory) -> dict:
    root = tmp_path_factory.mktemp("hangrepo")
    (root / "tests").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    (root / TARGET).write_text(_STUB, encoding="utf-8")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run([*git, "init", "-q"], check=True, creationflags=flags)
    git_setup.run([*git, "add", "-A"], check=True, creationflags=flags)
    git_setup.run([*git, "commit", "-q", "-m", "stub"], check=True, creationflags=flags)
    out = root / "leg.json"
    subprocess.run(
        [sys.executable, "-c", _RUNNER, "--repo-root", str(root), "--run-id", "per-test-timeout",
         "--budget-s", "120", "--out", str(out), "--", TARGET],
        cwd=str(root), env={**os.environ, "PYTHONPATH": str(REPO)}, capture_output=True, text=True, timeout=240,
        creationflags=flags,
    )
    return json.loads(out.read_text(encoding="utf-8"))


def test_a_test_sleeping_past_the_per_test_timeout_is_named_as_hung(hung_leg):
    block = hung_leg.get("timeout")
    assert isinstance(block, dict), f"no timeout block: {hung_leg.get('summary')}"
    assert block["hung_test"] == f"{TARGET}::test_hangs"
    assert block["node_in_progress"] == block["hung_test"]
    assert block["cause"] == tlr.TIMEOUT_CAUSE_PER_TEST
    assert hung_leg["status"] == "error"
    assert hung_leg["per_test_timeout"]["enforced"] is True
    assert hung_leg["elapsed_s"] < 100


def test_a_passing_leg_in_the_same_repo_names_no_hung_test(tmp_path):
    root = tmp_path
    (root / "tests").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(
        f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n', encoding="utf-8")
    (root / "tests/test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(root)]
    git_setup.run([*git, "init", "-q"], check=True, creationflags=flags)
    git_setup.run([*git, "add", "-A"], check=True, creationflags=flags)
    git_setup.run([*git, "commit", "-q", "-m", "stub"], check=True, creationflags=flags)
    out = root / "leg.json"
    subprocess.run(
        [sys.executable, "-c", _RUNNER, "--repo-root", str(root), "--run-id", "per-test-ok",
         "--budget-s", "120", "--out", str(out), "--", "tests/test_ok.py"],
        cwd=str(root), env={**os.environ, "PYTHONPATH": str(REPO)}, capture_output=True, text=True, timeout=240,
        creationflags=flags,
    )
    verdict = json.loads(out.read_text(encoding="utf-8"))
    assert "timeout" not in verdict
    assert verdict["status"] == "pass"


def test_a_sibling_launcher_of_this_install_is_probed_in_process(monkeypatch, tmp_path):
    sibling = tmp_path / "python3.exe"
    probed: list[str] = []
    monkeypatch.setattr(os.path, "dirname", lambda p: "same" if p in (str(sibling), os.path.realpath(sys.executable)) else "x")
    monkeypatch.setattr(rt, "_unimportable", lambda py, mods: probed.append(py) or [])
    monkeypatch.setattr(tlr, "_PLUGIN_GAP", [])
    assert tlr._timeout_flags(str(sibling)) == [f"--timeout={tlr.PER_TEST_TIMEOUT_S}"]
    assert probed == [sys.executable]


def test_pytest_env_overlays_the_child_environment_and_none_keeps_it(monkeypatch, tmp_path):
    seen: list[dict] = []

    def fake_run(argv, **kw):
        seen.append(kw["env"])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(tlr.subprocess, "run", fake_run)
    tlr._pytest(["tests/test_a.py"], str(tmp_path), 30.0, env={"LEG_BATCH_PROBE": "child-1"})
    tlr._pytest(["tests/test_a.py"], str(tmp_path), 30.0)
    assert seen[0]["LEG_BATCH_PROBE"] == "child-1"
    assert "LEG_BATCH_PROBE" not in seen[1]
