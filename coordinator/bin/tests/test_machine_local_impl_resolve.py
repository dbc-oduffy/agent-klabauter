from __future__ import annotations

import os
import sys
import types
from pathlib import Path
import pytest

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_BIN_DIR = os.path.dirname(_TESTS_DIR)
_LIB_DIR = os.path.join(_BIN_DIR, "lib")
if _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

import machine_local_impl_resolve as mlir  # noqa: E402


def test_claude_home_env_override_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Convention A: CLAUDE_HOME is a $HOME substitute, not the .claude dir
    itself — claude_home() appends the .claude segment."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert mlir.claude_home() == os.path.join(str(tmp_path), ".claude")


def test_claude_home_default_falls_back_to_home_dot_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert mlir.claude_home() == os.path.join(os.path.expanduser("~"), ".claude")


def test_claude_home_claude_config_dir_wins_over_claude_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """CLAUDE_CONFIG_DIR (the harness's own env var) takes precedence over
    CLAUDE_HOME (this fleet's invention) — mirrors
    coordinator_core._settings_home.claude_config_dir()'s precedence, the
    split-brain this rung exists to close."""
    config_dir = tmp_path / "harness-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "should-be-ignored"))
    assert mlir.claude_home() == str(config_dir)


def test_claude_home_claude_config_dir_absent_falls_back_to_claude_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Convention A: with CLAUDE_CONFIG_DIR unset, claude_home() derives
    <CLAUDE_HOME>/.claude, matching check_install_singularity._claude_base_dir()."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert mlir.claude_home() == os.path.join(str(tmp_path), ".claude")


def test_settings_home_env_override_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_HOME", "/should/be/ignored")
    assert mlir.settings_home() == str(tmp_path)


def test_settings_home_honors_claude_home_when_override_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    assert mlir.settings_home() == os.path.join(str(tmp_path), ".agent-coordinator-settings")


def test_settings_home_legacy_only_resolves_legacy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / ".coordinator-claude-settings").mkdir()
    assert mlir.settings_home() == os.path.join(str(tmp_path), ".coordinator-claude-settings")


def test_settings_home_both_present_resolves_new(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    (tmp_path / ".coordinator-claude-settings").mkdir()
    (tmp_path / ".agent-coordinator-settings").mkdir()
    assert mlir.settings_home() == os.path.join(str(tmp_path), ".agent-coordinator-settings")


def test_settings_home_stale_legacy_override_resolves_new_only_when_new_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    legacy = os.path.join(str(tmp_path), ".coordinator-claude-settings")
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", legacy)
    assert mlir.settings_home() == legacy
    (tmp_path / ".agent-coordinator-settings").mkdir()
    assert mlir.settings_home() == os.path.join(str(tmp_path), ".agent-coordinator-settings")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "elsewhere"))
    assert mlir.settings_home() == str(tmp_path / "elsewhere")


