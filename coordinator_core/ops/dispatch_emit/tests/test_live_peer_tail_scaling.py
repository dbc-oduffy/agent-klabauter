"""A landing weighs every live sibling: the stage record is read once per sibling, so the gate's per-sibling cost stays flat."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, peer_hunk_gate, run_token
from coordinator_core.ops.dispatch_emit.tests.test_peer_hunk_gate_sibling_spine_budget import PATH, _plan, _row, _sibling
from coordinator_core.session import core as session_core

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _live_siblings(root: Path, count: int) -> None:
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    for n in range(count):
        sid = f"5e1f0000-0000-4000-8000-{n:012d}"
        session_core.init(sid, cwd=str(root))
        run_id = f"ask-{stamp}-{n:06x}"
        _sibling(root, run_id, f"docs/plans/p{n}.md", _plan(_row("C0", f"pkg/own{n}.py")))
        run_token.mint(root, run_id, "b.mjs", session_id=sid)


def _stage_reads(tmp_path: Path, monkeypatch, count: int) -> int:
    root = tmp_path / f"repo{count}"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _live_siblings(root, count)
    reads: list = []
    real = ask_contract.read_run_stage
    monkeypatch.setattr(ask_contract, "read_run_stage", lambda r, run_id: reads.append(run_id) or real(r, run_id))
    assert peer_hunk_gate.co_declared_peer_holds(root, "ask-own", [PATH], [PATH]) == []
    return len(reads)


def test_the_stage_record_is_read_once_per_live_sibling(tmp_path: Path, monkeypatch) -> None:
    # invariant: ~5 stage reads per sibling (staleness, wall, activity) cost 8.33s co_declared_peer_holds at 60 siblings.
    small = _stage_reads(tmp_path, monkeypatch, 6)
    large = _stage_reads(tmp_path, monkeypatch, 18)
    assert small <= 6 + 2
    assert large <= 18 + 2
