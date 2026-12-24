"""The XS arm's one executor carries the manifest's scoped test targets and no review leg is owed on XS."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.xs_review_waiver import MAX_XS_DIFF_LINES, xs_review_waived
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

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


@pytest.mark.usefixtures("readable_compose")
def test_the_xs_executor_prompt_names_the_manifest_test_targets_and_asks_to_run_them(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    rule = "Scoped tests: run any test targets listed below after the change; report pass or fail and the tests run."
    lines = [ln.lstrip() for ln in script.splitlines()]
    assert any(ln.startswith("const _rowPrompt = (r) => _gate.arm === 'xs' ? _xsRowPrompt(r) : ") for ln in lines)
    row_prompt = next(ln for ln in lines if ln.startswith("const _xsRowPrompt = "))
    assert rule in row_prompt
    assert "(_manifest.test_targets ?? []).length ? '\\n\\nTest targets: ' + _manifest.test_targets.join(', ') : ''" in row_prompt
    assert "When the ask needs a choice between behaviours, make it and state it in your DONE line." in row_prompt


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
