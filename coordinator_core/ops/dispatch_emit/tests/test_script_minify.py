"""minify_code drops only the code-mode spaces no token needs, and leaves every literal and newline byte-exact."""

from __future__ import annotations

import time

import pytest

from coordinator_core.ops.dispatch_emit import prompt_fragments, script_minify, script_rename
from coordinator_core.ops.dispatch_emit.script_minify import minify_code
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_m_plus_production_shapes_under_cap import staged_m_plus


def _min(src: str) -> str:
    return minify_code(src, lambda line: False)


@pytest.mark.parametrize(
    ("src", "want"),
    [
        ("const a = b + c;", "const a=b+c;"),
        ("if (x) { return y; }", "if(x){return y;}"),
        ("  a = 1;  \n\tb = 2;", "a=1;\nb=2;"),
    ],
)
def test_spaces_beside_non_identifier_characters_go(src, want):
    assert _min(src) == want


@pytest.mark.parametrize("src", ["return x", "typeof y", "a in b", "x instanceof Y"])
def test_a_space_between_two_identifier_characters_stays(src):
    assert _min(src) == src


def test_string_bytes_are_preserved():
    src = "x = 'a  b' + \"c  d\" + 'it\\'s  ok';"
    assert _min(src) == "x='a  b'+\"c  d\"+'it\\'s  ok';"


def test_template_static_text_is_preserved_and_expressions_are_minified():
    assert _min("s = `a  b ${ x + y } c  d`;") == "s=`a  b ${x+y} c  d`;"


def test_nested_templates_descend_through_every_level():
    assert _min("s = `${ a + `n ${ q + 1 } m` }`;") == "s=`${a+`n ${q+1} m`}`;"


def test_a_brace_or_string_inside_a_template_expression_does_not_end_it():
    assert _min("s = `${ { a: 1 }.a + '}' + 2 } z  z`;") == "s=`${{a:1}.a+'}'+2} z  z`;"


def test_a_long_template_expression_is_found_past_the_first_probe_window():
    expr = " + ".join(["q"] * 400)
    assert _min("s = `${ " + expr + " } t  t`;") == "s=`${" + "+".join(["q"] * 400) + "} t  t`;"


def test_regex_literal_bytes_are_preserved():
    assert _min("r = /a  b[ ]c/g.test(s);") == "r=/a  b[ ]c/g.test(s);"


def test_a_regex_followed_by_a_word_keeps_its_space():
    assert _min("ok = /x y/ in o;") == "ok=/x y/ in o;"


def test_division_is_not_a_regex():
    assert _min("d = a / b / c;") == "d=a/b/c;"


def test_comments_are_preserved():
    src = "x = 1; // keep  this \n/* and  this */ y = 2;"
    assert _min(src) == "x=1;// keep  this \n/* and  this */y=2;"


def test_newlines_are_preserved_so_asi_is_unchanged():
    src = "a = b\n  ++c\n  d = e\n  (f)"
    assert _min(src) == "a=b\n++c\nd=e\n(f)"


@pytest.mark.parametrize(
    ("src", "want"),
    [
        ("x = a + +b;", "x=a+ +b;"),
        ("x = a - -b;", "x=a- -b;"),
        ("x = a + ++b;", "x=a+ ++b;"),
        ("x = a++ + b;", "x=a++ +b;"),
        ("x = a-- - b;", "x=a-- -b;"),
        ("x = a / /r/;", "x=a/ /r/;"),
        ("x = a / *b;", "x=a/ *b;"),
        ("x = a < !b;", "x=a< !b;"),
        ("x = 1 .toString();", "x=1 .toString();"),
        ("x = a ? .5 : 1;", "x=a? .5:1;"),
    ],
)
def test_a_space_that_joining_would_turn_into_another_token_stays(src, want):
    assert _min(src) == want


def test_the_pass_is_idempotent():
    src = "if (a) { x = `t ${ b + +c } u`; y = /r s/ in z; } // done  \nw = a / b;"
    once = _min(src)
    assert _min(once) == once


def test_protected_lines_are_returned_verbatim():
    src = "  a = 1;\n  b = 2;\n  c = 3;"
    out = minify_code(src, lambda line: "b =" in line)
    assert out == "a=1;\n  b = 2;\nc=3;"


def test_a_protected_line_beside_a_regex_gap_is_not_rewritten():
    src = "k = 1;\n  keep = a + b;\nr = /x y/ in z;"
    out = minify_code(src, lambda line: "keep" in line)
    assert "  keep = a + b;" in out
    assert out.endswith("r=/x y/ in z;")


def test_an_empty_script_is_returned_empty():
    assert minify_code("", lambda line: False) == ""


@pytest.fixture
def _production_inputs(monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    monkeypatch.setattr(ask_compose, "_STAGE_MEMO", {})
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, protected: script)


def test_a_composed_m_plus_script_keeps_its_literals_and_shrinks_cheaply(tmp_path, _production_inputs):
    script, _ = staged_m_plus(tmp_path)

    def literals(s: str) -> list[str]:
        return [s[a:b] for a, b in prompt_fragments._scan_literals(s)]

    start = time.process_time()
    out = minify_code(script, lambda line: False)
    spent = time.process_time() - start

    assert literals(out) == literals(script)
    assert out.count("\n") == script.count("\n")
    assert len(out.encode("utf-8")) < len(script.encode("utf-8")) - 20000
    assert minify_code(out, lambda line: False) == out
    assert spent < 0.1, f"minify_code took {spent:.3f}s process time on a composed script"
