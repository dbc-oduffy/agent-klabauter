"""Machine-a legacy-alias topology in miniature: retired-bin `hook-run.exe` and `sizing-assemble.exe` are
hardlinks of canonical install targets and are not targets themselves. Apply then undo through
`door_install.main` leaves them present with their original identity and bytes, and the apply receipt
lists them as non-target aliases, never as canonical-launch evidence."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install, door_install_crossbin, door_install_posix_build
from coordinator_core.install import door_install_manifest as manifest_mod
from coordinator_core.warm.door import build as door_build

LEGACY = ("hook-run.exe", "sizing-assemble.exe")


def _fake_build(payload: bytes):
    def _build_or_advise(engine_root, *, python_bin=None, compiler=None, output=None):
        if output.exists():
            output.unlink()
        output.write_bytes(payload)
        door_build.write_sidecar(output, engine_root)
        return door_install_posix_build.PosixDoorBuildResult(built=True, output=output, advisory=None)

    return _build_or_advise


@pytest.fixture
def machine_a(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        door_install, "verify_installed_provenance", lambda bin_dst: type("V", (), {"status": "stale"})()
    )
    monkeypatch.setattr(door_install_posix_build, "build_or_advise", _fake_build(b"new-door"))
    canonical, legacy = tmp_path / "canonical-home", tmp_path / "legacy-home"
    (canonical / "bin").mkdir(parents=True)
    (legacy / "bin").mkdir(parents=True)
    monkeypatch.setattr(door_install_crossbin, "_settings_homes", lambda: [canonical, legacy])
    engine_root = tmp_path / "engine"
    (engine_root / "coordinator_core").mkdir(parents=True)
    (engine_root / "coordinator_core" / "_engine_stamp").write_text("sha:deadbeef\n", encoding="utf-8")
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    door = bin_dst / door_install.DOOR_INSTALLED_NAME
    door.write_bytes(b"old-door")
    os.link(door, bin_dst / "hook-run")
    os.link(door, bin_dst / "launch-a")
    memo = bin_dst / "cross-repo-memo"
    memo.write_bytes(b"old-door")
    os.link(memo, bin_dst / "launch-b")
    legacy_bin = legacy / "bin"
    os.link(door, legacy_bin / "sizing-assemble.exe")
    os.link(memo, legacy_bin / "hook-run.exe")
    return engine_root, bin_dst, legacy_bin


def _identity_and_bytes(paths) -> dict:
    return {str(p): (os.lstat(p).st_dev, os.lstat(p).st_ino, Path(p).read_bytes()) for p in paths}


def _manifest_of(bin_dst: Path) -> Path:
    return sorted(bin_dst.glob(manifest_mod.BACKUP_PREFIX + "*"))[-1] / manifest_mod.MANIFEST_NAME


def test_legacy_aliases_survive_apply_and_undo_and_are_receipted(machine_a, capsys) -> None:
    engine_root, bin_dst, legacy_bin = machine_a
    aliases = [legacy_bin / n for n in LEGACY]
    before = _identity_and_bytes(aliases)
    group_of = {n: os.lstat(legacy_bin / n).st_ino for n in LEGACY}
    assert group_of["hook-run.exe"] != group_of["sizing-assemble.exe"]

    args = ["--bin-dst", str(bin_dst), "--engine-root", str(engine_root)]
    assert door_install.main([*args, "--apply"]) == 0
    out = capsys.readouterr().out

    assert _identity_and_bytes(aliases) == before
    for alias in aliases:
        st = os.lstat(alias)
        assert f"non-target alias {alias} (identity {st.st_dev}:{st.st_ino})" in out
    legacy_lines = [l for l in out.splitlines() if "non-target alias" in l and str(legacy_bin) in l]
    assert len(legacy_lines) == len(LEGACY)
    evidence = next(l for l in out.splitlines() if "canonical-launch evidence" in l)
    assert not any(name in evidence for name in LEGACY)
    assert "hook-run" in evidence

    assert door_install.main(["--undo", str(_manifest_of(bin_dst))]) == 0
    assert _identity_and_bytes(aliases) == before
    assert os.path.samefile(bin_dst / "hook-run", legacy_bin / "sizing-assemble.exe")
    assert os.path.samefile(bin_dst / "cross-repo-memo", legacy_bin / "hook-run.exe")


def test_receipt_is_absent_from_a_refused_apply(machine_a, tmp_path: Path, capsys) -> None:
    engine_root, bin_dst, legacy_bin = machine_a
    stray_dir = tmp_path / "unknown-dir"
    stray_dir.mkdir()
    os.link(bin_dst / "hook-run", stray_dir / "stray")
    before = _identity_and_bytes([legacy_bin / n for n in LEGACY])

    assert door_install.main(["--bin-dst", str(bin_dst), "--engine-root", str(engine_root), "--apply"]) == 1

    captured = capsys.readouterr()
    assert "non-target alias" not in captured.out
    assert _identity_and_bytes([legacy_bin / n for n in LEGACY]) == before
