"""Standing gate: the submit hook's `evaluate` on a 14-ask independent submission under the 500ms bar.

UNIT: process time (`time.process_time`) and spawn count, never wall clock (CLAUDE.md, The
brightline). Real mints in-process against a tmp_path repo; the emit of each run is a detached child's
work, so its hand-over is recorded here and starts nothing.
"""

from __future__ import annotations

import os
import subprocess
import time

from coordinator_core import warp_fire
from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_minted_parent_reuse as reuse
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.ops import baton_pm_turns as PT
from coordinator_core.session_baton import store
from pathlib import Path
import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import Popen

BUDGET_MS = 500.0
SID = "sid-submit-fan-budget"
ASKS = 14


def test_a_fourteen_ask_submission_is_under_the_bar_with_no_spawn_beyond_the_fanout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_REMOTE_SESSION_ID", "CLAUDE_CODE_CONTAINER_ID",
                 "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PLUGIN_ROOT", "DELIVERABLE_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_AGENT_TYPE_HOST", "coordinator")
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    root = tmp_path / "repo"
    (root / "state" / "sizings").mkdir(parents=True)
    (root / ".git").mkdir()
    (tmp_path / "hub" / SID).mkdir(parents=True)
    monkeypatch.setattr(store, "baton_dir", lambda s, cwd=None: tmp_path / "hub" / s)
    for i in range(200):
        assert PT.append_turn(f"job {i}", session_id=SID)["ok"]

    spawns: list = []
    real_popen = subprocess.Popen

    def counting_popen(*a, **k) -> Popen[str]:
        spawns.append(a)
        return real_popen(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", counting_popen)
    monkeypatch.setattr(os, "system", lambda *a, **k: spawns.append(a))

    handed: list = []
    monkeypatch.setattr(mod, "_EMIT_HAND_OFF", lambda root, params, run_id: handed.append((run_id, params)) or True)

    asks = [{"ask": f"job {i}", "source": "pm", "label": f"j{i}", "writes": [f"part-{i:02d}"]} for i in range(ASKS)]
    payload = {
        "tool_name": "Workflow",
        "tool_input": {"name": warp_fire.SUBMIT_WORKFLOW_NAME, "args": {"asks": asks}},
        "session_id": SID,
        "transcript_path": str(root / "transcript.jsonl"),
        "cwd": str(root),
    }

    start = time.process_time()
    env = mod.evaluate(payload)
    elapsed_ms = (time.process_time() - start) * 1000

    assert env["hookSpecificOutput"]["permissionDecision"] == "allow", env
    real._assert_notice(env)
    assert len({run_id for run_id, _ in handed}) == ASKS == len(handed), handed
    reuse.assert_complete_hand_offs(root, handed, SID, [f"part-{i:02d}" for i in range(ASKS)])
    assert not spawns, f"evaluate spawned {len(spawns)} process(es)"
    assert elapsed_ms < BUDGET_MS, f"over the {BUDGET_MS}ms bar: {elapsed_ms:.1f}ms for {ASKS} asks"
