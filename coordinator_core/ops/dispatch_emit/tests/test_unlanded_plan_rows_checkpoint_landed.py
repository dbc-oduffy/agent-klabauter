"""A plan row landed by a checkpoint counts as landed only when HEAD's history holds that checkpoint and it changed the row's files."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.ops.dispatch_emit.tests.test_ledger_halt_out_of_scope_close_replay import (
    PLAN,
    ROWS,
    _build,
    _commit,
    _git,
    _put,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _checkpoint(root: Path, ids: tuple, *files: str) -> str:
    for rel in files:
        _put(root, rel, f"{rel} {ids} again\n")
    return _commit(root, f"checkpoint(wave 2): {len(ids)} rows — {', '.join(ids)}\n\nCheckpoint-Plan: {PLAN}", *files)


def _add_row(root: Path, row: str) -> None:
    text = (root / PLAN).read_text(encoding="utf-8")
    head, tail = text.rsplit("```", 1)
    _put(root, PLAN, head + f"- id: {row}\n  title: row {row}\n  change_kind: code-edit\n  surface: src/{row}.py\n"
         f"  writes: [src/{row}.py]\n  disposition: open\n" + "```" + tail)
    _commit(root, f"plan: {row}", PLAN)


def test_rows_an_earlier_checkpoint_landed_are_landed(tmp_path: Path) -> None:
    sha = _build(tmp_path)
    assert op._carried_paths(tmp_path, [sha]).isdisjoint({f"src/{i}.py".casefold() for i in ROWS})
    assert op._unlanded_plan_rows(tmp_path, PLAN, sha) == []


def test_a_row_no_checkpoint_names_stays_unlanded(tmp_path: Path) -> None:
    sha = _build(tmp_path)
    _add_row(tmp_path, "C4")
    _put(tmp_path, "src/C4.py", "C4\n")
    _commit(tmp_path, "C4 by hand, no checkpoint", "src/C4.py")
    assert op._unlanded_plan_rows(tmp_path, PLAN, sha) == ["C4"]


def test_a_checkpoint_that_names_the_row_without_its_file_proves_nothing(tmp_path: Path) -> None:
    sha = _build(tmp_path)
    _add_row(tmp_path, "C4")
    _checkpoint(tmp_path, ("C4",), "src/other.py")
    assert op._unlanded_plan_rows(tmp_path, PLAN, sha) == ["C4"]


def test_a_checkpoint_outside_heads_history_proves_nothing(tmp_path: Path) -> None:
    sha = _build(tmp_path)
    _add_row(tmp_path, "C4")
    branch = _git(tmp_path, "rev-parse", "--abbrev-ref", "HEAD")
    _git(tmp_path, "checkout", "-q", "-b", "side")
    _checkpoint(tmp_path, ("C4",), "src/C4.py")
    assert op._unlanded_plan_rows(tmp_path, PLAN, sha) == []
    _git(tmp_path, "checkout", "-q", branch)
    assert op._unlanded_plan_rows(tmp_path, PLAN, sha) == ["C4"]
