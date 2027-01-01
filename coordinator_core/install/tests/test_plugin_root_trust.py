"""Pins judge_plugin_root's trust rules and the CRLF-safe breadcrumb read."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.install.plugin_root_trust import judge_plugin_root, registry_install_root


def _registry(claude: Path, entries: dict) -> None:
    (claude / "plugins").mkdir(parents=True, exist_ok=True)
    (claude / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"version": 2, "plugins": entries}), encoding="utf-8")


def _cache(claude: Path, version: str, market: str = "agent-coordinator") -> Path:
    path = claude / "plugins" / "cache" / market / "coordinator" / version
    path.mkdir(parents=True)
    return path


def _entry(path: Path, version: str) -> dict:
    return {"scope": "user", "installPath": str(path), "version": version}


def test_stale_cache_older_than_registry_is_rejected(tmp_path):
    old, new = _cache(tmp_path, "0.1.10"), _cache(tmp_path, "0.1.13")
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(new, "0.1.13")]})
    ok, reason = judge_plugin_root(old, claude_dir=tmp_path)
    assert not ok and reason.startswith("older-than-installed")


def test_version_compare_is_numeric_not_string(tmp_path):
    ten, nine = _cache(tmp_path, "0.1.10"), _cache(tmp_path, "0.1.9")
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(ten, "0.1.10")]})
    assert judge_plugin_root(ten, claude_dir=tmp_path)[0]
    ok, reason = judge_plugin_root(nine, claude_dir=tmp_path)
    assert not ok and reason.startswith("older-than-installed")


def test_cache_missing_from_install_path_is_rejected(tmp_path):
    recorded, other = _cache(tmp_path, "0.1.13"), _cache(tmp_path, "0.1.13", market="elsewhere")
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(recorded, "0.1.13")]})
    ok, reason = judge_plugin_root(other, claude_dir=tmp_path)
    assert not ok and reason.startswith("not-in-registry")


def test_cache_equal_to_installed_version_is_trusted(tmp_path):
    cur = _cache(tmp_path, "0.1.13")
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(cur, "0.1.13")]})
    assert judge_plugin_root(cur, claude_dir=tmp_path) == (True, "cache-matches-registry")


def test_every_market_key_is_read(tmp_path):
    a, b = _cache(tmp_path, "0.1.10", "m1"), _cache(tmp_path, "0.1.13", "m2")
    _registry(tmp_path, {"coordinator@m1": [_entry(a, "0.1.10")], "coordinator@m2": [_entry(b, "0.1.13")]})
    assert not judge_plugin_root(a, claude_dir=tmp_path)[0]
    assert judge_plugin_root(b, claude_dir=tmp_path)[0]


def test_non_cache_checkout_is_trusted_even_with_newer_registry(tmp_path):
    checkout = tmp_path / "coordinator-content-repo" / "coordinator"
    checkout.mkdir(parents=True)
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(_cache(tmp_path, "9.9.9"), "9.9.9")]})
    assert judge_plugin_root(checkout, claude_dir=tmp_path) == (True, "non-cache-root")


def test_windows_shaped_paths(tmp_path):
    reg = "C:/Users/o/.claude/plugins/cache/agent-coordinator/coordinator/0.1.13"
    _registry(tmp_path, {"coordinator@agent-coordinator": [{"installPath": reg.replace("/", "\\"), "version": "0.1.13"}]})
    stale = "C:\\Users\\o\\.claude\\plugins\\cache\\agent-coordinator\\coordinator\\0.1.10"
    assert not judge_plugin_root(stale, claude_dir=tmp_path)[0]
    assert judge_plugin_root(reg, claude_dir=tmp_path)[0]
    assert judge_plugin_root("C:/dev/coordinator-content-repo/coordinator", claude_dir=tmp_path)[0]


def test_crlf_and_whitespace_are_stripped_before_judging(tmp_path):
    cur = _cache(tmp_path, "0.1.13")
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(cur, "0.1.13")]})
    assert judge_plugin_root(f"{cur}\r\n", claude_dir=tmp_path)[0]
    assert judge_plugin_root(f"  {cur}\r", claude_dir=tmp_path)[0]


def test_claude_dir_resolves_from_environ(tmp_path):
    old, new = _cache(tmp_path, "0.1.10"), _cache(tmp_path, "0.1.13")
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(new, "0.1.13")]})
    assert not judge_plugin_root(old, environ={"CLAUDE_CONFIG_DIR": str(tmp_path)})[0]


def test_no_registry_record_trusts_cache_and_fault_returns_trusted(tmp_path):
    assert judge_plugin_root(_cache(tmp_path, "0.1.10"), claude_dir=tmp_path)[0]
    ok, reason = judge_plugin_root(object.__new__(type("Boom", (), {"__str__": lambda s: 1 / 0})))
    assert ok and reason.startswith("judge-error:")


@pytest.fixture
def breadcrumb_box(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    target = _cache(tmp_path, "0.1.10")
    (tmp_path / ".coordinator-plugin-root").write_bytes(f"{target}\r\n".encode())
    return target


def test_crlf_breadcrumb_resolves_to_stripped_path_via_doctrine_root(breadcrumb_box):
    from coordinator_core.codex_runner import codex_spawn_env as cse
    assert cse._installer().doctrine_root() == breadcrumb_box


def test_crlf_breadcrumb_resolves_to_stripped_path_via_live_plugin_root(breadcrumb_box):
    from coordinator_core.codex_runner import codex_spawn_env as cse
    assert cse.live_plugin_root() == str(breadcrumb_box)


@pytest.mark.parametrize("home_key", ["HOME", "USERPROFILE"])
def test_registry_home_is_the_breadcrumb_writers_home(tmp_path, monkeypatch, home_key):
    from coordinator_core.hooks import session_start_write_plugin_root_breadcrumb as hook

    claude = tmp_path / ".claude"
    old, new = _cache(claude, "0.1.10"), _cache(claude, "0.1.13")
    _registry(claude, {"coordinator@agent-coordinator": [_entry(new, "0.1.13")]})
    for key in ("HOME", "USERPROFILE", "CLAUDE_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(home_key, str(tmp_path))
    assert hook._breadcrumb_path().parent == claude
    ok, reason = judge_plugin_root(old)
    assert not ok and reason.startswith("older-than-installed")


def _scoped(path: Path, version: str, scope: str, project: str | None = None) -> dict:
    e = {"scope": scope, "installPath": str(path), "version": version}
    if project is not None:
        e["projectPath"] = project
    return e


def test_registry_install_root_highest_version_beats_later_lower_record(tmp_path):
    new, old = _cache(tmp_path, "0.1.14"), _cache(tmp_path, "0.1.9")
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(new, "0.1.14"), _entry(old, "0.1.9")]})
    assert registry_install_root(claude_dir=tmp_path) == str(new)


def test_registry_install_root_skips_missing_on_disk(tmp_path):
    good, gone = tmp_path / "good", tmp_path / "gone"
    good.mkdir()
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(good, "0.1.10"), _entry(gone, "0.1.14")]})
    assert registry_install_root(claude_dir=tmp_path) == str(good)


def test_registry_install_root_skips_judge_rejected(tmp_path):
    # the cache named by the registry entry is judged older than another entry's version
    cache = _cache(tmp_path, "0.1.10")
    other = tmp_path / "elsewhere"
    other.mkdir()
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(cache, "0.1.10"), _entry(other, "0.1.14")]})
    assert registry_install_root(claude_dir=tmp_path) == str(other)


def test_registry_install_root_project_and_local_need_matching_project_path(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    foreign, mine, local = tmp_path / "foreign", tmp_path / "mine", tmp_path / "local"
    for d in (foreign, mine, local):
        d.mkdir()
    _registry(tmp_path, {"coordinator@agent-coordinator": [
        _scoped(foreign, "0.1.20", "project", str(tmp_path / "other")),
        _scoped(mine, "0.1.12", "project", str(repo)),
        _scoped(local, "0.1.13", "local", str(repo)),
    ]})
    assert registry_install_root(claude_dir=tmp_path) == ""
    assert registry_install_root(claude_dir=tmp_path, repo_root=repo) == str(local)
    assert registry_install_root(claude_dir=tmp_path, repo_root=tmp_path / "nowhere") == ""


def test_registry_install_root_no_registry_returns_empty(tmp_path):
    assert registry_install_root(claude_dir=tmp_path) == ""


def test_registry_install_root_unparseable_version_sorts_lowest(tmp_path):
    odd, ok = tmp_path / "odd", tmp_path / "ok"
    odd.mkdir()
    ok.mkdir()
    _registry(tmp_path, {"coordinator@agent-coordinator": [_entry(ok, "0.1.1"), _entry(odd, "weird")]})
    assert registry_install_root(claude_dir=tmp_path) == str(ok)


def test_judge_ignores_an_inapplicable_newer_project_record(tmp_path):
    repo, other = tmp_path / "repo", tmp_path / "other"
    user_cache, newer = _cache(tmp_path, "0.1.10"), _cache(tmp_path, "0.1.20")
    _registry(tmp_path, {"coordinator@agent-coordinator": [
        _entry(user_cache, "0.1.10"), _scoped(newer, "0.1.20", "project", str(other))]})
    assert judge_plugin_root(user_cache, claude_dir=tmp_path, repo_root=repo) == (True, "cache-matches-registry")
    assert judge_plugin_root(user_cache, claude_dir=tmp_path)[0] is True
    ok, reason = judge_plugin_root(newer, claude_dir=tmp_path, repo_root=repo)
    assert not ok and reason.startswith("not-in-registry")
    assert judge_plugin_root(newer, claude_dir=tmp_path, repo_root=other)[0] is True
    ok, reason = judge_plugin_root(user_cache, claude_dir=tmp_path, repo_root=other)
    assert not ok and reason.startswith("older-than-installed")


def test_judge_matching_project_record_counts_for_its_repo(tmp_path):
    repo = tmp_path / "repo"
    user_cache, mine = _cache(tmp_path, "0.1.10"), _cache(tmp_path, "0.1.12")
    _registry(tmp_path, {"coordinator@agent-coordinator": [
        _entry(user_cache, "0.1.10"), _scoped(mine, "0.1.12", "local", str(repo))]})
    assert judge_plugin_root(mine, claude_dir=tmp_path, repo_root=repo)[0] is True
    ok, reason = judge_plugin_root(user_cache, claude_dir=tmp_path, repo_root=repo)
    assert not ok and reason.startswith("older-than-installed")
    assert judge_plugin_root(user_cache, claude_dir=tmp_path, repo_root=None)[0] is True
