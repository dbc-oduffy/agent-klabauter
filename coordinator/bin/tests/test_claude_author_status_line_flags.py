"""The launcher empties the `statusLine` command only when it is our own; a user's own line is never touched."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_BIN_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def launcher():
    spec = importlib.util.spec_from_file_location("_claude_author_status_line", _BIN_DIR / "claude-author.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Box:
    """A settings home, a user config folder, a project (the cwd) and a plugin whose module draws the line."""

    def __init__(self, tmp: Path) -> None:
        self.home, self.user, self.project = tmp / "home", tmp / "user", tmp / "project"
        self.plugin = tmp / "clone" / "coordinator"
        for name in ("watch", "module"):
            folder = tmp / "clone" / "hooks-module" / name
            _json(folder / ".claude-plugin" / "plugin.json", {"name": f"mod-{name}"})
            _text(folder / "hooks" / "register.ts", 'ask("hooks.status_line")' if name == "module" else "")
        self.project.mkdir()
        self.ours = f'"{(self.home / "bin" / "statusline").as_posix()}" claude'
        self.off = self.home / "state" / "status-line-off.json"
        _text(self.home / "bin" / "door.engine-root.txt", str(_BIN_DIR.parents[1]))

    def user_settings(self, **doc) -> None:
        _json(self.user / "settings.json", doc)

    def project_settings(self, name: str = "settings.json", **doc) -> None:
        _json(self.project / ".claude" / name, doc)


def _text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _json(path: Path, doc: dict) -> None:
    _text(path, json.dumps(doc))


def _line(command: str) -> dict:
    return {"type": "command", "command": command}


@pytest.fixture
def box(tmp_path, monkeypatch):
    made = Box(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(made.home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(made.user))
    monkeypatch.delenv("COORDINATOR_DOOR_ENGINE_ROOT", raising=False)
    monkeypatch.chdir(made.project)
    made.user_settings(statusLine=_line(made.ours))
    return made


@pytest.mark.parametrize("before", ["", "exec "])
def test_our_own_command_is_emptied(box, launcher, before):
    box.user_settings(statusLine=_line(before + box.ours))
    assert launcher._status_line_flags(str(box.plugin), []) == ["--settings", str(box.off)]
    assert json.loads(box.off.read_text(encoding="utf-8")) == {"statusLine": _line("")}


@pytest.mark.parametrize("command", [
    "~/my-line.sh", "statusline", "/usr/local/bin/statusline claude", "{ours} | tee log", "{ours} --theme dark", "", "exec ",
    "exec ~/my-line.sh", "exec {ours} --theme dark",
])
def test_a_users_own_command_is_left_alone(box, launcher, command):
    box.user_settings(statusLine=_line(command.replace("{ours}", box.ours)))
    assert launcher._status_line_flags(str(box.plugin), []) == []
    assert not box.off.exists()


@pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
def test_a_project_setting_decides_over_the_users(box, launcher, name):
    box.project_settings(name, statusLine=_line("./project-line"))
    assert launcher._status_line_flags(str(box.plugin), []) == []


def test_our_command_in_the_project_decides_over_a_users_own(box, launcher):
    box.user_settings(statusLine=_line("~/my-line.sh"))
    box.project_settings(statusLine=_line(box.ours))
    assert launcher._status_line_flags(str(box.plugin), []) == ["--settings", str(box.off)]


@pytest.mark.parametrize("args", [
    ["--settings", "mine.json"], ["--settings=mine.json"], ["--setting-sources", "user"], ["--bare"], ["-w"],
])
def test_a_callers_own_settings_flag_is_left_alone(box, launcher, args):
    assert launcher._status_line_flags(str(box.plugin), args) == []


@pytest.mark.parametrize("switch", [{"enabledPlugins": {"mod-module@inline": False}}, {"disableAllHooks": True}])
@pytest.mark.parametrize("where", ["user", "project"])
def test_a_switched_off_module_keeps_the_command(box, launcher, switch, where):
    if where == "user":
        box.user_settings(statusLine=_line(box.ours), **switch)
    else:
        box.project_settings(**switch)
    assert launcher._status_line_flags(str(box.plugin), []) == []


def test_an_unreadable_project_file_keeps_the_command(box, launcher):
    _text(box.project / ".claude" / "settings.json", "{")
    assert launcher._status_line_flags(str(box.plugin), []) == []


def test_an_engine_that_does_not_answer_keeps_the_command(box, launcher, tmp_path):
    _text(tmp_path / "old" / "coordinator" / "bin" / "hook-run.py", "")
    _text(box.home / "bin" / "door.engine-root.txt", str(tmp_path / "old"))
    assert launcher._status_line_flags(str(box.plugin), []) == []


def test_a_dry_run_writes_nothing(box, launcher):
    assert launcher._status_line_flags(str(box.plugin), [], write=False) == ["--settings", str(box.off)]
    assert not box.off.exists()
