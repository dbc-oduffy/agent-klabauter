"""The recovery gate of a drain-minted refire never reads its own supersede of the predecessor as a stop (a0f2a7 never fired)."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

PREDECESSOR = "warp-2026-12-17-x-aaaaaa-20261217T130817-90e60a"
SUCCESSOR = "warp-2026-12-17-x-aaaaaa-20261218T091043-a0f2a7"
SIZING = "state/sizings/x.yaml"


def _superseded_predecessor(root, successor):
    marker = record_dir(root, PREDECESSOR) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({
        "status": "superseded", "halted": "wall_timeout",
        "superseded_evidence": {"kind": "superseded-by-refire", "successor": successor},
    }), encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def test_a_predecessor_superseded_by_this_mint_is_no_stop(tmp_path):
    _superseded_predecessor(tmp_path, SUCCESSOR)
    got = drain.recovery_obstruction(tmp_path, PREDECESSOR, SIZING, successor=SUCCESSOR)
    assert got != ("terminal", "superseded")
    assert drain._predecessor_terminal(tmp_path, PREDECESSOR, 0.0, SUCCESSOR) is None


def test_a_predecessor_superseded_by_another_run_still_stops(tmp_path):
    _superseded_predecessor(tmp_path, "warp-2026-12-17-x-aaaaaa-20261218T114845-eb19bc")
    assert drain.recovery_obstruction(tmp_path, PREDECESSOR, SIZING, successor=SUCCESSOR) == ("terminal", "superseded")
