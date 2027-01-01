"""The installer invokes and deploys the engine's own `_machine_local.py`, whatever the plugin holds."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coordinator_core.install import _shared, klabauter_freshness, substrate
from coordinator_core.ops import verify_templates_bin_sync

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ENGINE_READER = _REPO_ROOT / "coordinator" / "templates" / "bin" / "_machine_local.py"

_PLUGIN_READER = "#!/usr/bin/env python3\nimport sys\nsys.exit('plugin reader: no replace verb')\n"


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _plugin_fixture(root: Path) -> None:
    ml_templates = root / "templates" / "machine-local"
    for name in substrate._TRACKED_ML_FILES:
        _write(ml_templates / name, "")
    _write(ml_templates / f"{substrate._ML_UNREAL_TOML_NAME}.example", "")
    _write(ml_templates / f"{substrate._ML_REGISTRY_TOML_NAME}.example", "schema = 1\n")
    _write(ml_templates / f"{substrate._ML_HARDWARE_TOML_NAME}.example", "schema = 1\n")
    manifest = substrate._load_bin_templates_manifest(_REPO_ROOT)
    for entry in manifest.all:
        _write(root / "templates" / "bin" / entry.name, f"plugin::{entry.name}\n")
    _write(root / "templates" / "bin" / "_machine_local.py", _PLUGIN_READER)
    (root / "templates" / "setup").mkdir(parents=True)
    _write(root / "schemas" / "seed-wikis.json", '{"seed_wikis": ["seed.md"]}\n')
    _write(root / "docs" / "wiki" / "seed.md", "seed\n")


def test_resolver_ignores_the_plugin_reader(tmp_path: Path) -> None:
    _plugin_fixture(tmp_path / "plugin")
    expected = [sys.executable, str(_ENGINE_READER)]
    assert _shared.resolve_machine_local_cli(str(tmp_path / "plugin")) == expected
    assert _shared.resolve_machine_local_cli(None) == expected


def test_setup_only_beside_a_replaceless_plugin_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plugin_root = tmp_path / "plugin"
    _plugin_fixture(plugin_root)
    home = tmp_path / "home"
    foreign = tmp_path / "foreign"
    home.mkdir()
    foreign.mkdir()
    settings = tmp_path / "settings-home"

    for name in ("MACHINE_LOCAL_REGISTRY_DIR", "CHECK_ONLY", "AGENT_KLABAUTER_ROOT"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HOME", "USERPROFILE", "CLAUDE_HOME"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(plugin_root))
    monkeypatch.setenv("COORDINATOR_DISABLE_MACHINE_MUTATION", "1")
    monkeypatch.chdir(foreign)
    monkeypatch.setattr(substrate, "_engine_root_or_raise", lambda: (str(_REPO_ROOT), "test-checkout"))
    monkeypatch.setattr(substrate, "_door_engine_root", lambda: None)
    monkeypatch.setattr(substrate, "_door_only_platform", lambda: False)  # no engine root, so no .exe family
    monkeypatch.setattr(substrate, "_run_hardware_audit", lambda *a, **k: None)

    rc = substrate.main(["--setup-only"])

    assert rc == 0
    assert (settings / "machine-local" / "registry.toml").is_file()
    deployed = settings / "bin" / "_machine_local.py"
    assert deployed.read_bytes() == _ENGINE_READER.read_bytes()
    assert (settings / "bin" / "claude_machine_local.py").read_text(encoding="utf-8") == (
        "plugin::claude_machine_local.py\n"
    )


def test_bin_sync_fix_installs_the_engine_reader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plugin_root = tmp_path / "plugin"
    _write(plugin_root / "templates" / "bin" / "_machine_local.py", _PLUGIN_READER)
    live = tmp_path / "settings" / "bin" / "_machine_local.py"
    _write(live, _PLUGIN_READER)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))

    assert verify_templates_bin_sync.main([str(plugin_root)]) == 1
    assert verify_templates_bin_sync.main([str(plugin_root), "--fix"]) == 0
    assert live.read_bytes() == _ENGINE_READER.read_bytes()
    assert verify_templates_bin_sync.main([str(plugin_root)]) == 0


def test_only_the_engine_reader_among_engine_templates_refreshes_bin_shims() -> None:
    changed = "coordinator/templates/bin/_machine_local.py"
    assert _REPO_ROOT / klabauter_freshness.ENGINE_BIN_TEMPLATE == _shared.ENGINE_MACHINE_LOCAL_PY
    assert klabauter_freshness.INSTALLER_BIN_SHIMS in klabauter_freshness.installers_for([changed])
    other = "coordinator/templates/bin/other.py"
    assert klabauter_freshness.INSTALLER_BIN_SHIMS not in klabauter_freshness.installers_for([other])
