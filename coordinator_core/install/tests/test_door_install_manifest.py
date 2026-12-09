"""Tests for door_install_manifest: snapshot/restore round-trips, mapped-image
rename-aside, corrupted-blob refusal, symlinks, prior backups, mirror, footprint."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from coordinator_core.install import door_install_manifest as dim


def _make_bin(root: Path) -> Path:
    b = root / "bin"
    b.mkdir()
    (b / "door.exe").write_bytes(b"old-door")
    os.link(b / "door.exe", b / "slot-a")
    os.link(b / "door.exe", b / "slot-b")
    (b / "lone.txt").write_bytes(b"lone")
    (b / "keep.sh").write_bytes(b"#!/bin/sh\n")
    os.chmod(b / "keep.sh", 0o755)
    (b / "sub").mkdir()
    return b


def _mutate(b: Path) -> None:
    (b / "door.exe").unlink()
    (b / "door.exe").write_bytes(b"NEW-door")
    for slot in ("slot-a", "slot-b"):
        (b / slot).unlink()
        os.link(b / "door.exe", b / slot)
    (b / "lone.txt").write_bytes(b"changed")
    (b / "keep.sh").unlink()
    (b / "added.txt").write_bytes(b"added")


def test_snapshot_restore_round_trip_equal_fingerprint(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    before = dim.fingerprint(b)
    assert before["groups"] == [["door.exe", "slot-a", "slot-b"]]
    manifest = dim.snapshot(b)
    assert manifest.parent.name.startswith(dim.BACKUP_PREFIX)
    _mutate(b)
    assert dim.fingerprint(b) != before
    dim.restore(manifest)
    assert dim.fingerprint(b) == before
    assert not manifest.parent.exists()
    assert (b / "door.exe").stat().st_ino == (b / "slot-b").stat().st_ino
    assert (b / "keep.sh").stat().st_mode & 0o777 == 0o755
    assert not (b / "added.txt").exists()
    assert (b / "sub").is_dir()


def test_restore_does_not_rewrite_names_outside_the_group(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    (b / "door.exe").unlink()
    (b / "door.exe").write_bytes(b"NEW-door")
    os.link(b / "door.exe", b / "outsider")
    dim.restore(manifest)
    assert not (b / "outsider").exists()
    assert (b / "door.exe").read_bytes() == b"old-door"


def test_restore_renames_aside_when_replace_and_unlink_are_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _make_bin(tmp_path)
    before = dim.fingerprint(b)
    manifest = dim.snapshot(b)
    _mutate(b)

    real_replace, real_unlink = os.replace, Path.unlink
    mapped = {b / "door.exe", b / "slot-a", b / "added.txt"}
    denied = {"replace": 0, "unlink": 0}

    def replace(src, dst, *a, **k):
        if Path(dst) in mapped and os.path.lexists(dst) and Path(src).name.startswith(dim._TMP_PREFIX):
            denied["replace"] += 1
            raise PermissionError("[WinError 32] mapped")
        return real_replace(src, dst, *a, **k)

    def unlink(self, *a, **k):
        if self in mapped:
            denied["unlink"] += 1
            raise PermissionError("[WinError 32] mapped")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "unlink", unlink)
    dim.restore(manifest)
    assert denied["replace"] >= 1 and denied["unlink"] >= 1
    assert dim.fingerprint(b) == before
    monkeypatch.undo()
    assert not (b / "added.txt").exists()


def test_restore_restores_displaced_when_tmp_replace_fails_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    _mutate(b)
    real_replace = os.replace

    def replace(src, dst, *a, **k):
        if Path(src).name.startswith(dim._TMP_PREFIX):
            raise PermissionError("locked")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(PermissionError):
        dim.restore(manifest)
    assert (b / "door.exe").read_bytes() == b"NEW-door"


def test_corrupted_blob_refuses_and_leaves_bin_untouched(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    _mutate(b)
    mid = dim.fingerprint(b)
    blob = next((manifest.parent / "blobs").iterdir())
    blob.write_bytes(b"corrupt")
    with pytest.raises(dim.ManifestError):
        dim.restore(manifest)
    assert dim.fingerprint(b) == mid
    assert manifest.parent.exists()


def test_missing_blob_refuses(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    next((manifest.parent / "blobs").iterdir()).unlink()
    with pytest.raises(dim.ManifestError):
        dim.restore(manifest)


@pytest.mark.skipif(sys.platform == "win32", reason="symlink creation needs privilege on Windows")
def test_symlink_round_trips_as_symlink_not_grouped(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    os.symlink("door.exe", b / "link-to-door")
    before = dim.fingerprint(b)
    assert before["names"]["link-to-door"] == {"kind": "symlink", "target": "door.exe"}
    assert before["groups"] == [["door.exe", "slot-a", "slot-b"]]
    manifest = dim.snapshot(b)
    (b / "link-to-door").unlink()
    (b / "link-to-door").write_bytes(b"now a file")
    dim.restore(manifest)
    assert (b / "link-to-door").is_symlink()
    assert os.readlink(b / "link-to-door") == "door.exe"
    assert dim.fingerprint(b) == before


def test_second_snapshot_excludes_first_backup_and_undo_keeps_it(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    first = dim.snapshot(b)
    before = dim.fingerprint(b)
    second = dim.snapshot(b)
    assert first.parent != second.parent
    assert not any(n.startswith(dim.BACKUP_PREFIX) for n in json.loads(second.read_text())["entries"])
    _mutate(b)
    dim.restore(second)
    assert first.exists() and not second.parent.exists()
    assert dim.fingerprint(b) == before


def test_snapshot_that_dies_midway_leaves_no_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b = _make_bin(tmp_path)

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(dim.shutil, "copyfile", boom)
    with pytest.raises(OSError):
        dim.snapshot(b)
    assert not list(b.glob(dim.BACKUP_PREFIX + "*"))


def test_fingerprint_ignores_stale_and_backup_names(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    before = dim.fingerprint(b)
    (b / "door.exe.stale-1-2").write_bytes(b"x")
    (b / f"{dim.BACKUP_PREFIX}x").mkdir()
    assert dim.fingerprint(b) == before


def test_mirror_preserves_grouping_and_writes_nothing_to_source(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    before = dim.fingerprint(b)
    mtimes = {p.name: p.lstat().st_mtime_ns for p in b.iterdir()}
    names = sorted(p.name for p in b.iterdir())
    m = dim.mirror(b, tmp_path / "mirror")
    assert dim.fingerprint(m) == before
    assert sorted(p.name for p in b.iterdir()) == names
    assert {p.name: p.lstat().st_mtime_ns for p in b.iterdir()} == mtimes
    assert dim.fingerprint(b) == before


def test_footprint_classifies_written_relinked_removed(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    before = dim.fingerprint(b)
    (b / "slot-a").unlink()
    (b / "slot-a").write_bytes(b"own")
    (b / "keep.sh").unlink()
    (b / "added.txt").write_bytes(b"a")
    fp = dim.footprint(before, dim.fingerprint(b))
    assert fp["removed"] == ["keep.sh"]
    assert fp["written"] == ["added.txt", "slot-a"]
    assert fp["relinked"] == ["door.exe", "slot-a", "slot-b"]
    assert fp["counts"] == {"written": 2, "relinked": 3, "removed": 1}


def test_mark_records_status_and_footprint(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    assert json.loads(manifest.read_text())["status"] == "pre-apply"
    dim.mark(manifest, "failed", {"counts": {"written": 1}})
    data = json.loads(manifest.read_text())
    assert data["status"] == "failed" and data["footprint"]["counts"]["written"] == 1


def test_cli_prints_fingerprint_and_mirrors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    b = _make_bin(tmp_path)
    assert dim.main([str(b)]) == 0
    assert json.loads(capsys.readouterr().out) == dim.fingerprint(b)
    assert dim.main(["--mirror", str(b), str(tmp_path / "m")]) == 0
    assert dim.fingerprint(tmp_path / "m") == dim.fingerprint(b)


def test_nested_files_are_snapshotted_and_restored(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    (b / "sub" / "deep").mkdir()
    (b / "sub" / "inner.txt").write_bytes(b"inner")
    os.link(b / "sub" / "inner.txt", b / "sub" / "deep" / "twin.txt")
    os.link(b / "sub" / "inner.txt", b / "outer-twin")
    before = dim.fingerprint(b)
    assert "sub/deep/twin.txt" in before["names"]
    manifest = dim.snapshot(b)
    (b / "sub" / "inner.txt").write_bytes(b"CHANGED")
    (b / "sub" / "deep" / "twin.txt").unlink()
    (b / "sub" / "extra.txt").write_bytes(b"x")
    dim.restore(manifest)
    assert dim.fingerprint(b) == before
    assert (b / "sub" / "inner.txt").read_bytes() == b"inner"
    assert (b / "sub" / "inner.txt").stat().st_ino == (b / "outer-twin").stat().st_ino
    assert not (b / "sub" / "extra.txt").exists()


def test_per_class_controls_restore_exactly(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    (b / "tool.ps1").write_bytes(b"ps1-bytes\r\n")
    (b / "fwd").write_bytes(b"#!/usr/bin/env python3\nforwarder\n")
    os.chmod(b / "fwd", 0o755)
    before = dim.fingerprint(b)
    manifest = dim.snapshot(b)
    (b / "lone.txt").write_bytes(b"overwritten")
    (b / "tool.ps1").unlink()
    (b / "fwd").unlink()
    (b / "slot-a").unlink()
    (b / "slot-a").write_bytes(b"standalone")
    dim.restore(manifest)
    assert (b / "lone.txt").read_bytes() == b"lone"
    assert (b / "tool.ps1").read_bytes() == b"ps1-bytes\r\n"
    assert (b / "fwd").read_bytes() == b"#!/usr/bin/env python3\nforwarder\n"
    assert (b / "fwd").stat().st_mode & 0o777 == 0o755
    inodes = {(b / n).stat().st_ino for n in ("door.exe", "slot-a", "slot-b")}
    assert len(inodes) == 1 and (b / "lone.txt").stat().st_ino not in inodes
    assert dim.fingerprint(b) == before


def test_displaced_names_are_recorded_in_manifest_then_swept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    (b / "door.exe").unlink()
    (b / "door.exe").write_bytes(b"NEW-door")
    real_replace = os.replace
    seen: dict[str, object] = {}

    def replace(src, dst, *a, **k):
        if Path(dst) == b / "door.exe" and Path(src).name.startswith(dim._TMP_PREFIX) and "denied" not in seen:
            seen["denied"] = True
            raise PermissionError("[WinError 32] mapped")
        return real_replace(src, dst, *a, **k)

    real_unlink = Path.unlink

    def unlink(self, *a, **k):
        if dim._STALE_MARK in self.name and "manifest" not in seen:
            seen["manifest"] = json.loads(manifest.read_text())["displaced"]
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "unlink", unlink)
    dim.restore(manifest)
    assert (b / "door.exe").read_bytes() == b"old-door"
    assert len(seen["manifest"]) == 1 and seen["manifest"][0].startswith("door.exe.stale-")
    assert not [p for p in b.iterdir() if dim._STALE_MARK in p.name]
    assert not manifest.parent.exists()


def test_unswept_displaced_name_is_a_residual_that_keeps_ownership_until_a_clean_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    (b / "door.exe").unlink()
    (b / "door.exe").write_bytes(b"NEW-door")
    real_replace, real_unlink = os.replace, Path.unlink
    first = {"n": 0}

    def replace(src, dst, *a, **k):
        if Path(dst) == b / "door.exe" and Path(src).name.startswith(dim._TMP_PREFIX) and not first["n"]:
            first["n"] = 1
            raise PermissionError("mapped")
        return real_replace(src, dst, *a, **k)

    def unlink(self, *a, **k):
        if dim._STALE_MARK in self.name:
            raise PermissionError("still mapped")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(dim.RestoreResidual) as raised:
        dim.restore(manifest)
    monkeypatch.undo()
    data = json.loads(manifest.read_text())
    assert data["status"] == "residual" and len(data["displaced"]) == 1
    assert raised.value.kind == "residual-busy" and raised.value.paths == [b / data["displaced"][0]]
    assert (b / "door.exe").read_bytes() == b"old-door"
    assert (b / data["displaced"][0]).exists()
    assert dim.restore(manifest) == 6
    assert not [p for p in b.iterdir() if dim._STALE_MARK in p.name]
    assert not manifest.parent.exists()


def _pin_replacement_across_undo(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every `.stale-` path refuses unlink, as a still-mapped replacement does."""
    real_unlink = Path.unlink

    def unlink(self, *a, **k):
        if dim._STALE_MARK in self.name:
            raise PermissionError("still mapped")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)


