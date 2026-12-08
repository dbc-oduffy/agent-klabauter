"""dispatch.land_run on a one-row ask run whose commit-leg params carry recovery_withheld and the engine's
recovery_record (the b72a7d shape) with no recovery.json on disk: the record backs the withheld chunk."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ledger_recovery as lr
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.tests import test_ask_run_product_commit as base
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import repo  # noqa: F401

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_VERDICT = {"items": [{"id": "R1", "status": "not_met", "withheld_by": "C1", "remaining": "C1 blocked"}]}
_C1 = {"rows": ["R1"], "attempts": 1, "status": "blocked", "paths": [], "last_reason": "foreign hunk in a.py"}


def _one_row_run(repo: Path) -> None:
    request = CommitRequest(
        chunks=(ChunkCommit(id="C1", title="C1", paths=("a.py",)),),
        deliverable_id=base.DLV, plan_path=base.PLAN,
    )
    base._write(repo, f"{RUN_DIR_ROOT}/{base.RUN}/commit-request.txt", render_marker(request) + "\n")


def test_a_one_row_run_with_the_engine_record_and_no_recovery_file_is_not_refused_unbacked(repo):
    _one_row_run(repo)
    recovery_file = repo / RUN_DIR_ROOT / base.RUN / lr.RECOVERY_RECORD_FILE
    assert not recovery_file.exists()

    out = base._call(
        repo, ledger_verdict=_VERDICT,
        **{lr.RECOVERY_WITHHELD_PARAM: ["C1"], lr.RECOVERY_RECORD_PARAM: {"chunks": {"C1": _C1}}},
    )

    assert out.get("refused") != "recovery-withheld-unbacked", out
    assert out["recovery"]["withheld"] == {"C1": "recovery-fix-blocked (1 attempts): foreign hunk in a.py"}
    assert json.loads(recovery_file.read_text("utf-8"))["chunks"]["C1"]["status"] == "blocked"


def test_the_same_run_without_the_engine_record_still_refuses_unbacked(repo):
    _one_row_run(repo)

    out = base._call(repo, ledger_verdict=_VERDICT, **{lr.RECOVERY_WITHHELD_PARAM: ["C1"]})

    assert out["refused"] == "recovery-withheld-unbacked", out
    assert out["unbacked"] == ["C1"]


_EXHAUSTED = {"rows": ["R1"], "attempts": 2, "status": "exhausted", "paths": [], "last_reason": "gap still open"}


def test_a_done_single_row_run_with_an_exhausted_engine_record_reaches_the_withheld_policy_not_the_unbacked_refusal(repo):
    _one_row_run(repo)
    recovery_file = repo / RUN_DIR_ROOT / base.RUN / lr.RECOVERY_RECORD_FILE
    verdict = {"items": [{"id": "R1", "status": "not_met", "withheld_by": "C1", "remaining": "gap still open"}]}

    out = base._call(
        repo, ledger_verdict=verdict,
        **{lr.RECOVERY_WITHHELD_PARAM: ["C1"], lr.RECOVERY_RECORD_PARAM: {"chunks": {"C1": _EXHAUSTED}}},
    )

    assert out["refused"] == "no-credited-chunk-landed", out
    assert json.loads(recovery_file.read_text("utf-8"))["chunks"]["C1"]["status"] == "exhausted"


def test_a_fixed_engine_entry_does_not_back_a_withheld_chunk_and_the_refusal_names_workflow_revise(repo):
    _one_row_run(repo)
    fixed = dict(_EXHAUSTED, status="fixed")

    out = base._call(
        repo, ledger_verdict=_VERDICT,
        **{lr.RECOVERY_WITHHELD_PARAM: ["C1"], lr.RECOVERY_RECORD_PARAM: {"chunks": {"C1": fixed}}},
    )

    assert out["refused"] == "recovery-withheld-unbacked", out
    assert "workflow.revise" in out["error"]
