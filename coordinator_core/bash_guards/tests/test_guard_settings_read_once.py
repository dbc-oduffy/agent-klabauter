"""A warm Bash call re-reads unchanged settings no more than once, and an edit is seen by the next call."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core import machine_resolver
from coordinator_core.bash_guards import guard_reap_stale_git_lock as reap
from coordinator_core.subagent_sandbox import plugin_root


def _count_calls(monkeypatch: pytest.MonkeyPatch, owner, name: str) -> list:
    calls: list = []
    real = getattr(owner, name)

    def counting(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, counting)
    return calls


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    reg = tmp_path / "reg"
    reg.mkdir()
    (reg / "registry.toml").write_text('"k.a" = "one"\n', encoding="utf-8")
    (reg / "registry.local.toml").write_text('"k.b" = "two"\n', encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.setattr(machine_resolver, "_TOML_MEMO", {})
    return reg


def test_registry_files_are_stat_ed_once_per_call_scope(registry: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stats = _count_calls(monkeypatch, machine_resolver.os, "stat")
    with machine_resolver.registry_call_scope():
        for _ in range(7):
            assert machine_resolver.registry_get("k.a") == "one"
            assert machine_resolver.registry_get("k.b") == "two"
    scoped = [a[0] for a in stats if str(a[0]).startswith(str(registry))]
    assert sorted(set(map(str, scoped))) == sorted(map(str, scoped))


def test_outside_a_scope_every_read_stats_and_an_edit_is_seen(registry: Path) -> None:
    assert machine_resolver.registry_get("k.a") == "one"
    path = registry / "registry.toml"
    path.write_text('"k.a" = "changed"\n', encoding="utf-8")
    os.utime(path, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns + 5_000_000))
    assert machine_resolver.registry_get("k.a") == "changed"


def test_an_edit_between_two_scoped_calls_is_seen(registry: Path) -> None:
    with machine_resolver.registry_call_scope():
        assert machine_resolver.registry_get("k.b") == "two"
    path = registry / "registry.local.toml"
    path.write_text('"k.b" = "three-longer"\n', encoding="utf-8")
    with machine_resolver.registry_call_scope():
        assert machine_resolver.registry_get("k.b") == "three-longer"


def test_unchanged_registry_is_parsed_once_across_calls(registry: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parses = _count_calls(monkeypatch, machine_resolver, "_parse_toml")
    for _ in range(3):
        with machine_resolver.registry_call_scope():
            machine_resolver.registry_get("k.a")
            machine_resolver.registry_get("k.b")
    assert len(parses) == 2


def _plugin_home(tmp_path: Path, install: Path) -> Path:
    home = tmp_path / "claude"
    (home / "plugins").mkdir(parents=True)
    (home / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"coordinator@x": [{"installPath": str(install)}]}}), encoding="utf-8"
    )
    return home


def test_installed_plugins_json_is_opened_once_and_an_edit_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(plugin_root, "_ENTRIES_MEMO", {})
    first = tmp_path / "first"
    (first / "snippets").mkdir(parents=True)
    second = tmp_path / "second"
    (second / "snippets").mkdir(parents=True)
    home = _plugin_home(tmp_path, first)
    opens: list = []
    real_read = Path.read_text

    def spy(self, *a, **k):
        if self.name == "installed_plugins.json":
            opens.append(str(self))
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", spy)
    for _ in range(3):
        assert plugin_root.resolve_plugin_root(config_dir=lambda: home, content_root_reader=lambda: "") == str(first)
    assert len(opens) == 1

    registry_file = home / "plugins" / "installed_plugins.json"
    registry_file.write_text(
        json.dumps({"plugins": {"coordinator@x": [{"installPath": str(second)}]}}) + "\n", encoding="utf-8"
    )
    assert plugin_root.resolve_plugin_root(config_dir=lambda: home, content_root_reader=lambda: "") == str(second)
    assert len(opens) == 2


def test_the_resolved_root_is_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    monkeypatch.setattr(plugin_root, "_ENTRIES_MEMO", {})
    install = tmp_path / "inst"
    (install / "snippets").mkdir(parents=True)
    home = _plugin_home(tmp_path, install)
    assert plugin_root.resolve_plugin_root(config_dir=lambda: home, content_root_reader=lambda: "") == str(install)
    (install / "snippets").rmdir()
    assert plugin_root.resolve_plugin_root(config_dir=lambda: home, content_root_reader=lambda: "") is None


def test_reap_lists_git_dir_once_while_unchanged_and_sees_a_new_next_index_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    old = git_dir.stat().st_mtime_ns - 10_000_000_000
    os.utime(git_dir, ns=(old, old))
    monkeypatch.setattr(reap, "_CLEAN_LISTING", {})
    globs: list = []
    real_glob = Path.glob

    def spy(self, pattern):
        globs.append(str(self))
        return real_glob(self, pattern)

    monkeypatch.setattr(Path, "glob", spy)
    for _ in range(4):
        assert reap._next_index_locks(git_dir) == []
    assert len(globs) == 1

    lock = git_dir / "next-index-1.lock"
    lock.write_text("", encoding="utf-8")
    assert reap._next_index_locks(git_dir) == [lock]
    assert reap._next_index_locks(git_dir) == [lock]


def test_a_recently_changed_git_dir_is_relisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    monkeypatch.setattr(reap, "_CLEAN_LISTING", {})
    assert reap._next_index_locks(git_dir) == []
    lock = git_dir / "next-index-2.lock"
    lock.write_text("", encoding="utf-8")
    assert reap._next_index_locks(git_dir) == [lock]