def test_restore_with_original_available_but_replacement_mapped_is_a_named_residual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    stale, original_id = _apply_with_displacement(b, manifest)
    real_unlink = Path.unlink

    def unlink(self, *a, **k):
        if self == b / "door.exe":
            raise PermissionError("replacement mapped")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    _pin_replacement_across_undo(monkeypatch)
    with pytest.raises(dim.RestoreResidual) as raised:
        dim.restore(manifest)
    monkeypatch.undo()
    (path,) = raised.value.paths
    assert dim._STALE_MARK in path.name and path.read_bytes() == b"NEW-door"
    assert raised.value.residuals == [("residual-busy", path)]
    data = json.loads(manifest.read_text())
    assert data["status"] == "residual" and data["displaced"] == [path.name]
    for name in ("door.exe", "slot-a", "slot-b"):
        assert dim._xb.file_identity(b / name) == original_id
    assert dim.restore(manifest) == 6
    assert not os.path.lexists(path) and not manifest.parent.exists()
    for name in ("door.exe", "slot-a", "slot-b"):
        assert dim._xb.file_identity(b / name) == original_id


def test_cross_bin_retained_replacement_is_a_residual_and_a_later_pass_keeps_the_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xb, b, other, groups = _cross_bin_fixture(tmp_path)
    manifest = dim.snapshot(b, cross_bin=groups)
    stale, original_id = _apply_with_displacement(b, manifest)
    (other / "legacy-door.exe").unlink()
    (other / "legacy-door.exe").write_bytes(b"split")
    real_replace = os.replace
    first = {"n": 0}

    def replace(src, dst, *a, **k):
        if Path(dst) == other / "legacy-door.exe" and Path(src).name.startswith(dim._TMP_PREFIX) and not first["n"]:
            first["n"] = 1
            raise PermissionError("[WinError 32] mapped")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    _pin_replacement_across_undo(monkeypatch)
    with pytest.raises(dim.RestoreResidual) as raised:
        dim.restore(manifest)
    monkeypatch.undo()
    (path,) = raised.value.paths
    assert path.parent == other and path.read_bytes() == b"split"
    assert json.loads(manifest.read_text())["status"] == "residual"
    assert xb.file_identity(other / "legacy-door.exe") == xb.file_identity(b / "door.exe") == original_id
    assert dim.restore(manifest) == 6
    assert not os.path.lexists(path) and not manifest.parent.exists()
    assert xb.file_identity(other / "legacy-door.exe") == xb.file_identity(b / "door.exe") == original_id


