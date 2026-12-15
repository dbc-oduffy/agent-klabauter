"""The refire-from-sizing chain-emit prompt carries the whole `dispatch.emit` command after staging.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_chain_emit_failed_ends_halted.py -q
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest


@pytest.mark.parametrize("variant", [{}, {"research": True}, {"stop_after": "plan"}])
def test_every_sizing_chain_emit_variant_keeps_the_full_command_after_staging(variant):
    """The refire-from-sizing relays (research, stop_after) build their prompt through the same staged call."""
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import stage

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    sink: dict[str, str] = {}
    token = ask_compose._ACTIVE_STAGER.set(lambda name, text: stage(name, text, sink, record_dir="rec"))
    try:
        call = ask_compose._chain_emit_agent_call(
            sizing_js="_sizingRel", head="A large static head sentence. " * 60, anchor="anchor", run_id="run-1", **variant,
        )
    finally:
        ask_compose._ACTIVE_STAGER.reset(token)
    code = (
        "const _sizingRel = 'plans/x.md', _SESSION_ID = 's', REPO_ROOT = '/r', _runId = 'r1', _crossRepoApproved = false;\n"
        "const agent = async (prompt) => { console.log(JSON.stringify(prompt)); return {}; };\n"
        f"(async () => {{ await {call}; }})();\n"
    )
    out = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    prompt = json.loads(out.stdout)
    assert f"{ask_compose._INVOKE} dispatch.emit '" in prompt
