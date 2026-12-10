"""The idiom aliaser must not rewrite `Array.isArray(a)?a:[]` where a binary operator binds it to its left operand."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose

_REPLAN = (
    "function f(_sc){return{kind:'replan',needs_paths:_sc&&Array.isArray(_sc.needs_paths)?_sc.needs_paths:[]};}\n"
    "const r=[];for(const s of [null,undefined,{needs_paths:['a']},{}])r.push(f(s).needs_paths);\n"
    "console.log(JSON.stringify(r));\n"
)


def _script(body: str) -> str:
    return "const x=1;\n" + ask_compose.ASK_MANIFEST_MARKER + "\n" + body


def test_conditional_bound_to_a_left_operand_is_not_aliased():
    for lead in ("_sc&&", "_sc||", "n+", "n??", "n===", "n!==", "n<", "n>", "!", "n in ", "n instanceof ", "typeof ", "await "):
        src = _script(f"const a={lead}Array.isArray(q)?q:[];\n")
        assert "_ZL(" not in ask_compose._alias_code_idioms(src), lead


def test_conditional_at_expression_start_is_still_aliased():
    for lead in ("const a=", "return ", "(", "x?", "(x)=>", "y,", "z:"):
        src = _script(f"{lead}Array.isArray(q)?q:[];\n")
        assert "_ZL(q)" in ask_compose._alias_code_idioms(src), lead


def test_conditional_followed_by_a_binary_operator_is_not_aliased():
    for tail in ("+y", "||y", "&&y", "??y", "*2", "===y", "?1:2"):
        src = _script(f"const a=Array.isArray(q)?q:[]{tail};\n")
        assert "_ZL(" not in ask_compose._alias_code_idioms(src), tail


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_replan_return_with_null_sc_runs_under_node():
    out = ask_compose._alias_code_idioms(_script(_REPLAN))
    run = subprocess.run(
        ["node", "-"], input=out, capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == [[], [], ["a"], []]
