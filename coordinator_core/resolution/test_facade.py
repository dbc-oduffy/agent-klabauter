"""Tests for coordinator_core.resolution.facade — the Tier-A resolution
facade's two structurally-distinct guard methods.

Spec backlink: docs/plans/2026-07-21-canonical-resolution-engine.md § W1-A1 [DEAD-CITATION: plan file never committed to this repo]
Bash-parity fixture reuse: coordinator_core/test_trusted_root_guard.py
"""

from __future__ import annotations

import os
import shutil

import pytest

import coordinator_core.resolution.facade as facade_module
from coordinator_core.resolution.facade import (
    OperatorConfigError,
    guard_plugin_root,
    probe_engine_reachability,
    resolve_operator_config,
)
from coordinator_core.trusted_root_guard import (
    UntrustedRootError,
    coordinator_trusted_root_guard,
)
from pathlib import Path


pytestmark = pytest.mark.complete


def _guard_env(**overrides):
    base = {"HOME": "/home/tester", "CLAUDE_HOME": "", "COORDINATOR_PLUGIN_ROOT_TRUSTED": ""}
    base.update(overrides)
    if base["CLAUDE_HOME"] == "":
        base.pop("CLAUDE_HOME")
    return base


def test_resolve_operator_config_never_invokes_trust_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        facade_module,
        "coordinator_trusted_root_guard",
        lambda **kwargs: calls.append(kwargs) or True,
    )

    settings_home = tmp_path / "settings-home"
    settings_home.mkdir()
    agent_klabauter_root = tmp_path / "agent-klabauter"
    (agent_klabauter_root / "coordinator" / "bin").mkdir(parents=True)
    content_root = tmp_path / "content-clone"
    content_root.mkdir()

    env = {
        "COORDINATOR_SETTINGS_HOME": str(settings_home),
        "HOME": str(tmp_path / "home"),
    }
    (settings_home / "machine-local").mkdir(parents=True, exist_ok=True)
    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.agent_klabauter\" = '{agent_klabauter_root}'\n"
    )
    (settings_home / "machine-local" / ".coordinator-content-root").write_text(str(content_root) + "\n")

    result = resolve_operator_config(env=env)

    assert calls == []
    assert result == {
        "settings_home": str(settings_home),
        "agent_klabauter_bin": str(agent_klabauter_root / "coordinator" / "bin"),
        "agent_klabauter_root": str(agent_klabauter_root),
        "content_root": str(content_root),
    }


def test_guard_plugin_root_always_routes_through_trust_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def _spy(**kwargs) -> bool:
        calls.append(kwargs)
        return True

    monkeypatch.setattr(facade_module, "coordinator_trusted_root_guard", _spy)

    env = _guard_env()
    result = guard_plugin_root("/home/tester/.claude/x", mode="fail-loud", env=env)

    assert result is True
    assert len(calls) == 1
    assert calls[0]["mode"] == "fail-loud"
    assert calls[0]["root"] == "/home/tester/.claude/x"
    assert calls[0]["env"] == env


@pytest.mark.parametrize(
    "mode,root,env",
    [
        ("fail-loud", "/home/tester/.claude/x", _guard_env()),
        ("fail-open", "/home/tester/.claude/x", _guard_env()),
        ("fail-open", "/tmp/evil", _guard_env()),
        ("fail-open", "", _guard_env()),
        ("fail-open", "/does/not/exist/anywhere", _guard_env()),
        ("fail-open", "/home/tester/.claude/../../tmp/evil", _guard_env()),
        (
            "fail-loud",
            "/home/tester/.claude/../../tmp/evil",
            _guard_env(COORDINATOR_PLUGIN_ROOT_TRUSTED="1"),
        ),
        ("fail-open", "/tmp/some/plugin/dir", _guard_env(COORDINATOR_PLUGIN_ROOT_TRUSTED="1")),
    ],
)
def test_guard_plugin_root_matches_delegate_across_fixture_matrix(mode, root, env) -> None:
    try:
        expected = coordinator_trusted_root_guard(mode=mode, root=root, env=env)
    except UntrustedRootError:
        with pytest.raises(UntrustedRootError):
            guard_plugin_root(root, mode=mode, env=env)
        return

    assert guard_plugin_root(root, mode=mode, env=env) == expected


