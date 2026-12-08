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


def test_unswept_displaced_name_stays_recorded_and_never_live(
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
    dim.restore(manifest)
    monkeypatch.undo()
    data = json.loads(manifest.read_text())
    assert data["status"] == "restored" and len(data["displaced"]) == 1
    assert (b / "door.exe").read_bytes() == b"old-door"
    assert (b / data["displaced"][0]).exists()


def _cross_bin_fixture(tmp_path: Path):
    from coordinator_core.install import door_install_crossbin as xb

    b = _make_bin(tmp_path)
    other = tmp_path / "other-bin"
    other.mkdir()
    os.link(b / "door.exe", other / "legacy-door.exe")
    (other / "unrelated.txt").write_bytes(b"unrelated")
    groups = xb.discover_cross_bin_groups(b, [other])
    return xb, b, other, groups


def test_snapshot_records_cross_bin_group_in_schema_2(tmp_path: Path) -> None:
    _xb, b, other, groups = _cross_bin_fixture(tmp_path)
    assert len(groups) == 1
    data = json.loads(dim.snapshot(b, cross_bin=groups).read_text())
    assert data["schema"] == 2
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
    data["schema"] = 3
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
