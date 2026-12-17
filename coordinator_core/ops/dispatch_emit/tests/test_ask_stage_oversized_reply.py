"""A stage reply cut by the tool output cap resolves the staged manifest from disk instead of halting the run.

The real composed `_adoptStageReply` runs under node. `_stageRecover` is the stage op's idempotent re-ask: the stage
already wrote its manifest and receipt for the run_id, so the op answers with the recorded handle and the sidecar is
read through the real reader script.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (  # noqa: F401
    WORKFLOW_FAKE_JS,
    readers_cfg,
    stage_reply,
    stage_root,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ROW = {
    "id": "C1", "brief_path": "b/C1.md", "agent_type": "coordinator:executor", "model": "opus",
    "writes": ["a.py"], "wave": 0, "deps": [],
}
_WHOLE = {"run_dir": "d", "plan_id": "p", "rows": [_ROW], "review_declared_paths": ["a.py"],
          "test_targets": ["t.py"], "marker_path": "m", "head_sha": "a" * 40}
#: Larger than the tool output cap (22,573 tokens in the observed fire), cut before any `manifest_handle`.
_OVERSIZED = {"rows_preview": "x" * 400_000}


def _adopt(reply, *, recovered, spent: bool = False, soft: bool = False) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = (
        WORKFLOW_FAKE_JS
        + "const cfg = JSON.parse(process.env.CFG);\n"
        "const workflow = makeWorkflow(cfg);\n"
        "const REPO_ROOT = 'REPO';\n"
        "(async () => {\n"
        "let _runId = 'run-1';\n"
        + ask_compose._ADMIT_MANIFEST_JS
        + "\nlet _stagedManifest = null;\n"
        + ask_compose._stage_reply_js()
        + "\nlet _reasks = 0;\n"
        "_stageRecover = async () => { _reasks++; return cfg.recovered; };\n"
        "_stageRecovered = cfg.spent;\n"
        "await _adoptStageReply(cfg.reply, cfg.soft);\n"
        "console.log(JSON.stringify({ manifest: _stagedManifest, refusal: _stageRefusal, relayGap: _relayGap, "
        "diskHalt: _diskHalt, cause: _noFoldCause, reasks: _reasks }));\n"
        "})().catch((e) => { console.error(String(e && e.stack || e)); process.exit(1); });\n"
    )
    cfg = {"reply": reply, "recovered": recovered, "spent": spent, "soft": soft, **readers_cfg()}
    proc = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "CFG": json.dumps(cfg)},
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_an_oversized_reply_cut_before_its_handle_adopts_the_manifest_from_disk():
    out = _adopt(_OVERSIZED, recovered={"stage_reply": stage_reply(_WHOLE)})
    assert out["manifest"] == _WHOLE
    assert out["relayGap"] is None and out["diskHalt"] is None and out["refusal"] is None
    assert out["reasks"] == 1


def test_a_cut_reply_after_the_one_recovery_is_spent_still_reads_the_disk_once():
    out = _adopt(_OVERSIZED, recovered={"stage_reply": stage_reply(_WHOLE)}, spent=True)
    assert out["manifest"] == _WHOLE
    assert out["relayGap"] is None
    assert out["reasks"] == 1


def test_a_reply_cut_to_a_bare_string_adopts_the_manifest_from_disk():
    out = _adopt('{"rows": [{"id": "C1", "brief_pa', recovered={"stage_reply": stage_reply(_WHOLE)})
    assert out["manifest"] == _WHOLE
    assert out["relayGap"] is None and out["cause"] is None


def test_no_manifest_on_disk_still_halts_by_name():
    out = _adopt(_OVERSIZED, recovered={"stage_reply": {"rows_preview": "still cut"}}, spent=True)
    assert out["manifest"] is None
    assert out["relayGap"] == "manifest_handle"
    assert out["reasks"] == 1


def test_a_real_stage_refusal_is_not_turned_into_a_pass():
    out = _adopt({"error": "boom"}, recovered={"stage_reply": stage_reply(_WHOLE)})
    assert out["refusal"] == "boom"
    assert out["manifest"] is None
    assert out["reasks"] == 0


def test_a_soft_reply_never_reads_the_disk():
    out = _adopt(_OVERSIZED, recovered={"stage_reply": stage_reply(_WHOLE)}, spent=True, soft=True)
    assert out["manifest"] is None
    assert out["relayGap"] is None
    assert out["reasks"] == 0
