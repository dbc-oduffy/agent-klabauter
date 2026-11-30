"""An executor leg of a composed ask run is placed as the executor agent type by leg name, never as the test runner."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, script_minify, script_rename
from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root
from coordinator_core.win_portability import no_console_creationflags

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_ROOT = resolve_plugin_root()
_PLACE = ask_compose._placed_leg_js("// anchor", "ask-x-1", "/fixture/repo", "/fixture/repo/state/run/ask-x-1", "'Execute'")


def _node_run(body: str) -> list:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = (
        "const prompts = [];\n"
        "const agent = async (prompt, opts) => { prompts.push([prompt, opts]); return { placed: true, leg: 'executor', "
        "out: '/fixture/repo/state/run/ask-x-1/executor-C8.result.json', reply: 'DONE: C8' }; };\n"
        f"(async () => {{\n{_PLACE}\n{body}\n}})().catch((e) => {{ console.log(JSON.stringify({{ threw: String(e) }})); }});\n"
    )
    out = subprocess.run([node, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert out.returncode == 0, out.stderr
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def _placing_agent_type() -> str:
    row = "const r = { id: 'C8', brief_path: 'scratch/b.md', model: 'sonnet', writes: ['a.py'] };\n"
    out = _node_run(
        row + "await _placeLeg('executor', '', async () => 'LOCAL');\nconsole.log(JSON.stringify({ t: prompts[0][1].agentType }));"
    )
    return out[0]["t"]


def test_the_placed_executor_leg_is_dispatched_as_the_executor():
    assert emit._EXECUTOR_AGENT_TYPE == "coordinator:executor"
    assert _placing_agent_type() == "coordinator:executor"


def test_the_placed_executor_leg_is_never_handed_to_the_test_runner():
    assert _placing_agent_type() != emit._TEST_AGENT_TYPE


def test_a_non_executor_leg_still_places_through_the_test_runner():
    row = "const r = { id: 'C8', brief_path: 'scratch/b.md', model: 'sonnet', writes: [] };\n"
    out = _node_run(
        row + "await _placeLeg('review', '', async () => 'LOCAL');\nconsole.log(JSON.stringify({ t: prompts[0][1].agentType }));"
    )
    assert out[0]["t"] == emit._TEST_AGENT_TYPE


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
            repo_root=str(_REPO_ROOT), prompt="probe ask", sizing_rel=None, run_id="ask-probe-000000", session_id="probe"
        )
    finally:
        mp.undo()


def test_the_composed_executor_row_arm_dispatches_its_local_leg_as_the_row_agent_type(script):
    arm = script[script.index("_placeLeg('executor', '', () => agent(_rowPrompt(r),"):]
    opts = arm[: arm.index("stallMs:")]
    assert "agentType: r.agent_type," in opts
    assert emit._TEST_AGENT_TYPE not in opts


def test_the_composed_placer_selects_the_executor_type_for_the_executor_leg(script):
    placer = script[script.index("const _placeLeg ="):]
    placer = placer[: placer.index("return localCall();")]
    assert f"agentType: (leg === 'executor' ? {ask_compose._lit(emit._EXECUTOR_AGENT_TYPE)} : " in placer
