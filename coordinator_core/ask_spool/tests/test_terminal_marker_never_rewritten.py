"""A terminal halt marker (landed, superseded, closed, accepted abandon) is never rewritten by the died_mid_stage or minted_never_launched reapers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ask_spool.tests.test_drain import _notices
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, write_run_stage_at
from coordinator_core.ops.dispatch_emit.minted_run import ABANDON_REASON

RUN_ID = "ask-20261215T100000-aaaaaa"
SESSION = "sess-term"

TERMINAL_MARKERS = {
    "landed": {"status": "landed", "halted": "landed", "reason": "landed at abc"},
    "superseded": {"status": "superseded", "reason": "superseded by a later run"},
    "closed": {"status": "closed", "reason": "closed by the EM"},
    "accepted_abandon": {"status": "halted", "halted": "abandoned", "reason": ABANDON_REASON},
}
NON_TERMINAL_MARKER = {"status": "halted", "halted": "abandoned", "reason": "a multi-ask child"}


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _run(root: Path, marker: dict) -> Path:
    rec = root / RECORD_DIR_ROOT / RUN_ID
    rec.mkdir(parents=True)
    write_run_stage_at(rec, "minted", session_id=SESSION)
    path = rec / halted_run.HALTED_FILE
    path.write_bytes((json.dumps(marker, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return path


def _halts(root: Path) -> list:
    return [n for n in _notices(root, SESSION) if n.get("status") == "halted"]


@pytest.mark.parametrize("kind", sorted(TERMINAL_MARKERS))
def test_died_mid_stage_halt_leaves_a_terminal_marker_byte_identical(tmp_path, kind):
    path = _run(tmp_path, TERMINAL_MARKERS[kind])
    before = path.read_bytes()
    assert halted_run.marker_is_terminal(path.parent) is True

    wrote = drain.halt_minted_without_dispatch(
        tmp_path, RUN_ID, SESSION, 600.0, cause="died mid stage", halted=drain.RUN_DIED_MID_STAGE
    )

    assert wrote is False
    assert path.read_bytes() == before
    assert _halts(tmp_path) == []


@pytest.mark.parametrize("kind", sorted(TERMINAL_MARKERS))
def test_close_never_launched_leaves_a_terminal_marker_byte_identical(tmp_path, kind):
    path = _run(tmp_path, TERMINAL_MARKERS[kind])
    before = path.read_bytes()

    assert drain._close_never_launched(tmp_path, RUN_ID, "never launched", bound_sizing=False) is False
    assert path.read_bytes() == before


def test_a_non_terminal_marker_is_still_rewritten_by_the_died_mid_stage_halt(tmp_path):
    path = _run(tmp_path, NON_TERMINAL_MARKER)
    assert halted_run.marker_is_terminal(path.parent) is False

    wrote = drain.halt_minted_without_dispatch(
        tmp_path, RUN_ID, SESSION, 600.0, cause="died mid stage", halted=drain.RUN_DIED_MID_STAGE
    )

    assert wrote is True
    marker = json.loads(path.read_text(encoding="utf-8"))
    assert marker["status"] == "halted" and marker["halted"] == drain.RUN_DIED_MID_STAGE
    assert marker["reason"] == "died mid stage"
    (halt,) = _halts(tmp_path)
    assert halt["run_id"] == RUN_ID


def test_a_non_terminal_marker_is_still_closed_never_launched(tmp_path):
    path = _run(tmp_path, NON_TERMINAL_MARKER)

    assert drain._close_never_launched(tmp_path, RUN_ID, "never launched", bound_sizing=False) is True
    marker = json.loads(path.read_text(encoding="utf-8"))
    assert marker["halted"] == drain.MINTED_NEVER_LAUNCHED


def test_an_absent_marker_is_still_halted(tmp_path):
    rec = tmp_path / RECORD_DIR_ROOT / RUN_ID
    rec.mkdir(parents=True)
    write_run_stage_at(rec, "minted", session_id=SESSION)
    assert halted_run.marker_is_terminal(rec) is False

    assert drain.halt_minted_without_dispatch(
        tmp_path, RUN_ID, SESSION, 600.0, cause="died mid stage", halted=drain.RUN_DIED_MID_STAGE
    ) is True
    assert json.loads((rec / halted_run.HALTED_FILE).read_text(encoding="utf-8"))["halted"] == drain.RUN_DIED_MID_STAGE
