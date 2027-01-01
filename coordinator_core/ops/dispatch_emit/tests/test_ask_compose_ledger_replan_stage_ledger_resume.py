"""The M+ ledger-replan agent's stage call carries ledger_resume, its prompt names the credited_landed
items as landed, and the plan-blitz stage read never runs on a ledger resume. Asserts on composed text."""

from __future__ import annotations

import re

from coordinator_core.ops.dispatch_emit import ask_compose, script_minify, script_rename
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_LEDGER_CREDITED_FIELD
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
import pytest

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"


def _script(monkeypatch, arm: str = "m_plus") -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    # Assert on the source spelling: the shipped script is minified (comments stripped, identifiers shortened).
    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, _protected: script)
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="x.mjs", in_run_commit=True, **REVIEW_KW,
    )


def _replan_prompt(script: str) -> str:
    end = script.index("label: 'ledger-replan'")
    call = script[script.rindex("_replanLeg = () => agent(", 0, end):end]
    # The prompt text is hoisted into shared `_PF`/`_BB` constants; read the call with each one it names resolved.
    decls = dict(re.findall(r"^const (_(?:PFC?|BB)\d+) = (.*?);$", script, re.M | re.S))
    text = call
    seen: set[str] = set()
    while True:
        fresh = set(re.findall(r"\b_(?:PFC?|BB)\d+\b", text)) - seen
        if not fresh:
            return text
        seen |= fresh
        text += "".join(decls.get(name, "") for name in fresh)


def test_replan_stage_params_carry_ledger_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    replan = _replan_prompt(_script(monkeypatch))
    assert "only_rows" in replan and "ledger_resume: true" in replan


def test_replan_prompt_names_credited_landed_items(monkeypatch: pytest.MonkeyPatch) -> None:
    replan = _replan_prompt(_script(monkeypatch))
    assert RESUME_LEDGER_CREDITED_FIELD in replan and "never re-plan" in replan


def test_blitz_stage_read_is_skipped_on_a_ledger_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    reads = re.findall(r"^.*\{ await _blitzStageRead\(\); \}", script, re.M)
    assert reads and all("!_resumeLedger && !_stagedManifest" in line for line in reads)


def test_the_non_ledger_only_rows_resume_never_gains_ledger_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch)
    assert "only_rows: _gate.resume_rows" in script
    assert "ledger_resume: _gate" not in script and "...(_gate.resume_plan && _gate.resume_rows ? { only_rows: _gate.resume_rows, ledger_resume" not in script


def test_xs_arm_resume_ledger_branch_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch, arm="s")
    assert "if (_resumeLedger) { /* planRel already the ledger plan */ }" in script
