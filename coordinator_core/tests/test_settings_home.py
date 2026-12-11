"""
Tests for coordinator_core._settings_home — bootstrap-safe settings-home resolver.

Covers all three precedence rungs (AC1):
  1. COORDINATOR_SETTINGS_HOME override.
  2. CLAUDE_HOME override with COORDINATOR_SETTINGS_HOME unset.
  3. Default ~/.agent-coordinator-settings with both unset, and the
     existing-directory / stale-override rules against the legacy name.

Spec backlink: pln-repoint-coordinator-core-claud-56d805 § C1
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.testing import symlink_capability

from coordinator_core._settings_home import (
    FORBID_REAL_SETTINGS_HOME_ENV,
    LEGACY_SETTINGS_DIR_NAME,
    SETTINGS_DIR_NAME,
    default_settings_home,
    migrate_legacy_settings_home,
    settings_home_basename,
    warn_legacy_settings_home_beside_new,
    ClaudeConfigDivergenceError,
    RealSettingsHomeLeakError,
    SettingsHomeDivergenceError,
    check_claude_config_divergence,
    check_machine_local_divergence,
    claude_config_dir,
    home_dir,
    legacy_machine_local_dir,
    machine_local_dir,
    native_path_form,
    normalize_native_path,
    doubled_claude_home_parent,
    is_doubled_claude_home,
    reject_doubled_claude_home,
    settings_home,
)


def test_settings_home_uses_coordinator_settings_home_override(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "/tmp/explicit-settings-home")
    monkeypatch.setenv("CLAUDE_HOME", "/tmp/should-be-ignored")
    assert settings_home() == Path("/tmp/explicit-settings-home")


def test_settings_home_uses_claude_home_when_settings_home_unset(monkeypatch):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", "/tmp/custom-claude-home")
    assert settings_home() == Path("/tmp/custom-claude-home/.agent-coordinator-settings")


def test_settings_home_defaults_to_home_when_both_unset(monkeypatch):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: Path("/tmp/fake-home"))
    assert settings_home() == Path("/tmp/fake-home/.agent-coordinator-settings")


def test_settings_home_treats_empty_override_as_unset(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "")
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: Path("/tmp/fake-home"))
    assert settings_home() == Path("/tmp/fake-home/.agent-coordinator-settings")


def _base(tmp_path: Path, monkeypatch) -> Path:
    base = tmp_path / "base"
    base.mkdir()
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    return base


def test_names_are_the_pinned_pair():
    assert SETTINGS_DIR_NAME == ".agent-coordinator-settings"
    assert LEGACY_SETTINGS_DIR_NAME == ".coordinator-claude-settings"


def test_neither_directory_resolves_new(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch)
    assert settings_home() == base / SETTINGS_DIR_NAME
    assert settings_home_basename() == SETTINGS_DIR_NAME


def test_legacy_only_resolves_legacy(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch)
    (base / LEGACY_SETTINGS_DIR_NAME).mkdir()
    assert settings_home() == base / LEGACY_SETTINGS_DIR_NAME
    assert settings_home_basename() == LEGACY_SETTINGS_DIR_NAME
    assert not (base / SETTINGS_DIR_NAME).exists()


def test_new_only_resolves_new(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch)
    (base / SETTINGS_DIR_NAME).mkdir()
    assert settings_home() == base / SETTINGS_DIR_NAME


def test_both_directories_resolve_new(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch)
    (base / SETTINGS_DIR_NAME).mkdir()
    (base / LEGACY_SETTINGS_DIR_NAME).mkdir()
    assert settings_home() == base / SETTINGS_DIR_NAME
    assert default_settings_home(base) == base / SETTINGS_DIR_NAME


@symlink_capability.requires_symlink_capability
def test_legacy_link_to_new_resolves_new(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch)
    (base / SETTINGS_DIR_NAME).mkdir()
    (base / LEGACY_SETTINGS_DIR_NAME).symlink_to(base / SETTINGS_DIR_NAME, target_is_directory=True)
    assert settings_home() == base / SETTINGS_DIR_NAME


def test_re_resolves_after_the_move_without_a_memo(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch)
    (base / LEGACY_SETTINGS_DIR_NAME).mkdir()
    assert settings_home() == base / LEGACY_SETTINGS_DIR_NAME
    (base / LEGACY_SETTINGS_DIR_NAME).rename(base / SETTINGS_DIR_NAME)
    assert settings_home() == base / SETTINGS_DIR_NAME


@pytest.mark.parametrize("trailing", ["", "/"])
def test_override_equal_to_legacy_default_with_new_present_resolves_new(tmp_path, monkeypatch, trailing):
    base = tmp_path / "base"
    (base / SETTINGS_DIR_NAME).mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(base / LEGACY_SETTINGS_DIR_NAME) + trailing)
    assert settings_home() == base / SETTINGS_DIR_NAME


def test_override_equal_to_legacy_default_without_new_is_verbatim(tmp_path, monkeypatch):
    base = tmp_path / "base"
    (base / LEGACY_SETTINGS_DIR_NAME).mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(base / LEGACY_SETTINGS_DIR_NAME))
    assert settings_home() == base / LEGACY_SETTINGS_DIR_NAME


def test_legacy_named_override_under_another_base_is_verbatim(tmp_path, monkeypatch):
    base = tmp_path / "base"
    (base / SETTINGS_DIR_NAME).mkdir(parents=True)
    other = tmp_path / "other"
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(other / LEGACY_SETTINGS_DIR_NAME))
    assert settings_home() == other / LEGACY_SETTINGS_DIR_NAME


def test_arbitrary_override_is_verbatim_even_beside_new_and_legacy(tmp_path, monkeypatch):
    base = tmp_path / "base"
    (base / SETTINGS_DIR_NAME).mkdir(parents=True)
    (base / LEGACY_SETTINGS_DIR_NAME).mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "anywhere"))
    assert settings_home() == tmp_path / "anywhere"


def test_default_resolution_makes_at_most_three_stats(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch)
    (base / LEGACY_SETTINGS_DIR_NAME).mkdir()
    calls = []
    real_exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, *a, **k: calls.append(self) or real_exists(self, *a, **k))
    settings_home()
    assert len(calls) <= 3


def test_legacy_beside_new_warns_once_on_stderr_and_still_resolves_new(tmp_path, monkeypatch, capsys):
    base = _base(tmp_path, monkeypatch)
    _populated_dir(base / SETTINGS_DIR_NAME)
    _populated_dir(base / LEGACY_SETTINGS_DIR_NAME)
    assert warn_legacy_settings_home_beside_new() is True
    err = capsys.readouterr().err
    assert err.count("\n") == 1
    assert str(base / SETTINGS_DIR_NAME) in err and str(base / LEGACY_SETTINGS_DIR_NAME) in err
    assert "coordinator_core.install.settings_home_cutover check" in err
    assert settings_home() == base / SETTINGS_DIR_NAME


def test_divergence_check_emits_the_legacy_warning_and_does_not_raise(tmp_path, monkeypatch, capsys):
    base = _base(tmp_path, monkeypatch)
    _populated_dir(base / SETTINGS_DIR_NAME)
    _populated_dir(base / LEGACY_SETTINGS_DIR_NAME)
    check_machine_local_divergence()
    assert "settings_home_cutover check" in capsys.readouterr().err


def test_legacy_warning_silent_for_empty_husk_absent_or_link(tmp_path, monkeypatch, capsys):
    base = _base(tmp_path, monkeypatch)
    _populated_dir(base / SETTINGS_DIR_NAME)
    assert warn_legacy_settings_home_beside_new() is False
    (base / LEGACY_SETTINGS_DIR_NAME).mkdir()
    assert warn_legacy_settings_home_beside_new() is False
    assert capsys.readouterr().err == ""


@symlink_capability.requires_symlink_capability
def test_legacy_warning_silent_when_legacy_links_to_new(tmp_path, monkeypatch, capsys):
    base = _base(tmp_path, monkeypatch)
    _populated_dir(base / SETTINGS_DIR_NAME)
    (base / LEGACY_SETTINGS_DIR_NAME).symlink_to(base / SETTINGS_DIR_NAME, target_is_directory=True)
    assert warn_legacy_settings_home_beside_new() is False
    assert capsys.readouterr().err == ""


def test_settings_home_absolute_with_no_home_or_claude_home_env(tmp_path, monkeypatch):
    """Native-Windows regression: HOME and CLAUDE_HOME both absent.

    PowerShell/cmd.exe set USERPROFILE, never HOME. A resolver spelled as a
    literal `${CLAUDE_HOME:-$HOME}` returns a bare, cwd-relative
    `.coordinator-claude-settings` there (the bug fixed in
    coordinator/lib/settings_home.py). This module reaches the platform home via
    `Path.home()` instead; pin that it stays rooted with no home env at all.

    `Path.home()` itself is stubbed to `tmp_path` rather than left to fall
    through to the real passwd-db home: with every home env var gone, POSIX
    `Path.home()` reads `pwd.getpwuid(os.getuid())` directly, which is this
    operator's REAL account home -- a genuine quarantine bypass this test
    used to commit unnoticed (caught by `RealSettingsHomeLeakError` once that
    guard existed). This test's own claim is about `settings_home()`'s
    rootedness under an absent-env resolution, not about what the real
    passwd db happens to contain, so stubbing `Path.home()` keeps the
    assertion meaningful without touching the real home at all.
    """
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    resolved = settings_home()

    assert resolved.is_absolute() or resolved.root, resolved
    assert resolved.name == SETTINGS_DIR_NAME
    assert str(resolved) != SETTINGS_DIR_NAME
    assert str(resolved.parent) not in ("", ".")


def test_home_dir_resolves_via_userprofile_when_home_absent(monkeypatch):
    """Native-Windows condition for the public `home_dir()` resolver: PowerShell
    and cmd.exe set USERPROFILE but never HOME. `home_dir()` must still resolve
    to a rooted path (via `Path.home()`, which itself consults USERPROFILE on
    Windows) rather than degrading to a cwd-relative one -- the exact
    bare_home_or_chain shape this function was extracted to close call sites
    against (home-resolution-lint sweep, 2026-07-29)."""
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: Path("/tmp/fake-userprofile-home"))

    resolved = home_dir()

    assert resolved == Path("/tmp/fake-userprofile-home")
    assert resolved.is_absolute() or resolved.root, resolved


def test_home_dir_prefers_claude_home_override(monkeypatch):
    monkeypatch.setenv("CLAUDE_HOME", "/tmp/explicit-claude-home")
    monkeypatch.delenv("HOME", raising=False)

    assert home_dir() == Path("/tmp/explicit-claude-home")


@pytest.mark.parametrize("var", ["COORDINATOR_SETTINGS_HOME", "CLAUDE_HOME"])
def test_settings_home_rejects_relative_override(monkeypatch, var):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setenv(var, "relative-dir")

    with pytest.raises(ValueError, match="absolute path"):
        settings_home()


def test_settings_home_rejects_windows_drive_relative_override(monkeypatch):
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "C:foo")

    with pytest.raises(ValueError, match="absolute path"):
        settings_home()


def test_legacy_machine_local_dir_rejects_relative_claude_home(monkeypatch):
    monkeypatch.setenv("CLAUDE_HOME", "relative-dir")

    with pytest.raises(ValueError, match="absolute path"):
        legacy_machine_local_dir()


def test_machine_local_dir_is_settings_home_slash_machine_local(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "/tmp/explicit-settings-home")
    assert machine_local_dir() == Path("/tmp/explicit-settings-home/machine-local")


def test_read_registry_dirs_is_canonical_then_legacy(monkeypatch, tmp_path):
    from coordinator_core._settings_home import read_registry_dirs

    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert read_registry_dirs() == [
        tmp_path / SETTINGS_DIR_NAME / "machine-local",
        tmp_path / LEGACY_SETTINGS_DIR_NAME / "machine-local",
    ]


def test_read_registry_dirs_legacy_home_override_keeps_canonical_fallback(monkeypatch, tmp_path):
    from coordinator_core._settings_home import read_registry_dirs

    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / LEGACY_SETTINGS_DIR_NAME))
    assert read_registry_dirs() == [
        tmp_path / LEGACY_SETTINGS_DIR_NAME / "machine-local",
        tmp_path / SETTINGS_DIR_NAME / "machine-local",
    ]


def test_read_registry_dirs_override_home_is_first_and_deduplicated(monkeypatch, tmp_path):
    from coordinator_core._settings_home import read_registry_dirs

    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "elsewhere"))
    dirs = read_registry_dirs()
    assert dirs[0] == tmp_path / "elsewhere" / "machine-local"
    assert len(dirs) == 3


def test_read_registry_dirs_registry_override_is_exclusive(monkeypatch, tmp_path):
    from coordinator_core._settings_home import read_registry_dirs

    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "only"))
    assert read_registry_dirs() == [tmp_path / "only"]


def test_normalize_native_path_converts_msys_mount_form(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert normalize_native_path("/q/coordinator-content-repo") == Path("Q:/coordinator-content-repo")


def test_normalize_native_path_converts_cygdrive_mount_form(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert normalize_native_path("/cygdrive/q/coordinator-content-repo") == Path("Q:/coordinator-content-repo")


def test_normalize_native_path_leaves_native_forward_slash_form_unchanged(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert normalize_native_path("C:/coordinator-content-repo") == Path("C:/coordinator-content-repo")


def test_normalize_native_path_leaves_native_backslash_form_unchanged(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert normalize_native_path(r"C:\coordinator-content-repo") == Path(r"C:\coordinator-content-repo")


def test_normalize_native_path_handles_empty_string(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert normalize_native_path("") == Path("")


def test_normalize_native_path_leaves_relative_path_unchanged(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert normalize_native_path("relative/sub/dir") == Path("relative/sub/dir")


def test_normalize_native_path_is_noop_on_posix(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: False)
    assert normalize_native_path("/x/coordinator-content-repo") == Path("/x/coordinator-content-repo")


def test_normalize_native_path_drive_root_no_trailing_path(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert normalize_native_path("/q") == Path("Q:/")


def test_legacy_machine_local_dir_is_claude_home_slash_machine_local(monkeypatch):
    monkeypatch.setenv("CLAUDE_HOME", "/tmp/fake-claude-home")
    assert legacy_machine_local_dir() == Path("/tmp/fake-claude-home/.claude/machine-local")


def _populated_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "registry.toml").write_text("# seeded by test\n")
    return path


def test_divergence_noop_when_legacy_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "no-claude-home"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    _populated_dir(tmp_path / "settings-home" / "machine-local")
    check_machine_local_divergence()


def test_divergence_noop_when_legacy_is_empty_husk(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    (claude_home / ".claude" / "machine-local").mkdir(parents=True)
    settings_home_dir = tmp_path / "settings-home"
    _populated_dir(settings_home_dir / "machine-local")

    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home_dir))
    check_machine_local_divergence()


def test_divergence_noop_when_new_is_empty_husk(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    _populated_dir(claude_home / ".claude" / "machine-local")
    settings_home_dir = tmp_path / "settings-home"
    (settings_home_dir / "machine-local").mkdir(parents=True)

    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home_dir))
    check_machine_local_divergence()


def test_divergence_noop_when_new_absent(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    _populated_dir(claude_home / ".claude" / "machine-local")
    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home-absent"))
    check_machine_local_divergence()


def test_divergence_noop_when_both_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home-absent"))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home-absent"))
    check_machine_local_divergence()


@symlink_capability.requires_symlink_capability
def test_divergence_noop_when_compat_symlink_resolves_equal(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    settings_home_dir = tmp_path / "settings-home"
    new_dir = _populated_dir(settings_home_dir / "machine-local")
    legacy_dir = claude_home / ".claude"
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "machine-local").symlink_to(new_dir, target_is_directory=True)

    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home_dir))
    check_machine_local_divergence()


def test_divergence_raises_when_both_exist_and_resolve_unequal(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    _populated_dir(claude_home / ".claude" / "machine-local")
    settings_home_dir = tmp_path / "settings-home"
    _populated_dir(settings_home_dir / "machine-local")

    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home_dir))

    with pytest.raises(SettingsHomeDivergenceError, match="DIVERGENT MACHINE-LOCAL HOMES"):
        check_machine_local_divergence()


def test_claude_config_dir_uses_override_when_set(tmp_path, monkeypatch):
    override = tmp_path / "explicit-config-dir"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(override))
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    assert claude_config_dir() == override


def test_claude_config_dir_rejects_relative_override(monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "relative-config-dir")
    with pytest.raises(ValueError, match="absolute path"):
        claude_config_dir()


def test_claude_config_dir_falls_back_to_home_dir_slash_claude(monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", "/tmp/fake-claude-home")
    assert claude_config_dir() == Path("/tmp/fake-claude-home/.claude")


def test_claude_config_dir_unset_matches_todays_default(monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: Path("/tmp/fake-home"))
    assert claude_config_dir() == Path("/tmp/fake-home/.claude")


def test_claude_config_divergence_noop_when_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
    check_claude_config_divergence()


def test_claude_config_divergence_noop_when_configured_absent(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    _populated_dir(claude_home / ".claude")
    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config-dir-absent"))
    check_claude_config_divergence()


def test_claude_config_divergence_noop_when_default_is_empty_husk(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    (claude_home / ".claude").mkdir(parents=True)
    configured = _populated_dir(tmp_path / "config-dir")
    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(configured))
    check_claude_config_divergence()


@symlink_capability.requires_symlink_capability
def test_claude_config_divergence_noop_when_symlink_resolves_equal(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    real = _populated_dir(tmp_path / "real-config-dir")
    configured = claude_home / ".claude"
    configured.parent.mkdir(parents=True, exist_ok=True)
    configured.symlink_to(real, target_is_directory=True)

    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(configured))
    check_claude_config_divergence()


def test_claude_config_divergence_raises_on_genuine_divergence(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude-home"
    _populated_dir(claude_home / ".claude")
    configured = _populated_dir(tmp_path / "config-dir")

    monkeypatch.setenv("CLAUDE_HOME", str(claude_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(configured))

    with pytest.raises(ClaudeConfigDivergenceError, match="DIVERGENT CLAUDE CONFIG DIRS"):
        check_claude_config_divergence()


def test_native_path_form_repairs_msys_mount_form(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert native_path_form("/q/coordinator-content-repo") == "Q:/coordinator-content-repo"


def test_native_path_form_repairs_cygdrive_mount_form(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert native_path_form("/cygdrive/q/coordinator-content-repo") == "Q:/coordinator-content-repo"


def test_native_path_form_preserves_native_backslash_form_byte_identical(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert native_path_form(r"C:\Users\dev\coordinator-content-repo") == r"C:\Users\dev\coordinator-content-repo"


def test_native_path_form_preserves_native_forward_slash_form(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert native_path_form("C:/coordinator-content-repo") == "C:/coordinator-content-repo"


def test_native_path_form_preserves_trailing_separator(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert native_path_form("C:/coordinator-content-repo/") == "C:/coordinator-content-repo/"


def test_native_path_form_is_noop_on_posix(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: False)
    assert native_path_form("/x/coordinator-content-repo") == "/x/coordinator-content-repo"


def test_native_path_form_leaves_empty_string_empty(monkeypatch):
    monkeypatch.setattr("coordinator_core._settings_home._is_windows", lambda: True)
    assert native_path_form("") == ""


@pytest.mark.parametrize(
    "raw",
    [
        "/srv/oper/.claude",
        "/srv/oper/.claude/",
        "/srv/oper/.CLAUDE",
        r"C:\Users\oper\.claude",
        "C:" + "\\Users\\oper\\.claude\\",
    ],
)
def test_reject_doubled_claude_home_rejects_a_dot_claude_leaf(raw):
    """`CLAUDE_HOME` names the PARENT of `.claude`; a value ending in that
    segment resolves every consumer to `<home>/.claude/.claude/...`, which is a
    real writable path wherever the doubled directory already exists — the
    receipt splits and the canonical one silently stops being updated."""
    with pytest.raises(ValueError) as excinfo:
        reject_doubled_claude_home("CLAUDE_HOME", raw)
    assert "CLAUDE_HOME" in str(excinfo.value)


@pytest.mark.parametrize(
    "raw",
    ["", "/srv/oper", "/srv/oper/", "/srv/.claude-backup", "/srv/claude", "/"],
)
def test_reject_doubled_claude_home_passes_every_legitimate_value(raw):
    reject_doubled_claude_home("CLAUDE_HOME", raw)


@pytest.mark.parametrize(
    "raw,parent",
    [
        ("/srv/oper/.claude", "/srv/oper"),
        ("/srv/oper/.claude/", "/srv/oper"),
        ("/srv/oper/.CLAUDE", "/srv/oper"),
        (r"C:\Users\oper\.claude", r"C:\Users\oper"),
        ("/.claude", "/"),
    ],
)
def test_doubled_claude_home_predicate_agrees_with_the_raising_form(raw, parent):
    assert is_doubled_claude_home(raw)
    assert doubled_claude_home_parent(raw) == parent
    with pytest.raises(ValueError):
        reject_doubled_claude_home("CLAUDE_HOME", raw)


@pytest.mark.parametrize(
    "raw",
    ["", "/srv/oper", "/srv/oper/", "/srv/.claude-backup", "/srv/claude", "/"],
)
def test_doubled_claude_home_predicate_passes_every_legitimate_value(raw):
    assert not is_doubled_claude_home(raw)
    assert doubled_claude_home_parent(raw) is None


def test_home_dir_rejects_doubled_claude_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / ".claude"))
    with pytest.raises(ValueError):
        home_dir()


def test_settings_home_refuses_the_forbidden_real_path(tmp_path, monkeypatch):
    """`conftest.py` sets `FORBID_REAL_SETTINGS_HOME_ENV` to this operator's
    real settings home for every non-`real_home` test; a resolution that
    lands on exactly that path must refuse rather than return it."""
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv(FORBID_REAL_SETTINGS_HOME_ENV, str(tmp_path / SETTINGS_DIR_NAME))
    with pytest.raises(RealSettingsHomeLeakError) as excinfo:
        settings_home()
    assert str(tmp_path / SETTINGS_DIR_NAME) in str(excinfo.value)


@pytest.mark.parametrize("seeded", [SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME])
@pytest.mark.parametrize("existing", [None, SETTINGS_DIR_NAME, LEGACY_SETTINGS_DIR_NAME])
def test_settings_home_refuses_either_name_under_the_forbidden_home(tmp_path, monkeypatch, seeded, existing):
    """The seeded value is one name; the check refuses the home under both names."""
    if existing:
        (tmp_path / existing).mkdir()
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv(FORBID_REAL_SETTINGS_HOME_ENV, str(tmp_path / seeded))
    with pytest.raises(RealSettingsHomeLeakError):
        settings_home()


def test_settings_home_allows_a_path_distinct_from_the_forbidden_one(tmp_path, monkeypatch):
    quarantine = tmp_path / "quarantine"
    quarantine.mkdir()
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("HOME", str(quarantine))
    monkeypatch.setenv("USERPROFILE", str(quarantine))
    monkeypatch.setenv(FORBID_REAL_SETTINGS_HOME_ENV, str(tmp_path / "real-home" / SETTINGS_DIR_NAME))
    assert settings_home() == quarantine / SETTINGS_DIR_NAME


def test_settings_home_ignores_an_unset_forbid_env(tmp_path, monkeypatch):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv(FORBID_REAL_SETTINGS_HOME_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert settings_home() == tmp_path / SETTINGS_DIR_NAME


def test_census_and_uninstall_resolvers_map_stale_legacy_override(tmp_path, monkeypatch):
    from coordinator_core import _settings_home as sh
    from coordinator_core.install import door_serving_census, forwarder_door_census, uninstall_legs
    from coordinator_core.testing import registry_sandbox

    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    new = tmp_path / sh.SETTINGS_DIR_NAME
    new.mkdir()
    legacy = tmp_path / sh.LEGACY_SETTINGS_DIR_NAME
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(legacy))
    assert door_serving_census._settings_home_root() == new
    assert forwarder_door_census._settings_home_root() == new
    assert uninstall_legs._settings_home_from(str(tmp_path)) == str(new)
    assert registry_sandbox.live_registry_dir() == new / "machine-local"
    other = tmp_path / "elsewhere"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(other))
    assert door_serving_census._settings_home_root() == other
    assert uninstall_legs._settings_home_from(str(tmp_path)) == str(other)


def test_migrate_new_only_is_a_noop(tmp_path):
    (tmp_path / SETTINGS_DIR_NAME).mkdir()
    res = migrate_legacy_settings_home(tmp_path)
    assert (res["state"], res["action"], res["retired_to"]) == ("new-only", "none", None)
    assert not (tmp_path / LEGACY_SETTINGS_DIR_NAME).exists()


@symlink_capability.requires_symlink_capability
def test_migrate_legacy_only_renames_and_links(tmp_path):
    legacy = tmp_path / LEGACY_SETTINGS_DIR_NAME
    legacy.mkdir()
    (legacy / "marker").write_text("x")
    res = migrate_legacy_settings_home(tmp_path)
    assert res["state"] == "legacy-only" and res["retired_to"] is None and "link_error" not in res
    new = tmp_path / SETTINGS_DIR_NAME
    assert new.is_dir() and not new.is_symlink() and (new / "marker").read_text() == "x"
    assert legacy.is_symlink() and legacy.resolve() == new.resolve()


@symlink_capability.requires_symlink_capability
def test_migrate_both_present_retires_legacy_and_links(tmp_path):
    new = tmp_path / SETTINGS_DIR_NAME
    new.mkdir()
    (new / "keep").write_text("new")
    legacy = tmp_path / LEGACY_SETTINGS_DIR_NAME
    legacy.mkdir()
    (legacy / "old").write_text("old")
    res = migrate_legacy_settings_home(tmp_path)
    assert res["state"] == "both-present"
    retired = Path(res["retired_to"])
    assert retired.name.startswith(f"{LEGACY_SETTINGS_DIR_NAME}.retired-")
    assert (retired / "old").read_text() == "old"
    assert legacy.is_symlink() and legacy.resolve() == new.resolve()
    assert (new / "keep").read_text() == "new" and not (new / "old").exists()
    assert default_settings_home(tmp_path) == new


@symlink_capability.requires_symlink_capability
def test_migrate_both_present_with_empty_new_husk_takes_legacy_only_path(tmp_path):
    new = tmp_path / SETTINGS_DIR_NAME
    new.mkdir()
    legacy = tmp_path / LEGACY_SETTINGS_DIR_NAME
    legacy.mkdir()
    (legacy / "live").write_text("live")
    res = migrate_legacy_settings_home(tmp_path)
    assert res["state"] == "legacy-only" and res["retired_to"] is None
    assert (new / "live").read_text() == "live" and not new.is_symlink()
    assert legacy.is_symlink() and not list(tmp_path.glob("*.retired-*"))


@symlink_capability.requires_symlink_capability
def test_migrate_legacy_already_a_link_is_a_noop(tmp_path):
    new = tmp_path / SETTINGS_DIR_NAME
    new.mkdir()
    legacy = tmp_path / LEGACY_SETTINGS_DIR_NAME
    legacy.symlink_to(new, target_is_directory=True)
    res = migrate_legacy_settings_home(tmp_path)
    assert (res["state"], res["action"], res["retired_to"]) == ("legacy-link", "none", None)
    assert legacy.is_symlink()
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([LEGACY_SETTINGS_DIR_NAME, SETTINGS_DIR_NAME])


def test_legacy_only_fallback_still_resolves_and_warns_once(tmp_path, capsys):
    import coordinator_core._settings_home as _settings_home

    _settings_home._LEGACY_FALLBACK_WARNED.clear()
    (tmp_path / LEGACY_SETTINGS_DIR_NAME).mkdir()
    assert default_settings_home(tmp_path) == tmp_path / LEGACY_SETTINGS_DIR_NAME
    assert default_settings_home(tmp_path) == tmp_path / LEGACY_SETTINGS_DIR_NAME
    err = capsys.readouterr().err
    assert err.count("still the legacy") == 1 and "coordinator-install" in err