def test_guard_plugin_root_fail_loud_untrusted_raises_parity() -> None:
    env = _guard_env()
    with pytest.raises(UntrustedRootError):
        coordinator_trusted_root_guard(mode="fail-loud", root="/tmp/evil", env=env)
    with pytest.raises(UntrustedRootError):
        guard_plugin_root("/tmp/evil", mode="fail-loud", env=env)


def test_guard_plugin_root_mode_empty_raises_value_error_parity() -> None:
    env = _guard_env()
    with pytest.raises(ValueError):
        coordinator_trusted_root_guard(mode="", root="/tmp/evil", env=env)
    with pytest.raises(ValueError):
        guard_plugin_root("/tmp/evil", mode="", env=env)


def test_guard_plugin_root_mode_unrecognized_raises_value_error_parity() -> None:
    env = _guard_env()
    with pytest.raises(ValueError):
        coordinator_trusted_root_guard(mode="fail-quiet", root="/tmp/evil", env=env)
    with pytest.raises(ValueError):
        guard_plugin_root("/tmp/evil", mode="fail-quiet", env=env)


def test_guard_plugin_root_content_root_sentinel_anchor_parity(tmp_path: Path) -> None:
    home = tmp_path
    (home / ".claude").mkdir()
    (home / ".claude" / ".coordinator-content-root").write_text(str(tmp_path / "content-clone") + "\n")
    env = {"HOME": str(home)}
    root = str(tmp_path / "content-clone" / "coordinator")

    expected = coordinator_trusted_root_guard(mode="fail-open", root=root, env=env)
    assert guard_plugin_root(root, mode="fail-open", env=env) == expected
    assert expected is True


def test_guard_plugin_root_registry_content_root_anchor_parity(tmp_path: Path) -> None:
    settings_home_dir = tmp_path / "settings-home"
    (settings_home_dir / "machine-local").mkdir(parents=True)
    registry_root = tmp_path / "from-registry"
    (settings_home_dir / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.content_root\" = '{registry_root}'\n"
    )
    home = tmp_path / "home"
    env = {"HOME": str(home), "COORDINATOR_SETTINGS_HOME": str(settings_home_dir)}
    root = str(registry_root / "coordinator")

    expected = coordinator_trusted_root_guard(mode="fail-open", root=root, env=env)
    assert guard_plugin_root(root, mode="fail-open", env=env) == expected
    assert expected is True


def test_guard_plugin_root_registry_agent_klabauter_anchor_parity(tmp_path: Path) -> None:
    settings_home_dir = tmp_path / "settings-home"
    (settings_home_dir / "machine-local").mkdir(parents=True)
    agent_klabauter_root = tmp_path / "agent-klabauter"
    (settings_home_dir / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.agent_klabauter\" = '{agent_klabauter_root}'\n"
    )
    home = tmp_path / "home"
    env = {"HOME": str(home), "COORDINATOR_SETTINGS_HOME": str(settings_home_dir)}
    root = str(agent_klabauter_root / "coordinator")

    expected = coordinator_trusted_root_guard(mode="fail-open", root=root, env=env)
    assert guard_plugin_root(root, mode="fail-open", env=env) == expected
    assert expected is True


@pytest.mark.skipif(os.name != "nt", reason="Windows path-spelling normalization")
def test_guard_plugin_root_windows_separator_and_case_normalization_parity(tmp_path: Path) -> None:
    home = tmp_path
    (home / ".claude").mkdir()
    clone = tmp_path / "content-clone"
    (home / ".claude" / ".coordinator-content-root").write_text(str(clone).replace("\\", "/") + "\n")
    env = {"HOME": str(home)}
    root = str(clone / "coordinator")

    expected = coordinator_trusted_root_guard(mode="fail-open", root=root, env=env)
    assert guard_plugin_root(root, mode="fail-open", env=env) == expected
    assert expected is True


@pytest.mark.skipif(os.name != "nt", reason="Windows path-spelling normalization")
def test_guard_plugin_root_windows_backslash_traversal_rejected_parity(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path)}
    root = str(tmp_path / ".claude") + "\\..\\..\\tmp\\evil"

    expected = coordinator_trusted_root_guard(mode="fail-open", root=root, env=env)
    assert guard_plugin_root(root, mode="fail-open", env=env) == expected
    assert expected is False