def test_settings_home_default_falls_back_to_home_not_claude_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Negative-spec pin: the fallback base is CLAUDE_HOME-or-HOME directly,
    NEVER claude_home() (which appends /.claude) — using claude_home() here
    would nest settings-home one level too deep."""
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    expected = os.path.join(str(tmp_path), ".agent-coordinator-settings")
    assert mlir.settings_home() == expected
    assert ".claude" not in os.path.relpath(mlir.settings_home(), str(tmp_path))


def _wire_homes(monkeypatch, tmp_path):
    """Point settings_home()/claude_home() at two distinct, isolated tmp dirs
    via COORDINATOR_SETTINGS_HOME / CLAUDE_HOME so candidate presence can be
    controlled file-by-file without touching the real machine.

    Convention A: CLAUDE_HOME is a $HOME substitute, so claude_home() derives
    `<claude_home_env>/.claude` — the returned second element is that derived
    `.claude` directory, which is what every mirror-rung candidate is built
    under."""
    settings_home = tmp_path / "settings-home"
    claude_home_env = tmp_path / "claude-home"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    monkeypatch.setenv("CLAUDE_HOME", str(claude_home_env))
    monkeypatch.delenv("MACHINE_LOCAL_IMPL", raising=False)
    claude_home = claude_home_env / ".claude"
    return settings_home, claude_home


def _touch(path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")


def test_machine_local_impl_path_env_override_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    _touch(settings_home / "bin" / "_machine_local.py")
    _touch(claude_home / "bin" / "_machine_local.py")
    monkeypatch.setenv("MACHINE_LOCAL_IMPL", "/override/path.py")
    assert mlir.machine_local_impl_path() == "/override/path.py"


def test_machine_local_impl_path_env_override_none_skips_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """env_override=None means the caller's pre-existing contract never
    honoured a test-isolation env var — passing None must skip that check
    entirely even when MACHINE_LOCAL_IMPL is set in the environment."""
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    _touch(settings_home / "bin" / "_machine_local.py")
    monkeypatch.setenv("MACHINE_LOCAL_IMPL", "/should/be/ignored.py")
    result = mlir.machine_local_impl_path(env_override=None)
    assert result == str(settings_home / "bin" / "_machine_local.py")


def test_machine_local_impl_path_both_present_settings_home_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    _touch(settings_home / "bin" / "_machine_local.py")
    _touch(claude_home / "bin" / "_machine_local.py")
    assert mlir.machine_local_impl_path() == str(settings_home / "bin" / "_machine_local.py")


def test_machine_local_impl_path_settings_home_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    _touch(settings_home / "bin" / "_machine_local.py")
    assert mlir.machine_local_impl_path() == str(settings_home / "bin" / "_machine_local.py")


def test_machine_local_impl_path_mirror_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    _touch(claude_home / "bin" / "_machine_local.py")
    assert mlir.machine_local_impl_path() == str(claude_home / "bin" / "_machine_local.py")


def test_machine_local_impl_path_neither_present_falls_back_to_mirror_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    assert mlir.machine_local_impl_path() == str(claude_home / "bin" / "_machine_local.py")


def test_machine_local_impl_path_custom_env_var_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A caller-supplied env_override name (e.g. a registry-local constant)
    is honoured, not just the default MACHINE_LOCAL_IMPL."""
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    monkeypatch.setenv("CUSTOM_IMPL_ENV", "/custom/override.py")
    assert mlir.machine_local_impl_path(env_override="CUSTOM_IMPL_ENV") == "/custom/override.py"


def test_machine_local_bin_candidates_posix_order(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    monkeypatch.setattr(mlir.os, "name", "posix")
    assert mlir.machine_local_bin_candidates() == [
        str(settings_home / "bin" / "machine-local"),
        str(claude_home / "bin" / "machine-local"),
    ]


def test_machine_local_bin_candidates_windows_cmd_first_per_base(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    settings_home, claude_home = _wire_homes(monkeypatch, tmp_path)
    monkeypatch.setattr(mlir.os, "name", "nt")
    assert mlir.machine_local_bin_candidates() == [
        str(settings_home / "bin" / "machine-local") + ".cmd",
        str(settings_home / "bin" / "machine-local"),
        str(claude_home / "bin" / "machine-local") + ".cmd",
        str(claude_home / "bin" / "machine-local"),
    ]


def test_windows_cmd_first_candidates_posix_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mlir.os, "name", "posix")
    bases = ["/a/base", "/b/base"]
    assert mlir.windows_cmd_first_candidates(bases) == bases


def test_windows_cmd_first_candidates_nt_expands_each_base(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mlir.os, "name", "nt")
    bases = ["/a/base", "/b/base"]
    assert mlir.windows_cmd_first_candidates(bases) == [
        "/a/base.cmd", "/a/base",
        "/b/base.cmd", "/b/base",
    ]


def _import_checker_and_seam():
    import importlib

    _COORDINATOR_CORE_ROOT = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )
    if _COORDINATOR_CORE_ROOT not in sys.path:
        sys.path.insert(0, _COORDINATOR_CORE_ROOT)
    from coordinator_core import _settings_home
    from coordinator_core.install import check_install_singularity

    importlib.reload(_settings_home)
    return _settings_home, check_install_singularity


def _norm(p):
    return str(p).replace("\\", "/") if p else p


