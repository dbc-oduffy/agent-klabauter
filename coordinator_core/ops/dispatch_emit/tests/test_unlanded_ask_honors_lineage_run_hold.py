"""unlanded_ask and the drain's recovery_obstruction: a run whose lineage holds a held (or unreadable-hold) member is never refired."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit import run_hold, unlanded_ask
from coordinator_core.ops.dispatch_emit.ask_contract import LINEAGE_KEYS, record_dir
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import (  # noqa: F401
    SIZING,
    _now,
    _refires,
    _run,
    _stamp,
    mail,
    repo,
)

pytestmark = pytest.mark.complete

HALT = {"status": "halted", "halted": "minted_without_dispatch", "reason": "never dispatched"}


def _hold(root: Path, run_id: str) -> None:
    run_hold.write_hold(
        record_dir(root, run_id),
        run_hold.HeldRun(holder_session="sess-9", pm_turn_ref="turn-4", release_condition="PM says go", held_at="2026-12-09T00:00:00Z"),
    )


def _ancestor(repo: Path, now: float, **links: str) -> str:
    run = f"ask-{_stamp(now - 9000, 'bbbbbb')}"
    _run(repo, run, now=now, stage=None, sizing=None, extra_run=links)
    return run


def _child(repo: Path, now: float, **links: str) -> str:
    run = f"ask-{_stamp(now - 7200, 'aaaaaa')}"
    _run(repo, run, now=now, stage="halted", marker=HALT, extra_run=links)
    return run


@pytest.mark.parametrize("key", LINEAGE_KEYS)
def test_a_run_with_a_held_ancestor_is_never_refired_and_is_listed_as_held(repo, key) -> None:
    now = _now()
    ancestor = _ancestor(repo, now)
    _hold(repo, ancestor)
    _child(repo, now, **{key: ancestor})

    acts = unlanded_ask.tick(repo, now)

    assert "refire" not in [a["action"] for a in acts]
    assert unlanded_ask.HELD in [a["action"] for a in acts]
    assert _refires(repo) == []


def test_a_held_grandparent_blocks_and_clearing_it_releases_the_refire(repo) -> None:
    now = _now()
    grand = _ancestor(repo, now)
    _hold(repo, grand)
    parent = f"ask-{_stamp(now - 8000, 'cccccc')}"
    _run(repo, parent, now=now, stage=None, sizing=None, extra_run={"resumed_from": grand})
    child = _child(repo, now, resumed_from=parent)

    unlanded_ask.tick(repo, now)
    assert _refires(repo) == []

    run_hold.clear_hold(record_dir(repo, grand))
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 120)

    assert _refires(repo) == [child]


def test_an_unreadable_ancestor_hold_blocks_the_refire(repo) -> None:
    now = _now()
    ancestor = _ancestor(repo, now)
    (record_dir(repo, ancestor) / run_hold.HELD_FILE).write_text("{not json", encoding="utf-8")
    _child(repo, now, resumed_from=ancestor)

    acts = unlanded_ask.tick(repo, now)

    assert [a["action"] for a in acts] == [unlanded_ask.HOLD_UNREADABLE]
    assert _refires(repo) == []


def test_an_unheld_lineage_and_a_lineage_cycle_still_refire(repo) -> None:
    now = _now()
    ancestor = _ancestor(repo, now)
    child = _child(repo, now, resumed_from=ancestor)
    (record_dir(repo, ancestor) / "run.json").write_text(json.dumps({"chain_parent": child}), encoding="utf-8")

    unlanded_ask.tick(repo, now)

    assert _refires(repo) == [child]


def test_recovery_obstruction_reports_a_held_lineage_member_as_held(repo) -> None:
    now = _now()
    ancestor = _ancestor(repo, now)
    _hold(repo, ancestor)
    child = _child(repo, now, resumed_from=ancestor)

    kind, detail = drain.recovery_obstruction(repo, child, SIZING)

    assert kind == drain.HELD_KIND and "sess-9" in detail


def test_recovery_obstruction_reports_an_unreadable_lineage_hold_as_a_retryable_wait(repo) -> None:
    now = _now()
    ancestor = _ancestor(repo, now)
    (record_dir(repo, ancestor) / run_hold.HELD_FILE).write_text("{not json", encoding="utf-8")
    child = _child(repo, now, resumed_from=ancestor)

    kind, _ = drain.recovery_obstruction(repo, child, SIZING)

    assert kind == drain.HOLD_UNREADABLE_KIND
