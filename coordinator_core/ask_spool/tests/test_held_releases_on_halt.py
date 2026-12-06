"""A held spool entry behind a `run_end` blocker releases when the ref run is halted, not only when it lands."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import held, record
from coordinator_core.ops.dispatch_emit import run_token

pytestmark = pytest.mark.complete

OWNER = "ask-20261123T084702-0bac9d"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _payload() -> dict:
    return {
        "session_id": "s1", "tool_use_id": "tu1", "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": "state/sizings/a.yaml"}},
    }


def _mark(root: Path, status: str, run_id: str = OWNER) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")


def _live(root: Path, run_id: str = OWNER) -> None:
    token = run_token.mint(root, run_id, "o.mjs", marker=True, session_id=f"sess-{run_id}")
    assert run_token.escrow(root, run_id, token)


def _state(repo: Path, sid: str) -> str:
    return held.evaluate(repo, record.read_entry(record.entry_path(str(repo), sid))[0])


def test_entry_behind_a_run_with_no_marker_stays_held(repo) -> None:
    _live(repo)
    sid = held.hold(repo, _payload(), [OWNER], session_id="s1", now=1000.0)
    assert _state(repo, sid) == held.HELD


@pytest.mark.parametrize("status", ["halted", "superseded"])
def test_entry_behind_a_halted_run_is_ready(repo, status: str) -> None:
    _live(repo)
    sid = held.hold(repo, _payload(), [OWNER], session_id="s1", now=1000.0)
    _mark(repo, status)
    assert _state(repo, sid) == held.READY


def test_entry_behind_a_resumed_run_stays_held(repo) -> None:
    _live(repo)
    sid = held.hold(repo, _payload(), [OWNER], session_id="s1", now=1000.0)
    _mark(repo, "resumed")
    assert _state(repo, sid) == held.HELD


def test_one_halted_blocker_does_not_release_a_second_live_one(repo) -> None:
    _live(repo)
    _live(repo, "ask-20261123T084703-111111")
    sid = held.hold(repo, _payload(), [OWNER, "ask-20261123T084703-111111"], session_id="s1", now=1000.0)
    _mark(repo, "halted")
    assert _state(repo, sid) == held.HELD
