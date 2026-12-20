"""The end-of-run replay of a run's stale ``widened`` list never gives a moved path back to its source row."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import in_run_widen, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import RUN, repo  # noqa: F401 -- fixture
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (
    RUN as HALT_RUN,
    _call,
    _git,
    _write_record,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PATH = "pkg/x.py"


@pytest.fixture
def halt_repo(tmp_path):
    root = tmp_path / "halt-repo"
    root.mkdir()
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / ".git" / "info" / "exclude").write_text(".coordinator-local/\nstate/warp/\n", encoding="utf-8")
    (root / "product.py").write_text("x = 1\n", encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "seed"], root)
    (root / "run.mjs").write_text("// script\n", encoding="utf-8")
    return root


def _moved(run_dir) -> None:
    in_run_widen.record_widen(run_dir, "C1", PATH)
    in_run_widen.record_move(run_dir, PATH, "C1", "C2", reason="C2 owns it", witness="w")


def test_terminal_commit_replay_of_the_old_pair_leaves_the_new_row_the_only_owner(repo) -> None:  # noqa: F811
    run_dir = repo / RUN_DIR_ROOT / RUN
    _moved(run_dir)

    terminal_commit._handler(
        {"script_path": "run.mjs", "incomplete_chunks": [], "widened": [{"row": "C1", "path": PATH}]},
        repo_root=repo / ".git",
    )

    assert in_run_widen.widened_by_row(run_dir) == {"C2": [PATH]}


def test_halted_record_commit_replay_of_the_old_pair_leaves_the_new_row_the_only_owner(halt_repo) -> None:
    rec = _write_record(halt_repo, HALT_RUN)
    _moved(rec)
    halted = {"halted": "refusal", "reason": "r", "widened": [{"row": "C1", "path": PATH}]}

    _call(halt_repo, halted)

    assert in_run_widen.widened_by_row(rec) == {"C2": [PATH]}


def test_a_plain_widen_without_replay_still_gives_the_path_back(tmp_path) -> None:
    _moved(tmp_path)

    in_run_widen.record_widens(tmp_path, [{"row": "C1", "path": PATH}])

    assert in_run_widen.widened_by_row(tmp_path) == {"C2": [PATH], "C1": [PATH]}


def test_replay_still_records_a_pair_no_move_touched(tmp_path) -> None:
    _moved(tmp_path)

    n = in_run_widen.record_widens(
        tmp_path, [{"row": "C1", "path": PATH}, {"row": "C1", "path": "pkg/y.py"}], replay=True
    )

    assert n == 1
    assert in_run_widen.widened_by_row(tmp_path) == {"C2": [PATH], "C1": ["pkg/y.py"]}


def test_replay_records_a_pair_moved_away_and_then_moved_back(tmp_path) -> None:
    """A later move back to the source lifts the moved-away state, so replay records the pair."""
    _moved(tmp_path)
    in_run_widen.record_move(tmp_path, PATH, "C2", "C1", reason="back", witness="w")

    n = in_run_widen.record_widens(tmp_path, [{"row": "C1", "path": PATH}], replay=True)

    assert n == 1
    assert in_run_widen.widened_by_row(tmp_path) == {"C1": [PATH]}
