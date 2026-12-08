"""Check-only census: missing tracked machine-local files are gaps, the family plan still prints, nothing is written."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from coordinator_core.install import substrate
from coordinator_core.install.resolver_family import required_forms_for
from coordinator_core.install.substrate import _TRACKED_ML_FILES

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _snapshot(root: Path) -> "dict[str, bytes | None]":
    out: "dict[str, bytes | None]" = {}
    for p in sorted(root.rglob("*")):
        out[str(p.relative_to(root))] = p.read_bytes() if p.is_file() else None
    return out


def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    sh = home / ".coordinator-claude-settings"
    sh.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(sh))
    plugin = tmp_path / "plugin"
    (plugin / "templates" / "machine-local").mkdir(parents=True)
    (plugin / "templates" / "setup").mkdir(parents=True)
    shutil.copytree(_REPO_ROOT / "coordinator" / "templates" / "bin", plugin / "templates" / "bin")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin))
    monkeypatch.setattr(substrate, "_engine_root_or_raise", lambda: (str(_REPO_ROOT), "test"))
    monkeypatch.setattr(substrate, "_door_only_platform", lambda: True)
    monkeypatch.setattr(substrate, "_door_engine_root", lambda: None)
    return home


@pytest.mark.parametrize("mode", ["flag", "env"])
def test_missing_tracked_files_are_gaps_and_family_plan_prints(tmp_path, monkeypatch, capsys, mode):
    home = _env(tmp_path, monkeypatch)
    if mode == "env":
        monkeypatch.setenv("CHECK_ONLY", "1")
    before = _snapshot(home)

    rc = substrate.run(check_only=(mode == "flag"))

    out = capsys.readouterr().out
    for f in _TRACKED_ML_FILES:
        assert "GAP: tracked machine-local file" in out
        assert f"{f} absent (would seed from" in out
    assert out.count("GAP: tracked machine-local file") == len(_TRACKED_ML_FILES)
    for name in sorted(substrate._AGENT_HELPER_RESERVED_NAMES):
        for form in required_forms_for(name, True):
            assert f"resolver family {name}{form}: missing" in out, (name, form)
    assert rc == 1
    assert _snapshot(home) == before


def test_real_run_still_refuses_absent_template(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    monkeypatch.delenv("CHECK_ONLY", raising=False)
    fake_templates = tmp_path / "no-templates"
    fake_templates.mkdir()
    monkeypatch.setattr(substrate, "_TRACKED_ML_FILES", ("absent-template.md",))
    try:
        substrate.run(check_only=False)
    except substrate.SubstrateFatalError as exc:
        assert "absent-template.md" in str(exc)
    else:
        pytest.fail("real run must refuse an absent tracked template")
