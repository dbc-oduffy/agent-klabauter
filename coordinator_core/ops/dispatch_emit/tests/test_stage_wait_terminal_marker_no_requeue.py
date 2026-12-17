"""A stage-wait refire of a run whose halt marker is terminal (landed, superseded, closed, accepted abandon) retires the token and spools nothing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.minted_run import ABANDON_REASON

pytestmark = pytest.mark.complete

RUN_ID = "waiter"
SCRIPT = "scratch/warp/x.mjs"
SIZING = "state/sizings/x.yaml"

TERMINAL_MARKERS = {
    "landed": {"status": "landed", "reason": "landed at abc"},
    "superseded": {"status": "superseded", "reason": "superseded by a later run"},
    "closed": {"status": "closed", "reason": "closed by the EM"},
    "accepted_abandon": {"status": "halted", "halted": "abandoned", "reason": ABANDON_REASON},
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def spooled(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.ask_spool import record as spool

    calls: list = []
    monkeypatch.setattr(spool, "spool_ask", lambda *a, **k: calls.append(k.get("reason")))
    return calls


def _park(root: Path, marker: dict) -> Path:
    run_token.mint(root, RUN_ID, SCRIPT)
    stage_wait.park(root, RUN_ID, ["gone"], [], session_id="s1", sizing_rel=SIZING)
    rec = record_dir(root, RUN_ID)
    rec.mkdir(parents=True, exist_ok=True)
    path = rec / halted_run.HALTED_FILE
    path.write_bytes((json.dumps(marker, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return path


@pytest.mark.parametrize("kind", sorted(TERMINAL_MARKERS))
def test_refire_of_a_terminal_marker_returns_terminal_and_spools_nothing(repo, spooled, kind) -> None:
    path = _park(repo, TERMINAL_MARKERS[kind])
    before = path.read_bytes()

    outcome = run_token._refire_stage_waiter(repo, {"run_id": RUN_ID, "sizing_rel": SIZING, "session_id": "s1"})

    assert outcome == (run_token.REFIRE_LANDED if kind == "landed" else run_token.REFIRE_TERMINAL)
    assert spooled == []
    assert run_token._read_rec(repo, RUN_ID) is None
    assert path.read_bytes() == before


@pytest.mark.parametrize("kind", sorted(TERMINAL_MARKERS))
def test_resuming_a_terminal_waiter_stamps_no_refire(repo, spooled, kind) -> None:
    _park(repo, TERMINAL_MARKERS[kind])
    waiter = stage_wait.read(repo, RUN_ID)

    assert run_token._resume_stage_waiter(repo, waiter) is False

    assert spooled == []
    record = stage_wait.read(repo, RUN_ID)
    assert "resumed_by" not in record


def test_a_non_terminal_marker_still_refires(repo, spooled) -> None:
    _park(repo, {"status": "halted", "halted": "abandoned", "reason": "a multi-ask child"})

    outcome = run_token._refire_stage_waiter(repo, {"run_id": RUN_ID, "sizing_rel": SIZING, "session_id": "s1"})

    assert outcome == run_token.REFIRE_SPOOLED
    assert spooled == ["stage-wait: blocker ended"]


def test_an_absent_marker_still_refires(repo, spooled) -> None:
    run_token.mint(repo, RUN_ID, SCRIPT)
    stage_wait.park(repo, RUN_ID, ["gone"], [], session_id="s1", sizing_rel=SIZING)

    outcome = run_token._refire_stage_waiter(repo, {"run_id": RUN_ID, "sizing_rel": SIZING, "session_id": "s1"})

    assert outcome == run_token.REFIRE_SPOOLED
    assert spooled == ["stage-wait: blocker ended"]
