"""Delivered ask scripts: a shared word never fuses with a neighbouring identifier (addon refire 274b6b: `return_W13`)."""

from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import acceptance_gate, ask_compose, ask_staged_prompts, script_minify
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

NODE = shutil.which("node")
_RID = "ask-20261222T000000-abcdef"
_MARKER = f"// coordinator:ask-run-manifest v1 state/warp/{_RID}/manifest.json\n"
_FUSED = re.compile(r"(?<![\w$])(?:return|typeof|in|case|void)_W\d")


def _parses(js: str) -> None:
    """``js`` compiles as the Workflow runtime runs it: an async function body (a top-level `return` is legal there)."""
    probe = "new (Object.getPrototypeOf(async function () {}).constructor)(require('fs').readFileSync(0, 'utf8'));"
    proc = subprocess.run(
        [NODE, "-e", probe], input=js.replace("export const ", "const "), capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr


def _minified_helpers(n: int) -> str:
    """`n` copies of an already-minified helper whose shared word sits right after `return` and before `in`."""
    return "".join(
        f"const f{k}=(r)=>{{if(!r||typeof r!=='object')return'test';return'test'in r?'test':null}};\n" for k in range(n)
    )


def test_a_shared_word_after_a_minified_return_keeps_a_space() -> None:
    out = ask_staged_prompts.share_literals(f"export const meta={{}};\n{_MARKER}{_minified_helpers(12)}")
    name = re.search(r"const (_W\d+)='test';", out).group(1)
    assert f"return {name};" in out and f"return {name} in r" in out
    assert not _FUSED.search(out)
    declared = set(re.findall(r"const (_W\d+)=", out))
    assert set(re.findall(r"(?<![\w$])_W\d+(?![\w$])", out)) <= declared



@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_delivered_script_with_minified_helpers_parses_and_runs_its_shared_word() -> None:
    src = f"export const meta={{}};\n{_MARKER}{_minified_helpers(12)}export const got=[f0(null),f0({{}}),f0({{test:1}})];\n"
    delivered = ask_staged_prompts.compact_delivered(src)
    assert not _FUSED.search(delivered)
    _parses(delivered)
    proc = subprocess.run(
        [NODE, "--input-type=module", "-e", delivered + "\nconsole.log(JSON.stringify(got));"],
        capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == '["test",null,"test"]'


def _compose() -> str:
    return ask_compose.compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id=_RID, session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", staged_out={}, **REVIEW_KW,
    )


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_a_delivered_composed_ask_parses_with_no_fused_word() -> None:
    delivered = ask_staged_prompts.deliver_script(_compose())
    assert not _FUSED.search(delivered)
    _parses(delivered)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_minified_accept_stage_helper_delivers_a_declared_runnable_shared_word() -> None:
    """The 274b6b shape: `_acceptStage` minified ahead of delivery (`)return'test'`), its `'test'` shared, then renamed."""
    helpers = script_minify.minify_code(acceptance_gate.DEMOTE_RED_JS, lambda line: False)
    assert "return'test'" in helpers
    src = (
        f"export const meta={{}};\n{_MARKER}{helpers}\n" + "".join(f"const t{k}='test';\n" for k in range(60))
        + "export const probe=[_acceptStage(null),_acceptStage({exit:1}),_acceptStage({exit:2,tail:''})];\n"
    )
    shared = ask_staged_prompts.share_literals(src)
    assert set(re.findall(r"(?<![\w$])_W\d+(?![\w$])", shared)) <= set(re.findall(r"const (_W\d+)=", shared))
    delivered = ask_staged_prompts.compact_delivered(src)
    assert not _FUSED.search(delivered)
    proc = subprocess.run(
        [NODE, "--input-type=module", "-e", delivered + "\nconsole.log(JSON.stringify(probe));"],
        capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == '["test","test","test"]'
