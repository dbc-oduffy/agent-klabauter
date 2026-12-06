"""Both commit prompts name engine_residue and carry RESIDUE_DIRECTIVE; the commit schema admits it."""

from __future__ import annotations

import re

from coordinator_core.git.residue_classes import REPLY_KEY, RESIDUE_DIRECTIVE
from coordinator_core.ops.dispatch_emit.ask_compose import _COMMIT_SCHEMA
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_commit_doc_paths import _FN, _compose
import pytest


def test_commit_stage_and_halt_prompts_carry_key_and_directive(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, in_run_commit=True)
    stage = script[script.index("_terminalCommitParamsLine({ ..._nextAction.params") :]
    halt = script[script.index(_FN) :]
    for text in (stage, halt):
        line = text.split("\n", 1)[0]
        assert REPLY_KEY in line
        hoisted = [m for m in re.findall(r"\b_BB\d+\b", line) if f"const {m} = `" in script]
        assert RESIDUE_DIRECTIVE in line + "".join(_decl(script, m) for m in hoisted)


def _decl(script: str, name: str) -> str:
    start = script.index(f"const {name} = `")
    return script[start : script.index("`;", start)]


def test_commit_schema_admits_engine_residue_as_nullable_string_array() -> None:
    prop = _COMMIT_SCHEMA["properties"][REPLY_KEY]
    assert prop == {"type": ["array", "null"], "items": {"type": "string"}}


def test_script_without_an_in_run_commit_names_no_directive(monkeypatch: pytest.MonkeyPatch) -> None:
    assert RESIDUE_DIRECTIVE not in _compose(monkeypatch)
