"""test_leg_run over a throwaway repo: the test-shaped verdict, the spawn budget, the one deadline."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

PIN = f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n'
FAIL_ID = "tests/test_a.py::test_fails"
PASS_ID = "tests/test_a.py::test_passes"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(PIN, encoding="utf-8")
    (root / "tests" / "test_a.py").write_text(
        "def test_passes():\n    assert True\n\ndef test_fails():\n    assert 1 == 2\n", encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _view(argv) -> list[str]:
    """`argv` with an ids-runner spawn read back as `[exe, -m, pytest, *flags, *ids]`; any other argv unchanged."""
    argv = list(argv)
    if tlr._IDS_RUNNER not in argv:
        return argv
    at = argv.index(tlr._IDS_RUNNER)
    ids = [i for i in Path(argv[at + 1]).read_text(encoding="utf-8").split("\n") if i]
    return [*argv[:at - 1], "-m", "pytest", *argv[at + 2:], *ids]


def _spawns(monkeypatch) -> list[list[str]]:
    seen: list[list[str]] = []
    real = subprocess.run

    def counting(argv, *a, **kw):
        view = _view(argv)
        if "pytest" in view:
            seen.append(view)
        return real(argv, *a, **kw)

    monkeypatch.setattr(tlr.subprocess, "run", counting)
    return seen


def _main(argv: list[str], out: Path) -> tuple[int, dict]:
    cut = argv.index("--")
    code = tlr.main([*argv[:cut], "--out", str(out), *argv[cut:]])
    return code, json.loads(out.read_text(encoding="utf-8"))


def test_red_scope_reports_failing_ids_in_test_shape(repo, tmp_path):
    code, data = _main(["--", "tests/test_a.py"], tmp_path / "o.json")
    assert code == 0
    assert data["status_after"] == "fail"
    assert data["failing"] == [FAIL_ID]
    assert data["failing_detail"][0]["node_id"] == FAIL_ID and data["failing_detail"][0]["message"]
    assert data["passed_alone"] == [] and data["pre_existing"] == [] and data["passed_at_base"] == []
    assert data["reverted"] == [] and data["diff_named"] == []
    assert data["over_budget"] is False and data["budget_s"] == tlr.TEST_LEG_MINUTES_BUDGET * 60


def test_all_green_scope_spawns_exactly_one_pytest(repo, tmp_path, monkeypatch):
    seen = _spawns(monkeypatch)
    code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert code == 0 and data["status_after"] == "pass" and data["failing"] == []
    assert len(seen) == 1


def _raw_pytest(monkeypatch, rc, lines, stderr="", stdout=""):
    """Stub `_pytest` the way the production one reports: (rc, lines), the raw streams on `_RAW`."""
    def fake(*_args, **_kw):
        tlr._RAW.append((stderr, stdout))
        return rc, lines

    monkeypatch.setattr(tlr, "_pytest", fake)


def test_usage_error_with_named_nodes_records_raw_phase_diagnostics(repo, tmp_path, monkeypatch):
    calls = []

    def usage_error(targets, *_):
        calls.append(targets)
        tlr._RAW.append(("x" * 5000 + "bad option", ""))
        return 4, [f"ERROR {PASS_ID}"]

    monkeypatch.setattr(tlr, "_pytest", usage_error)
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["failing"] == [PASS_ID]
    assert data["status_after"] == "fail"
    assert data["pytest_phases"] == [{"exit_code": 4, "stderr": "x" * 4086 + "bad option",
                                       "stdout": "", "encoding": "utf-8"}]
    assert calls == [[PASS_ID]]


def test_delivery_markdown_is_excluded_from_pytest_targets(repo, tmp_path, monkeypatch):
    delivery = "delivery.md"
    (repo / delivery).write_text("# Delivery\n", encoding="utf-8")
    seen = _spawns(monkeypatch)
    _code, data = _main(["--", delivery, PASS_ID], tmp_path / "o.json")
    assert (data["status"], data["tests_run"]) == ("pass", 1)
    assert data["not_a_test"] == [delivery]
    assert seen[0][-1] == PASS_ID and delivery not in seen[0]


def test_only_fixture_setup_errors_do_not_rerun_or_measure_named_tests(repo, tmp_path, monkeypatch):
    (repo / "tests" / "conftest.py").write_text(
        "import pytest\n@pytest.fixture(autouse=True)\ndef broken():\n    raise RuntimeError('setup broke')\n",
        encoding="utf-8",
    )
    seen = _spawns(monkeypatch)
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert (data["status"], data["tests_run"], len(seen)) == ("error", 0, 1)


def test_pytest_inherits_explicit_coordinator_settings_home(repo, tmp_path, monkeypatch):
    settings = str(tmp_path / "explicit-settings")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", settings)
    (repo / "tests" / "test_a.py").write_text(
        f"import os\ndef test_passes():\n    assert os.environ['COORDINATOR_SETTINGS_HOME'] == {settings!r}\n",
        encoding="utf-8",
    )
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert (data["status"], data["tests_run"]) == ("pass", 1)


def test_red_scope_spawns_three_pytests_and_one_measure(repo, tmp_path, monkeypatch):
    seen = _spawns(monkeypatch)
    measured = []

    def fake_measure(sha, head_sha, ids, cwd, timeout_s=None):
        measured.append((sha, head_sha, list(ids), timeout_s))
        return {"red": [FAIL_ID], "export": "ok", "runner_exit": 1, "passed_at_base": []}

    monkeypatch.setattr(tlr.reverify_base_measure, "measure", fake_measure)
    _code, data = _main(["--base-sha", "b" * 40, "--", "tests/test_a.py"], tmp_path / "o.json")
    assert len(seen) == 3
    assert seen[1][-1] == FAIL_ID and seen[2][-1] == FAIL_ID
    assert len(measured) == 1 and measured[0][:3] == ("b" * 40, None, [FAIL_ID])
    assert measured[0][3] is not None and measured[0][3] <= tlr.TEST_LEG_MINUTES_BUDGET * 60
    assert data["pre_existing"] == [FAIL_ID]
    assert "unverified_at_base" not in data


def test_a_base_whose_runner_never_started_names_the_reds_unverified_not_pre_existing(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(tlr.reverify_base_measure, "measure", lambda *a, **k: {
        "red": [], "export": "ok", "runner_exit": None, "passed_at_base": []})
    _code, data = _main(["--base-sha", "b" * 40, "--", "tests/test_a.py"], tmp_path / "o.json")
    assert data["unverified_at_base"] == [FAIL_ID]
    assert data["pre_existing"] == [] and data["passed_at_base"] == []


def test_head_sha_is_passed_through_to_the_measure(repo, tmp_path, monkeypatch):
    measured = []

    def fake_measure(sha, head_sha, ids, cwd, timeout_s=None):
        measured.append(head_sha)
        return {"red": [], "export": "ok", "runner_exit": 0, "passed_at_base": [FAIL_ID]}

    monkeypatch.setattr(tlr.reverify_base_measure, "measure", fake_measure)
    _code, data = _main(["--base-sha", "b" * 40, "--head-sha", "HEAD", "--", FAIL_ID], tmp_path / "o.json")
    assert measured == ["HEAD"] and data["passed_at_base"] == [FAIL_ID]


def test_no_base_sha_never_measures(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(tlr.reverify_base_measure, "measure",
                        lambda *a, **k: pytest.fail("measure called without --base-sha"))
    _main(["--", FAIL_ID], tmp_path / "o.json")


def test_flaky_red_that_passes_on_the_rerun_is_passed_alone(repo, tmp_path):
    (repo / "tests" / "test_flaky.py").write_text(
        "import pathlib\n\ndef test_flaky():\n    m = pathlib.Path(__file__).with_name('seen')\n"
        "    first = not m.exists()\n    m.write_text('x')\n    assert not first\n", encoding="utf-8")
    _code, data = _main(["--", "tests/test_flaky.py"], tmp_path / "o.json")
    assert data["failing"] == ["tests/test_flaky.py::test_flaky"]
    assert data["passed_alone"] == ["tests/test_flaky.py::test_flaky"]


def test_pytest_exit_with_no_parsed_red_is_a_fail_never_a_pass(repo, tmp_path):
    (repo / "tests" / "empty_dir").mkdir()
    code, data = _main(["--", "tests/empty_dir"], tmp_path / "o.json")
    assert code == 0 and data["status_after"] == "fail" and data["failing"] == []
    assert "exit 5" in data["failing_detail"][0]["message"]


def test_absent_only_targets_spawn_no_pytest_and_stamp_missing_target(repo, tmp_path, monkeypatch):
    seen = _spawns(monkeypatch)
    code, data = _main(["--", "tests/test_gone.py", "tests/test_gone2.py::test_x"], tmp_path / "o.json")
    assert seen == [] and code == 0 and data["over_budget"] is False
    assert data["zero_run_cause"] == ltt.ZERO_RUN_MISSING_TARGET == "missing-target"
    assert data["tests_run"] == 0 and data["status"] == "error" and data["status_after"] == "fail"
    assert data["missing_targets"] == ["tests/test_gone.py", "tests/test_gone2.py::test_x"]
    assert "tests/test_gone.py" in data["summary"] and "tests/test_gone2.py" in data["summary"]
    assert "engine-side" in ltt._ZERO_RUN_CAUSES[ltt.ZERO_RUN_MISSING_TARGET]


def test_mixed_present_and_absent_targets_run_only_the_present_ones(repo, tmp_path, monkeypatch):
    seen = _spawns(monkeypatch)
    _code, data = _main(["--", PASS_ID, "tests/test_gone.py"], tmp_path / "o.json")
    assert len(seen) == 1 and "tests/test_gone.py" not in seen[0] and PASS_ID in seen[0]
    assert data["missing_targets"] == ["tests/test_gone.py"]
    assert (data["tests_run"], data["status"], data["status_after"]) == (1, "pass", "pass")
    assert "zero_run_cause" not in data


def test_all_present_targets_record_no_missing_targets(repo, tmp_path):
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert "missing_targets" not in data


def test_collection_error_is_a_fail(repo, tmp_path):
    (repo / "tests" / "test_broken.py").write_text("import not_a_real_module_xyz\n", encoding="utf-8")
    _code, data = _main(["--", "tests/test_broken.py"], tmp_path / "o.json")
    assert data["status_after"] == "fail"


def test_over_budget_reports_timeout_and_exits_three(repo, tmp_path):
    (repo / "tests" / "test_slow.py").write_text(
        "import time\n\ndef test_slow():\n    time.sleep(30)\n", encoding="utf-8")
    code, data = _main(["--budget-s", "1", "--", "tests/test_slow.py"], tmp_path / "o.json")
    assert code == tlr.EXIT_TIMEOUT
    assert data["over_budget"] is True and data["status_after"] == "fail"
    assert data["summary"].startswith("timeout:") and data["failing_detail"] == []
    assert data["timeout"]["cause"] == "deadline" and data["timeout"]["budget_s"] == 1.0
    assert data["elapsed_s"] < 20


def test_one_deadline_spans_the_steps(repo, tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(tlr.time, "monotonic", lambda: clock[0])
    timeouts = []

    def fake_pytest(targets, cwd, remaining):
        timeouts.append(remaining)
        clock[0] += 40.0
        return 1, [f"FAILED {FAIL_ID} - assert"]

    monkeypatch.setattr(tlr, "_pytest", fake_pytest)
    data = tlr.run(["tests"], base_sha=None, head_sha=None, base_export_out=None, budget_s=100.0, cwd=str(repo))
    assert timeouts == [100.0, 60.0, 20.0] and data["over_budget"] is False


def test_base_measure_timeout_is_over_budget(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(tlr.reverify_base_measure, "measure",
                        lambda *a, **k: {"red": [], "export": "timeout", "runner_exit": None, "passed_at_base": []})
    code, data = _main(["--base-sha", "b" * 40, "--", FAIL_ID], tmp_path / "o.json")
    assert code == tlr.EXIT_TIMEOUT and data["over_budget"] is True and data["summary"].startswith("timeout:")


@pytest.mark.parametrize("argv", [
    ["--out", "o.json"],
    ["--out", "o.json", "--"],
    ["--", "tests"],
])
def test_malformed_argv_is_a_usage_error(argv, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert tlr.main(argv) == tlr.EXIT_USAGE
    assert not (tmp_path / "o.json").exists()


def test_red_and_green_scopes_report_tests_run_and_status(repo, tmp_path):
    _code, red = _main(["--", "tests/test_a.py"], tmp_path / "r.json")
    assert (red["tests_run"], red["tests_failed"], red["status"]) == (2, 1, "fail")
    assert "zero_run_cause" not in red
    _code, green = _main(["--", PASS_ID], tmp_path / "g.json")
    assert (green["tests_run"], green["tests_failed"], green["status"]) == (1, 0, "pass")
    assert "zero_run_cause" not in green


def test_timeout_reports_zero_tests_budget_exhausted(repo, tmp_path):
    (repo / "tests" / "test_slow.py").write_text("import time\n\ndef test_slow():\n    time.sleep(30)\n", encoding="utf-8")
    _code, data = _main(["--budget-s", "1", "--", "tests/test_slow.py"], tmp_path / "o.json")
    assert data["tests_run"] == 0 and data["status"] == "error"
    assert data["zero_run_cause"] == ltt.ZERO_RUN_BUDGET == "budget-exhausted"


def test_collection_error_reports_collection_failure(repo, tmp_path):
    (repo / "tests" / "test_broken.py").write_text("import not_a_real_module_xyz\n", encoding="utf-8")
    _code, data = _main(["--", "tests/test_broken.py"], tmp_path / "o.json")
    assert data["tests_run"] == 0 and data["status"] == "error"
    assert data["zero_run_cause"] == ltt.ZERO_RUN_COLLECTION == "collection-failure"


def test_usage_failure_keeps_bounded_stderr_and_process_exit(repo, monkeypatch):
    _raw_pytest(monkeypatch, 4, [], "x" * 5000 + "bad option")
    data = tlr.run([PASS_ID], base_sha=None, head_sha=None, base_export_out=None,
                   budget_s=20, cwd=str(repo))
    assert data["tests_run"] == 0
    assert data["zero_run_cause"] == tlr.ZERO_RUN_SELECTOR_ERROR
    assert data["pytest_exit_code"] == 4
    assert len(data["pytest_stderr"]) == 4096 and data["pytest_stderr"].endswith("bad option")


def _engine_import_error(repo: Path) -> None:
    (repo / "coordinator_core").mkdir()
    (repo / "coordinator_core" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "coordinator_core" / "dirty.py").write_text("from coordinator_core.clean import _GONE\n", encoding="utf-8")
    (repo / "coordinator_core" / "clean.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "tests" / "test_dirty.py").write_text(
        "from coordinator_core import dirty\n\ndef test_a():\n    assert True\n", encoding="utf-8")


def test_engine_module_import_error_reports_import_error_with_the_dirty_path(repo, tmp_path):
    _engine_import_error(repo)
    _code, data = _main(["--", "tests/test_dirty.py"], tmp_path / "o.json")
    assert data["tests_run"] == 0 and data["status"] == "error"
    assert data["zero_run_cause"] == ltt.ZERO_RUN_IMPORT_ERROR == "import-error"
    assert data["import_error"] == {"path": "coordinator_core/dirty.py", "run_id": None}
    assert "import-error" in ltt.zero_run_cause_note({"zero_run_cause": "import-error"}, "x")


def test_import_error_run_id_is_the_newest_record_holding_the_worktree_blob(repo, tmp_path):
    from coordinator_core.ops.dispatch_emit import kept_work, stranded_sibling

    _engine_import_error(repo)
    blob = kept_work.fingerprint(repo, "coordinator_core/dirty.py")
    for name, run in (("run-old", blob), ("run-other", "0" * 40)):
        stranded_sibling.write(repo / "state" / "warp" / name, {"coordinator_core/dirty.py": {"base": None, "run": run}})
    _code, data = _main(["--", "tests/test_dirty.py"], tmp_path / "o.json")
    assert data["import_error"] == {"path": "coordinator_core/dirty.py", "run_id": "run-old"}


def test_import_error_outside_the_engine_stays_collection_failure(repo, tmp_path):
    (repo / "tests" / "test_broken.py").write_text("import not_a_real_module_xyz\n", encoding="utf-8")
    _code, data = _main(["--", "tests/test_broken.py"], tmp_path / "o.json")
    assert data["zero_run_cause"] == ltt.ZERO_RUN_COLLECTION
    assert "import_error" not in data


@pytest.mark.parametrize("lines, path", [
    (["coordinator_core\\ops\\a.py:3: in <module>", "E   ImportError: cannot import name 'x'"], "coordinator_core/ops/a.py"),
    (['  File "C:\\r\\coordinator_core\\b.py", line 2, in <module>', "ModuleNotFoundError: No module named 'q'"],
     "coordinator_core/b.py"),
    (["coordinator_core/a.py:1: in <module>", "tests/t.py:2: in <module>", "E   ImportError: x"], "coordinator_core/a.py"),
    (["tests/t.py:2: in <module>", "E   ImportError: x"], None),
    (["E   ImportError: no frame"], None),
])
def test_import_error_path_parse_matches_both_separators_and_picks_the_engine_frame(lines, path):
    assert tlr._import_error_path(lines) == path


def test_empty_selection_reports_empty_selection(repo, tmp_path):
    (repo / "tests" / "empty_dir").mkdir()
    _code, data = _main(["--", "tests/empty_dir"], tmp_path / "o.json")
    assert data["tests_run"] == 0 and data["status"] == "error"
    assert data["zero_run_cause"] == ltt.ZERO_RUN_EMPTY == "empty-selection"


def test_successful_pytest_exit_without_completed_tests_is_infrastructure_error(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(tlr, "_pytest", lambda targets, cwd, remaining: (0, ["1 deselected in 0.01s"]))
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert (data["tests_run"], data["status"], data["status_after"]) == (0, "error", "fail")
    assert data["zero_run_cause"] == ltt.ZERO_RUN_EMPTY
    assert data["failing_detail"] == [{"node_id": "test_leg_run", "message": "ran zero tests (empty-selection)"}]


def _fresh():
    return {"status_after": "fail", "failing": [], "failing_detail": []}


@pytest.mark.parametrize("rc", [0, 5])
def test_all_skipped_selection_is_not_applicable_not_empty_selection(rc):
    result = _fresh()
    tlr._tally(result, rc, ["1 skipped in 0.01s"])
    assert result["status_after"] == "pass" and result["status"] == "pass"
    assert result["tests_run"] == 0 and result["tests_skipped"] == 1 and result["selection_skipped"] is True
    assert "zero_run_cause" not in result and not result["failing_detail"]


def test_all_skipped_rc5_drops_the_synthesised_no_failing_id_detail():
    result = {"status_after": "fail", "failing": [], "failing_detail": [{"node_id": "pytest", "message": "pytest exit 5"}]}
    tlr._tally(result, 5, ["1 skipped in 0.01s"])
    assert result["status_after"] == "pass" and result["failing_detail"] == []


def test_nothing_collected_and_nothing_skipped_stays_empty_selection():
    result = _fresh()
    tlr._tally(result, 5, ["no tests ran in 0.01s"])
    assert result["status_after"] == "fail" and result["zero_run_cause"] == ltt.ZERO_RUN_EMPTY
    assert "selection_skipped" not in result


def test_skipped_with_a_collection_error_is_not_not_applicable():
    result = _fresh()
    tlr._tally(result, 5, ["1 skipped, 1 error in 0.01s"])
    assert result["status_after"] == "fail" and "selection_skipped" not in result


def test_skipped_with_an_exit_code_outside_0_and_5_is_not_not_applicable():
    result = _fresh()
    tlr._tally(result, 2, ["1 skipped in 0.01s"])
    assert result["status_after"] == "fail" and "selection_skipped" not in result


def test_mixed_pass_and_skip_counts_only_the_passed():
    result = {"status_after": "pass", "failing": [], "failing_detail": []}
    tlr._tally(result, 0, ["2 passed, 3 skipped in 0.01s"])
    assert (result["tests_run"], result["status"], result["status_after"]) == (2, "pass", "pass")
    assert "selection_skipped" not in result and "zero_run_cause" not in result


def test_a_leg_whose_only_test_is_a_strict_xfail_ran_one_test(repo, tmp_path):
    (repo / "tests" / "test_xf.py").write_text(
        "import pytest\n\n@pytest.mark.xfail(strict=True, reason='known')\ndef test_known():\n    assert 1 == 2\n",
        encoding="utf-8")
    _code, data = _main(["--", "tests/test_xf.py"], tmp_path / "o.json")
    assert (data["tests_run"], data["tests_failed"], data["status"], data["status_after"]) == (1, 0, "pass", "pass")
    assert "zero_run_cause" not in data


def test_xfailed_and_xpassed_summary_counts_are_completed_tests(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(tlr, "_pytest", lambda targets, cwd, remaining: (0, ["1 xfailed, 1 xpassed in 0.01s"]))
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["tests_run"] == 2 and "zero_run_cause" not in data


def test_pytest_usage_error_retains_stderr_in_test_receipt(repo, tmp_path, monkeypatch):
    def usage_error(*args, **kwargs):
        return tlr.subprocess.CompletedProcess(args[0], 4, "", "ERROR: fixture conftest could not be loaded\n")

    monkeypatch.setattr(tlr.subprocess, "run", usage_error)
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert (data["tests_run"], data["status"]) == (0, "error")
    assert "ERROR: fixture conftest could not be loaded" in data["failing_detail"][0]["message"]


@pytest.mark.parametrize("prefix", ["", "    E   "])
def test_bare_settings_exception_is_reported_as_environment_detail(prefix):
    node = "tests/test_round_trip_translation_loop_lift.py::test_round_trip"
    exc = "SettingsKeyUnresolved: repos.project_rag_ue_addon is not set"
    output = f"_____ test_round_trip _____\n{prefix}{exc}\n===== short test summary info =====\nFAILED {node}"
    assert tlr._detail(output, [node])[node] == f"environment: machine-local settings key unreadable ({exc})"


def test_killed_child_reports_killed(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(tlr, "_pytest", lambda targets, cwd, remaining: (-9, []))
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["tests_run"] == 0 and data["status"] == "error"
    assert data["zero_run_cause"] == ltt.ZERO_RUN_KILLED == "killed"
    assert "killed" in ltt.zero_run_cause_note({"zero_run_cause": "killed"}, "x")


BIN_TEST = "coordinator/bin/tests/test_bin_tool.py"


def test_the_pytest_child_has_no_shell_and_uses_the_running_interpreter(repo, tmp_path, monkeypatch):
    seen = _spawns(monkeypatch)
    _main(["--", PASS_ID], tmp_path / "o.json")
    from coordinator_core import pyresolve

    assert seen[0][0] == pyresolve.pytest_python(Path.cwd()) and seen[0][1:3] == ["-m", "pytest"]


def test_a_pytest_less_engine_interpreter_still_runs_the_leg_under_a_pytest_importing_one(repo, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit import interpreter_pin as ip

    real = sys.executable
    fake = str(tmp_path / "no-pytest" / "python.exe")
    (repo / "coordinator_core").mkdir()
    (repo / "coordinator.local.md").unlink()
    monkeypatch.setattr(sys, "executable", fake)
    monkeypatch.setattr(ip, "resolve_test_runner_python", lambda root: SimpleNamespace(command=None, source="none", defect=None))
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: cmd == real)
    monkeypatch.setattr(ip, "_fallback_candidates", lambda: [fake, real])
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert (data["tests_run"], data["status"], data["status_after"]) == (1, "pass", "pass")
    assert data["interpreter"] == real and "zero_run_cause" not in data


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    """A committed repo (a passing HEAD test) whose mirror Temp is private to the test."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "grepo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(PIN, encoding="utf-8")
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_mod.py").write_text("from pkg.mod import VALUE\n\ndef test_value():\n    assert VALUE == 1\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root


