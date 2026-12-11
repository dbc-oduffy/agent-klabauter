"""A new file a concurrent live run wrote is not this run's measured dirt, so it never reaches post_checkpoint."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import own_edit_journal
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halted_record_eviction import _own_measured

A, B = "runA", "runB"
PEER_PLAN = "docs/plans/2026-12/peer-plan.md"
OWN_NEW = "src/own_new.py"
BASELINE_OWN = "src/baseline_own.py"


def _seed(tmp_path: Path) -> None:
    rdir = record_dir(tmp_path, A)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "manifest.json").write_text(json.dumps({"write_baseline": {BASELINE_OWN: None}}), encoding="utf-8")
    own_edit_journal.append(rdir, OWN_NEW, "write", "", "x\n", run_id=A, agent_id="executor")


def test_a_concurrent_runs_new_file_is_not_claimed_while_own_evidence_still_is(tmp_path: Path) -> None:
    _seed(tmp_path)
    measured = [PEER_PLAN, OWN_NEW, BASELINE_OWN]

    assert _own_measured(tmp_path, A, measured, [A, B]) == [OWN_NEW, BASELINE_OWN]


def test_without_a_concurrent_run_every_measured_path_is_claimed(tmp_path: Path) -> None:
    _seed(tmp_path)
    measured = [PEER_PLAN, OWN_NEW]

    assert _own_measured(tmp_path, A, measured, [A]) == measured
    assert _own_measured(tmp_path, A, measured, None) == measured