def test_cross_bin_cleanup_with_unrelated_id_at_owned_stale_path_is_identity_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xb, b, other, groups = _cross_bin_fixture(tmp_path)
    manifest = dim.snapshot(b, cross_bin=groups)
    _, original_id = _apply_with_displacement(b, manifest)
    (other / "legacy-door.exe").unlink()
    (other / "legacy-door.exe").write_bytes(b"split")
    real_replace = os.replace
    first = {"n": 0}

    def replace(src, dst, *a, **k):
        if Path(dst) == other / "legacy-door.exe" and Path(src).name.startswith(dim._TMP_PREFIX) and not first["n"]:
            first["n"] = 1
            raise PermissionError("[WinError 32] mapped")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    _pin_replacement_across_undo(monkeypatch)
    with pytest.raises(dim.RestoreResidual) as raised:
        dim.restore(manifest)
    monkeypatch.undo()
    (path,) = raised.value.paths
    impostor = other / "impostor.tmp"
    impostor.write_bytes(b"someone else's file")
    os.replace(impostor, path)
    impostor_id = xb.file_identity(path)
    with pytest.raises(dim.RestoreResidual) as again:
        dim.restore(manifest)
    assert again.value.kind == "residual-identity-mismatch" and again.value.paths == [path]
    assert path.read_bytes() == b"someone else's file" and xb.file_identity(path) == impostor_id
    assert json.loads(manifest.read_text())["status"] == "residual"
    assert xb.file_identity(other / "legacy-door.exe") == xb.file_identity(b / "door.exe") == original_id


