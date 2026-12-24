"""A ledger-check halt lands no chunk product; its reply still reports the carried test verdict and its advisories."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import run_artifacts

from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    _records_only,
    LEDGER,
    RUN,
    _call,
    _git,
    _landed,
    _marker_script,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

DONE = {"C1": "DONE: C1\n", "C2": "DONE: C2\n"}
TESTS = "coordinator_core/ops/fleet/tests/test_memo_draft.py"


def _setup(root) -> None:
    _write_record(root, RUN)
    (root / "coordinator_core/ops/fleet/tests").mkdir(parents=True)
    (root / TESTS).write_text("def test_a():\n    assert True\n", encoding="utf-8")
    (root / "c1.py").write_text("a = 1\n", encoding="utf-8")
    (root / "good.py").write_text("g = 1\n", encoding="utf-8")
    _marker_script(root, [("C1", ["c1.py", TESTS]), ("C2", ["good.py"])], DONE)


def _verdict(status="fail", baseline=None, **extra):
    return {"targeted_tests": {"status": status, "tests_failed": 10, "baseline": baseline}, **extra}


def test_caused_failure_in_chunk_test_file_is_reported_as_an_advisory(repo):
    _setup(repo)
    caused = [f"{TESTS}::test_a", f"{TESTS}::test_b"]

    out = _call(repo, LEDGER, **_verdict(baseline={"caused": caused, "pre_existing": [], "unverified": []}))

    _records_only(out, "c1.py", TESTS, "good.py")
    assert set(out["withheld"].values()) == {"halt-record-only"}
    assert "landed_chunks" not in out
    assert out["targeted_tests"]["check"] == "failed"
    assert out["targeted_tests"]["findings"][0]["path"] == TESTS
    assert [(a["path"], a["reason"]) for a in out["advisory"]] == [(TESTS, "targeted-tests-failed")]
    names = _landed(repo, {"sha": out["halt_commit"]["sha"]}, "--name-only")
    assert not {"good.py", "c1.py", TESTS} & set(names)


def test_unattributed_failure_is_reported_as_an_advisory(repo):
    _setup(repo)

    out = _call(repo, LEDGER, **_verdict(baseline=None))

    _records_only(out, "c1.py", TESTS, "good.py")
    assert set(out["withheld"].values()) == {"halt-record-only"}
    assert "landed_chunks" not in out
    assert {a["reason"] for a in out["advisory"]} == {"targeted-tests-failed"}
    names = _landed(repo, {"sha": out["halt_commit"]["sha"]}, "--name-only")
    assert "good.py" not in names and "c1.py" not in names


def test_failure_in_unowned_file_is_reported_as_an_advisory(repo):
    _setup(repo)

    out = _call(
        repo, LEDGER,
        **_verdict(baseline={"caused": ["elsewhere/test_x.py::test_y"], "pre_existing": [], "unverified": []}),
    )

    assert set(out["withheld"].values()) == {"halt-record-only"}
    assert "landed_chunks" not in out
    assert out["advisory"][0]["path"] == "elsewhere/test_x.py"


def _write_measured_retest(root, baseline: dict) -> None:
    """The engine-written fresh retest record: the only place `baseline.evidence` is measured."""
    import json

    from coordinator_core.git.git_state import head_sha
    from coordinator_core.ops.dispatch_emit import landing_retest as lr

    paths = ["c1.py", TESTS, "good.py"]
    record = {
        "run_id": RUN, "head": head_sha(root), "status": "fail", "tests": [TESTS],
        "tests_run": 10, "tests_failed": 1, "baseline_method": "export", "baseline": baseline,
        "covered": lr.landing_fingerprint(root, paths),
    }
    path = lr.fresh_verdict_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


def test_pre_existing_only_check_still_reported(repo):
    _setup(repo)
    baseline = {
        "caused": [], "pre_existing": [f"{TESTS}::test_a"], "evidence": [f"{TESTS}::test_a"], "unverified": [],
    }
    _write_measured_retest(repo, baseline)

    out = _call(repo, LEDGER, **_verdict(baseline=baseline))

    assert "landed_chunks" not in out
    assert set(out["withheld"].values()) == {"halt-record-only"}
    assert out["targeted_tests"] == {"check": "pre-existing-only", "findings": []}


def test_pre_existing_without_baseline_evidence_is_reported_as_an_advisory(repo):
    _setup(repo)

    out = _call(repo, LEDGER, **_verdict(baseline={"caused": [], "pre_existing": [f"{TESTS}::test_a"], "unverified": []}))

    assert set(out["withheld"].values()) == {"halt-record-only"}
    assert "landed_chunks" not in out
    assert out["targeted_tests"]["check"] == "failed"
    assert out["advisory"][0]["reason"] == "targeted-tests-failed"


def test_no_verdict_withholds_chunks_as_record_only_and_says_so(repo):
    _setup(repo)

    out = _call(repo, LEDGER)

    _records_only(out, "c1.py", TESTS, "good.py")
    assert set(out["withheld"]) == {"c1.py", TESTS, "good.py"}
    assert set(out["withheld"].values()) == {"halt-record-only"}
    assert "landed_chunks" not in out
    assert out["targeted_tests"] == {"check": "no-verdict", "findings": []}
    names = _landed(repo, {"sha": out["halt_commit"]["sha"]}, "--name-only")
    assert run_artifacts.outcome_rel(RUN) in names
    assert "good.py" not in names and "c1.py" not in names


def test_not_run_verdict_is_record_only_and_never_targeted_tests_failed(repo):
    _setup(repo)

    out = _call(repo, LEDGER, targeted_tests={"status": "error", "tests_run": 0, "tests_failed": 0, "baseline": None})

    _records_only(out, "c1.py", TESTS, "good.py")
    assert set(out["withheld"]) == {"c1.py", TESTS, "good.py"}
    assert set(out["withheld"].values()) == {"halt-record-only"}
    assert "landed_chunks" not in out
    assert out["targeted_tests"] == {"check": "not-run", "findings": []}


def _run_deleted_target(root) -> dict:
    """Commit then delete ``test_gone.py``; write a no-tests retest record dropping it; return the base params."""
    import json

    from coordinator_core.ops.dispatch_emit import landing_integrity
    from coordinator_core.ops.dispatch_emit import landing_retest

    (root / "test_gone.py").write_text("def test_g():\n    pass\n", encoding="utf-8")
    _git(["add", "test_gone.py"], root)
    _git(["commit", "-q", "-m", "add"], root)
    base = _git(["rev-parse", "HEAD"], root).strip()
    _git(["rm", "-q", "test_gone.py"], root)
    _git(["commit", "-q", "-m", "delete"], root)
    record = {"run_id": RUN, "head": _git(["rev-parse", "HEAD"], root).strip(), "status": "no-tests", "tests": [],
              "tests_run": 0, "dropped": ["test_gone.py"], "covered": {}}
    path = landing_retest.fresh_verdict_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return {"run_base_sha": base}


@pytest.mark.parametrize("verdict,check", [
    (None, "no-verdict"),
    ({"status": "error", "tests_run": 0, "tests_failed": 0, "baseline": None}, "not-run"),
])
def test_reply_names_run_deleted_targets_and_keeps_the_check(repo, verdict, check):
    params = _run_deleted_target(repo)
    _setup(repo)
    if verdict is not None:
        params["targeted_tests"] = verdict

    out = _call(repo, LEDGER, **params)

    _records_only(out, "c1.py", TESTS, "good.py")
    assert out["targeted_tests"]["check"] == check
    assert out["targeted_tests"]["findings"] == []
    assert "test_gone.py" in out["targeted_tests"]["note"]
    assert set(out["withheld"].values()) == {"halt-record-only"}


def test_non_ledger_check_halt_is_unchanged(repo):
    _setup(repo)

    out = _call(repo, {"halted": "refusal", "reason": "r"}, **_verdict(baseline=None))

    assert set(out["withheld"].values()) == {"halt-record-only"}
    assert "targeted_tests" not in out
    assert "Lands-Chunks" not in _git(["log", "-1", "--format=%B"], repo)


def test_split_test_advisory_demotes_test_evidence_and_keeps_other_findings():
    from coordinator_core.ops.dispatch_emit.landing_targeted_tests import Finding, split_test_advisory

    red = Finding("t.py", "targeted-tests-failed", "x")
    other = Finding("a.py", "some-unlisted-reason", "y")

    kept, advisory = split_test_advisory([red, other])

    assert kept == [other] and advisory == [red]
