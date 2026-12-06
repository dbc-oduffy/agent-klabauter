"""same_reason_rehalt: two ledger-check halts with equal blocking ids and remaining lines name the earlier run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, halt_remedy_class
from coordinator_core.ops.dispatch_emit.ask_contract import (
    RESUME_LEDGER_CREDITED_FIELD,
    RESUME_LEDGER_NOTES_FIELD,
    RESUME_LEDGER_SINCE_HALT_SHAS_FIELD,
    SAME_REASON_REHALT,
    record_dir,
)
from coordinator_core.ops.dispatch_emit.refire_noop import CHANGE_SIGNAL_FIELDS, same_reason_rehalt

SIZING = "state/sizings/2026-12/x.yaml"


def _write(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj), encoding="utf-8")


def _run(root: Path, run_id: str, resumed_from=None, blocking=("R1",), remaining=None, kind="ledger-check") -> None:
    base = record_dir(root, run_id)
    _write(base / "run.json", {"resumed_from": resumed_from} if resumed_from else {})
    items = [
        {"id": b, "remaining": (remaining or {}).get(b, [f"{b} still open"]), "evidence": ""} for b in blocking
    ]
    _write(
        base / "halted.json",
        {"halted": kind, "sizing_rel": SIZING, "blocking": list(blocking), "blocking_items": items},
    )
    _write(base / "manifest.json", {"rows": [], "owed": [], "gated": []})


def test_two_equal_halts_name_the_earlier_run(tmp_path: Path) -> None:
    _run(tmp_path, "run-a")
    _run(tmp_path, "run-b", resumed_from="run-a")
    assert same_reason_rehalt(tmp_path, "run-b") == "run-a"


def test_blocking_id_order_is_irrelevant(tmp_path: Path) -> None:
    _run(tmp_path, "run-a", blocking=("R2", "R1"))
    _run(tmp_path, "run-b", resumed_from="run-a", blocking=("R1", "R2"))
    assert same_reason_rehalt(tmp_path, "run-b") == "run-a"


def test_different_blocking_ids_is_none(tmp_path: Path) -> None:
    _run(tmp_path, "run-a", blocking=("R1",))
    _run(tmp_path, "run-b", resumed_from="run-a", blocking=("R1", "R2"))
    assert same_reason_rehalt(tmp_path, "run-b") is None


def test_different_remaining_lines_is_none(tmp_path: Path) -> None:
    _run(tmp_path, "run-a", remaining={"R1": ["x is true"]})
    _run(tmp_path, "run-b", resumed_from="run-a", remaining={"R1": ["y is true"]})
    assert same_reason_rehalt(tmp_path, "run-b") is None


def test_a_single_halt_is_none(tmp_path: Path) -> None:
    _run(tmp_path, "run-a")
    assert same_reason_rehalt(tmp_path, "run-a") is None


def test_a_non_ledger_halt_is_not_counted(tmp_path: Path) -> None:
    _run(tmp_path, "run-a")
    _run(tmp_path, "run-b", resumed_from="run-a", kind="commit")
    assert same_reason_rehalt(tmp_path, "run-b") is None


def test_the_newest_two_decide_not_older_ones(tmp_path: Path) -> None:
    _run(tmp_path, "run-a", remaining={"R1": ["old"]})
    _run(tmp_path, "run-b", resumed_from="run-a")
    _run(tmp_path, "run-c", resumed_from="run-b")
    assert same_reason_rehalt(tmp_path, "run-c") == "run-b"


@pytest.mark.parametrize(
    "ledger",
    [
        {RESUME_LEDGER_NOTES_FIELD: ["rule: x"]},
        {RESUME_LEDGER_SINCE_HALT_SHAS_FIELD: ["a" * 40]},
        {RESUME_LEDGER_CREDITED_FIELD: {"R1": "a" * 40}},
    ],
)
def test_a_change_signal_on_the_verdict_is_none(tmp_path: Path, ledger) -> None:
    _run(tmp_path, "run-a")
    _run(tmp_path, "run-b", resumed_from="run-a")
    assert same_reason_rehalt(tmp_path, "run-b", ledger) is None


def test_an_empty_verdict_leaves_the_record_comparison_to_decide(tmp_path: Path) -> None:
    _run(tmp_path, "run-a")
    _run(tmp_path, "run-b", resumed_from="run-a")
    assert same_reason_rehalt(tmp_path, "run-b", {RESUME_LEDGER_NOTES_FIELD: []}) == "run-a"


def test_every_change_signal_field_releases(tmp_path: Path) -> None:
    _run(tmp_path, "run-a")
    _run(tmp_path, "run-b", resumed_from="run-a")
    for field in CHANGE_SIGNAL_FIELDS:
        assert same_reason_rehalt(tmp_path, "run-b", {field: ["x"]}) is None, field


def test_a_resumed_from_cycle_terminates(tmp_path: Path) -> None:
    _run(tmp_path, "run-a", resumed_from="run-b")
    _run(tmp_path, "run-b", resumed_from="run-a", remaining={"R1": ["other"]})
    assert same_reason_rehalt(tmp_path, "run-b") is None


def test_unsafe_run_id_is_none(tmp_path: Path) -> None:
    assert same_reason_rehalt(tmp_path, "../escape") is None


def test_halt_kind_is_registered_mechanical_with_the_fixer_remedy() -> None:
    assert SAME_REASON_REHALT == "same_reason_rehalt" == halt_remedy_class.SAME_REASON_REHALT
    assert halt_remedy_class.HALT_REMEDY[SAME_REASON_REHALT] == (
        halt_remedy_class.MECHANICAL,
        "fixer-leg-or-owner-route",
    )
    assert ask_contract.SAME_REASON_REHALT == SAME_REASON_REHALT