def test_cleanup_pass_keeps_the_residual_when_the_restored_identity_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    _apply_with_displacement(b, manifest)
    real_unlink = Path.unlink

    def unlink(self, *a, **k):
        if self == b / "door.exe":
            raise PermissionError("replacement mapped")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    _pin_replacement_across_undo(monkeypatch)
    with pytest.raises(dim.RestoreResidual) as raised:
        dim.restore(manifest)
    monkeypatch.undo()
    (path,) = raised.value.paths
    (b / "slot-b").unlink()
    (b / "slot-b").write_bytes(b"old-door")
    with pytest.raises(dim.ManifestError):
        dim.restore(manifest)
    assert path.exists() and json.loads(manifest.read_text())["status"] == "residual"


def _cross_bin_fixture(tmp_path: Path):
    from coordinator_core.install import door_install_crossbin as xb

    b = _make_bin(tmp_path)
    other = tmp_path / "other-bin"
    other.mkdir()
    os.link(b / "door.exe", other / "legacy-door.exe")
    (other / "unrelated.txt").write_bytes(b"unrelated")
    groups = xb.discover_cross_bin_groups(b, [other])
    return xb, b, other, groups


def test_snapshot_records_cross_bin_group_in_current_schema(tmp_path: Path) -> None:
    _xb, b, other, groups = _cross_bin_fixture(tmp_path)
    assert len(groups) == 1
    data = json.loads(dim.snapshot(b, cross_bin=groups).read_text())
    assert data["schema"] == dim.SCHEMA == 3
    (record,) = data["cross_bin"]
    assert record["group"] == data["entries"]["door.exe"]["group"]
    assert record["identity"] == list(groups[0].identity)
    assert record["members"] == [str(other / "legacy-door.exe")]
    assert set(record["member_sha256"]) == set(record["members"])