def _happy_env(tmp_path):
    settings_home = tmp_path / "settings-home"
    (settings_home / "machine-local").mkdir(parents=True)
    agent_klabauter_root = tmp_path / "agent-klabauter"
    (agent_klabauter_root / "coordinator" / "bin").mkdir(parents=True)
    content_root = tmp_path / "content-clone"
    content_root.mkdir()

    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.agent_klabauter\" = '{agent_klabauter_root}'\n"
    )
    (settings_home / "machine-local" / ".coordinator-content-root").write_text(str(content_root) + "\n")

    env = {
        "COORDINATOR_SETTINGS_HOME": str(settings_home),
        "HOME": str(tmp_path / "home"),
    }
    return env, settings_home, agent_klabauter_root, content_root


def test_resolve_operator_config_happy_path(tmp_path: Path) -> None:
    env, settings_home, agent_klabauter_root, content_root = _happy_env(tmp_path)

    result = resolve_operator_config(env=env)

    assert result == {
        "settings_home": str(settings_home),
        "agent_klabauter_bin": str(agent_klabauter_root / "coordinator" / "bin"),
        "agent_klabauter_root": str(agent_klabauter_root),
        "content_root": str(content_root),
    }


def test_resolve_operator_config_missing_agent_klabauter_root_registry_key_is_corrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env, settings_home, _agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    (settings_home / "machine-local" / "registry.local.toml").unlink()

    # Self-location (the last-resort __file__-based rung, added for the
    # registry-free OSS box) would otherwise resolve THIS module's own real
    # on-disk checkout here — this test wants the genuinely-missing-registry
    # case, so it forces that rung to miss too.
    import coordinator_core.trusted_root_guard as trusted_root_guard_module

    monkeypatch.setattr(
        trusted_root_guard_module, "_self_located_engine_root", lambda: ""
    )

    with pytest.raises(OperatorConfigError, match="agent_klabauter_root"):
        resolve_operator_config(env=env)


def test_resolve_operator_config_whitespace_only_sentinel_is_corrupt(tmp_path: Path) -> None:
    env, settings_home, _agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    (settings_home / "machine-local" / ".coordinator-content-root").write_text("   \n")

    with pytest.raises(OperatorConfigError, match="content_root"):
        resolve_operator_config(env=env)


def test_resolve_operator_config_traversal_segment_is_corrupt(tmp_path: Path) -> None:
    env, settings_home, _agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    (settings_home / "machine-local" / ".coordinator-content-root").write_text(
        str(tmp_path / "content-clone" / ".." / "evil") + "\n"
    )

    with pytest.raises(OperatorConfigError, match="content_root"):
        resolve_operator_config(env=env)


def test_resolve_operator_config_not_a_directory_is_corrupt(tmp_path: Path) -> None:
    env, settings_home, agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    not_a_dir = tmp_path / "not-a-real-directory"
    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.agent_klabauter\" = '{not_a_dir}'\n"
    )

    with pytest.raises(OperatorConfigError, match="agent_klabauter_root"):
        resolve_operator_config(env=env)


def test_resolve_operator_config_embedded_newline_from_list_registry_value_is_corrupt(
    tmp_path: Path,
) -> None:
    env, settings_home, agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.agent_klabauter\" = '{agent_klabauter_root}'\n"
        '"repos.content_root" = ["line-one", "line-two"]\n'
    )

    with pytest.raises(OperatorConfigError, match="content_root"):
        resolve_operator_config(env=env)


def test_resolve_operator_config_empty_content_root_with_legacy_pointer_resolves(tmp_path: Path) -> None:
    env, settings_home, _agent_klabauter_root, content_root = _happy_env(tmp_path)
    ml = settings_home / "machine-local"
    (ml / ".coordinator-content-root").unlink()
    (ml / ".coordinator-content-root").write_text(str(content_root) + "\n")  # private-name-ok: compat-fallback
    with (ml / "registry.local.toml").open("a") as f:
        f.write('"repos.content_root" = ""\n')

    result = resolve_operator_config(env=env)

    assert result["content_root"] == str(content_root)


def test_resolve_operator_config_unset_content_root_does_not_raise(tmp_path: Path) -> None:
    env, settings_home, _agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    (settings_home / "machine-local" / ".coordinator-content-root").unlink()

    result = resolve_operator_config(env=env)

    assert result["content_root"] == ""


