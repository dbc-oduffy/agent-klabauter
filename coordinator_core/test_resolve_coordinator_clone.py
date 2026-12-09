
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
    plugin_json = isolated_home / ".claude" / "plugins" / "coordinator-claude" / ".claude-plugin"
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
    plugin_json = isolated_home / ".claude" / "plugins" / "coordinator-claude" / ".claude-plugin"
    plugin_json.mkdir(parents=True)
    (plugin_json / "plugin.json").write_text("{}")
    assert rcc._resolve_source_mode("git-ops") == "dev"


def test_mode_flat_layout_unmarked_no_manifest_resolves_dev(isolated_home) -> None:
    flat = isolated_home / ".claude" / "plugins" / "coordinator-claude"
    (flat / "schemas").mkdir(parents=True)
    (flat / "schemas" / "coordinator-registry.manifest.json").write_text("{}")
    assert rcc._resolve_source_mode("git-ops") == "dev"


def test_mode_flat_layout_bare_empty_dir_fails_loud(isolated_home) -> None:
    flat = isolated_home / ".claude" / "plugins" / "coordinator-claude"
    flat.mkdir(parents=True)
    with pytest.raises(rcc.ResolveCoordinatorCloneError, match="no coordinator source found"):
        rcc._resolve_source_mode("git-ops")


def test_clone_root_flat_unmarked_no_manifest_resolves(isolated_home) -> None:
    flat = isolated_home / ".claude" / "plugins" / "coordinator-claude"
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
    plugin_json = isolated_home / ".claude" / "plugins" / "coordinator-claude" / ".claude-plugin"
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
    plugin_json = isolated_home / ".claude" / "plugins" / "coordinator-claude" / ".claude-plugin"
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
    flat = isolated_home / ".claude" / "plugins" / "coordinator-claude"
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
    cache_parent = isolated_home / ".claude" / "plugins" / "cache" / "coordinator-claude" / "coordinator"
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
    cache_parent = tmp_path / ".claude" / "plugins" / "cache" / "coordinator-claude" / "coordinator"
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
# (`machine-local get plugin.mirrors.coordinator-claude.live_path`), so every
# `resolve_content_root()` call on a machine with `machine-local` on PATH
# spawned a subprocess (~80ms warm) on this rung even though it sits on the
# COMMON path (rung 3 of 7 in `resolve_content_root`), not a last resort. See
# `_registry_live_path`'s own docstring for the narrative; these tests assert
# the fix by BEHAVIOUR (spawn count), not timing, since timing is flaky.


def test_registry_live_path_resolves_without_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        rcc, "registry_get", lambda key: "/from-registry-toml" if key == "plugin.mirrors.coordinator-claude.live_path" else None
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
    monkeypatch.setattr(rcc, "registry_get", lambda key: str(live) if key == "plugin.mirrors.coordinator-claude.live_path" else None)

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