ENGINE_ROOT_PROBE = ("import os\n\ndef test_engine_root():\n"
                     "    root = os.environ.get('COORDINATOR_ENGINE_ROOT', '')\n"
                     "    assert root and os.path.isdir(os.path.join(root, 'coordinator_core'))\n")


@pytest.mark.spawns_process
@pytest.mark.parametrize("state", ["unset", "empty"])
def test_a_foreign_repo_launch_with_no_engine_root_gets_the_engine_root_and_a_pytest_interpreter(
        git_repo, tmp_path, monkeypatch, state):
    from coordinator_core import pyresolve

    (git_repo / "tests" / "test_probe.py").write_text(ENGINE_ROOT_PROBE, encoding="utf-8")
    _git(git_repo, "add", "-A")
    _git(git_repo, "commit", "-q", "-m", "probe")
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)
    if state == "empty":
        monkeypatch.setenv("COORDINATOR_ENGINE_ROOT", "")
    envs: list[dict] = []
    real = subprocess.run

    def spy(argv, *a, **kw):
        envs.append(kw.get("env") or {})
        return real(argv, *a, **kw)

    monkeypatch.setattr(tlr.subprocess, "run", spy)
    _code, data = _main(["--", "tests/test_probe.py"], tmp_path / "o.json")
    assert (data["tests_run"], data["status"], data["status_after"]) == (1, "pass", "pass")
    assert data["interpreter"] == pyresolve.pytest_python(git_repo)
    assert any(e.get("COORDINATOR_ENGINE_ROOT") == pyresolve.engine_root({}) for e in envs)


