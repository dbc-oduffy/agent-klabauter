"""Install-closure and loud-skip tests for the static resolver family on the door-only platform."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install, substrate
from coordinator_core.install.substrate import (
    _CH_FAMILY_FILES,
    _install_bin_resolvers,
    _load_bin_templates_manifest,
    _resolve_bin_templates_manifest_root,
    SubstrateFatalError,
)
from coordinator_core.warm import engine_root as warm_engine_root

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FAMILY = "resolve-coordinator-clone"


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine_root, *, build_exe: bool):
    ml_bin, ch_bin, bin_dst = tmp_path / "ml_bin", tmp_path / "ch_bin", tmp_path / "bin_dst"
    for d in (ml_bin, ch_bin, bin_dst):
        d.mkdir()
    for entry in _load_bin_templates_manifest(_resolve_bin_templates_manifest_root()).install_bin_resolvers_entries():
        (ml_bin / entry.name).write_text(f"ml::{entry.name}\n", encoding="utf-8")
    for f, _exec_bit in _CH_FAMILY_FILES:
        (ch_bin / f).write_text(f"ch::{f}\n", encoding="utf-8")
    monkeypatch.setattr(substrate, "_engine_root_or_raise", lambda: (str(_REPO_ROOT), "test"))
    monkeypatch.setattr(substrate, "_door_only_platform", lambda: True)
    monkeypatch.setattr(substrate, "_door_engine_root", lambda: engine_root)
    monkeypatch.setattr(substrate, "_write_agent_helper_forwarders", lambda *a, **k: [])
    monkeypatch.setattr(substrate, "_install_live_source_tree_forwarders", lambda *a, **k: frozenset())
    monkeypatch.setattr(substrate, "_refuse_machine_mutation", lambda *a, **k: None)
    monkeypatch.setattr(warm_engine_root, "is_engine_root", lambda p: True)
    monkeypatch.setattr(door_install, "engine_carries_entrypoint_script", lambda root, name: True)

    def fake_install(dst, root, name, check_only=False, **_kw):
        if build_exe:
            (dst / f"{name}.exe").write_bytes(b"MZ\x90\x00fake")

    monkeypatch.setattr(door_install, "install_named_forwarder", fake_install)
    return ml_bin, ch_bin, bin_dst


def _run(ml_bin, ch_bin, bin_dst):
    _install_bin_resolvers(ml_bin, ch_bin, bin_dst, check_only=False, python3_cmd_resolved_bin=sys.executable)


def test_all_three_forms_exist_after_install(tmp_path, monkeypatch):
    ml_bin, ch_bin, bin_dst = _prepare(tmp_path, monkeypatch, tmp_path / "engine", build_exe=True)
    _run(ml_bin, ch_bin, bin_dst)
    for form in ("", ".cmd", ".exe"):
        assert (bin_dst / f"{_FAMILY}{form}").exists(), form


def test_door_build_leaving_only_cmd_fails_install_loudly(tmp_path, monkeypatch):
    ml_bin, ch_bin, bin_dst = _prepare(tmp_path, monkeypatch, tmp_path / "engine", build_exe=False)
    with pytest.raises(SubstrateFatalError) as exc:
        _run(ml_bin, ch_bin, bin_dst)
    assert f"{_FAMILY}.exe" in str(exc.value)
    assert "--engine-root" in str(exc.value)


def test_unresolved_engine_root_is_loud_and_fails_closure(tmp_path, monkeypatch, capsys):
    ml_bin, ch_bin, bin_dst = _prepare(tmp_path, monkeypatch, None, build_exe=True)
    with pytest.raises(SubstrateFatalError):
        _run(ml_bin, ch_bin, bin_dst)
    err = capsys.readouterr().err
    assert "[install-substrate] LOUD: static-family .exe images skipped: engine root unresolved; remedy: " in err
    assert "--engine-root" in err


def test_non_engine_root_is_loud_and_fails_closure(tmp_path, monkeypatch, capsys):
    root = tmp_path / "not-engine"
    ml_bin, ch_bin, bin_dst = _prepare(tmp_path, monkeypatch, root, build_exe=True)
    monkeypatch.setattr(warm_engine_root, "is_engine_root", lambda p: False)
    with pytest.raises(SubstrateFatalError):
        _run(ml_bin, ch_bin, bin_dst)
    assert f"{root} is not an engine root" in capsys.readouterr().err


def _windows_claude_author(tmp_path, monkeypatch, engine_root):
    """`_prepare` plus the nt reserved set and a plugin root carrying the claude-author .cmd template."""
    ml_bin, ch_bin, bin_dst = _prepare(tmp_path, monkeypatch, engine_root, build_exe=True)
    monkeypatch.setattr(
        substrate, "_AGENT_HELPER_RESERVED_NAMES", substrate._AGENT_HELPER_RESERVED_NAMES | {"claude-author"}
    )
    plugin = tmp_path / "plugin"
    (plugin / "templates" / "bin").mkdir(parents=True)
    (plugin / "templates" / "bin" / "claude-author-launcher.cmd.tmpl").write_bytes(
        b"@echo off\r\nrem claude-author launcher template\r\n"
    )
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    return ml_bin, ch_bin, bin_dst


def test_windows_install_with_forwarder_absent_ends_with_claude_author_forms_and_passing_check(
    tmp_path, monkeypatch
):
    from coordinator_core.install import resolver_family, settings_home_report

    root = tmp_path / "engine"
    ml_bin, ch_bin, bin_dst = _windows_claude_author(tmp_path, monkeypatch, root)
    assert substrate.CLAUDE_AUTHOR_WINDOWS_FORMS == resolver_family.required_forms_for("claude-author", True)
    assert "claude-author" in resolver_family.expected_names(root)
    for form in ("", ".cmd", ".exe"):
        assert not (bin_dst / f"claude-author{form}").exists()

    _run(ml_bin, ch_bin, bin_dst)

    assert (bin_dst / "claude-author").is_file()
    assert (bin_dst / "claude-author.cmd").is_file()
    assert not (bin_dst / "claude-author.exe").exists()
    missing = resolver_family.missing_forms(bin_dst, resolver_family.expected_names(root), is_windows=True)
    assert [m for m in missing if m.name == "claude-author"] == []
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    for f in bin_dst.iterdir():
        (home / "bin" / f.name).write_bytes(f.read_bytes())
    members = [
        m
        for m in settings_home_report.static_family_members(home, root, is_windows=True)
        if "bin/claude-author" in m.label
    ]
    assert sorted(m.path.name for m in members) == ["claude-author", "claude-author.cmd"]
    assert all(m.present for m in members)


def test_windows_install_without_the_cmd_template_leaves_the_check_reporting_the_cmd(tmp_path, monkeypatch):
    from coordinator_core.install import resolver_family

    root = tmp_path / "engine"
    ml_bin, ch_bin, bin_dst = _windows_claude_author(tmp_path, monkeypatch, root)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "no-plugin"))
    _run(ml_bin, ch_bin, bin_dst)
    missing = [
        (m.name, m.form)
        for m in resolver_family.missing_forms(bin_dst, resolver_family.expected_names(root), is_windows=True)
        if m.name == "claude-author"
    ]
    assert missing == [("claude-author", ".cmd")]


def test_posix_platform_stays_quiet_and_unchecked(tmp_path, monkeypatch, capsys):
    ml_bin, ch_bin, bin_dst = _prepare(tmp_path, monkeypatch, None, build_exe=False)
    monkeypatch.setattr(substrate, "_door_only_platform", lambda: False)
    _run(ml_bin, ch_bin, bin_dst)
    assert "LOUD" not in capsys.readouterr().err
