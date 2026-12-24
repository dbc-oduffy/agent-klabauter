"""resume_reclaim: the sweep CLI clears stale resume.building claims across state/warp and scratch/warp."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr, resume_reclaim
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

_REPO_ROOT = Path(__file__).resolve().parents[4]

_NOW = 100000.0


def _run(root: Path, base: str, name: str, status: str, claim: dict) -> Path:
    rd = root / base / name
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": status}))
    (rd / hrr.BUILDING_FILE).write_text(json.dumps(claim))
    return rd


def test_sweep_reclaims_stale_claims_in_both_roots_and_leaves_a_live_one(tmp_path: Path, capsys) -> None:
    live = {"at": _NOW - 10, "deadline_at": _NOW + 290, "owner": None, "pid": os.getpid(), "birth": hrr._process_birth(os.getpid())}
    expired = {"at": _NOW - 1000, "deadline_at": _NOW - 700, "owner": None}
    kept = _run(tmp_path, RECORD_DIR_ROOT, "run-live", "halted", live)
    gone = _run(tmp_path, RECORD_DIR_ROOT, "run-landed", "landed", live)
    scratch = _run(tmp_path, RUN_DIR_ROOT, "run-expired", "halted", expired)
    receipts = resume_reclaim.sweep(tmp_path, _NOW)
    assert sorted(r["run_id"] for r in receipts) == ["run-expired", "run-landed"]
    assert (kept / hrr.BUILDING_FILE).exists()
    assert not (gone / hrr.BUILDING_FILE).exists() and not (scratch / hrr.BUILDING_FILE).exists()
    assert (gone / hrr.RECLAIM_RECEIPTS_FILE).exists()


def test_main_prints_one_receipt_per_reclaim_then_the_count_and_exits_zero(tmp_path: Path, capsys) -> None:
    _run(tmp_path, RECORD_DIR_ROOT, "run-a", "landed", {"at": 1.0, "deadline_at": 2.0, "owner": None})
    assert resume_reclaim.main([str(tmp_path)]) == 0
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
    assert lines[0]["reason"] == "run_landed" and lines[-1] == {"reclaimed": 1}


def test_main_with_nothing_to_reclaim_prints_zero(tmp_path: Path, capsys) -> None:
    assert resume_reclaim.main([str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out.strip()) == {"reclaimed": 0}


def test_main_rejects_a_wrong_argument_count() -> None:
    assert resume_reclaim.main([]) == 2


def test_the_module_runs_as_a_cli(tmp_path: Path) -> None:
    _run(tmp_path, RECORD_DIR_ROOT, "run-a", "closed", {"at": 1.0, "deadline_at": 2.0, "owner": None})
    out = subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.dispatch_emit.resume_reclaim", str(tmp_path)],
        cwd=_REPO_ROOT, capture_output=True, text=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.splitlines()[-1]) == {"reclaimed": 1}
