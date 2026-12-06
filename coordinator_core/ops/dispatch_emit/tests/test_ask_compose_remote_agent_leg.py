"""The ask script places an executor row and a falsifier reviewer row through `agent_leg_remote` inside the row's own agent: no placement leg of its own."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, script_minify, script_rename
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root
from coordinator_core.win_portability import no_console_creationflags

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_ROOT = resolve_plugin_root()
_PLACE = ask_compose._placed_leg_js("ask-x-1", "/fixture/repo", "/fixture/repo/state/run/ask-x-1")


def _node_run(body: str) -> list:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = (
        "let agentCalls = 0;\n"
        "const agent = async () => { agentCalls++; return null; };\n"
        f"(async () => {{\n{_PLACE}\n{body}\n}})().catch((e) => {{ console.log(JSON.stringify({{ threw: String(e) }})); }});\n"
    )
    out = subprocess.run([node, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert out.returncode == 0, out.stderr
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


_ROW = "const r = { id: 'C5', brief_path: 'scratch/b.md', model: 'sonnet', writes: ['a.py', 'b dir/c.py'] };\n"
_PREFIX_OF = "const prefixOf = async (leg, extra) => { let got = null; await _placeLeg(leg, extra, (p) => { got = p; return 'LOCAL'; }); return got; };\n"


def test_the_placer_hands_the_row_agent_a_prefix_and_spawns_no_agent_of_its_own():
    out = _node_run(
        _ROW + "let seen = null;\n"
        "const res = await _placeLeg('executor', '', (p) => { seen = p; return 'LOCAL'; });\n"
        "console.log(JSON.stringify({ res, n: agentCalls, prefix: seen }));"
    )[0]
    assert out["res"] == "LOCAL" and out["n"] == 0
    cmd = out["prefix"]
    assert "python -m coordinator_core.ops.agent_leg_remote --leg executor --run-id ask-x-1" in cmd
    assert '--out "/fixture/repo/state/run/ask-x-1/executor-C5.result.json"' in cmd
    assert '--prompt-file "scratch/b.md" --model "sonnet" --writes "a.py" "b dir/c.py"' in cmd


def test_the_prefix_returns_a_matching_placed_reply_and_otherwise_does_the_brief():
    out = _node_run(_ROW + _PREFIX_OF + "console.log(JSON.stringify({ p: await prefixOf('executor', '') }));")[0]["p"]
    assert "`placed: true`" in out and "`leg` equal to `executor`" in out
    assert "`out` equal to `/fixture/repo/state/run/ask-x-1/executor-C5.result.json`" in out
    assert "your whole result is that `reply`, returned unchanged" in out
    assert "disregard the command and do the brief below as written" in out
    assert out.endswith("\n\n----\n\n")


def test_a_review_leg_names_its_schema_and_takes_no_writes():
    out = _node_run(_ROW + _PREFIX_OF + "console.log(JSON.stringify({ p: await prefixOf('review', ' --schema-name falsifier_integrity_result') }));")[0]["p"]
    assert "--leg review" in out and "--writes" not in out
    assert out.count("--schema-name falsifier_integrity_result") == 1


def test_a_local_call_failure_propagates_unchanged():
    out = _node_run(_ROW + "await _placeLeg('executor', '', () => { throw new Error('usage limit reached'); });")
    assert out[0]["threw"].endswith("usage limit reached")


@pytest.fixture(scope="module")
def script() -> str:
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    mp = pytest.MonkeyPatch()
    mp.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    mp.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    # The oracle reads the script by its source spelling.
    mp.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    mp.setattr(script_minify, "minify_code", lambda script, _protected: script)
    try:
        return ask_compose.compose_ask_script(
            repo_root=str(_REPO_ROOT), prompt="probe ask", sizing_rel=None, run_id="ask-probe-000000", session_id="probe",
            **REVIEW_KW,
        )
    finally:
        mp.undo()


def test_the_composed_ask_defines_the_placer_inside_the_launcher_and_wraps_both_legs(script):
    assert script.count("const _placeLeg = async (leg, extra, localCall) =>") == 1
    assert script.index("const _launchRow =") < script.index("const _placeLeg =")
    assert "_placeLeg('executor', '', (_p) => agent(_p + _rowPrompt(r)," in script
    assert "_placeLeg('review', ' --schema-name falsifier_integrity_result', (_p) => agent(_p + " in script
    assert "agent_leg_remote --leg " in script


def test_the_composed_ask_has_no_placement_leg_and_the_executor_label_stays_work(script):
    assert "label: 'place-'" not in script and "_PLACED_SCHEMA" not in script
    assert "label: " + ask_compose._lit(ask_compose.build_work_label("")) + " + r.id" in script


def test_only_the_default_row_arm_is_placed(script):
    assert "r.group ? _groupRun(r) : _placeLeg('executor'" in script
    assert script.count("_placeLeg('executor'") == 1
    assert script.count("_placeLeg('review'") == 1
