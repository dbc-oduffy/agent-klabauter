"""agy SessionStart repo doctrine: AGENTS.md is skipped inside a trusted workspace, CLAUDE.md never is."""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("agy_sessionstart_c3", BIN / "unimatrix-agy-hook-sessionstart.py")
sess = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sess)


def _settings(tmp_path, monkeypatch, content):
    path = tmp_path / "settings.json"
    if content is not None:
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    monkeypatch.setattr(sess, "_agy_settings_path", lambda: path)


def _repo(tmp_path, claude=None, agents=None):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "sub"
    sub.mkdir()
    if claude:
        (repo / "CLAUDE.md").write_text(claude, encoding="utf-8")
    if agents:
        (repo / "AGENTS.md").write_text(agents, encoding="utf-8")
    return repo, sub


def test_trusted_ancestor_skips_agents_md(tmp_path, monkeypatch):
    repo, sub = _repo(tmp_path, agents="agents text\n")
    _settings(tmp_path, monkeypatch, {"trustedWorkspaces": [str(repo)]})
    assert sess._repo_claude_md(str(sub)) is None


def test_trusted_cwd_itself_skips_agents_md(tmp_path, monkeypatch):
    repo, _ = _repo(tmp_path, agents="agents text\n")
    _settings(tmp_path, monkeypatch, {"trustedWorkspaces": [str(repo)]})
    assert sess._repo_claude_md(str(repo)) is None


def test_trusted_workspace_keeps_claude_md_sections(tmp_path, monkeypatch):
    repo, sub = _repo(tmp_path, claude="claude text\n", agents="agents text\n")
    (sub / "AGENTS.md").write_text("sub agents\n", encoding="utf-8")
    _settings(tmp_path, monkeypatch, {"trustedWorkspaces": [str(repo)]})
    text = sess._repo_claude_md(str(sub))
    assert "claude text" in text
    assert "agents text" not in text and "sub agents" not in text


def test_untrusted_workspace_still_injects_agents_md(tmp_path, monkeypatch):
    repo, _ = _repo(tmp_path, agents="agents text\n")
    other = tmp_path / "elsewhere"
    other.mkdir()
    _settings(tmp_path, monkeypatch, {"trustedWorkspaces": [str(other)]})
    assert "agents text" in sess._repo_claude_md(str(repo))


@pytest.mark.parametrize("content", [None, "{not json", {"agentMode": "x"}, {"trustedWorkspaces": 5}])
def test_unreadable_settings_keep_agents_md(tmp_path, monkeypatch, content):
    repo, _ = _repo(tmp_path, agents="agents text\n")
    _settings(tmp_path, monkeypatch, content)
    assert "agents text" in sess._repo_claude_md(str(repo))


def test_settings_path_defaults_to_home_relative_antigravity_cli(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    monkeypatch.setattr(sess.Path, "home", classmethod(lambda cls: tmp_path))
    assert sess._agy_settings_path() == tmp_path / ".gemini" / "antigravity-cli" / "settings.json"


def test_settings_path_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(tmp_path / "appdata"))
    assert sess._agy_settings_path() == tmp_path / "appdata" / "settings.json"


@pytest.mark.parametrize("trusted", [True, False])
def test_no_engine_no_env_resolves_settings_and_honors_workspace_trust(tmp_path, monkeypatch, trusted):
    home = tmp_path / "home"
    settings = home / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    repo, sub = _repo(tmp_path, agents="agents text\n")
    workspaces = [str(repo)] if trusted else []
    settings.write_text(json.dumps({"trustedWorkspaces": workspaces}), encoding="utf-8")
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    monkeypatch.setattr(sess.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setitem(sys.modules, "coordinator_core", None)
    monkeypatch.setitem(sys.modules, "coordinator_core.install.host_targets", None)
    assert sess._agy_settings_path() == settings
    doctrine = sess._repo_claude_md(str(sub))
    if trusted:
        assert doctrine is None
    else:
        assert "agents text" in doctrine


@pytest.mark.parametrize("pid", [None, True, "123"])
def test_register_refuses_non_int_agy_pid_without_starting_a_leg(tmp_path, monkeypatch, pid):
    def unexpected_sibling(name):
        pytest.fail(f"invalid PID reached sibling loading: {name}")

    monkeypatch.setattr(sess, "_child_session", lambda payload, engine_root=None: False)
    monkeypatch.setattr(sess, "load_sibling", unexpected_sibling)
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "tok")
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:1")
    payload = {"conversationId": "abcdef12-0000-0000-0000-000000000000", "cwd": str(tmp_path)}
    assert sess.register(payload, pid) is False


def test_register_accepts_integer_agy_pid_without_cwd(tmp_path, monkeypatch):
    config_home = tmp_path / ".gemini" / "config"
    config_home.mkdir(parents=True)
    monkeypatch.setattr(sess.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.chdir(config_home)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("AGY_BRAIN_DIR", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CSRF_TOKEN", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_LS_ADDRESS", raising=False)
    monkeypatch.setattr(sess, "_child_session", lambda payload, engine_root=None: False)
    monkeypatch.setattr(sess, "bind_peer", lambda conv, record: None)
    conv = "abcdef12-0000-0000-0000-000000000000"

    assert sess.register({"conversationId": conv}, os.getpid()) is True

    record_path = tmp_path / "unimatrix" / "agy-legs" / f"{conv}.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert (record["agy_pid"], record["cwd"]) == (os.getpid(), None)
