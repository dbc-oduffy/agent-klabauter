"""The XS review waiver: each APM condition on both sides, the measured inputs, and their wiring into the composed script."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.fanout_cost import AGENT_CALL_RE
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.xs_review_waiver import (
    MAX_XS_DIFF_LINES,
    xs_diff_changed_lines,
    xs_falsifier_ran,
    xs_review_waived,
)

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_OK = dict(declared_xs=True, changed_lines=12, code_paths=["pkg/foo.py"], scoped_test_targets=True, falsifier_ran=True)
_PASS = {"status": "pass", "tests_run": 3}


def test_all_conditions_waive() -> None:
    assert xs_review_waived(**_OK) is True


@pytest.mark.parametrize(
    "override",
    [
        {"declared_xs": False},
        {"changed_lines": MAX_XS_DIFF_LINES + 1},
        {"changed_lines": None},
        {"scoped_test_targets": False},
        {"falsifier_ran": False},
        {"code_paths": ["coordinator_core/hooks/guard_x.py"]},
        {"code_paths": ["pkg/foo.py", "coordinator/skills/x/SKILL.md"]},
        {"code_paths": ["CLAUDE.md"]},
    ],
)
def test_any_failed_condition_keeps_review_owed(override: dict) -> None:
    assert xs_review_waived(**{**_OK, **override}) is False


def test_the_diff_bound_is_inclusive() -> None:
    assert xs_review_waived(**{**_OK, "changed_lines": MAX_XS_DIFF_LINES}) is True


@pytest.mark.parametrize(
    ("result", "declares", "ran"),
    [
        (_PASS, False, True),
        ({"status": "pass-with-skips", "tests_run": 1}, False, True),
        ({"status": "pass", "tests_run": 0}, False, False),
        ({"status": "fail", "tests_run": 3}, False, False),
        ({"status": "error", "tests_run": 3}, False, False),
        ({"status": "pass", "tests_run": True}, False, False),
        (None, False, False),
        ("pass", False, False),
        (_PASS, True, False),
        ({**_PASS, "red_without_change": False}, True, False),
        ({**_PASS, "red_without_change": True}, True, True),
        ({"status": "fail", "tests_run": 3, "red_without_change": True}, True, False),
    ],
)
def test_falsifier_ran_comes_from_the_scoped_test_leg(result, declares: bool, ran: bool) -> None:
    assert xs_falsifier_ran(result, declares_falsifier=declares) is ran


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=a@b", "-c", "user.name=t", *args], check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "foo.py").write_text("a\nb\nc\nd\n", encoding="utf-8")
    (tmp_path / "pkg" / "bar.py").write_text("x\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    return tmp_path


def test_diff_lines_count_added_plus_removed_in_one_numstat(repo: Path) -> None:
    (repo / "pkg" / "foo.py").write_text("a\nB\nc\nd\ne\n", encoding="utf-8")
    assert xs_diff_changed_lines(repo, ["pkg/foo.py"]) == 3


def test_diff_lines_ignore_paths_outside_the_declared_set(repo: Path) -> None:
    (repo / "pkg" / "foo.py").write_text("a\nB\nc\nd\n", encoding="utf-8")
    (repo / "pkg" / "bar.py").write_text("1\n2\n3\n4\n5\n", encoding="utf-8")
    assert xs_diff_changed_lines(repo, ["pkg/foo.py"]) == 2


def test_diff_lines_count_a_new_untracked_file_whole(repo: Path) -> None:
    (repo / "pkg" / "new.py").write_text("1\n2\n3\n", encoding="utf-8")
    assert xs_diff_changed_lines(repo, ["pkg/new.py"]) == 3


def test_diff_lines_never_undercount_an_unchanged_declared_file(repo: Path) -> None:
    assert xs_diff_changed_lines(repo, ["pkg/foo.py"]) == 4


def test_diff_lines_are_unmeasured_without_paths_or_git(repo: Path, tmp_path: Path) -> None:
    assert xs_diff_changed_lines(repo, []) is None
    assert xs_diff_changed_lines(tmp_path / "missing", ["pkg/foo.py"]) is None


def test_a_forty_one_line_diff_does_not_waive_through_the_measured_input(repo: Path) -> None:
    (repo / "pkg" / "foo.py").write_text("".join(f"{i}\n" for i in range(60)), encoding="utf-8")
    lines = xs_diff_changed_lines(repo, ["pkg/foo.py"])
    assert lines is not None and lines > MAX_XS_DIFF_LINES
    assert xs_review_waived(**{**_OK, "changed_lines": lines}) is False


def _script(monkeypatch: pytest.MonkeyPatch, arm: str = "xs") -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        **REVIEW_KW,
    )


def test_the_script_measures_both_inputs_before_the_waiver_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    measure = script.index("engineOp('verify.host_test_leg', { ...")
    op = script.index("engineOp('dispatch.xs_verify_verdict', { mode: 'waiver'")
    assert script.index("let _xsWaived = false;") < measure < op < script.index("const _codeReviewOwed")
    assert "leg: _xw, declares_falsifier: typeof _falsifierSpec !== 'undefined' && !!_falsifierSpec" in script
    assert ")?.waived === true;" in script


def test_the_measurement_keeps_the_host_leg_binding_of_the_verify_tests_call(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    start = script.index("engineOp('verify.host_test_leg', { ...")
    params = json.loads(script[start + len("engineOp('verify.host_test_leg', { ...") : script.index(", targets: _manifest.test_targets }", start)])
    assert params["out_path"].endswith("/test-leg.json")
    assert set(params) == {"base", "out_path", "judged"}


def test_a_failed_measurement_leaves_the_waiver_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "catch (_xe) { log('xs review waiver inputs unmeasured: '" in script
    assert "_xsWaived = false" in script and "?.waived === true" in script


def test_the_waiver_costs_the_xs_script_no_reviewer_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    script = compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        in_run_commit=True, **REVIEW_KW,
    )
    assert len(AGENT_CALL_RE.findall(script)) == 1, "the waiver adds no reviewer agent() site"
    assert "agentType: 'coordinator:code-reviewer'" not in script
    assert "engineOp('verify.host_test_leg', { ..." in script
