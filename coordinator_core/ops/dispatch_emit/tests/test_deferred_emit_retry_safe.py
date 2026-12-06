"""The deferred-emit launcher resends a retry_safe reply and halts on a persistent reply error naming it verbatim."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit.op import StagedPromptWriteIndeterminate
from coordinator_core.ops.dispatch_emit.tests._receipt_check_fake import RECEIPT_MATCH_FAKE_JS

STALL = StagedPromptWriteIndeterminate(Path("scratch/warp/x.staged-prompt.md")).reply
OK = {"path": "scratch/warp/ok.workflow.mjs", "run_id": "ok", "fire_args": {}}


def _run(tmp_path: Path, replies: list, *, headless: bool) -> dict:
    """Render the launcher, run it in node with the emit replies queued, return {result, calls}."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x"})
    body = "\n".join(ln for ln in script.read_text(encoding="utf-8").splitlines() if not ln.startswith("export const meta"))
    code = (
        f"const REPLIES = {json.dumps(replies)};\n"
        "const calls = [];\n"
        "const next = () => { const r = REPLIES[Math.min(calls.length, REPLIES.length - 1)]; calls.push('emit'); return r; };\n"
        "const workflow = async () => ({ started: true });\n"
        + ("const engineOp = async () => next();\n" if headless else
           RECEIPT_MATCH_FAKE_JS + "const agent = async () => _withReceipt(next());\n")
        + f"(async () => {{\n{body}\n}})().then((r) => console.log(JSON.stringify({{ result: r, calls }})));\n"
    )
    out = subprocess.run([node, "--input-type=commonjs", "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("headless", [True, False], ids=["engineOp", "agent-relay"])
def test_a_retry_safe_reply_is_resent_and_the_success_proceeds(tmp_path, headless):
    out = _run(tmp_path, [STALL, OK], headless=headless)
    assert out["calls"].count("emit") == 2
    assert "halted_by" not in out["result"]


@pytest.mark.parametrize("headless", [True, False], ids=["engineOp", "agent-relay"])
def test_a_persistent_retry_safe_reply_halts_naming_the_real_error(tmp_path, headless):
    out = _run(tmp_path, [STALL], headless=headless)
    err = out["result"]["error"]
    assert "staged-prompt-write-indeterminate" in err
    assert "named neither" not in err
    assert out["result"]["status"] == "emit_refused" and out["result"]["halted_by"]
    assert out["calls"].count("emit") == 3


def test_a_non_retry_safe_reply_error_with_a_path_halts_without_a_resend(tmp_path):
    out = _run(tmp_path, [{**OK, "error": "boom: the emit failed"}], headless=True)
    assert out["result"]["error"] == "boom: the emit failed"
    assert out["calls"] == ["emit"]


def test_error_text_alone_never_triggers_a_resend(tmp_path):
    out = _run(tmp_path, [{**STALL, "retry_safe": False}], headless=True)
    assert out["calls"] == ["emit"]
    assert "staged-prompt-write-indeterminate" in out["result"]["error"]


def test_the_relay_schema_declares_retry_safe_and_the_prompt_names_it():
    assert "retry_safe: { type: 'boolean' }" in des._DEFERRED_JS
    assert "status, retry_after or retry_safe" in des._DEFERRED_JS
