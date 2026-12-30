
from __future__ import annotations

import os

import pytest

from coordinator_core import _agent_klabauter_root as _agent_klabauter_root_mod
from coordinator_core import resolve_coordinator_clone as rcc
from pathlib import Path


def _clear_env(monkeypatch) -> None:
    for var in (
        "COORDINATOR_CLONE",
        "COORDINATOR_ROOT",
        "CLAUDE_PLUGIN_ROOT",
        "COORDINATOR_SOURCE_MODE",
        "COORDINATOR_SETTINGS_HOME",
        "CLAUDE_HOME",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    _clear_env(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setattr(rcc, "_registry_content_root", lambda: None)
    monkeypatch.setattr(rcc, "_registry_live_path", lambda: None)
    return home


def test_mode_passthrough_git_ops_on_coordinator_clone(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_CLONE", "/anything")
    assert rcc._resolve_source_mode("git-ops") == "passthrough"


def test_mode_passthrough_content_on_plugin_root_or_coordinator_root(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/anything")
    assert rcc._resolve_source_mode("content") == "passthrough"
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT")
    monkeypatch.setenv("COORDINATOR_ROOT", "/anything")
    assert rcc._resolve_source_mode("content") == "passthrough"


def test_mode_explicit_dev_or_oss(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    assert rcc._resolve_source_mode("git-ops") == "dev"
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "oss")
    assert rcc._resolve_source_mode("git-ops") == "oss"


def test_mode_explicit_invalid_value_fails_loud(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "bogus")
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="bogus"):
        rcc._resolve_source_mode("git-ops")


def test_mode_no_source_found_fails_loud(isolated_home) -> None:
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="no coordinator source found"):
        rcc._resolve_source_mode("git-ops")


def test_mode_no_source_found_carries_no_source_found_flag(isolated_home) -> None:
    with pytest.raises(rcc.ResolveCoordinatorCloneError) as exc_info:
        rcc._resolve_source_mode("git-ops")
    assert exc_info.value.no_source_found is True


def test_mode_explicit_invalid_value_does_not_carry_no_source_found_flag(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    """A bad `COORDINATOR_SOURCE_MODE` value is an actionable misconfiguration,
    not "nothing to report" -- must NOT be classified alongside the silent
    no-source-anywhere case."""
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "bogus")
    with pytest.raises(rcc.ResolveCoordinatorCloneError) as exc_info:
        rcc._resolve_source_mode("git-ops")
    assert exc_info.value.no_source_found is False


def test_mode_oss_present_alone_resolves_oss(isolated_home) -> None:
    plugin_json = isolated_home / ".claude" / "plugins" / "agent-coordinator" / ".claude-plugin"
    plugin_json.mkdir(parents=True)
    (plugin_json / "plugin.json").write_text("{}")
    assert rcc._resolve_source_mode("git-ops") == "oss"


def test_mode_unmarked_sole_candidate_resolves_dev(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = isolated_home.parent / "candidate-clone"
    candidate.mkdir()
    monkeypatch.setattr(rcc, "_read_content_root", lambda: str(candidate))
    assert rcc._resolve_source_mode("git-ops") == "dev"


def test_mode_dev_marker_present_resolves_dev_even_with_oss(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = isolated_home.parent / "candidate-clone"
    candidate.mkdir()
    (candidate / ".coordinator-dev-repo").write_text("")
    monkeypatch.setattr(rcc, "_read_content_root", lambda: str(candidate))
    plugin_json = isolated_home / ".claude" / "plugins" / "agent-coordinator" / ".claude-plugin"
    plugin_json.mkdir(parents=True)
    (plugin_json / "plugin.json").write_text("{}")
    assert rcc._resolve_source_mode("git-ops") == "dev"


def test_mode_flat_layout_unmarked_no_manifest_resolves_dev(isolated_home) -> None:
    flat = isolated_home / ".claude" / "plugins" / "agent-coordinator"
    (flat / "schemas").mkdir(parents=True)
    (flat / "schemas" / "coordinator-registry.manifest.json").write_text("{}")
    assert rcc._resolve_source_mode("git-ops") == "dev"


def test_mode_flat_layout_bare_empty_dir_fails_loud(isolated_home) -> None:
    flat = isolated_home / ".claude" / "plugins" / "agent-coordinator"
    flat.mkdir(parents=True)
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="no coordinator source found"):
        rcc._resolve_source_mode("git-ops")


def test_clone_root_flat_unmarked_no_manifest_resolves(isolated_home) -> None:
    flat = isolated_home / ".claude" / "plugins" / "agent-coordinator"
    (flat / ".git").mkdir(parents=True)
    assert rcc.resolve_clone_root() == str(flat)


def test_mode_registry_ranks_above_pointer_file(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(rcc, "_registry_content_root", lambda: str(tmp_path / "registry-nonexistent"))
    monkeypatch.setattr(rcc, "_registry_live_path", lambda: None)
    pointer_candidate = tmp_path / "pointer-candidate"
    pointer_candidate.mkdir()
    (pointer_candidate / ".coordinator-dev-repo").write_text("")
    monkeypatch.setattr(rcc, "_read_content_root", lambda: str(pointer_candidate))

    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="no coordinator source found"):
        rcc._resolve_source_mode("git-ops")


def test_mode_unmarked_candidate_plus_oss_is_ambiguous(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate = isolated_home.parent / "candidate-clone"
    candidate.mkdir()
    monkeypatch.setattr(rcc, "_read_content_root", lambda: str(candidate))
    plugin_json = isolated_home / ".claude" / "plugins" / "agent-coordinator" / ".claude-plugin"
    plugin_json.mkdir(parents=True)
    (plugin_json / "plugin.json").write_text("{}")
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="ambiguous"):
        rcc._resolve_source_mode("git-ops")


def test_mode_ambiguous_does_not_carry_no_source_found_flag(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ambiguous-source failure is actionable (the message tells the
    operator to set `COORDINATOR_SOURCE_MODE`) -- it must not be silenced
    by a caller that only suppresses the truly-empty case."""
    candidate = isolated_home.parent / "candidate-clone"
    candidate.mkdir()
    monkeypatch.setattr(rcc, "_read_content_root", lambda: str(candidate))
    plugin_json = isolated_home / ".claude" / "plugins" / "agent-coordinator" / ".claude-plugin"
    plugin_json.mkdir(parents=True)
    (plugin_json / "plugin.json").write_text("{}")
    with pytest.raises(rcc.ResolveCoordinatorCloneError) as exc_info:
        rcc._resolve_source_mode("git-ops")
    assert exc_info.value.no_source_found is False


def test_clone_root_dev_env_var_must_have_git(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    clone = tmp_path / "clone-no-git"
    clone.mkdir()
    monkeypatch.setenv("COORDINATOR_CLONE", str(clone))
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="no .git directory"):
        rcc.resolve_clone_root()


def test_clone_root_dev_env_var_with_git_wins(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    clone = tmp_path / "clone-with-git"
    (clone / ".git").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_CLONE", str(clone))
    assert rcc.resolve_clone_root() == str(clone)


def test_clone_root_dev_falls_through_registry_to_pointer_to_flat(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    content_root = tmp_path / "content-root"
    (content_root / ".git").mkdir(parents=True)
    monkeypatch.setattr(rcc, "_read_content_root", lambda: str(content_root))
    assert rcc.resolve_clone_root() == str(content_root)


def test_clone_root_oss_mode_requires_flat_git(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "oss")
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="OSS mode selected"):
        rcc.resolve_clone_root()
    flat = isolated_home / ".claude" / "plugins" / "agent-coordinator"
    (flat / ".git").mkdir(parents=True)
    assert rcc.resolve_clone_root() == str(flat)


def test_clone_root_fail_loud_when_nothing_resolves(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    monkeypatch.setattr(rcc, "_read_content_root", lambda: "")
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="no git-backed coordinator clone found"):
        rcc.resolve_clone_root()


def test_content_root_passthrough_plugin_root(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "plugin-root"
    root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert rcc.resolve_content_root() == str(root)


def test_content_root_plugin_root_must_exist(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", "/does/not/exist")
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="does not exist"):
        rcc.resolve_content_root()


def test_content_root_dev_registry_live_path_wins_over_cache(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    live = tmp_path / "live-clone"
    live.mkdir()
    monkeypatch.setattr(rcc, "_registry_live_path", lambda: str(live))
    monkeypatch.setattr(rcc, "_newest_cache_dir", lambda: "/should/not/be/used")
    assert rcc.resolve_content_root() == str(live)


def test_content_root_dev_pointer_appends_coordinator_subdir(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    content_root = tmp_path / "content-root"
    (content_root / "coordinator").mkdir(parents=True)
    monkeypatch.setattr(rcc, "_read_content_root", lambda: str(content_root))
    assert rcc.resolve_content_root() == str(content_root / "coordinator")


def test_content_root_oss_mode_uses_newest_cache(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "oss")
    cache_parent = isolated_home / ".claude" / "plugins" / "cache" / "agent-coordinator" / "coordinator"
    (cache_parent / "2.9.0").mkdir(parents=True)
    (cache_parent / "2.10.0").mkdir(parents=True)
    assert rcc.resolve_content_root() == str(cache_parent / "2.10.0")


def test_content_root_fail_loud_when_nothing_resolves(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    monkeypatch.setattr(rcc, "_read_content_root", lambda: "")
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="no readable coordinator content root found"):
        rcc.resolve_content_root()


def test_newest_cache_numeric_not_lexicographic(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    cache_parent = tmp_path / ".claude" / "plugins" / "cache" / "agent-coordinator" / "coordinator"
    (cache_parent / "2.9.0").mkdir(parents=True)
    (cache_parent / "2.10.0").mkdir(parents=True)
    assert rcc._newest_cache_dir() == str(cache_parent / "2.10.0")


def test_newest_cache_none_when_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert rcc._newest_cache_dir() is None


def test_pointer_durable_wins_over_legacy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_home = tmp_path / "settings-home"
    (settings_home / "machine-local").mkdir(parents=True)
    (settings_home / "machine-local" / ".coordinator-content-root").write_text("/from-durable\n")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))

    legacy_home = tmp_path / "legacy-home"
    (legacy_home / ".claude").mkdir(parents=True)
    (legacy_home / ".claude" / ".coordinator-content-root").write_text("/from-legacy\n")
    monkeypatch.setenv("CLAUDE_HOME", str(legacy_home))

    assert rcc._read_content_root() == "/from-durable"


def test_pointer_falls_back_to_legacy_when_durable_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home-empty"))
    legacy_home = tmp_path / "legacy-home"
    (legacy_home / ".claude").mkdir(parents=True)
    (legacy_home / ".claude" / ".coordinator-content-root").write_text("/from-legacy\n")
    monkeypatch.setenv("CLAUDE_HOME", str(legacy_home))

    assert rcc._read_content_root() == "/from-legacy"


def test_pointer_empty_when_neither_present(isolated_home) -> None:
    assert rcc._read_content_root() == ""


# --- _registry_live_path: no-subprocess common path (2026-07-28 fix) ---------
#
# Spec backlink: hot-path-spawn defect — `_registry_live_path` was CLI-only
# (`machine-local get plugin.mirrors.agent-coordinator.live_path`), so every
# `resolve_content_root()` call on a machine with `machine-local` on PATH
# spawned a subprocess (~80ms warm) on this rung even though it sits on the
# COMMON path (rung 3 of 7 in `resolve_content_root`), not a last resort. See
# `_registry_live_path`'s own docstring for the narrative; these tests assert
# the fix by BEHAVIOUR (spawn count), not timing, since timing is flaky.


def test_registry_live_path_resolves_without_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rcc, "registry_get", lambda key: "/from-registry-toml" if key == "plugin.mirrors.agent-coordinator.live_path" else None
    )

    def _fail_if_called(*args, **kwargs):  # pragma: no cover - only reached on regression
        raise AssertionError("subprocess.run must not be called when registry_get resolves the key")

    monkeypatch.setattr(_agent_klabauter_root_mod.subprocess, "run", _fail_if_called)

    assert rcc._registry_live_path() == "/from-registry-toml"


def test_registry_live_path_falls_back_to_cli_when_registry_get_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rcc, "registry_get", lambda key: None)
    monkeypatch.setattr(rcc, "_machine_local_get", lambda key: "/from-cli-fallback")

    assert rcc._registry_live_path() == "/from-cli-fallback"


def test_resolve_content_root_common_path_spawns_no_subprocess(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_env(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    monkeypatch.setattr(rcc, "_registry_content_root", lambda: None)

    live = tmp_path / "live-content-root"
    live.mkdir()
    monkeypatch.setattr(rcc, "registry_get", lambda key: str(live) if key == "plugin.mirrors.agent-coordinator.live_path" else None)

    def _fail_if_called(*args, **kwargs):  # pragma: no cover - only reached on regression
        raise AssertionError("resolve_content_root must not spawn a subprocess on the common path")

    monkeypatch.setattr(_agent_klabauter_root_mod.subprocess, "run", _fail_if_called)

    assert rcc.resolve_content_root() == str(live)


def test_main_usage_error_wrong_arg_count(capsys: pytest.CaptureFixture[str]) -> None:
    assert rcc.main([]) == 2
    assert rcc.main(["--clone-root", "extra"]) == 2


def test_main_usage_error_unknown_flag(capsys: pytest.CaptureFixture[str]) -> None:
    assert rcc.main(["--bogus"]) == 2


def test_main_resolution_failure_returns_1(isolated_home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    monkeypatch.setattr(rcc, "_read_content_root", lambda: "")
    assert rcc.main(["--clone-root"]) == 1
    assert "no git-backed coordinator clone found" in capsys.readouterr().err


def test_main_success_prints_path_no_trailing_newline(isolated_home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    root = tmp_path / "plugin-root"
    root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert rcc.main(["--content-root"]) == 0
    out = capsys.readouterr().out
    assert out == str(root)


def test_main_accepts_legacy_aliases(isolated_home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    root = tmp_path / "plugin-root"
    root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    assert rcc.main(["--for-content"]) == 0


def _raise_unresolved() -> str:
    raise rcc.ResolveCoordinatorCloneError("ladder exhausted")


def _empty_settings_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    sh = tmp_path / "sh"
    (sh / "bin").mkdir(parents=True)
    monkeypatch.setattr("coordinator_core._settings_home.settings_home", lambda: sh)
    return sh


def test_main_content_root_falls_back_in_process_with_advisory_and_argv(
    isolated_home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import subprocess

    sh = _empty_settings_home(monkeypatch, tmp_path)
    monkeypatch.setattr(rcc, "resolve_content_root", _raise_unresolved)

    def _no_spawn(*a, **k):
        raise AssertionError("the fallback must not spawn")

    monkeypatch.setattr(subprocess, "run", _no_spawn)
    monkeypatch.setattr(subprocess, "Popen", _no_spawn)

    assert rcc.main(["--content-root"]) == 0
    captured = capsys.readouterr()
    assert os.path.isdir(captured.out)
    assert "advisory: settings-home resolver family missing" in captured.err
    assert "resolve-coordinator-clone" in captured.err
    assert f"settings_home={sh}" in captured.err
    assert "argv=['--content-root']" in captured.err


def test_main_content_root_fallback_without_a_missing_family_still_records_argv(
    isolated_home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    sh = _empty_settings_home(monkeypatch, tmp_path)
    monkeypatch.setattr(rcc, "resolve_content_root", _raise_unresolved)
    monkeypatch.setattr(rcc, "family_advisory", lambda: (str(sh), ""))

    assert rcc.main(["--for-content"]) == 0
    err = capsys.readouterr().err
    assert err == f"settings_home={sh} argv=['--for-content']\n"


def test_main_content_root_clean_success_stays_silent_on_stderr(
    isolated_home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    root = tmp_path / "plugin-root"
    root.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    _empty_settings_home(monkeypatch, tmp_path)

    assert rcc.main(["--content-root"]) == 0
    captured = capsys.readouterr()
    assert captured.out == str(root)
    assert captured.err == ""


def test_main_content_root_exits_1_naming_every_rung_when_all_fail(
    isolated_home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from coordinator_core.ops import content_root_resolve as crr

    sh = _empty_settings_home(monkeypatch, tmp_path)
    monkeypatch.setattr(rcc, "resolve_content_root", _raise_unresolved)
    monkeypatch.setattr(crr, "resolve_plugin_content_root", lambda: (None, "unresolved"))

    assert rcc.main(["--content-root"]) == 1
    err = capsys.readouterr().err
    assert "ladder exhausted" in err
    for rung in ("content-ladder", "clone-root", "engine-checkout"):
        assert rung in err
    assert f"settings_home={sh}" in err


def test_main_clone_root_failure_is_unchanged_by_the_content_fallback(
    isolated_home, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    monkeypatch.setattr(rcc, "_read_content_root", lambda: "")
    assert rcc.main(["--clone-root"]) == 1
    err = capsys.readouterr().err
    assert "settings_home=" not in err


def test_family_advisory_failure_does_not_replace_the_resolved_answer(
    isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from coordinator_core.install import resolver_family

    sh = _empty_settings_home(monkeypatch, tmp_path)

    def _boom(*_a, **_k):
        raise RuntimeError("stat exploded")

    monkeypatch.setattr(resolver_family, "expected_names", _boom)
    home, advisory = rcc.family_advisory()
    assert home == str(sh)
    assert advisory.startswith("advisory: family check failed:")
    assert "stat exploded" in advisory


def _market_cache(home: Path, market: str, *versions: str) -> Path:
    base = home / ".claude" / "plugins" / "cache" / market / "coordinator"
    for v in versions:
        (base / v).mkdir(parents=True)
    return base


def _register(home: Path, market: str, version: str, install_path: Path) -> None:
    import json

    registry = {"plugins": {f"coordinator@{market}": [{"scope": "user", "version": version, "installPath": str(install_path)}]}}
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text(json.dumps(registry), encoding="utf-8")


def test_newest_cache_finds_an_agent_coordinator_only_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    base = _market_cache(tmp_path, "agent-coordinator", "0.1.13", "0.1.14")
    assert rcc._newest_cache_dir() == str(base / "0.1.14")


def test_newest_cache_ignores_the_retired_market(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    _market_cache(tmp_path, "coordinator-claude", "4.6.26")
    assert rcc._newest_cache_dir() is None
    base = _market_cache(tmp_path, "agent-coordinator", "1.0.0")
    assert rcc._newest_cache_dir() == str(base / "1.0.0")


def test_registry_install_beats_a_newer_unregistered_cache(isolated_home, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    monkeypatch.setattr(rcc, "_read_content_root", lambda: None)
    registered = _market_cache(isolated_home, "agent-coordinator", "0.1.14")
    _market_cache(isolated_home, "coordinator-claude", "0.1.20")
    _register(isolated_home, "agent-coordinator", "0.1.14", registered / "0.1.14")
    path, rung, _why, _rejected = rcc.resolve_content_root_explained()
    assert (path, rung) == (str(registered / "0.1.14"), "registry_install")
    assert rcc.resolve_content_root_spawn_free() == str(registered / "0.1.14")


def test_registry_live_path_beats_registry_install(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    live = tmp_path / "live-clone"
    live.mkdir()
    registered = _market_cache(isolated_home, "agent-coordinator", "0.1.14")
    _register(isolated_home, "agent-coordinator", "0.1.14", registered / "0.1.14")
    monkeypatch.setattr(rcc, "_registry_live_path", lambda: str(live))
    path, rung, _why, _rejected = rcc.resolve_content_root_explained()
    assert (path, rung) == (str(live), "registry_live_path")


def _scoped_registry(home: Path, tmp_path: Path, *, foreign_newer: bool) -> dict[str, Path]:
    """User cache 0.1.10 plus either a project record for `repo` (0.1.12) or a newer record (0.1.20) for another repo."""
    import json

    market = _market_cache(home, "agent-coordinator", "0.1.10", "0.1.12", "0.1.20")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    other = tmp_path / "elsewhere"
    user = {"scope": "user", "version": "0.1.10", "installPath": str(market / "0.1.10")}
    if foreign_newer:
        scoped = {"scope": "project", "version": "0.1.20", "installPath": str(market / "0.1.20"), "projectPath": str(other)}
    else:
        scoped = {"scope": "project", "version": "0.1.12", "installPath": str(market / "0.1.12"), "projectPath": str(repo)}
    (home / ".claude" / "plugins" / "installed_plugins.json").write_text(
        json.dumps({"plugins": {"coordinator@agent-coordinator": [user, scoped]}}), encoding="utf-8")
    return {"repo": repo, "user": market / "0.1.10", "proj": market / "0.1.12", "newer": market / "0.1.20"}


@pytest.mark.parametrize("mode", ["dev", "oss"])
def test_matching_project_record_wins_through_both_bare_resolvers(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", mode)
    monkeypatch.setenv("USERPROFILE", str(isolated_home))
    monkeypatch.setattr(rcc, "_read_content_root", lambda: None)
    paths = _scoped_registry(isolated_home, tmp_path, foreign_newer=False)
    norm = os.path.normcase
    path, rung, _why, _rejected = rcc.resolve_content_root_explained(paths["repo"])
    assert (norm(path), rung) == (norm(str(paths["proj"])), "registry_install")
    assert norm(rcc.resolve_content_root_spawn_free(repo_root=paths["repo"])) == norm(str(paths["proj"]))
    other = tmp_path / "unrelated"
    other.mkdir()
    assert norm(rcc.resolve_content_root_explained(other)[0]) != norm(str(paths["proj"]))
    monkeypatch.chdir(paths["repo"])
    assert norm(rcc.resolve_content_root()) == norm(str(paths["proj"]))
    assert norm(rcc.resolve_content_root_spawn_free()) == norm(str(paths["proj"]))


@pytest.mark.parametrize("mode", ["dev", "oss"])
def test_nonmatching_newer_project_record_neither_wins_nor_ages_the_user_cache(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str) -> None:
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", mode)
    monkeypatch.setenv("USERPROFILE", str(isolated_home))
    monkeypatch.setattr(rcc, "_read_content_root", lambda: None)
    paths = _scoped_registry(isolated_home, tmp_path, foreign_newer=True)
    norm = os.path.normcase
    path, rung, _why, rejected = rcc.resolve_content_root_explained(paths["repo"])
    assert (norm(path), rung) == (norm(str(paths["user"])), "registry_install")
    assert not any("older-than-installed" in r for r in rejected)
    assert norm(rcc.resolve_content_root_spawn_free(repo_root=paths["repo"])) == norm(str(paths["user"]))


def _configured_box(isolated_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, marked: bool = True, configured: bool = True) -> dict[str, Path]:
    """A registry-installed 0.1.14 cache plus a registry `repos.content_root` DoE tree (payload under `coordinator/`)."""
    monkeypatch.setenv("COORDINATOR_SOURCE_MODE", "dev")
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("USERPROFILE", str(isolated_home))
    market = _market_cache(isolated_home, "agent-coordinator", "0.1.14")
    _register(isolated_home, "agent-coordinator", "0.1.14", market / "0.1.14")
    tree = tmp_path / "coordinator-content-repo"
    (tree / "coordinator").mkdir(parents=True)
    if marked:
        (tree / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    root = str(tree) if configured else None
    monkeypatch.setattr(rcc, "_read_content_root", lambda: None)
    monkeypatch.setattr(rcc, "_registry_content_root", lambda: root)
    monkeypatch.setattr(rcc, "_registry_content_root_spawn_free", lambda environ=None: root)
    monkeypatch.setattr(rcc, "_registry_live_path_spawn_free", lambda environ=None: None)
    return {"cache": market / "0.1.14", "checkout": tree / "coordinator", "tree": tree}


def test_configured_content_root_checkout_beats_a_registered_cache_in_both_bare_resolvers(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    paths = _configured_box(isolated_home, monkeypatch, tmp_path)
    norm = os.path.normcase
    path, rung, why, _rejected = rcc.resolve_content_root_explained(tmp_path)
    assert (norm(path), rung) == (norm(str(paths["checkout"])), "registry_content_root") and "cache" in why
    assert norm(rcc.resolve_content_root_spawn_free(repo_root=tmp_path)) == norm(str(paths["checkout"]))


def test_case_d_without_a_configured_checkout_both_bare_resolvers_return_the_registered_cache(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    paths = _configured_box(isolated_home, monkeypatch, tmp_path, configured=False)
    norm = os.path.normcase
    path, rung, _why, _rejected = rcc.resolve_content_root_explained(tmp_path)
    assert (norm(path), rung) == (norm(str(paths["cache"])), "registry_install")
    assert norm(rcc.resolve_content_root_spawn_free(repo_root=tmp_path)) == norm(str(paths["cache"]))


def test_an_unmarked_or_cache_rooted_content_root_does_not_outrank_the_registered_cache(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    paths = _configured_box(isolated_home, monkeypatch, tmp_path, marked=False)
    norm = os.path.normcase
    assert norm(rcc.resolve_content_root_explained(tmp_path)[0]) == norm(str(paths["cache"]))
    assert norm(rcc.resolve_content_root_spawn_free(repo_root=tmp_path)) == norm(str(paths["cache"]))
    assert rcc._configured_content_checkout(str(paths["cache"].parent)) is None
    (paths["cache"] / ".coordinator-dev-repo").write_text("", encoding="utf-8")
    (paths["cache"] / "coordinator").mkdir()
    assert rcc._configured_content_checkout(str(paths["cache"])) is None


def test_registry_live_path_still_outranks_the_configured_content_root(isolated_home, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _configured_box(isolated_home, monkeypatch, tmp_path)
    live = tmp_path / "live-clone"
    live.mkdir()
    monkeypatch.setattr(rcc, "_registry_live_path", lambda: str(live))
    monkeypatch.setattr(rcc, "_registry_live_path_spawn_free", lambda environ=None: str(live))
    assert rcc.resolve_content_root_explained(tmp_path)[:2] == (str(live), "registry_live_path")
    assert rcc.resolve_content_root_spawn_free(repo_root=tmp_path) == str(live)
