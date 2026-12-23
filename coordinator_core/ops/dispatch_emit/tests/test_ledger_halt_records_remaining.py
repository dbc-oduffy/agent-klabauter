"""A landed ledger-check halt records each blocking item's remaining work and evidence; other halts do not."""

from __future__ import annotations

import json
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.halted_record_commit import commit_halted_record
from coordinator_core.win_portability import no_console_creationflags

from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALTED_RECORD_PARAM,
    RECORD_DIR_ROOT,
    HALT_BLOCKING_FIELD,
    HALT_BLOCKING_ITEMS_FIELD,
    HALT_PLAN_FIELD,
    read_halt_record,
)
from coordinator_core.ops.dispatch_emit.land_run_halt import _EVIDENCE_CAP_BYTES
from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE, write_halt_marker
from coordinator_core.ops.dispatch_emit.tests.test_halted_marker_records_blocking import (  # noqa: F401
    PLAN,
    RUN,
    repo,
)
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_ledger_halt_records_remaining_and_evidence_and_reads_back(repo) -> None:
    items = [
        {"id": "R1", "remaining": ["wire the gate", 7, "pin it"], "evidence": "falsifier still fails", "extra": "x"},
        {"id": "R2"},
        {"remaining": ["no id"]},
    ]
    marker = _land(repo, {"halted": "ledger-check", "reason": "r", HALT_PLAN_FIELD: PLAN, "items": items})
    assert marker[HALT_BLOCKING_ITEMS_FIELD] == [
        {"id": "R1", "remaining": ["wire the gate", "pin it"], "evidence": "falsifier still fails"},
        {"id": "R2", "remaining": [], "evidence": ""},
    ]
    record = read_halt_record(repo, RUN)
    assert record is not None
    assert record.remaining["R1"] == {"remaining": ["wire the gate", "pin it"], "evidence": "falsifier still fails"}
    assert record.remaining["R2"] == {"remaining": [], "evidence": ""}


def test_evidence_is_capped_in_bytes(repo) -> None:
    marker = _land(
        repo,
        {"halted": "ledger-check", "reason": "r", HALT_PLAN_FIELD: PLAN,
         "items": [{"id": "R1", "remaining": [], "evidence": "é" * 5000}]},
    )
    kept = marker[HALT_BLOCKING_ITEMS_FIELD][0]["evidence"]
    assert 0 < len(kept.encode("utf-8")) <= _EVIDENCE_CAP_BYTES


def test_non_ledger_halt_carries_no_items_key(repo) -> None:
    marker = _land(repo, {"halted": "refusal", "reason": "r", HALT_PLAN_FIELD: PLAN, "items": [{"id": "R1", "remaining": ["x"]}]})
    assert HALT_BLOCKING_ITEMS_FIELD not in marker


def _spine(repo, name) -> str:
    rec = repo / RECORD_DIR_ROOT / RUN
    (rec / name).write_text("spine\n", encoding="utf-8")
    return f"{RECORD_DIR_ROOT}/{RUN}/{name}"


def _land(repo, halted):
    plan = halted.get(HALT_PLAN_FIELD)
    if isinstance(plan, str):
        (repo / plan).parent.mkdir(parents=True, exist_ok=True)
        (repo / plan).write_text("plan\n", encoding="utf-8")
    out = commit_halted_record(
        repo, repo / ".git", {"script_path": "run.mjs", "run_id": RUN, HALTED_RECORD_PARAM: halted}
    )
    assert out["committed"] is True or out.get("nothing_to_commit") is True, out
    return json.loads(subprocess.run(
        ["git", "show", f"HEAD:{RECORD_DIR_ROOT}/{RUN}/{HALTED_FILE}"], cwd=str(repo),
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout)


def test_xs_ledger_halt_without_plan_records_spine_and_items(repo) -> None:
    spine = _spine(repo, "x.spine.md")
    marker = _land(
        repo,
        {"halted": "ledger-check", "reason": "r", "items": [{"id": "R1", "remaining": ["pin it"], "evidence": "e"}]},
    )
    assert marker[HALT_PLAN_FIELD] == spine
    assert marker[HALT_BLOCKING_FIELD] == ["R1"]
    assert marker[HALT_BLOCKING_ITEMS_FIELD] == [{"id": "R1", "remaining": ["pin it"], "evidence": "e"}]


def _head_message(repo) -> str:
    return subprocess.run(
        ["git", "log", "-1", "--format=%B"], cwd=str(repo),
        capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout


def test_xs_ledger_halt_commit_carries_halt_plan_trailer_for_spine(repo) -> None:
    spine = _spine(repo, "x.spine.md")
    _land(repo, {"halted": "ledger-check", "reason": "r", "items": [{"id": "R1", "remaining": ["pin it"]}]})
    assert f"Halt-Plan: {spine}" in _head_message(repo)


def test_xs_ledger_halt_commit_without_exactly_one_spine_has_no_halt_plan_trailer(repo) -> None:
    _land(repo, {"halted": "ledger-check", "reason": "r", "items": [{"id": "R1"}]})
    assert "Halt-Plan:" not in _head_message(repo)
    _spine(repo, "a.spine.md")
    _spine(repo, "b.spine.md")
    _land(repo, {"halted": "ledger-check", "reason": "r2", "items": [{"id": "R1"}]})
    assert "Halt-Plan:" not in _head_message(repo)


def test_xs_ledger_halt_keeps_old_behaviour_without_exactly_one_spine(repo) -> None:
    marker = _land(repo, {"halted": "ledger-check", "reason": "r", "items": [{"id": "R1"}]})
    assert HALT_PLAN_FIELD not in marker
    _spine(repo, "a.spine.md")
    _spine(repo, "b.spine.md")
    marker = _land(repo, {"halted": "ledger-check", "reason": "r2", "items": [{"id": "R1"}]})
    assert HALT_PLAN_FIELD not in marker


def test_non_ledger_halt_ignores_spine(repo) -> None:
    _spine(repo, "x.spine.md")
    marker = _land(repo, {"halted": "refusal", "reason": "r", "items": [{"id": "R1"}]})
    assert HALT_PLAN_FIELD not in marker


def test_marker_writes_items_only_when_given(tmp_path: Path) -> None:
    bare = write_halt_marker(tmp_path / "a", halted="ledger-check", sizing_rel="state/sizings/x.yaml")
    assert HALT_BLOCKING_ITEMS_FIELD not in json.loads(bare.read_text(encoding="utf-8"))
    given = write_halt_marker(
        tmp_path / "b", halted="ledger-check", sizing_rel="state/sizings/x.yaml",
        blocking_items=[{"id": "R1", "remaining": [], "evidence": ""}],
    )
    assert json.loads(given.read_text(encoding="utf-8"))[HALT_BLOCKING_ITEMS_FIELD][0]["id"] == "R1"
