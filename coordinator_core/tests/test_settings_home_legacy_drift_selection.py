"""Settings-home root selection: inherited legacy env is drift, an explicit override is honoured, both named."""
from __future__ import annotations

import asyncio
from pathlib import Path

from coordinator_core import _settings_home as sh
from coordinator_core.install import resolver_family
from coordinator_core.ops import content_root_resolve as crr


def _base(tmp_path: Path, monkeypatch, *, canonical: bool, legacy: bool) -> Path:
    base = tmp_path / "home"
    base.mkdir()
    if canonical:
        (base / sh.SETTINGS_DIR_NAME).mkdir()
    if legacy:
        (base / sh.LEGACY_SETTINGS_DIR_NAME).mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(base))
    monkeypatch.delenv("COORDINATOR_SETTINGS_HOME", raising=False)
    return base


def test_inherited_legacy_env_with_canonical_present_is_drift(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch, canonical=True, legacy=True)
    legacy = str(base / sh.LEGACY_SETTINGS_DIR_NAME)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", legacy)
    sel = sh.settings_home_selection()
    assert sel.root == base / sh.SETTINGS_DIR_NAME
    assert sel.reason == "drift" and sel.drift
    assert legacy in sel.note and "drift" in sel.note
    assert sh.settings_home() == sel.root


def test_explicit_isolated_override_is_kept_without_drift(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch, canonical=True, legacy=True)
    private = tmp_path / "private-home"
    private.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(private))
    sel = sh.settings_home_selection()
    assert sel.root == private
    assert sel.reason == "override" and not sel.drift
    assert "drift" not in sel.note.replace("reason=override", "")
    assert str(private) in sel.note
    assert sh.settings_home() == private


def test_legacy_only_is_the_documented_fallback_not_drift(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch, canonical=False, legacy=True)
    sel = sh.settings_home_selection()
    assert sel.root == base / sh.LEGACY_SETTINGS_DIR_NAME and sel.reason == "legacy-fallback"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(sel.root))
    again = sh.settings_home_selection()
    assert again.root == sel.root and not again.drift


def test_no_override_canonical_is_named_canonical(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch, canonical=True, legacy=False)
    sel = sh.settings_home_selection()
    assert (sel.root, sel.reason) == (base / sh.SETTINGS_DIR_NAME, "canonical")


def test_resolver_install_target_and_note_report_chosen_root(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch, canonical=True, legacy=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(base / sh.LEGACY_SETTINGS_DIR_NAME))
    assert resolver_family.install_bin_dir() == base / sh.SETTINGS_DIR_NAME / "bin"
    note = resolver_family.selection_note()
    assert str(base / sh.SETTINGS_DIR_NAME) in note and "reason=drift" in note
    assert str(base / sh.LEGACY_SETTINGS_DIR_NAME) in note


def test_tool_gate_lookup_reports_chosen_root_and_reason_in_the_refusal(tmp_path, monkeypatch):
    base = _base(tmp_path, monkeypatch, canonical=True, legacy=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(base / sh.LEGACY_SETTINGS_DIR_NAME))
    home = base / sh.SETTINGS_DIR_NAME
    monkeypatch.setattr(crr, "_is_windows", lambda: True)
    monkeypatch.setattr(
        "coordinator_core.resolve_coordinator_clone.family_advisory", lambda: (str(home), "")
    )
    out = asyncio.run(crr._content_root_resolve({}, None))
    assert "reason=drift" in out["settings_home_selection"]
    refusal = out["refusal"]
    expected = str(home / "bin" / "resolve-coordinator-clone.exe")
    assert expected in [launcher["path"] for launcher in refusal["launchers"]]
    assert refusal["settings_home_selection"] == out["settings_home_selection"]
    assert str(base / sh.LEGACY_SETTINGS_DIR_NAME / "bin") not in refusal["message"]


def test_tool_gate_with_explicit_override_reports_override(tmp_path, monkeypatch):
    _base(tmp_path, monkeypatch, canonical=True, legacy=False)
    private = tmp_path / "private-home"
    (private / "bin").mkdir(parents=True)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(private))
    monkeypatch.setattr(crr, "_is_windows", lambda: True)
    monkeypatch.setattr(
        "coordinator_core.resolve_coordinator_clone.family_advisory", lambda: (str(private), "")
    )
    out = asyncio.run(crr._content_root_resolve({}, None))
    assert "reason=override" in out["settings_home_selection"]
    assert str(private / "bin" / "resolve-coordinator-clone.exe") in out["refusal"]["message"]
