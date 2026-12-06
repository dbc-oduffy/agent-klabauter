"""Tests for the agent-klabauter.door.provenance doctor probe (bin/agent-klabauter-doctor-probe.py)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

_REPO_ROOT = Path(__file__).parent.parent.parent.resolve()
_BIN_PROBE = _REPO_ROOT / "bin" / "agent-klabauter-doctor-probe.py"
_KEY = "agent_klabauter_doctor_probe_door_provenance_unit"

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="source-fingerprint leg is the POSIX path")


@pytest.fixture(scope="module")
def probe_mod() -> ModuleType:
    spec = importlib.util.spec_from_file_location(_KEY, _BIN_PROBE)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_KEY] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def door(probe_mod, tmp_path, monkeypatch):
    """A tmp settings home whose bin holds a fake native door; returns (door_install, bin_dir)."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    probe_mod._ensure_core_importable(_REPO_ROOT)
    from coordinator_core.install import door_install

    bin_dir = tmp_path / "home" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / door_install.DOOR_INSTALLED_NAME).write_bytes(door_install.NATIVE_IMAGE_MAGIC[0] + b"fake-image")
    return door_install, bin_dir


def _write_sidecar(door_install, bin_dir: Path, **overrides) -> Path:
    image = (bin_dir / door_install.DOOR_INSTALLED_NAME).read_bytes()
    record = {
        "image_sha256": hashlib.sha256(image).hexdigest(),
        "sources": dict(door_install._current_source_fingerprint()),
    }
    record.update(overrides)
    path = door_install.installed_provenance_path(bin_dir)
    path.write_text(json.dumps(record), encoding="utf-8")
    return path


def _run(probe_mod):
    return probe_mod._run_probe_door_provenance(_REPO_ROOT)


@posix_only
def test_ok_install_passes(probe_mod, door):
    door_install, bin_dir = door
    _write_sidecar(door_install, bin_dir)
    result = _run(probe_mod)
    assert result.probe == "agent-klabauter.door.provenance"
    assert result.status == "PASS"
    assert result.required is False


@posix_only
def test_stale_sources_fail_with_setup_remediation(probe_mod, door):
    door_install, bin_dir = door
    sources = dict(door_install._current_source_fingerprint())
    sources["door_posix.c"] = "0" * 64
    _write_sidecar(door_install, bin_dir, sources=sources)
    result = _run(probe_mod)
    assert result.status == "DEGRADED"
    assert "stale" in result.detail and "door_posix.c" in result.detail
    assert "python3 scripts/setup.py" in result.remediation


@posix_only
def test_image_hash_mismatch_names_both_hashes(probe_mod, door):
    door_install, bin_dir = door
    _write_sidecar(door_install, bin_dir, image_sha256="b" * 64)
    actual = hashlib.sha256((bin_dir / door_install.DOOR_INSTALLED_NAME).read_bytes()).hexdigest()
    result = _run(probe_mod)
    assert result.status == "DEGRADED"
    assert "b" * 64 in result.detail and actual in result.detail
    assert "python3 scripts/setup.py" in result.remediation


@posix_only
def test_orphan_sidecar_fails_naming_file_and_is_not_deleted(probe_mod, door):
    door_install, bin_dir = door
    _write_sidecar(door_install, bin_dir)
    orphan = bin_dir / ".door-no24h.provenance.json"
    orphan.write_text("{}", encoding="utf-8")
    result = _run(probe_mod)
    assert result.status == "DEGRADED"
    assert ".door-no24h.provenance.json" in result.detail
    assert "describes no installed binary" in result.remediation
    assert orphan.exists()


def test_orphan_scan_ignores_installer_sidecar(probe_mod, door, monkeypatch):
    door_install, bin_dir = door
    door_install.installed_provenance_path(bin_dir).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        door_install, "verify_installed_provenance", lambda _b: door_install.ProvenanceVerdict("ok", "fine")
    )
    result = _run(probe_mod)
    assert result.status == "PASS"
    assert result.data["orphans"] == []


