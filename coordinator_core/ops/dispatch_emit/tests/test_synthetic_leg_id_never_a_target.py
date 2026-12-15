"""The synthetic `test_leg_run` leg id is never a pytest target or a red; a zero-selection leg reselects from the manifest."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit.ask_compose import _test_blockers_js
from coordinator_core.win_portability import no_console_creationflags

_KW = dict(base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0, cwd="REPO")


def _run_with(monkeypatch, verdicts, declared):
    seen: list[list[str]] = []

    def fake(targets, **_kw):
        seen.append(list(targets))
        return dict(verdicts[len(seen) - 1])

    monkeypatch.setattr(tlr, "_run_retrying", fake)
    monkeypatch.setattr(tlr, "_declared_test_targets", lambda _root, _run: list(declared))
    return seen


def test_synthetic_id_is_dropped_from_the_pytest_targets(monkeypatch) -> None:
    ok = {"tests_run": 3, "failing": [], "status_after": "pass"}
    seen = _run_with(monkeypatch, [ok], [])
    result = tlr.run(["a/test_x.py", tlr.SYNTHETIC_LEG_ID], **_KW)
    assert seen == [["a/test_x.py"]]
    assert result["tests_run"] == 3


def test_synthetic_id_never_stays_in_a_red_list(monkeypatch) -> None:
    red = {"tests_run": 1, "failing": ["test_leg_run", "a/test_x.py::t"], "new_red": ["test_leg_run"],
           "pre_existing": ["test_leg_run"], "failing_detail": [{"node_id": "test_leg_run", "message": "m"}]}
    _run_with(monkeypatch, [red], [])
    result = tlr.run(["a/test_x.py"], **_KW)
    assert result["failing"] == ["a/test_x.py::t"]
    assert result["new_red"] == [] and result["pre_existing"] == []
    assert result["failing_detail"][0]["node_id"] == "test_leg_run"


def test_zero_selection_reselects_the_manifest_declared_files(monkeypatch) -> None:
    empty = {"tests_run": 0, "failing": [], "status_after": "fail",
             "failing_detail": [{"node_id": "test_leg_run", "message": "ran zero tests"}]}
    ok = {"tests_run": 136, "failing": [], "status_after": "pass"}
    seen = _run_with(monkeypatch, [empty, ok], ["m/test_a.py", "m/test_b.py"])
    result = tlr.run(["a/test_x.py"], **_KW)
    assert seen == [["a/test_x.py"], ["m/test_a.py", "m/test_b.py"]]
    assert result["tests_run"] == 136 and result["status_after"] == "pass"
    assert result[tlr.RESELECTED_KEY] == ["m/test_a.py", "m/test_b.py"]


def test_synthetic_only_targets_reselect_without_running_the_synthetic_id(monkeypatch) -> None:
    ok = {"tests_run": 5, "failing": [], "status_after": "pass"}
    seen = _run_with(monkeypatch, [ok], ["m/test_a.py"])
    tlr.run([tlr.SYNTHETIC_LEG_ID], **_KW)
    assert seen == [["m/test_a.py"]]


def test_a_selection_that_ran_tests_does_not_reselect(monkeypatch) -> None:
    ok = {"tests_run": 2, "failing": [], "status_after": "pass"}
    seen = _run_with(monkeypatch, [ok], ["m/test_a.py"])
    result = tlr.run(["a/test_x.py"], **_KW)
    assert seen == [["a/test_x.py"]]
    assert tlr.RESELECTED_KEY not in result


def test_a_real_red_is_still_a_red(monkeypatch) -> None:
    red = {"tests_run": 1, "failing": ["a/test_x.py::t"], "status_after": "fail"}
    seen = _run_with(monkeypatch, [red], ["m/test_a.py"])
    result = tlr.run(["a/test_x.py"], **_KW)
    assert seen == [["a/test_x.py"]]
    assert result["failing"] == ["a/test_x.py::t"]


_PROGRAM = """
const _src = %s;
%s
console.log(JSON.stringify(_t.map((x) => x.node_id)));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.parametrize("failing,expected", [
    (["test_leg_run"], []),
    (["test_leg_run", "a/test_x.py::t"], ["a/test_x.py::t"]),
])
def test_composed_blocker_js_counts_no_red_for_the_synthetic_id(failing, expected) -> None:
    src = {"status_after": "fail", "failing": failing,
           "failing_detail": [{"node_id": "test_leg_run", "message": "ran zero tests"}]}
    decl = _test_blockers_js("_src", "_t")
    out = subprocess.run(
        [shutil.which("node"), "-"], input=_PROGRAM % (json.dumps(src), decl.replace("_tFailing", "_t")),
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout
    assert json.loads(out) == expected
