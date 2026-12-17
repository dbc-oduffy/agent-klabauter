"""The XS arm's one executor carries the manifest's scoped test targets and no review leg is owed on XS."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import XS_EXECUTOR_TEST_JS, compose_ask_script
from coordinator_core.ops.dispatch_emit.xs_review_waiver import MAX_XS_DIFF_LINES, xs_review_waived
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.win_portability import no_console_creationflags

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _script(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    return compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel="state/sizings/x.yaml",
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="x.mjs",
        **REVIEW_KW,
    )


def _eval(arm: str, targets: list[str]) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    prog = (
        f"const _gate = {{ arm: {json.dumps(arm)} }};\n"
        f"const _manifest = {{ test_targets: {json.dumps(targets)} }};\n"
        f"console.log(JSON.stringify({XS_EXECUTOR_TEST_JS}));"
    )
    out = subprocess.run([node, "-e", prog], capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip())


def test_xs_executor_prompt_names_the_manifest_test_targets_and_asks_to_run_them() -> None:
    text = _eval("xs", ["tests/test_a.py::test_one", "tests/test_b.py"])
    assert "run these test targets and report their status" in text
    assert "tests/test_a.py::test_one, tests/test_b.py" in text


@pytest.mark.parametrize("arm", ["s", "m_plus", "roadmap"])
def test_other_arms_executor_prompt_carries_no_xs_test_clause(arm: str) -> None:
    assert _eval(arm, ["tests/test_a.py"]) == ""


def test_xs_with_no_test_targets_adds_no_test_clause() -> None:
    assert _eval("xs", []) == ""


def test_the_xs_test_clause_rides_the_executor_row_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert XS_EXECUTOR_TEST_JS in script
    assert script.index(XS_EXECUTOR_TEST_JS) < script.index("const _groups = {};")


def test_xs_review_legs_are_off_and_the_wave_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "_xsWaived" not in script
    assert "if (!_halted && !_codeReviewOwed && (_gate.arm === 'xs' || _xsTail)) { _reviewWave = []; }" in script


_OK = dict(declared_xs=True, changed_lines=12, code_paths=["pkg/foo.py"], scoped_test_targets=True, falsifier_ran=True)


def test_every_condition_holding_still_keeps_the_review_agent() -> None:
    assert xs_review_waived(**_OK) is False
    assert xs_review_waived(**{**_OK, "changed_lines": MAX_XS_DIFF_LINES}) is False


@pytest.mark.parametrize(
    "override",
    [
        {"declared_xs": False},
        {"changed_lines": MAX_XS_DIFF_LINES + 1},
        {"changed_lines": None},
        {"code_paths": ["coordinator_core/hooks/x.py"]},
        {"code_paths": ["coordinator/bin/install.py"]},
        {"code_paths": ["agents/executor.md"]},
        {"code_paths": ["CLAUDE.md"]},
        {"scoped_test_targets": False},
        {"falsifier_ran": False},
    ],
)
def test_any_failing_condition_keeps_the_review_agent(override: dict) -> None:
    assert xs_review_waived(**{**_OK, **override}) is False