def test_resolve_operator_config_agent_klabauter_bin_missing_subdir_is_corrupt(tmp_path: Path) -> None:
    env, settings_home, agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    shutil.rmtree(agent_klabauter_root / "coordinator" / "bin")

    with pytest.raises(OperatorConfigError, match="agent_klabauter_bin"):
        resolve_operator_config(env=env)


def test_resolve_operator_config_settings_home_whitespace_only_is_corrupt(tmp_path: Path) -> None:
    # `COORDINATOR_SETTINGS_HOME` pointed
    env, _settings_home, _agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    env["COORDINATOR_SETTINGS_HOME"] = "   "

    with pytest.raises(OperatorConfigError, match="settings_home"):
        resolve_operator_config(env=env)


def test_resolve_operator_config_settings_home_nonexistent_is_corrupt(tmp_path: Path) -> None:
    # `COORDINATOR_SETTINGS_HOME` pointed
    env, _settings_home, _agent_klabauter_root, _content_root_dir = _happy_env(tmp_path)
    env["COORDINATOR_SETTINGS_HOME"] = str(tmp_path / "no-such-settings-home")

    with pytest.raises(OperatorConfigError, match="settings_home"):
        resolve_operator_config(env=env)


def test_probe_engine_reachability_reachable_via_registry_reports_its_rung(tmp_path: Path) -> None:
    settings_home = tmp_path / "settings-home"
    (settings_home / "machine-local").mkdir(parents=True)
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.agent_klabauter\" = '{agent_klabauter_root}'\n"
    )
    env = {"COORDINATOR_SETTINGS_HOME": str(settings_home), "HOME": str(tmp_path / "home")}

    verdict = probe_engine_reachability(env=env)

    assert verdict.reachable is True
    assert verdict.rung == "registry repos.agent_klabauter"
    assert verdict.root == str(agent_klabauter_root)
    assert verdict.remediation is None


def test_probe_engine_reachability_unreachable_names_runnable_remediation_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "log-home"))
    env = {
        "COORDINATOR_SETTINGS_HOME": str(tmp_path / "no-such-settings-home"),
        "HOME": str(tmp_path / "home"),
    }

    verdict = probe_engine_reachability(env=env)

    assert verdict.reachable is False
    assert verdict.rung is None
    assert verdict.root is None
    assert verdict.remediation is not None
    assert "agent-klabauter install" in verdict.remediation
    assert not verdict.remediation.lstrip().startswith("/")
    assert "/coordinator:" not in verdict.remediation
    assert "engine route:" in verdict.remediation
    assert "did not run" in verdict.remediation
    assert "repos.agent_klabauter" in verdict.remediation
    assert "<settings-home>/state/engine-unreachable.log" in verdict.remediation
    assert "engine unreachable" not in verdict.remediation


def test_probe_engine_reachability_stale_registry_value_to_missing_dir_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "log-home"))
    settings_home = tmp_path / "settings-home"
    (settings_home / "machine-local").mkdir(parents=True)
    stale_root = tmp_path / "no-longer-on-disk"
    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.agent_klabauter\" = '{stale_root}'\n"
    )
    env = {"COORDINATOR_SETTINGS_HOME": str(settings_home), "HOME": str(tmp_path / "home")}

    verdict = probe_engine_reachability(env=env)

    assert verdict.reachable is False
    assert verdict.remediation is not None


def test_probe_engine_reachability_never_calls_trust_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    monkeypatch.setattr(
        facade_module,
        "coordinator_trusted_root_guard",
        lambda **kwargs: calls.append(kwargs) or True,
    )
    agent_klabauter_root = tmp_path / "agent-klabauter"
    agent_klabauter_root.mkdir()
    settings_home = tmp_path / "settings-home"
    (settings_home / "machine-local").mkdir(parents=True)
    (settings_home / "machine-local" / "registry.local.toml").write_text(
        f"\"repos.agent_klabauter\" = '{agent_klabauter_root}'\n"
    )
    env = {"COORDINATOR_SETTINGS_HOME": str(settings_home), "HOME": str(tmp_path / "home")}

    probe_engine_reachability(env=env)

    assert calls == []
