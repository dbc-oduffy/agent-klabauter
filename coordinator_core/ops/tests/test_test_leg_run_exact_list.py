"""test_leg_run under a run's exact test list: drift is a typed error with no pytest, the list is all that runs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import exact_tests
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

PIN = f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n'
RUN = "run-x"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (root / "coordinator.local.md").write_text(PIN, encoding="utf-8")
    (root / "tests" / "test_a.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
    (root / "tests" / "test_b.py").write_text("def test_two():\n    assert True\n", encoding="utf-8")
    (root / "tests" / "test_empty.py").write_text("X = 1\n", encoding="utf-8")
    monkeypatch.chdir(root)
    return root


def _spawns(monkeypatch) -> list:
    seen: list = []
    real = subprocess.run

    def counting(argv, *a, **kw):
        if "pytest" in " ".join(map(str, argv)) or tlr._IDS_RUNNER in list(argv):
            seen.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(tlr.subprocess, "run", counting)
    return seen


def _main(argv: list[str], out: Path) -> tuple[int, dict]:
    cut = argv.index("--")
    code = tlr.main([*argv[:cut], "--out", str(out), *argv[cut:]])
    return code, json.loads(out.read_text(encoding="utf-8"))


def test_a_handed_target_outside_the_list_is_drift_and_spawns_no_pytest(repo, tmp_path, monkeypatch):
    exact_tests.write_pin(repo, RUN, ("tests/test_a.py",))
    seen = _spawns(monkeypatch)
    _code, data = _main(["--run-id", RUN, "--", "tests/test_a.py", "tests/test_b.py"], tmp_path / "o.json")
    assert data["status"] == "error"
    assert data["zero_run_cause"] == exact_tests.DRIFT == "exact-list-drift"
    assert data["drift"] == ["tests/test_b.py"] and data["tests_run"] == 0
    assert seen == []


def test_a_handed_target_inside_the_list_runs_and_passes(repo, tmp_path):
    exact_tests.write_pin(repo, RUN, ("tests/test_a.py", "tests/test_b.py::test_two"))
    code, data = _main(["--run-id", RUN, "--", "tests/test_a.py", "tests/test_b.py::test_two"], tmp_path / "o.json")
    assert code == 0, data
    assert data["status_after"] == "pass" and data["tests_run"] == 2
    assert "zero_run_cause" not in data or not data["zero_run_cause"]


def test_a_node_entry_does_not_cover_its_whole_file(repo, tmp_path, monkeypatch):
    exact_tests.write_pin(repo, RUN, ("tests/test_b.py::test_two",))
    seen = _spawns(monkeypatch)
    _code, data = _main(["--run-id", RUN, "--", "tests/test_b.py"], tmp_path / "o.json")
    assert data["zero_run_cause"] == exact_tests.DRIFT and seen == []


def test_a_run_with_no_pin_is_unchanged(repo, tmp_path):
    code, data = _main(["--run-id", RUN, "--", "tests/test_a.py", "tests/test_b.py"], tmp_path / "o.json")
    assert code == 0 and data["status_after"] == "pass" and data["tests_run"] == 2
    assert "not_run" not in data


def test_an_unreadable_pin_is_an_error_never_an_ordinary_run(repo, tmp_path, monkeypatch):
    exact_tests.write_pin(repo, RUN, ("tests/test_a.py",))
    (record_dir(repo, RUN) / exact_tests.PIN_NAME).write_text("{broken", encoding="utf-8")
    seen = _spawns(monkeypatch)
    _code, data = _main(["--run-id", RUN, "--", "tests/test_a.py"], tmp_path / "o.json")
    assert data["status"] == "error" and data["zero_run_cause"] == tlr.ZERO_RUN_EXACT_PIN
    assert seen == []


def test_a_pinned_run_that_executes_zero_tests_is_an_error(repo, tmp_path):
    exact_tests.write_pin(repo, RUN, ("tests/test_empty.py",))
    _code, data = _main(["--run-id", RUN, "--", "tests/test_empty.py"], tmp_path / "o.json")
    assert data["status"] == "error" and data["tests_run"] in (0, None)


def test_run_with_exact_run_drift_never_reaches_the_selector(repo, monkeypatch):
    exact_tests.write_pin(repo, RUN, ("tests/test_a.py",))
    seen = _spawns(monkeypatch)
    out = tlr.run(["tests/test_b.py"], base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0,
                  cwd=str(repo), run_id=RUN, exact_run=RUN)
    assert out["zero_run_cause"] == exact_tests.DRIFT and seen == []


def test_importers_outside_the_list_are_listed_in_not_run_and_not_run(repo, monkeypatch):
    exact_tests.write_pin(repo, RUN, ("tests/test_a.py",))
    token_pin, token_drop = tlr._EXACT_PIN.set(("tests/test_a.py",)), tlr._EXACT_NOT_RUN.set([])
    try:
        kept = tlr._exact_narrow(["tests/test_a.py", "tests/test_b.py"])
        dropped = tlr._EXACT_NOT_RUN.get()
    finally:
        tlr._EXACT_PIN.reset(token_pin)
        tlr._EXACT_NOT_RUN.reset(token_drop)
    assert kept == ["tests/test_a.py"] and dropped == ["tests/test_b.py"]
    assert tlr._exact_narrow(["tests/test_a.py", "tests/test_b.py"]) == ["tests/test_a.py", "tests/test_b.py"]


def test_the_plan_leg_derives_the_list_for_a_pinned_run(repo, tmp_path):
    from coordinator_core.ops import dispatch_test_leg as dtl

    exact_tests.write_pin(repo, RUN, ("tests/test_a.py",))
    manifest = record_dir(repo, RUN) / "manifest.json"
    manifest.write_text(json.dumps({"test_targets": ["tests/test_b.py"]}), encoding="utf-8")
    assert dtl._plan_test_targets(manifest, repo) == ["tests/test_a.py"]
