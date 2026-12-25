"""Characterization + parity tests for coordinator_core.ops.register_coordinator_mirror.

Port of: register-coordinator-mirror.sh (DoE 6fb5fb37, 2026-07-22).
Spec backlink: example-retrieval-repo archive/specs/2026-05/2026-05-21-plugin-source-live-mirror-doctrine.md § Chunk 5 / AC-7
"""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.register_coordinator_mirror import (
    _SECTION_HEADER,
    main,
    register,
    resolve_registry_path,
)

_LIVE_PATH = "/Users/alice/X/coordinator-content-repo/coordinator"


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    """Every test gets its own settings-home sandbox; no test touches the real registry."""
    monkeypatch.delenv("CLAUDE_HOME", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home / ".agent-coordinator-settings"))
    return home


# ---------------------------------------------------------------------------
# resolve_registry_path — matches the bash oracle's `claude-home machine-local`
# ---------------------------------------------------------------------------


def test_resolve_registry_path_under_settings_home_machine_local(_isolated_env):
    reg_path = resolve_registry_path()
    assert reg_path == _isolated_env / ".agent-coordinator-settings" / "machine-local" / "registry.local.toml"


# ---------------------------------------------------------------------------
# register() — direct unit coverage of the write/idempotency/check-only logic
# ---------------------------------------------------------------------------


def test_check_only_absent_registry_reports_would_write(tmp_path, capsys):
    reg_path = tmp_path / "registry.local.toml"

    rc = register(reg_path, _LIVE_PATH, check_only=True)

    # Section header absent -- a real run would write it, so check-only now
    # fails loud rather than reporting an always-green 0.
    assert rc == 1
    assert "coordinator_plugin_mirrors: check failed:" in capsys.readouterr().out
    assert not reg_path.exists()


def test_write_creates_file_with_schema_and_section(tmp_path, capsys):
    reg_path = tmp_path / "registry.local.toml"

    rc = register(reg_path, _LIVE_PATH, check_only=False)

    assert rc == 0
    text = reg_path.read_text(encoding="utf-8")
    assert text.startswith("schema = 1\n")
    assert _SECTION_HEADER in text
    assert 'propagation_mode = "source_is_live"' in text
    assert f'live_path = "{_LIVE_PATH}"' in text
    assert "Coordinator plugin registered" in capsys.readouterr().out


def test_write_preserves_existing_content_and_appends(tmp_path):
    reg_path = tmp_path / "registry.local.toml"
    reg_path.write_text('schema = 1\nfoo = "bar"\n', encoding="utf-8")

    rc = register(reg_path, _LIVE_PATH, check_only=False)

    assert rc == 0
    text = reg_path.read_text(encoding="utf-8")
    assert text.startswith('schema = 1\nfoo = "bar"\n')
    assert _SECTION_HEADER in text


def test_write_is_idempotent_skips_when_already_registered(tmp_path, capsys):
    reg_path = tmp_path / "registry.local.toml"
    register(reg_path, _LIVE_PATH, check_only=False)
    capsys.readouterr()

    rc = register(reg_path, _LIVE_PATH, check_only=False)

    assert rc == 0
    assert "already registered — skipping." in capsys.readouterr().out


def test_check_only_after_write_reports_ready(tmp_path, capsys):
    reg_path = tmp_path / "registry.local.toml"
    register(reg_path, _LIVE_PATH, check_only=False)
    capsys.readouterr()

    rc = register(reg_path, _LIVE_PATH, check_only=True)

    assert rc == 0
    assert "coordinator_plugin_mirrors: ready" in capsys.readouterr().out


def test_write_escapes_toml_special_characters_in_live_path(tmp_path):
    reg_path = tmp_path / "registry.local.toml"
    tricky = 'C:\\Users\\o d"uffy'

    register(reg_path, tricky, check_only=False)

    text = reg_path.read_text(encoding="utf-8")
    assert 'live_path = "C:\\\\Users\\\\o d\\"uffy"' in text


def test_no_mtime_churn_on_idempotent_rerun(tmp_path):
    reg_path = tmp_path / "registry.local.toml"
    register(reg_path, _LIVE_PATH, check_only=False)
    first_text = reg_path.read_text(encoding="utf-8")

    register(reg_path, _LIVE_PATH, check_only=False)

    assert reg_path.read_text(encoding="utf-8") == first_text


# ---------------------------------------------------------------------------
# main() — CLI arg-parsing parity with the bash oracle
# ---------------------------------------------------------------------------


def test_main_requires_live_path(capsys):
    rc = main(["--check-only"])

    assert rc == 1
    assert "--live-path is required" in capsys.readouterr().err


def test_main_check_only_flag_form(_isolated_env, capsys):
    rc = main(["--check-only", "--live-path", _LIVE_PATH])

    assert rc == 1
    assert "would write" in capsys.readouterr().out


