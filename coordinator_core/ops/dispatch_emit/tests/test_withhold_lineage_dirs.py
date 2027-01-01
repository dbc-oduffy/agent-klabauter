"""A run is bound by its predecessors' withholds: `run_withhold.lineage_dirs` and `measured_rev._withheld_paths`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import measured_rev, run_withhold
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

PATH = "web/cards.tsx"


def _run(root: Path, run_id: str, **links) -> Path:
    dir_ = root / RECORD_DIR_ROOT / run_id
    dir_.mkdir(parents=True, exist_ok=True)
    (dir_ / rl.RUN_FILE).write_text(json.dumps({"run_id": run_id, **links}), encoding="utf-8")
    return dir_


def _withhold(dir_: Path, path: str = PATH, **extra) -> None:
    run_withhold.record(dir_, [{"path": path, "reason": "peer hunks", **extra}], "t1")


@pytest.mark.parametrize("link", ["resumed_from", "predecessor", "chain_parent", "supersedes"])
def test_a_predecessor_withhold_binds_the_successor(tmp_path: Path, link: str) -> None:
    _withhold(_run(tmp_path, "run-a"))
    _run(tmp_path, "run-b", **{link: "run-a"})
    assert measured_rev._withheld_paths(tmp_path, "run-b") == {PATH}


def test_two_hops_are_followed_oldest_first_own_last(tmp_path: Path) -> None:
    a = _run(tmp_path, "run-a")
    b = _run(tmp_path, "run-b", resumed_from="run-a")
    c = _run(tmp_path, "run-c", resumed_from="run-b")
    _withhold(a)
    dirs = run_withhold.lineage_dirs(tmp_path, "run-c")
    assert [d for d in dirs if d in (a, b, c)] == [a, b, c] and dirs[-1] == c
    assert measured_rev._withheld_paths(tmp_path, "run-c") == {PATH}


def test_a_chain_parent_reads_nothing_from_its_continued_by_successor(tmp_path: Path) -> None:
    _run(tmp_path, "run-ask", continued_by="run-warp")
    _withhold(_run(tmp_path, "run-warp", chain_parent="run-ask"))
    assert measured_rev._withheld_paths(tmp_path, "run-ask") == frozenset()


def test_descendants_and_unrelated_runs_are_not_read(tmp_path: Path) -> None:
    _run(tmp_path, "run-a")
    _withhold(_run(tmp_path, "run-b", resumed_from="run-a"), "b.py")
    _withhold(_run(tmp_path, "run-x"), "x.py")
    assert measured_rev._withheld_paths(tmp_path, "run-a") == frozenset()


def test_a_landed_predecessor_still_binds(tmp_path: Path) -> None:
    a = _run(tmp_path, "run-a")
    _withhold(a)
    (a / "run-stage.json").write_text(json.dumps({"stage": "landed"}), encoding="utf-8")
    _run(tmp_path, "run-b", resumed_from="run-a")
    assert measured_rev._withheld_paths(tmp_path, "run-b") == {PATH}


def test_a_successor_release_lifts_the_inherited_withhold(tmp_path: Path) -> None:
    _withhold(_run(tmp_path, "run-a"))
    b = _run(tmp_path, "run-b", resumed_from="run-a")
    run_withhold.release(b, [{"path": PATH, "reason": "fixed"}], "t2", run_withhold.lineage_dirs(tmp_path, "run-b"))
    assert measured_rev._withheld_paths(tmp_path, "run-b") == frozenset()
    assert measured_rev._withheld_paths(tmp_path, "run-a") == {PATH}


def test_a_landed_blocker_lifts_an_inherited_withhold(tmp_path: Path) -> None:
    _withhold(_run(tmp_path, "run-a"), blocker_run="run-blocker")
    _run(tmp_path, "run-b", resumed_from="run-a")
    assert measured_rev._withheld_paths(tmp_path, "run-b") == {PATH}
    blocker = _run(tmp_path, "run-blocker")
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

    (blocker / RUN_STAGE_FILE).write_text(json.dumps({"stage": "landed"}), encoding="utf-8")
    assert measured_rev._withheld_paths(tmp_path, "run-b") == frozenset()


def test_an_unreadable_predecessor_adds_nothing_and_own_dirs_are_read(tmp_path: Path) -> None:
    a = _run(tmp_path, "run-a")
    (a / rl.RUN_FILE).write_text("{broken", encoding="utf-8")
    _withhold(_run(tmp_path, "run-b", resumed_from="run-a"), "own.py")
    assert measured_rev._withheld_paths(tmp_path, "run-b") == {"own.py"}


def test_release_withhold_revise_accepts_an_inherited_path(tmp_path: Path) -> None:
    _withhold(_run(tmp_path, "run-a"))
    _run(tmp_path, "run-b", resumed_from="run-a")
    (tmp_path / ".git").mkdir()
    reply = rl._handler(
        {"run_id": "run-b", "release_withhold": [{"path": PATH, "reason": "fixed"}]}, repo_root=tmp_path
    )
    assert [e["path"] for e in reply.get("release_withhold", [])] == [PATH], reply
    assert measured_rev._withheld_paths(tmp_path, "run-b") == frozenset()
