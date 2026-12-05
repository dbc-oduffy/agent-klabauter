"""agy SessionStart repo doctrine: AGENTS.md is skipped inside a trusted workspace, CLAUDE.md never is."""
import importlib.util
import json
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


def test_settings_path_resolves_through_host_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert sess._agy_settings_path() == tmp_path / ".gemini" / "antigravity-cli" / "settings.json"
