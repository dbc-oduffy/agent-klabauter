"""A replan-added open root row (C6, needs_slot, no consumes) that a kept row (C0) depends on stages before C0 on every resume path."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, halted_run, kept_work, resume_snapshot
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_compose import _unauthored_test_halt_js
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.phase_ledger import UNAUTHORED_TEST_HALT, invalidated
from coordinator_core.ops.dispatch_emit.ask_stage import _handler
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import (
    PLAN_REL,
    RUN,
    _dep,
    _plan,
    _row,
)

SLOT = "  needs_slot: true\n"
GATED = "  external_gate:\n    - owner_repo: other-repo\n      requires: landed-work\n"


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


NEW_TEST = "tests/test_new_thing.py"


def _plan_with_slot_authored_test(tmp_path: Path, mark: str = SLOT) -> None:
    """C6, carrying `mark`, is the only author of the test file the plan's Test surface selects."""
    author = (
        f"- id: C6\n  title: tC6\n  change_kind: code-edit\n  surface: {NEW_TEST}\n"
        f"  writes:\n    - {NEW_TEST}\n{mark}"
    )
    _plan(tmp_path, _row("C0") + author)
    plan = tmp_path / PLAN_REL
    plan.write_text(
        plan.read_text(encoding="utf-8") + f"\n## Test surface\n\n    python -m pytest {NEW_TEST} -q\n",
        encoding="utf-8",
    )


def test_a_staged_slot_row_authors_its_test_so_it_stays_selected(tmp_path: Path) -> None:
    _plan_with_slot_authored_test(tmp_path)
    reply = _stage(tmp_path, {})
    assert "error" not in reply, reply
    assert "C6" in {r["id"] for r in reply["rows"]}, reply
    assert [w["id"] for w in reply["slot_withheld"]] == ["C6"], reply
    assert NEW_TEST in reply["test_targets"], reply
    assert not (reply.get("no_test_target") or {}).get("unauthored_tests"), reply


def test_an_unwritten_test_of_an_unrun_row_is_not_selected_and_names_the_row(tmp_path: Path) -> None:
    _plan_with_slot_authored_test(tmp_path, GATED)
    reply = _stage(tmp_path, {})
    assert "error" not in reply, reply
    assert NEW_TEST not in reply["test_targets"], reply
    assert NEW_TEST not in [t for v in reply.get("wave_test_targets", {}).values() for t in v]
    [owed] = reply["no_test_target"]["unauthored_tests"]
    assert (owed["path"], owed["row"]) == (NEW_TEST, "C6")
    assert owed["grant"].startswith("the row running: gated"), owed


def test_a_written_test_stays_selected_though_its_row_is_unrun(tmp_path: Path) -> None:
    _plan_with_slot_authored_test(tmp_path, GATED)
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / NEW_TEST).write_text("def test_x():\n    pass\n", encoding="utf-8")
    reply = _stage(tmp_path, {})
    assert NEW_TEST in reply["test_targets"], reply
    assert not (reply.get("no_test_target") or {}).get("unauthored_tests")


def test_the_composed_halt_stops_only_when_a_test_is_unauthored() -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    unauthored = {"path": NEW_TEST, "row": "C6", "grant": "a slot grant for run r1"}
    for manifest, stops in (({"no_test_target": {"unauthored_tests": [unauthored]}}, True), ({"no_test_target": None}, False)):
        script = (
            f"let _halted = null; const _runId = 'r1', _planRel = 'p.md', _sizingRel = 's.yaml'; const _manifest = {json.dumps(manifest)};\n"
            f"{_unauthored_test_halt_js('s.yaml')}\nprocess.stdout.write(JSON.stringify(_halted));"
        )
        out = json.loads(subprocess.run(
            [node, "-e", script], capture_output=True, text=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout)
        if not stops:
            assert out is None
            continue
        assert out["halted"] == UNAUTHORED_TEST_HALT
        assert out["stopped_rows"] == ["C6"]
        assert "row C6" in out["detail"] and "slot grant" in out["detail"]
    assert "execute" not in invalidated("test_indeterminate")
    assert {"execute", "test"} <= invalidated(UNAUTHORED_TEST_HALT)


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@t.example", "-c", "user.name=t", *args], cwd=str(root), check=True,
        capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_resuming_an_unauthored_halt_rebuilds_only_the_unauthored_row(repo, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    monkeypatch.setattr(ask_gate, "_plan_gate_resume_ready", lambda *a: True)
    run_id = "ask-20261001T000000-aaaaaa"
    _put(repo, tshirt="S", route="spec-dispatch", plan=PLAN_REL)
    _git(repo, "init", "-q")
    _plan_with_slot_authored_test(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    first = read_stage_reply(repo, _handler({"run_id": run_id, "plan_path": PLAN_REL}, repo_root=repo))
    assert {r["id"] for r in first["rows"]} == {"C0", "C6"}, first
    record = repo / RECORD_DIR_ROOT / run_id
    halted_run.write_halt_marker(record, halted=UNAUTHORED_TEST_HALT, sizing_rel=REL, plan_rel=PLAN_REL)
    finished = repo / "docs" / "x" / "C0.md"
    finished.parent.mkdir(parents=True, exist_ok=True)
    finished.write_bytes(b"done\n")
    _git(repo, "add", "docs/x/C0.md")
    _git(repo, "commit", "-q", "-m", "checkpoint(wave 1): 1 row — C0", "-m",
         f"Checkpoint-Plan: {PLAN_REL}\nCheckpoint-Base: abc1234")
    plan_gate = {"plan": PLAN_REL, "plan_sha256": "0" * 64, "reviews": [], "coverage": None}
    kept = kept_work.kept_chunks(repo, {"docs/x/C0.md": "C0"}, {"docs/x/C0.md": "halt-record-only"})
    kept_work.write(record, kept, plan_gate)

    reply = ask_gate._handler({"sizing_path": REL, "run_id": run_id}, repo_root=repo / ".git")
    assert reply["resume_plan"] == PLAN_REL, reply
    assert reply["resume_rows"] == ["C6"], reply
    assert "execute" in reply["resume_phases"]["rerun"], reply
    assert "plan" not in reply["resume_phases"]["rerun"], reply

    staged = read_stage_reply(
        repo,
        _handler({"run_id": run_id, "plan_path": PLAN_REL, "only_rows": reply["resume_rows"]}, repo_root=repo),
    )
    assert "error" not in staged, staged
    assert [r["id"] for r in staged["rows"]] == ["C6"], staged
    assert NEW_TEST in staged["test_targets"], staged
