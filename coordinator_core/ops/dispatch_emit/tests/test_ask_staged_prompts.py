"""ask_staged_prompts: static prompt bodies leave the composed ask script as pointers to record-dir files."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from coordinator_core.locked_write import LockTimeout
from coordinator_core.ops.dispatch_emit import ask_compose, ask_staged_prompts, cli, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import MIN_STAGE_BYTES, stage, stage_literal_runs
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, unshare_agent_head
from coordinator_core.ops.workflow_scaffold import _js_string_literal

_RUN = "run-1"
_BIG = "A large static sentence the agent must follow. " * 20
_STAGED_NAMES = (
    "verify", "scout", "reword", "accept", "xl-exit", "review-reverify", "halt-fix", "halt-reverify",
    "ledger-fix", "ledger-reverify", "ledger-remaining",
)


def _stager(sink):
    return lambda name, text: stage(name, text, sink, record_dir="rec")


def _compose(**over) -> str:
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id=_RUN, session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", **REVIEW_KW, **over,
    )


def test_stage_records_the_body_and_returns_the_pointer_literal() -> None:
    sink: dict[str, str] = {}
    pointer = stage("verify", "BODY", sink, record_dir="state/warp/run-1")
    assert sink == {"verify": "BODY"}
    assert pointer == _js_string_literal(
        "Read state/warp/run-1/prompts/verify.md in full and follow it as the rest of this brief.\n"
    )


def test_stage_refuses_a_name_recorded_with_other_text_and_accepts_the_same_text() -> None:
    sink: dict[str, str] = {}
    stage("x", "one", sink, record_dir="r")
    stage("x", "one", sink, record_dir="r")
    with pytest.raises(ValueError):
        stage("x", "two", sink, record_dir="r")


def test_a_large_run_is_staged_and_a_small_one_stays() -> None:
    sink: dict[str, str] = {}
    big = _BIG + "\n"
    head_big = _js_string_literal("head\n" + big)
    js = f"({_js_string_literal(big)} + dyn + 'small') + {head_big}"
    out = stage_literal_runs(js, "p", _stager(sink))
    assert sink == {"p": big, "p-2": big}
    assert "dyn + 'small'" in out and _BIG[:30] not in out


def test_adjacent_literals_join_into_one_staged_run_with_escapes_decoded() -> None:
    half = "it's a line\n" * 30
    sink: dict[str, str] = {}
    js = _js_string_literal(half) + " + " + _js_string_literal(half)
    out = stage_literal_runs(js, "p", _stager(sink))
    assert sink == {"p": half + half}
    assert out.count("prompts/p.md") == 1


@pytest.mark.parametrize("template", [False, True], ids=["concat", "template"])
@pytest.mark.parametrize("separator", [" ", "\n\n"])
def test_staging_keeps_separator_between_dynamic_path_and_read_instruction(template, separator):
    sink = {}
    body = separator + _BIG
    source = "`${path}" + body + "`" if template else "path + " + _js_string_literal(body)
    result = stage_literal_runs(source, "row", _stager(sink))
    if separator == " ":
        assert result == source and sink == {}
        return
    pointer = stage("row", _BIG, {}, record_dir="rec")
    if template:
        assert result == "`${path}" + separator + "${" + pointer + "}`"
    else:
        assert result == "path + " + _js_string_literal(separator) + " + " + pointer
    assert sink == {"row": _BIG}


_LINE = "A large static sentence the agent must follow.\n"


def _inline_before_pointer(out: str) -> str:
    return out[: out.index("Read rec/prompts/")]


def test_own_line_concat_prefix_command_stays_inline_whole() -> None:
    sink: dict[str, str] = {}
    text = "run this: cmd --x\n" + _LINE * 20
    out = stage_literal_runs("cmd + " + _js_string_literal(text), "row", _stager(sink))
    assert sink == {"row": _LINE * 20}
    assert "run this: cmd --x\\n" in _inline_before_pointer(out)
    assert _inline_before_pointer(out).endswith("\\n' + '")


def test_own_line_concat_without_a_line_break_stays_inline() -> None:
    sink: dict[str, str] = {}
    js = "cmd + " + _js_string_literal("run this: cmd --x " + _BIG)
    assert stage_literal_runs(js, "row", _stager(sink)) == js
    assert sink == {}


def test_own_line_template_prefix_command_stays_inline_whole() -> None:
    sink: dict[str, str] = {}
    source = "`${path} run this: cmd --x\n" + _LINE * 20 + "`"
    out = stage_literal_runs(source, "row", _stager(sink))
    assert sink == {"row": _LINE * 20}
    assert out.startswith("`${path} run this: cmd --x\n${")


def test_own_line_dynamic_operand_json_line_stays_inline_whole() -> None:
    sink: dict[str, str] = {}
    text = '","verdict":"x"}\n' + _LINE * 20
    source = "'{\"reviewer\":\"' + agent + " + _js_string_literal(text)
    out = stage_literal_runs(source, "row", _stager(sink))
    assert sink == {"row": _LINE * 20}
    assert '","verdict":"x"}' in out.split("Read rec/prompts/")[0]


def test_own_line_prefix_ending_in_newline_gains_no_extra_newline() -> None:
    sink: dict[str, str] = {}
    text = "intro line\n" + _LINE * 20
    out = stage_literal_runs("dyn + " + _js_string_literal(text), "row", _stager(sink))
    assert sink == {"row": _LINE * 20}
    assert "intro line\\n" in _inline_before_pointer(out)
    assert "\\n\\n" not in _inline_before_pointer(out)


def test_own_line_staged_body_ends_on_a_line_boundary() -> None:
    sink: dict[str, str] = {}
    text = _LINE * 20 + "partial sentence then"
    stage_literal_runs("dyn + " + _js_string_literal("\n" + text) + " + dyn", "row", _stager(sink))
    assert sink == {"row": _LINE * 20}


def test_double_quoted_literals_and_runs_below_the_floor_are_never_staged() -> None:
    sink: dict[str, str] = {}
    schema_like = '"' + "d" * (MIN_STAGE_BYTES + 10) + '"'
    short = _js_string_literal("s" * (MIN_STAGE_BYTES - 1))
    js = f"{schema_like} + {short}"
    assert stage_literal_runs(js, "p", _stager(sink)) == js
    assert sink == {}


def test_a_run_with_an_undecoded_escape_stays_inline() -> None:
    sink: dict[str, str] = {}
    js = "'" + "x" * MIN_STAGE_BYTES + "\\u00e9'"
    assert stage_literal_runs(js, "p", _stager(sink)) == js
    assert sink == {}


@pytest.fixture
def named_floor():
    """A floor above `MIN_STAGE_BYTES`: staging goes through the per-name stager, one full-path pointer per body."""
    token = ask_compose._STAGE_FLOOR.set(MIN_STAGE_BYTES + 1)
    try:
        yield
    finally:
        ask_compose._STAGE_FLOOR.reset(token)


def test_a_composed_bare_ask_names_every_staged_pointer(named_floor, one_minify_regime) -> None:
    sink: dict[str, str] = {}
    script = _compose(staged_out=sink)
    for name in _STAGED_NAMES:
        assert name in sink, name
        assert f"{RECORD_DIR_ROOT}/{_RUN}/prompts/{name}.md in full" in script, name
    assert len(_compose().encode()) > len(script.encode())


def test_own_line_literal_tail_before_an_operand_without_a_newline_stays_inline() -> None:
    sink: dict[str, str] = {}
    text = "\n" + _LINE * 20 + "partial sentence then"
    stage_literal_runs("dyn + " + _js_string_literal(text) + " + dyn", "row", _stager(sink))
    assert sink == {"row": _LINE * 20}


def test_the_pointer_and_the_ask_text_path_are_anchored_to_the_repo_root(named_floor) -> None:
    script = _compose(staged_out={})
    assert f"REPO/{RECORD_DIR_ROOT}/{_RUN}/pm-intent.md" in script
    assert f"Read REPO/{RECORD_DIR_ROOT}/{_RUN}/prompts/verify.md" in script
    assert f"Read {RECORD_DIR_ROOT}/{_RUN}/prompts/" not in script


@pytest.fixture
def one_minify_regime(monkeypatch: pytest.MonkeyPatch) -> None:
    """The staged and the inline compose both stay readable and uncapped, so a size or text comparison sees one shape."""
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 1 << 40)
    monkeypatch.setattr(ask_compose._emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 1 << 40)
    monkeypatch.setattr(ask_compose._compose_size, "ASK_SCRIPT_CEILING_BYTES", 1 << 40)


def test_the_default_compose_stages_through_one_compact_reader_at_the_default_floor(one_minify_regime) -> None:
    assert ask_compose._DEFAULT_STAGE_FLOOR < MIN_STAGE_BYTES
    assert ask_compose._STAGE_FLOOR.get() == ask_compose._DEFAULT_STAGE_FLOOR
    sink: dict[str, str] = {}
    script = _compose(staged_out=sink)
    (declaration,) = _COMPACT_DECL.findall(script)
    assert f"Read REPO/{RECORD_DIR_ROOT}/{_RUN}/prompts/" in declaration
    references = set(_COMPACT_READ.findall(_COMPACT_DECL.sub("", script)))
    assert references and references <= sink.keys()
    assert len(_compose().encode()) > len(script.encode())


def test_a_run_between_the_default_floor_and_the_old_floor_is_staged_by_default_only() -> None:
    body = "A static sentence the agent follows. " * 5
    assert ask_compose._DEFAULT_STAGE_FLOOR <= len(body) < MIN_STAGE_BYTES
    sink: dict[str, str] = {}
    stager, _ = ask_staged_prompts.compact_staging(sink, "rec")
    js = _js_string_literal(body)
    assert stage_literal_runs(js, "p", stager, floor=ask_compose._DEFAULT_STAGE_FLOOR) != js
    assert stage_literal_runs(js, "p", stager, floor=MIN_STAGE_BYTES) == js


def test_without_staged_out_every_body_stays_inline() -> None:
    script = _compose()
    assert "/prompts/" not in script
    assert "You are the run's one closing agent" in script.replace("\\'", "'")


_BB_DECL = re.compile(r"^const (_BB\d+) = `((?:[^`\\]|\\.)*)`;\n", re.M | re.S)
_COMPACT_DECL = re.compile(r"^const _readStagedPrompt ?= ?[^\n]+;\n", re.M)
_COMPACT_READ = re.compile(r"_readStagedPrompt\('(p-[0-9a-f]{8,64})'\)")


def _is_body_name(name: str, text: str | bytes) -> bool:
    """`name` is `p-` and a leading run of the body's sha256 of one of the widths `compact_staging` tries."""
    data = text.encode("utf-8") if isinstance(text, str) else text
    digest = hashlib.sha256(data).hexdigest()
    return any(name == f"p-{digest[:w]}" for w in (*ask_staged_prompts.STAGED_NAME_DIGITS, 64))