@pytest.mark.parametrize(
    ("verdict", "status", "required_remediation"),
    [
        ("ok", "PASS", None),
        ("stale", "DEGRADED", "python3 scripts/setup.py"),
        ("mismatch", "DEGRADED", "python3 scripts/setup.py"),
        ("absent", "DEGRADED", "python3 scripts/setup.py"),
        ("no-door", "INFO", None),
        ("unrecorded", "INFO", None),
        ("unverifiable", "INFO", None),
    ],
)
def test_every_verdict_maps(probe_mod, door, monkeypatch, verdict, status, required_remediation):
    door_install, _bin = door
    monkeypatch.setattr(
        door_install, "verify_installed_provenance", lambda _b: door_install.ProvenanceVerdict(verdict, "detail-x")
    )
    result = _run(probe_mod)
    assert result.status == status
    assert "detail-x" in result.detail
    if required_remediation:
        assert required_remediation in result.remediation


def _force_prebuilt_leg(probe_mod, door_install, monkeypatch, drift):
    monkeypatch.setattr(probe_mod, "_door_prebuilt_leg_applies", lambda: True)
    monkeypatch.setattr(
        door_install, "verify_installed_provenance", lambda _b: door_install.ProvenanceVerdict("ok", "fine")
    )
    if isinstance(drift, Exception):
        def raiser():
            raise drift
        monkeypatch.setattr(door_install, "committed_prebuilt_source_drift", raiser)
    else:
        monkeypatch.setattr(door_install, "committed_prebuilt_source_drift", lambda: drift)


def test_prebuilt_drift_fails_naming_each_source(probe_mod, door, monkeypatch):
    door_install, _bin = door
    _force_prebuilt_leg(probe_mod, door_install, monkeypatch, ["door.c", "door_win.c"])
    result = _run(probe_mod)
    assert result.status == "DEGRADED"
    assert "door.c" in result.detail and "door_win.c" in result.detail
    assert result.required is False


def test_prebuilt_current_leaves_ok_verdict_passing(probe_mod, door, monkeypatch):
    door_install, _bin = door
    _force_prebuilt_leg(probe_mod, door_install, monkeypatch, [])
    assert _run(probe_mod).status == "PASS"


def test_prebuilt_unreadable_sidecar_is_degraded_naming_error(probe_mod, door, monkeypatch):
    door_install, _bin = door
    _force_prebuilt_leg(probe_mod, door_install, monkeypatch, door_install.DoorInstallError("no readable sidecar-x"))
    result = _run(probe_mod)
    assert result.status == "DEGRADED"
    assert "no readable sidecar-x" in result.detail
    assert "unexpected_error" not in result.data


def test_prebuilt_leg_skipped_off_windows(probe_mod, door, monkeypatch):
    door_install, _bin = door
    monkeypatch.setattr(probe_mod.sys, "platform", "linux")
    monkeypatch.setattr(
        door_install, "verify_installed_provenance", lambda _b: door_install.ProvenanceVerdict("ok", "fine")
    )

    def boom():
        raise AssertionError("prebuilt leg must not run off Windows")

    monkeypatch.setattr(door_install, "committed_prebuilt_source_drift", boom)
    assert _run(probe_mod).status == "PASS"


def test_verdict_reads_disk_not_a_warm_scan_inventory(probe_mod, door, monkeypatch):
    door_install, bin_dir = door
    monkeypatch.setattr(door_install, "is_native_image", lambda _p: True)
    first = _run(probe_mod)
    assert first.data["verdict"] == "absent"
    assert first.status == "DEGRADED"
    _write_sidecar(door_install, bin_dir, image_sha256="0" * 64)
    second = _run(probe_mod)
    assert second.data["verdict"] == "mismatch"
    assert second.status == "DEGRADED"


def test_unresolved_root_is_skipped_info(probe_mod):
    result = probe_mod._run_probe_door_provenance(None)
    assert result.status == "INFO"
    assert result.skipped is True


def test_verifier_crash_becomes_degraded_envelope(probe_mod, door, monkeypatch):
    door_install, _bin = door

    def boom(_b):
        raise RuntimeError("boom")

    monkeypatch.setattr(door_install, "verify_installed_provenance", boom)
    result = _run(probe_mod)
    assert result.status == "DEGRADED"
    assert "boom" in result.detail


def test_probe_registered_in_toml():
    text = (_REPO_ROOT / "bin" / "doctor-probes.toml").read_text(encoding="utf-8")
    assert 'id = "agent-klabauter.door.provenance"' in text
    assert "_run_probe_door_provenance" in text
