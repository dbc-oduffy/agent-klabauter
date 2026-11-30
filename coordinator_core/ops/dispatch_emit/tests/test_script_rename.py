"""`shorten_identifiers` renames only plain-reference underscore identifiers the script declares."""

from __future__ import annotations

import re
import shutil
import subprocess
import time

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, prompt_fragments, script_minify, script_rename
from coordinator_core.ops.dispatch_emit.script_rename import shorten_identifiers
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _write_sizing
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT, _padded_plan_blitz_text

_NONE = frozenset()


def _short(script: str, reserved: frozenset[str] = _NONE) -> str:
    return shorten_identifiers(script, reserved)


def test_a_declared_name_is_renamed_everywhere_to_a_shorter_one():
    src = "const _longName = 1;\nfunction f() { return _longName + _longName; }\n"
    out = _short(src)
    assert "_longName" not in out
    new = re.search(r"const (\S+) =", out).group(1)
    assert len(new) < len("_longName")
    assert out == f"const {new} = 1;\nfunction f() {{ return {new} + {new}; }}\n"


def test_an_undeclared_name_is_left_alone():
    src = "function f() { return _outerGlobal + _outerGlobal; }\n"
    assert _short(src) == src


def test_a_name_not_starting_with_underscore_is_left_alone():
    src = "const longName = 1; f(longName, longName);\n"
    assert _short(src) == src


def test_function_let_var_and_class_declarations_count_as_declared():
    for kw in ("function _longName() {}", "let _longName = 1;", "var _longName = 1;", "class _longName {}"):
        out = _short(f"{kw}\nuse(_longName);\n")
        assert "_longName" not in out, kw


def test_a_property_access_blocks_the_name_even_with_optional_chaining():
    for use in ("o._longName", "o?._longName"):
        src = f"const _longName = 1;\nf({use}, _longName);\n"
        assert _short(src) == src, use


def test_spread_of_the_name_is_a_reference_but_a_dotted_name_is_a_property():
    out = _short("const _longName = [1];\nf([..._longName], _longName);\n")
    assert "_longName" not in out
    src = "const _longName = [1];\nf(o._longName, _longName);\n"
    assert _short(src) == src


def test_object_key_and_shorthand_and_destructured_property_block_the_name():
    for use in ("({ _longName: 1 })", "({ a: 1, _longName: 1 })", "({ _longName })", "({ a, _longName, b })",
                "({ a, _longName })"):
        src = f"const _longName = 1;\nf({use}, _longName);\n"
        assert _short(src) == src, use


def test_destructuring_with_a_default_blocks_the_name():
    src = "const _longName = 1;\nconst { _longName = 2 } = o;\nf(_longName);\n"
    assert _short(src) == src
    src = "const _longName = 1;\nfunction g({ a, _longName = 2 }) { return a; }\n"
    assert _short(src) == src


def test_a_method_definition_blocks_the_name_but_a_call_does_not():
    src = "const _longName = 1;\nconst o = { _longName(a) { return a; } };\n"
    assert _short(src) == src
    out = _short("function _longName(a) { return a; }\nif (x) { _longName(1); }\nwhile (_longName(2)) { y(); }\n")
    assert "_longName" not in out


def test_a_ternary_value_is_renamed_but_a_label_is_not():
    out = _short("const _longName = 1;\nconst r = c ? _longName : 2;\n")
    assert "_longName" not in out
    src = "const _longName = 1;\n_longName: for (;;) { break _longName; }\n"
    assert _short(src) == src


def test_template_interpolation_is_code_and_renamed_but_static_text_blocks():
    out = _short("const _longName = 1;\nconst s = `a ${_longName} b ${f(_longName)}`;\n")
    assert "_longName" not in out
    assert out.count("`a ${") == 1
    src = "const _longName = 1;\nconst s = `use _longName here ${_longName}`;\n"
    assert _short(src) == src


def test_a_string_template_regex_or_comment_mentioning_the_name_blocks_it():
    for mention in ('"_longName"', "'_longName'", "`_longName`", "/_longName/.test(s)", "/* _longName */ 0", "0 // _longName"):
        src = f"const _longName = 1;\nf({mention}, _longName);\n"
        assert _short(src) == src, mention


def test_a_string_inside_an_interpolation_is_not_code():
    src = "const _longName = 1;\nconst s = `${f('_longName')} ${_longName}`;\n"
    assert _short(src) == src


