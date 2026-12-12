"""A refused or failed chain-emit relay ends the run halted, and the relay prompt carries the whole command.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_chain_emit_failed_ends_halted.py -q
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit.fan_launcher import _EMIT_OP, _invoke_command
from coordinator_core.ops.dispatch_emit.nested_run_contract import CHAIN_HANDOFF_KEY

_ASK = "ask-20261114T224630-71ed10"
_ASK_PATH = f"/r/scratch/warp/{_ASK}.workflow.mjs"
_MINTED = "warp-2026-11-14-sizing-f1a54d-20261114T230000-abcdef"
_REFUSAL = "denied by guard: coordinator-invoke is not an op"


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    return node


def _drive(handoff: dict, agent_reply: dict | None, first: dict | None = None) -> dict:
    """Run the composed chain hop in node; returns {result, started, prompts} (the relay prompts the hop sent)."""
    values = des._chain_follow_values()
    values["__RUN_SCRIPT_SUFFIX__"] = json.dumps(".workflow.mjs")
    chain_js = re.sub("|".join(values), lambda m: values[m.group(0)], des._EMIT_RELAY_JS + des._CHAIN_FOLLOW_JS)
    first = first or {"ok": True, "result": {CHAIN_HANDOFF_KEY: handoff}}
    code = (
        "const RUN_SCRIPT_SUFFIX = '.workflow.mjs';\n"
        f"const ASK_RUN_ID = {json.dumps(_ASK)};\n"
        f"const ASK_SCRIPT_PATH = {json.dumps(_ASK_PATH)};\n"
        f"const first = {json.dumps(first)};\n"
        "const started = [];\n"
        "const prompts = [];\n"
        "const _normPath = (p) => p;\n"
        "const _startLoop = async (p) => { started.push(p); return { ok: true, result: { done: true } }; };\n"
        f"const REPLY = {json.dumps(agent_reply)};\n"
        "const agent = async (prompt) => {\n"
        "  prompts.push(prompt);\n"
        "  const sha = /\"params_sha256\":\"([0-9a-f]{64})\"/.exec(prompt);\n"
        "  return REPLY && REPLY.path && !REPLY.error && sha ? { ...REPLY, relay_argv: { verdict: 'MATCH', params_sha256: sha[1] } } : REPLY;\n"
        "};\n"
        "(async () => {\n" + chain_js + "\n})().then((result) => console.log(JSON.stringify({ result, started, prompts })));\n"
    )
    out = subprocess.run([_node(), "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def _refused(error: str = _REFUSAL) -> dict:
    return {"path": "", "run_id": "", "fire_args": {}, "error": error}




















def _deferred(reply: dict | None) -> dict:
    """Run the deferred emit's own failure returns in node: the emit relay answers `reply`, receipt_verdict included."""
    block = des._EMIT_RELAY_JS + des._RECEIPT_PATH_JS
    head, tail = des._DEFERRED_JS.split("const EMIT_PROMPT", 1)
    body = "const EMIT_PROMPT" + tail.split("__START__", 1)[0]
    values = {
        "__AUTHORITY__": json.dumps("AUTH"), "__INVOKE__": json.dumps(_invoke_command()), "__EMIT_OP__": json.dumps(_EMIT_OP),
    }
    script = re.sub("|".join(values), lambda m: values[m.group(0)], block + "const PARAMS_FILE = '/r/p.json';\n" + body)
    if reply and reply.get("path") and not reply.get("error"):
        reply = {**reply, "relay_argv": {"verdict": "MATCH", "params_file": "/r/p.json"}}
    code = (
        "const REPO_ROOT = '/r';\n"
        f"const EMIT_REPLY = {json.dumps(reply)};\n"
        "const agent = async () => EMIT_REPLY;\n"
        "(async () => {\n" + script + "\nreturn { reached: true };\n})().then((result) => console.log(JSON.stringify(result)));\n"
    )
    out = subprocess.run([_node(), "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)






@pytest.mark.parametrize("variant", [{}, {"research": True}, {"stop_after": "plan"}])
def test_every_sizing_chain_emit_variant_keeps_the_full_command_after_staging(variant):
    """The refire-from-sizing relays (research, stop_after) build their prompt through the same staged call."""
    from coordinator_core.ops.dispatch_emit import ask_compose
    from coordinator_core.ops.dispatch_emit.ask_staged_prompts import stage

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
    out = subprocess.run([_node(), "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    prompt = json.loads(out.stdout)
    assert f"{ask_compose._INVOKE} dispatch.emit '" in prompt
