"""host_targets.plan: path derivation per OS, detection, purity."""
from __future__ import annotations

import os
import sys

import pytest

from coordinator_core.install import host_registry, host_targets
from coordinator_core.install.host_targets import HOSTS, HostPlan, plan, resolve_home
from pathlib import Path


def _exe_name(name):
    # shutil.which on Windows only matches PATHEXT suffixes, never a bare name.
    return name + ".exe" if sys.platform == "win32" else name


def _env(tmp_path, **extra):
    env = {"PATH": str(tmp_path / "emptybin")}
    env.update(extra)
    return env


def test_hosts_constant() -> None:
    assert HOSTS == ("codex", "agy", "grok", "mistral")
    assert HOSTS == host_registry.FOREIGN
    from coordinator_core.host_hooks import contract
    assert contract.HOSTS == host_registry.FOREIGN + ("muse",)


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_grok_paths_from_home(tmp_path: Path, platform) -> None:
    p = plan("grok", tmp_path, _env(tmp_path), platform)
    assert p.config_path == tmp_path / ".grok" / "config.toml"
    assert p.hooks_path == tmp_path / ".grok" / "hooks" / "coordinator.json"
    assert any("trusted_folders.toml" in c and "[folders.'<checkout>']" in c for c in p.changes)
    assert p.host_provides and p.unreachable


def test_grok_home_env_wins(tmp_path: Path) -> None:
    gh = tmp_path / "elsewhere"
    p = plan("grok", tmp_path, _env(tmp_path, GROK_HOME=str(gh)))
    assert p.config_path == gh / "config.toml"
    assert p.hooks_path == gh / "hooks" / "coordinator.json"