def test_nested_template_interpolation_is_renamed():
    out = _short("const _longName = 1;\nconst s = `a ${`b ${_longName}`} c`;\n")
    assert "_longName" not in out and out.count("`") == 4


def test_strings_and_comments_survive_byte_for_byte_when_other_names_are_renamed():
    src = 'const _longName = 1; const t = "x _other y"; // _note\nf(_longName, t);\n'
    out = _short(src)
    assert '"x _other y"' in out and "// _note" in out and "_longName" not in out


def test_typeof_reference_is_renamed():
    out = _short("let _longName;\nif (typeof _longName === 'undefined') { g(); _longName = 1; }\n")
    assert "_longName" not in out and "typeof" in out


def test_shadowing_is_renamed_consistently():
    src = "const _longName = 1;\nfunction f(_longName) { return _longName; }\nf(_longName);\n"
    out = _short(src)
    assert "_longName" not in out
    assert len(set(re.findall(r"_\w+", out))) == 1


def test_a_reserved_name_is_left_alone():
    src = "const _longName = 1; f(_longName);\n"
    assert _short(src, frozenset({"_longName"})) == src


def test_the_new_name_collides_with_no_existing_identifier_or_word():
    src = "const _longName = 1; const _a = 2; const _b = 3; f(_longName, _a, _b, '_c');\n"
    out = _short(src)
    new = re.search(r"const (\S+) = 1", out).group(1)
    assert new not in {"_a", "_b", "_c"}
    assert out.count(new) == 2


def test_the_mapping_is_injective_and_the_pass_is_deterministic():
    src = "const _alphaName = 1; const _betaName = 2; const _gammaName = 3;\nf(_alphaName, _betaName, _gammaName, _alphaName);\n"
    first = _short(src)
    assert _short(src) == first
    names = re.findall(r"const (\S+) =", first)
    assert len(set(names)) == 3 and all(len(n) < 9 for n in names)


def test_the_most_bytes_saved_gets_the_shortest_name():
    src = "const _rareLongName = 1; const _hotName = 2;\n" + "f(_hotName);" * 5 + "f(_rareLongName);\n"
    out = _short(src)
    hot = re.search(r"const \S+ = 1; const (\S+) = 2", out).group(1)
    rare = re.search(r"const (\S+) = 1; const", out).group(1)
    assert len(hot) <= len(rare)


def test_the_pass_is_idempotent():
    src = "const _longName = 1; f(_longName);\n"
    once = _short(src)
    assert _short(once) == once


def test_a_script_without_underscores_is_returned_unchanged():
    assert _short("const a = 1;\n") == "const a = 1;\n"


@pytest.fixture
def _composed(tmp_path, monkeypatch):
    assert _PLUGIN_ROOT
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(script_rename, "shorten_identifiers", lambda script, reserved: script)
    monkeypatch.setattr(script_minify, "minify_code", lambda script, protected: script)
    _write_sizing(tmp_path)
    return ask_compose.compose_ask_script(
        repo_root=str(tmp_path), prompt=None, sizing_rel=_SIZING_REL, run_id="run-1", session_id=None,
        script_path="scratch/warp/x.mjs", plan_blitz_text=_padded_plan_blitz_text(), staged_out={},
        launcher_child=True, chain_hop=True, in_run_commit=True,
    )


def _literals(script: str) -> list[str]:
    return [script[s:e] for s, e in prompt_fragments._scan_literals(script)]


def test_on_a_composed_m_plus_script_the_literals_are_equal_and_the_script_shrinks(_composed):
    out = shorten_identifiers(_composed, frozenset())
    assert _literals(out) == _literals(_composed)
    assert len(out.encode()) < len(_composed.encode()) - 20000


def test_on_a_composed_m_plus_script_the_pass_costs_under_100ms_process_time(_composed):
    start = time.process_time()
    shorten_identifiers(_composed, frozenset())
    assert time.process_time() - start < 0.1


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
def test_the_renamed_composed_script_still_parses(_composed, tmp_path):
    out = shorten_identifiers(_composed, frozenset())
    path = tmp_path / "renamed.mjs"
    path.write_text("async function wrapped(){\n" + out.replace("export ", "") + "\n}\n")
    done = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert done.returncode == 0, done.stderr[:400]
