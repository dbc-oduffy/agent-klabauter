"""Windows-shaped tests for the claude-author bare and .cmd writer in substrate."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install, substrate
from coordinator_core.install._shared import claude_author_wrapper_source
from coordinator_core.install.substrate import (
    _CH_FAMILY_FILES,
    _install_bin_resolvers,
    _load_bin_templates_manifest,
    _resolve_bin_templates_manifest_root,
    _write_claude_author_windows_forms,
)
from coordinator_core.ops import gen_claude_author_launcher, install_health_run
from coordinator_core.warm import engine_root as warm_engine_root

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TMPL_BYTES = b"@echo off\r\nrem claude-author launcher template\r\n"


@pytest.fixture
def plugin_root(tmp_path, monkeypatch):
    root = tmp_path / "plugin"
    (root / "templates" / "bin").mkdir(parents=True)
    (root / "templates" / "bin" / "claude-author-launcher.cmd.tmpl").write_bytes(_TMPL_BYTES)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    return root


def _write(tmp_path, *, check_only=False):
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir(exist_ok=True)
    written = _write_claude_author_windows_forms(bin_dst, _REPO_ROOT, None, check_only)
    return bin_dst, written


def test_forms_constant_has_no_exe():
    assert substrate.CLAUDE_AUTHOR_WINDOWS_FORMS == ("", ".cmd")


def test_bare_and_cmd_written_and_no_exe(tmp_path, plugin_root):
    bin_dst, written = _write(tmp_path)
    assert sorted(Path(p).name for p in written) == ["claude-author", "claude-author.cmd"]
    assert (bin_dst / "claude-author").is_file()
    assert (bin_dst / "claude-author.cmd").is_file()
    assert not (bin_dst / "claude-author.exe").exists()
    assert sorted(p.name for p in bin_dst.iterdir()) == ["claude-author", "claude-author.cmd"]


def test_bare_form_is_the_wrapper_source_bytes(tmp_path, plugin_root):
    bin_dst, _ = _write(tmp_path)
    expected = claude_author_wrapper_source(_REPO_ROOT).read_bytes()
    assert (bin_dst / "claude-author").read_bytes() == expected


def test_bare_form_passes_launch_chain_check(tmp_path, plugin_root, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(install_health_run, "settings_home", lambda: home)
    bin_dst = home / "bin"
    bin_dst.mkdir(parents=True)
    _write_claude_author_windows_forms(bin_dst, _REPO_ROOT, None, False)
    assert install_health_run.check_launch_chain_intact(str(plugin_root), str(_REPO_ROOT)) == 0


def test_cmd_form_equals_render_launcher_bytes(tmp_path, plugin_root):
    bin_dst, _ = _write(tmp_path)
    tmpl = plugin_root / "templates" / "bin" / "claude-author-launcher.cmd.tmpl"
    assert (bin_dst / "claude-author.cmd").read_bytes() == gen_claude_author_launcher.render_launcher_bytes(str(tmpl))
    assert (bin_dst / "claude-author.cmd").read_bytes() == _TMPL_BYTES


def test_missing_template_writes_bare_only_and_says_so(tmp_path, monkeypatch, capsys):
    empty = tmp_path / "empty-plugin"
    empty.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(empty))
    bin_dst, written = _write(tmp_path)
    assert [Path(p).name for p in written] == ["claude-author"]
    assert (bin_dst / "claude-author").is_file()
    assert not (bin_dst / "claude-author.cmd").exists()
    out = capsys.readouterr().out
    assert out.count("[claude-author] .cmd template not found:") == 1


def test_check_only_writes_nothing(tmp_path, plugin_root):
    bin_dst, written = _write(tmp_path, check_only=True)
    assert [Path(p).name for p in written] == ["claude-author", "claude-author.cmd"]
    assert list(bin_dst.iterdir()) == []


def _prepare_install(tmp_path, monkeypatch, *, windows: bool):
    ml_bin, ch_bin, bin_dst = tmp_path / "ml_bin", tmp_path / "ch_bin", tmp_path / "bin_dst"
    for d in (ml_bin, ch_bin, bin_dst):
        d.mkdir()
    for entry in _load_bin_templates_manifest(_resolve_bin_templates_manifest_root()).install_bin_resolvers_entries():
        (ml_bin / entry.name).write_text(f"ml::{entry.name}\n", encoding="utf-8")
    for f, _exec_bit in _CH_FAMILY_FILES:
        (ch_bin / f).write_text(f"ch::{f}\n", encoding="utf-8")
    monkeypatch.setattr(substrate, "_engine_root_or_raise", lambda: (str(_REPO_ROOT), "test"))
    monkeypatch.setattr(substrate, "_door_only_platform", lambda: windows)
    if windows:
        monkeypatch.setattr(
            substrate,
            "_AGENT_HELPER_RESERVED_NAMES",
            frozenset(substrate._AGENT_HELPER_RESERVED_NAMES | {"claude-author"}),
        )
    monkeypatch.setattr(substrate, "_door_engine_root", lambda: tmp_path / "engine")
    monkeypatch.setattr(substrate, "_write_agent_helper_forwarders", lambda *a, **k: [])
    monkeypatch.setattr(substrate, "_install_live_source_tree_forwarders", lambda *a, **k: frozenset())
    monkeypatch.setattr(substrate, "_refuse_machine_mutation", lambda *a, **k: None)
    monkeypatch.setattr(warm_engine_root, "is_engine_root", lambda p: True)
    monkeypatch.setattr(door_install, "engine_carries_entrypoint_script", lambda root, name: True)
    monkeypatch.setattr(
        door_install,
        "install_named_forwarder",
        lambda dst, root, name, check_only=False, **_kw: (dst / f"{name}.exe").write_bytes(b"MZ\x90\x00fake"),
    )
    return ml_bin, ch_bin, bin_dst


def _run(ml_bin, ch_bin, bin_dst):
    _install_bin_resolvers(ml_bin, ch_bin, bin_dst, check_only=False, python3_cmd_resolved_bin=sys.executable)


def test_install_bin_resolvers_writes_forms_and_keeps_them_off_the_prune(tmp_path, plugin_root, monkeypatch):
    ml_bin, ch_bin, bin_dst = _prepare_install(tmp_path, monkeypatch, windows=True)
    substrate._write_bin_manifest(bin_dst, frozenset({"claude-author", "claude-author.cmd"}))
    (bin_dst / "claude-author").write_text("stale", encoding="utf-8")
    (bin_dst / "claude-author.cmd").write_text("stale", encoding="utf-8")
    _run(ml_bin, ch_bin, bin_dst)
    assert (bin_dst / "claude-author").read_bytes() == claude_author_wrapper_source(_REPO_ROOT).read_bytes()
    assert (bin_dst / "claude-author.cmd").read_bytes() == _TMPL_BYTES
    assert not (bin_dst / "claude-author.exe").exists()


def test_install_bin_resolvers_posix_writes_no_claude_author(tmp_path, plugin_root, monkeypatch):
    ml_bin, ch_bin, bin_dst = _prepare_install(tmp_path, monkeypatch, windows=False)
    _run(ml_bin, ch_bin, bin_dst)
    assert not any(p.name.startswith("claude-author") for p in bin_dst.iterdir())


def test_install_bin_resolvers_keeps_prior_cmd_when_template_unresolvable(tmp_path, monkeypatch):
    empty = tmp_path / "empty-plugin"
    empty.mkdir()
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(empty))
    ml_bin, ch_bin, bin_dst = _prepare_install(tmp_path, monkeypatch, windows=True)
    substrate._write_bin_manifest(bin_dst, frozenset({"claude-author", "claude-author.cmd"}))
    (bin_dst / "claude-author.cmd").write_bytes(b"prior-cmd")
    _run(ml_bin, ch_bin, bin_dst)
    assert (bin_dst / "claude-author.cmd").read_bytes() == b"prior-cmd"
    assert (bin_dst / "claude-author").is_file()
