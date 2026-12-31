"""The coordinator plugin's old marketplace name is never used to find the plugin: only named, so it can be removed."""
from __future__ import annotations

import json
import os
import shutil
import subprocess

from pathlib import Path

import pytest

from coordinator_core import machine_resolver, trusted_root_guard
from coordinator_core import resolve_coordinator_clone as rcc
from coordinator_core.hooks import block_unenumerated_agent_type as roster
from coordinator_core.install import plugin_root_trust as trust
from coordinator_core.install.live_plugin_registration import installed_plugin_paths
from coordinator_core.ops import doctor
from coordinator_core.ops.emit import resolvers
from coordinator_core.plugin_health import release_currency as rc
from coordinator_core.subagent_sandbox.plugin_root import resolve_plugin_root

_REPO = Path(__file__).resolve().parents[2]
_OLD, _NEW = "coordinator-claude", "agent-coordinator"


def _plugin(home: Path, market: str, version: str) -> Path:
    root = home / ".claude" / "plugins" / "cache" / market / "coordinator" / version
    for name in ("bin", "agents", "snippets", ".claude-plugin"):
        (root / name).mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "coordinator", "version": version}), encoding="utf-8")
    (root / "agents" / "helper.md").write_text(f"---\nname: helper\ndescription: {market}\n---\n", encoding="utf-8")
    listing = home / ".claude" / "plugins" / "installed_plugins.json"
    data = json.loads(listing.read_text(encoding="utf-8")) if listing.exists() else {"version": 2, "plugins": {}}
    data["plugins"][f"coordinator@{market}"] = [{"scope": "user", "version": version, "installPath": str(root)}]
    listing.write_text(json.dumps(data), encoding="utf-8")
    return root


@pytest.fixture
def home(tmp_path, monkeypatch):
    for var in ("CLAUDE_PLUGIN_ROOT", "COORDINATOR_ROOT", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / ".agent-coordinator-settings"))
    return tmp_path


def _found(home: Path) -> dict:
    claude = home / ".claude"
    paths = [p for key, p in roster._plugin_agent_pairs(str(home)) if key == "coordinator:helper"]
    return {
        "cache": trusted_root_guard.installed_cache_plugin_root({"HOME": str(home)}),
        "core resolver": rcc._newest_cache_dir() or "",
        "install record": installed_plugin_paths(claude).get("coordinator", ""),
        "sandbox": resolve_plugin_root(config_dir=lambda: claude, content_root_reader=lambda: "") or "",
        "agents": sorted({str(p.parents[1]) for p in paths}),
        "agent file": str(roster.resolve_plugin_agent("coordinator:helper", home=str(home)).path),
    }


@pytest.mark.parametrize("order", [(_OLD, _NEW), (_NEW, _OLD)])
def test_the_new_plugin_wins_over_a_higher_old_version(home, order):
    roots = {m: _plugin(home, m, {"agent-coordinator": "1.0.0", "coordinator-claude": "4.6.26"}[m]) for m in order}
    want = str(roots[_NEW])

    found = _found(home)

    assert found == {
        "cache": want, "core resolver": want, "install record": want, "sandbox": want,
        "agents": [want], "agent file": str(Path(want) / "agents" / "helper.md"),
    }
    assert trust.judge_plugin_root(str(roots[_NEW]))[0] is True
    trusted, why = trust.judge_plugin_root(str(roots[_OLD]))
    assert trusted is False and "retired" in why


def test_only_the_old_plugin_gives_nothing_and_the_doctor_names_it(home):
    old = _plugin(home, _OLD, "4.6.26")

    found = _found(home)

    assert {k: v for k, v in found.items() if k != "agent file"} == {
        "cache": "", "core resolver": "", "install record": "", "sandbox": "", "agents": []}
    assert _OLD not in found["agent file"]
    layer = doctor._check_retired_plugin()
    text = " ".join(f.message for f in layer.findings)
    assert layer.status == "broken" and "claude plugin uninstall coordinator@coordinator-claude" in text
    assert str(old.parent) in text and old.is_dir()


