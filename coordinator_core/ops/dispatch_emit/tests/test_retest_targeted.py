"""retest_targeted writes a fresh verdict the landing gate accepts, and refuses to run with no test."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.ops.dispatch_emit import retest_targeted
from coordinator_core.testing.git_write import write_seen_by_git


@pytest.fixture(autouse=True)
def _ambient_spawn_depth_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    """A suite run by an engine spawner carries depth 1; these tests set their own depth."""
    from coordinator_core.testing import spawn_depth

    monkeypatch.delenv(spawn_depth.ENV_KEY, raising=False)
    monkeypatch.delenv(spawn_depth.COUNTED_KEY, raising=False)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_ID = "run-abc"


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture(scope="session")
def _repo_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    tpl = tmp_path_factory.mktemp("retest-tpl") / "repo"
    tpl.mkdir()
    _git(tpl, "init", "-q")
    _git(tpl, "config", "user.email", "t@example.invalid")
    _git(tpl, "config", "user.name", "t")
    (tpl / "test_a.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    _git(tpl, "add", "test_a.py")
    _git(tpl, "commit", "-q", "-m", "init")
    return tpl


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _repo_template) -> Path:
    import shutil

    root = tmp_path / "repo"
    shutil.copytree(_repo_template, root)
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")
    settings_home = tmp_path / "settings-home"
    settings_home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    return root


def _task_output(tmp_path: Path, baseline=None, **extra) -> Path:
    params = {
        "run_id": RUN_ID,
        "targeted_tests": {"status": "fail", "tests_failed": 1, "baseline": baseline},
        **extra,
    }
    out = tmp_path / "task.output"
    out.write_text(json.dumps({"next_action": {"params": params}}), encoding="utf-8")
    return out


def test_pass_writes_verdict_the_gate_accepts(repo, tmp_path: Path) -> None:
    (repo / "dirty.txt").write_text("x", encoding="utf-8")
    seen = []
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert rc == 0
    assert seen[0][-1] == "test_a.py"
    record = li.fresh_targeted_verdict(repo, RUN_ID)
    assert record is not None and record["status"] == "pass"
    assert record["tests"] == ["test_a.py"]
    assert set(record["covered"]) == {"test_a.py"}
    assert li.landing_test_gate(repo, {"targeted_tests": {"status": "fail", "baseline": None}}, RUN_ID)[1] == "pass-on-retest"


def test_fail_writes_status_fail_and_exits_1(repo, tmp_path: Path) -> None:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=_failing_run,
    )
    assert rc == 1
    assert li.fresh_targeted_verdict(repo, RUN_ID)["status"] == "fail"


def _failing_run(argv, cwd, *, log=None, append=False, **_kw) -> int:
    """A pytest session whose log names its failing node id."""
    if log is not None:
        with open(log, "ab" if append else "wb") as sink:
            sink.write(b"FAILED test_a.py::test_a - assert 0\n1 failed in 0.1s\n")
    return 1


def test_caused_node_ids_name_the_tests(repo, tmp_path: Path) -> None:
    out = _task_output(tmp_path, baseline={"caused": ["test_a.py::test_a"]})
    seen = []
    retest_targeted.main(
        ["--from-task-output", str(out), "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert seen and seen[0][-1] == "test_a.py"


def test_no_targeted_set_writes_stale_note(repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--repo-root", str(repo)],
        run=lambda argv, cwd, **_kw: pytest.fail("must not run"),
        spawn=lambda *a, **k: pytest.fail("must not spawn"),
    )
    assert rc == 0
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "stale" and "stale" in record["note"]
    assert "stale" in capsys.readouterr().out


def test_pathless_failure_reruns_recorded_targeted_set(repo, tmp_path: Path) -> None:
    out = _task_output(tmp_path)
    data = json.loads(out.read_text(encoding="utf-8"))
    data["next_action"]["params"]["targeted_tests"]["tests"] = ["test_a.py::test_a"]
    out.write_text(json.dumps(data), encoding="utf-8")
    seen = []
    rc = retest_targeted.main(
        ["--from-task-output", str(out), "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert rc == 0 and seen[0][-1] == "test_a.py"
    assert li.fresh_targeted_verdict(repo, RUN_ID)["status"] == "pass"


@pytest.mark.parametrize("value", ["test_a.py test_b.py", "test_a.py,test_b.py", "test_a.py, test_b.py"])
def test_combined_tests_value_is_split_into_paths(repo, tmp_path: Path, value) -> None:
    (repo / "test_b.py").write_text("def test_b():\n    pass\n", encoding="utf-8")
    seen = []
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", value, "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert rc == 0 and seen[0][-2:] == ["test_a.py", "test_b.py"]
    assert li.fresh_targeted_verdict(repo, RUN_ID)["tests"] == ["test_a.py", "test_b.py"]


def test_missing_target_is_dropped_with_a_note_and_the_rest_runs(repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    seen = []
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py,nope.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert rc == 0 and seen[0][-1] == "test_a.py" and "nope.py" not in seen[0]
    assert "nope.py" in capsys.readouterr().err
    record = li.fresh_targeted_verdict(repo, RUN_ID)
    assert record["status"] == "pass" and record["tests"] == ["test_a.py"]
    assert record["dropped"] == ["nope.py"] and "nope.py" in record["note"]


def test_all_targets_missing_records_no_tests_not_error(repo, tmp_path: Path) -> None:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "nope.py", "--repo-root", str(repo)],
        run=lambda argv, cwd, **_kw: pytest.fail("must not run"),
        spawn=lambda *a, **k: pytest.fail("must not spawn"),
    )
    assert rc == 0
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "no-tests" and record["tests_run"] == 0
    assert record["dropped"] == ["nope.py"] and "nope.py" in record["note"]


def test_run_pass_drops_an_absent_path_so_it_never_sinks_the_batch(repo, tmp_path: Path) -> None:
    seen = []
    status, _reason, codes, _used = retest_targeted._run_pass(
        lambda argv, cwd, **_kw: seen.append(argv) or 0,
        repo, ["test_a.py", "deleted_test.py"], tmp_path / "pass.log", time.monotonic() + 60,
    )
    assert status == "pass" and codes == [0]
    assert seen[0][-1] == "test_a.py" and "deleted_test.py" not in seen[0]


def test_run_pass_with_only_absent_paths_records_no_tests_and_never_launches(repo, tmp_path: Path) -> None:
    status, reason, _codes, _used = retest_targeted._run_pass(
        lambda *a, **k: pytest.fail("must not run"),
        repo, ["deleted_test.py"], tmp_path / "pass.log", time.monotonic() + 60,
    )
    assert status == retest_targeted.NO_TESTS_STATUS and "deleted_test.py" in reason


def test_launcher_collecting_nothing_records_no_tests(repo, tmp_path: Path) -> None:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: 5,
    )
    assert rc == 0
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "no-tests" and record["tests_run"] == 0 and "test_a.py" in record["reason"]


def test_marker_filter_is_stripped_so_a_named_cadence_file_runs(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "test_slow.py").write_text(
        "import pytest\n\n@pytest.mark.cadence\ndef test_slow():\n    pass\n", encoding="utf-8")
    (repo / "pytest.ini").write_text("[pytest]\nmarkers = cadence\n", encoding="utf-8")
    (Path(repo) / "coordinator.local.md").write_text(
        "---\nfast_test_cmd: \"python3 -m pytest -q -m 'not cadence'\"\n---\n", encoding="utf-8")
    monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD", raising=False)
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_slow.py", "--repo-root", str(repo), "--detached-child"],
    )
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert rc == 0 and record["status"] == "pass"


def test_strip_drops_marker_filter_in_both_spellings(repo) -> None:
    argv = retest_targeted._strip_collection_roots(repo, "python -m pytest -m 'not cadence' -mfoo -q --maxprocesses=7")
    assert argv == ["python", "-m", "pytest", "-q", "--maxprocesses=7"]


def test_failed_record_carries_node_ids_from_the_log(repo, tmp_path: Path) -> None:
    def run(argv, cwd, *, log=None, **_kw) -> int:
        log.write_text("FAILED test_a.py::test_a - assert 0\n", encoding="utf-8")
        return 1

    retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=run,
    )
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "fail" and record[li.FAILED_TESTS_PARAM] == ["test_a.py::test_a"] and record["head"]


def test_dirty_paths_reads_untracked_and_modified(repo) -> None:
    (repo / "new.txt").write_text("x", encoding="utf-8")
    (repo / "test_a.py").write_text("changed\n", encoding="utf-8")
    assert sorted(retest_targeted.dirty_paths(repo)) == ["new.txt", "test_a.py"]


def test_covered_drops_unrelated_untracked_keeps_tracked_edits_and_new_modules(repo, tmp_path: Path) -> None:
    (repo / ".salvage-staged-embed").mkdir()
    (repo / ".salvage-staged-embed" / "x.py").write_text("x", encoding="utf-8")
    (repo / "notes.txt").write_text("x", encoding="utf-8")
    (repo / "newmod.py").write_text("y = 1\n", encoding="utf-8")
    (repo / "test_a.py").write_text("def test_a():\n    assert True\n", encoding="utf-8")
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: 0,
    )
    assert rc == 0
    record = li.fresh_targeted_verdict(repo, RUN_ID)
    assert set(record["covered"]) == {"test_a.py", "newmod.py"}


def test_covered_excludes_plan_evidence_sidecar_tracked_or_new(repo) -> None:
    (repo / "docs" / "plans").mkdir(parents=True)
    tracked = repo / "docs" / "plans" / "p.evidence.yaml"
    tracked.write_text("a: 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "e")
    write_seen_by_git(tracked, "a: 2\n")
    write_seen_by_git(repo / "docs" / "plans" / "q.evidence.yaml", "b: 1\n")
    write_seen_by_git(repo / "test_a.py", "changed\n")
    assert retest_targeted.covering_dirty_paths(repo) == ["test_a.py"]


def _declare(repo: Path, **keys: str) -> None:
    keys = {"targeted_test_python": f'"{Path(sys.executable).as_posix()}"', **keys}
    body = "".join(f"{k}: {v}\n" for k, v in keys.items())
    (repo / "coordinator.local.md").write_text(f"---\n{body}---\n", encoding="utf-8")


def test_declared_launcher_outranks_fast_test_cmd(repo, tmp_path: Path) -> None:
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.py").write_text("", encoding="utf-8")
    _declare(repo, targeted_test_launcher="scripts/run.py --tier targeted", fast_test_cmd="scripts/tier.py --tier sufficient")
    seen = []
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert rc == 0
    assert seen[0][1:] == ["scripts/run.py", "--tier", "targeted", "test_a.py"]
    assert "sufficient" not in " ".join(seen[0])


def test_nonzero_launcher_exit_other_than_test_failure_records_error_with_reason(repo, tmp_path: Path) -> None:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: 126,
    )
    assert rc == 2
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "error" and "126" in record["reason"]


def _exit4(stderr: str):
    def run(argv, cwd, *, log, append: bool = False, **_kw) -> int:
        with open(log, "a" if append else "w", encoding="utf-8") as fh:
            fh.write(stderr)
        return 4
    return run


def _retest_reason(repo, tmp_path, run) -> str:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=run,
    )
    assert rc == 2
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "error"
    return record["reason"]


def test_exit4_unrecognized_timeout_is_a_provisioning_defect_naming_the_pip_line(repo, tmp_path: Path) -> None:
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[project.optional-dependencies]\ntest = ["pytest>=9.1", "pytest-timeout>=2.3"]\n',
        encoding="utf-8")
    reason = _retest_reason(repo, tmp_path, _exit4(
        "ERROR: usage: pytest [options]\npytest: error: unrecognized arguments: --timeout=300\n"))
    assert "provisioning defect" in reason
    assert 'pip install "pytest-timeout>=2.3"' in reason
    assert "no test results" not in reason


def test_exit4_unrecognized_timeout_without_pyproject_names_bare_plugin(repo, tmp_path: Path) -> None:
    reason = _retest_reason(repo, tmp_path, _exit4("pytest: error: unrecognized arguments: --timeout=300\n"))
    assert 'pip install "pytest-timeout"' in reason


def test_exit4_unrecognized_numprocesses_names_xdist_alongside_timeout(repo, tmp_path: Path) -> None:
    reason = _retest_reason(repo, tmp_path, _exit4(
        "pytest: error: unrecognized arguments: --timeout=300 -n 4 --dist=loadfile\n"))
    assert 'pip install "pytest-timeout" "pytest-xdist"' in reason


def test_exit4_other_unrecognized_option_stays_a_crashed_launcher(repo, tmp_path: Path) -> None:
    reason = _retest_reason(repo, tmp_path, _exit4("pytest: error: unrecognized arguments: --bogus\n"))
    assert "provisioning defect" not in reason and "no test results" in reason


def test_exit4_without_unrecognized_output_stays_a_crashed_launcher(repo, tmp_path: Path) -> None:
    reason = _retest_reason(repo, tmp_path, _exit4("ERROR: file or directory not found\n"))
    assert "provisioning defect" not in reason and "exited 4" in reason


def test_undeclared_launcher_file_records_error(repo, tmp_path: Path) -> None:
    _declare(repo, targeted_test_launcher="scripts/missing.py")
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: pytest.fail("must not run"),
    )
    assert rc == 2
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "error" and "missing.py" in record["reason"]


def test_node_id_passes_through_and_covered_names_the_file(repo, tmp_path: Path) -> None:
    seen = []
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py::test_a", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert rc == 0
    assert seen[0][-1] == "test_a.py::test_a"
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["covered"]["test_a.py"] != "absent"
    assert not any("::" in k for k in record["covered"])
    assert li.fresh_targeted_verdict(repo, RUN_ID) is not None


def test_gate_on_error_record_says_rerun_retest_not_failed_tests(repo, tmp_path: Path) -> None:
    from coordinator_core.git.git_state import head_sha

    record = {"run_id": RUN_ID, "head": head_sha(repo), "tests": ["test_a.py"], "covered": {}, "status": "error",
              "reason": "launcher denied"}
    path = li.fresh_verdict_path(repo, RUN_ID)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    findings, check = li.landing_test_gate(repo, {"targeted_tests": {"status": "fail", "baseline": None}}, RUN_ID)
    assert check == "failed"
    assert "launcher denied" in findings[0].detail and "--retest-targeted" in findings[0].detail
    assert "pass params" not in findings[0].detail


def test_gate_fresh_fail_record_honours_failed_tests_param(repo, tmp_path: Path) -> None:
    from coordinator_core.git.git_state import head_sha

    record = {"run_id": RUN_ID, "head": head_sha(repo), "tests": ["test_a.py"], "covered": {}, "status": "fail"}
    path = li.fresh_verdict_path(repo, RUN_ID)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    findings, check = li.landing_test_gate(repo, {"failed_tests": ["test_a.py::test_a"]}, RUN_ID)
    assert check == "unknown-only"
    assert list(findings) == []
    assert findings.unknown_ids == ["test_a.py::test_a"]


@pytest.mark.parametrize(
    "script_path",
    ["scratch/warp/run-x/wf/run-x.workflow.js", "scratch\\warp\\run-x\\wf\\run-x.workflow.js"],
)
def test_run_id_from_script_stem_drops_workflow_suffix(script_path) -> None:
    assert retest_targeted._run_id_of({"script_path": script_path}) == "run-x"
    assert retest_targeted._run_id_of({"script_path": script_path, "run_id": "real"}) == "real"


def test_record_without_run_id_is_keyed_by_the_real_run_id(repo, tmp_path: Path) -> None:
    params = {"script_path": "s/run-x.workflow.js", "targeted_tests": {"status": "fail", "baseline": None}}
    out = tmp_path / "task.output"
    out.write_text(json.dumps({"next_action": {"params": params}}), encoding="utf-8")
    rc = retest_targeted.main(
        ["--from-task-output", str(out), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
    )
    assert rc == 0
    rec = json.loads(li.fresh_verdict_path(repo, "run-x").read_text(encoding="utf-8"))
    assert rec["run_id"] == "run-x"
    assert [p.name for p in li.fresh_verdict_path(repo, "run-x").parent.glob("*.json")] == ["run-x.json"]


@pytest.mark.parametrize("run_id", ["../escape", "a/b", ".."])
def test_unsafe_run_id_refuses_before_any_write(repo, tmp_path: Path, run_id) -> None:
    params = {"run_id": run_id, "script_path": "x/y", "targeted_tests": {"status": "fail", "baseline": None}}
    out = tmp_path / "task.output"
    out.write_text(json.dumps({"next_action": {"params": params}}), encoding="utf-8")
    rc = retest_targeted.main(
        ["--from-task-output", str(out), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: pytest.fail("must not run"),
    )
    assert rc == 2
    assert not (repo / li.RETEST_DIR).exists() and not (tmp_path / "escape.json").exists()


@pytest.mark.parametrize("test_path", ["../outside.py", "../../x.py::t"])
def test_test_path_escaping_the_repo_refuses_without_running(repo, tmp_path: Path, test_path) -> None:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", test_path, "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: pytest.fail("must not run"),
    )
    assert rc == 2


def _launcher(repo: Path, body: str) -> None:
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "run.py").write_text(body, encoding="utf-8")
    _declare(repo, targeted_test_launcher="scripts/run.py")


def _real_args(tmp_path: Path, repo: Path) -> list[str]:
    return ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"]


@pytest.mark.deliberate_wall_clock(reason="the launcher hangs; the bound must end it")
def test_hung_launcher_ends_as_error_verdict_within_the_bound(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    monkeypatch.setattr(retest_targeted, "RETEST_CHILD_TIMEOUT_SECS", 1.0)
    _launcher(repo, "import time\ntime.sleep(60)\n")
    start = time.monotonic()
    rc = retest_targeted.main(_real_args(tmp_path, repo))
    assert time.monotonic() - start < 20
    assert rc == 2
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "error" and "launcher exceeded 1s" in record["reason"]


def test_launcher_that_reads_stdin_returns_at_once(repo, tmp_path: Path) -> None:
    _launcher(repo, "import sys\nsys.stdin.read()\n")
    assert retest_targeted.main(_real_args(tmp_path, repo)) == 0


def test_verdict_log_holds_the_childs_output(repo, tmp_path: Path) -> None:
    _launcher(repo, "import sys\nprint('out-marker')\nprint('err-marker', file=sys.stderr)\n")
    assert retest_targeted.main(_real_args(tmp_path, repo)) == 0
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert Path(record["log"]) == li.fresh_verdict_path(repo, RUN_ID).with_suffix(".log")
    text = Path(record["log"]).read_text(encoding="utf-8")
    assert "out-marker" in text and "err-marker" in text


def test_fast_test_cmd_roots_are_dropped_and_only_targets_run(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for d in ("roots_a", "roots_b"):
        (repo / d).mkdir()
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "python -m pytest -q roots_a roots_b")
    seen = []
    rc = retest_targeted.main(_real_args(tmp_path, repo), run=lambda argv, cwd, **_kw: seen.append(argv) or 0)
    assert rc == 0
    assert seen[0][1:] == ["-m", "pytest", "-q", "test_a.py"]


def _two_roots(repo: Path, targets: str) -> list[str]:
    for d, name in (("rootx", "X"), ("rooty", "Y")):
        (repo / d).mkdir()
        (repo / d / "conftest.py").write_text(f"class Fake{name}:\n    pass\n", encoding="utf-8")
        (repo / d / f"test_{d}.py").write_text(
            f"from conftest import Fake{name}\n\ndef test_it():\n    assert Fake{name}\n", encoding="utf-8")
    return ["--tests", targets]


def _run_two_roots(repo, tmp_path):
    args = _two_roots(repo, "rootx/test_rootx.py,rooty/test_rooty.py")
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), *args, "--repo-root", str(repo), "--detached-child"])
    return rc, json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))


def test_two_test_roots_run_in_separate_sessions_and_pass(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "python -m pytest -q -p no:cacheprovider")
    rc, record = _run_two_roots(repo, tmp_path)
    assert rc == 0 and record["status"] == "pass", record


def test_runner_tier_option_is_dropped_so_no_default_collection_is_added(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run-tests.py").write_text(
        "import sys, pytest\n"
        "a = sys.argv[1:]\n"
        "if '--tier' in a:\n"
        "    i = a.index('--tier'); del a[i:i + 2]; a.append('tests')\n"
        "sys.exit(pytest.main(['-q', '-p', 'no:cacheprovider', *a]))\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "conftest.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_default.py").write_text("def test_default():\n    assert False\n", encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "python scripts/run-tests.py --tier fast")
    # The runner child sits in a capped job; OpenBLAS sizes per-thread buffers by core count.
    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "1")
    rc, record = _run_two_roots(repo, tmp_path)
    assert rc == 0 and record["status"] == "pass", record


def test_scopes_split_one_command_per_conftest_root(repo) -> None:
    _two_roots(repo, "")
    _base, groups = retest_targeted._launch_plan(repo, ["rootx/test_rootx.py", "rooty/test_rooty.py", "test_a.py"])
    assert [g[-1] for g in groups] == ["rootx/test_rootx.py", "rooty/test_rooty.py", "test_a.py"]


def test_runner_script_survives_root_stripping(repo) -> None:
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run-tests.py").write_text("", encoding="utf-8")
    argv = retest_targeted._strip_collection_roots(repo, "python3 scripts/run-tests.py --tier fast")
    assert argv == ["python3", "scripts/run-tests.py", "--tier", "fast"]
    (repo / "roots_a").mkdir()
    assert retest_targeted._strip_collection_roots(repo, "pytest roots_a -q") == ["pytest", "-q"]


def test_option_values_survive_root_stripping(repo) -> None:
    (repo / "roots_a").mkdir()
    (repo / "setup.cfg").write_text("", encoding="utf-8")
    argv = retest_targeted._strip_collection_roots(
        repo, "python -m pytest --rootdir . -c setup.cfg roots_a"
    )
    assert argv == ["python", "-m", "pytest", "--rootdir", ".", "-c", "setup.cfg"]


def _warm_args(tmp_path: Path, repo: Path) -> list[str]:
    return _real_args(tmp_path, repo)[:-1]


def _no_launch(monkeypatch) -> None:
    monkeypatch.setattr(retest_targeted, "_launch_plan", lambda *a, **k: pytest.fail("warm path must not launch"))


def test_warm_entry_records_running_and_spawns_without_launching(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from coordinator_core.ops import invoke_from_argv

    _no_launch(monkeypatch)
    spawned = []
    ran = []
    rc = retest_targeted.main(
        _warm_args(tmp_path, repo),
        run=lambda *a, **k: ran.append(a),
        spawn=lambda *a, **k: spawned.append(a) or True,
    )
    assert rc == 0 and not ran
    argv = spawned[0]
    assert argv[1] == str(Path(retest_targeted.__file__).resolve())
    assert "--detached-child" in argv[2] and argv[2][argv[2].index("--repo-root") + 1] == str(repo)
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == li.RETEST_RUNNING and record["tests"] == ["test_a.py"]
    assert record["deadline"] > record["at"] and record["log"].endswith(f"{RUN_ID}.log")

    li.fresh_verdict_path(repo, RUN_ID).unlink()
    monkeypatch.setattr(retest_targeted, "spawn_detached", lambda *a, **k: True)
    before = time.process_time()
    result = invoke_from_argv._run_entrypoint(
        "emit-dispatch-workflow", ["--retest-targeted", *_warm_args(tmp_path, repo)], str(repo),
    )
    assert time.process_time() - before < 0.5
    assert result["exit_code"] == 0
    assert json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))["status"] == "running"


def test_failed_spawn_overwrites_running_with_error(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_launch(monkeypatch)
    rc = retest_targeted.main(_warm_args(tmp_path, repo), spawn=lambda *a, **k: False)
    assert rc == 2
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["status"] == "error" and "failed to spawn" in record["reason"]


def test_second_call_while_running_exits_3_without_spawning(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_launch(monkeypatch)
    assert retest_targeted.main(_warm_args(tmp_path, repo), spawn=lambda *a, **k: True) == 0
    rc = retest_targeted.main(_warm_args(tmp_path, repo), spawn=lambda *a, **k: pytest.fail("must not spawn"))
    assert rc == 3


def test_second_call_past_deadline_respawns(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_launch(monkeypatch)
    assert retest_targeted.main(_warm_args(tmp_path, repo), spawn=lambda *a, **k: True) == 0
    path = li.fresh_verdict_path(repo, RUN_ID)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["deadline"] = "2000-01-01T00:00:00+00:00"
    path.write_text(json.dumps(record), encoding="utf-8")
    spawned = []
    assert retest_targeted.main(_warm_args(tmp_path, repo), spawn=lambda *a, **k: spawned.append(a) or True) == 0
    assert spawned


def _params_file(repo: Path, **extra) -> Path:
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import params_path

    path = params_path(repo, RUN_ID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": RUN_ID, "run_token": "t", "script_path": "s.mjs", **extra}), encoding="utf-8")
    return path


def test_params_file_input_writes_the_verdict_the_gate_accepts(repo) -> None:
    seen = []
    rc = retest_targeted.main(
        ["--params-file", str(_params_file(repo)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert rc == 0 and seen[0][-1] == "test_a.py"
    assert li.fresh_targeted_verdict(repo, RUN_ID)["status"] == "pass"


def test_params_file_naming_a_task_output_expands_it_and_the_file_keys_win(repo, tmp_path: Path) -> None:
    out = _task_output(tmp_path)
    data = json.loads(out.read_text(encoding="utf-8"))
    data["next_action"]["params"]["targeted_tests"]["tests"] = ["test_a.py::test_a"]
    out.write_text(json.dumps(data), encoding="utf-8")
    seen = []
    rc = retest_targeted.main(
        ["--params-file", str(_params_file(repo, task_output_path=str(out), run_id="other-run")), "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
    )
    assert rc == 0 and seen[0][-1] == "test_a.py"
    assert li.fresh_verdict_path(repo, "other-run").exists() and not li.fresh_verdict_path(repo, RUN_ID).exists()


def test_absent_params_file_exits_2_naming_its_writer_and_writes_no_record(repo, capsys: pytest.CaptureFixture[str]) -> None:
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import params_path

    missing = params_path(repo, RUN_ID)
    rc = retest_targeted.main(
        ["--params-file", str(missing), "--tests", "test_a.py", "--repo-root", str(repo)],
        spawn=lambda *a, **k: pytest.fail("must not spawn"),
    )
    err = capsys.readouterr().err.strip()
    assert rc == 2 and "was never written" in err and len(err.splitlines()) == 1
    assert not li.fresh_verdict_path(repo, RUN_ID).exists()


def test_unreadable_params_file_exits_2_without_a_traceback(repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "params.json"
    bad.write_text("[1]", encoding="utf-8")
    rc = retest_targeted.main(["--params-file", str(bad), "--repo-root", str(repo)])
    assert rc == 2 and "does not hold a JSON object" in capsys.readouterr().err
    bad.write_text("{nope", encoding="utf-8")
    assert retest_targeted.main(["--params-file", str(bad), "--repo-root", str(repo)]) == 2


def test_both_inputs_or_neither_is_a_usage_error(repo, tmp_path: Path) -> None:
    for argv in (["--from-task-output", str(_task_output(tmp_path)), "--params-file", str(_params_file(repo))], []):
        with pytest.raises(SystemExit) as exc:
            retest_targeted.main(argv)
        assert exc.value.code == 2


def test_the_poll_line_and_child_argv_carry_the_params_file_flag(repo, capsys: pytest.CaptureFixture[str]) -> None:
    params = _params_file(repo)
    spawned = []
    args = ["--params-file", str(params), "--tests", "test_a.py", "--repo-root", str(repo)]
    assert retest_targeted.main(args, spawn=lambda *a, **k: spawned.append(a) or True) == 0
    assert f"--poll --params-file {params}" in capsys.readouterr().out.replace("\\\\", "\\")
    child = spawned[0][2]
    assert child[child.index("--params-file") + 1] == str(params.resolve()) and "--from-task-output" not in child
    assert retest_targeted.main([*args, "--poll"]) == 3


def _poll_exit(repo, tmp_path, record) -> int:
    path = li.fresh_verdict_path(repo, RUN_ID)
    if record is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
    before = path.read_bytes() if path.exists() else None
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--repo-root", str(repo), "--poll"],
        spawn=lambda *a, **k: pytest.fail("poll must not spawn"),
    )
    assert (path.read_bytes() if path.exists() else None) == before
    return rc


def test_poll_exit_codes(repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from datetime import datetime, timedelta, timezone

    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    assert _poll_exit(repo, tmp_path, None) == 2
    assert _poll_exit(repo, tmp_path, {"status": "running", "deadline": future}) == 3
    assert _poll_exit(repo, tmp_path, {"status": "running", "deadline": past}) == 2
    assert "abandoned past deadline" in capsys.readouterr().out
    assert _poll_exit(repo, tmp_path, {"status": "pass"}) == 0
    assert _poll_exit(repo, tmp_path, {"status": "fail"}) == 1
    assert _poll_exit(repo, tmp_path, {"status": "error", "reason": "x"}) == 2
    assert _poll_exit(repo, tmp_path, {"status": "stale"}) == 2


def test_retest_abandoned_is_the_one_deadline_rule() -> None:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    assert not retest_targeted.retest_abandoned({"deadline": (now + timedelta(hours=1)).isoformat()})
    assert retest_targeted.retest_abandoned({"deadline": (now - timedelta(seconds=1)).isoformat()})
    assert retest_targeted.retest_abandoned({}) and retest_targeted.retest_abandoned({"deadline": "junk"})
    from coordinator_core.ops.dispatch_emit import landing_retest

    assert landing_retest.RETEST_ABANDONED == "retest-abandoned"


def test_poll_wait_blocks_until_the_verdict_then_returns_its_code(
    repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import datetime, timedelta, timezone

    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    path = li.fresh_verdict_path(repo, RUN_ID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"status": "running", "deadline": future}), encoding="utf-8")
    sleeps: list[float] = []

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        if len(sleeps) == 2:
            path.write_text(json.dumps({"status": "pass"}), encoding="utf-8")

    monkeypatch.setattr(retest_targeted.time, "sleep", fake_sleep)
    args = ["--from-task-output", str(_task_output(tmp_path)), "--repo-root", str(repo), "--poll", "--wait"]
    assert retest_targeted.main(args, wait_budget_secs=None) == 0
    assert sleeps == [0.5, 0.5]

    path.write_text(json.dumps({"status": "running", "deadline": future}), encoding="utf-8")
    sleeps.clear()

    def abandon(secs: float) -> None:
        path.write_text(json.dumps({"status": "running", "deadline": "2000-01-01T00:00:00+00:00"}), encoding="utf-8")

    monkeypatch.setattr(retest_targeted.time, "sleep", abandon)
    assert retest_targeted.main(args, wait_budget_secs=None) == 2
    assert "retest-abandoned" in capsys.readouterr().out

    path.write_text(json.dumps({"status": "fail"}), encoding="utf-8")
    monkeypatch.setattr(retest_targeted.time, "sleep", lambda s: pytest.fail("terminal verdict must not sleep"))
    assert retest_targeted.main(args) == 1


def test_warm_poll_wait_issues_bounded_polls_and_returns_running(
    repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timedelta, timezone

    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    path = li.fresh_verdict_path(repo, RUN_ID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"status": "running", "deadline": future}), encoding="utf-8")
    clock = [0.0]
    sleeps: list[float] = []

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        clock[0] += secs

    monkeypatch.setattr(retest_targeted.time, "sleep", fake_sleep)
    monkeypatch.setattr(retest_targeted.time, "monotonic", lambda: clock[0])
    args = ["--from-task-output", str(_task_output(tmp_path)), "--repo-root", str(repo), "--poll", "--wait"]

    assert retest_targeted.main(args) == 3
    assert sleeps and max(sleeps) <= retest_targeted.WARM_WAIT_BUDGET_SECS
    assert sum(sleeps) <= retest_targeted.WARM_WAIT_BUDGET_SECS

    path.write_text(json.dumps({"status": "pass"}), encoding="utf-8")
    sleeps.clear()
    assert retest_targeted.main(args) == 0 and sleeps == []


@pytest.mark.parametrize("cmd, expected", [
    ("py -3 scripts/run-tests.py --tier fast", ["py", "-3", "scripts/run-tests.py", "--tier", "fast"]),
    ("uv run scripts/x.py -q", ["uv", "run", "scripts/x.py", "-q"]),
    ("pytest.exe -q roots_a", ["pytest.exe", "-q"]),
    ("py.test.exe -m 'not cadence' roots_a", ["py.test.exe"]),
    ("python -m pytest -q roots_a", ["python", "-m", "pytest", "-q"]),
    ("uv run pytest roots_a -q", ["uv", "run", "pytest", "-q"]),
])
def test_launcher_shapes_keep_the_runner_script_and_treat_pytest_exe_as_pytest(repo, cmd, expected) -> None:
    (repo / "scripts").mkdir()
    for name in ("run-tests.py", "x.py"):
        (repo / "scripts" / name).write_text("", encoding="utf-8")
    (repo / "roots_a").mkdir()
    assert retest_targeted._strip_collection_roots(repo, cmd) == expected


def _two_conftest_launcher(repo: Path) -> None:
    _two_roots(repo, "")
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "run.py").write_text("", encoding="utf-8")
    _declare(repo, targeted_test_launcher="scripts/run.py")


def test_declared_launcher_runs_once_with_all_ids_when_scopes_do_not_conflict(repo) -> None:
    (repo / "sub").mkdir()
    (repo / "sub" / "test_s.py").write_text("def test_s():\n    pass\n", encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.py").write_text("", encoding="utf-8")
    _declare(repo, targeted_test_launcher="scripts/run.py")
    _base, groups = retest_targeted._launch_plan(repo, ["test_a.py", "sub/test_s.py"])
    assert groups == [["test_a.py", "sub/test_s.py"]]


def test_declared_launcher_splits_only_when_conftests_collide(repo) -> None:
    _two_conftest_launcher(repo)
    _base, groups = retest_targeted._launch_plan(repo, ["rootx/test_rootx.py", "rooty/test_rooty.py"])
    assert [g[-1] for g in groups] == ["rootx/test_rootx.py", "rooty/test_rooty.py"]


def _one_conftest_sub(repo: Path) -> None:
    (repo / "sub").mkdir()
    (repo / "sub" / "conftest.py").write_text("", encoding="utf-8")
    (repo / "sub" / "test_s.py").write_text("def test_s():\n    pass\n", encoding="utf-8")


def _main_calls(repo, tmp_path, tests):
    calls = []
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", tests, "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: calls.append(argv) or 0)
    return rc, calls


def test_main_runs_one_session_when_scopes_do_not_conflict(repo, tmp_path: Path) -> None:
    _one_conftest_sub(repo)
    rc, calls = _main_calls(repo, tmp_path, "test_a.py,sub/test_s.py")
    assert rc == 0 and len(calls) == 1
    assert calls[0][-2:] == ["test_a.py", "sub/test_s.py"]


def test_main_declared_launcher_runs_one_session_when_scopes_do_not_conflict(repo, tmp_path: Path) -> None:
    _one_conftest_sub(repo)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.py").write_text("", encoding="utf-8")
    _declare(repo, targeted_test_launcher="scripts/run.py")
    rc, calls = _main_calls(repo, tmp_path, "test_a.py,sub/test_s.py")
    assert rc == 0 and len(calls) == 1
    assert calls[0][-2:] == ["test_a.py", "sub/test_s.py"]


def test_main_conflicting_scopes_run_one_session_per_scope(repo, tmp_path: Path) -> None:
    _two_roots(repo, "")
    rc, calls = _main_calls(repo, tmp_path, "rootx/test_rootx.py,rooty/test_rooty.py,test_a.py")
    assert rc == 0 and len(calls) == 3
    assert [c[-1] for c in calls] == ["rootx/test_rootx.py", "rooty/test_rooty.py", "test_a.py"]


@pytest.mark.parametrize("conflicting", [False, True])
def test_launch_plan_fast_cmd_keep_tier_changes_base_only(repo, monkeypatch: pytest.MonkeyPatch, conflicting) -> None:
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "python scripts/run-tests.py --tier fast")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run-tests.py").write_text("", encoding="utf-8")
    if conflicting:
        _two_roots(repo, "")
        tests = ["rootx/test_rootx.py", "rooty/test_rooty.py", "test_a.py"]
    else:
        _one_conftest_sub(repo)
        tests = ["test_a.py", "sub/test_s.py"]
    dropped = retest_targeted._launch_plan(repo, tests)
    kept = retest_targeted._launch_plan(repo, tests, keep_tier=True)
    assert "--tier" in kept[0] and "--tier" not in dropped[0]
    assert kept[1] == dropped[1]
    assert len(dropped[1]) == (3 if conflicting else 1)


def _distinct_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    from coordinator_core.ops.dispatch_emit import interpreter_pin as ti

    fake = tmp_path / "pinbin" / "py"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(ti, "_imports_pytest", lambda cmd: True)
    return fake.as_posix()


def test_launch_plan_foreign_unresolved_or_absent_pin_returns_the_defect_never_the_engine_interpreter(repo, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_path_python", lambda name: None)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.py").write_text("", encoding="utf-8")
    for keys in ({"targeted_test_python": '"machine-local:no.such.key.c2"'}, {}):
        _declare(repo, targeted_test_launcher="scripts/run.py -q", **keys)
        if not keys:
            (repo / "coordinator.local.md").write_text("---\ntargeted_test_launcher: scripts/run.py -q\n---\n", encoding="utf-8")
        plan = retest_targeted._launch_plan(repo, ["test_a.py"])
        assert isinstance(plan, str) and "interpreter-pin-defect" in plan and "targeted_test_python" in plan


def test_launch_plan_foreign_launcher_arm_runs_under_the_distinct_pin(repo, tmp_path, monkeypatch) -> None:
    pin = _distinct_pin(tmp_path, monkeypatch)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.py").write_text("", encoding="utf-8")
    _declare(repo, targeted_test_launcher="scripts/run.py -q", targeted_test_python=f'"{pin}"')
    base, _groups = retest_targeted._launch_plan(repo, ["test_a.py"])
    assert base[0] == pin != sys.executable


def test_launch_plan_foreign_fast_cmd_bare_python_becomes_the_pin_or_the_defect(repo, tmp_path, monkeypatch) -> None:
    pin = _distinct_pin(tmp_path, monkeypatch)
    monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD")
    _declare(repo, fast_test_cmd='"python -m pytest -q"', targeted_test_python=f'"{pin}"')
    base, _groups = retest_targeted._launch_plan(repo, ["test_a.py"])
    assert base[:3] == [pin, "-m", "pytest"]
    _declare(repo, fast_test_cmd='"python -m pytest -q"', targeted_test_python='"machine-local:no.such.key.c2"')
    plan = retest_targeted._launch_plan(repo, ["test_a.py"])
    assert isinstance(plan, str) and "interpreter-pin-defect" in plan
    (repo / "coordinator.local.md").write_text('---\nfast_test_cmd: "python -m pytest -q"\n---\n', encoding="utf-8")
    from coordinator_core.ops.dispatch_emit import interpreter_pin

    monkeypatch.setattr(interpreter_pin, "_path_python", lambda name: f"/path/{name}")
    monkeypatch.setattr(interpreter_pin, "_imports_pytest", lambda cmd: True)
    base, _groups = retest_targeted._launch_plan(repo, ["test_a.py"])
    assert base[:3] == ["/path/python", "-m", "pytest"]


def test_launch_plan_of_an_isolated_export_resolves_pin_and_foreignness_from_the_config_root(repo, tmp_path, monkeypatch) -> None:
    export = repo / "scratch" / "warp" / "run1" / "export"
    (export / "scripts").mkdir(parents=True)
    (export / "scripts" / "run.py").write_text("", encoding="utf-8")
    (repo / "coordinator_core").mkdir()
    _declare(repo, targeted_test_launcher="scripts/run.py -q", targeted_test_python='"machine-local:no.such.key.c2"')
    base, _groups = retest_targeted._launch_plan(export, ["test_a.py"])
    assert base[0] == sys.executable
    (repo / "coordinator_core").rmdir()
    plan = retest_targeted._launch_plan(export, ["test_a.py"])
    assert isinstance(plan, str) and "interpreter-pin-defect" in plan


def test_launch_plan_unresolved_declared_launcher_returns_reason(repo) -> None:
    _declare(repo, targeted_test_launcher="scripts/missing.py")
    assert isinstance(retest_targeted._launch_plan(repo, ["test_a.py"]), str)


_TIER_CMD = "python scripts/run-tests.py --tier fast"


def _tier_runner(repo, monkeypatch, tmp_path, codes):
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "run-tests.py").write_text("", encoding="utf-8")
    keep_calls = []
    real = retest_targeted._launch_plan

    def spy(root, tests, *, keep_tier: bool = False):
        if keep_tier:
            keep_calls.append(tests)
        return real(root, tests, keep_tier=keep_tier)

    monkeypatch.setattr(retest_targeted, "_launch_plan", spy)
    rc, calls, rec = _fake_runner(repo, monkeypatch, tmp_path, codes, cmd=_TIER_CMD)
    return rc, calls, rec, keep_calls


def test_multi_group_rc2_retries_only_that_group_with_tier_kept(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, calls, rec, keep_calls = _tier_runner(repo, monkeypatch, tmp_path, [0, 2, 0, 0])
    assert rc == 0 and rec["status"] == "pass" and len(calls) == 4
    argvs = [c[0] for c in calls]
    assert [("--tier" in a) for a in argvs] == [False, False, True, False]
    assert argvs[2][-1] == "rooty/test_rooty.py" and calls[2][2] is True
    assert argvs[1][-1] == "rooty/test_rooty.py" and argvs[3][-1] == "test_a.py"
    assert len(keep_calls) == 1


def test_two_rc2_groups_plan_keep_tier_once(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, calls, rec, keep_calls = _tier_runner(repo, monkeypatch, tmp_path, [2, 0, 2, 0, 0])
    assert rc == 0 and len(calls) == 5
    assert len(keep_calls) == 1


def _fake_runner(repo, monkeypatch, tmp_path, codes, tests: str = "rootx/test_rootx.py,rooty/test_rooty.py,test_a.py",
                 cmd: str = "python -m pytest -q"):
    _two_roots(repo, "")
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", cmd)
    calls = []

    def run(argv, cwd, *, log=None, timeout=None, append: bool = False):
        n = len(calls)
        calls.append((argv, timeout, append))
        if codes[n] == 1:
            with open(log, "ab" if append else "wb") as fh:
                fh.write(f"FAILED {argv[-1]}::t - x\n".encode())
        if codes[n] == "collect-error":
            with open(log, "ab" if append else "wb") as fh:
                fh.write(b"ERROR collecting test_a.py\nInterrupted: 1 error during collection\n")
            return 2
        if codes[n] == "raise":
            raise OSError("boom")
        return codes[n]

    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", tests, "--repo-root", str(repo), "--detached-child"],
        run=run)
    return rc, calls, json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))


def test_aggregate_fail_then_pass_is_fail(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [1, 0, 0])
    assert rc == 1 and rec["status"] == "fail" and len(calls) == 3
    assert rec[li.FAILED_TESTS_PARAM] == ["rootx/test_rootx.py::t"]


def test_aggregate_fail_then_crash_keeps_failed_ids_and_names_both(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [1, 126, 0])
    assert rc == 2 and rec["status"] == "error"
    assert rec[li.FAILED_TESTS_PARAM] == ["rootx/test_rootx.py::t"]
    assert "126" in rec["reason"] and "rooty/test_rooty.py" in rec["reason"]
    assert "failing session(s)" in rec["reason"] and "rootx/test_rootx.py" in rec["reason"]


def test_aggregate_no_tests_beside_a_pass_is_typed_test_infra_never_a_pass(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [5, 0, 5, 5, 0, 5] * 2)
    assert rc == 2 and rec["status"] == "error" and rec["zero_run_cause"] == "test_infra_failure"
    assert "2 of 3" in rec["reason"] and rec["retried"] is True


def test_aggregate_all_no_tests_is_no_tests(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [5, 5, 5])
    assert rc == 0 and rec["status"] == "no-tests" and rec["tests_run"] == 0


def test_oserror_mid_sequence_is_error_naming_the_session(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [0, "raise", 0])
    assert rc == 2 and rec["status"] == "error" and "boom" in rec["reason"]


def test_spent_deadline_launches_nothing_and_states_the_budget(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retest_targeted, "RETEST_CHILD_TIMEOUT_SECS", 0.0)
    rc, calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [0, 0, 0])
    assert rc == 2 and not calls and rec["status"] == "error"
    assert "not started" in rec["reason"] and "0s budget" in rec["reason"]


def test_spent_budget_records_budget_exhausted_and_gate_reads_not_run(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retest_targeted, "RETEST_CHILD_TIMEOUT_SECS", 0.0)
    _rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [0, 0, 0])
    assert rec["zero_run_cause"] == "budget-exhausted"
    findings, check = li.landing_test_gate(repo, {"run_id": RUN_ID}, RUN_ID)
    assert check == li.NOT_RUN_CHECK and not findings and "budget-exhausted" in findings.deleted_note


def test_first_session_timeout_records_budget_exhausted(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [retest_targeted.LAUNCH_TIMED_OUT, 0, 0])
    assert rec["zero_run_cause"] == "budget-exhausted"


def test_timeout_after_a_finished_session_names_no_zero_run_cause(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [0, retest_targeted.LAUNCH_TIMED_OUT, 0])
    assert rec["status"] == "error" and "zero_run_cause" not in rec


def test_collection_failure_records_its_cause(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, ["collect-error"], tests="test_a.py")
    assert rec["status"] == "error" and rec["zero_run_cause"] == "collection-failure"


def test_empty_selection_records_its_cause(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [5, 5, 5])
    assert rec["status"] == "no-tests" and rec["zero_run_cause"] == "empty-selection"


def test_crashed_launcher_names_no_zero_run_cause(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [126, 126, 126])
    assert rec["status"] == "error" and "zero_run_cause" not in rec


def test_timeout_mid_sequence_skips_later_sessions(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [retest_targeted.LAUNCH_TIMED_OUT, 0, 0])
    assert rc == 2 and len(calls) == 1 and "exceeded 1800s" in rec["reason"]
    assert all(t <= retest_targeted.RETEST_CHILD_TIMEOUT_SECS for _a, t, _p in calls)


def test_tier_runner_that_needs_tier_falls_back_to_it(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run-tests.py").write_text("", encoding="utf-8")
    rc, calls, rec = _fake_runner(
        repo, monkeypatch, tmp_path, [2, 0], tests="test_a.py",
        cmd="python scripts/run-tests.py --tier fast")
    assert len(calls) == 2 and "--tier" not in calls[0][0]
    assert calls[1][0][1:5] == ["scripts/run-tests.py", "--tier", "fast", "test_a.py"] and calls[1][2] is True
    assert rc == 0 and rec["status"] == "pass"


def test_tier_is_not_retried_when_the_cmd_has_none(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [2], tests="test_a.py")
    assert len(calls) == 1 and rc == 2 and rec["status"] == "error"


def test_tier_is_not_retried_after_a_pytest_collection_error(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run-tests.py").write_text("", encoding="utf-8")
    rc, calls, rec = _fake_runner(
        repo, monkeypatch, tmp_path, ["collect-error", 0], tests="test_a.py",
        cmd="python scripts/run-tests.py --tier fast")
    assert len(calls) == 1 and rc == 2 and rec["status"] == "error"


def test_targeted_set_is_shared_with_the_landing_gate() -> None:
    params = {"targeted_tests": {"status": "fail", "baseline": {"caused": ["a/test_x.py::t1"]}},
              "targeted_test_paths": ["b/test_y.py"]}
    assert retest_targeted._tests_to_run([], params) == li.targeted_set(params, li.targeted_test_verdict(params))
    assert retest_targeted._tests_to_run([], params) == ["a/test_x.py"]


def test_errored_retest_with_failed_tests_and_no_tests_run_keeps_the_ids(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rc, _calls, rec = _fake_runner(repo, monkeypatch, tmp_path, [1, 126, 0])
    assert rec["status"] == "error" and "tests_run" not in rec and rec[li.FAILED_TESTS_PARAM]


def test_covered_is_the_run_manifest_writes_not_foreign_dirt(repo, tmp_path: Path) -> None:
    (repo / "scratch" / "warp" / "run-abc").mkdir(parents=True)
    (repo / "scratch" / "warp" / "run-abc" / "manifest.json").write_text(
        json.dumps({"rows": [{"writes": ["mine.py"]}]}), encoding="utf-8")
    (repo / "scratch" / "warp" / "run-abc" / "run.workflow.js").write_text(
        "// coordinator:ask-run-manifest v1 scratch/warp/run-abc/manifest.json\n", encoding="utf-8")
    (repo / "mine.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "foreign.py").write_text("y = 1\n", encoding="utf-8")
    _git(repo, "add", "foreign.py")
    params = {"run_id": RUN_ID, "script_path": "scratch/warp/run-abc/run.workflow.js",
              "targeted_tests": {"status": "fail", "baseline": None}}
    out = tmp_path / "task.output"
    out.write_text(json.dumps({"next_action": {"params": params}}), encoding="utf-8")
    rc = retest_targeted.main(
        ["--from-task-output", str(out), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: 0,
        dirty=lambda r: ["foreign.py", "mine.py"],
    )
    assert rc == 0
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert set(record["covered"]) == {"test_a.py", "mine.py"}


_STATE_INVARIANT = "coordinator_core/session/tests/test_machinery_paths_spawns.py"
_STATE_NODE = _STATE_INVARIANT + "::test_every_tracked_state_first_segment_is_on_the_allowlist"


def _seed_state_invariant_and_run_artifacts(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract

    target = repo / _STATE_INVARIANT
    target.parent.mkdir(parents=True)
    target.write_text("def test_every_tracked_state_first_segment_is_on_the_allowlist():\n    pass\n", encoding="utf-8")
    ask_contract.write_run_stage(repo, RUN_ID, "staged")


def test_run_artifacts_owe_no_state_invariant_but_a_chunk_written_state_path_does(repo, tmp_path: Path) -> None:
    _seed_state_invariant_and_run_artifacts(repo)
    assert retest_targeted._with_invariants(repo, ["test_a.py"], lambda _root: [], RUN_ID, {}) == ["test_a.py"]
    dirty = lambda _root: ["state/lessons/x.md"]
    assert retest_targeted._with_invariants(repo, ["test_a.py"], dirty, RUN_ID, {}) == ["test_a.py", _STATE_NODE]


def test_without_a_run_the_clean_tree_owes_no_invariant(repo) -> None:
    _seed_state_invariant_and_run_artifacts(repo)
    assert retest_targeted._with_invariants(repo, ["test_a.py"], lambda _root: []) == ["test_a.py"]


def test_retest_runs_the_state_invariant_and_the_gate_credits_it(repo, tmp_path: Path) -> None:
    _seed_state_invariant_and_run_artifacts(repo)
    seen = []
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append(argv) or 0,
        dirty=lambda _root: ["state/lessons/x.md"],
    )
    assert rc == 0
    assert any(_STATE_INVARIANT in str(arg) for arg in seen[0])
    found = li.invariant_findings(repo, ["state/lessons/x.md", "state/warp/%s/run-stage.json" % RUN_ID], RUN_ID, {})
    assert not found
def test_many_node_ids_split_into_bounded_sessions_in_order(repo) -> None:
    tests = [f"test_a.py::t{i}" for i in range(retest_targeted.RETEST_MAX_NODES * 2 + 1)]
    _base, groups = retest_targeted._launch_plan(repo, tests)
    assert [len(g) for g in groups] == [retest_targeted.RETEST_MAX_NODES] * 2 + [1]
    assert [t for g in groups for t in g] == tests


def test_node_count_at_the_bound_stays_one_session(repo) -> None:
    tests = [f"test_a.py::t{i}" for i in range(retest_targeted.RETEST_MAX_NODES)]
    assert len(retest_targeted._launch_plan(repo, tests)[1]) == 1


@pytest.mark.parametrize("tokens,expected", [
    (["pytest", "-n", "auto", "--maxprocesses=7", "-q"], ["pytest", "-n", "2", "-q"]),
    (["pytest", "-n", "8", "--maxprocesses", "7"], ["pytest", "-n", "2"]),
    (["pytest", "-n1"], ["pytest", "-n1"]),
    (["pytest", "--numprocesses=auto"], ["pytest", "--numprocesses=2"]),
    (["pytest", "-q"], ["pytest", "-q"]),
])
def test_cap_workers_clamps_the_worker_count(tokens, expected) -> None:
    assert retest_targeted._cap_workers(tokens, 2) == expected


def test_launch_plan_base_never_exceeds_the_worker_cap(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -n auto --maxprocesses=7")
    base, _groups = retest_targeted._launch_plan(repo, ["test_a.py"])
    assert base[base.index("-n") + 1] == str(retest_targeted.worker_cap())
    assert not any(t.startswith("--maxprocesses") for t in base)
    assert 1 <= retest_targeted.worker_cap() <= retest_targeted.RETEST_MAX_WORKERS


def test_declared_launcher_worker_count_is_clamped(repo) -> None:
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run.py").write_text("", encoding="utf-8")
    _declare(repo, targeted_test_launcher="scripts/run.py -n 99 --maxprocesses=50")
    base, _groups = retest_targeted._launch_plan(repo, ["test_a.py"])
    assert base[base.index("-n") + 1] == str(retest_targeted.worker_cap())
    assert not any(t.startswith("--maxprocesses") for t in base)


def test_main_launches_one_child_per_node_chunk(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = retest_targeted._chunks
    monkeypatch.setattr(retest_targeted, "_chunks", lambda g, size=2: real(g, 2))
    calls = []

    def run(argv, cwd, **kw) -> int:
        calls.append(argv)
        return 0

    out = _task_output(tmp_path)
    ids = [f"test_a.py::t{i}" for i in range(5)]
    rc = retest_targeted.main(
        ["--from-task-output", str(out), "--repo-root", str(repo), "--detached-child",
         *[x for t in ids for x in ("--tests", t)]], run=run, dirty=lambda r: [])
    assert rc == 0 and [len([a for a in c if "::" in a]) for c in calls] == [2, 2, 1]


@pytest.mark.parametrize("timeout, expected", [(30, 0), (0.05, retest_targeted.LAUNCH_TIMED_OUT)])
def test_run_argv_frees_its_admission_reservation_on_exit_and_on_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout, expected) -> None:
    import sys

    from coordinator_core.bash_guards import _heavy_command_class as hcc

    released = []
    monkeypatch.setattr(hcc, "admit_before_spawn", lambda *a, **k: hcc.SpawnAdmission(True, "", "k1", 1.0))
    monkeypatch.setattr(hcc, "register_spawn", lambda *a, **k: None)
    monkeypatch.setattr(hcc, "release_spawn", lambda key, pid, host=None: released.append(key))
    code = "pass" if expected == 0 else "import time; time.sleep(30)"

    assert retest_targeted._run_argv([sys.executable, "-c", code], tmp_path, timeout=timeout) == expected
    assert released == ["k1"]


def _patched_popen(monkeypatch):
    from coordinator_core.bash_guards import _heavy_command_class as hcc

    monkeypatch.setattr(hcc, "admit_before_spawn", lambda *a, **k: hcc.SpawnAdmission(True, "", "k1", 1.0))
    monkeypatch.setattr(hcc, "register_spawn", lambda *a, **k: None)
    monkeypatch.setattr(hcc, "release_spawn", lambda *a, **k: None)
    class _Spawned(list):
        pass

    spawned = _Spawned()
    spawned_closes = []
    spawned_wait = []

    class FakeProc:
        pid = 1

        def wait(self, timeout=None) -> int:
            if spawned_wait:
                raise spawned_wait.pop()
            return 0

    def fake_spawn(argv, *, popen_kwargs=None, **kw):
        spawned.append((list(argv), dict(popen_kwargs or {})))
        return FakeProc(), lambda: spawned_closes.append(1)

    from coordinator_core.diagnostics import contained_run

    monkeypatch.setattr(contained_run, "spawn_in_capped_job", fake_spawn)
    spawned.closes = spawned_closes
    spawned.wait_raises = spawned_wait
    return spawned


def test_run_argv_stamps_child_depth_and_strips_current_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.testing import nested_session_guard, spawn_depth

    spawned = _patched_popen(monkeypatch)
    monkeypatch.delenv(spawn_depth.ENV_KEY, raising=False)
    monkeypatch.setenv(spawn_depth.CURRENT_TEST_KEY, "elsewhere/test_other.py::test_x (call)")
    assert retest_targeted._run_argv(["python", "-m", "pytest", "test_a.py"], tmp_path) == 0
    env = spawned[0][1]["env"]
    assert env[spawn_depth.ENV_KEY] == "1" and spawn_depth.CURRENT_TEST_KEY not in env
    assert nested_session_guard.PLUGIN_MODULE in env["PYTEST_ADDOPTS"]
    assert spawned.closes == [1]


def _run_pytest_argv_twice(tmp_path, monkeypatch, argv):
    from coordinator_core.testing import scoped_pytest, spawn_depth

    spawned = _patched_popen(monkeypatch)
    monkeypatch.delenv(spawn_depth.ENV_KEY, raising=False)
    monkeypatch.setattr(
        scoped_pytest.machine_resolver, "registry_get",
        lambda key: str(tmp_path / "ptbase") if key == scoped_pytest.RUN_ROOT_KEY else None,
    )
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    for _ in range(2):
        assert retest_targeted._run_argv(list(argv), work) == 0
    return spawned


def test_run_argv_gives_each_pytest_session_its_own_basetemp_and_matching_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spawned = _run_pytest_argv_twice(tmp_path, monkeypatch, ["python", "-m", "pytest", "test_a.py"])
    seen = []
    for argv, kw in spawned:
        base = Path(argv[argv.index("--basetemp") + 1])
        assert argv[argv.index("pytest") + 1] == "--basetemp" and argv[-1] == "test_a.py"
        assert base.parent.parent == tmp_path / "ptbase" and base.name == "bt"
        tmp = Path(kw["env"]["TEMP"])
        assert kw["env"]["TMP"] == kw["env"]["TEMP"] and tmp.parent == base.parent
        seen.append(base)
    assert seen[0] != seen[1]
    assert not any(b.parent.exists() for b in seen), "the per-run dir is reaped when the session ends"


def test_run_argv_honours_a_caller_basetemp_and_leaves_non_pytest_argv_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spawned = _run_pytest_argv_twice(tmp_path, monkeypatch, ["python", "-m", "pytest", "--basetemp=X", "test_a.py"])
    assert all(argv.count("--basetemp=X") == 1 and "--basetemp" not in argv for argv, _ in spawned)
    spawned = _run_pytest_argv_twice(tmp_path, monkeypatch, ["git", "status"])
    assert all("--basetemp" not in argv and kw["env"].get("TEMP") != str(tmp_path / "ptbase") for argv, kw in spawned)


def test_run_argv_timeout_closes_the_whole_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from coordinator_core.testing import spawn_depth

    spawned = _patched_popen(monkeypatch)
    monkeypatch.delenv(spawn_depth.ENV_KEY, raising=False)
    spawned.wait_raises.append(subprocess.TimeoutExpired("x", 1))
    got = retest_targeted._run_argv(["python", "-m", "pytest", "test_a.py"], tmp_path, timeout=0.01)
    assert got == retest_targeted.LAUNCH_TIMED_OUT
    assert len(spawned.closes) >= 1


def test_run_argv_refuses_at_depth_and_spawns_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.testing import spawn_depth

    spawned = _patched_popen(monkeypatch)
    monkeypatch.setenv(spawn_depth.ENV_KEY, "1")
    with pytest.raises(OSError, match="refused"):
        retest_targeted._run_argv(["python", "-m", "pytest", "test_a.py"], tmp_path)
    assert spawned == []


def test_run_argv_refuses_selection_containing_calling_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.testing import spawn_depth

    spawned = _patched_popen(monkeypatch)
    monkeypatch.delenv(spawn_depth.ENV_KEY, raising=False)
    own = tmp_path / "test_self.py"
    monkeypatch.setenv(spawn_depth.CURRENT_TEST_KEY, f"{own}::test_self (call)")
    with pytest.raises(OSError, match="includes the calling test file"):
        retest_targeted._run_argv(["python", "-m", "pytest", str(own)], tmp_path)
    with pytest.raises(OSError, match="includes the calling test file"):
        retest_targeted._run_argv(["python", "-m", "pytest", str(tmp_path)], tmp_path)
    assert spawned == []
    assert retest_targeted._run_argv(["python", "-m", "pytest", str(tmp_path / "test_o.py")], tmp_path) == 0
    assert len(spawned) == 1


def test_release_spawn_frees_the_pair_and_never_raises() -> None:
    from coordinator_core.bash_guards import _heavy_command_class as hcc

    calls = []

    class Host:
        def admission_file(self) -> str:
            return "adm"

        def release_command(self, path, key, pid) -> None:
            calls.append((path, key, pid))

    hcc.release_spawn("k", 7, Host())
    assert calls == [("adm", "k", 7)]

    class Broken(Host):
        def release_command(self, *a):
            raise RuntimeError("boom")

    hcc.release_spawn("k", 7, Broken())


def _sessions(repo, tmp_path, n_ids, entry):
    seen = []

    def run(argv, cwd, **kw) -> int:
        seen.append(list(argv))
        return 0

    tests = [f"test_a.py::t{i}" for i in range(n_ids)]
    log = tmp_path / "pass.log"
    log.write_bytes(b"")
    deadline = retest_targeted.time.monotonic() + 600
    if entry == "run_pass":
        retest_targeted._run_pass(run, repo, tests, log, deadline)
    else:
        retest_targeted._collect_ids(run, repo, tests, log, deadline)
    return seen


@pytest.mark.parametrize("entry", ["run_pass", "collect_ids"])
def test_session_count_grows_with_groups_never_with_ids(repo, tmp_path: Path, entry) -> None:
    cap = retest_targeted.RETEST_MAX_NODES
    counts = [len(_sessions(repo, tmp_path, n, entry)) for n in (1, cap, cap * 2, cap * 2 + 1)]
    assert counts == [1, 1, 2, 3]


def test_each_session_argv_carries_exactly_its_own_group(repo, tmp_path: Path) -> None:
    cap = retest_targeted.RETEST_MAX_NODES
    seen = _sessions(repo, tmp_path, cap + 1, "run_pass")
    assert [sum(a.startswith("test_a.py::") for a in argv) for argv in seen] == [cap, 1]


def _foreign_cwd(repo, tmp_path, monkeypatch, **extra):
    other = tmp_path / "dispatcher"
    other.mkdir()
    _git(other, "init", "-q")
    monkeypatch.chdir(other)
    path = _params_file(repo, script_path=(repo / "scratch" / "warp" / "r.workflow.mjs").as_posix(), **extra)
    return other, path


def test_default_root_is_the_runs_repo_not_the_dispatchers_cwd(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _other, params_path = _foreign_cwd(repo, tmp_path, monkeypatch)
    seen = []
    rc = retest_targeted.main(
        ["--params-file", str(params_path), "--tests", "test_a.py", "--detached-child"],
        run=lambda argv, cwd, **_kw: seen.append((argv, Path(cwd))) or 0,
        dirty=lambda root: [],
    )
    assert rc == 0 and seen[0][0][-1] == "test_a.py" and seen[0][1].resolve() == repo.resolve()
    assert "dropped nonexistent" not in capsys.readouterr().err
    record = li.fresh_targeted_verdict(repo, RUN_ID)
    assert record["status"] == "pass" and record["tests"] == ["test_a.py"] and "dropped" not in record


def test_explicit_repo_root_outranks_the_runs_repo(repo, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _git(elsewhere, "init", "-q")
    params = {"script_path": (repo / "scratch" / "r.workflow.mjs").as_posix()}
    assert retest_targeted._repo_root(str(elsewhere), params) == elsewhere.resolve()
    assert retest_targeted._repo_root(None, params) == Path(retest_targeted._run_repo(params))


def test_run_naming_no_repo_falls_back_to_the_cwd_repo(repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(repo)
    assert retest_targeted._run_repo({"script_path": "s.mjs"}) is None
    assert retest_targeted._repo_root(None, {"script_path": "s.mjs"}) == Path(retest_targeted.show_toplevel())


_SLOW_MODULE = "import pytest\n\npytestmark = pytest.mark.slow\n\n\ndef test_owned():\n    pass\n"


def _slow_repo(repo: Path, *, addopts: str = "") -> None:
    (repo / "test_slow.py").write_text(_SLOW_MODULE, encoding="utf-8")
    (repo / "pytest.ini").write_text(f"[pytest]\nmarkers = slow\n{addopts}", encoding="utf-8")
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "run.py").write_text("import sys\nimport pytest\n\nsys.exit(pytest.main(sys.argv[1:]))\n", encoding="utf-8")


def _slow_verdict(repo, tmp_path, named="test_slow.py::test_owned"):
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", named, "--repo-root", str(repo), "--detached-child"],
    )
    return rc, json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))


def test_declared_launcher_marker_filter_is_dropped_so_an_owned_slow_id_runs(repo, tmp_path):
    _slow_repo(repo)
    _declare(repo, targeted_test_launcher="\"scripts/run.py -q -m 'not slow'\"")
    rc, record = _slow_verdict(repo, tmp_path)
    assert rc == 0 and record["status"] == "pass"


def test_drop_marker_filter_both_spellings_and_keeps_long_options():
    out = retest_targeted._drop_marker_filter(["scripts/run.py", "-m", "not slow", "-mfoo", "-q", "--maxfail=1"])
    assert out == ["scripts/run.py", "-q", "--maxfail=1"]


def test_owned_id_deselected_by_config_reruns_under_an_overriding_marker_and_passes(repo, tmp_path):
    _slow_repo(repo, addopts="addopts = -m \"not slow\"\n")
    _declare(repo, targeted_test_launcher="scripts/run.py -q")
    rc, record = _slow_verdict(repo, tmp_path)
    assert rc == 0 and record["status"] == "pass"
    assert "zero_run_cause" not in record
    assert any(a.endswith(" -m ''") or " -m '' " in a for a in record["argv"])


def test_plan_row_marker_overrides_the_rerun_expression(repo, tmp_path):
    _slow_repo(repo, addopts="addopts = -m \"not slow\"\n")
    _declare(repo, targeted_test_launcher="scripts/run.py -q")
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path, test_marker="slow")), "--tests", "test_slow.py::test_owned",
         "--repo-root", str(repo), "--detached-child"],
    )
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert rc == 0 and record["status"] == "pass"
    assert any(" -m slow " in a for a in record["argv"])


def test_rerun_marker_that_still_deselects_the_owned_id_fails_as_unverified(repo, tmp_path):
    _slow_repo(repo, addopts="addopts = -m \"not slow\"\n")
    _declare(repo, targeted_test_launcher="scripts/run.py -q")
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path, test_marker="not slow")), "--tests", "test_slow.py::test_owned",
         "--repo-root", str(repo), "--detached-child"],
    )
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert rc == 1 and record["status"] == "fail" and "ran 0 times" in record["reason"]


def test_session_collecting_nothing_is_not_rerun(repo, tmp_path):
    _slow_repo(repo)
    _declare(repo, targeted_test_launcher="scripts/run.py -q")
    log = tmp_path / "pass.log"
    calls: list[list[str]] = []

    def run(argv, cwd, *, log=None, **_kw) -> int:
        calls.append(argv)
        log.write_text("no tests ran in 0.01s\n", encoding="utf-8")
        return 5

    status, _reason, codes, _used = retest_targeted._run_pass(run, repo, ["test_slow.py::test_owned"], log, time.monotonic() + 60)
    assert status == retest_targeted.NO_TESTS_STATUS and codes == [5] and len(calls) == 1


def test_owned_id_that_ran_never_pays_the_collect_session(repo, tmp_path, monkeypatch):
    _slow_repo(repo)
    _declare(repo, targeted_test_launcher="scripts/run.py -q")
    monkeypatch.setattr(retest_targeted, "_collect_ids", lambda *a, **k: pytest.fail("no deselection, no collect"))
    rc, record = _slow_verdict(repo, tmp_path)
    assert rc == 0 and record["status"] == "pass"


def test_fast_test_cmd_arm_owned_id_deselected_by_config_reruns_and_passes(repo, tmp_path, monkeypatch):
    _slow_repo(repo, addopts="addopts = -m \"not slow\"\n")
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "python3 -m pytest -q -m 'not slow'")
    rc, record = _slow_verdict(repo, tmp_path)
    assert rc == 0 and record["status"] == "pass"


def _failure_log(tmp_path, section: str, message: str = "") -> Path:
    log = tmp_path / "export.log"
    log.write_text(
        f"=== FAILURES ===\n___ t0 ___\n{section}\n=== short test summary info ===\n"
        f"FAILED test_a.py::t0 - {message}\n1 failed in 0.1s\n",
        encoding="utf-8",
    )
    return log


def test_named_paths_reads_assertion_lines_and_not_traceback_frames(tmp_path):
    log = _failure_log(
        tmp_path,
        "pkg/helper.py:9: in check\n    assert ok\nE   AssertionError: wrote pkg/named.py\n",
    )

    assert retest_targeted._named_paths(log, (), ["test_a.py::t0"]) == {"test_a.py::t0": {"pkg/named.py"}}


def test_named_paths_reads_the_failed_summary_message(tmp_path):
    log = _failure_log(tmp_path, "pkg/helper.py:9: in check\n", "AssertionError: wrote pkg/msg.py")

    assert retest_targeted._named_paths(log, (), ["test_a.py::t0"]) == {"test_a.py::t0": {"pkg/msg.py"}}


def test_peer_held_reds_looks_up_at_most_the_cap_and_keeps_a_held_path_within_it(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_write_set

    paths = [f"pkg/p{n:04d}.py" for n in range(retest_targeted._MAX_NAMED_PATHS + 50)]
    log = _failure_log(tmp_path, "E   AssertionError: " + " ".join(paths) + "\n")
    seen: list[list[str]] = []

    def _split(_root, candidates, _base, _run_id):
        seen.append(list(candidates))
        return [], {paths[0]: ["peer"]}

    monkeypatch.setattr(run_write_set, "_split_peer_held", _split)

    out = retest_targeted._peer_held_reds(tmp_path, tmp_path, log, "run-x", ["src/own.py"], ["test_a.py::t0"])

    assert len(seen[0]) == retest_targeted._MAX_NAMED_PATHS
    assert out == {"test_a.py::t0": [paths[0]]}


def test_all_setup_error_session_is_typed_test_infra_failure_with_first_error_and_argv(repo, tmp_path: Path) -> None:
    def run(argv, cwd, *, log=None, **_kw) -> int:
        retest_targeted._LAUNCHED_ARGV.append("pytest --basetemp /runs/x/bt test_a.py")
        log.write_text(
            "____ ERROR at setup of test_a ____\nE   PermissionError: [WinError 5] Access is denied\n"
            "ERROR test_a.py::test_a - PermissionError: [WinError 5] Access is denied\n248 errors in 7.78s\n",
            encoding="utf-8",
        )
        return 1

    retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=run,
    )
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert record["zero_run_cause"] == "test_infra_failure" and "WinError 5" in record["first_setup_error"]
    assert record["reason"] and record["argv"] == ["pytest --basetemp /runs/x/bt test_a.py"] * 2
    assert record["retried"] is True


def _exit_with(code: int, text: str = ""):
    def run(argv, cwd, *, log=None, **_kw) -> int:
        log.write_text(text, encoding="utf-8")
        return code

    return run


def _infra_record(repo, tmp_path: Path, run) -> dict:
    retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=run,
    )
    return json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))


@pytest.mark.parametrize("code", [4, 120])
def test_infra_exit_without_junit_is_typed_test_infra_failure_with_argv_and_cwd(repo, tmp_path: Path, code: int) -> None:
    record = _infra_record(repo, tmp_path, _exit_with(code, "ERROR: usage: pytest [options]\n" if code == 4 else "ERROR: file or directory not found: caae30\n"))
    assert record["status"] == "error" and record["zero_run_cause"] == "test_infra_failure"
    session = record["infra_session"]
    assert session["rc"] == code and session["cwd"] == str(repo) and session["argv"].endswith("test_a.py")
    assert str(repo) in record["reason"] and f"exited {code}" in record["reason"]


@pytest.mark.parametrize("text, named", [
    ("UnicodeEncodeError: 'charmap' codec can't encode character\n", "cp1252 encode failure"),
    ("BrokenPipeError: [Errno 32] Broken pipe\n", "pipe closed early"),
    ("", "stream cause unrecorded"),
])
def test_exit_120_reason_names_the_stream_cause(repo, tmp_path: Path, text: str, named: str) -> None:
    record = _infra_record(repo, tmp_path, _exit_with(120, text))
    assert named in record["reason"] and named in record["infra_session"]["detail"]


def _counting(codes: list):
    calls: list = []

    def run(argv, cwd, *, log=None, **_kw) -> int:
        calls.append(argv)
        log.write_text("", encoding="utf-8")
        return codes[min(len(calls), len(codes)) - 1]

    return run, calls


def test_a_zero_test_infra_pass_is_rerun_once_and_a_passing_rerun_stands(repo, tmp_path: Path) -> None:
    run, calls = _counting([120, 0])
    record = _infra_record(repo, tmp_path, run)
    assert len(calls) == 2 and record["status"] == "pass" and "zero_run_cause" not in record
    assert record["retried"] is True and record["retry_limit"] == retest_targeted.TEST_INFRA_RETRY_LIMIT
    assert "exited 120" in record["retry_first_reason"]


def test_a_second_zero_test_infra_outcome_is_recorded_not_retried_again(repo, tmp_path: Path) -> None:
    run, calls = _counting([120])
    record = _infra_record(repo, tmp_path, run)
    assert len(calls) == 1 + retest_targeted.TEST_INFRA_RETRY_LIMIT == 2
    assert record["status"] == "error" and record["zero_run_cause"] == "test_infra_failure" and record["retried"] is True
    assert record["infra_session"]["rc"] == 120


def test_exit4_usage_error_naming_no_setup_error_is_not_rerun(repo, tmp_path: Path) -> None:
    run, calls = _counting([4])
    record = _infra_record(repo, tmp_path, run)
    assert len(calls) == 1 and "retried" not in record
    assert record["status"] == "error" and record["zero_run_cause"] == "test_infra_failure"
    assert record["infra_session"]["rc"] == 4


def test_exit4_conftest_load_error_of_a_peers_file_is_rerun_once_and_a_clean_rerun_stands(repo, tmp_path: Path) -> None:
    calls: list = []

    def run(argv, cwd, *, log=None, **_kw) -> int:
        calls.append(argv)
        if len(calls) == 1:
            log.write_text("ImportError while loading conftest 'tests/conftest.py'.\nE   NameError: name 'contextmanager' is not defined\n", encoding="utf-8")
            return 4
        log.write_text("", encoding="utf-8")
        return 0

    record = _infra_record(repo, tmp_path, run)
    assert len(calls) == 2 and record["status"] == "pass" and record["retried"] is True
    assert "tests/conftest.py" in record["retry_first_reason"]


@pytest.mark.parametrize("code", [1, 126, 3])
def test_a_pass_that_is_not_zero_test_infra_is_not_rerun(repo, tmp_path: Path, code: int) -> None:
    run, calls = _counting([code])
    record = _infra_record(repo, tmp_path, run)
    assert len(calls) == 1 and "retried" not in record


@pytest.mark.parametrize("code", [2, 126, 3])
def test_other_nonzero_exits_are_not_typed_infra(repo, tmp_path: Path, code: int) -> None:
    record = _infra_record(repo, tmp_path, _exit_with(code))
    assert "zero_run_cause" not in record or record["zero_run_cause"] != "test_infra_failure"
    assert "infra_session" not in record


def test_exit4_missing_plugin_stays_the_provisioning_defect_untyped(repo, tmp_path: Path) -> None:
    record = _infra_record(repo, tmp_path, _exit_with(4, "pytest: error: unrecognized arguments: --timeout=300\n"))
    assert "provisioning defect" in record["reason"] and "infra_session" not in record


def test_an_ordinary_red_is_not_typed_infra(repo, tmp_path: Path) -> None:
    def run(argv, cwd, *, log=None, **_kw) -> int:
        log.write_text("FAILED test_a.py::test_a - assert 0\n1 failed in 0.1s\n", encoding="utf-8")
        return 1

    retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=run,
    )
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert "zero_run_cause" not in record and "first_setup_error" not in record and record["argv"] == []


def _dead_pid() -> int:
    proc = subprocess.Popen(
        [sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    proc.wait()
    return proc.pid


def _running(repo: Path, log_text: str, pid=None) -> Path:
    from coordinator_core.ops.dispatch_emit import landing_retest

    path = landing_retest.fresh_verdict_path(repo, RUN_ID)
    log = path.with_suffix(".log")
    path.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(log_text, encoding="utf-8")
    record = {"run_id": RUN_ID, "status": "running", "tests": ["test_a.py"], "log": str(log),
              "at": "2026-11-21T20:00:00+00:00", "deadline": "2999-01-01T00:00:00+00:00"}
    if pid is not None:
        record["pid"] = pid
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _poll(repo: Path, tmp_path: Path, *extra: str) -> int:
    return retest_targeted.main(
        ["--poll", *extra, "--from-task-output", str(_task_output(tmp_path)), "--repo-root", str(repo)],
        wait_budget_secs=2.0,
    )


def test_dead_pid_and_complete_log_finalises_a_pass(repo, tmp_path: Path) -> None:
    path = _running(repo, "1 passed in 0.1s\n", pid=_dead_pid())
    assert _poll(repo, tmp_path) == 0
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "pass" and record["tests"] == ["test_a.py"] and "covered" in record


def test_witness_shape_running_without_pid_and_complete_log_resumes_a_wait(repo, tmp_path: Path) -> None:
    path = _running(repo, "FAILED test_a.py::test_a - boom\n1 failed in 0.1s\n")
    assert _poll(repo, tmp_path, "--wait") == 1
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "fail" and record["failed_tests"] == ["test_a.py::test_a"]


def test_dead_pid_without_a_summary_is_an_error_not_running(repo, tmp_path: Path) -> None:
    path = _running(repo, "collecting ...\n", pid=_dead_pid())
    assert _poll(repo, tmp_path) == 2
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "error"


def test_zero_items_is_a_typed_test_infra_error_never_a_pass(repo, tmp_path: Path) -> None:
    path = _running(repo, "no tests ran in 0.01s\n", pid=_dead_pid())
    assert _poll(repo, tmp_path) == 2
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "error" and record["zero_run_cause"] == "test_infra_failure"


def test_live_pid_with_a_complete_log_stays_running(repo, tmp_path: Path) -> None:
    import os

    path = _running(repo, "1 passed in 0.1s\n", pid=os.getpid())
    assert _poll(repo, tmp_path) == 3
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "running"


def test_child_stamps_its_pid_and_a_child_that_raises_seals_an_error(repo, tmp_path: Path) -> None:
    import os

    path = _running(repo, "")
    seen = []

    def run(argv, cwd, **_kw):
        seen.append(json.loads(path.read_text(encoding="utf-8")).get("pid"))
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        retest_targeted.main(
            ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
            run=run,
        )
    assert seen == [os.getpid()]
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "error" and "boom" in record["reason"]


_GATE_LOG = "=== FAILURES ===\n___ test_the_live_gate_is_green ___\n\nE   AssertionError: missing pkg/peer_mod.py\n\n=== short test summary info ===\nFAILED {id} - x\n1 failed in 0.1s\n"
_GATE = "gate/test_gate.py::test_the_live_gate_is_green"


def _classify(tmp_path: Path, monkeypatch, owners=None, named="pkg/peer_mod.py"):
    log = tmp_path / "r.log"
    log.write_text(_GATE_LOG.replace("pkg/peer_mod.py", named).format(id=_GATE), encoding="utf-8")
    monkeypatch.setattr(retest_targeted, "_landing_paths", lambda *_a: (["pkg/mine.py"], "manifest"))
    out = retest_targeted._classify_reds(tmp_path, RUN_ID, {}, log, [_GATE], owners)
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests

    return out, landing_targeted_tests.failed_targeted_tests({"status": "fail", **out})


def test_a_red_naming_no_run_path_with_no_head_measurement_is_unmeasured_and_does_not_block(tmp_path: Path, monkeypatch) -> None:
    out, gate = _classify(tmp_path, monkeypatch)
    assert out["node_verdicts"] == {_GATE: "unmeasured"} and out["co_tenant_owner"] == {_GATE: None}
    assert out["baseline"]["caused"] == [] and out["baseline"]["unmeasured"] == [_GATE]
    assert out["baseline"]["unmeasured_reason"] == "head-unreadable"
    assert gate[0] == []
    assert retest_targeted._landable_when_uncaused({"failed_tests": [_GATE], **out})


def test_a_foreign_red_records_its_owner_and_does_not_block(tmp_path: Path, monkeypatch) -> None:
    out, gate = _classify(tmp_path, monkeypatch, owners=lambda ids: {i: "peer-run" for i in ids})
    assert out["node_verdicts"] == {_GATE: "foreign"} and out["co_tenant_owner"] == {_GATE: "peer-run"}
    assert gate == ([], "pre-existing-only")


def test_a_red_naming_a_run_path_stays_caused_and_blocks(tmp_path: Path, monkeypatch) -> None:
    out, gate = _classify(tmp_path, monkeypatch, named="pkg/mine.py")
    assert out["node_verdicts"] == {_GATE: "caused"} and out["co_tenant_owner"] == {_GATE: RUN_ID}
    assert gate[1] != "pre-existing-only"


_HEAD = "c" * 40


def _fake_head(root: Path, sha: str = _HEAD) -> None:
    (root / ".git").mkdir(exist_ok=True)
    (root / ".git" / "HEAD").write_text(sha + "\n", encoding="utf-8")


def _suite_record(root: Path, ids=(_GATE,), **fields) -> None:
    d = root / ".coordinator-local" / "suite-runs" / "fast"
    d.mkdir(parents=True, exist_ok=True)
    rec = {"head_sha": _HEAD, "dirty_paths": [], "failed_ids": list(ids), **fields}
    (d / "current.json").write_text(json.dumps(rec), encoding="utf-8")


def test_an_unowned_red_in_the_clean_head_record_is_pre_existing_and_stamps_head_red(tmp_path: Path, monkeypatch) -> None:
    _fake_head(tmp_path)
    _suite_record(tmp_path)
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))

    def _no_spawn(*_a, **_k):
        raise AssertionError("a HEAD-red classification must not spawn")

    monkeypatch.setattr(subprocess, "Popen", _no_spawn)
    monkeypatch.setattr(subprocess, "run", _no_spawn)
    started = time.process_time()
    out, gate = _classify(tmp_path, monkeypatch)
    log = tmp_path / "r.log"
    assert time.process_time() - started < 0.5
    assert out["node_verdicts"] == {_GATE: "pre_existing"} and out["co_tenant_owner"] == {_GATE: None}
    base = out["baseline"]
    assert base["pre_existing"] == [_GATE] and base["caused"] == [] and base["foreign"] == []
    assert base["head_red"] == [_GATE] and base["head_sha"] == _HEAD and base["head_red_source"] == "suite-run-record"
    assert base["evidence"] == [_GATE]
    assert gate == ([], "pre-existing-only")
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == sorted([*before, log.relative_to(tmp_path)])


def test_a_head_red_in_the_runs_own_path_is_still_pre_existing(tmp_path: Path, monkeypatch) -> None:
    _fake_head(tmp_path)
    _suite_record(tmp_path)
    out, _gate = _classify(tmp_path, monkeypatch, named="pkg/mine.py")
    assert out["node_verdicts"] == {_GATE: "pre_existing"}


@pytest.mark.parametrize(
    "setup",
    [
        lambda root: None,
        lambda root: _suite_record(root, head_sha="d" * 40),
        lambda root: _suite_record(root, dirty_paths=["pkg/mine.py"]),
    ],
    ids=["no-record", "other-sha", "dirty-record"],
)
def test_without_a_clean_head_record_an_unowned_red_is_unmeasured(tmp_path: Path, monkeypatch, setup) -> None:
    _fake_head(tmp_path)
    setup(tmp_path)
    out, gate = _classify(tmp_path, monkeypatch)
    assert out["node_verdicts"] == {_GATE: "unmeasured"} and out["co_tenant_owner"] == {_GATE: None}
    assert out["baseline"]["caused"] == [] and out["baseline"]["head_red"] == []
    assert out["baseline"]["unmeasured_reason"] == "no-clean-head-record"
    assert gate[0] == []


def test_a_red_green_in_the_clean_head_record_stays_caused(tmp_path: Path, monkeypatch) -> None:
    _fake_head(tmp_path)
    _suite_record(tmp_path, ids=["gate/test_gate.py::test_other"])
    out, gate = _classify(tmp_path, monkeypatch)
    assert out["node_verdicts"] == {_GATE: "caused"} and out["co_tenant_owner"] == {_GATE: RUN_ID}
    assert "unmeasured" not in out["baseline"]
    assert gate[1] != "pre-existing-only" and gate[0]


def test_a_red_naming_a_run_path_stays_caused_without_a_head_record(tmp_path: Path, monkeypatch) -> None:
    _fake_head(tmp_path)
    out, gate = _classify(tmp_path, monkeypatch, named="pkg/mine.py")
    assert out["node_verdicts"] == {_GATE: "caused"} and "unmeasured" not in out["baseline"]
    assert gate[0]


def test_an_unreadable_head_leaves_head_red_absent(tmp_path: Path, monkeypatch) -> None:
    out, _gate = _classify(tmp_path, monkeypatch)
    assert out["node_verdicts"] == {_GATE: "unmeasured"}
    assert "head_red" not in out["baseline"] and "head_sha" not in out["baseline"]


def test_child_lands_a_failing_retest_whose_red_is_in_the_head_record(repo, tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.testing import suite_run_record

    head = suite_run_record.read_head_sha(repo)
    assert head
    _suite_record(repo, ids=["test_a.py::test_a"], head_sha=head)
    monkeypatch.setattr(retest_targeted, "_landing_paths", lambda *_a: (["pkg/mine.py"], "manifest"))
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py", "--repo-root", str(repo), "--detached-child"],
        run=_failing_run,
    )
    record = json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))
    assert rc == 0 and record["status"] == "pass" and record["pytest_status"] == "fail"
    assert record["node_verdicts"] == {"test_a.py::test_a": "pre_existing"}
    assert record["baseline"]["head_sha"] == head and record["baseline"]["head_red"] == ["test_a.py::test_a"]


_EMPTY_AND_PASSING = "no tests ran in 0.01s\n3 passed in 0.2s\n"


def test_replay_7c5da5_children_exited_record_running_poll_finalises_and_land_resumes(repo, tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

    path = _running(repo, _EMPTY_AND_PASSING)
    findings, check = li._landing_test_gate_body(repo, {}, RUN_ID)
    assert check == "retest-running" and [ltt.finding_reason(f) for f in findings] == ["retest-pending"]
    assert [e["reason"] for e in ltt.advisory_entries(findings)] == ["retest-pending"]

    assert _poll(repo, tmp_path, "--wait") == 2
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "error" and record["zero_run_cause"] == "test_infra_failure"
    assert "collected 0 items" in record["reason"]
    assert ltt.failed_targeted_tests(record)[1] == "failed"

    _running(repo, "3 passed in 0.2s\n")
    assert _poll(repo, tmp_path, "--wait") == 0
    findings, check = li._landing_test_gate_body(repo, {}, RUN_ID)
    assert check != "retest-running" and not any(ltt.finding_reason(f) == "retest-pending" for f in findings)


def test_an_empty_chunk_beside_a_finished_one_types_test_infra_but_a_red_stays_a_fail(tmp_path: Path) -> None:
    log = tmp_path / "p.log"
    assert retest_targeted._zero_run_cause("error", [0, 5], log, True) == "test_infra_failure"
    assert retest_targeted._zero_run_cause("fail", [1, 5], log, True) is None


def test_a_dead_child_pid_is_not_a_pending_land_remainder_retest() -> None:
    from coordinator_core.ops.dispatch_emit import land_remainder_verify as lrv

    assert lrv._child_may_be_alive({}) is True
    assert lrv._child_may_be_alive({"pid": _dead_pid()}) is False
    import os

    assert lrv._child_may_be_alive({"pid": os.getpid()}) is True


def _rootdir_runner(repo: Path, seen: list, collects_absolute: bool):
    """Fake launcher whose session rootdir is a sub-directory: it collects 0 items for a repo-root-relative id
    and, when ``collects_absolute``, runs an absolute one."""
    def run(argv, cwd, *, log=None, timeout=None, append: bool = False):
        seen.append(argv)
        header = f"rootdir: {repo / 'sub'}, configfile: pytest.ini\n"
        ran = collects_absolute and Path(argv[-1].partition("::")[0]).is_absolute()
        body = "1 passed in 0.1s\n" if ran else "no tests ran in 0.01s\n"
        with open(log, "ab" if append else "wb") as fh:
            fh.write((header + body).encode())
        return 0 if ran else 5
    return run


def _retest_node(repo: Path, tmp_path: Path, run) -> tuple[int, dict]:
    rc = retest_targeted.main(
        ["--from-task-output", str(_task_output(tmp_path)), "--tests", "test_a.py::t", "--repo-root", str(repo), "--detached-child"],
        run=run,
    )
    return rc, json.loads(li.fresh_verdict_path(repo, RUN_ID).read_text(encoding="utf-8"))


def test_a_node_id_the_subdir_rootdir_cannot_collect_is_retried_as_an_absolute_path(repo, tmp_path: Path) -> None:
    seen: list = []
    rc, rec = _retest_node(repo, tmp_path, _rootdir_runner(repo, seen, True))
    assert rc == 0 and rec["status"] == "pass"
    assert seen[0][-1] == "test_a.py::t" and Path(seen[1][-1].partition("::")[0]) == repo / "test_a.py"


def test_a_session_with_the_repo_root_rootdir_is_not_retried(repo, tmp_path: Path) -> None:
    seen: list = []

    def run(argv, cwd, *, log=None, timeout=None, append: bool = False):
        seen.append(argv)
        with open(log, "ab" if append else "wb") as fh:
            fh.write(f"rootdir: {repo}\nno tests ran in 0.01s\n".encode())
        return 5

    _rc, rec = _retest_node(repo, tmp_path, run)
    assert len(seen) == 1 and seen[0][-1] == "test_a.py::t" and rec["status"] == "no-tests"


def test_named_node_ids_collecting_nothing_in_every_session_are_typed_test_infra_never_a_pass(repo, tmp_path: Path) -> None:
    rc, rec = _retest_node(repo, tmp_path, _rootdir_runner(repo, [], False))
    assert rc == 2 and rec["status"] == "error" and rec["zero_run_cause"] == "test_infra_failure"
    assert "collected 0 items" in rec["reason"]


def test_the_ask_shape_zero_items_then_one_passed_polls_a_typed_verdict_at_once(repo, tmp_path: Path) -> None:
    log = (
        "rootdir: /repo/sub\nconfigfile: pytest.ini\n3 workers [0 items]\n\n"
        "=========================== no tests ran in 17.51s ============================\n"
        "3 workers [1 item]\n\n======================== 1 passed in 135.47s (0:02:15) ========================\n"
    )
    path = _running(repo, log)
    assert _poll(repo, tmp_path) == 2
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "error" and record["zero_run_cause"] == "test_infra_failure"


def test_launch_plan_foreign_wrapper_command_runs_under_the_declared_pin(repo, tmp_path, monkeypatch) -> None:
    pin = _distinct_pin(tmp_path, monkeypatch)
    monkeypatch.delenv("COORDINATOR_FAST_TEST_CMD")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "run-tests.py").write_text("", encoding="utf-8")
    _declare(repo, fast_test_cmd='"python3 scripts/run-tests.py"', targeted_test_python=f'"{pin}"')
    base, _groups = retest_targeted._launch_plan(repo, ["test_a.py"])
    assert base[:2] == [pin, "scripts/run-tests.py"]
    (repo / "coordinator.local.md").write_text('---\nfast_test_cmd: "python3 scripts/run-tests.py"\n---\n', encoding="utf-8")
    base, _groups = retest_targeted._launch_plan(repo, ["test_a.py"])
    assert base[0] != pin and base[1] == "scripts/run-tests.py"


def test_a_real_pass_records_passes_and_skips_by_repo_path(tmp_path, monkeypatch) -> None:
    from coordinator_core.testing import spawn_depth

    monkeypatch.delenv(spawn_depth.ENV_KEY, raising=False)
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "python -m pytest -q")
    body = "import pytest\n\ndef test_a():\n    {}\n\n@pytest.mark.parametrize('x', ['a b'])\ndef test_b(x):\n    pass\n"
    for where, first in (("tests", "pass"), ("sub/tests", "pytest.skip('no data file')")):
        (tmp_path / where).mkdir(parents=True)
        (tmp_path / where / "test_s.py").write_text(body.format(first), encoding="utf-8")
    (tmp_path / "sub" / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    log = tmp_path / "l.log"
    result = retest_targeted._run_pass(
        retest_targeted._run_argv, tmp_path, ["tests/test_s.py", "sub/tests/test_s.py"], log, time.monotonic() + 60)
    assert result[0] == "pass", log.read_text(encoding="utf-8")
    record: dict = {}
    retest_targeted._stamp_session_facts(record, log, True, result[2], tmp_path)
    assert sorted(record["passed_tests"]) == [
        "sub/tests/test_s.py::test_b[a b]", "tests/test_s.py::test_a", "tests/test_s.py::test_b[a b]"]
    assert record["skips"] == [{"file": "sub/tests/test_s.py", "line": 4, "count": 1, "reason": "no data file"}]
