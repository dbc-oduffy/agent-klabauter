"""The `_dump_rows` writers and their splice sites route through spine_dump and refuse an unparseable spine."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import coordinator_core.ops.plan_tasks_mutate as ptm
from coordinator_core.ops import spine_dump
from coordinator_core.ops.dispatch_emit import inventory_mint
from coordinator_core.ops.spine_dump import SpineWriteRefused
from coordinator_core.ops.tests.test_plan_tasks_mutate import (
    _PLAN_THREE_ROWS,
    _PLAN_WITH_TASKS,
    _handler,
    _make_git_repo,
    _run,
    _seed_plan,
    _valid_task,
)

TRICKY = "owed by this plan: the C6 memo #x"


def _spine(text: str) -> list:
    return yaml.safe_load(text.split("```yaml plan-tasks\n")[1].split("```")[0])


def test_dump_rows_are_delegates_of_the_one_dumper() -> None:
    rows = [{"id": "C0", "acceptance": TRICKY}]
    assert ptm._dump_rows(rows) == spine_dump.dump_spine_rows(rows)
    assert inventory_mint._dump_rows(rows) == spine_dump.dump_spine_rows(rows)
    assert yaml.safe_load(inventory_mint._dump_rows(rows)) == rows


def test_add_task_with_colon_and_hash_text_round_trips(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "tricky.md", _PLAN_WITH_TASKS)
    task = {**_valid_task("C2"), "title": "a: b #c", "acceptance": TRICKY}

    result = _run(_handler({"verb": "add-task", "plan_path": str(plan), "task": task}, repo_root=repo / ".git"))

    assert result["exit_code"] == 0, result
    row = next(r for r in _spine(plan.read_text(encoding="utf-8")) if r["id"] == "C2")
    assert row["title"] == "a: b #c"
    assert row["acceptance"] == TRICKY


def test_stamp_with_colon_and_hash_text_round_trips(tmp_path: Path) -> None:
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "stamp.md", _PLAN_THREE_ROWS)

    result = _run(_handler(
        {"verb": "stamp", "plan_path": str(plan), "updates": [{"id": "C1", "title": "x: y #z"}]},
        repo_root=repo / ".git",
    ))

    assert result["exit_code"] == 0, result
    row = next(r for r in _spine(plan.read_text(encoding="utf-8")) if r["id"] == "C1")
    assert row["title"] == "x: y #z"


def test_invalid_patched_body_is_refused_and_file_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "refuse.md", _PLAN_THREE_ROWS)
    before = plan.read_bytes()
    monkeypatch.setattr(ptm, "_patch_row_chunk", lambda *a, **k: "- id: C3\n  acceptance: owed by this plan: the C6 memo\n")

    result = _run(_handler(
        {"verb": "depends-on", "plan_path": str(plan), "id": "C3", "action": "add", "chunk": "C2"},
        repo_root=repo / ".git",
    ))

    assert result["exit_code"] != 0, result
    assert "spine write refused" in str(result)
    assert plan.read_bytes() == before


def test_splice_body_refusal_is_both_a_mutate_abort_and_a_spine_write_refused() -> None:
    bad = "- id: C0\n  acceptance: owed by this plan: the C6 memo\n"
    with pytest.raises(ptm.SpineWriteAborted) as info:
        ptm._splice_body("x" + "y", (0, 1), bad)
    assert isinstance(info.value, SpineWriteRefused)
    assert isinstance(info.value, ptm.MutateAbort)


def test_ask_gate_append_spine_row_outside_docs_plans_refuses_bad_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_gate

    root = _make_git_repo(tmp_path)
    plan = root / "scratch" / "p.md"
    plan.parent.mkdir(parents=True)
    plan.write_text(_PLAN_WITH_TASKS, encoding="utf-8")
    monkeypatch.setattr(ask_gate, "_held_lock_refusal", lambda *a, **k: None)
    row = {**_valid_task("C5"), "acceptance": TRICKY}

    assert ask_gate._append_spine_row(root, "scratch/p.md", row) is None
    assert next(r for r in _spine(plan.read_text(encoding="utf-8")) if r["id"] == "C5")["acceptance"] == TRICKY

    before = plan.read_bytes()
    monkeypatch.setattr(ptm, "_dump_rows", lambda rows: "- id: C6\n  acceptance: a: b\n")
    error = ask_gate._append_spine_row(root, "scratch/p.md", {**_valid_task("C6")})
    assert error is not None and "spine write refused" in error
    assert plan.read_bytes() == before