def test_restore_relinks_outside_member_to_group_head(tmp_path: Path) -> None:
    xb, b, other, groups = _cross_bin_fixture(tmp_path)
    before = dim.fingerprint(b)
    manifest = dim.snapshot(b, cross_bin=groups)
    _mutate(b)
    (other / "legacy-door.exe").unlink()
    (other / "legacy-door.exe").write_bytes(b"legacy-own")
    dim.restore(manifest)
    assert dim.fingerprint(b) == before
    assert (other / "legacy-door.exe").read_bytes() == b"old-door"
    assert xb.file_identity(other / "legacy-door.exe") == xb.file_identity(b / "door.exe")
    assert (other / "unrelated.txt").read_bytes() == b"unrelated"
    assert not [p for p in other.iterdir() if dim._TMP_PREFIX in p.name]


def test_restore_joint_group_across_both_bins_exactly(tmp_path: Path) -> None:
    from coordinator_core.install import door_install_crossbin as xb

    b = _make_bin(tmp_path)
    os.link(b / "door.exe", b / "door-alias.exe")
    other = tmp_path / "other-bin"
    other.mkdir()
    os.link(b / "door.exe", other / "legacy-a.exe")
    os.link(b / "door.exe", other / "legacy-b.exe")
    groups = xb.discover_cross_bin_groups(b, [other])
    manifest = dim.snapshot(b, cross_bin=groups)
    for path in (b / "door.exe", b / "door-alias.exe", other / "legacy-a.exe", other / "legacy-b.exe"):
        path.unlink()
        path.write_bytes(b"split-" + path.name.encode())
    dim.restore(manifest)
    paths = [b / "door.exe", b / "door-alias.exe", other / "legacy-a.exe", other / "legacy-b.exe"]
    assert {p.read_bytes() for p in paths} == {b"old-door"}
    assert len({xb.file_identity(p) for p in paths}) == 1