# A delivered script names the reader and each staged file under whatever short names `compact_delivered` chose.
_DELIVERED_READER_DECL = re.compile(r"^const _[\w$]+ ?= ?\(n\) ?=> ?'Read [^\n]+;\n", re.M)
_DELIVERED_NAME = re.compile(r"'(p-[0-9a-f]{8,64})'")


@pytest.fixture
def compact_floor():
    token = ask_compose._STAGE_FLOOR.set(150)
    try:
        yield
    finally:
        ask_compose._STAGE_FLOOR.reset(token)


def _unshare_precedence(script: str) -> str:
    """Inline post-staging shared consts (`_BBn`, `_agentHead`, precedence tail) back into each use."""
    fn = ask_compose._PRECEDENCE_TAIL_FN
    script = unshare_agent_head(script)
    decls = {
        name: "'" + re.sub(r"\\(.)|'", lambda m: (m.group(1) if m.group(1) in ("`", "$") else m.group(0)) if m.group(1) else "\\'", text) + "'"
        for name, text in _BB_DECL.findall(script)
    }
    if decls:
        script = _BB_DECL.sub("", script)
        for name in sorted(decls, key=lambda n: -int(n[3:])):
            script = re.sub(rf"\b{name}\b", lambda _m, t=decls[name]: t, script)
        script = prompt_fragments.fold_literals(script)
    m = re.search(rf"const {fn} = `((?:[^`\\]|\\.)*)`;\n", script)
    if not m:
        return script
    tail = m.group(1).replace("\\`", "`")
    body = script[: m.start()] + script[m.end() :]
    body = body.replace(f"' + {fn} + '", tail)
    return re.sub(rf"' \+ {fn}(?![A-Za-z0-9_])", lambda _m: tail + "'", body)


