"""Tests for split_wake.split_wake_line: unfired reserved children of a split halt and the fire call."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
from coordinator_core.ops.dispatch_emit.split_wake import split_wake_line

PARENT = "parent-aa11"


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _parent(root: Path, statuses: dict[str, str]) -> None:
    runs = tuple(contract.SiblingRun(run_id=rid, label=f"label-{rid}") for rid in statuses)
    _write(root / contract.parent_record_rel(PARENT), contract.ParentRecord(PARENT, runs).to_json())
    for rid, status in statuses.items():
        _write(root / contract.status_rel(rid), {"status": status})


def _record(**extra) -> dict:
    split = {"parent_id": PARENT, "runs": []}
    record = {"result": {"halted_by": {"halted": "x", "split": split, "fire": {}}}}
    record.update(extra)
    return record


def test_two_ready_children_named_with_call(tmp_path):
    _parent(tmp_path, {"c-one": "ready", "c-two": "after"})
    line = split_wake_line(tmp_path, _record())
    assert "c-one (label-c-one, ready)" in line
    assert "c-two (label-c-two, after)" in line
    assert f"coordinator-invoke dispatch.fire_next_sibling '{{\"parent_id\":\"{PARENT}\"}}'" in line
    assert line.startswith(f"Split {PARENT}:")


def test_landed_and_running_children_omitted(tmp_path):
    _parent(tmp_path, {"c-one": "ready", "c-two": "landed", "c-three": "running"})
    line = split_wake_line(tmp_path, _record())
    assert "c-one" in line
    assert "c-two" not in line and "c-three" not in line


def test_no_unfired_child_gives_none(tmp_path):
    _parent(tmp_path, {"c-one": "landed"})
    assert split_wake_line(tmp_path, _record()) is None


def test_absent_status_file_not_listed(tmp_path):
    _parent(tmp_path, {"c-one": "ready", "c-two": "ready"})
    (tmp_path / contract.status_rel("c-two")).unlink()
    line = split_wake_line(tmp_path, _record())
    assert "c-one" in line and "c-two" not in line


def test_no_parent_record_gives_none(tmp_path):
    assert split_wake_line(tmp_path, _record()) is None


def test_corrupt_parent_record_gives_none(tmp_path):
    (tmp_path / contract.parent_record_rel(PARENT)).parent.mkdir(parents=True)
    (tmp_path / contract.parent_record_rel(PARENT)).write_text("{not json", encoding="utf-8")
    assert split_wake_line(tmp_path, _record()) is None


def test_non_split_record_gives_none(tmp_path):
    _parent(tmp_path, {"c-one": "ready"})
    assert split_wake_line(tmp_path, {"result": {"halted_by": {"halted": "x"}}}) is None
    assert split_wake_line(tmp_path, {}) is None


def test_split_read_from_landing(tmp_path):
    _parent(tmp_path, {"c-one": "ready"})
    record = {"landing": {"halted": "x", "split": {"parent_id": PARENT}, "fire": {}}}
    assert "c-one" in split_wake_line(tmp_path, record)


def test_split_read_from_resume_json_when_result_lacks_it(tmp_path):
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_resume_record import RESUME_FILE

    _parent(tmp_path, {"c-one": "ready", "c-two": "ready"})
    run_id = "warp-run-1"
    _write(
        record_dir(tmp_path, run_id) / RESUME_FILE,
        {"gate_verdict": {"halt": {"split": {"parent_id": PARENT}}}},
    )
    line = split_wake_line(tmp_path, {"run_id": run_id, "result": {"halted_by": {"halted": "x"}}})
    assert "c-one" in line and "c-two" in line


def test_unsafe_parent_id_gives_none(tmp_path):
    record = {"result": {"split": {"parent_id": "../escape"}, "fire": {}}}
    assert split_wake_line(tmp_path, record) is None
