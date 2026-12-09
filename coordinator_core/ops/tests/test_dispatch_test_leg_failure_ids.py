"""The test leg names its failing node ids from JUnit XML, grades an id-less exit 1 incomplete, and seals receipts."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run as leg
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.win_portability import no_console_creationflags


def _junit(holder: Path, name: str, cases: list) -> None:
    body = "".join(
        f'<testcase classname="{cls}" name="{n}">' + ("<failure message='x'/>" if bad == "failure" else "<error message='x'/>" if bad == "error" else "") + "</testcase>"
        for cls, n, bad in cases
    )
    (holder / name).write_text(f'<?xml version="1.0"?><testsuites><testsuite>{body}</testsuite></testsuites>', encoding="utf-8")


def test_junit_failures_and_errors_become_node_ids(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "test_a.py").write_text("", encoding="utf-8")
    holder = tmp_path / "holder"
    holder.mkdir()
    _junit(holder, "junit-0.xml", [("pkg.test_a", "test_ok", ""), ("pkg.test_a", "test_bad", "failure"),
                                   ("pkg.test_a.TestC", "test_err[p1]", "error")])

    assert leg.junit_failing_ids(holder, tmp_path) == ["pkg/test_a.py::test_bad", "pkg/test_a.py::TestC::test_err[p1]"]


def test_progress_dots_only_output_still_yields_every_failing_id(tmp_path: Path) -> None:
    (tmp_path / "test_dots.py").write_text(
        "import pytest\n\n@pytest.mark.parametrize('n', range(5))\ndef test_f(n):\n    assert False\n", encoding="utf-8"
    )
    holder = tmp_path / "holder"
    holder.mkdir()
    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rN", "-p", "no:cacheprovider", f"--junitxml={leg._next_junit(holder)}", "test_dots.py"],
        cwd=str(tmp_path), capture_output=True, text=True, **no_console_creationflags(),
    )
    text = ran.stdout + ran.stderr

    assert ran.returncode == 1
    assert cov.failing_ids(text) == ()
    ids = leg._with_junit(cov.failing_ids(text), holder, tmp_path)
    assert ids == [f"test_dots.py::test_f[{n}]" for n in range(5)]


def test_the_wrapper_invoked_pytest_leg_yields_its_failing_ids_through_junit(tmp_path: Path) -> None:
    (tmp_path / "test_wrapped.py").write_text(
        "import pytest\n\n@pytest.mark.parametrize('n', range(3))\ndef test_w(n):\n    assert False\n", encoding="utf-8"
    )
    holder = tmp_path / "holder"
    basetemp = holder / "bt"
    basetemp.mkdir(parents=True)
    argv = leg._argv(tmp_path, tmp_path, basetemp, ["test_wrapped.py"])

    assert argv[:3] == [argv[0], "-c", leg._IDS_RUNNER]
    assert any(a.startswith("--junitxml=") for a in argv)
    ran = subprocess.run(argv, cwd=str(tmp_path), capture_output=True, text=True, **no_console_creationflags())

    assert ran.returncode == 1
    assert leg.junit_failing_ids(holder, tmp_path) == [f"test_wrapped.py::test_w[{n}]" for n in range(3)]


def test_text_ids_come_first_and_are_not_duplicated(tmp_path: Path) -> None:
    holder = tmp_path / "holder"
    holder.mkdir()
    (tmp_path / "test_a.py").write_text("", encoding="utf-8")
    _junit(holder, "junit-0.xml", [("test_a", "test_x", "failure"), ("test_a", "test_y", "failure")])

    assert leg._with_junit(["test_a.py::test_y"], holder, tmp_path) == ["test_a.py::test_y", "test_a.py::test_x"]


def test_each_phase_gets_its_own_junit_file(tmp_path: Path) -> None:
    first = leg._next_junit(tmp_path)
    first.write_text("<testsuites/>", encoding="utf-8")

    assert leg._next_junit(tmp_path) != first


@pytest.mark.parametrize(
    ("rc", "ids", "non", "expected"),
    [(1, [], [], True), (1, ["a::t"], [], False), (1, [], ["README.md"], False), (0, [], [], False), (2, [], [], False)],
)
def test_exit_one_with_no_recoverable_ids_is_incomplete_evidence(rc, ids, non, expected) -> None:
    assert leg.ids_unrecoverable(rc, ids, non) is expected
    assert leg.INCOMPLETE_IDS == "incomplete evidence: failing ids unavailable"


def test_head_that_differs_from_the_measured_rev_is_never_graded() -> None:
    result = {"status_after": "pass", "failing": ["a::t"], "pre_existing": ["a::t"], "failing_detail": []}

    sealed = leg.seal_receipt(result, measured_rev="1a32da93", actual_head="1b22f0c8")

    assert sealed["incomplete_evidence"] == leg.REVISION_MISMATCH
    assert sealed["status_after"] == "fail" and sealed["pre_existing"] == []
    message = sealed["failing_detail"][-1]["message"]
    assert "1a32da93" in message and "1b22f0c8" in message


def test_node_failing_at_head_and_passing_at_base_is_run_caused_not_pre_existing() -> None:
    result = {"failing": ["a::t", "b::u"], "pre_existing": ["a::t", "b::u"], "passed_at_base": ["a::t"], "new_red": []}

    sealed = leg.seal_receipt(result, measured_rev="abc", actual_head="abc")

    assert sealed["run_caused"] == ["a::t"]
    assert sealed["pre_existing"] == ["b::u"]
    assert sealed["new_red"] == ["a::t"]
    assert "a::t" not in sealed["passed_at_base"]


def test_a_receipt_with_one_node_in_two_categories_raises() -> None:
    with pytest.raises(ValueError, match="a::t"):
        leg.assert_disjoint({"pre_existing": ["a::t"], "sibling_owned": ["a::t"]})
    leg.assert_disjoint({"pre_existing": ["a::t"], "sibling_owned": ["b::u"], "foreign": [], "overlay_only": ["c::v"]})


def test_subprocess_leg_timeout_and_stale_output_both_raise(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops import dispatch_test_leg as dtl

    plan = tmp_path / "manifest.json"
    (tmp_path / "test-leg.measure.json").write_text('{"tests_run": 3}', encoding="utf-8")

    def boom(*a, **k):
        raise subprocess.TimeoutExpired(cmd="x", timeout=1800)

    monkeypatch.setattr(dtl.subprocess, "run", boom)
    with pytest.raises(ValueError, match="timed out"):
        dtl._subprocess_leg(tmp_path, plan, ["t.py"])
    assert not (tmp_path / "test-leg.measure.json").exists()
