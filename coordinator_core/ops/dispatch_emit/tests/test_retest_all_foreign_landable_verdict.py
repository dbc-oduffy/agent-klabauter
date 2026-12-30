"""A targeted retest whose failing ids are all foreign or pre_existing (caused empty) records a landable
status; any caused id or missing classification stays ``fail``; a dropped target re-resolves or is named for a
re-collect, never a reason for ``fail``."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import landing_retest, landing_targeted_tests as ltt, retest_targeted
from coordinator_core.testing import git_setup

A, B = "pkg/tests/test_a.py::t0", "pkg/tests/test_b.py::t1"
RUN_ID = "run-x"


def _record(verdicts: dict, caused=(), failed=None) -> dict:
    return {
        "status": "fail",
        landing_retest.FAILED_TESTS_PARAM: list(verdicts) if failed is None else failed,
        "baseline": {"caused": list(caused), "foreign": [], "pre_existing": [], "evidence": sorted(verdicts)},
        retest_targeted.NODE_VERDICTS_KEY: verdicts,
    }


def test_all_foreign_and_pre_existing_lands_and_still_reads_clean_at_the_gate() -> None:
    record = _record({A: "foreign", B: "pre_existing"})

    assert retest_targeted._land_if_uncaused(record) == "pass"
    assert record[retest_targeted.PYTEST_STATUS_KEY] == "fail"
    assert ltt.failed_targeted_tests(record) == ([], "pass")


def test_a_caused_id_stays_fail() -> None:
    record = _record({A: "foreign", B: "caused"}, caused=[B])

    assert retest_targeted._land_if_uncaused(record) == "fail"
    assert retest_targeted.PYTEST_STATUS_KEY not in record


def test_a_caused_verdict_with_empty_baseline_caused_stays_fail() -> None:
    assert retest_targeted._land_if_uncaused(_record({A: "caused"})) == "fail"


@pytest.mark.parametrize("breakage", ["no-baseline", "no-verdicts", "unclassified-id", "no-ids", "bad-caused-type"])
def test_a_missing_or_unreadable_classification_stays_fail(breakage) -> None:
    record = _record({A: "foreign"})
    if breakage == "no-baseline":
        del record["baseline"]
    elif breakage == "no-verdicts":
        del record[retest_targeted.NODE_VERDICTS_KEY]
    elif breakage == "unclassified-id":
        record[landing_retest.FAILED_TESTS_PARAM] = [A, B]
    elif breakage == "no-ids":
        record[landing_retest.FAILED_TESTS_PARAM] = []
    else:
        record["baseline"]["caused"] = None

    assert retest_targeted._land_if_uncaused(record) == "fail"


def test_a_non_fail_status_is_untouched() -> None:
    record = {**_record({A: "foreign"}), "status": "error"}

    assert retest_targeted._land_if_uncaused(record) == "error"


def _running(root: Path, log_text: str) -> Path:
    path = landing_retest.fresh_verdict_path(root, RUN_ID)
    log = path.with_suffix(".log")
    path.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(log_text, encoding="utf-8")
    path.write_text(json.dumps({
        "run_id": RUN_ID, "status": "running", "tests": ["pkg/tests/test_a.py"], "log": str(log),
        "at": "2026-12-12T20:00:00+00:00", "deadline": "2999-01-01T00:00:00+00:00",
    }), encoding="utf-8")
    return path


def _finalise(tmp_path: Path, monkeypatch, classified: dict) -> tuple[int, dict]:
    monkeypatch.setattr(landing_retest, "landing_fingerprint", lambda *_a, **_k: "fp")
    monkeypatch.setattr(retest_targeted, "_covered_set", lambda *_a, **_k: ([], "manifest"))
    monkeypatch.setattr("coordinator_core.git.git_state.head_sha", lambda _r: "head")
    monkeypatch.setattr(retest_targeted, "_classify_reds", lambda *_a, **_k: classified)
    path = _running(tmp_path, "FAILED pkg/tests/test_a.py::t0 - boom\n1 failed in 0.1s\n")
    record = json.loads(path.read_text(encoding="utf-8"))
    code = retest_targeted._finalise_from_log(path, record, tmp_path, RUN_ID, {})
    return code, json.loads(path.read_text(encoding="utf-8"))


def test_the_poll_finaliser_records_pass_for_an_all_foreign_red(tmp_path: Path, monkeypatch) -> None:
    classified = {k: v for k, v in _record({A: "foreign"}).items() if k in ("baseline", retest_targeted.NODE_VERDICTS_KEY)}
    classified[retest_targeted.NODE_VERDICTS_KEY] = {"pkg/tests/test_a.py::t0": "foreign"}

    code, written = _finalise(tmp_path, monkeypatch, classified)

    assert code == 0 and written["status"] == "pass" and written[retest_targeted.PYTEST_STATUS_KEY] == "fail"


def test_the_poll_finaliser_keeps_fail_for_a_caused_red(tmp_path: Path, monkeypatch) -> None:
    node = "pkg/tests/test_a.py::t0"
    classified = {
        "baseline": {"caused": [node], "foreign": [], "pre_existing": [], "evidence": []},
        retest_targeted.NODE_VERDICTS_KEY: {node: "caused"},
    }

    code, written = _finalise(tmp_path, monkeypatch, classified)

    assert code == 1 and written["status"] == "fail"


def test_the_poll_finaliser_keeps_fail_when_nothing_was_classified(tmp_path: Path, monkeypatch) -> None:
    code, written = _finalise(tmp_path, monkeypatch, {})

    assert code == 1 and written["status"] == "fail"


def _git_repo(tmp_path: Path, files: list[str]) -> Path:
    root = tmp_path / "repo"
    for rel in files:
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("def test_x():\n    pass\n", encoding="utf-8")
    git_setup.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return root


def test_a_moved_file_re_resolves_to_its_one_current_path_keeping_the_node(tmp_path: Path) -> None:
    root = _git_repo(tmp_path, ["new/home/test_headless.py"])

    resolved, unresolved = retest_targeted._re_resolve(
        root, ["old/test_headless.py::test_one", "old/test_headless.py: 17 failing ids, listed in sidecar Run Report"],
    )

    assert resolved == {
        "old/test_headless.py::test_one": ["new/home/test_headless.py::test_one"],
        "old/test_headless.py: 17 failing ids, listed in sidecar Run Report": ["new/home/test_headless.py"],
    }
    assert unresolved == []


def test_an_ambiguous_or_absent_name_is_named_for_a_re_collect(tmp_path: Path) -> None:
    root = _git_repo(tmp_path, ["a/test_dup.py", "b/test_dup.py"])

    resolved, unresolved = retest_targeted._re_resolve(root, ["gone/test_dup.py", "gone/test_none.py::t", "not a path"])

    assert resolved == {} and unresolved == ["gone/test_dup.py", "gone/test_none.py::t", "not a path"]


def test_dropped_targets_are_named_under_the_re_collect_key() -> None:
    record: dict = {}
    retest_targeted._stamp_dropped(record, ["gone/test_x.py"], "note")

    assert record["dropped"] == ["gone/test_x.py"] and record[retest_targeted.RE_COLLECT_KEY] == ["gone/test_x.py"]

    empty: dict = {}
    retest_targeted._stamp_dropped(empty, [], "")
    assert empty == {}
