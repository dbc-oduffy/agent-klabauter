"""A minted, never-fired run whose owner session is not live does not hold stage-wait; a live owner inside the mint grace stays live."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import blocker_check, co_tenant_owner, run_token
from coordinator_core import warp_live

pytestmark = pytest.mark.complete

OWNER = "ask-20261214T130000-aa11bb"
SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "state" / "warp" / OWNER).mkdir(parents=True)
    run_token.mint(root, OWNER, "ask.mjs", session_id=SID)
    blocker_check._VERDICTS.clear()
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, o: False)
    return root


def _owner(monkeypatch: pytest.MonkeyPatch, exited: bool) -> None:
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, minted: exited)


def _eval(root: Path):
    return blocker_check.evaluate(root, {"kind": "run_end", "ref": OWNER})


def test_just_minted_run_with_dead_owner_is_not_live(repo, monkeypatch) -> None:
    _owner(monkeypatch, True)
    assert run_token.is_live(repo, OWNER)
    assert _eval(repo).state == "cleared"


def test_just_minted_run_with_live_owner_stays_live(repo, monkeypatch) -> None:
    _owner(monkeypatch, False)
    assert _eval(repo).state == "live"


def test_dead_owner_with_an_executing_workflow_stays_live(repo, monkeypatch) -> None:
    _owner(monkeypatch, True)
    monkeypatch.setattr(co_tenant_owner, "_workflow_executing", lambda r, o: True)
    assert _eval(repo).state == "live"


def test_dead_owner_with_a_fire_record_stays_live(repo, monkeypatch) -> None:
    _owner(monkeypatch, True)
    (repo / "state" / "warp" / OWNER / "run-stage.json").write_text(
        json.dumps({"stage": "minted", "fire_id": "fire-1"}), encoding="utf-8"
    )
    assert _eval(repo).state == "live"


def test_unreadable_owner_liveness_stays_live(repo, monkeypatch) -> None:
    def boom(sid, minted):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(warp_live, "_owner_exited", boom)
    assert _eval(repo).state == "live"


def test_dead_owner_with_a_progressed_stage_stays_live(repo, monkeypatch) -> None:
    _owner(monkeypatch, True)
    (repo / "state" / "warp" / OWNER / "run-stage.json").write_text(
        json.dumps({"stage": "stage-1"}), encoding="utf-8"
    )
    assert _eval(repo).state == "live"
