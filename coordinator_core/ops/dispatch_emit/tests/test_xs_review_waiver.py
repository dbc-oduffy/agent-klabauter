"""The retired XS review waiver never waives; the measured inputs stay, and the composed XS script keeps its one code-reviewer."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.testing import git_setup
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


def test_a_green_small_diff_no_longer_waives_the_review() -> None:
    assert xs_review_waived(**_OK) is False
    assert xs_review_waived(**{**_OK, "changed_lines": MAX_XS_DIFF_LINES}) is False
    assert xs_review_waived(**{**_OK, "changed_lines": 1}) is False


@pytest.mark.parametrize(
    "override",
    [
        {"declared_xs": False},
        {"changed_lines": MAX_XS_DIFF_LINES + 1},
        {"changed_lines": None},
        {"scoped_test_targets": False},
        {"falsifier_ran": False},
        {"code_paths": ["coordinator_core/hooks/guard_x.py"]},
        {"code_paths": ["CLAUDE.md"]},
    ],
)
def test_no_condition_set_waives_the_review(override: dict) -> None:
    assert xs_review_waived(**{**_OK, **override}) is False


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
    git_setup.run(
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


def test_the_script_no_longer_asks_for_a_waiver(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "_xsWaived" not in script
    assert "mode: 'waiver'" not in script
    assert "const _codeReviewOwed = (_manifest?.review_code_paths ?? []).length > 0;" in script


def test_the_xs_script_carries_its_one_code_reviewer_beside_the_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    script = compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        in_run_commit=True, writes=["pkg/foo.py"], **REVIEW_KW,
    )
    # executor, reviewer, and the conditional legs: stage read, ledger replan, verdict relay, halt commit
    assert len(AGENT_CALL_RE.findall(script)) == 6
    assert script.count("agentType:'coordinator:code-reviewer'") + script.count("agentType: 'coordinator:code-reviewer'") == 1
    assert "engineOp('verify.host_test_leg', { ..." in script
