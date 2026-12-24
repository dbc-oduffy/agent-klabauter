"""Ratchet: every agent() call that does work, in every composed workflow, is sent exactly one ``sidecar_dir:``
marker and the heredoc-fallback phrase of ``agent_sidecar.sidecar_clause``, in the call or in the prompt file it
names. No exemption by label: a call goes without only when its own text says it runs one command or does no work."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops._workflow_contract import _AGENT_CALL_SITE, _find_matching_paren, scrub
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.agent_sidecar import SIDECAR_DIR_MARKER_PREFIX, sidecar_clause
from coordinator_core.ops.dispatch_emit.leg_register import _mask_regex_literals
from coordinator_core.ops.dispatch_emit.tests.test_leg_register_ratchet import _composed
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_brief_and_halt import (
    _compose as _compose_pipeline,
    _segment,
    _stage,
)
from pathlib import Path

pytestmark = pytest.mark.complete

_LABEL_RE = re.compile(r"label: ('[^']*'|\"[^\"]*\")")
_HEREDOC_PHRASES = ("Bash heredoc", "never skip it")
_HOISTED_PROMPT_REF = re.compile(r"\b(_\w*Prompt)\b")


def _calls(script: str) -> list[str]:
    scrubbed = scrub(_mask_regex_literals(script))
    out = []
    for m in _AGENT_CALL_SITE.finditer(scrubbed):
        open_paren = m.end() - 1
        out.append(script[open_paren : _find_matching_paren(scrubbed, open_paren)])
    return out


def _hoisted_definition(script: str, name: str) -> str:
    """Text of the ``const <name> = ...`` line or ``function <name>(...) {...}`` block a call's prompt is hoisted into."""
    found = re.search(rf"^[ \t]*const {name} = [^\n]*", script, re.M) or re.search(
        rf"^[ \t]*function {name}\(.*?\n  \}}", script, re.M | re.S
    )
    return found.group(0) if found else ""


def _expand_hoisted_prompts(call: str, script: str, seen: frozenset[str] = frozenset()) -> str:
    """A call whose prompt is a hoisted ``_xxxPrompt`` is judged by that definition's text, followed transitively.

    Trap: an unresolvable reference stays unexpanded, so the call still reads as bare and offends."""
    out = call
    for name in dict.fromkeys(_HOISTED_PROMPT_REF.findall(call)):
        if name in seen:
            continue
        definition = _hoisted_definition(script, name)
        out += _expand_hoisted_prompts(definition, script, seen | {name}) if definition else ""
    return out


def _with_shared_clause(raw: str, script: str) -> str:
    """``raw`` with each reference to the script's one shared clause constant replaced by that constant's text."""
    shared = re.search(r"^const (_SCH) = (.*);$", script, re.M)
    return re.sub(r"\b_SCH\b", lambda _: shared.group(2), raw) if shared else raw


def _label(call: str) -> str:
    found = _LABEL_RE.search(call)
    return found.group(1) if found else call[:80]


#: A pointer to a prompt the run stages on disk; the leg reads that file as the rest of its brief.
_STAGED_POINTER = re.compile(r"Read [^\s']*/prompts/([^/\s']+)\.md in full and follow it as the rest of this brief\.")
_STAGED_READ = re.compile(r"_readStagedPrompt\('([^']+)'\)")
#: Calls that write no sidecar and so are handed no dir: one engine command relayed, or a status-only re-ask.
_NO_SIDECAR_WORDS = ("Run this one engine command exactly", "Do no new work.", "no new work is owed")
#: The sizing legs' two-armed prompt: each arm is a whole prompt with its own clause, and one of them is sent.
_ARM_TEST = "(_hostGateOwner() ? "
#: Alternatives on the run's arm: `_rowPrompt` hands over to `_xsRowPrompt`, so each is judged by its own text.
_ROW_PROMPTS = ("_rowPrompt", "_xsRowPrompt")


def _with_staged_bodies(text: str, staged: dict[str, str]) -> str:
    """``text`` with each staged-prompt pointer followed by the body it names; an unknown name stays bare."""
    for pattern in (_STAGED_POINTER, _STAGED_READ):
        text = pattern.sub(lambda m: m.group(0) + staged.get(m.group(1), ""), text)
    return text


def _judged_texts(raw: str, script: str, staged: dict[str, str]) -> list[tuple[str, int]]:
    """Each prompt text this call can send, with the number of markers it must carry."""
    def whole(text: str) -> str:
        return _with_staged_bodies(_with_shared_clause(text, script), staged)

    call = _expand_hoisted_prompts(raw, script)
    rows = [_hoisted_definition(script, name) for name in _ROW_PROMPTS]
    if all(rows) and all(row in call for row in rows):
        for row in rows:
            call = call.replace(row, "")
        return [(whole(call), 0), *((whole(row), 1) for row in rows)]
    call = whole(call)
    if any(words in call for words in _NO_SIDECAR_WORDS):
        return [(call, 0)]
    return [(call, 2 if _ARM_TEST in call else 1)]


