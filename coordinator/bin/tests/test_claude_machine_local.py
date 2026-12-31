"""test_claude_machine_local — pytest coverage for the in-process path reader.

Spec backlink: docs/plans/2026-05-20-portable-code-substrate.md §5.1 (Chunk 1 tests)

Coverage (per plan AC7):
  1. repos.project_rag (a genuine working repo declared in registry.toml) returns
     pathlib.Path matching subprocess.run(["machine-local","get","repos.project_rag"]).stdout.strip().
  2. repos.this_key_does_not_exist_12345 raises AttributeError whose message contains
     the dotted key AND a remediation phrase ("Fix:" or "registry.local.toml").
  3. repos._foo raises AttributeError without consulting the registry
     (mock subprocess.run; assert it was NOT called).
  4. Re-import idempotency: from claude_machine_local import repos twice yields a repos
     that resolves correctly (Python caches modules; smoke test).
  5. Memoization: call repos.project_rag twice; the registry is asked once.
  6. Empty-value case: monkeypatch reader via MACHINE_LOCAL_REGISTRY_DIR to a tmp
     directory whose registry.local.toml declares "repos.empty_test" = "" (the
     user-explicit layer that round-trips empty values with rc=0 — see
     _machine_local.py:796-802); assert repos.empty_test raises AttributeError
     with "declared but has no value".
  7. Settings-home resolution ladder (DR-072): COORDINATOR_SETTINGS_HOME override
     wins; CLAUDE_HOME is honored when unset; default falls back to
     ~/.agent-coordinator-settings (the legacy directory while only it exists).
     Also asserts _reader_path composes <settings-home>/bin/_machine_local.py.
  8. No read starts a process, a second key sees a changed registry, a stalled read and a malformed file raise.

All tests that require a live registry key skip gracefully (pytest.skip) when the key
is absent — operator config is not guaranteed in CI or on fresh setups.
"""
from __future__ import annotations

import importlib
import importlib.util
import os
import shutil
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    # Subject is the live <settings-home>/bin reader; the autouse isolation fixture would point
    # it at an empty tmp home with no _machine_local.py.
    pytest.mark.real_home,
]

# ---------------------------------------------------------------------------
# sys.path bootstrap — ensure <settings-home>/bin is importable without
# installation. Settings-home is resolved by the same two-rung ladder the
# module under test uses (DR-072): COORDINATOR_SETTINGS_HOME override, else
# ${CLAUDE_HOME:-$HOME}/.agent-coordinator-settings (legacy while only it exists).
# ---------------------------------------------------------------------------
def _default_settings_home() -> str:
    override = os.environ.get("COORDINATOR_SETTINGS_HOME")
    if override:
        return override
    home = (
        os.environ.get("CLAUDE_HOME")
        or os.environ.get("HOME")
        or os.environ.get("USERPROFILE")
        or os.path.expanduser("~")
    )
    new = os.path.join(home, ".agent-coordinator-settings")
    legacy = os.path.join(home, ".coordinator-claude-settings")
    if not os.path.isdir(new) and os.path.isdir(legacy):
        return legacy
    return new


_SETTINGS_HOME_BIN_DIR = os.path.join(_default_settings_home(), "bin")
_TEMPLATES_BIN_DIR = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "templates", "bin")
)
if os.path.isfile(os.path.join(_SETTINGS_HOME_BIN_DIR, "claude_machine_local.py")):
    _BIN_DIR = _SETTINGS_HOME_BIN_DIR
else:
    _BIN_DIR = _TEMPLATES_BIN_DIR
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)


def _fresh_module():
    mod_name = "claude_machine_local"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    return importlib.import_module(mod_name)


