"""unlanded_ask: a run with an active run.hold is never auto-refired, is listed as held once, and its queued refire is cancelled."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import run_hold, unlanded_ask
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_unlanded_ask import (  # noqa: F401
    SIZING,
    _entries,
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


def _halted(repo: Path, now: float, tail: str = "aaaaaa") -> str:
    run = f"ask-{_stamp(now - 7200, tail)}"
    _run(repo, run, now=now, stage="halted", marker=HALT)
    return run


def _state(repo: Path) -> dict:
    return json.loads((repo / unlanded_ask.STATE_DIR / "state.json").read_text(encoding="utf-8"))


def test_a_held_run_is_never_refired_and_is_listed_as_held_once(repo) -> None:
    now = _now()
    run = _halted(repo, now)
    _hold(repo, run)

    first = unlanded_ask.tick(repo, now)
    unlanded_ask.reset()
    second = unlanded_ask.tick(repo, now + 120)

    assert [a["action"] for a in first] == ["held"]
    assert second == []
    assert _refires(repo) == []
    held = _state(repo)["sizings"][Path(SIZING).stem]["held"]
    assert held["run"] == run and held["holder"] == "sess-9" and held["release"] == "PM says go"


def test_clearing_the_hold_makes_the_run_eligible_again(repo) -> None:
    now = _now()
    run = _halted(repo, now)
    _hold(repo, run)
    unlanded_ask.tick(repo, now)
    assert _refires(repo) == []

    run_hold.clear_hold(record_dir(repo, run))
    unlanded_ask.reset()
    acts = unlanded_ask.tick(repo, now + 120)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]
    assert _refires(repo) == [run]


def _queued_refire(repo: Path, now: float) -> str:
    run = _halted(repo, now)
    unlanded_ask.tick(repo, now)
    assert _refires(repo) == [run]
    return run


def test_a_queued_refire_against_a_held_run_is_cancelled_and_recorded(repo) -> None:
    now = _now()
    run = _queued_refire(repo, now)
    _hold(repo, run)

    unlanded_ask.reset()
    acts = unlanded_ask.tick(repo, now + 120)

    assert [a["action"] for a in acts] == ["cancel-held", "held"]
    assert _refires(repo) == []
    record = _state(repo)["sizings"][Path(SIZING).stem]["refire_cancelled_held"]
    assert record["run"] == run and "sess-9" in record["reason"]


def test_a_queued_refire_that_may_have_started_is_never_cancelled_as_held(repo) -> None:
    now = _now()
    run = _queued_refire(repo, now)
    ((header, body),) = _entries(repo)
    (sid,) = spool.list_pending(str(repo))
    path = spool.entry_path(str(repo), sid)
    drain._rewrite(path, {**header, "fire_indeterminate": True}, json.dumps(body).encode("utf-8"))
    _hold(repo, run)

    unlanded_ask.reset()
    acts = unlanded_ask.tick(repo, now + 120)

    assert "cancel-held" not in [a["action"] for a in acts]
    assert spool.list_pending(str(repo)) == [sid]


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_hold_and_a_refire_leave_an_existing_synthesis_byte_identical(repo) -> None:
    now = _now()
    run = _halted(repo, now)
    synthesis = record_dir(repo, run) / "synthesis.md"
    synthesis.write_text("kept synthesis\n", encoding="utf-8")
    before = _sha(synthesis)
    _hold(repo, run)

    unlanded_ask.tick(repo, now)
    assert _refires(repo) == [] and _sha(synthesis) == before
    run_hold.clear_hold(record_dir(repo, run))
    unlanded_ask.reset()
    unlanded_ask.tick(repo, now + 120)

    assert _refires(repo) == [run]
    assert _sha(synthesis) == before


def _corrupt(root: Path, run_id: str, how: str) -> None:
    path = record_dir(root, run_id) / run_hold.HELD_FILE
    if how == "malformed-json":
        path.write_text("{not json", encoding="utf-8")
    elif how == "directory":
        path.mkdir()
    else:
        path.write_bytes(b'{"holder_session": "\xff\xfe"}')


@pytest.mark.parametrize("how", ["malformed-json", "directory", "invalid-utf8"])
def test_an_unreadable_hold_blocks_the_refire_records_once_and_retries_on_the_next_sweep(repo, how) -> None:
    now = _now()
    run = _halted(repo, now)
    _corrupt(repo, run, how)

    first = unlanded_ask.tick(repo, now)
    unlanded_ask.reset()
    second = unlanded_ask.tick(repo, now + 120)

    assert [a["action"] for a in first] == [unlanded_ask.HOLD_UNREADABLE] and second == []
    assert _refires(repo) == []
    state = _state(repo)
    assert state["sizings"][Path(SIZING).stem]["hold_unreadable"]["run"] == run
    assert run not in state.get("settled", {})

    path = record_dir(repo, run) / run_hold.HELD_FILE
    path.rmdir() if how == "directory" else path.unlink()
    unlanded_ask.reset()
    acts = unlanded_ask.tick(repo, now + 240)

    assert [(a["action"], a["run_id"]) for a in acts] == [("refire", run)]
    assert "hold_unreadable" not in _state(repo)["sizings"][Path(SIZING).stem]


def test_an_unreadable_hold_never_cancels_a_queued_refire(repo) -> None:
    now = _now()
    run = _queued_refire(repo, now)
    _corrupt(repo, run, "malformed-json")

    unlanded_ask.reset()
    acts = unlanded_ask.tick(repo, now + 120)

    assert "cancel-held" not in [a["action"] for a in acts]
    assert len(spool.list_pending(str(repo))) == 1


def test_an_absent_hold_file_allows_the_refire(repo) -> None:
    now = _now()
    run = _halted(repo, now)

    assert [a["action"] for a in unlanded_ask.tick(repo, now)] == ["refire"]
    assert _refires(repo) == [run]