def test_engine_root_refuses_with_a_named_remedy_when_nothing_resolves(tmp_path, monkeypatch):
    from coordinator_core import pyresolve

    monkeypatch.setattr(pyresolve, "_machine_local_get", lambda key: None)
    monkeypatch.setattr(pyresolve, "__file__", str(tmp_path / "pyresolve.py"))
    with pytest.raises(RuntimeError, match="machine-local set repos.agent_klabauter"):
        pyresolve.engine_root({"COORDINATOR_ENGINE_ROOT": ""})


def test_engine_root_keeps_a_valid_inherited_value(tmp_path):
    from coordinator_core import pyresolve

    (tmp_path / "coordinator_core").mkdir()
    assert pyresolve.engine_root({"COORDINATOR_ENGINE_ROOT": str(tmp_path)}) == str(tmp_path)


UNTRACKED = "tests/test_untracked_new.py"


@pytest.mark.spawns_process
def test_an_untracked_target_the_run_wrote_is_run_not_missing_target(git_repo, tmp_path):
    (git_repo / UNTRACKED).write_text("def test_new():\n    assert True\n", encoding="utf-8")
    _code, data = _main(["--", UNTRACKED], tmp_path / "o.json")
    assert "missing_targets" not in data and data.get("zero_run_cause") != ltt.ZERO_RUN_MISSING_TARGET
    assert (data["tests_run"], data["status"], data["status_after"]) == (1, "pass", "pass")
    assert UNTRACKED in data["own_tree"]["overlaid"]


@pytest.mark.spawns_process
def test_an_untracked_target_is_run_on_the_clone_leg_too(git_repo, tmp_path):
    (git_repo / UNTRACKED).write_text("def test_new():\n    assert True\n", encoding="utf-8")
    head = _git(git_repo, "rev-parse", "HEAD")
    _code, data = _main(["--head-sha", head, "--touched", "pkg/mod.py", "--", UNTRACKED], tmp_path / "o.json")
    assert "missing_targets" not in data and data.get("zero_run_cause") != ltt.ZERO_RUN_MISSING_TARGET
    assert data["tests_run"] >= 1 and data["status_after"] == "pass"


@pytest.mark.spawns_process
def test_a_target_in_neither_head_nor_the_worktree_is_still_missing_target(git_repo, tmp_path):
    _code, data = _main(["--", "tests/test_nowhere.py"], tmp_path / "o.json")
    assert data["zero_run_cause"] == ltt.ZERO_RUN_MISSING_TARGET
    assert data["missing_targets"] == ["tests/test_nowhere.py"]


OVERFLOW = 32 * 1024


def _many_reds(repo: Path, n: int = 500) -> str:
    (repo / "tests" / "test_many.py").write_text(
        "".join(f"def test_red_{i:04d}_{'x' * 40}():\n    assert False\n" for i in range(n)), encoding="utf-8")
    return "tests/test_many.py"


def test_a_reds_list_over_32k_chars_settles_with_no_id_on_argv(repo, monkeypatch):
    target = _many_reds(repo)
    argvs: list[list[str]] = []
    real = subprocess.run

    def watch(argv, *a, **kw):
        argvs.append(list(argv))
        return real(argv, *a, **kw)

    measured: list[list[str]] = []

    def fake_measure(sha, head_sha, ids, cwd, timeout_s=None):
        measured.append(list(ids))
        return {"red": list(ids), "export": "ok", "runner_exit": 1, "passed_at_base": []}

    monkeypatch.setattr(tlr.subprocess, "run", watch)
    monkeypatch.setattr(tlr.reverify_base_measure, "measure", fake_measure)
    data = tlr.run([target], base_sha=BASE, head_sha=None, base_export_out=None, budget_s=300.0, cwd=str(repo))
    assert len(data["failing"]) == 500 and sum(len(i) for i in data["failing"]) > OVERFLOW
    assert data["status_after"] == "fail" and data["over_budget"] is False and data["tests_run"] == 500
    assert data["passed_alone"] == [] and data["pre_existing"] == data["failing"]
    assert measured == [data["failing"]]
    assert len(argvs) == 3 and all(sum(len(a) for a in argv) < OVERFLOW for argv in argvs)


def test_a_spawn_oserror_is_a_fail_verdict_naming_the_error(repo, monkeypatch):
    def too_long(targets, cwd, remaining):
        raise OSError(206, "The filename or extension is too long")

    monkeypatch.setattr(tlr, "_pytest", too_long)
    data = tlr.run(["tests/test_a.py"], base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0, cwd=str(repo))
    assert data["status_after"] == "fail" and data["over_budget"] is False and data["status"] == "error"
    assert data["failing_detail"] and "too long" in data["failing_detail"][-1]["message"]
    assert "OSError" in data["summary"] and data["zero_run_cause"]


def test_a_spawn_oserror_in_the_clone_leg_is_a_fail_verdict_too(repo, monkeypatch):
    def boom(*a, **k):
        raise OSError(206, "command line too long")

    monkeypatch.setattr(tlr, "_clone_leg", boom)
    data = tlr.run(["tests/test_a.py"], base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0,
                   cwd=str(repo), touched=["pkg/mod.py"])
    assert data["status_after"] == "fail" and data["new_red"] == []
    assert "command line too long" in data["failing_detail"][-1]["message"]


def test_the_clone_leg_argv_carries_its_ids_in_a_file_under_the_run_holder(repo, tmp_path):
    ids = [f"tests/test_many.py::test_red_{i:04d}_{'x' * 40}" for i in range(500)]
    holder = tmp_path / "holder"
    bt = holder / "bt"
    bt.mkdir(parents=True)
    argv = tlr._argv(repo, repo, bt, ids)
    assert sum(len(a) for a in argv) < OVERFLOW and not set(ids) & set(argv)
    assert argv[:3] == [argv[0], "-c", tlr._IDS_RUNNER] and "--continue-on-collection-errors" in argv
    assert Path(argv[3]).parent == holder and Path(argv[3]).read_text(encoding="utf-8").split() == ids


BASE = "b" * 40
TRIPWIRE = "tests/test_tripwire.py"


def _tripwires(monkeypatch, files):
    monkeypatch.setattr(tlr.reverify_scope, "select_tests",
                        lambda root, base, head="HEAD": {"tests": [], "changed": [], "fully_mapped": True,
                                                         "notice": "", "tripwires": list(files)})


def _write_tripwire(repo: Path, body: str) -> None:
    (repo / TRIPWIRE).write_text(body, encoding="utf-8")


def test_a_tripwire_overrun_keeps_the_edited_file_results_with_no_budget_flag(repo, tmp_path, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "import time\n\ndef test_slow():\n    time.sleep(60)\n")
    monkeypatch.setattr(tlr, "TEST_LEG_MINUTES_BUDGET", 20 / 60)
    monkeypatch.setattr(tlr, "TRIPWIRE_BUDGET_S", 8.0)
    code, data = _main(["--base-sha", BASE, "--", PASS_ID, TRIPWIRE], tmp_path / "o.json")
    assert code == tlr.EXIT_OK and data["over_budget"] is False
    assert data["tests_run"] > 0 and data["status"] == "pass" and data["status_after"] == "pass"
    assert data[ltt.TRIPWIRES_NOT_RUN_KEY] == [TRIPWIRE] and data[ltt.IMPORTER_OVERRUN_KEY] is True
    assert data["failing"] == []


