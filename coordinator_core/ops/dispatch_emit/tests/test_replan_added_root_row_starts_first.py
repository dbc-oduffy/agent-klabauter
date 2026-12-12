"""A replan-added open root row (C6, needs_slot, no consumes) that a kept row (C0) depends on stages before C0 on every resume path."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit import resume_snapshot
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import (
    PLAN_REL,
    RUN,
    _dep,
    _plan,
    _row,
)

SLOT = "  needs_slot: true\n"


def _replanned(*, landed: bool = False) -> str:
    """C0 depends on the replan-added root C6; with `landed`, also on the checkpoint-landed C5."""
    c0_deps = ("C6", "C5") if landed else ("C6",)
    rows = _row("C5") if landed else ""
    return rows + _row("C0", _dep(*c0_deps)) + _row("C6", SLOT)


def _stage(tmp_path: Path, params: dict) -> dict:
    return read_stage_reply(tmp_path, _handler({"run_id": RUN, "plan_path": PLAN_REL, **params}, repo_root=tmp_path))


def _assert_root_first(reply: dict) -> dict:
    assert "error" not in reply, reply
    rows = {r["id"]: r for r in reply["rows"]}
    assert "C6" in rows, f"C0 staged while its root C6 is not: {reply}"
    assert "C6" in rows["C0"]["deps"], rows["C0"]
    assert rows["C6"]["wave"] < rows["C0"]["wave"], rows
    return rows


def test_snapshot_path_stages_the_added_root_before_its_dependent(tmp_path: Path) -> None:
    _plan(tmp_path, _replanned())
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["C0"])
    _assert_root_first(_stage(tmp_path, {"only_rows": ["C0"]}))


def test_no_snapshot_path_stages_the_added_root_before_its_dependent(tmp_path: Path) -> None:
    _plan(tmp_path, _replanned())
    _assert_root_first(_stage(tmp_path, {"only_rows": ["C0"]}))


def test_ledger_resume_path_stages_the_added_root_before_its_dependent(tmp_path: Path) -> None:
    _plan(tmp_path, _replanned())
    _assert_root_first(_stage(tmp_path, {"only_rows": ["C0"], "ledger_resume": True, "retired_rows": ["R-gone"]}))


def test_a_landed_predecessor_is_still_stripped_and_not_restaged(tmp_path: Path) -> None:
    _plan(tmp_path, _replanned(landed=True))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["C5"], ["C0"], reasons={"C5": "landed"})
    rows = _assert_root_first(_stage(tmp_path, {"only_rows": ["C0"]}))
    assert "C5" not in rows
    assert "C5" not in rows["C0"]["deps"]


def test_a_dangling_dependency_is_refused_at_the_spine_before_the_closure(tmp_path: Path) -> None:
    _plan(tmp_path, _row("C0", _dep("GHOST")))
    reply = _stage(tmp_path, {"only_rows": ["C0"]})
    assert "DanglingDependencyError" in str(reply.get("error", "")), reply


def test_no_snapshot_a_stripped_edge_target_is_evidenced_done(tmp_path: Path) -> None:
    _plan(tmp_path, _replanned())
    reply = _stage(tmp_path, {"only_rows": ["C0"]})
    assert "error" not in reply, reply
    rows = {r["id"]: r for r in reply["rows"]}
    assert "C0" in rows, reply
    stripped = {"C6"} - set(rows["C0"]["deps"])
    assert not stripped, f"depends_on target(s) {sorted(stripped)} stripped without landed or closed evidence"
