"""hook_registrations: which sources are read, how commands expand, and which heads count as interpreters."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import hook_registrations
from coordinator_core.hook_registrations import (
    Registration,
    SourceError,
    interpreter_call,
    iter_registrations,
    lookup,
    starts_interpreter,
)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_registrations, "managed_settings_dir", lambda: tmp_path / "managed")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(hook_registrations, "_cache", {})


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def _hooks(*entries, event="PreToolUse", matcher="Bash"):
    return {event: [{"matcher": matcher, "hooks": [{"type": "command", **e} for e in entries]}]}


def _plugin(home: Path, key: str, enabled: bool = True, scope: str = "user", project: Path | None = None) -> Path:
    root = home / "plugins" / "cache" / key.replace("@", "-")
    _write(root / ".claude-plugin" / "plugin.json", {"name": key.partition("@")[0]})
    _write(root / "hooks" / "hooks.json", {"hooks": _hooks({"command": "python3 ${CLAUDE_PLUGIN_ROOT}/h.py"})})
    listing = home / "plugins" / "installed_plugins.json"
    data = json.loads(listing.read_text(encoding="utf-8")) if listing.exists() else {"plugins": {}}
    entry = {"scope": scope, "installPath": str(root)}
    if project is not None:
        entry["projectPath"] = str(project)
    data["plugins"][key] = [entry]
    _write(listing, data)
    settings = home / "settings.json"
    current = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
    current.setdefault("enabledPlugins", {})[key] = enabled
    _write(settings, current)
    return root


@pytest.fixture
def dirs(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    return home, project


def test_reads_every_source_and_expands_variables(dirs):
    home, project = dirs
    root = _plugin(home, "a@m")
    _write(home / "settings.local.json", {"hooks": _hooks({"command": "node", "args": ["$CLAUDE_PROJECT_DIR/x.js"]})})
    _write(project / ".claude" / "settings.json", {"hooks": _hooks({"command": "echo ${CLAUDE_PROJECT_DIR}"})})
    _write(project / ".claude" / "settings.local.json", {"hooks": _hooks({"command": "echo local"})})

    found = list(iter_registrations(home, project))

    assert not [i for i in found if isinstance(i, SourceError)]
    by_command = {r.command: r for r in found}
    assert by_command["node"].args == (f"{project.as_posix()}/x.js",)
    assert by_command["node"].owner_root == home
    assert by_command[f"echo {project.as_posix()}"].owner_root == project
    assert by_command["echo local"].matcher == "Bash"
    assert by_command[f"python3 {root.as_posix()}/h.py"].owner_root == root


def test_disabled_and_other_project_plugins_are_not_read(dirs, tmp_path):
    home, project = dirs
    _plugin(home, "off@m", enabled=False)
    _plugin(home, "elsewhere@m", scope="project", project=tmp_path / "other")
    assert list(iter_registrations(home, project)) == []


def test_project_scoped_plugin_is_read_in_its_project(dirs):
    home, project = dirs
    _plugin(home, "here@m", scope="project", project=project)
    assert len(list(iter_registrations(home, project))) == 1


def test_project_settings_disable_overrides_user_enable(dirs):
    home, project = dirs
    _plugin(home, "a@m")
    _write(project / ".claude" / "settings.json", {"enabledPlugins": {"a@m": False}})
    assert list(iter_registrations(home, project)) == []


def test_broken_files_and_missing_install_are_errors(dirs):
    home, project = dirs
    root = _plugin(home, "a@m")
    _write(root / "hooks" / "hooks.json", "{not json")
    gone = _plugin(home, "gone@m")
    for path in sorted(gone.rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    gone.rmdir()
    _write(project / ".claude" / "settings.json", "[]")

    errors = [i for i in iter_registrations(home, project) if isinstance(i, SourceError)]

    assert len(errors) == 3


def test_broken_marketplace_manifest_is_an_error(dirs):
    home, project = dirs
    root = _plugin(home, "a@m")
    (root / ".claude-plugin" / "plugin.json").unlink()
    _write(root / ".claude-plugin" / "marketplace.json", "{not json")

    found = list(iter_registrations(home, project))

    assert [i.source.name for i in found if isinstance(i, SourceError)] == ["marketplace.json"]


def test_manifest_inline_hooks_are_read(dirs):
    home, project = dirs
    root = _plugin(home, "a@m")
    _write(root / ".claude-plugin" / "plugin.json", {"name": "a", "hooks": _hooks({"command": "node inline.js"})})
    commands = [r.command for r in iter_registrations(home, project)]
    assert "node inline.js" in commands and len(commands) == 2


def _reg(command: str, args=None) -> Registration:
    return Registration(Path("s"), Path("o"), "PreToolUse", "", command, args)


@pytest.mark.parametrize(
    "command,args",
    [
        ("python3 x.py", None),
        ('"C:/Program Files/Python/python.exe" x.py', None),
        ("C:\\tools\\py.exe -3 x.py", None),
        ("node x.js", None),
        ("bash -c true", None),
        ("pwsh -File a.ps1", None),
        ('"$HOME/bin/do.cmd"', None),
        ("./run.sh", None),
        ("/x/check.py", None),
        ("FOO=1 /usr/bin/env python3 x.py", None),
        ("cd /x && python3 x.py", None),
        ("if [ -f x.py ]; then python3 x.py; fi", None),
        ("(python3 x.py)", None),
        ("nohup python3 x.py &", None),
        ("C:/Program Files/python.exe", ("x.py",)),
        ("cmd", ("/c", "x")),
    ],
)
def test_interpreter_heads(command, args):
    assert starts_interpreter(_reg(command, args))


@pytest.mark.parametrize(
    "command,args",
    [
        ('"/s/bin/hook-run" --stdin-hook hooks.foreign_hook x.py', None),
        ("/s/bin/hook-run.cmd --when-applies=leg -- python x.py", None),
        ("/s/bin/hook-run.exe", ("--when-applies=leg", "--", "python", "x.py")),
        ("echo python x.py", None),
        ("if true; then echo python; fi", None),
        ('echo "a; python x.py"', None),
    ],
)
def test_non_interpreter_heads(command, args):
    assert not starts_interpreter(_reg(command, args))


def test_call_names_the_script():
    assert interpreter_call(_reg('python3 "/a b/h.py" --x')).script == "/a b/h.py"
    assert interpreter_call(_reg("python3 -m mod")).script is None


_ROUTE = '"/s/bin/hook-run" --stdin-hook hooks.foreign_hook'


def _settings(home: Path, *commands: str, matcher="Bash", name="settings.json", **entry) -> None:
    entries = [{"command": c, **entry} for c in commands]
    _write(home / name, {"hooks": _hooks(*entries, matcher=matcher)})


def _env(tmp_path: Path, **extra) -> dict:
    user = str(tmp_path / "user")
    return {"HOME": user, "USERPROFILE": user, "CLAUDE_CONFIG_DIR": str(tmp_path / "home"), **extra}


def _lookup(dirs, env, script, subject="Bash"):
    return lookup("PreToolUse", str(script), env, dirs[1], subject)


@pytest.mark.parametrize("written", ["$HOME/h.py", "${HOME}/h.py", "~/h.py", "%USERPROFILE%/h.py"])
def test_caller_variables_are_found(dirs, tmp_path, written):
    _settings(dirs[0], f'{_ROUTE} "{written}"')
    got = _lookup(dirs, _env(tmp_path), tmp_path / "user" / "h.py")
    assert got.status == "found"
    assert Path(got.command.script) == tmp_path / "user" / "h.py"


def test_a_name_the_caller_lacks_stays_and_is_unseen(dirs, tmp_path, monkeypatch):
    monkeypatch.setenv("ONLY_SERVER", str(tmp_path))
    _settings(dirs[0], f"{_ROUTE} $ONLY_SERVER/h.py")
    assert _lookup(dirs, _env(tmp_path), tmp_path / "h.py").status == "unseen"


def test_config_folder_is_under_the_callers_home(dirs, tmp_path):
    script = tmp_path / "h.py"
    _settings(tmp_path / "user" / ".claude", f"{_ROUTE} {script.as_posix()}")
    user = str(tmp_path / "user")
    assert _lookup(dirs, {"HOME": user, "USERPROFILE": user}, script).status == "found"
    assert _lookup(dirs, {}, script).status == "unseen"


def test_unnamed_script_and_unreadable_source_are_unseen(dirs, tmp_path):
    _settings(dirs[0], f"{_ROUTE} /p/other.py")
    assert _lookup(dirs, _env(tmp_path), tmp_path / "h.py") == ("unseen", None, None)
    _write(dirs[0] / "settings.local.json", "{broken")
    assert _lookup(dirs, _env(tmp_path), tmp_path / "h.py").status == "unseen"


def test_second_form_carries_interpreter_arguments_and_timeout(dirs, tmp_path):
    script = (tmp_path / "h.py").as_posix()
    _settings(dirs[0], f'{_ROUTE} -- python3 "{script}" --x "$HOME"', timeout=7)
    got = _lookup(dirs, _env(tmp_path), script)
    assert got.command == ("python3", script, ("--x", str(tmp_path / "user")))
    assert got.registration.timeout == 7


def test_matcher_only_chooses_between_registrations(dirs, tmp_path):
    script = (tmp_path / "h.py").as_posix()
    _write(
        dirs[0] / "settings.json",
        {"hooks": {"PreToolUse": [
            {"matcher": m, "hooks": [{"type": "command", "command": f"{_ROUTE} {script}"}]} for m in ("Read", "Bash")
        ]}},
    )
    assert _lookup(dirs, _env(tmp_path), script, "Bash").registration.matcher == "Bash"
    assert _lookup(dirs, _env(tmp_path), script, "Edit").status == "found"


def test_removed_is_remembered_and_stores_no_environment_value(dirs, tmp_path):
    env = _env(tmp_path)
    script = tmp_path / "user" / "h.py"
    _settings(dirs[0], f"{_ROUTE} $HOME/h.py")
    assert _lookup(dirs, env, script).status == "found"
    seen = tmp_path / "settings-home" / "state" / "hook-registrations-seen.json"
    assert "$HOME/h.py" in seen.read_text(encoding="utf-8")
    assert (tmp_path / "user").name + "/h.py" not in seen.read_text(encoding="utf-8")

    _settings(dirs[0], f"{_ROUTE} /p/other.py")
    hook_registrations._cache.clear()
    assert _lookup(dirs, env, script).status == "removed"

    (dirs[0] / "settings.json").unlink()
    assert _lookup(dirs, env, script).status == "unseen"


def test_disabled_plugin_is_unseen_not_removed(dirs, tmp_path):
    root = _plugin(dirs[0], "a@m")
    _write(root / "hooks" / "hooks.json", {"hooks": _hooks({"command": f"{_ROUTE} ${{CLAUDE_PLUGIN_ROOT}}/h.py"})})
    assert _lookup(dirs, _env(tmp_path), root / "h.py").status == "found"
    _write(dirs[0] / "settings.json", {"enabledPlugins": {"a@m": False}})
    assert _lookup(dirs, _env(tmp_path), root / "h.py").status == "unseen"


def test_old_version_folder_runs_the_registered_copy(dirs, tmp_path):
    market = dirs[0] / "plugins" / "cache" / "m" / "a"
    root = market / "2.0"
    _write(root / ".claude-plugin" / "plugin.json", {"name": "a"})
    _write(root / "hooks" / "hooks.json", {"hooks": _hooks({"command": f"{_ROUTE} ${{CLAUDE_PLUGIN_ROOT}}/h.py"})})
    _write(dirs[0] / "plugins" / "installed_plugins.json", {"plugins": {"a@m": [{"installPath": str(root)}]}})
    _write(dirs[0] / "settings.json", {"enabledPlugins": {"a@m": True}})
    got = _lookup(dirs, _env(tmp_path), market / "1.0" / "h.py")
    assert got.status == "found" and Path(got.command.script) == root / "h.py"


@pytest.mark.parametrize("name", ["managed-settings.json", "managed-settings.d/10-x.json"])
def test_managed_settings_are_read(dirs, tmp_path, name):
    assert _lookup(dirs, _env(tmp_path), "/p/h.py").status == "unseen"
    _settings(tmp_path / "managed", f"{_ROUTE} /p/h.py", name=name)
    assert _lookup(dirs, _env(tmp_path), "/p/h.py").status == "found"


@pytest.mark.parametrize("where", ["user", "project_local", "plugin_file", "manifest_named"])
def test_a_hook_added_to_a_scanned_file_is_noticed(dirs, tmp_path, where):
    home, project = dirs
    root = _plugin(home, "a@m")
    _write(root / ".claude-plugin" / "plugin.json", {"name": "a", "hooks": "./extra.json"})
    target = {
        "user": home / "settings.local.json",
        "project_local": project / ".claude" / "settings.local.json",
        "plugin_file": root / "hooks" / "hooks.json",
        "manifest_named": root / "extra.json",
    }[where]
    for path in (target, root / "extra.json"):
        _write(path, {})
    assert _lookup(dirs, _env(tmp_path), "/p/h.py").status == "unseen"
    _write(target, {"hooks": _hooks({"command": f"{_ROUTE} /p/h.py"})})
    assert _lookup(dirs, _env(tmp_path), "/p/h.py").status == "found"


@pytest.mark.parametrize(
    "line,named,lane",
    [
        (f"{_ROUTE} /p/a.py /p/b.py --repeatable", ["a.py", "b.py"], "hook-guard"),
        (f"{_ROUTE} /p/a.py /p/b.PY --repeatable", ["a.py", "b.PY"], "hook-guard"),
        (f"{_ROUTE} /p/a.py --repeatable", ["a.py"], "hook-guard"),
        (f"{_ROUTE} /p/a.py /p/b.py", ["a.py"], None),
        (f"{_ROUTE} /p/a.py --repeatable /p/b.py", ["a.py"], None),
        (f"{_ROUTE} /p/a.py strict --repeatable", ["a.py"], None),
        (f"{_ROUTE} /p/a.py --x.py --repeatable", ["a.py"], None),
        ('"/s/bin/hook-run" --advisory --stdin-hook hooks.foreign_hook /p/a.py /p/b.py --repeatable', ["a.py"], ""),
        (f"{_ROUTE} --repeatable", [], None),
        (f"{_ROUTE} -- python3 /p/a.py /p/b.py --repeatable", ["a.py"], None),
    ],
)
def test_the_scripts_and_lane_a_line_names(dirs, tmp_path, line, named, lane) -> None:
    _settings(dirs[0], line)
    env = _env(tmp_path)
    routes = hook_registrations.route_registrations(env, dirs[1])
    assert [Path(c.script).name for _, c in routes] == named
    assert [hook_registrations.route_lane(r) for r, _ in routes] == [lane] * len(named)
    for name in ("a.py", "b.py"):
        if name in named:
            assert _lookup(dirs, env, f"/p/{name}").status == "found"
        elif name == "b.py" and "b.PY" not in named:
            assert _lookup(dirs, env, "/p/b.py").status == "unseen"


def test_each_script_of_a_line_is_remembered_and_removed_on_its_own(dirs, tmp_path) -> None:
    env = _env(tmp_path)
    _settings(dirs[0], f"{_ROUTE} /p/a.py /p/b.py --repeatable")
    assert _lookup(dirs, env, "/p/b.py").status == "found"
    seen = tmp_path / "settings-home" / "state" / "hook-registrations-seen.json"
    assert sorted(row[4] for row in json.loads(seen.read_text(encoding="utf-8"))["seen"]) == ["/p/a.py", "/p/b.py"]

    _settings(dirs[0], f"{_ROUTE} /p/a.py /p/c.py --repeatable")
    hook_registrations._cache.clear()
    assert _lookup(dirs, env, "/p/b.py").status == "removed"
    assert _lookup(dirs, env, "/p/a.py").status == "found"


def test_a_script_still_named_second_on_a_line_is_not_removed(dirs, tmp_path) -> None:
    env = _env(tmp_path)
    _settings(dirs[0], f"{_ROUTE} /p/a.py /p/b.py --repeatable")
    assert _lookup(dirs, env, "/p/b.py").status == "found"
    wanted = hook_registrations._path_key("/p/b.py")
    source = dirs[0] / "settings.json"
    assert hook_registrations._still_names(source, "PreToolUse", wanted, None, dirs[1], env)
    _settings(dirs[0], f"{_ROUTE} /p/a.py /p/b.py")
    assert not hook_registrations._still_names(source, "PreToolUse", wanted, None, dirs[1], env)


@pytest.mark.parametrize("written,read", [("block", "block"), (None, None), (True, None)])
def test_on_failure_is_read_from_the_entry(dirs, written, read) -> None:
    entry = {} if written is None else {"onFailure": written}
    _settings(dirs[0], f"{_ROUTE} /p/a.py", **entry)
    assert [r.on_failure for r in iter_registrations(*dirs)] == [read]
