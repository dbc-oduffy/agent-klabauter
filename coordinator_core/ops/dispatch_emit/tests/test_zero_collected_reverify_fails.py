"""A review reverify that collects 0 tests is a FAIL carrying a typed cause (argv, interpreter, cwd, import error);
never a pass, never indeterminate, never a not-run. Shape: example-retrieval-repo on a Linux box, bare `pytest` on the wrong
interpreter ("No module named example_retrieval_repo_core") and a wrapper without COORDINATOR_ENGINE_ROOT."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import pytest

from coordinator_core import pyresolve
from coordinator_core.ops import review_reverify as rr
from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import landing_targeted_tests as ltt

_PIN = f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n'
_IMPORT_OUT = [
    "==== ERRORS ====",
    "ERROR collecting tests/test_x.py",
    "E   ModuleNotFoundError: No module named 'example_retrieval_repo_core'",
    "=== 1 error in 0.10s ===",
]


def _leg_verdict() -> dict:
    result = {"status_after": "fail", "failing": [], "failing_detail": []}
    tlr._tally(result, 2, _IMPORT_OUT)
    result.update(pytest_argv=[["-q", "tests/test_x.py"]], interpreter="/usr/bin/python3", cwd="/srv/example-retrieval-repo")
    return result


def test_import_error_zero_collected_verdict_is_a_typed_fail():
    verdict = _leg_verdict()
    assert verdict["tests_run"] == 0
    findings, check = ltt.failed_targeted_tests(verdict)
    assert check == "failed" and check != ltt.NOT_RUN_CHECK
    assert [f.reason for f in findings] == [ltt.TARGETED_TESTS_FAILED]
    detail = findings[0].detail
    for part in ("tests/test_x.py", "/usr/bin/python3", "/srv/example-retrieval-repo", "No module named 'example_retrieval_repo_core'"):
        assert part in detail


def test_indeterminate_zero_run_reverify_record_is_a_fail_not_indeterminate():
    record = {**_leg_verdict(), "status_before": "indeterminate", "reverify_error": None}
    findings = ltt.reverify_red_findings("/repo", {"inline_review": {"reverify": record}}, [])
    assert [f.reason for f in findings] == [ltt.REVIEW_REVERIFY_FAILED]
    assert "zero-collected" in findings[0].detail and "example_retrieval_repo_core" in findings[0].detail


TARGET = "tests/test_sees_engine_root.py::test_child_env_names_the_engine_root"


def _no_engine_root(monkeypatch, tmp_path: Path, registered: Path | None) -> None:
    """Make `pyresolve.engine_root` find no checkout of its own, and `repos.agent_klabauter` answer `registered`."""
    monkeypatch.setattr(pyresolve, "__file__", str(tmp_path / "no-checkout" / "coordinator_core" / "pyresolve.py"))
    monkeypatch.setattr(pyresolve, "_machine_local_get", lambda _key: str(registered) if registered else "")


@pytest.fixture
def far_repo(tmp_path, monkeypatch):
    """A non-agent-klabauter repo checkout with a covered test, the ambient engine root unset."""
    monkeypatch.delenv(pyresolve.ENGINE_ROOT_ENV, raising=False)
    monkeypatch.delenv("AGENT_KLABAUTER_ROOT", raising=False)
    _no_engine_root(monkeypatch, tmp_path, None)
    repo = tmp_path / "far-repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (repo / "coordinator.local.md").write_text(_PIN, encoding="utf-8")
    (repo / "tests" / "test_sees_engine_root.py").write_text(
        "import os\n\n\ndef test_child_env_names_the_engine_root():\n"
        "    assert os.environ['COORDINATOR_ENGINE_ROOT'] == os.environ['EXPECTED_ENGINE_ROOT']\n",
        encoding="utf-8",
    )
    session_temp = tmp_path / "session-temp"
    session_temp.mkdir()
    for name in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(name, str(session_temp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setattr(tlr.scoped_pytest, "per_run_root", lambda _repo_root: tmp_path / "pytest-runs")
    monkeypatch.chdir(repo)
    return repo


def _reverify(repo: Path, out: Path) -> dict:
    tlr.main(["--repo-root", str(repo), "--out", str(out), "--", TARGET])
    return json.loads(out.read_text(encoding="utf-8"))


@pytest.mark.spawns_process
def test_unset_engine_root_on_a_far_repo_is_a_fail_naming_the_root_and_its_key(far_repo, tmp_path, monkeypatch):
    verdict = _reverify(far_repo, tmp_path / "o.json")
    assert verdict["tests_run"] == 0 and verdict["status_after"] == "fail"
    findings, check = ltt.failed_targeted_tests(verdict)
    assert check == "failed" and [f.reason for f in findings] == [ltt.TARGETED_TESTS_FAILED]
    assert pyresolve.ENGINE_ROOT_ENV in findings[0].detail and "repos.agent_klabauter" in findings[0].detail
    record = {**verdict, "status_before": "indeterminate", "reverify_error": None}
    red = ltt.reverify_red_findings("/repo", {"inline_review": {"reverify": record}}, [])
    assert [f.reason for f in red] == [ltt.REVIEW_REVERIFY_FAILED]
    assert "repos.agent_klabauter" in red[0].detail


@pytest.mark.spawns_process
def test_unset_engine_root_resolved_from_the_stamped_install_runs_the_covered_tests(far_repo, tmp_path, monkeypatch):
    stamped = tmp_path / "stamped-engine"
    (stamped / "coordinator_core").mkdir(parents=True)
    _no_engine_root(monkeypatch, tmp_path, stamped)
    monkeypatch.setenv("EXPECTED_ENGINE_ROOT", str(stamped))
    verdict = _reverify(far_repo, tmp_path / "o.json")
    assert verdict["tests_run"] > 0 and verdict["status"] == "pass", verdict


def test_flaky_rerun_runs_through_the_leg_runner_and_reads_its_pair(tmp_path, monkeypatch):
    (tmp_path / "t.py").write_text("", encoding="utf-8")
    monkeypatch.setattr(tlr, "_pytest", lambda targets, cwd, remaining: (1, ["FAILED t.py::test_bad - boom"]))
    assert rr._rerun_alone(tmp_path, ["t.py::test_ok", "t.py::test_bad"]) == ["t.py::test_ok"]


def test_flaky_rerun_with_no_engine_root_refuses_instead_of_vouching_nothing(tmp_path, monkeypatch):
    (tmp_path / "t.py").write_text("", encoding="utf-8")
    (tmp_path / "coordinator.local.md").write_text(_PIN, encoding="utf-8")
    monkeypatch.delenv(pyresolve.ENGINE_ROOT_ENV, raising=False)
    _no_engine_root(monkeypatch, tmp_path, None)
    with pytest.raises(RuntimeError, match="repos.agent_klabauter"):
        tlr._pytest(["t.py::test_a"], str(tmp_path), 5.0)
    assert rr._rerun_alone(tmp_path, ["t.py::test_a"]) == []


def test_engine_error_reverify_stays_indeterminate():
    record = {"status_before": "indeterminate", "reverify_error": "-32004 busy"}
    findings = ltt.reverify_red_findings("/repo", {"inline_review": {"reverify": record}}, [])
    assert [f.reason for f in findings] == [ltt.REVIEW_REVERIFY_INDETERMINATE]


def test_deadline_with_zero_collected_stamps_the_named_cause_and_reads_as_a_defect(tmp_path, monkeypatch):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_ok.py").write_text("def test_ok():\n    pass\n", encoding="utf-8")
    (tmp_path / "coordinator.local.md").write_text(_PIN, encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    def _deadline(*_a, **_k):
        raise tlr.subprocess.TimeoutExpired("pytest", 0)

    monkeypatch.setattr(tlr, "_cwd_phase", _deadline)
    verdict = tlr._run_once(["tests/test_ok.py"], base_sha=None, head_sha=None, base_export_out=None,
                            budget_s=5.0, cwd=str(tmp_path))
    assert ltt.is_zero_collected(verdict)
    assert verdict[ltt.ZERO_RUN_CAUSE_KEY] == ltt.ZERO_RUN_ZERO_COLLECTED == "zero-collected"
    assert not verdict["summary"].startswith("timeout:")


def test_a_cause_outside_the_zero_collected_set_is_not_a_defect():
    base = {"tests_run": 0, ltt.ZERO_RUN_CAUSE_KEY: ltt.ZERO_RUN_BUDGET}
    assert not ltt.is_zero_collected(base)
    assert ltt.is_zero_collected({**base, ltt.ZERO_RUN_CAUSE_KEY: ltt.ZERO_RUN_ZERO_COLLECTED})
