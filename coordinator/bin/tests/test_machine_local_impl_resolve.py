from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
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


@pytest.mark.parametrize("where", ["settings", "claude"])
def test_read_content_root_pointer_reads_the_content_root_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, where: str) -> None:
    home, settings = _pointer_env(monkeypatch, tmp_path)
    base = settings / "machine-local" if where == "settings" else home / ".claude"
    (base / ".coordinator-content-root").write_text("/pre-rename\n", encoding="utf-8")  # private-name-ok: compat-fallback
    assert mlir.read_content_root_pointer() == "/pre-rename"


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


_TEMPLATE_READER = Path(_BIN_DIR).parent / "templates" / "bin" / "_machine_local.py"


class _Box:
    """A temp settings home holding the real template reader and a temp registry."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp = tmp_path
        self.home = tmp_path / "settings"
        self.reg = self.home / "machine-local"
        self.reg.mkdir(parents=True)
        (self.home / "bin").mkdir()
        self.impl = self.home / "bin" / "_machine_local.py"
        shutil.copy2(_TEMPLATE_READER, self.impl)
        monkeypatch.setenv("CLAUDE_HOME", str(tmp_path / "claude-home"))
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(self.home))
        monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(self.reg))
        monkeypatch.delenv("MACHINE_LOCAL_IMPL", raising=False)
        for name in list(os.environ):
            if name.startswith("REPO_") or (
                name.startswith("MACHINE_LOCAL_") and name != "MACHINE_LOCAL_REGISTRY_DIR"
            ):
                monkeypatch.delenv(name)

    def write(self, name: str, text: str) -> None:
        (self.reg / name).write_text(text, encoding="utf-8")

    def reader(self):
        spec = importlib.util.spec_from_file_location("_reader_under_test", self.impl)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Box:
    return _Box(tmp_path, monkeypatch)


def _assert_matches_get(reader, key: str, result, capsys: pytest.CaptureFixture) -> None:
    capsys.readouterr()
    rc = reader.cmd_get(argparse.Namespace(key=key, default=None))
    out = capsys.readouterr().out.strip()
    assert (result[0], result[1]) == (rc, out)


def _forbid_spawn(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*args, **kwargs):
        raise AssertionError("read_key spawned a process")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)


@pytest.mark.parametrize(
    "key, expected",
    [
        ("plain.key", (0, "value")),
        ("acme.thing", (0, "concern-value")),
        ("ref.key", (0, "value/tail")),
        ("list.key", (0, "value/a\nplain\nvalue")),
        ("absent.key", (1, "")),
    ],
)
def test_read_key_matches_get_without_spawning(
    box: _Box, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, key: str, expected
) -> None:
    box.write(
        "registry.toml",
        'concerns = ["acme"]\n"plain.key" = "value"\n"ref.key" = \'${plain.key}/tail\'\n'
        '"list.key" = ["${plain.key}/a", "plain", "${plain.key}"]\n',
    )
    box.write("acme.toml", 'thing = "concern-value"\n')
    _forbid_spawn(monkeypatch)
    result = mlir.read_key(key, home=str(box.home))
    assert result == (*expected, "")
    _assert_matches_get(box.reader(), key, result, capsys)


def test_an_unset_reference_in_a_list_fails_the_whole_read(box: _Box) -> None:
    box.write("registry.toml", '"list.key" = ["plain", "${gone.key}"]\n')
    rc, value, error = mlir.read_key("list.key", home=str(box.home))
    assert (rc, value) == (2, "") and "gone.key" in error


def test_read_key_without_home_uses_resolved_impl_path(box: _Box) -> None:
    box.write("registry.toml", '"plain.key" = "value"\n')
    assert mlir.read_key("plain.key") == (0, "value", "")


def test_read_key_malformed_toml_is_rc2(box: _Box) -> None:
    box.write("registry.toml", "not = = toml\n")
    rc, value, error = mlir.read_key("plain.key", home=str(box.home))
    assert (rc, value) == (2, "")
    assert "plain.key" in error and str(box.reg) in error


def test_read_key_repos_ladder_finds_unregistered_checkout(box: _Box, capsys: pytest.CaptureFixture) -> None:
    checkout = box.tmp / "roots" / "zed"
    checkout.mkdir(parents=True)
    (checkout / ".coordinator-dev-repo").write_text("slug: zed\n", encoding="utf-8")
    box.write("search-roots.toml", f"{sys.platform} = ['{checkout.parent}']\n")
    result = mlir.read_key("repos.zed", home=str(box.home))
    assert result[0] == 0 and Path(result[1]) == checkout
    _assert_matches_get(box.reader(), "repos.zed", result, capsys)


def test_read_key_repos_value_keeps_the_reader_drive_path_repair(box: _Box, capsys: pytest.CaptureFixture) -> None:
    checkout = box.tmp / "checkout"
    checkout.mkdir()
    stored = checkout.as_posix()
    if os.name == "nt":
        stored = "/" + stored[0].lower() + stored[2:]
    box.write("registry.local.toml", f"\"repos.zed\" = '{stored}'\n")
    result = mlir.read_key("repos.zed", home=str(box.home))
    assert result[0] == 0 and Path(result[1]) == checkout
    _assert_matches_get(box.reader(), "repos.zed", result, capsys)


def test_read_key_repos_dead_directory_is_rc1_with_error(box: _Box, capsys: pytest.CaptureFixture) -> None:
    box.write("registry.local.toml", f"\"repos.zed\" = '{box.tmp / 'gone'}'\n")
    result = mlir.read_key("repos.zed", home=str(box.home))
    assert result[:2] == (1, "")
    assert "repos.zed" in result[2]
    _assert_matches_get(box.reader(), "repos.zed", result, capsys)


def test_read_key_answers_through_a_reader_without_the_dead_repo_check(box: _Box) -> None:
    box.impl.write_text(
        "EXIT_OK = 0\nEXIT_NOT_FOUND = 1\n\n\ndef resolve_one(key, layers=None):\n    return 0, '/gone'\n",
        encoding="utf-8",
    )
    assert mlir.read_key("repos.zed", home=str(box.home)) == (0, "/gone", "")


def test_read_key_missing_reader_is_rc2(box: _Box) -> None:
    rc, value, error = mlir.read_key("plain.key", home=str(box.tmp / "nowhere"))
    assert (rc, value) == (2, "")
    assert error.startswith("FileNotFoundError")


@pytest.mark.parametrize("code, expected", [(1, 2), (0, 2), (4, 4), ("'broken'", 2)])
def test_read_key_system_exit_is_never_a_hit_or_unset(box: _Box, code, expected: int) -> None:
    box.impl.write_text(f"raise SystemExit({code})\n", encoding="utf-8")
    rc, value, error = mlir.read_key("plain.key", home=str(box.home))
    assert (rc, value) == (expected, "")
    assert "plain.key" in error and str(box.reg) in error


def test_read_key_registry_wins_over_environment(
    box: _Box, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    box.write("registry.toml", '"plain.key" = "from-registry"\n')
    monkeypatch.setenv("MACHINE_LOCAL_PLAIN_KEY", "from-env")
    result = mlir.read_key("plain.key", home=str(box.home))
    assert result == (0, "from-registry", "")
    _assert_matches_get(box.reader(), "plain.key", result, capsys)


@pytest.mark.parametrize(
    "key, expected",
    [
        ("unimatrix.python", (0, "/opt/py")),
        ("tabled.name", (0, "C:\\py")),
        ("base.only", (0, "from-base")),
        ("env.only", (0, "from-env")),
        ("absent.key", (1, "")),
    ],
)
def test_read_key_old_interpreter_scan_matches_get(
    box: _Box, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, key: str, expected
) -> None:
    box.write("registry.toml", '"base.only" = "from-base"\n"unimatrix.python" = "/shadowed"\n')
    box.write(
        "registry.local.toml",
        '"unimatrix.python" = \'/opt/py\'  # set today\n\n[tabled]\nname = "C:\\\\py"\n',
    )
    monkeypatch.setenv("MACHINE_LOCAL_ENV_ONLY", "from-env")
    reader = box.reader()
    monkeypatch.setitem(sys.modules, "tomllib", None)
    _forbid_spawn(monkeypatch)
    result = mlir.read_key(key, home=str(box.home))
    assert result == (*expected, "")
    _assert_matches_get(reader, key, result, capsys)


@pytest.mark.parametrize(
    "key",
    ["acme.thing", "repos.zed", "ref.key", "list.key", "bare.dotted", "inline.key", "block.key", "num.key"],
)
def test_read_key_old_interpreter_scan_refuses_what_it_cannot_answer(
    box: _Box, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    box.write(
        "registry.toml",
        'concerns = [\n  "acme",\n]\n"ref.key" = "${other.key}"\n"list.key" = ["a"]\n'
        'bare.dotted = "v"\ninline = { key = "v" }\n"block.key" = """\nv"""\n"num.key" = 3\n',
    )
    monkeypatch.setitem(sys.modules, "tomllib", None)
    rc, value, error = mlir.read_key(key, home=str(box.home))
    assert (rc, value) == (2, "")
    assert key in error


def test_read_key_old_interpreter_scan_never_calls_a_fallback_dir_key_unset(
    box: _Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = box.tmp / "claude-home" / ".coordinator-claude-settings" / "machine-local"
    other.mkdir(parents=True)
    (other / "registry.toml").write_text('"legacy.only" = "v"\n', encoding="utf-8")
    monkeypatch.delenv("MACHINE_LOCAL_REGISTRY_DIR")
    monkeypatch.setitem(sys.modules, "tomllib", None)
    assert mlir.read_key("legacy.only", home=str(box.home))[:2] == (2, "")
    assert mlir.read_key("absent.key", home=str(box.home)) == (1, "", "")


@pytest.fixture
def write_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    reg = tmp_path / "machine-local"
    reg.mkdir()
    (reg / "registry.toml").write_text('schema = 1\n', encoding="utf-8")
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.delenv("MACHINE_LOCAL_DEMO_KEY", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_DEMO_OTHER", raising=False)
    return reg


def _write(key: str, value: str):
    return mlir.write_key(key, value, impl=str(_TEMPLATE_READER))


def _read(reg: Path, key: str) -> str:
    home = reg.parent / "reader-home"
    (home / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(_TEMPLATE_READER, home / "bin")
    rc, value, error = mlir.read_key(key, home=str(home))
    assert (rc, error) == (0, "")
    return value


def test_write_key_adds_changes_and_keeps_other_keys(write_registry: Path, capsys) -> None:
    assert _write("demo.other", "kept") == (0, "")
    assert _write("demo.key", "one") == (0, "")
    assert _read(write_registry, "demo.key") == "one"
    assert _write("demo.key", "two") == (0, "")
    assert _read(write_registry, "demo.key") == "two"
    assert _read(write_registry, "demo.other") == "kept"
    assert capsys.readouterr() == ("", "")


def test_write_key_refused_value_carries_the_readers_reason(write_registry: Path, capsys) -> None:
    rc, error = _write("demo.key", "it's")
    assert rc != 0
    assert "single quote" in error
    assert not (write_registry / "registry.local.toml").exists()
    assert capsys.readouterr() == ("", "")


def test_write_key_malformed_toml_is_rc_2_and_names_the_file(write_registry: Path) -> None:
    (write_registry / "registry.toml").write_text("not [ toml", encoding="utf-8")
    rc, error = _write("demo.key", "one")
    assert rc == 2
    assert "registry.toml" in error
    assert not (write_registry / "registry.local.toml").exists()


def test_write_key_missing_reader_is_rc_2(write_registry: Path, tmp_path: Path) -> None:
    rc, error = mlir.write_key("demo.key", "one", impl=str(tmp_path / "absent.py"))
    assert rc == 2 and error


def test_write_key_held_lock_is_rc_2(write_registry: Path, tmp_path: Path) -> None:
    stub = tmp_path / "locked_reader.py"
    stub.write_text("def _registry_write_lock():\n    raise SystemExit('registry is locked')\n", encoding="utf-8")
    assert mlir.write_key("demo.key", "one", impl=str(stub)) == (2, "registry is locked")


def test_write_key_without_tomllib_names_python_311(write_registry: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tomllib", None)
    rc, error = _write("demo.key", "one")
    assert rc == 2 and "3.11" in error
    assert not (write_registry / "registry.local.toml").exists()