def test_pointer_replaced_text_equals_the_inline_script(monkeypatch: pytest.MonkeyPatch, compact_floor, one_minify_regime) -> None:
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    # Binding rewrites staged text by design; this test pins only that staging moves text verbatim.
    monkeypatch.setattr(ask_staged_prompts, "bind_engine_commands", lambda text, **_: text)
    monkeypatch.setattr(ask_staged_prompts, "bind_settings_home", lambda text: text)
    sink: dict[str, str] = {}
    staged = _compose(staged_out=sink)
    inline = _compose()
    (declaration,) = _COMPACT_DECL.findall(staged)
    assert f"Read REPO/{RECORD_DIR_ROOT}/{_RUN}/prompts/" in declaration
    assert ".md in full and follow it as the rest of this brief." in declaration
    staged = _COMPACT_DECL.sub("", staged)
    references = set(_COMPACT_READ.findall(staged))
    assert references and references <= sink.keys()
    for name, text in sink.items():
        if name.startswith("p-"):
            assert _is_body_name(name, text)
            pointer = f"_readStagedPrompt('{name}')"
            staged = staged.replace("${" + pointer + "}", ask_staged_prompts._template_encode(text))
            staged = staged.replace(pointer, _js_string_literal(text))
            continue
        pointer = _js_string_literal(
            f"Read REPO/{RECORD_DIR_ROOT}/{_RUN}/prompts/{name}.md in full and follow it as the rest of this brief.\n"
        )
        assert pointer[1:-1] in staged
        staged = _BB_DECL.sub(lambda m: m.group(0).replace(pointer[1:-1], ask_compose._body_template(text)), staged)
        staged = staged.replace("${" + pointer + "}", ask_staged_prompts._template_encode(text))
        staged = staged.replace(pointer[1:-1], _js_string_literal(text)[1:-1])
    assert "_readStagedPrompt" not in staged
    assert prompt_fragments.fold_literals(_unshare_precedence(staged)) == prompt_fragments.fold_literals(_unshare_precedence(inline))


