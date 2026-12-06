"""strip_status_line: removes a coordinator statusLine from settings.json, leaves a foreign one."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.install import uninstall_legs
from coordinator_core.install.uninstall_statusline import strip_status_line


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    return tmp_path


def _write(home: Path, doc: object) -> Path:
    path = home / ".claude" / "settings.json"
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "command",
    [
        "{home}/.agent-coordinator-settings/bin/statusline",
        "~/.agent-coordinator-settings/bin/statusline",
        "{home}/.coordinator-claude-settings/bin/statusline",
    ],
)
def test_settings_home_status_line_is_removed_and_siblings_kept(
    home: Path, command: str, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(
        home,
        {"model": "opus", "statusLine": {"type": "command", "command": command.format(home=home)}, "hooks": {"Stop": []}},
    )
    assert strip_status_line() is True
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert "statusLine" not in doc
    assert doc == {"model": "opus", "hooks": {"Stop": []}}
    assert "statusLine.command under the settings home" in capsys.readouterr().out


def test_foreign_status_line_is_left_alone_and_reported(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    original = {"statusLine": {"type": "command", "command": "/usr/local/bin/my-own-line --fancy"}}
    path = _write(home, original)
    before = path.read_text(encoding="utf-8")
    assert strip_status_line() is True
    assert path.read_text(encoding="utf-8") == before
    out = capsys.readouterr().out
    assert "deliberately-not-reversed (1)" in out
    assert "foreign statusLine" in out


def test_status_line_without_a_command_is_left_alone(home: Path) -> None:
    path = _write(home, {"statusLine": "plain"})
    before = path.read_text(encoding="utf-8")
    assert strip_status_line() is True
    assert path.read_text(encoding="utf-8") == before


def test_idempotent_and_absent_cases(home: Path) -> None:
    assert strip_status_line() is True
    path = _write(home, {"model": "opus"})
    before = path.read_text(encoding="utf-8")
    assert strip_status_line() is True
    assert path.read_text(encoding="utf-8") == before
    path.write_text(
        json.dumps({"statusLine": {"command": "~/.agent-coordinator-settings/bin/statusline"}}), encoding="utf-8"
    )
    assert strip_status_line() is True
    assert strip_status_line() is True
    assert "statusLine" not in json.loads(path.read_text(encoding="utf-8"))


def test_unparseable_settings_fails_loud_and_is_untouched(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = home / ".claude" / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    assert strip_status_line() is False
    assert path.read_text(encoding="utf-8") == "{not json"
    assert "cannot read" in capsys.readouterr().err


def test_leg_is_registered_for_full_remove_only() -> None:
    (spec,) = [s for s in uninstall_legs.FULL_REMOVE_LEGS if s.name == "strip-status-line"]
    assert spec.modes == ("full-remove",)
    assert uninstall_legs._resolve_leg(spec) is strip_status_line
