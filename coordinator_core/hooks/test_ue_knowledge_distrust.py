"""
Tests for coordinator_core.hooks.ue_knowledge_distrust._run_bootstrap --
the C5 native-Python Port of: claude-ue-bootstrap.sh (DoE 4518ca1a,
2026-07-21)'s settings.json write/merge logic (retires the bash subprocess
spawn on this session-hot-path hook; see module docstring).

Spec backlink: pln-agent-klabauter-pure-python-shop-retire-0f8aee id: C5
"""
from __future__ import annotations

import json
import subprocess

from coordinator_core.hooks import ue_knowledge_distrust as mod
from pathlib import Path
import pytest


@pytest.fixture(autouse=True)
def _isolated_config_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude-config")))


def test_fast_path_writes_fresh_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No existing settings.json: writes it fresh with every bootstrap key true."""
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    ok, message = mod._run_bootstrap("unused-plugin-root", str(tmp_path))

    assert ok is True
    assert "wrote UE override" in message
    settings_path = tmp_path / ".claude" / "settings.json"
    assert settings_path.is_file()
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    for key in mod._BOOTSTRAP_KEYS:
        assert data["enabledPlugins"][key] is True


def test_merge_path_preserves_unrelated_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing settings.json with unrelated keys: merges bootstrap keys in,
    leaves everything else untouched."""
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(
        json.dumps({"someOtherKey": "keep-me", "enabledPlugins": {"foo@bar": True}}),
        encoding="utf-8",
    )

    ok, message = mod._run_bootstrap("unused-plugin-root", str(tmp_path))

    assert ok is True
    assert "merged UE override" in message
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    assert data["someOtherKey"] == "keep-me"
    assert data["enabledPlugins"]["foo@bar"] is True
    for key in mod._BOOTSTRAP_KEYS:
        assert data["enabledPlugins"][key] is True


def test_merge_path_noop_when_already_true(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """All bootstrap keys already true: no write, no-change message."""
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(
        json.dumps({"enabledPlugins": {key: True for key in mod._BOOTSTRAP_KEYS}}),
        encoding="utf-8",
    )
    before = settings_path.stat().st_mtime_ns

    ok, message = mod._run_bootstrap("unused-plugin-root", str(tmp_path))

    assert ok is True
    assert "already carries UE override" in message
    assert settings_path.stat().st_mtime_ns == before


def test_malformed_settings_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unparseable settings.json: returns ok=False with a diagnostic message,
    never raises -- matches the bash oracle's fail-open-and-silent contract
    from the calling hook's perspective."""
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir()
    settings_path = claude_dir / "settings.json"
    settings_path.write_text("{ not valid json", encoding="utf-8")

    ok, message = mod._run_bootstrap("unused-plugin-root", str(tmp_path))

    assert ok is False
    assert "ERROR" in message


def test_mkdir_failure_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """mkdir() raising OSError must fail open
    (ok=False, ERROR-prefixed message), never raise, matching the malformed-
    JSON test's shape."""
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    def _raise_mkdir(*args, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(mod.Path, "mkdir", _raise_mkdir)

    ok, message = mod._run_bootstrap("unused-plugin-root", str(tmp_path))

    assert ok is False
    assert message.startswith("ERROR")


def test_write_failure_fails_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """write_text() raising OSError on the
    fresh-write path must fail open (ok=False, ERROR-prefixed message)."""
    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)

    def _raise_write_text(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(mod.Path, "write_text", _raise_write_text)

    ok, message = mod._run_bootstrap("unused-plugin-root", str(tmp_path))

    assert ok is False
    assert message.startswith("ERROR")


def test_fixture_only_uproject_is_silent(tmp_path: Path) -> None:
    fixture = tmp_path / "tests" / "fixtures" / "polyglot"
    fixture.mkdir(parents=True)
    (fixture / "Foo.uproject").write_text("{}", encoding="utf-8")

    result = mod.run(str(tmp_path), "unused")

    assert result.banner == ""
    assert result.stderr_lines == []
    assert not (tmp_path / ".claude" / "settings.json").exists()


def test_declared_unreal_without_a_uproject_banners_under_the_repo_name(tmp_path: Path) -> None:
    repo = tmp_path / "example-game-repo-like"
    repo.mkdir()
    (repo / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")

    assert "UE PROJECT DETECTED (example-game-repo-like)" in mod.run(str(repo), "unused").banner


def test_declared_non_ue_suppresses_banner_and_write(tmp_path: Path) -> None:
    (tmp_path / "Game.uproject").write_text("{}", encoding="utf-8")
    (tmp_path / "coordinator.local.md").write_text("---\nproject_type: general\n---\n", encoding="utf-8")

    result = mod.run(str(tmp_path), "unused")

    assert result.banner == "" and result.stderr_lines == []
    assert not (tmp_path / ".claude").exists()


def test_uproject_below_the_root_is_silent(tmp_path: Path) -> None:
    (tmp_path / "Game").mkdir()
    (tmp_path / "Game" / "Game.uproject").write_text("{}", encoding="utf-8")

    result = mod.run(str(tmp_path), "unused")

    assert result.banner == "" and result.stderr_lines == []
    assert not (tmp_path / ".claude").exists()


def test_root_uproject_undeclared_still_banners(tmp_path: Path) -> None:
    (tmp_path / "Game.uproject").write_text("{}", encoding="utf-8")

    result = mod.run(str(tmp_path), "unused")

    assert "UE PROJECT DETECTED (Game)" in result.banner


def _forbid_subprocess(*args, **kwargs):
    """Fail loud if the port ever regresses to spawning a subprocess -- the
    whole point of C5 is that _run_bootstrap no longer shells out at all."""
    raise AssertionError("_run_bootstrap must not spawn a subprocess (C5 native port)")


def _register_marketplace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, *plugins: str) -> None:
    config_dir = tmp_path / "claude-config-registered"
    location = config_dir / "plugins" / "marketplaces" / name
    (location / ".claude-plugin").mkdir(parents=True)
    (location / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": name, "plugins": [{"name": p} for p in plugins]}), encoding="utf-8"
    )
    (config_dir / "plugins" / "known_marketplaces.json").write_text(
        json.dumps({name: {"installLocation": str(location)}}), encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))


def test_bootstrap_enables_no_game_dev_key_the_coordinator_marketplace_does_not_ship(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register_marketplace(monkeypatch, tmp_path, "agent-coordinator", "coordinator")
    project = tmp_path / "project"
    project.mkdir()

    ok, _message = mod._run_bootstrap("unused-plugin-root", str(project))

    enabled = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))["enabledPlugins"]
    assert ok is True
    assert sorted(enabled) == sorted(mod._BOOTSTRAP_KEYS)
    assert not any(key.endswith(("@coordinator-claude", "@agent-coordinator")) for key in enabled)


def test_bootstrap_enables_the_game_dev_key_of_the_registered_coordinator_marketplace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _register_marketplace(monkeypatch, tmp_path, "my-coordinator", "coordinator", "game-dev")
    project = tmp_path / "project"
    project.mkdir()

    ok, _message = mod._run_bootstrap("unused-plugin-root", str(project))

    enabled = json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))["enabledPlugins"]
    assert ok is True
    assert sorted(enabled) == sorted((*mod._BOOTSTRAP_KEYS, "game-dev@my-coordinator"))

    ok, message = mod._run_bootstrap("unused-plugin-root", str(project))
    assert ok is True
    assert "already carries UE override" in message
