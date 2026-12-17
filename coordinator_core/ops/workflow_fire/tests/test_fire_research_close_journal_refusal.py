"""A research-close refusal recorded only in the fire journal classifies the fire research_close_refused."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.workflow_fire import fire

FIRE_ID = "6" * 32
REFUSAL = ("research.close FAILED in-band ... research output relaxes, contradicts or mis-cites "
           "a standing PM verbatim")


def _record(tmp_path: Path, journal: list[dict] | None, result: dict) -> dict:
    registry = tmp_path / "workflow-fires"
    (registry / "logs").mkdir(parents=True)
    log = registry / "logs" / f"{FIRE_ID}.log"
    log.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                               "result": result}) + "\n", encoding="utf-8")
    if journal is not None:
        directory = registry / "headless" / FIRE_ID
        directory.mkdir(parents=True)
        (directory / "journal.jsonl").write_text(
            "".join(json.dumps(event) + "\n" for event in journal), encoding="utf-8")
    return {"fire_id": FIRE_ID, "pid": 999999, "state": "exited", "exit_code": 0, "log_path": str(log),
            "log_size_bytes": 1, "started_at": 1.0, "status_checked_at": 2.0, "repo_root": str(tmp_path)}


def _journal(exit_code: int, label: str = "research-close") -> list[dict]:
    return [
        {"type": "agent", "id": "21", "options": {"label": label, "phase": "close"}},
        {"type": "event", "event": "agent-start", "label": label, "phase": "close"},
        {"type": "agent-response", "id": "21", "result": {"exit_code": exit_code, "reply": REFUSAL}},
    ]


def test_journal_refusal_without_closed_record_is_research_close_refused(tmp_path) -> None:
    outcome, basis, _, subtype = fire._classify_outcome(_record(tmp_path, _journal(1), {"ok": True}))
    assert (outcome, subtype) == ("failed", "research_close_refused")
    assert "mis-cites a standing PM verbatim" in basis


def test_journal_zero_exit_code_is_not_reclassified(tmp_path) -> None:
    outcome, _, _, subtype = fire._classify_outcome(_record(tmp_path, _journal(0), {"ok": True}))
    assert (outcome, subtype) == ("clean", None)


def test_journal_without_a_close_leg_is_not_reclassified(tmp_path) -> None:
    outcome, _, _, subtype = fire._classify_outcome(_record(tmp_path, _journal(1, label="review"), {"ok": True}))
    assert subtype is None and outcome != "failed"


def test_absent_journal_is_not_reclassified(tmp_path) -> None:
    outcome, _, _, subtype = fire._classify_outcome(_record(tmp_path, None, {"ok": True}))
    assert (outcome, subtype) == ("clean", None)


def test_closed_record_still_governs_over_the_journal(tmp_path) -> None:
    result = {"closed": {"committed": False, "exit_code": 2, "reply": "from-result"}}
    _, basis, _, subtype = fire._classify_outcome(_record(tmp_path, _journal(1), result))
    assert subtype == "research_close_refused" and "from-result" in basis


def test_witness_shaped_journal_pairs_the_agent_start_event_with_the_next_agent_line(tmp_path) -> None:
    journal = [
        {"type": "event", "event": "agent-start", "label": "research-close", "phase": "Coverage"},
        {"type": "agent", "id": "21", "prompt": "coordinator-invoke research.close '{}'"},
        {"type": "agent-response", "id": "21", "result": {"exit_code": 1, "reply": REFUSAL}},
    ]
    outcome, basis, _, subtype = fire._classify_outcome(_record(tmp_path, journal, {"ok": True}))
    assert (outcome, subtype) == ("failed", "research_close_refused")
    assert "mis-cites a standing PM verbatim" in basis
