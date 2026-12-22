"""The stager moves pure prompt text and keeps every string the script compares, tests or parses inline."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import LONG_TEXT_BYTES, compact_staging, is_prompt_prose

_RECORD = "/rec"
_TEXT = "Resolve the failing leg by rerunning its stage command and report back with the reply verbatim. "
_OTHER = "Review the diff carefully and report every finding with its file and the line it sits on, please. "
_READER = (
    "const _PF3 = 'Read /rec/prompts/';\nconst _PF4 = '';\n"
    "const _PF5 = 'md in full and follow it as the rest of this brief.\\n';\n"
    "const _readStagedPrompt=(n)=>_PF3+_PF4+n+'.'+_PF5;\n"
)


def _residual(script: str) -> tuple[str, dict[str, str]]:
    sink: dict[str, str] = {}
    stager, _ = compact_staging(sink, _RECORD)
    return ask_compose._stage_residual_runs(script, stager), sink


def _fragments(script: str) -> tuple[str, dict[str, str]]:
    sink: dict[str, str] = {}
    stager, _ = compact_staging(sink, _RECORD)
    return ask_compose._stage_fragment_decls(script, stager), sink


def test_a_next_action_text_nobody_branches_on_stages_to_a_pointer():
    out, sink = _residual(f"const h = {{halted: 'x y', next_action: '{_TEXT}'}};\nlog(h.next_action);\n")
    assert any(_TEXT.strip() in body for body in sink.values())
    assert _TEXT not in out


def test_a_next_action_the_script_tests_with_a_string_method_stays_inline():
    script = f"const h = {{next_action: '{_TEXT}'}};\nif (h.next_action.startsWith('Resolve')) go();\n"
    out, sink = _residual(script)
    assert out == script and sink == {}


def test_a_next_action_compared_with_a_string_stays_inline_and_a_null_check_does_not_block_it():
    compared = f"const h = {{next_action: '{_TEXT}'}};\nif (h.next_action === mine) go();\n"
    out, sink = _residual(compared)
    assert out == compared and sink == {}
    presence = f"const h = {{next_action: '{_TEXT}'}};\nif (h.next_action !== null && typeof h.next_action === 'string') go();\n"
    assert _residual(presence)[1] != {}


def test_a_reason_text_stays_inline_even_when_nothing_compares_it():
    script = f"const h = {{halted: 'refusal', reason: '{_TEXT}'}};\n"
    out, sink = _residual(script)
    assert out == script and sink == {}


def test_a_prose_literal_that_is_compared_or_tested_never_stages():
    for use in (
        f"if (x === '{_TEXT}') go();\n",
        f"if (x !== '{_TEXT}') go();\n",
        f"if ('{_TEXT}' === x) go();\n",
        f"if (x.includes('{_TEXT}')) go();\n",
        f"const p = x.split('{_TEXT}');\n",
        f"switch (x) {{ case '{_TEXT}': go(); }}\n",
    ):
        out, sink = _residual(use)
        assert out == use and sink == {}, use


def test_the_same_prose_as_a_prompt_operand_stages():
    out, sink = _residual(f"const p = agent('{_TEXT}' + task);\n")
    assert any(_TEXT.strip() in body for body in sink.values())
    assert _TEXT not in out


def test_a_fragment_used_only_as_a_concatenation_operand_stages_and_the_reader_moves_ahead_of_it():
    script = f"const _PF1 = '{_TEXT}';\n{_READER}const a = 'x' + _PF1 + 'y';\n"
    out, sink = _fragments(script)
    assert any(_TEXT.strip() in body for body in sink.values())
    assert _TEXT not in out
    assert out.index("const _readStagedPrompt=") < out.index("const _PF1 = _readStagedPrompt(")
    assert out.count("const _readStagedPrompt=") == 1


def test_a_fragment_that_continues_a_path_or_sentence_never_stages():
    for text in (
        "/scratch/warp/run-1/terminal-commit-params.json; the command reads them and then replies to you. ",
        "commit, sha_reply and sha_memo are the only acts this stage may name in its reply to the run. ",
    ):
        script = f"const _PF1 = '{text}';\n{_READER}const a = 'written to ' + root + _PF1 + 'y';\n"
        out, sink = _fragments(script)
        assert out == script and sink == {}, text


def test_a_fragment_a_comparison_or_alias_reads_never_stages():
    for use in (
        "const b = (m === _PF1);\n",
        "const b = m.includes(_PF1);\n",
        "const _PF9 = _PF1;\n",
    ):
        script = f"const _PF1 = '{_OTHER}';\n{_READER}{use}"
        out, sink = _fragments(script)
        assert out == script and sink == {}, use


def test_long_text_is_prose_whatever_its_shape_and_a_short_token_is_not():
    assert is_prompt_prose("x" * LONG_TEXT_BYTES)
    assert not is_prompt_prose("x" * (LONG_TEXT_BYTES - 1))
    assert not is_prompt_prose("warp-2026-12-13-some-run-id-7e8b17-20261213T025036-217891")


def test_a_long_single_token_literal_stages_and_a_long_compared_one_does_not():
    blob = "x" * (LONG_TEXT_BYTES + 100)
    out, sink = _residual(f"const pad = '{blob}';\n")
    assert blob in sink.values() and blob not in out
    compared = f"if (v === '{blob}') go();\n"
    assert _residual(compared) == (compared, {})