def _offences(workflow: str, script: str, staged: dict[str, str] | None = None) -> list[str]:
    bad = []
    for raw in _calls(script):
        for text, wanted in _judged_texts(raw, script, staged or {}):
            count = text.count(SIDECAR_DIR_MARKER_PREFIX)
            if count != wanted:
                bad.append(f"{workflow} {_label(raw)}: {count} sidecar_dir markers")
            missing = [p for p in _HEREDOC_PHRASES if wanted and p not in text]
            if missing:
                bad.append(f"{workflow} {_label(raw)}: heredoc fallback missing {missing}")
    return bad


def test_the_phrases_checked_are_the_ones_the_clause_carries() -> None:
    clause = sidecar_clause("x/")
    assert all(p in clause for p in _HEREDOC_PHRASES)


def test_every_composed_workflow_agent_call_names_its_sidecar_and_the_heredoc_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged: dict[str, dict[str, str]] = {}
    compose = ask_compose.compose_ask_script

    def recording(**kw) -> str:
        script = compose(**kw)
        staged[script] = kw["staged_out"]
        return script

    monkeypatch.setattr(ask_compose, "compose_ask_script", recording)
    composed = dict(_composed(tmp_path))
    composed["pipeline"] = [
        _compose_pipeline(
            [
                _segment(tmp_path, "pa", [_stage("make"), _stage("use", depends_on=["make"])]),
                _segment(tmp_path, "pb", [_stage("work")]),
            ]
        )
    ]
    offences = []
    total = 0
    for workflow, scripts in composed.items():
        for script in scripts:
            total += len(_calls(script))
            offences += _offences(workflow, script, staged.get(script))
    assert total > 50
    assert not offences, "\n".join(sorted(set(offences)))


def test_the_ratchet_refuses_a_call_without_the_clause() -> None:
    script = "const r = await agent('do a thing', { label: 'bare', agentType: 'x', model: 'sonnet' });"
    assert _offences("t", script) == [
        "t 'bare': 0 sidecar_dir markers",
        "t 'bare': heredoc fallback missing ['Bash heredoc', 'never skip it']",
    ]


def test_the_ratchet_refuses_a_doubled_marker() -> None:
    clause = sidecar_clause("d/")
    script = f"await agent({'x' + clause + clause!r}, {{ label: 'dup' }});"
    assert any("2 sidecar_dir markers" in o for o in _offences("t", script))


@pytest.mark.parametrize("phrase", _HEREDOC_PHRASES)
def test_the_ratchet_refuses_a_call_missing_one_phrase(phrase) -> None:
    script = f"await agent({sidecar_clause('d/').replace(phrase, 'zzz')!r}, {{ label: 'p' }});"
    assert any("heredoc fallback missing" in o for o in _offences("t", script))


def test_a_hoisted_prompt_is_judged_by_its_definition_transitively() -> None:
    clause = sidecar_clause("d/")
    call = "await agent(_groupPrompt(g), { label: 'work:' + g });"
    group = "function _groupPrompt(g) {\n    return ms.map((m) => _rowPrompt(m)).join('');\n  }\n"
    bare = f"const _rowPrompt = (r) => 'x';\n{group}{call}"
    carried = f"const _rowPrompt = (r) => {'x' + clause!r};\n{group}{call}"
    assert _offences("t", bare)
    assert _offences("t", carried) == []
    assert _offences("t", f"{group}{call}")


def test_a_staged_prompt_is_judged_by_the_body_it_names() -> None:
    script = "await agent('Read REPO/state/warp/r/prompts/p-1.md in full and follow it as the rest of this brief.\\n', { label: 'x' });"
    assert _offences("t", script, {"p-1": sidecar_clause("d/")}) == []
    assert _offences("t", script, {"p-1": "no clause"})
    assert _offences("t", script)


def test_alternative_row_prompts_each_need_their_own_clause() -> None:
    clause = "x" + sidecar_clause("d/")
    call = "await agent(_rowPrompt(r), { label: 'work:' + r });"

    def script(row: str, xs: str) -> str:
        return f"const _xsRowPrompt = (r) => {xs!r};\nconst _rowPrompt = (r) => xs ? _xsRowPrompt(r) : {row!r};\n{call}"

    assert _offences("t", script(clause, clause)) == []
    assert _offences("t", script(clause, "x")) and _offences("t", script("x", clause))


def test_a_one_command_relay_that_names_a_sidecar_dir_offends() -> None:
    script = f"await agent({'Run this one engine command exactly.' + sidecar_clause('d/')!r}, {{ label: 'p' }});"
    assert _offences("t", script)