def test_emit_writes_each_staged_body_beside_the_ask_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compact_floor,
) -> None:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [] };\n")
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    staged = {}
    compose = ask_compose.compose_ask_script

    def record_staging(**params):
        script = compose(**params)
        staged.update(params["staged_out"])
        return script

    monkeypatch.setattr(ask_compose, "compose_ask_script", record_staging)
    assert cli.main(["--ask", "add a thing", "--ask-source", "pm", "--repo-root", str(tmp_path)]) == 0
    (ask_md,) = tmp_path.rglob("ask.md")
    prompts = ask_md.parent / "prompts"
    written = {p.stem: p.read_bytes() for p in prompts.glob("*.md")}
    assert written and written == {name: text.encode("utf-8") for name, text in staged.items()}
    (script,) = (tmp_path / "scratch" / "warp").glob("*.workflow.mjs")
    script_text = script.read_text(encoding="utf-8")
    assert len(_DELIVERED_READER_DECL.findall(script_text)) == 1
    compact = {name: body for name, body in written.items() if name.startswith("p-")}
    assert all(_is_body_name(name, body) for name, body in compact.items())
    references = set(_DELIVERED_NAME.findall(script_text))
    assert references and references <= compact.keys()
    named = [n for n in written.keys() - compact.keys() if f"/prompts/{n}.md" in script_text or f"'{n}.'" in script_text]
    assert named, "no non-compact staged body is named by the script"
    (verify,) = (body for body in written.values() if b"You are the run's one closing agent" in body)
    assert b"\r" not in verify


def test_decode_is_memoised_and_still_refuses_an_unknown_escape() -> None:
    ask_staged_prompts._decode.cache_clear()
    assert ask_staged_prompts._decode("a\\nb") == "a\nb"
    assert ask_staged_prompts._decode("a\\nb") == "a\nb"
    assert ask_staged_prompts._decode.cache_info().hits == 1
    assert ask_staged_prompts._decode("a\\xb") is None
    assert ask_staged_prompts._decode("a\\xb") is None


def _pointer(name: str) -> str:
    return stage(name, "", {}, record_dir="rec")


def test_a_static_template_literal_is_staged_and_spliced_back_as_a_pointer() -> None:
    sink: dict[str, str] = {}
    out = stage_literal_runs("`" + _BIG + "`", "p", _stager(sink))
    assert sink == {"p": _BIG}
    assert out == "`${" + _pointer("p") + "}`"


def test_a_template_splits_at_its_substitutions_and_each_large_static_run_is_staged() -> None:
    small = "tiny "
    sink: dict[str, str] = {}
    js = "x = `" + _BIG + "${dyn}" + small + "${other}\n" + _BIG + "B`"
    out = stage_literal_runs(js, "p", _stager(sink))
    assert sink == {"p": _BIG, "p-2": _BIG + "B"}
    assert "${dyn}" + small + "${other}" in out and _BIG[:30] not in out


def test_template_escapes_are_decoded_and_the_staged_text_is_the_runtime_text() -> None:
    raw = ("a \\`tick\\` and \\${not} and back\\\\slash\\nnext line. " * 20)
    expected = "a `tick` and ${not} and back\\slash\nnext line. " * 20
    sink: dict[str, str] = {}
    stage_literal_runs("`" + raw + "`", "p", _stager(sink))
    assert sink == {"p": expected}


def test_a_substitution_holding_quotes_or_a_nested_template_does_not_end_the_run() -> None:
    sink: dict[str, str] = {}
    expr = "${f('}`' + `n${g({a: 1})}` + \"{\")}"
    js = "`" + _BIG + expr + "\n" + _BIG + "`"
    out = stage_literal_runs(js, "p", _stager(sink))
    assert sink == {"p": _BIG, "p-2": _BIG}
    assert expr in out


def test_a_template_run_with_an_undecoded_escape_stays_inline() -> None:
    sink: dict[str, str] = {}
    for bad in ("\\u00e9", "\\x41", "\\\n", "\\r"):
        js = "`" + "x" * MIN_STAGE_BYTES + bad + "`"
        assert stage_literal_runs(js, "p", _stager(sink)) == js
    assert sink == {}