def test_restore_recreates_missing_outside_member(tmp_path: Path) -> None:
    xb, b, other, groups = _cross_bin_fixture(tmp_path)
    manifest = dim.snapshot(b, cross_bin=groups)
    _mutate(b)
    (other / "legacy-door.exe").unlink()
    dim.restore(manifest)
    assert xb.file_identity(other / "legacy-door.exe") == xb.file_identity(b / "door.exe")


def test_restore_refuses_before_touching_bin_when_outside_member_parent_is_gone(tmp_path: Path) -> None:
    _xb, b, other, groups = _cross_bin_fixture(tmp_path)
    manifest = dim.snapshot(b, cross_bin=groups)
    _mutate(b)
    mutated = dim.fingerprint(b)
    (other / "legacy-door.exe").unlink()
    (other / "unrelated.txt").unlink()
    other.rmdir()
    with pytest.raises(dim.ManifestError, match="no parent directory"):
        dim.restore(manifest)
    assert dim.fingerprint(b) == mutated


def test_restore_seamed_ntfs_ids_converge_on_head_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xb, b, other, groups = _cross_bin_fixture(tmp_path)
    real = xb.file_identity

    def ntfs(path):
        ident = real(path)
        return None if ident is None else (0xABCD1234, ident[1] + 1000)

    monkeypatch.setattr(xb, "file_identity", ntfs)
    manifest = dim.snapshot(b, cross_bin=xb.discover_cross_bin_groups(b, [other]))
    _mutate(b)
    (other / "legacy-door.exe").unlink()
    (other / "legacy-door.exe").write_bytes(b"x")
    dim.restore(manifest)
    assert ntfs(other / "legacy-door.exe") == ntfs(b / "door.exe")


def test_restore_refuses_when_outside_member_does_not_converge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xb, b, other, groups = _cross_bin_fixture(tmp_path)
    manifest = dim.snapshot(b, cross_bin=groups)
    (other / "legacy-door.exe").unlink()
    (other / "legacy-door.exe").write_bytes(b"split")
    real_link = os.link

    def link(src, dst, *a, **k):
        if Path(dst).parent == other:
            Path(dst).write_bytes(b"divergent")
            return None
        return real_link(src, dst, *a, **k)

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(dim.ManifestError, match="recorded bytes"):
        dim.restore(manifest)