def test_the_doctor_is_quiet_without_the_old_plugin_and_never_red_for_a_bare_copy(home):
    _plugin(home, _NEW, "1.0.0")
    (home / ".claude" / "plugins" / _OLD / "data").mkdir(parents=True)
    assert doctor._check_retired_plugin().findings == []
    (home / ".claude" / "plugins" / "cache" / _OLD / "coordinator" / "4.6.26").mkdir(parents=True)
    layer = doctor._check_retired_plugin()
    assert layer.status == "ok" and "to be removed" in layer.findings[0].message


def test_the_core_and_guard_compare_versions_as_numbers(home):
    _plugin(home, _NEW, "0.1.9")
    want = str(_plugin(home, _NEW, "0.1.10"))
    assert trusted_root_guard.installed_cache_plugin_root({"HOME": str(home)}) == want
    assert rcc._newest_cache_dir() == want


@pytest.fixture
def hooks(monkeypatch):
    monkeypatch.syspath_prepend(str(_REPO / "coordinator" / "bin" / "lib"))
    import git_hook_install

    return git_hook_install


@pytest.mark.skipif(shutil.which("sh") is None, reason="no sh")
@pytest.mark.parametrize("versions, want", [
    (("0.1.9", "0.1.10"), "0.1.10"), (("0.2.0", "1.0.0", "0.10.3"), "1.0.0"), (("1.2", "1.2.1", "1.10", "1.9.9"), "1.10"),
    (("unknown", "0.1.2-rc1", "0.1.1"), "0.1.1"), ((), ""),
])
def test_an_installed_git_hook_picks_the_highest_new_version(home, hooks, versions, want):
    _plugin(home, _OLD, "4.6.26")
    for version in versions:
        _plugin(home, _NEW, version)
    script = hooks._cache_root_probe() + 'printf "%s" "$_cb"\n'
    out = subprocess.run([shutil.which("sh"), "-c", script], env={"HOME": str(home), "PATH": ""}, capture_output=True, text=True, check=True)
    assert out.stderr == ""
    # external-constraint: Git for Windows' sh rewrites HOME to its own spelling (`/tmp/...`, `/c/...`).
    tail = f"/{home.name}/.claude/plugins/cache/{_NEW}/coordinator/{want}/bin"
    assert out.stdout.endswith(tail) if want else out.stdout == ""


def test_the_hook_generation_moved_with_the_new_probe(hooks):
    assert hooks._HOOK_GEN_STAMP >= 23
    assert _OLD not in hooks._cache_root_probe() and _OLD not in hooks._MARKETPLACE_SUFFIX


# --- registry: the current key only, written as a key reference


def _registry(home: Path, body: str) -> Path:
    clone = home / "clone"
    (clone / "coordinator" / "bin").mkdir(parents=True)
    (clone / "coordinator" / "bin" / "query-records.py").write_text("", encoding="utf-8")
    ml = home / ".agent-coordinator-settings" / "machine-local"
    ml.mkdir(parents=True)
    (ml / "registry.local.toml").write_text(f"schema = 1\n\"repos.doe\" = '{clone.as_posix()}'\n{body}", encoding="utf-8")
    return clone / "coordinator"


def _lib_resolver(monkeypatch):
    import importlib.util

    monkeypatch.syspath_prepend(str(_REPO / "coordinator" / "lib"))
    path = _REPO / "coordinator" / "lib" / "resolve-coordinator-clone.py"
    spec = importlib.util.spec_from_file_location("resolve_coordinator_clone_lib_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_import_registry_get", lambda: machine_resolver.registry_get)
    return module


@pytest.mark.parametrize("form", [
    "\"plugin.mirrors.{m}.live_path\" = '${{repos.doe}}/coordinator'\n",
    "[plugin.mirrors.{m}]\nlive_path = '${{repos.doe}}/coordinator'\n",
])
@pytest.mark.parametrize("market", [_NEW, _OLD])
def test_every_reader_expands_the_new_key_and_ignores_the_old_one(home, monkeypatch, form, market):
    live = _registry(home, form.format(m=market))
    monkeypatch.setattr(resolvers, "read_content_root", lambda: "")
    lib = _lib_resolver(monkeypatch)
    monkeypatch.setattr(lib, "_registry_path", lambda: str(live.parents[1] / ".agent-coordinator-settings" / "machine-local" / "registry.local.toml"))
    env = {"HOME": str(home), "COORDINATOR_SETTINGS_HOME": str(home / ".agent-coordinator-settings")}

    got = {
        "guard": trusted_root_guard._plugin_mirror_root(env),
        "release check": rc._registry_live_path(),
        "core resolver": rcc._registry_live_path_spawn_free() or "",
        "library resolver": lib._registry_live_path(),
        "cockpit": str(resolvers._registry_coordinator_root() or ""),
    }

    want = live.as_posix() if market == _NEW else ""
    assert {k: v.replace(os.sep, "/") for k, v in got.items()} == dict.fromkeys(got, want)