def test_agreement_pin_claude_home_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """CLAUDE_HOME set to a $HOME substitute, CLAUDE_CONFIG_DIR unset: mlir,
    the checker, and the canonical seam all name
    <CLAUDE_HOME>/.claude (mod separator normalization)."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    settings_home, checker = _import_checker_and_seam()

    expected = os.path.join(str(tmp_path), ".claude")
    assert _norm(mlir.claude_home()) == _norm(expected)
    assert _norm(checker._claude_base_dir()) == _norm(expected)
    assert _norm(str(settings_home.claude_config_dir())) == _norm(expected)


def test_agreement_pin_claude_config_dir_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """CLAUDE_CONFIG_DIR set: mlir and the canonical seam
    agree on CLAUDE_CONFIG_DIR verbatim; the checker (out of scope, Anti-scope)
    still derives <CLAUDE_HOME>/.claude, pinning the known divergence."""
    config_dir = tmp_path / "harness-config"
    home_substitute = tmp_path / "home-substitute"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("CLAUDE_HOME", str(home_substitute))
    settings_home, checker = _import_checker_and_seam()

    assert _norm(mlir.claude_home()) == _norm(str(config_dir))
    assert _norm(str(settings_home.claude_config_dir())) == _norm(str(config_dir))
    assert _norm(checker._claude_base_dir()) == _norm(
        os.path.join(str(home_substitute), ".claude")
    )


def test_agreement_pin_planted_violation_self_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Planted-violation self-check: monkeypatch claude_home() back to
    returning CLAUDE_HOME unchanged (the pre-C2 defect) and assert the pin
    reports the divergence, proving this pin goes red on the defect it
    exists to catch."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(tmp_path))
    settings_home, checker = _import_checker_and_seam()

    monkeypatch.setattr(mlir, "claude_home", lambda: os.environ["CLAUDE_HOME"])
    expected = os.path.join(str(tmp_path), ".claude")
    assert _norm(mlir.claude_home()) != _norm(expected)
    assert _norm(mlir.claude_home()) == _norm(str(tmp_path))


def _pointer_env(monkeypatch, tmp_path):
    home = tmp_path / "home"
    settings = tmp_path / "settings"
    (settings / "machine-local").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    return home, settings


def test_read_content_root_pointer_prefers_settings_home_content_root_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home, settings = _pointer_env(monkeypatch, tmp_path)
    (settings / "machine-local" / mlir._CONTENT_ROOT_POINTER).write_text("/durable\n", encoding="utf-8")
    (home / ".claude" / mlir._CONTENT_ROOT_POINTER).write_text("/home-level\n", encoding="utf-8")
    assert mlir.read_content_root_pointer() == "/durable"


def test_read_content_root_pointer_falls_back_to_claude_home_then_pre_rename_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home, settings = _pointer_env(monkeypatch, tmp_path)
    (settings / "machine-local" / mlir._LEGACY_ROOT_POINTER).write_text("/pre-rename\n", encoding="utf-8")
    assert mlir.read_content_root_pointer() == "/pre-rename"
    (home / ".claude" / mlir._CONTENT_ROOT_POINTER).write_text("/home-level\n", encoding="utf-8")
    assert mlir.read_content_root_pointer() == "/home-level"


def test_read_content_root_pointer_returns_empty_when_nothing_resolves(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _pointer_env(monkeypatch, tmp_path)
    assert mlir.read_content_root_pointer() == ""


@pytest.mark.parametrize("source", ["", "raise SystemExit(2)\n", "this is not python\n"])
def test_read_registry_key_starts_a_reader_it_cannot_load(source: str, tmp_path: Path) -> None:
    reader = tmp_path / "_machine_local.py"
    reader.write_text(source, encoding="utf-8")
    seen = []

    def run(argv, **kwargs):
        seen.append(argv)
        return types.SimpleNamespace(returncode=0, stdout="value\n", stderr="")

    assert mlir.read_registry_key("a.b", reader, lambda: "python", 2.0, run) == (0, "value\n", "")
    assert seen == [["python", str(reader), "get", "a.b"]]


def test_read_registry_key_never_returns_an_error_message_as_the_value(tmp_path: Path) -> None:
    reader = tmp_path / "_machine_local.py"
    reader.write_text("def resolve_one(key, layers=None):\n    return 4, 'timed out'\n", encoding="utf-8")
    assert mlir.read_registry_key("a.b", reader, None, 2.0, None) == (4, "", "timed out\n")


def test_read_content_root_pointer_returns_empty_without_a_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("CLAUDE_HOME", "HOME", "USERPROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    assert mlir.read_content_root_pointer() == ""
