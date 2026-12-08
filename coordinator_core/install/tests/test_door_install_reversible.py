"""Tests for `door_install.main` --apply / --undo / --check-only against a scratch bin:
apply then undo is the identity on names, bytes and hardlink grouping; a mid-apply
failure rolls back; check-only writes nothing and prints the footprint."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install, door_install_manifest as manifest_mod
from coordinator_core.install import door_install_posix_build
from coordinator_core.warm.door import build as door_build

NAMES = ("hook-run", "cross-repo-memo", "coordinator-queue-append")


def _fake_build(payload: bytes):
    def _build_or_advise(engine_root, *, python_bin=None, compiler=None, output=None):
        if output.exists():
            output.unlink()
        output.write_bytes(payload)
        door_build.write_sidecar(output, engine_root)
        return door_install_posix_build.PosixDoorBuildResult(built=True, output=output, advisory=None)

    return _build_or_advise


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        door_install, "verify_installed_provenance", lambda bin_dst: type("V", (), {"status": "stale"})()
    )
    monkeypatch.setattr(door_install_posix_build, "build_or_advise", _fake_build(b"new-door"))
    engine_root = tmp_path / "engine"
    (engine_root / "coordinator_core").mkdir(parents=True)
    (engine_root / "coordinator_core" / "_engine_stamp").write_text("sha:deadbeef\n", encoding="utf-8")
    bin_dst = tmp_path / "bin"
    bin_dst.mkdir()
    door = bin_dst / door_install.DOOR_INSTALLED_NAME
    door.write_bytes(b"old-door")
    for name in NAMES:
        os.link(door, bin_dst / name)
    (bin_dst / "unrelated-tool").write_bytes(b"old-door")
    (bin_dst / "coordinator-invoke.ps1").write_bytes(b"ps1 sibling")
    try:
        os.symlink("unrelated-tool", bin_dst / "a-link")
    except (OSError, NotImplementedError):
        pass
    return engine_root, bin_dst


def _args(engine_root: Path, bin_dst: Path, *extra: str) -> list[str]:
    return ["--bin-dst", str(bin_dst), "--engine-root", str(engine_root), *extra]


def _backups(bin_dst: Path) -> list[Path]:
    return sorted(bin_dst.glob(manifest_mod.BACKUP_PREFIX + "*"))


def _manifest_of(bin_dst: Path) -> Path:
    return _backups(bin_dst)[-1] / manifest_mod.MANIFEST_NAME


def test_apply_then_undo_restores_names_bytes_and_grouping(scratch, capsys) -> None:
    engine_root, bin_dst = scratch
    before = manifest_mod.fingerprint(bin_dst)

    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    out = capsys.readouterr().out
    assert "[door-install] manifest:" in out and "footprint: written=" in out
    assert manifest_mod.fingerprint(bin_dst) != before
    manifest = _manifest_of(bin_dst)
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "applied"

    assert door_install.main(["--undo", str(manifest)]) == 0
    assert "[door-install] undo: restored" in capsys.readouterr().out
    assert manifest_mod.fingerprint(bin_dst) == before
    assert not _backups(bin_dst)


def test_bare_invocation_applies(scratch) -> None:
    engine_root, bin_dst = scratch
    assert door_install.main(_args(engine_root, bin_dst)) == 0
    assert _backups(bin_dst)


def test_mid_apply_failure_rolls_back(scratch, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    engine_root, bin_dst = scratch
    before = manifest_mod.fingerprint(bin_dst)

    def boom(*a, **k):
        raise RuntimeError("late failure")

    monkeypatch.setattr(door_install, "_sweep_unresolvable_named_images", boom)
    with pytest.raises(RuntimeError, match="late failure"):
        door_install.main(_args(engine_root, bin_dst, "--apply"))

    assert "rolled back" in capsys.readouterr().err
    assert manifest_mod.fingerprint(bin_dst) == before
    assert not _backups(bin_dst)


def test_failed_rollback_keeps_manifest_and_undo_finishes(scratch, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    engine_root, bin_dst = scratch
    before = manifest_mod.fingerprint(bin_dst)
    real_restore = manifest_mod.restore

    def boom(*a, **k):
        raise RuntimeError("late failure")

    def restore_once_broken(path):
        monkeypatch.setattr(manifest_mod, "restore", real_restore)
        raise manifest_mod.ManifestError("simulated restore failure")

    monkeypatch.setattr(door_install, "_sweep_unresolvable_named_images", boom)
    monkeypatch.setattr(manifest_mod, "restore", restore_once_broken)
    with pytest.raises(RuntimeError):
        door_install.main(_args(engine_root, bin_dst, "--apply"))

    err = capsys.readouterr().err
    assert "rollback failed" in err and "--undo" in err
    manifest = _manifest_of(bin_dst)
    assert json.loads(manifest.read_text(encoding="utf-8"))["status"] == "failed"
    assert manifest_mod.fingerprint(bin_dst) != before

    assert door_install.main(["--undo", str(manifest)]) == 0
    assert manifest_mod.fingerprint(bin_dst) == before


def test_declined_route_exits_zero_and_marks_applied(scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    engine_root, bin_dst = scratch

    def declined(*a, **k):
        raise door_install.DoorRouteDeclined("declined")

    monkeypatch.setattr(door_install, "install_door", declined)
    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    assert json.loads(_manifest_of(bin_dst).read_text(encoding="utf-8"))["status"] == "applied"


def test_check_only_prints_footprint_and_writes_nothing(scratch, capsys) -> None:
    engine_root, bin_dst = scratch
    before = manifest_mod.fingerprint(bin_dst)
    mtimes = {p.name: p.lstat().st_mtime_ns for p in bin_dst.iterdir()}
    dir_mtime = bin_dst.stat().st_mtime_ns
    degrade_rows = len(door_install.install_door_degrade_rows(engine_root))

    door_install.main(_args(engine_root, bin_dst, "--check-only"))

    out = capsys.readouterr().out
    assert "[door-install] footprint: written=" in out
    assert f"write {bin_dst / door_install.DOOR_INSTALLED_NAME}" in out
    assert manifest_mod.fingerprint(bin_dst) == before
    assert {p.name: p.lstat().st_mtime_ns for p in bin_dst.iterdir()} == mtimes
    assert bin_dst.stat().st_mtime_ns == dir_mtime
    assert not _backups(bin_dst)
    assert len(door_install.install_door_degrade_rows(engine_root)) == degrade_rows


def test_check_only_flags_a_mapped_image(scratch, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    engine_root, bin_dst = scratch
    door = bin_dst / door_install.DOOR_INSTALLED_NAME
    real_open = open

    def locked_open(file, mode="r", *a, **k):
        if Path(file) == door and "+" in mode:
            raise PermissionError("mapped image")
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", locked_open)
    door_install.main(_args(engine_root, bin_dst, "--check-only"))
    assert f"rename-aside (write refused) {door}" in capsys.readouterr().out


def test_check_only_names_a_mapped_image_on_windows(scratch, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    engine_root, bin_dst = scratch
    door = bin_dst / door_install.DOOR_INSTALLED_NAME
    real_open = open

    def locked_open(file, mode="r", *a, **k):
        if Path(file) == door and "+" in mode:
            raise PermissionError("mapped image")
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", locked_open)
    monkeypatch.setattr(door_install.sys, "platform", "win32")
    lines = door_install._footprint_lines(
        {"counts": {"written": 1, "relinked": 0, "removed": 0}, "written": [door.name], "relinked": [], "removed": []},
        bin_dst,
    )
    assert f"[door-install]   rename-aside (mapped image) {door}.stale-<pid>-<ts>" in lines


def test_apply_prunes_applied_backups_beyond_the_keep_bound(scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    engine_root, bin_dst = scratch
    monkeypatch.setattr(manifest_mod, "KEEP_APPLIED_BACKUPS", 2)
    for i in range(4):
        monkeypatch.setattr(door_install_posix_build, "build_or_advise", _fake_build(b"door-%d" % i))
        assert door_install.main(_args(engine_root, bin_dst)) == 0
    kept = _backups(bin_dst)
    assert len(kept) == 2
    assert json.loads((kept[-1] / manifest_mod.MANIFEST_NAME).read_text())["status"] == "applied"


def test_prune_keeps_a_failed_backup_and_the_current_one(tmp_path: Path) -> None:
    bin_dst = tmp_path / "bin"
    dirs = []
    for i, status in enumerate(("failed", "applied", "applied", "applied")):
        d = bin_dst / f"{manifest_mod.BACKUP_PREFIX}2026010{i}"
        d.mkdir(parents=True)
        (d / manifest_mod.MANIFEST_NAME).write_text(json.dumps({"status": status}))
        dirs.append(d)
    removed = manifest_mod.prune(bin_dst, keep=2, current=dirs[3])
    assert removed == [dirs[1]]
    assert dirs[0].exists() and dirs[2].exists() and dirs[3].exists()


def test_modes_are_mutually_exclusive(scratch) -> None:
    engine_root, bin_dst = scratch
    with pytest.raises(SystemExit):
        door_install.main(_args(engine_root, bin_dst, "--apply", "--check-only"))


def test_undo_renames_a_mapped_image_aside(scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    engine_root, bin_dst = scratch
    before = manifest_mod.fingerprint(bin_dst)
    assert door_install.main(_args(engine_root, bin_dst, "--apply")) == 0
    manifest = _manifest_of(bin_dst)
    door = bin_dst / door_install.DOOR_INSTALLED_NAME

    real_replace = os.replace
    seen: list[str] = []

    def locked_replace(src, dst, *a, **k):
        seen.append(Path(dst).name)
        if Path(dst) == door and Path(src).name.startswith(manifest_mod._TMP_PREFIX) and seen.count(door.name) == 1:
            raise PermissionError("mapped image")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(manifest_mod.os, "replace", locked_replace)
    assert door_install.main(["--undo", str(manifest)]) == 0

    assert any(".stale-" in name for name in seen)
    assert manifest_mod.fingerprint(bin_dst) == before


def test_second_apply_and_undo_leave_the_first_backup(scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    engine_root, bin_dst = scratch
    assert door_install.main(_args(engine_root, bin_dst)) == 0
    first = _backups(bin_dst)
    after_first = manifest_mod.fingerprint(bin_dst)
    monkeypatch.setattr(door_install_posix_build, "build_or_advise", _fake_build(b"newer-door"))

    assert door_install.main(_args(engine_root, bin_dst)) == 0
    second = [b for b in _backups(bin_dst) if b not in first]
    assert len(second) == 1

    assert door_install.main(["--undo", str(second[0] / manifest_mod.MANIFEST_NAME)]) == 0
    assert _backups(bin_dst) == first
    assert manifest_mod.fingerprint(bin_dst) == after_first


def test_undo_with_a_corrupted_blob_exits_one_and_changes_nothing(scratch, capsys) -> None:
    engine_root, bin_dst = scratch
    assert door_install.main(_args(engine_root, bin_dst)) == 0
    manifest = _manifest_of(bin_dst)
    applied = manifest_mod.fingerprint(bin_dst)
    blob = next((manifest.parent / "blobs").iterdir())
    blob.write_bytes(b"corrupt")

    assert door_install.main(["--undo", str(manifest)]) == 1
    assert "undo failed" in capsys.readouterr().err
    assert manifest_mod.fingerprint(bin_dst) == applied


def test_undo_refuses_a_bin_dst_that_disagrees_with_the_manifest(scratch, tmp_path: Path) -> None:
    engine_root, bin_dst = scratch
    assert door_install.main(_args(engine_root, bin_dst)) == 0
    other = tmp_path / "other"
    other.mkdir()
    assert door_install.main(["--undo", str(_manifest_of(bin_dst)), "--bin-dst", str(other)]) == 1


def test_check_only_never_runs_the_launch_probe(scratch, monkeypatch: pytest.MonkeyPatch) -> None:
    engine_root, bin_dst = scratch
    calls: list[Path] = []
    monkeypatch.setattr(door_install, "_resolve_launch_probe", lambda: (lambda image: calls.append(image) or (True, "ran")))

    door_install.main(_args(engine_root, bin_dst, "--check-only"))

    assert calls == []
