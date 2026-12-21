"""The stage-brief ledger clause holds the run to `requirement` rows as non-PM, binding corrections."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_SENTENCE = (
    "A `requirement` row (origin `requirement`, sender in `from`) is a correction the EM or a peer bound to "
    "the run: it is not the PM's words, it binds the plan and plan review like a revision, and a PM row "
    "outranks it where they conflict."
)


def _script(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "s")
    return compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel="state/sizings/x.yaml",
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="x.mjs",
        in_run_commit=True,
        **REVIEW_KW,
    )


def test_both_ledger_clause_renderings_carry_the_requirement_sentence() -> None:
    assert _SENTENCE in ask_compose._LEDGER_CLAUSE
    assert _SENTENCE in ask_compose._RELAYED_LEDGER_CLAUSE


def test_the_composed_stage_prompts_carry_the_requirement_sentence(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _script(monkeypatch).replace("\\`", "`").replace("\\\\'", "'").replace("\\'", "'")
    assert "A `requirement` row (origin `requirement`, sender in `from`)" in script
    assert "a PM row outranks it where they conflict" in script