def test_a_tagged_template_stays_inline_and_an_untagged_one_after_a_keyword_is_staged() -> None:
    for tag in ("String.raw", "tag", "f(1)", "a[0]"):
        sink: dict[str, str] = {}
        js = tag + "`" + _BIG + "`"
        assert stage_literal_runs(js, "p", _stager(sink)) == js
        assert sink == {}
    for pre in ("return ", "x = ", "f(", "typeof "):
        sink = {}
        stage_literal_runs(pre + "`" + _BIG + "`", "p", _stager(sink))
        assert sink == {"p": _BIG}


def test_a_template_run_below_the_floor_stays_inline() -> None:
    sink: dict[str, str] = {}
    js = "`" + "s" * (MIN_STAGE_BYTES - 1) + "${a}`"
    assert stage_literal_runs(js, "p", _stager(sink)) == js
    assert sink == {}


def test_an_unbalanced_code_fence_line_beside_a_substitution_stays_inline() -> None:
    fence = "\\`\\`\\`"
    sink: dict[str, str] = {}
    out = stage_literal_runs("`${a}" + fence + " close\n" + _BIG + "`", "p", _stager(sink))
    assert sink == {"p": _BIG}
    assert out == "`${a}" + fence + " close\n${" + _pointer("p") + "}`"
    sink = {}
    out = stage_literal_runs("`" + _BIG + "\nopen " + fence + "py${a}`", "p", _stager(sink))
    assert sink == {"p": _BIG + "\n"}
    assert out == "`${" + _pointer("p") + "}open " + fence + "py${a}`"


