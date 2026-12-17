"""A refired successor run keeps its predecessor chain's credit_chunks and accept_partial rulings."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import emit, run_accept_partial, run_credit
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

FIRST = "warp-2026-12-10-xs-minimal-route-20261210T144234-9701c3"
MIDDLE = "warp-2026-12-10-xs-minimal-route-20261210T172027-09ffc0"
LAST = "warp-2026-12-10-xs-minimal-route-20261210T172848-e22e5b"


def _run(root: Path, run_id: str, resumed_from: str | None) -> Path:
    rdir = record_dir(root, run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / "run.json").write_text(json.dumps({"resumed_from": resumed_from} if resumed_from else {}), encoding="utf-8")
    return rdir


def _chain(root: Path) -> tuple:
    first, middle, last = _run(root, FIRST, None), _run(root, MIDDLE, FIRST), _run(root, LAST, MIDDLE)
    return first, middle, last


def test_credit_recorded_on_a_predecessor_is_read_for_the_successor(tmp_path: Path) -> None:
    _first, middle, last = _chain(tmp_path)
    run_credit.record(middle, [{"chunk": "C1", "evidence": "tests pass"}], "2026-12-10T17:00:00Z")

    assert run_credit.read([last]) == {}
    assert run_credit.read_chain(tmp_path, LAST) == {"C1": "tests pass"}


def test_the_nearest_run_wins_a_credit_and_a_run_outside_the_chain_adds_none(tmp_path: Path) -> None:
    first, middle, last = _chain(tmp_path)
    other = _run(tmp_path, "warp-2026-12-10-other-20261210T100000-abcdef", None)
    run_credit.record(first, [{"chunk": "C1", "evidence": "old"}], "2026-12-10T10:00:00Z")
    run_credit.record(last, [{"chunk": "C1", "evidence": "new"}], "2026-12-10T18:00:00Z")
    run_credit.record(other, [{"chunk": "C9", "evidence": "stray"}], "2026-12-10T10:00:00Z")

    assert run_credit.read_chain(tmp_path, LAST) == {"C1": "new"}
    assert run_credit.read_chain(tmp_path, MIDDLE) == {"C1": "old"}


def test_accept_partial_recorded_on_a_predecessor_seeds_the_successor_emit(tmp_path: Path) -> None:
    _first, middle, _last = _chain(tmp_path)
    run_accept_partial.record(middle, [{"chunk": "C2", "reason": "C1 delivered the dependency"}], "2026-12-10T17:00:00Z")

    seed = emit._accepted_seed(None, tmp_path, LAST, "plan text")

    assert seed == {"C2": "C1 delivered the dependency"}


def test_a_run_with_no_chain_seeds_only_its_own_accept_partial(tmp_path: Path) -> None:
    solo = _run(tmp_path, LAST, None)
    run_accept_partial.record(solo, [{"chunk": "C3", "reason": "own"}], "2026-12-10T17:00:00Z")

    assert emit._accepted_seed(None, tmp_path, LAST, "plan text") == {"C3": "own"}
