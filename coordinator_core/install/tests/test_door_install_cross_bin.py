"""Tests for `door_install.main` over hardlink groups that span bin directories: --check-only reports
them, apply then undo restores names, bytes and grouping across both bins, and an uncoverable member
or an unaccounted alias refuses before any write."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install, door_install_crossbin, door_install_posix_build
from coordinator_core.install import door_install_manifest as manifest_mod
from coordinator_core.warm.door import build as door_build

NAMES = ("hook-run", "cross-repo-memo")


def _fake_build(payload: bytes):
    def _build_or_advise(engine_root, *, python_bin=None, compiler=None, output=None):
        if output.exists():
            output.unlink()
        output.write_bytes(payload)
        door_build.write_sidecar(output, engine_root)
        return door_install_posix_build.PosixDoorBuildResult(built=True, output=output, advisory=None)

    return _build_or_advise


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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
    for name in NAMES:
        os.link(door, bin_dst / name)
    return engine_root, bin_dst, legacy / "bin"


def _args(engine_root: Path, bin_dst: Path, *extra: str) -> list[str]:
    return ["--bin-dst", str(bin_dst), "--engine-root", str(engine_root), *extra]


def _backups(bin_dst: Path) -> list[Path]:
    return sorted(bin_dst.glob(manifest_mod.BACKUP_PREFIX + "*"))


def _manifest_of(bin_dst: Path) -> Path:
    return _backups(bin_dst)[-1] / manifest_mod.MANIFEST_NAME


def _state(*dirs: Path) -> dict:
    """name -> (bytes, partition label) across `dirs`; the label is the sorted member set, so equal
    states mean equal names, bytes and grouping."""
    by_ino: dict = {}
    for d in dirs:
        for p in d.iterdir():
            if p.is_file() and not p.is_symlink():
                by_ino.setdefault(os.lstat(p).st_ino, []).append(str(p))
    out = {}
    for members in by_ino.values():
        group = tuple(sorted(members))
        for m in members:
            out[m] = (Path(m).read_bytes(), group)
    return out


def test_check_only_reports_the_cross_bin_group(scratch, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    alias = legacy_bin / "sizing-assemble"
    os.link(bin_dst / "hook-run", alias)

    door_install.main(_args(engine_root, bin_dst, "--check-only"))

    out = capsys.readouterr().out
    line = next(l for l in out.splitlines() if "cross-bin group" in l)
    st = os.lstat(alias)
    assert f"{st.st_dev}:{st.st_ino} (3 in bin)" in line and str(alias) in line
    assert not _backups(bin_dst)


def test_check_only_without_a_group_prints_no_cross_bin_line(scratch, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    (legacy_bin / "unrelated").write_bytes(b"old-door")
    door_install.main(_args(engine_root, bin_dst, "--check-only"))
    assert "cross-bin group" not in capsys.readouterr().out


def test_also_bin_names_an_extra_dir(scratch, tmp_path: Path, capsys) -> None:
    engine_root, bin_dst, _ = scratch
    extra = tmp_path / "extra-bin"
    extra.mkdir()
    os.link(bin_dst / "hook-run", extra / "hook-run-copy")
    door_install.main(_args(engine_root, bin_dst, "--check-only", "--also-bin", str(extra)))
    assert str(extra / "hook-run-copy") in capsys.readouterr().out


def test_apply_then_undo_preserves_the_joint_group_and_non_target_aliases(scratch) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "sizing-assemble")
    os.link(bin_dst / "hook-run", legacy_bin / "legacy-alias")
    before = _state(bin_dst, legacy_bin)

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    assert _backups(bin_dst)
    # non-target aliases keep their old bytes and stay grouped with each other.
    assert (legacy_bin / "legacy-alias").read_bytes() == b"old-door"
    assert os.path.samefile(legacy_bin / "legacy-alias", legacy_bin / "sizing-assemble")

    assert door_install.main(["--undo", str(_manifest_of(bin_dst))]) == 0
    assert _state(bin_dst, legacy_bin) == before
    assert os.path.samefile(bin_dst / "hook-run", legacy_bin / "sizing-assemble")
    assert not _backups(bin_dst)


def test_undo_relinks_a_split_cross_bin_group(scratch) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "sizing-assemble")
    before = _state(bin_dst, legacy_bin)
    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    (legacy_bin / "sizing-assemble").unlink()
    (legacy_bin / "sizing-assemble").write_bytes(b"diverged")

    assert door_install.main(["--undo", str(_manifest_of(bin_dst))]) == 0
    assert _state(bin_dst, legacy_bin) == before


def test_unaccounted_alias_refuses_before_any_write(scratch, tmp_path: Path, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "sizing-assemble")
    hidden = tmp_path / "unknown-dir"
    hidden.mkdir()
    os.link(bin_dst / "hook-run", hidden / "stray")
    before = _state(bin_dst, legacy_bin)

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 1

    err = capsys.readouterr().err
    st = os.lstat(bin_dst / "hook-run")
    assert "refusing: cross-bin hardlink group cannot be covered" in err
    assert f"unaccounted alias {st.st_dev}:{st.st_ino}: 1 link(s) not found in known bins" in err
    assert str(legacy_bin / "sizing-assemble") in err
    assert not _backups(bin_dst)
    assert _state(bin_dst, legacy_bin) == before


def test_check_only_predicts_the_unaccounted_alias_refusal(scratch, tmp_path: Path, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "sizing-assemble")
    os.link(bin_dst / "hook-run", tmp_path / "stray")
    door_install.main(_args(engine_root, bin_dst, "--check-only"))
    assert "cannot be covered: unaccounted alias" in capsys.readouterr().out


def test_alias_in_an_unknown_dir_with_no_cross_bin_group_refuses(scratch, tmp_path: Path, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    hidden = tmp_path / "unknown-dir"
    hidden.mkdir()
    os.link(bin_dst / "hook-run", hidden / "stray")
    before = _state(bin_dst, legacy_bin)

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 1

    err = capsys.readouterr().err
    st = os.lstat(bin_dst / "hook-run")
    assert f"unaccounted alias {st.st_dev}:{st.st_ino}: 1 link(s)" in err
    assert not _backups(bin_dst)
    assert _state(bin_dst, legacy_bin) == before


def test_outside_non_target_aliases_keep_bytes_and_stay_grouped(scratch) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", bin_dst / "plain-alias")
    os.link(bin_dst / "hook-run", legacy_bin / "legacy-a")
    os.link(bin_dst / "hook-run", legacy_bin / "legacy-b")
    before = _state(bin_dst, legacy_bin)

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0

    assert (bin_dst / "plain-alias").read_bytes() == b"new-door"
    assert (legacy_bin / "legacy-a").read_bytes() == b"old-door"
    assert os.path.samefile(legacy_bin / "legacy-a", legacy_bin / "legacy-b")
    assert not os.path.samefile(legacy_bin / "legacy-a", bin_dst / "plain-alias")

    assert door_install.main(["--undo", str(_manifest_of(bin_dst))]) == 0
    assert _state(bin_dst, legacy_bin) == before


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs POSIX non-root")
def test_non_writable_member_dir_refuses_before_any_write(scratch, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "sizing-assemble")
    before = _state(bin_dst, legacy_bin)
    legacy_bin.chmod(0o555)
    try:
        assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 1
    finally:
        legacy_bin.chmod(0o755)
    err = capsys.readouterr().err
    assert "refusing: cross-bin hardlink group cannot be covered: not-writable" in err
    assert str(legacy_bin / "sizing-assemble") in err and str(bin_dst / "hook-run") in err
    assert not _backups(bin_dst)
    assert _state(bin_dst, legacy_bin) == before


def _ntfs_ids(monkeypatch: pytest.MonkeyPatch, volumes: dict) -> None:
    """Seam: file ids as (volume serial, file index), the volume chosen per parent directory."""
    real = door_install_crossbin.file_identity

    def ntfs_identity(path):
        ident = real(path)
        if ident is None:
            return None
        serial = volumes.get(str(Path(path).parent), volumes.get(str(path), 0xA1B2C3D4))
        return (serial, 0x0001000000000000 + ident[1])

    monkeypatch.setattr(door_install_crossbin, "file_identity", ntfs_identity)


def test_ntfs_file_ids_group_survives_apply_then_undo(scratch, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "hook-run.exe")
    before = _state(bin_dst, legacy_bin)
    _ntfs_ids(monkeypatch, {})

    door_install.main(_args(engine_root, bin_dst, "--check-only"))
    out = capsys.readouterr().out
    assert "cross-bin group 2712847316:" in out and str(legacy_bin / "hook-run.exe") in out

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    assert door_install.main(["--undo", str(_manifest_of(bin_dst))]) == 0
    assert _state(bin_dst, legacy_bin) == before


def test_member_on_a_different_ntfs_volume_refuses_before_any_write(
    scratch, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "hook-run.exe")
    before = _state(bin_dst, legacy_bin)
    _ntfs_ids(monkeypatch, {str(legacy_bin): 0x0BADF00D})
    # a differently-numbered volume cannot share an identity with bin_dst, so seam the group in directly.
    group = door_install_crossbin.CrossBinGroup(
        (0xA1B2C3D4, 1), ["hook-run"], [legacy_bin / "hook-run.exe"]
    )
    monkeypatch.setattr(door_install_crossbin, "discover_cross_bin_groups", lambda *_a, **_k: [group])
    monkeypatch.setattr(door_install, "_link_count", lambda _p: 2)

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 1

    err = capsys.readouterr().err
    assert "cannot be covered: different-volume" in err and str(legacy_bin / "hook-run.exe") in err
    assert not _backups(bin_dst)
    assert _state(bin_dst, legacy_bin) == before


def test_stale_residue_link_is_not_an_unaccounted_alias(scratch, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "hook-run.exe")
    os.link(bin_dst / "hook-run", bin_dst / "hook-run.stale-1-2")

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    assert "unaccounted alias" not in capsys.readouterr().err


def test_unnamed_extra_link_still_refuses_as_unaccounted_alias(scratch, tmp_path, capsys) -> None:
    engine_root, bin_dst, legacy_bin = scratch
    os.link(bin_dst / "hook-run", legacy_bin / "hook-run.exe")
    os.link(bin_dst / "hook-run", tmp_path / "elsewhere")

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 1
    assert "unaccounted alias" in capsys.readouterr().err
