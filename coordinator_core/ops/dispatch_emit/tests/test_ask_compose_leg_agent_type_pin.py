"""An executor leg of a composed ask run is placed as the executor agent type by leg name, never as the test runner."""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, script_minify, script_rename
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
        "const prompts = [];\n"
        "const agent = async (prompt, opts) => { prompts.push([prompt, opts]); return { placed: true, leg: 'executor', "
        "out: '/fixture/repo/state/run/ask-x-1/executor-C8.result.json', reply: 'DONE: C8' }; };\n"
        f"(async () => {{\n{_PLACE}\n{body}\n}})().catch((e) => {{ console.log(JSON.stringify({{ threw: String(e) }})); }});\n"
    )
    out = subprocess.run([node, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert out.returncode == 0, out.stderr
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def _placed(leg: str, writes: str) -> dict:
    row = f"const r = {{ id: 'C8', brief_path: 'scratch/b.md', model: 'sonnet', writes: {writes} }};\n"
    out = _node_run(
        row + f"const got = await _placeLeg('{leg}', '', async (p) => agent(p + 'BRIEF', {{ agentType: 'row-type' }}));\n"
        "console.log(JSON.stringify({ t: prompts[0][1].agentType, p: prompts[0][0], got }));"
    )
    return out[0]


def test_the_placer_keeps_the_callers_agent_type():
    assert _placed("executor", "['a.py']")["t"] == "row-type"


def test_the_placer_never_substitutes_the_test_runner():
    assert _placed("executor", "['a.py']")["t"] != emit._TEST_AGENT_TYPE
    assert _placed("review", "[]")["t"] != emit._TEST_AGENT_TYPE


def _argv_of(prefix: str) -> list[str]:
    token = re.search(r"--argv ([A-Za-z0-9_-]+)", prefix).group(1)
    return json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8"))


def test_the_executor_prefix_names_its_leg_out_and_writes():
    p = _placed("executor", "['a.py']")["p"]
    argv = _argv_of(p)
    assert argv[:2] == ["--leg", "executor"]
    assert "/fixture/repo/state/run/ask-x-1/executor-C8.result.json" in p
    assert argv[argv.index("--writes") + 1 :] == ["a.py"]
    assert p.endswith("BRIEF")


def test_a_non_executor_leg_carries_no_writes():
    argv = _argv_of(_placed("review", "[]")["p"])
    assert argv[:2] == ["--leg", "review"]
    assert "--writes" not in argv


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
    arm = script[script.index(ask_compose._XS_EXECUTOR_SITE):]
    assert "_rowPrompt(r)" in arm[: arm.index("stallMs:")]
    opts = arm[: arm.index("stallMs:")]
    assert "agentType: r.agent_type," in opts
    assert emit._TEST_AGENT_TYPE not in opts


def test_the_composed_placer_dispatches_no_agent_of_its_own(script):
    placer = script[script.index("const _placeLeg ="):]
    placer = placer[: placer.index("};")]
    assert "agentType" not in placer
    assert "agent(" not in placer
