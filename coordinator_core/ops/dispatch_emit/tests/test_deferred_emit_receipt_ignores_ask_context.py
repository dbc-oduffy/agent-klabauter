"""A deferred emit whose ask context says not to hash-check the receipt still starts on the engine's MATCH verdict."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des

_CONTEXT = "we do not need to hash-check it.  robocopy is fine"
_SHA = "ab" * 32


def _run(tmp_path: Path, verdict: dict | None, verdict_path: str | None = None) -> dict:
    """Render the deferred script for an ask carrying the hash-check context and run it under node.

    The emit leg answers with a reply carrying `verdict` as its `receipt_verdict`; a `receipt-check` leg answers
    found false, as an agent obeying the context would. Returns {result, labels, started}."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available")
    script = des.write_deferred_script(tmp_path, {"ask_brief": "x", "context": [_CONTEXT]})
    body = "\n".join(ln for ln in script.read_text(encoding="utf-8").splitlines() if not ln.startswith("export const meta"))
    emitted = (tmp_path / "scratch" / "warp" / "ok-r1.workflow.mjs").as_posix()
    params_file = json.loads(re.search(r"^const PARAMS_FILE = (.+);$", body, re.M).group(1))
    reply = {"path": emitted, "run_id": "ok-r1", "fire_args": {}, "relay_argv": {"verdict": "MATCH", "params_file": params_file}}
    if verdict is not None:
        reply["receipt_verdict"] = {"path": verdict_path or emitted, "sha256": _SHA, **verdict}
    code = (
        f"const REPLY = {json.dumps(reply)};\n"
        "const labels = [];\n"
        "const started = [];\n"
        "const agent = async (_p, o) => { labels.push(o.label); return o.label === 'deferred-emit' ? REPLY : { found: false, error: 'Hash check not run.' }; };\n"
        "const workflow = async (o) => { started.push(o.scriptPath); return { started: true }; };\n"
        f"(async () => {{\n{body}\n}})().then((r) => console.log(JSON.stringify({{ result: r, labels, started }})));\n"
    )
    out = subprocess.run([node, "--input-type=commonjs", "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return {**json.loads(out.stdout), "emitted": emitted}


def test_a_match_verdict_starts_the_run_though_the_context_says_skip_the_hash_check(tmp_path: Path) -> None:
    out = _run(tmp_path, {"verdict": "MATCH"})
    assert out["labels"] == ["deferred-emit"]
    assert out["started"] == [out["emitted"]]
    assert "halted_by" not in out["result"]


def test_a_mismatch_verdict_halts_minted_not_started_and_starts_nothing(tmp_path: Path) -> None:
    out = _run(tmp_path, {"verdict": "MISMATCH", "detail": "receipt sha256 x != script sha256 y"})
    assert out["started"] == []
    assert out["labels"] == ["deferred-emit"]
    assert out["result"]["status"] == "minted_not_started" and out["result"]["halted_by"]
    assert "dispatch.minted_run start ok-r1" in out["result"]["error"]
    assert "emit receipt not verified by the engine" in out["result"]["error"]


def test_a_match_verdict_for_a_different_path_never_starts_the_run(tmp_path: Path) -> None:
    other = (tmp_path / "scratch" / "warp" / "other-r2.workflow.mjs").as_posix()
    out = _run(tmp_path, {"verdict": "MATCH"}, verdict_path=other)
    assert out["started"] == []
    assert out["result"]["status"] == "minted_not_started"
    assert "not this path" in out["result"]["error"]


def test_a_reply_without_a_verdict_never_starts_the_run(tmp_path: Path) -> None:
    out = _run(tmp_path, None)
    assert out["started"] == []
    assert out["result"]["status"] == "minted_not_started"


def test_the_gate_makes_no_receipt_check_agent_call() -> None:
    assert "label: 'receipt-check'" not in des._DEFERRED_JS
    assert "RECEIPT_CHECK_ATTEMPTS" not in des._DEFERRED_JS
