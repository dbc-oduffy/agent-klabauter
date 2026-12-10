"""closure_evidence reads the real EM revise-note line shapes into em_notes; a note never narrows owed_rows."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import closure_recovery as cr

_NOTE_78578D = {
    "note": "Criterion judge found the remaining F6 gap: coordinator_core/workweek_start/run_spec.py narrows missed_weeks to [] via `if as_of in (None, today) else []` on a day-key mismatch. Per F6s trap rule, widen, never narrow: on a mismatch keep the stale missed_weeks and add the as-of week. Add a test pinning both the match and mismatch sides in coordinator_core/workweek_start/tests/test_run_spec.py. P3 stays withheld until klabauter publishes F6.",
    "at": "2026-10-23T23:06:53Z",
}
_NOTE_8D30BD = {
    "note": "Halted at the ledger check with the scoped tests red. Its uncommitted work (substrate.py, _machine_local.py, bin-inventory.json, setup/publish-targets.portable coordinator-bin row, DR-365, install tests) is in the tree. Finish by giving machine-local.py (and any other new entrypoint) a --help sweep disposition in coordinator/bin/tests/test_hand_rolled_cli_help_sweep.py, and make these green by name: test_hand_rolled_cli_help_sweep.py::TestCandidatePopulationTracksSweep, coordinator_core/tests/test_operator_cli_engine_contact.py::test_no_new_entrypoint_bypasses_the_declare_write_seam, coordinator/bin/test_engine_root_bootstrap_regression.py::test_resolver_family_map_no_family_drift. Do not seed ratchets to pass. coordinator_core/tests/test_registry_reads_are_share_delete.py::test_scan_cost_is_at_or_below_the_budget: decide caused vs pre-existing by measurement.",
    "at": "2026-10-23T22:48:22Z",
}
_NOTE_3C1297 = {
    "note": "C3 blocked on the closed wake-digest next_action.params schema; widened to admit siblings_merged (array of string) at HEAD. Rerun C3 as written, then C5-memo-draft.",
    "at": "2026-10-23T14:58:38Z",
}

_RUNS = [
    ("ask-20261023T231121-78578d", _NOTE_78578D, ["F6", "P1"], ("F6",)),
    ("ask-20261023T231121-8d30bd", _NOTE_8D30BD, ["DR-365", "X9"], ("DR-365",)),
    ("ask-20261023T145034-3c1297", _NOTE_3C1297, ["C3", "C4"], ("C3",)),
]


def _seed(root: Path, run_id: str, *lines: dict) -> None:
    target = root / "state" / "warp" / run_id / "notes.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")


@pytest.mark.parametrize("run_id,line,incomplete,named", _RUNS)
def test_real_note_line_is_read_into_em_notes(tmp_path: Path, run_id, line, incomplete, named) -> None:
    _seed(tmp_path, run_id, line)
    assert cr.closure_evidence(tmp_path, run_id).em_notes == (line["note"],)


@pytest.mark.parametrize("run_id,line,incomplete,named", _RUNS)
def test_note_naming_rows_never_narrows_owed_rows(tmp_path: Path, run_id, line, incomplete, named) -> None:
    _seed(tmp_path, run_id, line)
    evidence = cr.closure_evidence(tmp_path, run_id)
    assert cr.owed_rows(evidence, incomplete) == tuple(incomplete)


@pytest.mark.parametrize("run_id,line,incomplete,named", _RUNS)
def test_note_naming_no_incomplete_row_leaves_owed_set_whole(tmp_path: Path, run_id, line, incomplete, named) -> None:
    _seed(tmp_path, run_id, line)
    evidence = cr.closure_evidence(tmp_path, run_id)
    assert cr.owed_rows(evidence, ["Z8", "Z9"]) == ("Z8", "Z9")


@pytest.mark.parametrize("run_id,line,incomplete,named", _RUNS)
def test_run_without_notes_leaves_owed_set_whole(tmp_path: Path, run_id, line, incomplete, named) -> None:
    evidence = cr.closure_evidence(tmp_path, run_id)
    assert evidence.em_notes == ()
    assert cr.owed_rows(evidence, incomplete) == tuple(incomplete)


@pytest.mark.parametrize("note", ["Finish C3.", "Finish C3_", "Finish C3-", "Finish C3.."])
def test_row_id_with_trailing_punctuation_never_narrows(tmp_path: Path, note: str) -> None:
    run_id = "ask-20261023T145034-3c1297"
    _seed(tmp_path, run_id, {"note": note, "at": "2026-10-23T14:58:38Z"})
    evidence = cr.closure_evidence(tmp_path, run_id)
    assert cr.owed_rows(evidence, ["C3", "C4"]) == ("C3", "C4")


def test_note_naming_no_row_with_trailing_punctuation_leaves_owed_set_whole(tmp_path: Path) -> None:
    run_id = "ask-20261023T145034-3c1297"
    _seed(tmp_path, run_id, {"note": "Finish Z9.", "at": "2026-10-23T14:58:38Z"})
    evidence = cr.closure_evidence(tmp_path, run_id)
    assert cr.owed_rows(evidence, ["C3", "C4"]) == ("C3", "C4")