def test_main_live_path_equals_form(_isolated_env):
    # A real (non-check-only) run: this test asserts `--live-path=` equals-form
    # parsing, which is orthogonal to --check-only's own freshness exit code.
    rc = main(["--live-path=" + _LIVE_PATH])

    assert rc == 0


def test_main_writes_live_registry(_isolated_env):
    rc = main(["--live-path", _LIVE_PATH])

    assert rc == 0
    reg_path = resolve_registry_path()
    assert reg_path.exists()
    assert _LIVE_PATH in reg_path.read_text(encoding="utf-8")


def test_main_unrecognized_argv_token_silently_ignored(_isolated_env):
    """Matches the bash oracle's looseness: only argv[1] was ever inspected for the
    literal "--check-only" string; everything else was dropped on the floor."""
    rc = main(["--bogus-flag", "--live-path", _LIVE_PATH, "extra", "junk"])

    assert rc == 0


# ---------------------------------------------------------------------------
# The retired key: copied once per field, never changed
# ---------------------------------------------------------------------------

_NEW = "plugin.mirrors.agent-coordinator"
_OLD = "plugin.mirrors.coordinator-claude"


def _box(tmp_path, body: str):
    clone = tmp_path / "clone"
    (clone / "coordinator").mkdir(parents=True)
    reg_path = tmp_path / "registry.local.toml"
    reg_path.write_text(f"schema = 1\n\"repos.doe\" = '{clone.as_posix()}'\n" + body.format(clone=clone.as_posix()), encoding="utf-8")
    return reg_path, clone


def _flat_of(reg_path):
    from coordinator_core.machine_resolver import load_flat_registry_file

    return load_flat_registry_file(reg_path)


def test_only_the_old_key_is_copied_once_in_key_form(tmp_path):
    reg_path, clone = _box(
        tmp_path, f"[{_OLD}]\npropagation_mode = 'source_is_live'\nlive_path = '{{clone}}/coordinator'\nsource_path = '{{clone}}/coordinator'\n"
    )

    assert register(reg_path, "/elsewhere/coordinator", check_only=False) == 0

    flat = _flat_of(reg_path)
    assert flat[f"{_NEW}.live_path"] == flat[f"{_NEW}.source_path"] == "${repos.doe}/coordinator"
    assert flat[f"{_OLD}.live_path"] == f"{clone.as_posix()}/coordinator"
    before = reg_path.read_text(encoding="utf-8")
    assert register(reg_path, "/elsewhere/coordinator", check_only=False) == 0
    assert reg_path.read_text(encoding="utf-8") == before


def test_both_keys_keep_the_new_value(tmp_path):
    reg_path, _clone = _box(
        tmp_path, f"\"{_NEW}.live_path\" = '/kept'\n\"{_NEW}.propagation_mode\" = 'mine'\n[{_OLD}]\nlive_path = '{{clone}}/coordinator'\n"
    )
    before = reg_path.read_text(encoding="utf-8")

    assert register(reg_path, "/elsewhere/coordinator", check_only=False) == 0

    assert reg_path.read_text(encoding="utf-8") == before


def test_no_key_writes_the_given_path_in_key_form(tmp_path):
    reg_path, clone = _box(tmp_path, "")

    assert register(reg_path, str(clone / "coordinator"), check_only=False) == 0

    assert _flat_of(reg_path)[f"{_NEW}.live_path"] == "${repos.doe}/coordinator"


def test_an_old_value_in_the_retired_plugin_cache_is_not_copied(tmp_path):
    old = tmp_path / "plugins" / "cache" / "coordinator-claude" / "coordinator" / "4.6.26"
    old.mkdir(parents=True)
    reg_path, clone = _box(tmp_path, f"[{_OLD}]\nlive_path = '{old.as_posix()}'\n")

    assert register(reg_path, str(clone / "coordinator"), check_only=False) == 0

    assert _flat_of(reg_path)[f"{_NEW}.live_path"] == "${repos.doe}/coordinator"


def test_a_cleared_section_is_filled_in_place(tmp_path):
    reg_path, clone = _box(tmp_path, f"[{_NEW}]\nlive_path = ''\n\n[other]\nkey = 'v'\n")

    assert register(reg_path, str(clone / "coordinator"), check_only=False) == 0

    flat = _flat_of(reg_path)
    assert flat[f"{_NEW}.live_path"] == "${repos.doe}/coordinator" and flat["other.key"] == "v"


def test_key_form_with_the_path_rules_of_windows(monkeypatch):
    import ntpath

    from coordinator_core.ops import register_coordinator_mirror as op

    monkeypatch.setattr(op.os.path, "normcase", ntpath.normcase)
    roots = {"repos.doe": "C:/Users/o/X/coordinator-content-repo"}

    assert op._key_form("c:\\users\\o\\X\\coordinator-content-repo\\coordinator", roots) == "${repos.doe}/coordinator"
    assert op._key_form("C:/Users/o/X/coordinator-content-repo-2/coordinator", roots) == "C:/Users/o/X/coordinator-content-repo-2/coordinator"
