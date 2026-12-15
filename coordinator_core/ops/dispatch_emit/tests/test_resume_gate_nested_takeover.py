"""A takeover granted at a parent run carries into the resume of a nested child that names it as an ancestor."""

import json

import pytest

from coordinator_core import session_hub_path
from coordinator_core.ops.dispatch_emit import ask_contract, op, resume_gate
from coordinator_core.ops.dispatch_emit.resume_gate import ResumeRefused
from coordinator_core.session import host_session_registry, liveness

PARENT = "warp-parent-20261208T100000-aaaaaa"
CHILD = "warp-child-20261208T110000-bbbbbb"
OTHER = "warp-other-20261208T110000-cccccc"
DRIVER = "01a2556f-fdc7-7611-ada6-f822ebe243f0"
CALLER = "caller-session"


def _make_run(root, run_id, **run_fields):
    rd = ask_contract.record_dir(root, run_id)
    rd.mkdir(parents=True)
    (rd / ask_contract.RUN_STAGE_FILE).write_text(json.dumps({"session_id": DRIVER, "stage": "commit"}), encoding="utf-8")
    (rd / "run.json").write_text(json.dumps({"run_id": run_id, **run_fields}), encoding="utf-8")
    return rd


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(session_hub_path, "hub_for_common", lambda _: tmp_path)
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a: (True, "stable-pid"))
    monkeypatch.setattr(host_session_registry, "lookup", lambda *a, **k: None)
    _make_run(tmp_path, PARENT)
    _make_run(tmp_path, CHILD, reserved_parent=PARENT)
    _make_run(tmp_path, OTHER)
    return tmp_path


def _gate(root, run_id, params=None):
    op._gate_resume(root, run_id, {"session_id": CALLER, **(params or {})}, None)


def test_child_resume_refuses_without_a_parent_takeover(world):
    with pytest.raises(ResumeRefused):
        _gate(world, CHILD)


def test_parent_takeover_reaches_the_nested_child_resume(world):
    _gate(world, PARENT, {"takeover": {"reason": "driver is a stuck Codex thread"}})
    _gate(world, CHILD)
    rows = [json.loads(x) for x in (ask_contract.record_dir(world, CHILD) / "takeover.jsonl").read_text().splitlines()]
    assert rows[-1]["to_session"] == CALLER and rows[-1]["from_session"] == DRIVER
    assert rows[-1]["reason"] == f"inherited parent takeover from {PARENT}"


def test_parent_takeover_does_not_reach_an_unrelated_run(world):
    _gate(world, PARENT, {"takeover": {"reason": "stuck"}})
    with pytest.raises(ResumeRefused):
        _gate(world, OTHER)


def test_parent_takeover_to_another_session_does_not_reach_the_child(world):
    op._gate_resume(world, PARENT, {"session_id": "someone-else", "takeover": {"reason": "stuck"}}, None)
    with pytest.raises(ResumeRefused):
        _gate(world, CHILD)


def test_a_parent_lineage_cycle_terminates(world):
    ask_contract.record_dir(world, PARENT).joinpath("run.json").write_text(
        json.dumps({"reserved_parent": CHILD}), encoding="utf-8")
    with pytest.raises(ResumeRefused):
        _gate(world, CHILD)
    assert resume_gate._ancestor_takeover(world, CHILD, CALLER) is None


def test_parent_takeover_from_a_different_driver_does_not_reach_a_child_whose_driver_changed(world):
    _gate(world, PARENT, {"takeover": {"reason": "stuck"}})
    (ask_contract.record_dir(world, CHILD) / ask_contract.RUN_STAGE_FILE).write_text(
        json.dumps({"session_id": "newer-driver", "stage": "commit"}), encoding="utf-8")
    with pytest.raises(ResumeRefused):
        _gate(world, CHILD)
