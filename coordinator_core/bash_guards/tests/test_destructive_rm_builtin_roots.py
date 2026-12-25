"""Built-in roots must also work on a first install. All commands below are inert text."""

from __future__ import annotations

import json

import pytest

from coordinator_core import protected_rm_target as targets
from coordinator_core.bash_guards import _dc_rm, dispatch
from coordinator_core.hooks.event_dispatch import dispatch_event


@pytest.fixture
def home(tmp_path, monkeypatch):
    user = tmp_path / "person"
    site = tmp_path / "external" / "private settings"
    for path in (user / ".claude/projects/project", user / ".ssh/keys", site / "state/run",
                 tmp_path / "here", tmp_path / "separate"):
        path.mkdir(parents=True)
    (site / "state/run/session").write_text("work", encoding="utf-8")
    for name in ("HOME", "USERPROFILE", "CLAUDE_HOME"):
        monkeypatch.setenv(name, str(user))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(site))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(site / "machine-local"))
    for name in ("COORDINATOR_ALLOW_RM", "COORDINATOR_ALLOW_FIND_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_dc_rm, "_rm_flush_touch", lambda *_a, **_k: None)
    monkeypatch.chdir(tmp_path / "here")
    return user


def _question(home, tool, text, worker=False):
    event = {"cwd": str(home.parent / "here"), "tool_name": tool, "hook_event_name": "PreToolUse",
             "session_id": "00000000-0000-0000-0000-000000000003", "tool_input": {"command": text}}
    if worker:
        event.update(agent_id="deadbeef0123", agent_type="coordinator:executor")
    return event


def _check(home, tool, text, denied):
    for worker in (False, True):
        event = _question(home, tool, text, worker)
        assert bool(targets.native_refusal(event)) == denied
        assert bool(_dc_rm.check_destructive_rm(text, "ask", event)) == denied


@pytest.mark.parametrize("path", [
    ".claude", ".claude/projects", ".claude/projects/*", ".claude/projects/project",
    ".claude/projects/project/first.jsonl", ".ssh", ".ssh/keys", ".ssh/keys/private",
    "../external", "../external/private settings", "../external/private settings/state/run/session",
])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_new_box_without_a_registry(home, tool, path):
    verb = "rm -rf" if tool == "Bash" else "Remove-Item -Recurse -Force"
    text = f'{verb} "{home.as_posix()}/{path}"'
    _check(home, tool, text, True)
    for worker in (False, True):
        event = _question(home, tool, text, worker)
        for answer in (dispatch.evaluate_payload_json(json.dumps(event)), dispatch_event(event)):
            assert ((answer or {}).get("hookSpecificOutput") or {}).get("permissionDecision") == "deny", answer


@pytest.mark.parametrize("folder", "file-history tasks jobs sessions skills plans agents commands".split())
def test_whole_folder_only(home, folder):
    for suffix, denied in (("", True), ("/*", True), ("/one", False), ("/name.json", False), ("/one/*", False)):
        _check(home, "Bash", f"rm -rf ~/.claude/{folder}{suffix}", denied)
        _check(home, "PowerShell", f"Remove-Item -Recurse $env:USERPROFILE/.claude/{folder}{suffix}", denied)


@pytest.mark.parametrize("folder", "plugins cache downloads debug telemetry shell-snapshots logs projects-old".split())
def test_disposable_folders_remain_open(home, folder):
    for suffix in ("", "/*", "/one"):
        _check(home, "Bash", f"rm -rf ~/.claude/{folder}{suffix}", False)


@pytest.mark.parametrize("path", ["cache/old", "cache/old/*", "scratch/run-1", "logs/old"])
def test_throwaway_folders_of_the_settings_home_remain_open(home, path):
    _check(home, "Bash", f'rm -rf "$COORDINATOR_SETTINGS_HOME/{path}"', False)
    _check(home, "Bash", f'rm -rf "$COORDINATOR_SETTINGS_HOME/state/{path}"', True)
    _check(home, "Bash", f'rm -rf "$COORDINATOR_SETTINGS_HOME/{path.split("/")[0]}-old"', True)


def test_registry_is_additive_and_unreadable_files_do_not_disable_built_ins(home, monkeypatch):
    folder = home.parent / "registry"
    folder.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(folder))
    extra = home.parent / "separate"
    (folder / "registry.toml").write_text(
        f"[paths]\nprotected_roots = ['{extra.as_posix()}']\nscratch_root = '{home.as_posix()}/.claude'\n",
        encoding="utf-8",
    )
    (folder / "registry.local.toml").mkdir()  # unreadable as a file even for a privileged test runner
    _check(home, "Bash", f'rm -rf "{extra.as_posix()}"', True)
    _check(home, "Bash", 'x="$HOME/.claude/projects"; rm -rf "$x/project"', True)
    _check(home, "Bash", 'rm -rf "$COORDINATOR_SETTINGS_HOME/state/run"', True)
    _check(home, "Bash", "rm -rf ~/.ssh/keys", True)
    _check(home, "Bash", "rm -rf ~/.ssh-old", False)


def test_default_settings_home_and_legacy_location(home, monkeypatch):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME")
    old = home / ".coordinator-claude-settings"
    old.mkdir()
    _check(home, "Bash", "rm -rf ~/.coordinator-claude-settings/state/run", True)
    (home / ".agent-coordinator-settings").mkdir()
    _check(home, "Bash", "rm -rf ~/.agent-coordinator-settings/state/run", True)


def test_windows_path_spelling_with_no_registry(home, monkeypatch):
    for name in ("HOME", "USERPROFILE", "CLAUDE_HOME"):
        monkeypatch.setenv(name, r"C:\Users\Pilot")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", r"D:\Service\Data")
    for path, denied in ((r"c:\USERS\pilot\.SSH\keys", True), ("C:/Users/Pilot/.claude/PROJECTS/job", True),
                         ("C:/Users/Pilot/.claude/skills/*", True), ("C:/Users/Pilot/.claude/skills/one", False),
                         (r"D:\service\data\sub\file", True), (r"D:\service", True), ("D:/Service/Data-old", False)):
        _check(home, "PowerShell", f'Remove-Item -Force -Recurse "{path}"', denied)
        _check(home, "Bash", f'rm -rf "{path}"', denied)
