"""A resume ledger never replays the acceptance gate's cached `acceptance exit <n>: <command>` verdict."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit.ask_contract import RESUME_LEDGER_REMAINING_FIELD, LedgerHalt
from coordinator_core.ops.dispatch_emit.ask_gate import _resume_ledger

PLAN = "docs/plans/p.md"
SIZING = "state/sizings/s.yaml"
REGISTER = {
    "sources": [{"doc": "ask", "ref": "ask"}],
    "rows": [{"id": "R1", "source_text": "req R1", "surface": "internal", "status": "open"}],
}
REAL_STEP = "wire the falsifier into the commit leg"
STALE = "acceptance exit 4: pytest test_x.py -q"


def _remaining(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: list) -> list:
    monkeypatch.setattr(ask_gate, "read_run_outcome", lambda root, run: {"inline_review": {"verdict": "met"}})
    halt = LedgerHalt(
        "warp-halted", PLAN, SIZING, ("R1",), halt_sha="a" * 40, remaining={"R1": {"remaining": steps}}, halted="commit"
    )
    ledger = _resume_ledger({"requirement_register": REGISTER}, halt, tmp_path, sizing_rel=SIZING)
    return ledger[RESUME_LEDGER_REMAINING_FIELD]["R1"]["remaining"]


@pytest.mark.parametrize(
    "line",
    [
        STALE,
        "R1: " + STALE,
        STALE + " -- 4 errors in collection",
        "R1: acceptance exit unreported: pytest x -q -- no result",
    ],
)
def test_cached_acceptance_verdict_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    assert _remaining(tmp_path, monkeypatch, [line]) == []


def test_real_step_beside_the_cached_verdict_survives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _remaining(tmp_path, monkeypatch, [STALE, REAL_STEP]) == [REAL_STEP]


def test_lookalike_owed_step_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    step = "make the acceptance exit code of the script nonzero on failure"
    assert _remaining(tmp_path, monkeypatch, [step]) == [step]
