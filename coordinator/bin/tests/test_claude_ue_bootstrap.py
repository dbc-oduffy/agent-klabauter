"""claude-ue-bootstrap enables the coordinator marketplace's `game-dev` only where that marketplace ships it."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_CLI_PATH = Path(__file__).resolve().parents[1] / "claude-ue-bootstrap.py"
_spec = importlib.util.spec_from_file_location("claude_ue_bootstrap", _CLI_PATH)
_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_cli)


def _register_marketplace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, *plugins: str) -> None:
    config_dir = tmp_path / "claude-config"
    location = config_dir / "plugins" / "marketplaces" / name
    (location / ".claude-plugin").mkdir(parents=True)
    (location / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({"name": name, "plugins": [{"name": p} for p in plugins]}), encoding="utf-8"
    )
    (config_dir / "plugins" / "known_marketplaces.json").write_text(
        json.dumps({name: {"installLocation": str(location)}}), encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))


def _enabled(project: Path) -> dict:
    return json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))["enabledPlugins"]


def test_no_game_dev_key_for_a_coordinator_marketplace_that_ships_none(tmp_path, monkeypatch):
    _register_marketplace(monkeypatch, tmp_path, "agent-coordinator", "coordinator")
    project = tmp_path / "project"
    project.mkdir()

    changed, _message = _cli.bootstrap(str(project))

    assert changed is True
    assert _enabled(project) == _cli.ENABLED_PLUGINS
    assert not any(key.endswith(("@coordinator-claude", "@agent-coordinator")) for key in _enabled(project))


def test_game_dev_key_of_the_registered_coordinator_marketplace_is_merged(tmp_path, monkeypatch):
    _register_marketplace(monkeypatch, tmp_path, "my-coordinator", "coordinator", "game-dev")
    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": dict(_cli.ENABLED_PLUGINS, **{"foo@bar": False})}), encoding="utf-8"
    )

    changed, _message = _cli.bootstrap(str(project))

    assert changed is True
    assert _enabled(project) == {**_cli.ENABLED_PLUGINS, "foo@bar": False, "game-dev@my-coordinator": True}
    assert _cli.bootstrap(str(project))[0] is False
