"""terminal_commit and land_run read the test verdict through landing_test_gate."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import land_run, landing_integrity as li, terminal_commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import landing_targeted_tests
from coordinator_core.ops.dispatch_emit import landing_retest
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run-1"
RECORDED_FAIL = {"status": "fail", "tests_failed": 1, "baseline": None}


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True,
        **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "t.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "t.py")
    _git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def _fresh(root: Path, status: str, *, head: str | None = None, tests=("t.py",)) -> None:
    path = landing_retest.fresh_verdict_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "run_id": RUN, "head": head or _git(root, "rev-parse", "HEAD"), "tests": list(tests),
        "covered": landing_retest.landing_fingerprint(root, ["t.py"]), "status": status,
    }), encoding="utf-8")


def _terminal(root):
    return terminal_commit._landing_integrity_gate(
        root, [], [], None, {"targeted_tests": RECORDED_FAIL}, RUN
    )


def _land(root):
    return land_run._integrity(root, {"targeted_tests": RECORDED_FAIL}, [], [], None, RUN, None)


def _assert_advisory_only(out):
    """A test-evidence finding is provenance, never a refusal (landing_refusal_kinds)."""
    assert "refused" not in out
    assert [a["reason"] for a in out["advisory"]] == [landing_targeted_tests.TARGETED_TESTS_FAILED]


def test_fresh_pass_clears_recorded_no_baseline_fail(repo):
    _fresh(repo, "pass")
    out = _terminal(repo)
    assert "refused" not in out
    assert out["targeted_tests_check"] == "pass-on-retest"
    assert out["retested_tests"] == ["t.py"]
    assert _land(repo) == []


def test_head_moved_does_not_stale_a_fresh_verdict(repo):
    """Freshness is the covered files' hashes, whatever HEAD is now."""
    _fresh(repo, "pass", head="0" * 40)
    out = _terminal(repo)
    assert "refused" not in out
    assert out["targeted_tests_check"] == "pass-on-retest"


def test_stale_fresh_verdict_stays_advisory_and_names_retest(repo):
    _fresh(repo, "stale")
    out = _terminal(repo)
    _assert_advisory_only(out)
    assert "--retest-targeted" in out["advisory"][0]["detail"]
    assert "retested_tests" not in out
    assert [f.reason for f in _land(repo)] == [landing_targeted_tests.TARGETED_TESTS_FAILED]


def test_changed_covered_file_is_stale(repo):
    _fresh(repo, "pass")
    (repo / "t.py").write_text("x = 2\n", encoding="utf-8")
    _assert_advisory_only(_terminal(repo))


def test_fresh_fail_stays_advisory_at_terminal_and_refuses_at_landing(repo):
    _fresh(repo, "fail")
    out = _terminal(repo)
    _assert_advisory_only(out)
    assert out["targeted_tests_check"] == "failed"
    assert [f.reason for f in _land(repo)] == [landing_targeted_tests.TARGETED_TESTS_FAILED]


_NODE = "t.py::test_one"
_DISAGREEING = {
    "targeted_tests": {"status": "fail", "tests_run": 2, "tests_failed": 1, "failing": [_NODE], "tests": ["t.py"]},
    "inline_review": {"reverify": {"status_before": "pass", "status_after": None, "tests_run": 2, "failing": []}},
}


def _disagreeing_gate(root: Path, params: dict = _DISAGREEING, **record) -> dict:
    _fresh(root, "pass")
    path = landing_retest.fresh_verdict_path(root, RUN)
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **record}), encoding="utf-8")
    return terminal_commit._landing_integrity_gate(root, [], [], None, params, RUN)


def test_a_retest_showing_the_named_test_passed_settles_and_reports_its_skips(repo):
    skips = [{"file": "t.py", "line": 3, "count": 1, "reason": "no data file"}]
    out = _disagreeing_gate(repo, passed_tests=[_NODE], skips=skips)
    assert out["verdict_check"] == "settled-by-retest" and out["retest_skips"] == skips and "refused" not in out


@pytest.mark.parametrize("record", [
    {}, {"passed_tests": ["t.py::test_other"]}, {"passed_tests": 5}, {"passed_tests": [_NODE], "dropped": ["t.py"]},
    {"passed_tests": [_NODE], "tests": ["other.py"]}, {"passed_tests": [_NODE], "pytest_status": "fail"},
    {"passed_tests": [_NODE], "failed_tests": ["t.py::test_two"]},
], ids=["no-passes-recorded", "named-test-not-passed", "malformed", "dropped", "other-file", "red-landed-as-foreign",
        "failed-tests"])
def test_a_retest_that_does_not_show_the_named_test_green_settles_nothing(repo, record):
    out = _disagreeing_gate(repo, **record)
    assert out["verdict_check"] == "disagree" and out["refused"] == landing_targeted_tests.VERDICT_DISAGREEMENT


@pytest.mark.parametrize("aggregate, reverify", [
    ({"tests_failed": 3}, {}), ({"tests_failed": 3, "failing": []}, {"status_before": "fail", "failing": [_NODE]}),
    ({"status": "pass", "tests_failed": 0, "failing": []}, {"status_before": "fail"}),
], ids=["aggregate-names-one-of-three", "only-the-reverify-names-one", "reverify-names-none"])
def test_a_verdict_that_leaves_a_failure_unnamed_is_not_settled(repo, aggregate, reverify):
    params = {
        "targeted_tests": {**_DISAGREEING["targeted_tests"], **aggregate},
        "inline_review": {"reverify": {**_DISAGREEING["inline_review"]["reverify"], **reverify}},
    }
    out = _disagreeing_gate(repo, params, passed_tests=[_NODE])
    assert out["verdict_check"] == "disagree" and out["refused"] == landing_targeted_tests.VERDICT_DISAGREEMENT
