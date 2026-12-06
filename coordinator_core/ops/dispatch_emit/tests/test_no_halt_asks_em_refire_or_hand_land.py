"""No composed halt `next_action` / `reason` and no `unlanded_ask` notice asks the EM to refire or to land by hand."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import unlanded_ask
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose

pytestmark = pytest.mark.complete

_REFIRE = re.compile(r"(?<!\bno )(?<!\bnot a )(?<!\bnever )(?<!\bnot )\bre-?fire\b(?! budget)(?! reproduces)", re.I)
_BY_HAND = re.compile(r"\bby hand\b", re.I)
_ROUTE_TO_OWNER = re.compile(r"\broute to the owner\b", re.I)
_EM_PERFORMED = re.compile(r"\bem-performed\b|\bEM, perform\b", re.I)
_PATTERNS = (_REFIRE, _BY_HAND, _ROUTE_TO_OWNER, _EM_PERFORMED)
_JS_STRING = re.compile(r"""'((?:[^'\\\n]|\\.)*)'|"((?:[^"\\\n]|\\.)*)\"""")
_KEYED = re.compile(r"\b(?:next_action|reason)\b\s*[:=]")


def _offences(text: str) -> list[str]:
    return [m.group(0) for rx in _PATTERNS for m in rx.finditer(text)]


def _keyed_literals(script: str) -> list[tuple[str, str]]:
    """Every JS string literal on a line that sets `next_action` or `reason`, as (line, literal)."""
    out: list[tuple[str, str]] = []
    for line in script.split("\n"):
        if not _KEYED.search(line):
            continue
        for m in _JS_STRING.finditer(line):
            literal = m.group(1) if m.group(1) is not None else m.group(2)
            if " " in literal.strip():
                out.append((line.strip()[:160], literal))
    return out


def _compose_variants() -> dict[str, str]:
    return {
        "default": _compose(),
        "in_run_commit": _compose(in_run_commit=True, script_path="x.mjs"),
        "sizing": _compose(prompt=None, sizing_rel="state/sizings/2026-12/s.yaml", in_run_commit=True, script_path="x.mjs"),
    }


@pytest.mark.parametrize("variant", ["default", "in_run_commit", "sizing"])
def test_no_composed_next_action_or_reason_names_a_refire_or_hand_land(variant: str) -> None:
    script = _compose_variants()[variant]
    literals = _keyed_literals(script)
    assert len(literals) > 20, "scan found too few next_action/reason literals; the scan is broken"
    found = sorted({(literal[:140], hit) for _, literal in literals for hit in _offences(literal)})
    assert not found, f"composed halt text addressed to the EM names a refire or a by-hand step: {found}"


def test_the_scan_catches_a_reintroduced_refire_or_by_hand_next_action() -> None:
    script = (
        "_halted = { halted: 'x', next_action: 'Fix the cause, then refire: ' + _cmd };\n"
        "_halted = { halted: 'y', reason: 'Commit the paths by hand' };\n"
        "_halted = { halted: 'z', next_action: 'The engine resumes this run' };\n"
        "_halted = { halted: 'w', next_action: 'A refire reproduces the refusal: revise the run' };\n"
        "_halted = { halted: 'v', next_action: 'Owner decision: route to the owner of the file' };\n"
        "_halted = { halted: 'u', reason: 'EM, perform the discharge' };\n"
        "_halted = { halted: 't', reason: 'row C5 is em-performed' };\n"
    )
    hits = [hit for _, literal in _keyed_literals(script) for hit in _offences(literal)]
    assert sorted(h.lower() for h in hits) == [
        "by hand", "em, perform", "em-performed", "refire", "route to the owner",
    ]


def _notice_texts() -> list[str]:
    """Constant text of every `line = ...` notice the tick builds, and of the pause line and resume call it renders."""
    src = Path(unlanded_ask.__file__).read_text(encoding="utf-8")
    texts: list[str] = []
    for node in ast.walk(ast.parse(src)):
        targets = [t.id for t in getattr(node, "targets", []) if isinstance(t, ast.Name)]
        if isinstance(node, ast.Assign) and "line" in targets:
            texts += [c.value for c in ast.walk(node.value) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_pause_line":
            texts += [c.value for c in ast.walk(node) if isinstance(c, ast.Constant) and isinstance(c.value, str)]
    return texts


def test_no_unlanded_ask_notice_names_a_refire_or_hand_land_to_the_em() -> None:
    texts = _notice_texts()
    assert len(texts) > 6, "scan found too few notice literals; the scan is broken"
    rendered = texts + [
        unlanded_ask._resume_call(None, "r"),
        unlanded_ask._resume_call("state/sizings/s.yaml", "r"),
        unlanded_ask._pause_line("stem", "r", "test_infra_failure", "text", "tail"),
        unlanded_ask._pause_line("stem", "r", "no-such-kind", "text", "tail"),
    ]
    found = [(t, hit) for t in rendered for hit in _offences(t)]
    assert not found, f"unlanded_ask notice text addressed to the EM names a refire or a by-hand step: {found[:8]}"
