"""auto_claim.claim_if_seat_name claims the seat for a seat-named session from its Grok summary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.group_em import auto_claim, human_entry, nomination

SID = "01a26798-8b03-7e83-a5b6-64e7095c013c"
HOME_DIR = "/the/group-em-home"


@pytest.fixture
def grok_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "grok"
    monkeypatch.setenv("GROK_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(human_entry, "_in_home", lambda cwd: cwd.startswith(HOME_DIR))
    return home


def _summary(grok_home: Path, cwd: str = HOME_DIR, sid: str = SID, **over) -> Path:
    directory = grok_home / "sessions" / "%2Fthe%2Fgroup-em-home" / sid
    directory.mkdir(parents=True, exist_ok=True)
    body = {"info": {"id": sid, "cwd": cwd}, "created_at": "2026-12-12T00:00:00Z", "agent_name": "grok-build-plan"}
    body.update(over)
    path = directory / "summary.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _claim(tmp_path: Path, name: str | None, sid: str = SID) -> dict:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    return auto_claim.claim_if_seat_name(name, sid, str(repo), directory=tmp_path / "state")


def test_seat_named_grok_session_writes_the_holder_with_its_peer_name(grok_home, tmp_path: Path) -> None:
    _summary(grok_home)
    result = _claim(tmp_path, "grok-group-em")
    assert result == {"claimed": True, "reason": "claimed"}
    holder = nomination.box_holder(tmp_path / "state")
    assert holder["session_id"] == SID
    assert holder["peer_name"] == "grok-group-em"
    assert (tmp_path / "state" / "box" / "holder.json").is_file()


def test_reclaim_by_the_holder_reports_already_held(grok_home, tmp_path: Path) -> None:
    _summary(grok_home)
    _claim(tmp_path, "grok-group-em")
    assert _claim(tmp_path, "grok-group-em") == {"claimed": True, "reason": "already-held"}


@pytest.mark.parametrize("name", ["group-em-assistant", "Group-EM-Assistant", "grok-coordinator-3", "", None, 7])
def test_non_seat_name_and_teammate_name_write_nothing(grok_home, tmp_path: Path, name) -> None:
    _summary(grok_home)
    assert _claim(tmp_path, name) == {"claimed": False, "reason": "not-seat-name"}
    assert not (tmp_path / "state" / "box" / "holder.json").exists()


@pytest.mark.parametrize(
    "summary",
    [
        {"cwd": "/elsewhere"},
        {"session_kind": "headless"},
        {"session_kind": "subagent"},
    ],
    ids=["outside-home", "headless", "subagent"],
)
def test_refuting_session_record_is_a_reason_never_a_raise_and_writes_nothing(
    grok_home, tmp_path: Path, summary: dict
) -> None:
    _summary(grok_home, **summary)
    result = _claim(tmp_path, "grok-group-em")
    assert result["claimed"] is False
    assert result["reason"].startswith("refused: NotHumanEnteredError")
    assert not (tmp_path / "state" / "box" / "holder.json").exists()


def test_bad_session_id_is_a_reason(grok_home, tmp_path: Path) -> None:
    assert _claim(tmp_path, "grok-group-em", sid="../x") == {"claimed": False, "reason": "bad-session-id"}


def test_unexpected_failure_never_raises(grok_home, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(nomination, "claim", boom)
    result = _claim(tmp_path, "grok-group-em")
    assert result["claimed"] is False
    assert "disk gone" in result["reason"]