def test_the_default_floor_stages_every_static_body_of_200_bytes_or_more() -> None:
    assert MIN_STAGE_BYTES == 200
    sink: dict[str, str] = {}
    body = "x " * (MIN_STAGE_BYTES // 2)
    out = stage_literal_runs(_js_string_literal(body), "p", _stager(sink))
    assert sink == {"p": body} and out == _pointer("p")
    sink = {}
    short = _js_string_literal(("x " * MIN_STAGE_BYTES)[: MIN_STAGE_BYTES - 1])
    assert stage_literal_runs(short, "p", _stager(sink)) == short
    assert sink == {}


def test_a_long_line_ending_in_an_open_code_span_is_cut_at_a_sentence_not_the_line() -> None:
    head = "First sentence of the long line stays inline. " * 8
    line = head + "Then run `"
    text = _LINE * 20 + line
    sink: dict[str, str] = {}
    out = stage_literal_runs(_js_string_literal(text) + " + cmd + '`.'", "p", _stager(sink))
    assert sink["p"] == _LINE * 20
    assert out.endswith(_js_string_literal(line) + " + cmd + '`.'")


def test_a_long_line_opening_on_a_closing_code_span_is_cut_after_its_sentence() -> None:
    rest = "Later sentences of the operand's line stay inline. " * 8
    first = "tail` closes the span. " + rest + "\n"
    text = first + _LINE * 20
    sink: dict[str, str] = {}
    out = stage_literal_runs("cmd + " + _js_string_literal(text), "p", _stager(sink))
    assert sink["p"] == _LINE * 20
    assert out.startswith("cmd + " + _js_string_literal(first))


@pytest.mark.parametrize("source", ["pm", "relayed"])
def test_the_scout_prompt_names_the_ask_file_the_emit_wrote_for_its_source(source: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    script = _compose(staged_out={}, ask_source=source)
    sentence = script[script.index("recorded ask files"):][:200].replace("\\`", "`")
    wrote = "relayed-ask.md" if source == "relayed" else "ask.md"
    other = "ask.md" if source == "relayed" else "relayed-ask.md"
    assert f"(`state/warp/<run>/{wrote}`, `requirements.md`)" in sentence
    assert f"/{other}`" not in sentence and "pm-intent.md" not in sentence


def test_a_long_value_inside_an_object_literal_is_never_staged_but_prose_beside_it_is() -> None:
    sink: dict[str, str] = {}
    stager, _ = ask_staged_prompts.compact_staging(sink, "/r/state/warp/run")
    prose, path = "p " * 75, "scratch/warp/" + "y" * 100 + ".workflow.mjs"
    js = f"agent('{prose}' + JSON.stringify({{...P, script_path: P.s ?? '{path}'}}), {{label: 'l'}})"
    out = stage_literal_runs(js, "n", stager, floor=100)
    assert f"'{path}'" in out, "a params value reaches the agent as written, never as a pointer sentence"
    assert prose not in out and list(sink.values()) == [prose]
    block = f"if (x) {{ y = agent('{prose}'); }}"
    assert prose not in stage_literal_runs(block, "n", stager, floor=100), "prose inside a block is still staged"


def _resolve_pointers(js: str, sink: dict[str, str]) -> str:
    return re.sub(r"_readStagedPrompt\('(p-[0-9a-f]+)'\)", lambda m: _js_string_literal(sink[m.group(1)]), js)


def _residual(js: str) -> tuple[str, dict[str, str]]:
    sink: dict[str, str] = {}
    stager, _ = ask_staged_prompts.compact_staging(sink, "/r/state/warp/run")
    return ask_compose._stage_residual_runs(js, stager), sink


def test_a_residual_prose_run_below_the_ceiling_stages_to_a_pointer_resolving_to_its_exact_text() -> None:
    prose = "Read the ledger first. Then name every open row in the reply. " * 6
    js = f"const m = agent('{prose}' + id + ' done.');"
    out, sink = _residual(js)
    (staged,) = sink.values()
    assert staged and prose.startswith(staged) and prose not in out
    assert _resolve_pointers(out, sink).replace("' + '", "") == js.replace("' + '", "")


def test_the_residual_floor_is_50_bytes_of_staged_body() -> None:
    sentence = "One whole sentence ends here. "
    short, long = sentence, sentence * 2
    assert len(short.encode()) < 50 <= len(long.encode())
    assert _residual(f"x('{short}');")[1] == {}
    out, sink = _residual(f"x('{long}');")
    assert list(sink.values()) == [long] and long not in out


def test_a_residual_pointer_is_parenthesised_only_where_precedence_needs_it() -> None:
    prose = "Read the ledger first. Then name every open row in the reply. " * 6
    bare, _ = _residual(f"call('{prose}');")
    assert "call(_readStagedPrompt(" in bare, "a lone pointer operand needs no parentheses"
    trimmed, _ = _residual(f"call('{prose}'.trim());")
    assert "call((_readStagedPrompt(" in trimmed and trimmed.endswith(").trim());")
    tight, sink = _residual(f"call(x, '{prose}' + id + 'tail sentence one. tail two.' + y);")
    assert prose not in tight and sink
    lead_run = f"'{prose}' + 'tail sentence one. tail two.'"
    member, sink = _residual(f"call({lead_run}.length);")
    assert sink == {} and lead_run in member, "member access on a joined run applies to its last literal only"


def test_a_run_carrying_a_staged_prompt_pointer_stays_inline() -> None:
    pointer = "Read REPO/state/warp/run-1/prompts/verify.md in full and follow it as the rest of this brief.\n"
    js = f"const m = agent('{pointer.replace(chr(10), chr(92) + 'n')}' + id);"
    out, sink = _residual(js)
    assert out == js and sink == {}


def test_a_residual_run_before_the_manifest_marker_is_never_staged() -> None:
    prose = "Read the ledger first. Then name every open row in the reply. " * 6
    js = f"export const meta = {{ description: '{prose}' }};\n{ask_compose.ASK_MANIFEST_MARKER}x\nconst m = agent('{prose.upper()}' + id);"
    out, sink = _residual(js)
    assert f"description: '{prose}'" in out and len(sink) == 1


def test_a_lone_pointer_after_an_arrow_or_before_a_closing_brace_needs_no_parentheses() -> None:
    prose = "Read the ledger first. Then name every open row in the reply. " * 6
    arrow, _ = _residual(f"const f = (r) => '{prose}' + r.id;")
    assert "=> _readStagedPrompt(" in arrow
    lines = "Read the ledger first.\\nThen name every open row in the reply.\\n" * 6
    brace, _ = _residual(f"if (c) {{ s = x + '{lines}' }}")
    assert "+ _readStagedPrompt(" in brace and "(_readStagedPrompt(" not in brace
    mid, sink = _residual(f"if (c) {{ s = x + '{prose}' }}")
    assert sink == {} and prose in mid, "a pointer never follows an operand mid-line"


def _publish(prompts: Path, bodies: dict[str, str]) -> None:
    prompts.mkdir(parents=True, exist_ok=True)
    for name, text in bodies.items():
        (prompts / f"{name}.md").write_bytes(text.encode("utf-8"))
    ask_staged_prompts.write_manifest(prompts, ask_staged_prompts.manifest_of(bodies))


def test_verify_passes_when_an_engine_republish_lands_between_its_two_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prompts = tmp_path / "prompts"
    _publish(prompts, {"review-reverify": "old body"})
    (prompts / "review-reverify.md").write_bytes(b"new body")  # body rewritten, manifest not yet replaced

    def finish_publication() -> None:
        ask_staged_prompts.write_manifest(prompts, ask_staged_prompts.manifest_of({"review-reverify": "new body"}))

    def lock_contended(_prompts):
        raise LockTimeout("publisher holds the lock")

    monkeypatch.setattr(ask_staged_prompts, "_publish_lock", lock_contended)
    monkeypatch.setattr(ask_staged_prompts, "_settle", finish_publication)
    ask_staged_prompts.verify(tmp_path)


def test_verify_still_refuses_a_tampered_body_against_a_stable_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _publish(tmp_path / "prompts", {"verify": "body"})
    (tmp_path / "prompts" / "verify.md").write_bytes(b"tampered")
    monkeypatch.setattr(ask_staged_prompts, "_settle", lambda: None)
    with pytest.raises(ask_staged_prompts.StagedBodyRefused) as exc:
        ask_staged_prompts.verify(tmp_path)
    assert (exc.value.name, exc.value.kind) == ("verify", "changed")


def test_verify_still_refuses_a_missing_body_and_a_manifest_replaced_by_garbage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_staged_prompts, "_settle", lambda: None)
    _publish(tmp_path / "prompts", {"verify": "body"})
    (tmp_path / "prompts" / "verify.md").unlink()
    with pytest.raises(ask_staged_prompts.StagedBodyRefused) as exc:
        ask_staged_prompts.verify(tmp_path)
    assert (exc.value.name, exc.value.kind) == ("verify", "missing")
    (tmp_path / "prompts" / ask_staged_prompts.MANIFEST_FILE).write_bytes(b"{half")
    with pytest.raises(ask_staged_prompts.StagedBodyRefused) as exc:
        ask_staged_prompts.verify(tmp_path)
    assert exc.value.name == ask_staged_prompts.MANIFEST_FILE


def test_write_manifest_is_never_observed_half_written_and_leaves_no_temp_file(tmp_path: Path) -> None:
    import json
    import threading

    prompts = tmp_path / "prompts"
    _publish(prompts, {"a": "one"})
    big = {f"body-{n}": "f" * 64 for n in range(4000)}
    stop = threading.Event()
    bad: list[str] = []
    good_reads = [0]

    def reader() -> None:
        while not stop.is_set():
            try:
                parsed = json.loads((prompts / ask_staged_prompts.MANIFEST_FILE).read_bytes())
            except FileNotFoundError:
                bad.append("absent")
            except PermissionError:
                continue  # a Windows sharing violation while the swap runs; the file is never partial
            except ValueError:
                bad.append("partial")
            else:
                good_reads[0] += 1
                if len(parsed) not in (1, len(big)):
                    bad.append("mixed")

    t = threading.Thread(target=reader)
    t.start()
    try:
        for _ in range(20):
            ask_staged_prompts.write_manifest(prompts, big)
            ask_staged_prompts.write_manifest(prompts, {"a": ask_staged_prompts.body_sha256("one")})
    finally:
        stop.set()
        t.join()
    assert bad == []
    assert good_reads[0] > 0
    assert sorted(p.name for p in prompts.iterdir()) == ["a.md", ask_staged_prompts.MANIFEST_FILE]


def _phase_child(record: str, text: str) -> tuple[str, str]:
    from coordinator_core.ops.dispatch_emit.ask_phase_children import child_rel

    return child_rel(record, "stage-a", ask_staged_prompts.body_sha256(text)), text


def test_a_phase_child_is_written_under_phases_listed_in_the_manifest_and_verified(tmp_path: Path) -> None:
    key, text = _phase_child("state/warp/run-x", "export const child = 1;\n")
    manifest = ask_staged_prompts.publish_bodies(tmp_path / "prompts", {"p-1": "prompt body", key: text})
    name = f"phases/{Path(key).name}"
    assert (tmp_path / name).read_text(encoding="utf-8") == text
    assert not (tmp_path / "prompts" / f"{Path(key).name}.md").exists()
    assert manifest == {"p-1": ask_staged_prompts.body_sha256("prompt body"), name: ask_staged_prompts.body_sha256(text)}
    assert ask_staged_prompts.verify(tmp_path) is None
    ask_staged_prompts.publish_bodies(tmp_path / "prompts", {"p-2": "another"})
    assert name in ask_staged_prompts.publish_bodies(tmp_path / "prompts", {})


def test_verify_refuses_a_missing_or_altered_phase_child(tmp_path: Path) -> None:
    key, text = _phase_child("state/warp/run-x", "export const child = 2;\n")
    ask_staged_prompts.publish_bodies(tmp_path / "prompts", {key: text})
    path = tmp_path / "phases" / Path(key).name
    path.write_text("altered", encoding="utf-8")
    with pytest.raises(ask_staged_prompts.StagedBodyRefused) as changed:
        ask_staged_prompts.verify(tmp_path)
    assert (changed.value.name, changed.value.kind) == (f"phases/{path.name}", "changed")
    path.unlink()
    with pytest.raises(ask_staged_prompts.StagedBodyRefused) as missing:
        ask_staged_prompts.verify(tmp_path)
    assert missing.value.kind == "missing"


def test_a_phase_child_whose_text_does_not_hash_to_its_name_is_refused_unwritten(tmp_path: Path) -> None:
    key, _ = _phase_child("state/warp/run-x", "export const child = 3;\n")
    with pytest.raises(ValueError):
        ask_staged_prompts.publish_bodies(tmp_path / "prompts", {key: "other text"})
    assert not (tmp_path / "phases").exists()


def test_two_texts_under_one_name_are_both_published_and_read_back(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_staged_prompts as asp
    from coordinator_core.ops.dispatch_emit.ask_compose import _unique_stager

    bodies: dict[str, str] = {}
    staged = _unique_stager(bodies.__setitem__, bodies)
    for text in ("one", "two", "one"):
        staged("review-wave", text)
    assert bodies == {"review-wave": "one", "review-wave~2": "two"}
    assert asp.publish_bodies(tmp_path / "prompts", bodies) == asp._read_manifest(tmp_path / "prompts")
    with pytest.raises(asp.StagedBodyRefused):
        asp.validate_inventory({"~2": asp.body_sha256("x")})


def test_a_staged_name_takes_eight_digits_and_a_longer_one_only_on_a_collision() -> None:
    sink: dict[str, str] = {}
    staged, _decl = ask_staged_prompts.compact_staging(sink, "rec")
    body = "A body long enough to stage. " * 3
    pointer = staged("x", body)
    (name,) = sink
    assert re.fullmatch(r"p-[0-9a-f]{8}", name) and pointer == f"_readStagedPrompt('{name}')"
    assert staged("y", body) == pointer and len(sink) == 1
    other: dict[str, str] = {name: "different text"}
    staged2, _ = ask_staged_prompts.compact_staging(other, "rec")
    staged2("x", body)
    (longer,) = (n for n in other if n != name)
    assert re.fullmatch(r"p-[0-9a-f]{12}", longer) and longer.startswith(name)


def test_unquote_keys_bares_identifier_keys_and_leaves_the_rest() -> None:
    from coordinator_core.ops.dispatch_emit.script_minify import unquote_keys

    src = "const o={\"a\":1,'b_c':{\"$d\":2},\"x-y\":3,\"__proto__\":4,\"9\":5};const s='{\"k\":1}';const t=c?'k':'j';switch(v){case \"z\":break;}"
    out = unquote_keys(src, lambda line: False)
    assert out == (
        "const o={a:1,b_c:{$d:2},\"x-y\":3,\"__proto__\":4,\"9\":5};const s='{\"k\":1}';const t=c?'k':'j';switch(v){case \"z\":break;}"
    )
    assert unquote_keys(out, lambda line: False) == out
    assert unquote_keys(src, lambda line: True) == src


_RID = "ask-20261220T000000-abcdef"
_MARKER = f"// coordinator:ask-run-manifest v1 state/warp/{_RID}/manifest.json\n"


def test_share_literals_names_the_run_id_and_repeated_words_once() -> None:
    body = "".join(f"x{n}=f('state/warp/{_RID}/n{n}.md','string','string');\n" for n in range(6))
    src = f"export const meta={{}};\n{_MARKER}{body}const t=`a ${{q}} {_RID} b`;\nconst p='scratch/warp/{_RID}.workflow.mjs';\n"
    out = ask_staged_prompts.share_literals(src)
    assert out.startswith("export const meta={};\n" + "const _RUNID=") and _MARKER in out
    assert out.index("const _RUNID") < out.index(_MARKER) < out.index("x0=")
    assert f"'state/warp/'+_RUNID+'/n0.md'" in out
    assert "${_RUNID}" in out and f"'scratch/warp/{_RID}.workflow.mjs'" in out
    assert out.count(_RID) == 3  # the declaration, the marker line and the path another program reads whole
    assert ask_staged_prompts.share_literals(src.replace(_MARKER, "")) == src.replace(_MARKER, "")


def test_share_literals_keeps_keys_agent_types_and_parenthesises_before_a_member_read() -> None:
    body = "".join(f"x{n}=f({{agentType:'coordinator:staff-eng',model:'sonnet',k:'sonnet'}});y{n}='state/{_RID}/q'.length;\n" for n in range(10))
    out = ask_staged_prompts.share_literals(f"{_MARKER}{body}")
    assert out.count("agentType:'coordinator:staff-eng'") == 10 and out.count("model:'sonnet'") == 10
    assert "('state/'+_RUNID+'/q').length" in out


def test_deliver_script_is_idempotent_and_keeps_the_hook_spellings() -> None:
    body = "".join(f"await agent('p{n}',{{agentType:'coordinator:staff-eng'}});const _PF{n}={{\"type\":\"string\"}};\n" for n in range(6))
    src = f"export const meta={{}};\n{_MARKER}const _STAGED_INLINE = null;\n{body}"
    once = ask_staged_prompts.deliver_script(src)
    assert once.count("const _STAGED_INLINE = null;") == 1 and "function __agentTier(" in once
    assert "_PF0" not in once and "{type:" in once
    assert ask_staged_prompts.deliver_script(once) == once