def test_a_reference_that_leads_nowhere_is_never_returned_raw():
    flat = {"a": "${b}/x", "b": "${a}", "c": "/root/"}
    assert machine_resolver.expand_keyref("${a}/t", flat.get) == ""
    assert machine_resolver.expand_keyref("${none}/t", flat.get) == ""
    assert machine_resolver.expand_keyref("${c}/t/u", flat.get) == "/root/t/u"
    assert machine_resolver.expand_keyref("/plain/", flat.get) == "/plain/"


# --- release check


@pytest.mark.parametrize("installed, status", [
    ("0.2.0", "behind agent-coordinator-v0.2.0 agent-coordinator-v1.0.0"), ("1.0.0", "current"), ("1.0.1", "current"),
])
def test_an_installed_copy_is_compared_by_version_with_the_plugins_own_tags(home, monkeypatch, installed, status):
    asked = []

    def run(cmd, timeout):
        asked.append(cmd)
        lines = [f"{'a' * 40}\trefs/tags/{t}" for t in ("agent-coordinator-v0.2.0", "agent-coordinator-v1.0.0", "v4.6.26")]
        return subprocess.CompletedProcess(cmd, 0, "\n".join(lines) + "\n", "")

    monkeypatch.setattr(rc, "_run", run)
    monkeypatch.delenv("RELEASE_CURRENCY_FORCE_OFFLINE", raising=False)
    monkeypatch.delenv("COORDINATOR_CURRENCY_SOURCE_IS_LIVE", raising=False)
    root = _plugin(home, _NEW, installed)

    assert rc.release_currency_probe("coordinator", "dbc-oduffy/agent-coordinator", root) == status
    assert asked == [["git", "ls-remote", "--tags", "https://github.com/dbc-oduffy/agent-coordinator.git", "refs/tags/agent-coordinator-v*"]]


# --- installer


@pytest.fixture
def installer(home, monkeypatch):
    monkeypatch.syspath_prepend(str(_REPO / "coordinator" / "lib" / "install"))
    import coordinator_install as ci

    monkeypatch.chdir(home)
    return ci


def test_the_installer_reads_the_new_plugins_version_beside_the_old_one(home, installer):
    _plugin(home, _OLD, "0.0.1")
    _plugin(home, _NEW, "1.0.0")
    assert installer._installed_coordinator() == (True, "1.0.0", _NEW)


def test_the_installer_calls_an_old_plugin_alone_a_fresh_install(home, installer, monkeypatch):
    _plugin(home, _OLD, "4.6.26")
    (home / ".claude" / "plugins" / "marketplaces" / _OLD).mkdir(parents=True)
    for name in ("doctrine_root", "doe_tree_from_evidence", "_manifest_bearing_content_root", "live_plugin_root"):
        monkeypatch.setattr(installer, name, lambda *a, **k: None)
    monkeypatch.setattr(installer, "_engine_check", lambda **kw: (True, "ok"))

    track = installer.detect_track()

    assert track["track"] == "fresh" and track["track_steps"][0] == "plugin_install"
    assert "claude plugin uninstall coordinator@coordinator-claude" in track["track_reason"]


def test_the_installer_never_lists_an_old_plugin_copy_for_pruning(home, installer):
    live = _plugin(home, _NEW, "1.0.0")
    _plugin(home, _OLD, "0.0.1")
    stale = _plugin(home, _NEW, "0.2.0")
    assert installer._older_cache_dirs(live) == [stale]


def test_the_installer_expands_key_references(home, installer, monkeypatch):
    live = _registry(home, "\"plugin.mirrors.agent-coordinator.live_path\" = '${repos.doe}/coordinator'\n\"x.y\" = '${gone}/z'\n")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(home / ".agent-coordinator-settings" / "machine-local"))
    flat = installer._registry_flat()
    assert flat["plugin.mirrors.agent-coordinator.live_path"] == live.as_posix()
    assert flat["x.y"] == "${gone}/z"
