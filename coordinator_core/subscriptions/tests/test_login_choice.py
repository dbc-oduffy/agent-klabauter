"""`--login` for the launchers, run through the real program against scratch homes."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core.subscriptions import login_choice, program

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence,
              pytest.mark.skipif(program.target_here() is None, reason="no program for this platform")]


@pytest.fixture
def box(tmp_path, monkeypatch):
    """Two signed-in Codex logins, `main` 90% used and `work` 10% used, and a signed-out `third`."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    for name in ("CODEX_HOME", "GROK_HOME", "CODEX_APP_SERVER_SOCK"):
        # trap: taking away a variable that is not there leaves nothing to undo, and what the program sets then stays.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    homes = {"main": ".codex", "work": ".codex-work", "third": ".codex-third"}
    for name, home in homes.items():
        (tmp_path / home).mkdir()
        if name != "third":
            (tmp_path / home / "auth.json").write_text('{"tokens": {}}')
    data = tmp_path / "settings" / "subscriptions"
    data.mkdir(parents=True)
    now = datetime.now(timezone.utc)

    def stamp(at):
        return at.strftime("%Y-%m-%dT%H:%M:%SZ")

    def listed(default=None):
        logins = [{"name": n, "home": f"~/{h}"} for n, h in homes.items()]
        (data / "logins.json").write_text(json.dumps({"schema": 1, "families": {"codex": {"default": default, "logins": logins}}}))

    listed()
    (data / "latest.json").write_text(json.dumps({"schema": 1, "logins": [
        {"family": "codex", "login": n, "home": f"~/{homes[n]}", "error": None, "windows_read_at": stamp(now),
         "windows": [{"window": "weekly", "scope": None, "used_percent": used, "resets_at": stamp(now + timedelta(days=2))}]}
        for n, used in (("main", 90.0), ("work", 10.0))]}))
    monkeypatch.listed = listed
    return tmp_path, monkeypatch


def _codex_home():
    import os

    return os.environ.get("CODEX_HOME")


def test_a_launch_without_the_option_or_a_default_is_left_alone(box, capsys):
    assert login_choice.apply("codex", ["exec", "hi"], "w") == ["exec", "hi"]
    assert _codex_home() is None
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("argv", [["--login", "work", "exec", "hi"], ["exec", "--login=work", "hi"]])
def test_a_named_login_sets_its_home_and_leaves_the_rest_of_the_line(box, capsys, argv):
    assert login_choice.apply("codex", argv, "w") == ["exec", "hi"]
    assert _codex_home() == str(box[0] / ".codex-work")
    assert capsys.readouterr().err == "w: login work (asked for: 90% left)\n"


def test_auto_takes_the_login_with_most_left(box, capsys):
    login_choice.apply("codex", ["--login", "auto"], "w")
    assert _codex_home() == str(box[0] / ".codex-work")


def test_the_cli_s_own_login_unsets_the_variable_and_the_server_of_another_login(box):
    box[1].setenv("CODEX_HOME", str(box[0] / ".codex-work"))
    box[1].setenv("CODEX_APP_SERVER_SOCK", "/work.sock")
    login_choice.apply("codex", ["--login", "main"], "w")
    assert _codex_home() is None
    import os

    assert "CODEX_APP_SERVER_SOCK" not in os.environ


def test_the_default_applies_unless_the_caller_chose_a_home(box):
    box[1].listed("work")
    login_choice.apply("codex", [], "w")
    assert _codex_home() == str(box[0] / ".codex-work")
    box[1].setenv("CODEX_HOME", "/mine")
    login_choice.apply("codex", [], "w")
    assert _codex_home() == "/mine"


@pytest.mark.parametrize("asked, says", [("nobody", "has no login"), ("third", "is signed out; sign in once with")])
def test_a_named_login_that_cannot_be_used_stops_the_launch(box, asked, says):
    with pytest.raises(SystemExit, match=says):
        login_choice.apply("codex", ["--login", asked], "w")
    assert _codex_home() is None


def test_a_default_that_cannot_be_used_is_reported_and_the_launch_goes_on(box, capsys):
    box[1].listed("third")
    assert login_choice.apply("codex", ["x"], "w") == ["x"]
    assert "default login not used: codex login \"third\" is signed out" in capsys.readouterr().err


def test_a_missing_name_is_refused_and_a_prompt_is_not_read(box):
    for argv in (["--login"], ["--login="], ["--login", "--yolo"]):
        with pytest.raises(SystemExit, match="needs a login's name"):
            login_choice.apply("codex", argv, "w")
    assert login_choice.apply("codex", ["--", "--login", "work"], "w") == ["--", "--login", "work"]


def test_a_grok_home_without_the_plugin_gets_it_once(tmp_path, monkeypatch):
    from coordinator_core.install import host_install_grok as hig

    source = tmp_path / "plugin"
    (source / ".claude-plugin").mkdir(parents=True)
    (source / ".claude-plugin" / "plugin.json").write_text('{"name": "coordinator"}')
    home = tmp_path / "grok"
    (home / "installed-plugins").mkdir(parents=True)
    registry = home / "installed-plugins" / "registry.json"
    calls = []

    def reconcile(src):
        calls.append(src)
        registry.write_text(json.dumps({"repos": {"k": {"plugins": {"coordinator": {}}}}}))
        return hig.PluginApply(hig.PLUGIN_REGISTERED, "coordinator")

    monkeypatch.setattr(hig, "_enrolled_grok_source", lambda: source)
    monkeypatch.setattr(hig, "reconcile_plugin", reconcile)
    monkeypatch.delenv("GROK_HOME", raising=False)
    assert login_choice.ensure_grok_plugin() is None and calls == []
    monkeypatch.setenv("GROK_HOME", str(home))
    assert login_choice.ensure_grok_plugin() is None and calls == [source]
    assert login_choice.ensure_grok_plugin() is None and calls == [source]
