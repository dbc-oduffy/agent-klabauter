"""Every leg's large static brief body leaves the composed ask script for a staged file; no stager leaves it inline."""

from __future__ import annotations

import re

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_staged_prompts, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_staged_prompts import _unshare_precedence
from coordinator_core.ops.workflow_scaffold import _js_string_literal

_RUN = "run-1"
_WIDENED = ("verdict", "row-prompt", "plan", "overlay-verify", "remnant-complete", "chain-emit")
_RESIDUAL_MIN_BODY_BYTES = ask_compose._RESIDUAL_MIN_BODY_BYTES


def _compose(**over) -> str:
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id=_RUN, session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", **REVIEW_KW, **over,
    )


def _staged_names(script: str) -> set[str]:
    """Every staged body the script reads: by `_readStagedPrompt(name)` or by a full prompts-path pointer."""
    path = rf"{re.escape(RECORD_DIR_ROOT)}/{_RUN}/prompts/([^\s'+]+)\.md in full"
    return set(re.findall(r"_readStagedPrompt\('([^']+)'\)", script)) | set(re.findall(path, script))


def _longest_literal(script: str) -> int:
    return max(len(m.encode()) for m in re.findall(r"'(?:[^'\\\n]|\\.)*'", script))


def test_every_leg_stages_its_body_and_no_large_static_literal_stays_inline():
    sink: dict[str, str] = {}
    script = _compose(staged_out=sink)
    assert len(sink) >= len(_WIDENED)
    assert _staged_names(script) == set(sink)
    assert _longest_literal(script) < _longest_literal(_compose()) // 2


def _one_spelling(script: str) -> str:
    """`script` with the two spellings staging leaves for one string made equal: a literal spliced into a template
    as `${'...'}`, and a template newline written raw or as `\\n`."""

    def _splice(m: "re.Match[str]") -> str:
        body = m.group(1).replace("\\'", "'").replace("${", "\\${")
        return re.sub(r"(?<!\\)`", lambda _: "\\`", body)

    folded = prompt_fragments.fold_literals(_unshare_precedence(script))
    return re.sub(r"\$\{'((?:[^'\\\n]|\\.)*)'\}", _splice, folded).replace("\\n", "\n")


def test_staging_every_leg_shrinks_the_script_and_the_text_round_trips(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    # An over-cap inline compose would itself stage more bodies; lift the cap so the two scripts differ only by this staging.
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
    # Binding rewrites staged text by design; this test pins only that staging moves text verbatim.
    monkeypatch.setattr(ask_staged_prompts, "bind_engine_commands", lambda text, **_kw: text)
    monkeypatch.setattr(ask_staged_prompts, "bind_settings_home", lambda text: text)
    sink: dict[str, str] = {}
    staged = _compose(staged_out=sink)
    inline = _compose()
    assert len(staged.encode()) < len(inline.encode())
    staged = re.sub(r"^const _readStagedPrompt ?=.*\n", "", staged, flags=re.M)
    for name, text in sink.items():
        pointer = _js_string_literal(
            f"Read REPO/{RECORD_DIR_ROOT}/{_RUN}/prompts/{name}.md in full and follow it as the rest of this brief.\n"
        )
        staged = staged.replace(f"_readStagedPrompt({_js_string_literal(name)})", _js_string_literal(text))
        staged = staged.replace(pointer, _js_string_literal(text))
    assert "_readStagedPrompt(" not in staged
    assert f"/{_RUN}/prompts/" not in staged
    # Staging precedes the precedence-tail share, so only the inline script carries the shared operand.
    assert _one_spelling(staged) == _one_spelling(inline)


def test_a_name_held_by_other_text_files_the_body_under_a_numbered_name():
    sink: dict[str, str] = {}
    stager = ask_compose._unique_stager(lambda name, text: sink.setdefault(name, text) and name, sink)
    assert stager("leg", "one") == "leg"
    assert stager("leg", "one") == "leg"
    assert stager("leg", "two") == "leg~2"
    assert sink == {"leg": "one", "leg~2": "two"}


def test_a_compose_after_a_staged_one_stages_nothing():
    _compose(staged_out={})
    assert ask_compose._ACTIVE_STAGER.get() is None
    assert "/prompts/" not in _compose()


def test_a_label_names_a_safe_file():
    big = ("A large static sentence the agent must follow. " * 20).replace("'", "")
    expr = _js_string_literal(big)
    sink: dict[str, str] = {}
    out = ask_compose._stage_expr(expr, "review:coordinator:code-reviewer", lambda n, t: sink.setdefault(n, t) and n)
    assert out == "review-coordinator-code-reviewer"
    assert sink == {"review-coordinator-code-reviewer": big}


def test_a_staged_body_is_at_least_the_compact_staging_floor():
    sink: dict[str, str] = {}
    _compose(staged_out=sink)
    assert sink
    assert min(len(text.encode()) for text in sink.values()) >= _RESIDUAL_MIN_BODY_BYTES
