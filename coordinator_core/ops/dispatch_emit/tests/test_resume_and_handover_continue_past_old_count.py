"""The deferred handover wait, the headroom resplit and the reverify admit gate continue past their old counts."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script as des
from coordinator_core.ops.dispatch_emit import op, reverify_delivery
from coordinator_core.ops.dispatch_emit.tests._receipt_check_fake import RECEIPT_MATCH_FAKE_JS

OK = {"path": "scratch/warp/ok.workflow.mjs", "run_id": "ok", "fire_args": {}}
HANDOVER = {"path": "", "status": "handover_pending", "retry_after": 0.01}


def _run(tmp_path: Path, replies: list) -> dict:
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
        "const engineOp = async () => next();\n"
        + RECEIPT_MATCH_FAKE_JS
        + f"(async () => {{\n{body}\n}})().then((r) => console.log(JSON.stringify({{ result: r, calls }})));\n"
    )
    out = subprocess.run([node, "--input-type=commonjs", "-e", code], capture_output=True, text=True, timeout=30,
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_a_handover_pending_wait_continues_past_the_old_three_attempts(tmp_path: Path) -> None:
    out = _run(tmp_path, [HANDOVER] * 8 + [OK])
    assert out["calls"].count("emit") == 9
    assert out["result"].get("status") != "emit_refused"
    assert "halted_by" not in out["result"]


def test_the_handover_wait_has_no_attempt_constant() -> None:
    assert "HANDOVER_MAX_ATTEMPTS" not in des._DEFERRED_JS


def test_the_headroom_resplit_continues_past_the_old_three_tries() -> None:
    seen: list = []

    def resplit(tightened: float):
        seen.append(tightened)
        return "p2" if len(seen) == 7 else None

    first_new, tried = op._resplit_tightening(0.9, resplit)
    assert first_new == "p2" and tried == 7 and len(seen) == 7
    assert seen == sorted(seen, reverse=True)


def test_the_headroom_resplit_ends_at_the_floor_not_at_a_count() -> None:
    seen: list = []
    first_new, tried = op._resplit_tightening(0.9, lambda t: seen.append(t))
    assert first_new is None and tried == len(seen) > 3
    assert min(seen) >= op._HEADROOM_FLOOR


def test_the_reverify_admit_gate_waits_until_admitted_with_no_retry_count() -> None:
    gate = reverify_delivery._ADMIT_GATE
    assert not hasattr(reverify_delivery, "_ADMIT_RETRIES")
    assert "until it admits" in gate and "up to" not in gate
    assert "leave the batch unrun and return status `error` naming the HOLD" not in gate