def test_grok_binary_found_on_path(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / _exe_name("grok")
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert os.path.normcase(plan("grok", tmp_path, {"PATH": str(bindir)}).binary) == os.path.normcase(str(exe))
    assert plan("grok", tmp_path, _env(tmp_path)).binary is None


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_mistral_paths_from_home(tmp_path: Path, platform) -> None:
    p = plan("mistral", tmp_path, _env(tmp_path), platform)
    assert p.config_path == tmp_path / ".vibe" / "config.toml"
    assert p.hooks_path == tmp_path / ".vibe" / "hooks.toml"
    assert p.instructions_path == tmp_path / ".vibe" / "AGENTS.md"
    assert p.skills_dir == tmp_path / ".vibe" / "skills"
    assert any("[[mcp_servers]]" in c and "this-repo and reference-library" in c for c in p.changes)
    assert p.host_provides and p.unreachable


def test_mistral_home_env_wins(tmp_path: Path) -> None:
    vh = tmp_path / "elsewhere"
    p = plan("mistral", tmp_path, _env(tmp_path, VIBE_HOME=str(vh)))
    assert p.config_path == vh / "config.toml"
    assert p.hooks_path == vh / "hooks.toml"


def test_mistral_binary_is_vibe_not_mistral(tmp_path: Path) -> None:
    # The Mistral CLI is `vibe`; a `mistral` binary on PATH must NOT be detected.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    vibe = bindir / _exe_name("vibe")
    vibe.write_text("#!/bin/sh\n")
    vibe.chmod(0o755)
    (bindir / _exe_name("mistral")).write_text("#!/bin/sh\n")
    assert os.path.normcase(plan("mistral", tmp_path, {"PATH": str(bindir)}).binary) == os.path.normcase(str(vibe))
    assert plan("mistral", tmp_path, _env(tmp_path)).binary is None


def test_unknown_host_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        plan("gemini", tmp_path, _env(tmp_path))


@pytest.mark.parametrize("platform,key", [("win32", "USERPROFILE"), ("darwin", "HOME"), ("linux", "HOME")])
def test_resolve_home_key_per_platform(tmp_path: Path, platform, key) -> None:
    other = "HOME" if key == "USERPROFILE" else "USERPROFILE"
    env = {key: str(tmp_path / "right"), other: str(tmp_path / "wrong")}
    assert resolve_home(env, platform) == tmp_path / "right"


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_codex_paths_from_home(tmp_path: Path, platform) -> None:
    p = plan("codex", None, _env(tmp_path, HOME=str(tmp_path), USERPROFILE=str(tmp_path)), platform)
    assert isinstance(p, HostPlan)
    assert p.config_path == tmp_path / ".codex" / "config.toml"
    assert p.hooks_path == tmp_path / ".codex" / "hooks.json"
    assert not hasattr(p, "hooks_fragment")
    assert p.changes and p.host_provides and p.unreachable


def test_codex_home_env_wins(tmp_path: Path) -> None:
    ch = tmp_path / "elsewhere"
    p = plan("codex", tmp_path, _env(tmp_path, CODEX_HOME=str(ch)))
    assert p.config_path == ch / "config.toml"
    assert p.skills_dir == ch / "skills"


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_agy_paths_from_home(tmp_path: Path, platform) -> None:
    p = plan("agy", tmp_path, _env(tmp_path), platform)
    assert p.config_path == tmp_path / ".gemini" / "config" / "mcp_config.json"
    assert p.hooks_path == tmp_path / ".gemini" / "config" / "hooks.json"
    assert p.changes and p.host_provides and p.unreachable


@pytest.mark.parametrize("host", ["codex", "agy", "grok", "mistral"])
def test_plan_names_no_hooks_fragment(tmp_path: Path, host) -> None:
    p = plan(host, tmp_path, _env(tmp_path))
    assert not hasattr(p, "hooks_fragment")
    assert not any("fragment" in c for c in p.changes)


def test_binary_absent_is_none(tmp_path: Path) -> None:
    env = _env(tmp_path)
    assert plan("agy", tmp_path, env).binary is None
    assert plan("codex", tmp_path, env, "linux").binary is None


def test_agy_binary_found_on_path(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / _exe_name("agy")
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert os.path.normcase(plan("agy", tmp_path, {"PATH": str(bindir)}).binary) == os.path.normcase(str(exe))


def _user_bin_agy(home: Path) -> Path:
    userbin = home / ".local" / "bin"
    userbin.mkdir(parents=True)
    exe = userbin / _exe_name("agy")
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return exe


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_agy_binary_found_in_user_bin_dir_off_path(tmp_path: Path, platform) -> None:
    exe = _user_bin_agy(tmp_path)
    got = plan("agy", tmp_path, _env(tmp_path), platform).binary
    assert got is not None and os.path.normcase(got) == os.path.normcase(str(exe))


def test_agy_user_bin_dir_derives_from_resolved_home(tmp_path: Path) -> None:
    exe = _user_bin_agy(tmp_path)
    got = plan("agy", None, _env(tmp_path, HOME=str(tmp_path)), "linux").binary
    assert got is not None and os.path.normcase(got) == os.path.normcase(str(exe))


def test_agy_user_bin_dir_not_searched_on_windows(tmp_path: Path) -> None:
    _user_bin_agy(tmp_path)
    assert plan("agy", tmp_path, _env(tmp_path), "win32").binary is None


def test_agy_path_hit_wins_over_user_bin_dir(tmp_path: Path) -> None:
    _user_bin_agy(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / _exe_name("agy")
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    got = plan("agy", tmp_path, {"PATH": str(bindir)}, "linux").binary
    assert os.path.normcase(got) == os.path.normcase(str(exe))


def test_user_bin_dir_is_agy_only(tmp_path: Path) -> None:
    userbin = tmp_path / ".local" / "bin"
    userbin.mkdir(parents=True)
    exe = userbin / _exe_name("grok")
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert plan("grok", tmp_path, _env(tmp_path), "linux").binary is None


def test_codex_binary_via_resolve_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fnm = "/x/fnm/node-versions/v24/installation"
    codex_js = f"{fnm}/lib/node_modules/@openai/codex/bin/codex.js"
    monkeypatch.setattr(host_targets, "resolve_codex", lambda platform, env: [f"{fnm}/bin/node", codex_js])
    binary = plan("codex", tmp_path, _env(tmp_path)).binary
    assert binary == codex_js
    assert not binary.replace("\\", "/").endswith("/node")


def test_codex_single_element_argv_reports_that_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(host_targets, "resolve_codex", lambda platform, env: ["/usr/bin/codex"])
    assert plan("codex", tmp_path, _env(tmp_path)).binary == "/usr/bin/codex"


def test_codex_falls_back_to_which_when_resolver_misses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / _exe_name("codex")
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)

    def miss(platform, env):
        raise host_targets.CodexUnavailable("none")

    monkeypatch.setattr(host_targets, "resolve_codex", miss)
    assert os.path.normcase(plan("codex", tmp_path, {"PATH": str(bindir)}).binary) == os.path.normcase(str(exe))


def test_plan_writes_nothing(tmp_path: Path) -> None:
    env = _env(tmp_path)
    plan("codex", tmp_path, env)
    plan("agy", tmp_path, env)
    plan("mistral", tmp_path, env)
    assert list(tmp_path.iterdir()) == []
