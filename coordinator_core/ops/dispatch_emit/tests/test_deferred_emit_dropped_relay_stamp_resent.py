"""A relay that returns a good emit reply minus the relay_argv stamp is re-run once, not halted.

Run: python -m pytest coordinator_core/ops/dispatch_emit/tests/test_deferred_emit_dropped_relay_stamp_resent.py -q
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des

# Reply shape of wf_7b9e201c-39e (journal.jsonl): receipt MATCH, exit_code 0, no relay_argv.
_JOURNAL_REPLY = {
    "path": "D:/example-retrieval-repo-ue-addon/scratch/warp/ask-20261210T122300-ff57a7.workflow.mjs",
    "run_id": "ask-20261210T122300-ff57a7",
    "fire_args": {"repoRoot": "D:/example-retrieval-repo-ue-addon"},
    "receipt_verdict": {"path": "D:/example-retrieval-repo-ue-addon/scratch/warp/ask-20261210T122300-ff57a7.workflow.mjs", "sha256": "0" * 64, "verdict": "MATCH"},
    "exit_code": 0,
    "committed": False,
}


def _run(tmp_path: Path, stamps: list) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    root = tmp_path / "agent-klabauter"
    root.mkdir()
    script = des.write_deferred_script(root, {"ask": "build it"})
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    params_file = json.loads(re.search(r"^const PARAMS_FILE = (.*);$", body, re.M)[1])
    stub = (
        f"const REPLY = {json.dumps(_JOURNAL_REPLY)};\n"
        f"const STAMPS = {json.dumps(stamps)};\n"
        f"const PARAMS = {json.dumps(params_file)};\n"
        "const calls = [];\n"
        "const workflow = async () => ({ done: true });\n"
        "const agent = async () => {\n"
        "  const s = STAMPS[Math.min(calls.length, STAMPS.length - 1)];\n"
        "  calls.push(1);\n"
        "  if (s === null) return { ...REPLY };\n"
        "  if (s === 'wrong') return { ...REPLY, relay_argv: { verdict: 'MATCH', params_file: PARAMS.replace('agent-klabauter', 'makina') } };\n"
        "  return { ...REPLY, relay_argv: { verdict: 'MATCH', params_file: PARAMS } };\n"
        "};\n"
    )
    code = stub + "(async () => {\n" + body + "\n})().then((result) => console.log(JSON.stringify({ result, n: calls.length })));\n"
    harness = tmp_path / "harness.js"
    harness.write_text(code, encoding="utf-8")
    out = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_dropped_stamp_is_re_sent_once_and_the_matching_re_run_is_not_a_mismatch(tmp_path: Path) -> None:
    got = _run(tmp_path, [None, "ok"])
    assert got["n"] == 2
    assert got["result"].get("status") != "relay-argv-mismatch"


def test_a_stamp_dropped_twice_still_halts(tmp_path: Path) -> None:
    got = _run(tmp_path, [None, None])
    assert got["n"] == 2
    assert got["result"]["status"] == "relay-argv-mismatch"


def test_a_wrong_stamp_halts_without_a_re_send(tmp_path: Path) -> None:
    got = _run(tmp_path, ["wrong", "ok"])
    assert got["n"] == 1
    assert got["result"]["status"] == "relay-argv-mismatch"


def _run_chain(tmp_path: Path, drop_stamp_unless_marked: bool) -> dict:
    """Chain-emit leg under a runtime that replays an identical (prompt) ask from cache, as the Workflow runtime does."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    root = tmp_path / "agent-klabauter"
    root.mkdir()
    script = des.write_deferred_script(root, {"ask": "build it"})
    body = script.read_text(encoding="utf-8").replace("export const meta", "const meta", 1)
    params_file = json.loads(re.search(r"^const PARAMS_FILE = (.*);$", body, re.M)[1])
    chain_path = "D:/r/scratch/warp/warp-x-20261210T160829-882f18.workflow.mjs"
    stub = (
        f"const REPLY = {json.dumps(_JOURNAL_REPLY)};\n"
        f"const PARAMS = {json.dumps(params_file)};\n"
        f"const CHAIN_PATH = {json.dumps(chain_path)};\n"
        f"const DROP = {json.dumps(drop_stamp_unless_marked)};\n"
        "const cache = new Map(); const prompts = [];\n"
        "let wf = 0;\n"
        "const workflow = async () => (++wf === 1 ? { chain: { sizing_path: 'state/sizings/x.yaml' } } : { done: true });\n"
        "const agent = async (prompt) => {\n"
        "  prompts.push(prompt);\n"
        "  if (cache.has(prompt)) return cache.get(prompt);\n"
        "  let r;\n"
        "  const m = /params_sha256[^0-9a-f]+([0-9a-f]{64})/.exec(prompt);\n"
        "  if (m === null) r = { ...REPLY, relay_argv: { verdict: 'MATCH', params_file: PARAMS } };\n"
        "  else {\n"
        "    r = { path: CHAIN_PATH, run_id: 'warp-x-20261210T160829-882f18', fire_args: { repoRoot: 'D:/r' }, exit_code: 0, committed: false };\n"
        "    if (!DROP || prompt.includes('Re-run')) r.relay_argv = { verdict: 'MATCH', params_sha256: m[1] };\n"
        "  }\n"
        "  cache.set(prompt, r);\n"
        "  return r;\n"
        "};\n"
    )
    code = stub + "(async () => {\n" + body + "\n})().then((result) => console.log(JSON.stringify({ result, n: prompts.length, distinct: new Set(prompts).size })));\n"
    harness = tmp_path / "harness_chain.js"
    harness.write_text(code, encoding="utf-8")
    out = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=60,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_chain_emit_reply_without_the_stamp_is_re_asked_under_a_distinct_prompt(tmp_path: Path) -> None:
    got = _run_chain(tmp_path, drop_stamp_unless_marked=True)
    assert got["result"].get("status") != "relay-argv-mismatch", got
    assert got["distinct"] == got["n"], "a re-ask repeated an earlier prompt, so a cached runtime replays the stampless reply"


def test_a_chain_emit_reply_with_the_stamp_is_asked_once(tmp_path: Path) -> None:
    got = _run_chain(tmp_path, drop_stamp_unless_marked=False)
    assert got["result"].get("status") != "relay-argv-mismatch", got
    assert got["n"] == 2