def _fresh_template_module():
    spec = importlib.util.spec_from_file_location(
        "claude_machine_local_template",
        os.path.join(_TEMPLATES_BIN_DIR, "claude_machine_local.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _cli_get(key: str) -> str | None:
    impl = os.path.join(_BIN_DIR, "_machine_local.py")
    result = subprocess.run(
        [sys.executable, impl, "get", key],
        capture_output=True, text=True,
        **no_console_creationflags(),
    )
    if result.returncode == 0:
        return result.stdout.strip()
    return None


def test_repos_example_retrieval_repo_matches_cli():
    cli_val = _cli_get("repos.project_rag")
    if cli_val is None:
        pytest.skip("repos.project_rag not set on this machine")

    mod = _fresh_module()
    result = mod.repos.project_rag
    assert isinstance(result, Path), f"Expected Path, got {type(result)}"
    assert str(result) == str(Path(cli_val).expanduser()), (
        f"Wrapper returned {result!r}, CLI returned {cli_val!r}"
    )


def test_missing_key_raises_attribute_error_with_message():
    mod = _fresh_module()
    with pytest.raises(AttributeError) as exc_info:
        _ = mod.repos.this_key_does_not_exist_12345
    msg = str(exc_info.value)
    assert "repos.this_key_does_not_exist_12345" in msg, (
        f"Dotted key not in error message: {msg!r}"
    )
    assert ("Fix:" in msg or "registry.local.toml" in msg), (
        f"No remediation phrase in error message: {msg!r}"
    )


def test_underscore_attr_raises_without_subprocess():
    mod = _fresh_module()
    with patch("subprocess.run") as mock_run:
        with pytest.raises(AttributeError) as exc_info:
            _ = mod.repos._foo
        mock_run.assert_not_called()
    assert "_foo" in str(exc_info.value), (
        f"Expected '_foo' in AttributeError message, got: {exc_info.value!r}"
    )


def test_reimport_idempotency():
    mod_name = "claude_machine_local"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    mod_a = importlib.import_module(mod_name)
    mod_b = importlib.import_module(mod_name)
    assert mod_a is mod_b, "Second import returned a different module object"

    cli_val = _cli_get("repos.project_rag")
    if cli_val is None:
        pytest.skip("repos.project_rag not set — skipping resolution smoke")

    result_a = mod_a.repos.project_rag
    result_b = mod_b.repos.project_rag
    assert result_a == result_b, (
        f"Same module, different results: {result_a!r} vs {result_b!r}"
    )


def _registry(tmp_path, monkeypatch, text: str):
    """The template under test over its own reader and a made-up registry."""
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    shutil.copy(os.path.join(_TEMPLATES_BIN_DIR, "_machine_local.py"), home / "bin" / "_machine_local.py")
    registry = tmp_path / "registry"
    registry.mkdir()
    (registry / "registry.toml").write_text("schema = 1\n", encoding="utf-8")
    (registry / "registry.local.toml").write_text(text, encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.delenv("MACHINE_LOCAL_DEPTH", raising=False)
    return _fresh_template_module(), registry / "registry.local.toml"


def test_a_name_is_read_once(tmp_path, monkeypatch):
    mod, _ = _registry(tmp_path, monkeypatch, f'"repos.alpha" = "{tmp_path.as_posix()}"\n')
    asked = []
    real = mod.get
    monkeypatch.setattr(mod, "get", lambda key: asked.append(key) or real(key))
    assert mod.repos.alpha == mod.repos.alpha == Path(tmp_path.as_posix())
    assert asked == ["repos.alpha"]


def test_reads_start_no_process_and_answer_as_the_cli(tmp_path, monkeypatch, capsys):
    mod, local = _registry(
        tmp_path, monkeypatch, f'"repos.alpha" = "{tmp_path.as_posix()}"\n"paths.root" = "x"\n"paths.below" = "${{paths.root}}/y"\n"paths.empty" = ""\n'
    )
    monkeypatch.setenv("REPO_BETA", tmp_path.as_posix())
    keys = ("repos.alpha", "repos.beta", "paths.root", "paths.below", "paths.empty", "paths.nope")
    cli = []
    for key in keys:
        done = subprocess.run(
            [sys.executable, mod._reader_path(), "get", key], capture_output=True, text=True, **no_console_creationflags()
        )
        cli.append(done.stdout.strip() if done.returncode == 0 else None)

    def refuse(*args, **kwargs):
        raise AssertionError(f"a read started a process: {args}")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    assert [mod.get(key) for key in keys] == cli == [tmp_path.as_posix(), tmp_path.as_posix(), "x", "x/y", "", None]
    local.write_text('"paths.root" = "z"\n', encoding="utf-8")
    assert mod.get("paths.root") == "z"
    assert capsys.readouterr().out == ""


def test_a_registered_folder_that_is_gone_raises(tmp_path, monkeypatch):
    mod, _ = _registry(tmp_path, monkeypatch, f'"repos.gone" = "{(tmp_path / "gone").as_posix()}"\n')
    with pytest.raises(RuntimeError, match="not a directory"):
        _ = mod.repos.gone


def test_a_malformed_registry_raises_and_does_not_end_the_caller(tmp_path, monkeypatch, capsys):
    mod, _ = _registry(tmp_path, monkeypatch, "not toml = = \n")
    with pytest.raises(RuntimeError, match=r"failed \(2\)"):
        mod.get("paths.root")
    assert "registry.local.toml" in capsys.readouterr().err


def test_a_stalled_read_times_out_and_the_next_one_answers(tmp_path, monkeypatch):
    mod, _ = _registry(tmp_path, monkeypatch, '"paths.root" = "x"\n')
    assert mod.get("paths.root") == "x"
    release = threading.Event()
    monkeypatch.setattr(mod._READER[1], "resolve_one", lambda key: (0, str(release.wait(30))))
    monkeypatch.setattr(mod, "_READ_TIMEOUT_S", 0.05)
    try:
        with pytest.raises(RuntimeError, match="timed out"):
            mod.get("paths.root")
        monkeypatch.setattr(mod, "_READ_TIMEOUT_S", 20.0)
        assert mod.get("paths.root") == "x"
    finally:
        release.set()


def test_an_updated_reader_is_loaded_again(tmp_path, monkeypatch):
    mod, _ = _registry(tmp_path, monkeypatch, '"paths.root" = "x"\n')
    assert mod.get("paths.root") == "x"
    reader = Path(mod._reader_path())
    before = reader.stat().st_mtime_ns
    reader.write_text(reader.read_text(encoding="utf-8") + "\n\ndef resolve_one(key):\n    return 0, 'new'\n", encoding="utf-8")
    os.utime(reader, ns=(before + 10**9, before + 10**9))
    assert mod.get("paths.root") == "new"


def test_a_nested_read_is_refused(tmp_path, monkeypatch):
    mod, _ = _registry(tmp_path, monkeypatch, '"paths.root" = "x"\n')
    monkeypatch.setenv("MACHINE_LOCAL_DEPTH", "1")
    with pytest.raises(RuntimeError, match="nested"):
        mod.get("paths.root")


def test_empty_value_raises_attribute_error(tmp_path, monkeypatch):
    registry_toml = tmp_path / "registry.toml"
    registry_toml.write_text(
        textwrap.dedent("""\
            schema = 1
        """),
        encoding="utf-8",
    )

    registry_local_toml = tmp_path / "registry.local.toml"
    registry_local_toml.write_text(
        textwrap.dedent("""\
            "repos.empty_test" = ""
        """),
        encoding="utf-8",
    )

    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))

    mod = _fresh_module()
    with pytest.raises(AttributeError) as exc_info:
        _ = mod.repos.empty_test
    msg = str(exc_info.value)
    assert "declared but has no value" in msg, (
        f"Expected 'declared but has no value' in message, got: {msg!r}"
    )
    assert "repos.empty_test" in msg, (
        f"Expected 'repos.empty_test' in message, got: {msg!r}"
    )


def test_settings_home_override_wins(monkeypatch):
    """COORDINATOR_SETTINGS_HOME, when set, outranks CLAUDE_HOME and $HOME."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "/tmp/override-settings-home")
    monkeypatch.setenv("CLAUDE_HOME", "/tmp/claude-home-should-be-ignored")
    mod = _fresh_module()
    assert mod._settings_home() == "/tmp/override-settings-home"


def test_settings_home_honors_claude_home(monkeypatch):
    """CLAUDE_HOME is honored when COORDINATOR_SETTINGS_HOME is unset."""
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_HOME", "/tmp/custom-claude-home")
    mod = _fresh_template_module()
    assert mod._settings_home() == os.path.join(
        "/tmp/custom-claude-home", ".agent-coordinator-settings"
    )


def test_settings_home_default_falls_back_to_home(monkeypatch, tmp_path):
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    mod = _fresh_template_module()
    assert mod._settings_home() == os.path.join(str(tmp_path), ".agent-coordinator-settings")
    (tmp_path / ".coordinator-claude-settings").mkdir()
    assert mod._settings_home() == os.path.join(str(tmp_path), ".coordinator-claude-settings")
    (tmp_path / ".agent-coordinator-settings").mkdir()
    assert mod._settings_home() == os.path.join(str(tmp_path), ".agent-coordinator-settings")


def test_reader_path_composes_settings_home_impl_path(monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", "/tmp/probe-settings-home")
    mod = _fresh_template_module()
    assert mod._reader_path() == str(Path("/tmp/probe-settings-home") / "bin" / "_machine_local.py")


def test_help_survives_a_cp1252_default_stdout():
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONIOENCODING", "PYTHONUTF8")}
    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", os.path.join(_TEMPLATES_BIN_DIR, "_machine_local.py"), "--help"],
        capture_output=True, env=env, timeout=30, **no_console_creationflags(),
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert b"UnicodeEncodeError" not in result.stderr
    assert "usage: machine-local" in result.stdout.decode("utf-8")