def test_a_phase_one_overrun_is_still_over_budget(repo, tmp_path, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    (repo / "tests" / "test_slow.py").write_text("import time\n\ndef test_slow():\n    time.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(tlr, "TRIPWIRE_BUDGET_S", 1.0)
    code, data = _main(["--base-sha", BASE, "--budget-s", "4", "--", "tests/test_slow.py", TRIPWIRE],
                       tmp_path / "o.json")
    assert code == tlr.EXIT_TIMEOUT and data["over_budget"] is True and data["tests_run"] == 0
    assert ltt.TRIPWIRES_NOT_RUN_KEY not in data


def test_a_completed_tripwire_phase_merges_counts_and_charges_its_reds(repo, tmp_path, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert False\n")
    tw_id = f"{TRIPWIRE}::test_t"
    measured = []

    def fake_measure(sha, head, ids, cwd, timeout_s=None):
        measured.append(list(ids))
        return {"red": list(ids), "export": "ok", "runner_exit": 1, "passed_at_base": []}

    monkeypatch.setattr(tlr.reverify_base_measure, "measure", fake_measure)
    out = tmp_path / "export.txt"
    _code, data = _main(["--base-sha", BASE, "--base-export-out", str(out), "--", PASS_ID, TRIPWIRE], tmp_path / "o.json")
    assert data["failing"] == [tw_id] and data["pre_existing"] == [tw_id] and measured == [[tw_id]]
    assert (data["tests_run"], data["tests_failed"]) == (2, 1)
    assert ltt.IMPORTER_OVERRUN_KEY not in data and ltt.TRIPWIRES_NOT_RUN_KEY not in data
    assert f"FAILED {tw_id}" in out.read_text(encoding="utf-8")


def test_a_tripwire_settle_overrun_keeps_the_red_charged(repo, tmp_path, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert False\n")
    monkeypatch.setattr(tlr.reverify_base_measure, "measure",
                        lambda *a, **k: {"red": [], "export": "timeout", "runner_exit": None, "passed_at_base": []})
    _code, data = _main(["--base-sha", BASE, "--", PASS_ID, TRIPWIRE], tmp_path / "o.json")
    assert data["failing"] == [f"{TRIPWIRE}::test_t"] and data["over_budget"] is False
    assert data[ltt.IMPORTER_OVERRUN_KEY] is True and data[ltt.TRIPWIRES_NOT_RUN_KEY] == [TRIPWIRE]
    assert data["status_after"] == "fail" and data["pre_existing"] == [] and data["tests_run"] == 2


def test_phase_one_gets_the_deadline_less_the_tripwire_reserve(repo, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(tlr.time, "monotonic", lambda: clock[0])
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    monkeypatch.setattr(tlr, "TRIPWIRE_BUDGET_S", 30.0)
    timeouts = []

    def fake_pytest(targets, cwd, remaining):
        timeouts.append(remaining)
        clock[0] += 10.0
        return 0, ["1 passed in 1s"]

    monkeypatch.setattr(tlr, "_pytest", fake_pytest)
    tlr.run([PASS_ID, TRIPWIRE], base_sha=BASE, head_sha=None, base_export_out=None, budget_s=100.0, cwd=str(repo))
    assert timeouts == [70.0, 90.0]


def test_a_budget_not_above_the_reserve_gives_phase_one_the_whole_deadline(repo, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    monkeypatch.setattr(tlr, "TRIPWIRE_BUDGET_S", 150.0)
    timeouts = []
    monkeypatch.setattr(tlr, "_pytest", lambda targets, cwd, remaining: (timeouts.append(remaining), (0, ["1 passed in 1s"]))[1])
    tlr.run([PASS_ID, TRIPWIRE], base_sha=BASE, head_sha=None, base_export_out=None, budget_s=100.0, cwd=str(repo))
    assert timeouts[0] > 99.0


@pytest.mark.parametrize("base_sha, scope", [(None, "fail"), (BASE, "raise")])
def test_no_base_or_an_unreadable_diff_stays_one_phase(repo, monkeypatch, base_sha, scope):
    _write_tripwire(repo, "def test_t():\n    assert True\n")

    def select(root, base, head="HEAD"):
        if scope == "fail":
            raise AssertionError("select_tests must not run without a base_sha")
        raise ValueError("unknown base")

    monkeypatch.setattr(tlr.reverify_scope, "select_tests", select)
    calls = []
    monkeypatch.setattr(tlr, "_pytest", lambda targets, cwd, remaining: (calls.append(list(targets)), (0, ["2 passed in 1s"]))[1])
    tlr.run([PASS_ID, TRIPWIRE], base_sha=base_sha, head_sha=None, base_export_out=None, budget_s=100.0, cwd=str(repo))
    assert calls == [[PASS_ID, TRIPWIRE]]


def test_a_selection_lacking_the_tripwires_key_runs_one_phase_over_every_target(repo, monkeypatch):
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    monkeypatch.setattr(tlr.reverify_scope, "select_tests",
                        lambda root, base, head="HEAD": {"tests": [], "changed": [], "fully_mapped": True, "notice": ""})
    calls = []
    monkeypatch.setattr(tlr, "_pytest", lambda targets, cwd, remaining: (calls.append(list(targets)), (0, ["2 passed in 1s"]))[1])
    data = tlr.run([PASS_ID, TRIPWIRE], base_sha=BASE, head_sha=None, base_export_out=None, budget_s=100.0, cwd=str(repo))
    assert calls == [[PASS_ID, TRIPWIRE]] and data["status_after"] == "pass"


@pytest.mark.parametrize("selection_extra", [{}, {"tripwires": None}])
def test_a_selection_without_tripwires_still_runs_every_target_through_the_real_pytest(
        repo, tmp_path, monkeypatch, selection_extra):
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    selection = {"tests": [PASS_ID, TRIPWIRE], "changed": [], "fully_mapped": True, "notice": "", **selection_extra}
    monkeypatch.setattr(tlr.reverify_scope, "select_tests", lambda root, base, head="HEAD": selection)
    code, data = _main(["--base-sha", BASE, "--", PASS_ID, TRIPWIRE], tmp_path / "o.json")
    assert code == tlr.EXIT_OK and data["tests_run"] == 2 and data["status_after"] == "pass"
    assert ltt.TRIPWIRES_NOT_RUN_KEY not in data


def _fake_pytest_then(monkeypatch, replies):
    """`_pytest` answering each call from `replies` in order; an exception instance is raised."""
    calls: list[list[str]] = []
    queue = list(replies)

    def fake(targets, cwd, remaining):
        calls.append(list(targets))
        reply = queue.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return tuple(reply)

    monkeypatch.setattr(tlr, "_pytest", fake)
    return calls


def test_a_second_phase_timeout_keeps_the_phase_one_count_and_names_the_unreached_files(repo, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    calls = _fake_pytest_then(monkeypatch, [(0, ["3 passed in 1s"]), subprocess.TimeoutExpired("pytest", 1)])
    data = tlr.run([PASS_ID, TRIPWIRE], base_sha=BASE, head_sha=None, base_export_out=None, budget_s=100.0,
                   cwd=str(repo))
    assert calls == [[PASS_ID], [TRIPWIRE]]
    assert data["tests_run"] == 3 and ltt.ZERO_RUN_CAUSE_KEY not in data
    assert data[ltt.TRIPWIRES_NOT_RUN_KEY] == [TRIPWIRE] and data["over_budget"] is False


def test_a_deadline_after_phase_one_keeps_its_count_instead_of_zeroing_it(repo, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    red = f"FAILED {FAIL_ID} - assert 1 == 2"
    _fake_pytest_then(monkeypatch, [(1, [red, "1 passed, 1 failed in 1s"]), (1, [red, "1 failed in 1s"]),
                                      (1, [red, "1 failed in 1s"])])
    monkeypatch.setattr(tlr.reverify_base_measure, "measure",
                        lambda *a, **k: {"red": [], "export": "timeout", "runner_exit": None, "passed_at_base": []})
    data = tlr.run([PASS_ID, FAIL_ID, TRIPWIRE], base_sha=BASE, head_sha=None, base_export_out=None,
                   budget_s=100.0, cwd=str(repo))
    assert data["over_budget"] is True and data["tests_run"] == 2 and data["tests_failed"] == 1
    assert ltt.ZERO_RUN_CAUSE_KEY not in data
    assert data[ltt.TRIPWIRES_NOT_RUN_KEY] == [TRIPWIRE] and data[ltt.IMPORTER_OVERRUN_KEY] is True


def test_a_phase_one_deadline_with_no_completed_phase_still_reports_zero_tests(repo, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    _fake_pytest_then(monkeypatch, [subprocess.TimeoutExpired("pytest", 1)])
    data = tlr.run([PASS_ID, TRIPWIRE], base_sha=BASE, head_sha=None, base_export_out=None, budget_s=100.0,
                   cwd=str(repo))
    assert data["over_budget"] is True and data["tests_run"] == 0
    assert data[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_ZERO_COLLECTED and ltt.TRIPWIRES_NOT_RUN_KEY not in data


def test_an_over_cap_importer_stays_in_phase_two_through_tripwires_not_selected(repo, monkeypatch):
    pool = [f"tests/test_imp_{i:02d}.py" for i in range(tlr.reverify_scope.TRIPWIRE_BOUND + 5)]
    cap = tlr.reverify_scope.TRIPWIRE_BOUND
    monkeypatch.setattr(tlr.reverify_scope, "select_tests",
                        lambda root, base, head="HEAD": {"tests": [], "tripwires": pool[:cap],
                                                         "tripwires_not_selected": pool[cap:]})
    first, second = tlr._split_phases([PASS_ID, *pool], BASE, None, str(repo))
    assert first == [PASS_ID] and second == pool
    monkeypatch.setattr(tlr.reverify_scope, "select_tests",
                        lambda root, base, head="HEAD": {"tests": [], "tripwires": pool[:cap]})
    first, second = tlr._split_phases([PASS_ID, *pool], BASE, None, str(repo))
    assert first == [PASS_ID, *pool[cap:]] and second == pool[:cap]


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                         capture_output=True, text=True, check=True,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return out.stdout.strip()


@pytest.fixture
def dirty_repo(tmp_path, monkeypatch):
    """A committed repo whose `pkg/mod.py` imports and passes at HEAD; the mirror's system Temp is private to the test."""
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(PIN, encoding="utf-8")
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "tests" / "test_mod.py").write_text(
        "from pkg.mod import VALUE\n\ndef test_value():\n    assert VALUE == 1\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    monkeypatch.chdir(root)
    return root


@pytest.mark.spawns_process
def test_a_foreign_uncommitted_edit_never_changes_the_no_touched_verdict(dirty_repo, tmp_path):
    (dirty_repo / "pkg" / "mod.py").write_text("from pkg.absent import VALUE\n", encoding="utf-8")
    code, data = _main(["--", "tests/test_mod.py"], tmp_path / "o.json")
    assert code == 0 and (data["status"], data["status_after"], data["tests_run"]) == ("pass", "pass", 1)
    assert data["own_tree"]["overlaid"] == [] and "own_tree_skipped" not in data
    assert (dirty_repo / "pkg" / "mod.py").read_text(encoding="utf-8") == "from pkg.absent import VALUE\n"


@pytest.mark.spawns_process
def test_a_run_owned_uncommitted_edit_is_in_the_no_touched_verdict(dirty_repo, tmp_path):
    from coordinator_core.ops.dispatch_emit import kept_work, stranded_sibling

    (dirty_repo / "pkg" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    blob = kept_work.fingerprint(dirty_repo, "pkg/mod.py")
    stranded_sibling.write(dirty_repo / "state" / "warp" / "run-mine", {"pkg/mod.py": {"base": None, "run": blob}})
    _code, data = _main(["--", "tests/test_mod.py"], tmp_path / "o.json")
    assert data["own_tree"]["overlaid"] == ["pkg/mod.py"]
    assert data["status_after"] == "fail" and data["failing"] == ["tests/test_mod.py::test_value"]


def _run_with_untracked_source(repo: Path, tmp_path: Path, declared: bool, run_id: str = "") -> dict:
    """A run's new untracked source module imported by its new untracked test, plus a peer's untracked file."""
    (repo / "pkg" / "newmod.py").write_text("NEW = 7\n", encoding="utf-8")
    (repo / "pkg" / "peer.py").write_text("PEER = 1\n", encoding="utf-8")
    (repo / "tests" / "test_new.py").write_text(
        "from pkg.newmod import NEW\n\ndef test_new():\n    assert NEW == 7\n", encoding="utf-8")
    argv = ["--", "tests/test_new.py"]
    if declared:
        manifest = repo / "state" / "warp" / "run-mine" / "manifest.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"rows": [{"id": "C1", "writes": ["pkg/newmod.py", "tests/test_new.py"]}]}),
                            encoding="utf-8")
    if declared or run_id:
        argv = ["--run-id", "run-mine", *argv]
    return _main(argv, tmp_path / "o.json")[1]


@pytest.mark.spawns_process
def test_a_runs_declared_untracked_source_module_is_overlaid_so_its_new_test_runs(dirty_repo, tmp_path):
    data = _run_with_untracked_source(dirty_repo, tmp_path, declared=True)
    assert set(data["own_tree"]["overlaid"]) == {"tests/test_new.py", "pkg/newmod.py"}
    assert "pkg/peer.py" not in data["own_tree"]["overlaid"]
    assert (data["status_after"], data["tests_run"]) == ("pass", 1)


@pytest.mark.spawns_process
def test_an_out_file_in_a_halted_runs_scratch_directory_overlays_that_runs_own_tracked_edit(dirty_repo):
    """A halted run's record is in `state/warp/<run>` while its re-verify writes to `scratch/warp/<run>` with no
    --run-id: its own edits reach the mirror, a .py and a non-.py file alike."""
    (dirty_repo / "pkg" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    (dirty_repo / "pkg" / "data.txt").write_text("run\n", encoding="utf-8")
    (dirty_repo / "tests" / "test_new.py").write_text(
        "from pathlib import Path\n\nfrom pkg.mod import VALUE\n\n\ndef test_new():\n    assert VALUE == 2\n"
        "    assert (Path(__file__).parents[1] / 'pkg' / 'data.txt').read_text() == 'run\\n'\n", encoding="utf-8")
    writes = ["pkg/mod.py", "pkg/data.txt", "tests/test_new.py"]
    manifest = dirty_repo / "state" / "warp" / "run-mine" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"rows": [{"id": "C1", "writes": writes}]}), encoding="utf-8")
    out = dirty_repo / "scratch" / "warp" / "run-mine" / "retest.json"
    out.parent.mkdir(parents=True)
    _code, data = _main(["--", "tests/test_new.py"], out)
    assert set(data["own_tree"]["overlaid"]) == set(writes)
    assert (data["status_after"], data["tests_run"]) == ("pass", 1)


@pytest.mark.spawns_process
def test_an_undeclared_untracked_module_is_carried_only_because_the_overlaid_test_imports_it(dirty_repo, tmp_path):
    data = _run_with_untracked_source(dirty_repo, tmp_path, declared=False)
    assert set(data["own_tree"]["overlaid"]) == {"tests/test_new.py", "pkg/newmod.py"}
    assert "pkg/peer.py" not in data["own_tree"]["overlaid"]
    assert (data["status_after"], data["tests_run"]) == ("pass", 1)


def _freeze_review_scope(repo: Path, monkeypatch, files: list[str], peer_declares: list[str] = ()) -> None:
    """The run's review prep snapshot naming `files`, as `review.prep` leaves it, under a firing session."""
    from coordinator_core.ops.dispatch_emit import land_run, review_edits
    from coordinator_core.ops.review_slice_id import RUN_PREP_PLAN_STEM
    from coordinator_core.session.machinery_paths import share_dir

    snap = Path(share_dir(str(repo), "sess-1")) / f"{RUN_PREP_PLAN_STEM}-run-mine-abc123-prep.pre-review"
    snap.mkdir(parents=True)
    (snap / "manifest.json").write_text(json.dumps({"files": {f: "0" * 64 for f in files}}), encoding="utf-8")
    monkeypatch.setattr(land_run, "_firing_sessions", lambda *a, **k: {"sess-1"})
    monkeypatch.setattr(review_edits, "live_sibling_declared", lambda *a, **k: {p: "run-peer" for p in peer_declares})


@pytest.mark.spawns_process
def test_an_untracked_module_only_the_review_scope_names_is_overlaid_so_its_test_collects(
        dirty_repo, tmp_path, monkeypatch):
    _freeze_review_scope(dirty_repo, monkeypatch, ["pkg/newmod.py", "tests/test_new.py"])
    data = _run_with_untracked_source(dirty_repo, tmp_path, declared=False, run_id="run-mine")
    assert set(data["own_tree"]["overlaid"]) == {"tests/test_new.py", "pkg/newmod.py"}
    assert "pkg/peer.py" not in data["own_tree"]["overlaid"]
    assert (data["status_after"], data["tests_run"]) == ("pass", 1)


@pytest.mark.spawns_process
def test_a_review_scope_module_a_peer_run_declared_is_not_overlaid_as_the_runs_own_but_is_carried(
        dirty_repo, tmp_path, monkeypatch):
    _freeze_review_scope(dirty_repo, monkeypatch, ["pkg/newmod.py", "tests/test_new.py"], ["pkg/newmod.py"])
    data = _run_with_untracked_source(dirty_repo, tmp_path, declared=False, run_id="run-mine")
    assert data["own_tree"]["overlaid"][0] == "tests/test_new.py"
    assert "pkg/peer.py" not in data["own_tree"]["overlaid"]
    assert (data["status_after"], data["tests_run"]) == ("pass", 1)


def _tracked_source_with_new_symbol(repo: Path) -> None:
    """A committed test importing `NEWSYM`, which only the worktree version of tracked `pkg/mod.py` defines."""
    (repo / "tests" / "test_mod.py").write_text(
        "from pkg.mod import NEWSYM\n\ndef test_newsym():\n    assert NEWSYM == 5\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "importer")
    (repo / "pkg" / "mod.py").write_text("VALUE = 1\nNEWSYM = 5\n", encoding="utf-8")


@pytest.mark.spawns_process
def test_a_run_record_touched_tracked_source_whose_blob_moved_is_overlaid_so_its_symbol_imports(dirty_repo, tmp_path):
    from coordinator_core.ops.dispatch_emit import stranded_sibling

    _tracked_source_with_new_symbol(dirty_repo)
    stranded_sibling.write(dirty_repo / "state" / "warp" / "run-mine", {"pkg/mod.py": {"base": "a" * 40, "run": "b" * 40}})
    _code, data = _main(["--run-id", "run-mine", "--", "tests/test_mod.py"], tmp_path / "o.json")
    assert "pkg/mod.py" in data["own_tree"]["overlaid"]
    assert (data["status_after"], data["tests_run"]) == ("pass", 1)


@pytest.mark.spawns_process
def test_a_withheld_tracked_source_in_the_halt_index_is_overlaid_for_its_run(dirty_repo, tmp_path):
    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    _tracked_source_with_new_symbol(dirty_repo)
    halted_withheld_index.add_run(dirty_repo, "run-mine", ["pkg/mod.py"])
    _code, data = _main(["--run-id", "run-mine", "--", "tests/test_mod.py"], tmp_path / "o.json")
    assert "pkg/mod.py" in data["own_tree"]["overlaid"]
    assert (data["status_after"], data["tests_run"]) == ("pass", 1)


@pytest.mark.spawns_process
def test_another_runs_recorded_tracked_source_stays_at_head_and_so_does_an_unrecorded_one(dirty_repo, tmp_path):
    from coordinator_core.ops.dispatch_emit import stranded_sibling

    _tracked_source_with_new_symbol(dirty_repo)
    stranded_sibling.write(dirty_repo / "state" / "warp" / "run-peer", {"pkg/mod.py": {"base": "a" * 40, "run": "b" * 40}})
    _code, data = _main(["--run-id", "run-mine", "--", "tests/test_mod.py"], tmp_path / "o.json")
    assert "pkg/mod.py" not in data["own_tree"]["overlaid"]
    assert data["tests_run"] == 0


@pytest.mark.spawns_process
def test_a_recorded_source_whose_run_blob_equals_its_base_is_not_overlaid(dirty_repo, tmp_path):
    from coordinator_core.ops.dispatch_emit import stranded_sibling

    _tracked_source_with_new_symbol(dirty_repo)
    stranded_sibling.write(dirty_repo / "state" / "warp" / "run-mine", {"pkg/mod.py": {"base": "a" * 40, "run": "a" * 40}})
    _code, data = _main(["--run-id", "run-mine", "--", "tests/test_mod.py"], tmp_path / "o.json")
    assert "pkg/mod.py" not in data["own_tree"]["overlaid"]
    assert data["tests_run"] == 0


@pytest.mark.spawns_process
def test_a_red_settles_in_the_own_tree_so_foreign_dirt_cannot_pass_it_alone(dirty_repo, tmp_path):
    (dirty_repo / "tests" / "test_mod.py").write_text(
        "from pkg.mod import VALUE\n\ndef test_value():\n    assert VALUE == 2\n", encoding="utf-8")
    _git(dirty_repo, "add", "-A")
    _git(dirty_repo, "commit", "-q", "-m", "red")
    (dirty_repo / "pkg" / "mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    _code, data = _main(["--", "tests/test_mod.py"], tmp_path / "o.json")
    assert data["status_after"] == "fail" and data["failing"] == ["tests/test_mod.py::test_value"]
    assert data["passed_alone"] == [] and data["own_tree"]["overlaid"] == []


def test_a_mirror_that_cannot_be_prepared_runs_in_place_and_is_noted_never_refused(dirty_repo, tmp_path, monkeypatch):
    def busy(*a, **k):
        raise cov.ExportError("clean mirror busy")

    monkeypatch.setattr(cov, "_mirror_lock", busy)
    _code, data = _main(["--", "tests/test_mod.py"], tmp_path / "o.json")
    assert data["status_after"] == "pass" and "own_tree" not in data
    assert "clean mirror busy" in data["own_tree_skipped"]

    _code, pinned = _main(["--measured-tree", "--head-sha", _git(dirty_repo, "rev-parse", "HEAD"),
                           "--", "tests/test_mod.py"], tmp_path / "pinned.json")
    assert pinned["tests_run"] == 0 and pinned["status_after"] != "pass"
    assert "measured test tree unavailable" in pinned["summary"]


@pytest.mark.spawns_process
def test_an_own_tree_zero_run_never_names_a_dirty_root_file_as_the_foreign_dependency(dirty_repo, tmp_path):
    (dirty_repo / "tests" / "test_mod.py").write_text("from pkg.mod import helper\n", encoding="utf-8")
    _git(dirty_repo, "add", "tests/test_mod.py")
    _git(dirty_repo, "commit", "-q", "-m", "importer")
    (dirty_repo / "pkg" / "mod.py").write_text("VALUE = 1\ndef helper():\n    pass\n", encoding="utf-8")
    _code, data = _main(["--", "tests/test_mod.py"], tmp_path / "o.json")
    assert "own_tree" in data and data["tests_run"] == 0
    assert data.get(ltt.ZERO_RUN_CAUSE_KEY) != ltt.ZERO_RUN_FOREIGN_DEPENDENCY
    assert "_missing_import" not in data


@pytest.mark.spawns_process
def test_measured_leg_executes_pinned_commit_even_when_head_passes(dirty_repo, tmp_path):
    base = _git(dirty_repo, "rev-parse", "HEAD")
    (dirty_repo / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(dirty_repo, "commit", "-qam", "measured")
    measured = _git(dirty_repo, "rev-parse", "HEAD")
    _git(dirty_repo, "checkout", "-q", "--detach", base)
    run = dirty_repo / "state/warp/run1"
    run.mkdir(parents=True)
    (run / "measured-rev.json").write_text(json.dumps({"sha": measured}), encoding="utf-8")
    _, result = _main(["--measured", "--run-id", "run1", "--", "tests/test_mod.py"], tmp_path / "measured.json")
    assert result["own_tree"] == {"at": measured, "overlaid": []}
    assert result["tests_failed"] == 1


def test_unusable_measurement_never_earns_passing_test_receipt(dirty_repo, tmp_path):
    run = dirty_repo / "state/warp/missing"
    run.mkdir(parents=True)
    (run / "measured-rev.json").write_text("{}", encoding="utf-8")
    code, result = _main(["--measured", "--run-id", "missing", "--", "tests/test_mod.py"], tmp_path / "missing.json")
    assert code != 0 and result["status"] == "error" and result["tests_run"] == 0


def test_engine_root_never_reads_the_agent_klabauter_registry_key(tmp_path, monkeypatch):
    from coordinator_core import pyresolve

    asked = []
    monkeypatch.setattr(pyresolve, "_machine_local_get", lambda key: asked.append(key))
    monkeypatch.setattr(pyresolve, "__file__", str(tmp_path / "pyresolve.py"))
    with pytest.raises(RuntimeError):
        pyresolve.engine_root({"COORDINATOR_ENGINE_ROOT": ""})
    assert asked == ["repos.agent_klabauter"]


def test_a_later_leg_that_edits_a_recorded_failing_tests_file_is_flagged_not_refused(repo, tmp_path):
    out = tmp_path / "o.json"
    _, first = _main(["--", "tests/test_a.py"], out)
    assert first["failing"] == [FAIL_ID] and tlr.FIXTURE_EDITS_KEY not in first
    assert first[tlr.FIXTURE_WATCH_KEY][FAIL_ID]["file"] == "tests/test_a.py"
    (repo / "tests" / "test_a.py").write_text(
        "def test_passes():\n    assert True\n\ndef test_fails():\n    assert 1 == 1\n", encoding="utf-8")
    for stale in (repo / "tests").rglob("*.pyc"):
        stale.unlink()
    code, second = _main(["--", "tests/test_a.py"], out)
    assert code == 0 and second["status_after"] == "pass" and second["failing"] == []
    (flag,) = second[tlr.FIXTURE_EDITS_KEY]
    assert flag["test"] == FAIL_ID and flag["file"] == "tests/test_a.py"
    assert flag["leg"]["measured_at"] and flag["recorded_at"] == first[tlr.FIXTURE_WATCH_KEY][FAIL_ID]["recorded_at"]
    assert flag["recorded_sha256"] != flag["now_sha256"] and flag["now_failing"] is False
    _, third = _main(["--", "tests/test_a.py"], out)
    assert third[tlr.FIXTURE_EDITS_KEY] == [flag]


def test_an_unedited_recorded_failing_file_or_a_pass_without_edit_raises_no_flag(repo, tmp_path):
    out = tmp_path / "o.json"
    _main(["--", "tests/test_a.py"], out)
    _, again = _main(["--", "tests/test_a.py"], out)
    assert tlr.FIXTURE_EDITS_KEY not in again and FAIL_ID in again[tlr.FIXTURE_WATCH_KEY]
    _, green = _main(["--", PASS_ID], out)
    assert green["failing"] == [] and tlr.FIXTURE_EDITS_KEY not in green


def test_an_edit_that_stays_red_is_flagged_once_and_rewatched_at_the_new_bytes(repo, tmp_path):
    out = tmp_path / "o.json"
    _main(["--", "tests/test_a.py"], out)
    (repo / "tests" / "test_a.py").write_text(
        "def test_passes():\n    assert True\n\ndef test_fails():\n    assert 1 == 3\n", encoding="utf-8")
    _, second = _main(["--", "tests/test_a.py"], out)
    assert [f["now_failing"] for f in second[tlr.FIXTURE_EDITS_KEY]] == [True]
    assert second["status_after"] == "fail"
    _, third = _main(["--", "tests/test_a.py"], out)
    assert len(third[tlr.FIXTURE_EDITS_KEY]) == 1


def test_fixture_edit_after_a_failing_record_is_flagged_across_intermediate_legs(tmp_path):
    (tmp_path / "t.py").write_text("X = 0.4\n", encoding="utf-8")
    node = "t.py::test_a"
    leg1 = {"failing": [node]}
    tlr._flag_fixture_edits(leg1, None, tmp_path, "r", "t1")
    assert node in leg1[tlr.FIXTURE_WATCH_KEY] and tlr.FIXTURE_EDITS_KEY not in leg1
    leg2 = {"failing": []}
    tlr._flag_fixture_edits(leg2, leg1, tmp_path, "r", "t2")
    assert node in leg2[tlr.FIXTURE_WATCH_KEY] and tlr.FIXTURE_EDITS_KEY not in leg2
    (tmp_path / "t.py").write_text("X = 0.3\n", encoding="utf-8")
    leg3 = {"failing": []}
    tlr._flag_fixture_edits(leg3, leg2, tmp_path, "r", "t3")
    (edit,) = leg3[tlr.FIXTURE_EDITS_KEY]
    assert (edit["test"], edit["file"], edit["now_failing"]) == (node, "t.py", False)
    leg4 = {"failing": []}
    tlr._flag_fixture_edits(leg4, leg3, tmp_path, "r", "t4")
    assert leg4[tlr.FIXTURE_EDITS_KEY] == leg3[tlr.FIXTURE_EDITS_KEY]
    assert "status" not in leg4


@pytest.mark.spawns_process
def test_measured_leg_executes_pinned_commit_even_when_head_passes(dirty_repo, tmp_path):
    base = _git(dirty_repo, "rev-parse", "HEAD")
    (dirty_repo / "pkg/mod.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(dirty_repo, "commit", "-qam", "measured")
    measured = _git(dirty_repo, "rev-parse", "HEAD")
    _git(dirty_repo, "checkout", "-q", "--detach", base)
    run = dirty_repo / "state/warp/run1"
    run.mkdir(parents=True)
    (run / "measured-rev.json").write_text(json.dumps({"sha": measured}), encoding="utf-8")
    _, result = _main(["--measured", "--run-id", "run1", "--", "tests/test_mod.py"], tmp_path / "measured.json")
    assert result["own_tree"] == {"at": measured, "overlaid": []}
    assert result["tests_failed"] == 1


def test_unusable_measurement_never_earns_passing_test_receipt(dirty_repo, tmp_path):
    run = dirty_repo / "state/warp/missing"
    run.mkdir(parents=True)
    (run / "measured-rev.json").write_text("{}", encoding="utf-8")
    code, result = _main(["--measured", "--run-id", "missing", "--", "tests/test_mod.py"], tmp_path / "missing.json")
    assert code != 0 and result["status"] == "error" and result["tests_run"] == 0


def _foreign_pin(repo: Path, pin: str | None) -> None:
    body = f'targeted_test_python: "{pin}"\n' if pin is not None else ""
    (repo / "coordinator.local.md").write_text(f"---\n{body}---\n", encoding="utf-8")


@pytest.mark.parametrize("pin", ["machine-local:no.such.key.c2", None])
def test_a_foreign_repo_with_an_unresolved_or_absent_pin_runs_no_pytest_and_names_the_defect(repo, tmp_path, monkeypatch, pin):
    from coordinator_core.ops.dispatch_emit import interpreter_pin as ip

    monkeypatch.setattr(ip, "_path_python", lambda name: None)
    _foreign_pin(repo, pin)
    seen = _spawns(monkeypatch)
    code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert seen == [] and data["tests_run"] == 0 and data["status"] == "error"
    assert data["zero_run_cause"] == tlr.ZERO_RUN_PIN_DEFECT == "interpreter-pin-defect"
    assert data["interpreter"] != sys.executable
    assert "interpreter-pin-defect" in data["failing_detail"][-1]["message"] and "targeted_test_python" in data["summary"]


def test_an_unpinned_foreign_repos_result_names_the_path_interpreter_and_the_undeclared_pin(repo, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import interpreter_pin as ip

    _foreign_pin(repo, None)
    monkeypatch.setattr(ip, "_path_python", lambda name: "/path/python3")
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: True)
    seen: list = []
    monkeypatch.setattr(tlr.subprocess, "run", lambda argv, *a, **k: seen.append(list(argv)) or subprocess.CompletedProcess(
        argv, 0, "1 passed in 0.01s\n", ""))
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["interpreter"] == "/path/python3" and "/path/python3" in [argv[0] for argv in seen]
    assert data["interpreter_note"].startswith("no `targeted_test_python` pin is declared")


def test_a_foreign_repo_with_a_distinct_pin_runs_under_that_pin(repo, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import interpreter_pin as ip

    fake = tmp_path / "pinbin" / "py"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake.chmod(0o755)
    assert str(fake) != sys.executable
    _foreign_pin(repo, fake.as_posix())
    monkeypatch.setattr(ip, "_imports_pytest", lambda cmd: True)
    seen: list = []
    monkeypatch.setattr(tlr.subprocess, "run", lambda argv, *a, **k: seen.append(list(argv)) or subprocess.CompletedProcess(
        argv, 0, "1 passed in 0.01s\n", ""))
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert seen and seen[0][0] == fake.as_posix() and data["interpreter"] == fake.as_posix()
    assert "zero_run_cause" not in data


def test_an_engine_root_without_a_pin_keeps_the_engine_interpreter(repo, tmp_path, monkeypatch):
    (repo / "coordinator_core").mkdir()
    (repo / "coordinator.local.md").unlink()
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data.get("zero_run_cause") != tlr.ZERO_RUN_PIN_DEFECT and data["tests_run"] == 1


def _zero(cause, **extra):
    return {"status": "error", "status_after": "fail", "tests_run": 0, "failing": [], "over_budget": False,
            ltt.ZERO_RUN_CAUSE_KEY: cause, "pytest_phases": [{"exit_code": 5, "stdout": "", "stderr": ""}], **extra}


def _sequenced(monkeypatch, *results):
    calls: list[dict] = []
    queue = list(results)
    monkeypatch.setattr(tlr, "_run_once", lambda targets, **kw: calls.append(kw) or queue.pop(0))
    return calls


def _go(repo, **kw):
    return tlr.run([PASS_ID], base_sha=None, head_sha=None, base_export_out=None, budget_s=30, cwd=str(repo), **kw)


def test_every_mirror_slot_held_then_one_frees_and_the_leg_runs(repo, monkeypatch):
    import threading

    monkeypatch.setattr(cov, "MIRROR_WAIT_S", 0.2)
    monkeypatch.setattr(cov, "MIRROR_POLL_S", 0.01)
    import contextlib

    passes: list[int] = []

    def take():
        passes.append(1)
        with cov._mirror_lock(repo, "test-leg-run") as mroot:
            return mroot

    with contextlib.ExitStack() as stack:
        for slot in range(cov.MIRROR_SLOTS):
            stack.enter_context(cov.held_lock(cov.mirror_root(repo, slot), timeout=0, holder_label="peer"))
        threading.Timer(0.6, stack.close).start()
        with pytest.raises(cov.MirrorBusy):
            take()
        passes.clear()
        entered = tlr._awaiting_mirror(take, lambda: 30.0)
    assert len(passes) >= 1 and entered in [cov.mirror_root(repo, s) for s in range(cov.MIRROR_SLOTS)]


def test_a_busy_pool_past_the_leg_budget_still_raises_busy(repo, monkeypatch):
    monkeypatch.setattr(cov, "_mirror_lock", lambda *_a, **_k: (_ for _ in ()).throw(cov.MirrorBusy("busy")))
    with pytest.raises(cov.MirrorBusy):
        tlr._awaiting_mirror(lambda: cov._mirror_lock(repo), lambda: 0.0)


def test_a_zero_collected_target_that_collects_in_place_is_rerun_in_place_and_passes(repo, monkeypatch):
    green = {"status": "pass", "status_after": "pass", "tests_run": 7, "failing": [], "over_budget": False}
    calls = _sequenced(monkeypatch, _zero(ltt.ZERO_RUN_COLLECTION), green)
    data = _go(repo)
    assert [c.get("in_place", False) for c in calls] == [False, True]
    assert data["tests_run"] == 7 and data["status_after"] == "pass"
    assert data[tlr.LEG_RETRIED_KEY] == {"first_cause": ltt.ZERO_RUN_COLLECTION, "in_place": True}


def test_a_pytest_process_error_is_retried_once_then_stays_the_red(repo, monkeypatch):
    calls = _sequenced(monkeypatch, _zero(ltt.ZERO_RUN_PROCESS_ERROR), _zero(ltt.ZERO_RUN_PROCESS_ERROR))
    data = _go(repo)
    assert len(calls) == 2
    assert data[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_PROCESS_ERROR and data["status_after"] == "fail"


@pytest.mark.parametrize("first, kw", [
    ({"status": "pass", "status_after": "pass", "tests_run": 3, "failing": [], "over_budget": False}, {}),
    ({"status": "fail", "status_after": "fail", "tests_run": 2, "failing": [FAIL_ID], "over_budget": False}, {}),
    (_zero(ltt.ZERO_RUN_BUDGET), {}),
    (_zero(ltt.ZERO_RUN_MISSING_TARGET), {}),
    (_zero(ltt.ZERO_RUN_COLLECTION), {"touched": ["tests/test_a.py"]}),
    (_zero(ltt.ZERO_RUN_COLLECTION), {"measured": True}),
])
def test_a_leg_that_ran_tests_or_has_another_cause_is_never_rerun(repo, monkeypatch, first, kw):
    calls = _sequenced(monkeypatch, first)
    assert _go(repo, **kw) is first
    assert len(calls) == 1


def test_a_deliberate_excluded_tier_zero_is_not_rerun(repo, monkeypatch):
    phases = [{"exit_code": 0, "stdout": "every collected test is in an excluded tier (slow)", "stderr": ""}]
    calls = _sequenced(monkeypatch, _zero(ltt.ZERO_RUN_EMPTY, pytest_phases=phases))
    _go(repo)
    assert len(calls) == 1


def test_a_process_error_then_a_clean_pass_end_to_end_through_the_production_run(repo, monkeypatch):
    answers = iter([(4, []), (0, ["1 passed in 0.01s"])])
    monkeypatch.setattr(tlr, "_pytest", lambda *_a, **_k: tlr._RAW.append(("", "")) or next(answers))
    data = _go(repo)
    assert data["tests_run"] == 1 and data["status"] == "pass" and data[tlr.LEG_RETRIED_KEY]["in_place"] is True


def test_the_in_place_pass_never_takes_a_mirror_slot(repo, tmp_path, monkeypatch):
    import contextlib

    (repo / ".git").mkdir()
    monkeypatch.setattr(cov, "_mirror_lock", lambda *_a, **_k: pytest.fail("mirror slot taken"))
    result: dict = {}
    with contextlib.ExitStack() as stack:
        assert tlr._own_tree(stack, repo, None, result, in_place=True) == str(repo)
    assert result["own_tree_skipped"] == "rerun in place"


def _deadline_before_collection(monkeypatch):
    def _raise(*_a, **_k):
        raise subprocess.TimeoutExpired("pytest", 0)

    monkeypatch.setattr(tlr, "_cwd_phase", _raise)


def test_absent_target_beside_a_present_one_runs_the_present_and_names_the_absent(repo, tmp_path):
    code, data = _main(["--", PASS_ID, "tests/test_unwritten.py"], tmp_path / "o.json")
    assert code == tlr.EXIT_OK
    assert (data["tests_run"], data["status_after"]) == (1, "pass")
    assert data["missing_targets"] == ["tests/test_unwritten.py"]


def test_deadline_with_zero_collected_is_a_named_cause_not_a_timeout(repo, tmp_path, monkeypatch):
    _deadline_before_collection(monkeypatch)
    code, data = _main(["--", PASS_ID, "tests/test_unwritten.py"], tmp_path / "o.json")
    assert code == tlr.EXIT_TIMEOUT and data["over_budget"] is True
    assert data["zero_run_cause"] == "zero-collected" and data["status_after"] == "fail"
    assert not data["summary"].startswith("timeout:") and PASS_ID in data["summary"]
    assert ltt.is_zero_collected(data)


def test_deadline_after_a_collected_test_keeps_the_timeout_summary(repo, tmp_path, monkeypatch):
    def _raise(*_a, **_k):
        err = tlr.leg_batch.LegTimeout("pytest", 0)
        err.credit = {"done": [], "unrun": [PASS_ID], "slow": [], "collected": True}
        raise err

    monkeypatch.setattr(tlr, "_cwd_phase", _raise)
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["summary"].startswith("timeout:") and data["zero_run_cause"] == "budget-exhausted"
    assert not ltt.is_zero_collected(data)


def test_a_deadline_with_credited_failures_is_inconclusive_never_per_node_red(repo, tmp_path, monkeypatch):
    def _raise(*_a, **_k):
        err = tlr.leg_batch.LegTimeout("pytest", 0)
        err.credit = {"done": [{"id": PASS_ID, "outcome": "failed", "msg": ""}], "unrun": [], "slow": [], "collected": True}
        raise err

    monkeypatch.setattr(tlr, "_cwd_phase", _raise)
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["over_budget"] is True and data["status"] == "error"
    assert data["failing"] == [] and data["tests_failed"] == 0
    assert data["failing_detail"] == []
    assert data["timeout"] == {"cause": "deadline", "tests_completed": 1, "node_in_progress": "unrecorded",
                               "budget_s": data["budget_s"]}
    assert data["leg_type"] == "test_infra"
    assert [d["node_id"] for d in data[tlr.FAILED_BEFORE_DEADLINE_KEY]] == [PASS_ID]


def test_a_deadline_after_n_completed_names_the_count_and_the_node_in_progress(repo, tmp_path, monkeypatch):
    def _raise(*_a, **_k):
        err = tlr.leg_batch.LegTimeout("pytest", 0)
        err.credit = {"done": [{"id": PASS_ID, "outcome": "passed", "msg": ""}] * 3, "unrun": [], "slow": [],
                      "collected": True}
        raise err from subprocess.TimeoutExpired("pytest", 0, output=b"..\ntests/test_x.py::test_y PASSED\n")

    monkeypatch.setattr(tlr, "_cwd_phase", _raise)
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["timeout"]["cause"] == "deadline" and data["timeout"]["tests_completed"] == 3
    assert data["timeout"]["node_in_progress"] == "tests/test_x.py::test_y"
    assert data["tests_failed"] == 0 and data["status"] == "error" and data["failing_detail"] == []


def test_a_plain_deadline_after_collection_stamps_the_block_and_drops_the_synthetic_node(repo, tmp_path, monkeypatch):
    def _raise(*_a, **_k):
        err = tlr.leg_batch.LegTimeout("pytest", 0)
        err.credit = {"done": [], "unrun": [PASS_ID], "slow": [], "collected": True}
        raise err

    monkeypatch.setattr(tlr, "_cwd_phase", _raise)
    _code, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["timeout"]["cause"] == "deadline" and data["timeout"]["tests_completed"] == 0
    assert data["status"] == "error" and data["leg_type"] == "test_infra"
    assert "test_leg_run" not in [d["node_id"] for d in data["failing_detail"]]


def test_a_deadline_after_phase_one_stamps_the_block_with_the_real_failed_count(repo, monkeypatch):
    _tripwires(monkeypatch, [TRIPWIRE])
    _write_tripwire(repo, "def test_t():\n    assert True\n")
    red = f"FAILED {FAIL_ID} - assert 1 == 2"
    _fake_pytest_then(monkeypatch, [(1, [red, "1 passed, 1 failed in 1s"]), (1, [red, "1 failed in 1s"]),
                                      (1, [red, "1 failed in 1s"])])
    monkeypatch.setattr(tlr.reverify_base_measure, "measure",
                        lambda *a, **k: {"red": [], "export": "timeout", "runner_exit": None, "passed_at_base": []})
    data = tlr.run([PASS_ID, FAIL_ID, TRIPWIRE], base_sha=BASE, head_sha=None, base_export_out=None,
                   budget_s=100.0, cwd=str(repo))
    assert data["timeout"]["cause"] == "deadline" and data["timeout"]["tests_completed"] == 2
    assert data["tests_failed"] == 1 and data["status"] == "error" and data["leg_type"] == "test_infra"


def test_a_zero_collected_deadline_carries_no_timeout_block(repo, tmp_path, monkeypatch):
    _deadline_before_collection(monkeypatch)
    _code, data = _main(["--", PASS_ID, "tests/test_unwritten.py"], tmp_path / "o.json")
    assert "timeout" not in data and data["zero_run_cause"] == "zero-collected"


@pytest.mark.parametrize("rc", [-9, -15, 0xC000013A])
def test_a_killed_pytest_with_completed_tests_records_cause_killed(rc):
    result: dict = {}
    tlr._tally(result, rc, ["tests/test_x.py::test_a PASSED", "3 passed in 1s"], "")
    assert result["timeout"] == {"cause": "killed", "tests_completed": 3, "node_in_progress": "tests/test_x.py::test_a",
                                 "budget_s": None}
    assert result["status"] == "error" and result["leg_type"] == "test_infra" and result["tests_failed"] == 0


@pytest.mark.parametrize("rc", [-11, -6])
def test_a_crashed_pytest_with_completed_tests_records_no_timeout_block(rc):
    result: dict = {}
    tlr._tally(result, rc, ["tests/test_x.py::test_a PASSED", "3 passed in 1s"], "")
    assert "timeout" not in result


def test_an_ordinary_nonzero_exit_records_no_timeout_block():
    result: dict = {}
    tlr._tally(result, 1, ["1 passed, 1 failed in 1s"], "")
    assert "timeout" not in result


def test_zero_collected_deadline_is_not_rerun_in_place(repo, monkeypatch):
    _deadline_before_collection(monkeypatch)
    calls = []
    real = tlr._run_once
    monkeypatch.setattr(tlr, "_run_once", lambda *a, **k: calls.append(k.get("in_place")) or real(*a, **k))
    data = tlr.run([PASS_ID], base_sha=None, head_sha=None, base_export_out=None, budget_s=30.0, cwd=str(repo))
    assert data["zero_run_cause"] == "zero-collected"
    assert len(calls) == 1 and tlr.LEG_RETRIED_KEY not in data


def test_reds_rejects_python_logging_lines_and_keeps_genuine_pytest_ids():
    lines = [
        "ERROR    example-retrieval-repo.self-check:self_check.py:112 Self-check FAILED (PID 80004): index missing",
        "ERROR    example-retrieval-repo.self-check:self_check.py:112 - dashed log",
        "FAILED path/to/test.py::test_x[param with spaces] - reason",
        "ERROR path/to/test.py::test_x",
        "ERROR collecting path/to/test.py",
    ]
    assert tlr._reds(lines) == {
        "path/to/test.py::test_x[param with spaces]": "reason",
        "path/to/test.py::test_x": "",
        "collecting path/to/test.py": "",
    }


VITEST_PASS = " Test Files  1 passed (1)\n      Tests  9 passed (9)\n"
VITEST_FAIL = (" FAIL  scripts/a.test.ts > suite > does a thing\n"
               " Test Files  1 failed (1)\n      Tests  1 failed | 8 passed (9)\n")
SPEC = "scripts/a.test.ts"


def _js_repo(repo, monkeypatch, *, declared, stdout="", rc=0):
    """`repo` with a TS spec, an optional `fast_test_cmd`, and the JS child replaced by a canned answer; returns
    the argv/targets the child was handed."""
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / SPEC).write_text("// spec\n", encoding="utf-8")
    if declared:
        (repo / "coordinator.local.md").write_text(f'{PIN[:-4]}fast_test_cmd: "{declared}"\n---\n', encoding="utf-8")
    calls: list[tuple] = []

    def fake(argv, targets, cwd, budget_s):
        calls.append((list(argv), list(targets), str(cwd)))
        return {"rc": rc, "stdout": stdout, "stderr": "", "argv": [*argv, "--", *targets]}

    monkeypatch.setattr(tlr.jtr, "run", fake)
    return calls


def test_ts_only_leg_with_a_declared_vitest_and_a_passing_spec_is_green(repo, tmp_path, monkeypatch):
    calls = _js_repo(repo, monkeypatch, declared="pnpm vitest run", stdout=VITEST_PASS)
    seen = _spawns(monkeypatch)
    code, data = _main(["--", SPEC], tmp_path / "o.json")
    assert code == 0 and seen == []
    assert data["status_after"] == "pass" and data["status"] == "pass" and data["tests_run"] == 9
    assert data["js_runner"]["kind"] == "vitest" and data["js_runner"]["in_place"] is True
    assert data["js_runner"]["declared_by"] == "coordinator.local.md:fast_test_cmd"
    assert calls == [(["pnpm", "vitest", "run"], [SPEC], str(repo))]
    assert data["js_runner"]["argv"] == ["pnpm", "vitest", "run", "--", SPEC]
    assert ltt.ZERO_RUN_CAUSE_KEY not in data


def test_ts_only_leg_with_a_failing_spec_is_red_with_the_spec_id(repo, tmp_path, monkeypatch):
    _js_repo(repo, monkeypatch, declared="pnpm vitest run", stdout=VITEST_FAIL, rc=1)
    _, data = _main(["--", SPEC], tmp_path / "o.json")
    assert data["status_after"] == "fail" and data["status"] == "fail"
    assert data["failing"] == ["scripts/a.test.ts > suite > does a thing"]
    assert data["tests_run"] == 9 and data["tests_failed"] == 1


def test_ts_only_leg_with_no_declaration_names_the_missing_declaration(repo, tmp_path, monkeypatch):
    calls = _js_repo(repo, monkeypatch, declared=None)
    _, data = _main(["--", SPEC], tmp_path / "o.json")
    assert calls == []
    assert data["status_after"] == "error"
    assert data[ltt.ZERO_RUN_CAUSE_KEY] == tlr.jtr.ZERO_RUN_UNDECLARED
    assert data["failing_detail"][-1]["message"] == tlr.jtr.MISSING_DECLARATION
    assert "fast_test_cmd" in data["summary"] and data["tests_run"] == 0


def test_mixed_py_and_ts_targets_run_both_halves_and_sum_the_counts(repo, tmp_path, monkeypatch):
    _js_repo(repo, monkeypatch, declared="pnpm vitest run", stdout=VITEST_PASS)
    seen = _spawns(monkeypatch)
    _, data = _main(["--", PASS_ID, SPEC], tmp_path / "o.json")
    assert len(seen) == 1 and SPEC not in seen[0]
    assert data["status_after"] == "pass" and data["tests_run"] == 10


def test_mixed_leg_is_red_when_only_the_js_half_fails(repo, tmp_path, monkeypatch):
    _js_repo(repo, monkeypatch, declared="pnpm vitest run", stdout=VITEST_FAIL, rc=1)
    _, data = _main(["--", PASS_ID, SPEC], tmp_path / "o.json")
    assert data["status_after"] == "fail" and data["failing"] == ["scripts/a.test.ts > suite > does a thing"]


def test_mixed_leg_is_red_when_only_the_python_half_fails(repo, tmp_path, monkeypatch):
    _js_repo(repo, monkeypatch, declared="pnpm vitest run", stdout=VITEST_PASS)
    _, data = _main(["--", FAIL_ID, SPEC], tmp_path / "o.json")
    assert data["status_after"] == "fail" and FAIL_ID in data["failing"] and data["tests_run"] >= 10


def test_an_unparsed_runner_is_judged_by_exit_code(repo, tmp_path, monkeypatch):
    _js_repo(repo, monkeypatch, declared="node run-specs.js", stdout="ok\n")
    _, data = _main(["--", SPEC], tmp_path / "o.json")
    assert data["js_runner"]["parsed"] is False and data["status_after"] == "pass"
    _js_repo(repo, monkeypatch, declared="node run-specs.js", stdout="boom\n", rc=2)
    _, data = _main(["--", SPEC], tmp_path / "o2.json")
    assert data["status_after"] == "fail" and "exit 2" in data["failing_detail"][-1]["message"]


def test_a_js_runner_that_times_out_is_over_budget_and_red(repo, tmp_path, monkeypatch):
    _js_repo(repo, monkeypatch, declared="pnpm vitest run", stdout="", rc=124)
    _, data = _main(["--", SPEC], tmp_path / "o.json")
    assert data["over_budget"] is True and data["status_after"] == "fail"
    assert "exit 124" in data["failing_detail"][-1]["message"]


def test_a_killed_js_runner_names_no_failing_node_from_its_partial_output(repo, tmp_path, monkeypatch):
    _js_repo(repo, monkeypatch, declared="pnpm vitest run", stdout=VITEST_FAIL, rc=124)
    _, data = _main(["--", SPEC], tmp_path / "o.json")
    assert data["over_budget"] is True and data["failing"] == [] and data["tests_failed"] == 0
    assert data["status"] != "fail"


def test_a_js_half_with_no_budget_left_is_skipped_not_run_for_a_second(repo, monkeypatch):
    calls = _js_repo(repo, monkeypatch, declared="pnpm vitest run")
    result = {"failing": [], "failing_detail": [], "tests_run": 0, "tests_failed": 0}
    tlr._js_leg(result, [SPEC], str(repo), -3.0, ())
    assert calls == [] and result["over_budget"] is True and result["js_runner"]["skipped"]


def test_a_python_only_leg_never_resolves_the_js_runner(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(tlr.jtr, "resolve_declared_runner", lambda root: pytest.fail("resolved"))
    _, data = _main(["--", PASS_ID], tmp_path / "o.json")
    assert data["status_after"] == "pass" and "js_runner" not in data


@pytest.fixture
def two_spec_repo(tmp_path, monkeypatch):
    """A real vitest project (src/ok.test.ts passes, src/bad.test.ts fails) whose node_modules is the directory
    `COORDINATOR_TEST_VITEST_NODE_MODULES` names; skips naming the missing piece (node, npm or the variable)."""
    import os
    import shutil

    for tool in ("node", "npm"):
        if not shutil.which(tool):
            pytest.skip(f"{tool} not on PATH")
    modules = os.environ.get("COORDINATOR_TEST_VITEST_NODE_MODULES", "")
    if not modules or not (Path(modules) / ".bin" / "vitest").exists():
        pytest.skip("COORDINATOR_TEST_VITEST_NODE_MODULES does not name a node_modules holding vitest")
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "package.json").write_text(json.dumps({"name": "fx", "scripts": {"test": "vitest run"}}), encoding="utf-8")
    (root / "node_modules").symlink_to(modules, target_is_directory=True)
    (root / "src" / "ok.test.ts").write_text(
        "import {test, expect} from 'vitest'\ntest('works', () => { expect(1).toBe(1) })\n", encoding="utf-8")
    (root / "src" / "bad.test.ts").write_text(
        "import {test, expect} from 'vitest'\ntest('breaks', () => { expect(1).toBe(2) })\n", encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def test_real_two_spec_fixture_scopes_the_leg_to_the_targeted_spec(two_spec_repo, tmp_path):
    _, ok = _main(["--", "src/ok.test.ts"], tmp_path / "ok.json")
    assert ok["status_after"] == "pass" and ok["status"] == "pass" and ok["tests_run"] == 1
    assert ok["failing"] == [] and ok["js_runner"]["argv"][-1] == "src/ok.test.ts"
    _, bad = _main(["--", "src/bad.test.ts"], tmp_path / "bad.json")
    assert bad["status_after"] == "fail" and bad["tests_run"] == 1
    assert bad["failing"] == ["src/bad.test.ts > breaks"]


def _junit(holder: Path, name: str, body: str) -> None:
    holder.mkdir(parents=True, exist_ok=True)
    (holder / name).write_text(f'<testsuites><testsuite>{body}</testsuite></testsuites>', encoding="utf-8")


def test_junit_failing_ids_names_failed_and_errored_cases_only(tmp_path):
    dest, holder = tmp_path / "dest", tmp_path / "holder"
    (dest / "pkg").mkdir(parents=True)
    (dest / "pkg" / "test_m.py").write_text("", encoding="utf-8")
    _junit(holder, "junit-0.xml",
           '<testcase classname="pkg.test_m.TestK" name="test_red"><failure/></testcase>'
           '<testcase classname="pkg.test_m" name="test_err"><error/></testcase>'
           '<testcase classname="pkg.test_m" name="test_ok"/>'
           '<testcase classname="gone.test_x" name="test_unresolved"><failure/></testcase>')
    (holder / "junit-1.xml").write_text("<not xml", encoding="utf-8")
    assert tlr.junit_failing_ids(holder, dest) == ["pkg/test_m.py::TestK::test_red", "pkg/test_m.py::test_err"]
    assert tlr._with_junit(["pkg/test_m.py::test_err", "a.py::b"], holder, dest) == [
        "pkg/test_m.py::test_err", "a.py::b", "pkg/test_m.py::TestK::test_red"]


def test_ids_unrecoverable_only_for_exit_one_with_no_id_of_any_kind():
    assert tlr.ids_unrecoverable(1, [], []) is True
    assert tlr.ids_unrecoverable(1, ["a.py::t"], []) is False
    assert tlr.ids_unrecoverable(1, [], ["a.py"]) is False
    assert tlr.ids_unrecoverable(0, [], []) is False


def test_assert_disjoint_refuses_a_node_in_two_categories():
    tlr.assert_disjoint({"pre_existing": ["a"], "foreign": ["b"]})
    with pytest.raises(ValueError, match="in both pre_existing and foreign"):
        tlr.assert_disjoint({"pre_existing": ["a"], "foreign": ["a"]})


def test_seal_receipt_stamps_revision_mismatch_and_grades_nothing():
    got = tlr.seal_receipt({"status_after": "pass", "pre_existing": ["a"], "failing_detail": []},
                           measured_rev="aaa", actual_head="bbb")
    assert got["status_after"] == "fail" and got["incomplete_evidence"] == tlr.REVISION_MISMATCH
    assert got["pre_existing"] == [] and "ran at bbb, measured rev aaa" in got["failing_detail"][-1]["message"]


def test_seal_receipt_without_a_measured_rev_leaves_the_receipt_as_built():
    built = {"status_after": "pass", "pre_existing": ["a"]}
    assert tlr.seal_receipt(dict(built), measured_rev=None, actual_head="bbb") == built
    assert tlr.seal_receipt(dict(built), measured_rev="aaa", actual_head="aaa") == built


def test_seal_receipt_moves_a_red_that_passed_at_base_into_run_caused():
    got = tlr.seal_receipt({"failing": ["a", "b"], "passed_at_base": ["a"], "pre_existing": ["a", "b"]},
                           measured_rev="x", actual_head="x")
    assert got["run_caused"] == ["a"] and got["pre_existing"] == ["b"] and got["passed_at_base"] == []
    assert got["new_red"] == ["a"]


def test_a_rejected_flag_is_a_typed_engine_defect_naming_it_never_a_test_infra_result(repo, tmp_path, capsys):
    out = tmp_path / "o.json"
    code = tlr.main(["--out", str(out), "--bogus", "x", "--", "tests/test_a.py"])
    assert code == tlr.EXIT_USAGE
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["zero_run_cause"] == tlr.ZERO_RUN_ARGV_DEFECT != "test_infra_failure"
    assert data["rejected_flag"] == "--bogus" and data["tests_run"] == 0 and data["status"] == "error"
    assert "--bogus" in data["summary"]
    assert json.loads(capsys.readouterr().out)["rejected_flag"] == "--bogus"
    assert data["failing_detail"][0]["node_id"] == "test_leg_run"


def _untracked_dir_repo(tmp_path: Path, with_test: bool) -> tuple[Path, str]:
    """A repo whose committed source sits in a directory nothing else tracks; its stem-mapped test is untracked beside it."""
    root = tmp_path / "udir"
    (root / "tools" / "ops").mkdir(parents=True)
    (root / "README.md").write_text("r\n", encoding="utf-8")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "tools" / "ops" / "ops.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    _git(root, "add", "tools/ops/ops.py")
    _git(root, "commit", "-q", "-m", "src")
    if with_test:
        (root / "tools" / "ops" / "test_ops.py").write_text(
            "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).parent))\n"
            "from ops import f\n\ndef test_f():\n    assert f() == 1\n", encoding="utf-8")
    return root, base


@pytest.mark.spawns_process
def test_untracked_adjacent_test_is_derived_for_a_source_in_an_untracked_dir(tmp_path):
    root, base = _untracked_dir_repo(tmp_path, with_test=True)
    targets = tlr._derive_targets(base, "HEAD", str(root))
    assert any(t.replace("\\", "/").endswith("tools/ops/test_ops.py") for t in targets)
    out = tmp_path / "o.json"
    tlr.main(["--repo-root", str(root), "--base-sha", base, "--head-sha", "HEAD", "--out", str(out), "--"])
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["tests_run"] >= 1 and "zero_run_cause" not in data


@pytest.mark.spawns_process
def test_no_candidate_test_on_disk_is_still_empty_selection(tmp_path):
    root, base = _untracked_dir_repo(tmp_path, with_test=False)
    out = tmp_path / "o.json"
    tlr.main(["--repo-root", str(root), "--base-sha", base, "--head-sha", "HEAD", "--out", str(out), "--"])
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["tests_run"] == 0 and data["zero_run_cause"] == ltt.ZERO_RUN_EMPTY == "empty-selection"