def test_restore_renames_busy_outside_member_aside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xb, b, other, groups = _cross_bin_fixture(tmp_path)
    manifest = dim.snapshot(b, cross_bin=groups)
    _mutate(b)
    (other / "legacy-door.exe").unlink()
    (other / "legacy-door.exe").write_bytes(b"split")
    real_replace = os.replace
    busy = {"n": 0}

    def replace(src, dst, *a, **k):
        if Path(dst) == other / "legacy-door.exe" and Path(src).name.startswith(dim._TMP_PREFIX) and not busy["n"]:
            busy["n"] = 1
            raise PermissionError("[WinError 32] mapped")
        return real_replace(src, dst, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    dim.restore(manifest)
    assert busy["n"] == 1
    assert xb.file_identity(other / "legacy-door.exe") == xb.file_identity(b / "door.exe")
    assert not [p for p in other.iterdir() if dim._STALE_MARK in p.name]


def test_schema_1_manifest_without_cross_bin_still_restores(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    before = dim.fingerprint(b)
    manifest = dim.snapshot(b)
    data = json.loads(manifest.read_text())
    data["schema"] = 1
    del data["cross_bin"]
    manifest.write_text(json.dumps(data))
    _mutate(b)
    dim.restore(manifest)
    assert dim.fingerprint(b) == before


def test_unknown_schema_is_refused(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    data = json.loads(manifest.read_text())
    data["schema"] = 4
    manifest.write_text(json.dumps(data))
    with pytest.raises(dim.ManifestError, match="unsupported manifest schema"):
        dim.restore(manifest)


def test_same_microsecond_snapshots_get_distinct_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    b = _make_bin(tmp_path)
    frozen = dim.datetime.now(dim.timezone.utc)

    class Clock:
        @staticmethod
        def now(tz=None):
            return frozen

    monkeypatch.setattr(dim, "datetime", Clock)
    first = dim.snapshot(b)
    with pytest.raises(FileExistsError):
        dim.snapshot(b)
    assert first.exists()
    assert str(os.getpid()) in first.parent.name


def _apply_with_displacement(b: Path, manifest: Path) -> tuple[Path, tuple[int, int]]:
    """Simulate an apply that renamed the canonical image aside and wrote a new one."""
    original_id = dim._xb.file_identity(b / "door.exe")
    stale = b / "door.exe.stale-111-222"
    os.replace(b / "door.exe", stale)
    for slot in ("slot-a", "slot-b"):
        (b / slot).unlink()
    (b / "door.exe").write_bytes(b"NEW-door")
    for slot in ("slot-a", "slot-b"):
        os.link(b / "door.exe", b / slot)
    dim.record_displacement(manifest, stale, b / "door.exe")
    return stale, original_id


def test_snapshot_records_empty_displacements_and_no_unowned_stale_list(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    (b / "old.exe.stale-1-1").write_bytes(b"residue")
    data = json.loads(dim.snapshot(b).read_text())
    assert data["displacements"] == []
    assert "preexisting_stale" not in data
    assert "old.exe.stale-1-1" not in data["entries"]


def test_record_and_drop_displacement(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    stale, original_id = _apply_with_displacement(b, manifest)
    (record,) = json.loads(manifest.read_text())["displacements"]
    assert record["stale"] == stale.name and record["name"] == "door.exe"
    assert record["file_id"] == list(original_id)
    assert record["sha256"] == dim._sha256(stale)
    dim.drop_displacement(manifest, stale)
    assert json.loads(manifest.read_text())["displacements"] == []


def test_restore_moves_back_displaced_image_keeping_file_id(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    before = dim.fingerprint(b)
    manifest = dim.snapshot(b)
    stale, original_id = _apply_with_displacement(b, manifest)
    assert dim.restore(manifest) == 6
    assert dim._xb.file_identity(b / "door.exe") == original_id
    assert dim._xb.file_identity(b / "slot-a") == original_id
    assert dim._xb.file_identity(b / "slot-b") == original_id
    assert not os.path.lexists(stale)
    assert not [p for p in b.iterdir() if dim._STALE_MARK in p.name]
    assert dim.fingerprint(b) == before
    assert not manifest.parent.exists()


def test_unowned_stale_siblings_survive_apply_and_restore(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    pre = b / "door.exe.stale-1-1"
    pre.write_bytes(b"pre-existing residue")
    pre_id = dim._xb.file_identity(pre)
    manifest = dim.snapshot(b)
    stale, original_id = _apply_with_displacement(b, manifest)
    later = b / "lone.txt.stale-9-9"
    later.write_bytes(b"unrecorded")
    later_id = dim._xb.file_identity(later)
    dim.restore(manifest)
    assert pre.read_bytes() == b"pre-existing residue" and dim._xb.file_identity(pre) == pre_id
    assert later.read_bytes() == b"unrecorded" and dim._xb.file_identity(later) == later_id
    assert dim._xb.file_identity(b / "door.exe") == original_id


def test_restore_busy_stale_gives_residual_busy_and_keeps_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    stale, original_id = _apply_with_displacement(b, manifest)
    real_replace, real_unlink = os.replace, Path.unlink

    def replace(src, dst, *a, **k):
        if Path(src) == stale:
            raise PermissionError("mapped")
        return real_replace(src, dst, *a, **k)

    def unlink(self, *a, **k):
        if self == stale:
            raise PermissionError("mapped")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(dim.RestoreResidual) as raised:
        dim.restore(manifest)
    monkeypatch.undo()
    assert raised.value.kind == "residual-busy" and raised.value.paths == [stale]
    assert stale.exists() and dim._xb.file_identity(stale) == original_id
    assert (b / "door.exe").read_bytes() == b"old-door"
    data = json.loads(manifest.read_text())
    assert data["status"] == "residual" and len(data["displacements"]) == 1
    dim.restore(manifest)
    assert dim._xb.file_identity(b / "door.exe") == original_id
    assert not os.path.lexists(stale)


def test_restore_identity_mismatched_stale_gives_named_residual_and_is_untouched(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    stale, _ = _apply_with_displacement(b, manifest)
    stale.write_bytes(b"someone else wrote this")
    with pytest.raises(dim.RestoreResidual) as raised:
        dim.restore(manifest)
    assert raised.value.kind == "residual-identity-mismatch" and raised.value.paths == [stale]
    assert stale.read_bytes() == b"someone else wrote this"
    assert (b / "door.exe").read_bytes() == b"old-door"
    assert manifest.exists()


def test_restore_missing_stale_gives_identity_mismatch(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    manifest = dim.snapshot(b)
    stale, _ = _apply_with_displacement(b, manifest)
    stale.unlink()
    with pytest.raises(dim.RestoreResidual) as raised:
        dim.restore(manifest)
    assert raised.value.kind == "residual-identity-mismatch"


def test_prune_unlinks_recorded_stale_only_when_identity_matches(tmp_path: Path) -> None:
    b = _make_bin(tmp_path)
    first = dim.snapshot(b)
    stale, _ = _apply_with_displacement(b, first)
    other = b / "other.exe.stale-5-5"
    other.write_bytes(b"unowned")
    dim.mark(first, "applied")
    second = dim.snapshot(b)
    dim.mark(second, "applied")
    assert dim.prune(b, 1, second.parent) == [first.parent]
    assert not stale.exists() and other.read_bytes() == b"unowned"


def test_rename_aside_moves_image_back_when_the_manifest_record_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.install import door_install

    image = tmp_path / "door.exe"
    image.write_bytes(b"image")

    class _Failing:
        def record(self, displaced: Path, path: Path) -> None:
            raise OSError("manifest write failed")

    monkeypatch.setattr(door_install, "_displacement_recorder", _Failing())
    with pytest.raises(OSError, match="manifest write failed"):
        door_install._rename_aside(image)
    assert image.read_bytes() == b"image"
    assert not list(tmp_path.glob("door.exe.stale-*"))
