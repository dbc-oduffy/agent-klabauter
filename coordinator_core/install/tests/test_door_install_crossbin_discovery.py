"""Cross-bin hardlink discovery: POSIX groups, seamed NTFS ids, coverability."""

from __future__ import annotations

import os
import sys
import types

import pytest

from coordinator_core.install import door_install_crossbin as cb


def _mk(tmp_path):
    a = tmp_path / "a" / "bin"
    b = tmp_path / "b" / "bin"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    return a, b


def test_posix_group_across_two_dirs_found(tmp_path):
    a, b = _mk(tmp_path)
    (a / "tool.exe").write_bytes(b"x")
    os.link(a / "tool.exe", a / "tool2.exe")
    os.link(a / "tool.exe", b / "legacy.exe")
    (b / "unrelated.exe").write_bytes(b"y")
    groups = cb.discover_cross_bin_groups(a, [b])
    assert len(groups) == 1
    assert groups[0].in_bin == ["tool.exe", "tool2.exe"]
    assert groups[0].outside == [b / "legacy.exe"]
    assert groups[0].identity == cb.file_identity(a / "tool.exe")


def test_no_group_when_unlinked_and_skips_residue(tmp_path):
    a, b = _mk(tmp_path)
    (a / "t.exe").write_bytes(b"x")
    (b / "t.exe").write_bytes(b"x")
    os.link(a / "t.exe", b / "t.exe.stale-1-2")
    os.link(a / "t.exe", b / ".door-install-backup-x")
    assert cb.discover_cross_bin_groups(a, [b]) == []


def test_seamed_win32_ids_form_group(tmp_path, monkeypatch):
    a, b = _mk(tmp_path)
    (a / "hook-run.exe").write_bytes(b"1")
    (b / "hook-run.exe").write_bytes(b"1")
    (b / "other.exe").write_bytes(b"2")
    ids = {
        str(a / "hook-run.exe"): (0xABCD, 77),
        str(b / "hook-run.exe"): (0xABCD, 77),
        str(b / "other.exe"): (0xABCD, 78),
    }
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(cb, "file_identity", lambda p: ids.get(str(p)))
    groups = cb.discover_cross_bin_groups(a, [b])
    assert [(g.identity, g.in_bin, g.outside) for g in groups] == [
        ((0xABCD, 77), ["hook-run.exe"], [b / "hook-run.exe"])
    ]


def test_zero_inode_never_forms_group(tmp_path, monkeypatch):
    a, b = _mk(tmp_path)
    (a / "t.exe").write_bytes(b"x")
    (b / "t.exe").write_bytes(b"x")
    real = os.lstat

    def zero_ino(path, *args, **kw):
        st = real(path, *args, **kw)
        return os.stat_result((st.st_mode, 0, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
                               st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

    monkeypatch.setattr(cb, "os", types.SimpleNamespace(**{**vars(os), "lstat": zero_ino}))
    assert cb.file_identity(a / "t.exe") is None
    assert cb.discover_cross_bin_groups(a, [b]) == []


def test_read_only_member_dir_is_not_writable(tmp_path):
    if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
        pytest.skip("directory mode is not enforced here")
    a, b = _mk(tmp_path)
    (a / "t.exe").write_bytes(b"x")
    os.link(a / "t.exe", b / "t.exe")
    groups = cb.discover_cross_bin_groups(a, [b])
    b.chmod(0o555)
    try:
        assert cb.uncoverable(groups, a) == [(b / "t.exe", "not-writable")]
    finally:
        b.chmod(0o755)


def test_read_only_member_file_is_not_writable(tmp_path, monkeypatch):
    a, b = _mk(tmp_path)
    (a / "t.exe").write_bytes(b"x")
    os.link(a / "t.exe", b / "t.exe")
    groups = cb.discover_cross_bin_groups(a, [b])
    real = os.access
    fake = lambda p, m: False if str(p) == str(b / "t.exe") else real(p, m)
    monkeypatch.setattr(cb, "os", types.SimpleNamespace(**{**vars(os), "access": fake, "name": "nt"}))
    assert cb.uncoverable(groups, a) == [(b / "t.exe", "not-writable")]


def test_read_only_member_file_on_posix_is_replaceable(tmp_path, monkeypatch):
    a, b = _mk(tmp_path)
    (a / "t.exe").write_bytes(b"x")
    os.link(a / "t.exe", b / "t.exe")
    groups = cb.discover_cross_bin_groups(a, [b])
    real = os.access
    fake = lambda p, m: False if str(p) == str(b / "t.exe") else real(p, m)
    monkeypatch.setattr(cb, "os", types.SimpleNamespace(**{**vars(os), "access": fake, "name": "posix"}))
    assert cb.uncoverable(groups, a) == []


def test_seamed_different_volume(tmp_path, monkeypatch):
    a, b = _mk(tmp_path)
    (a / "t.exe").write_bytes(b"x")
    os.link(a / "t.exe", b / "t.exe")
    groups = cb.discover_cross_bin_groups(a, [b])
    assert cb.uncoverable(groups, a) == []
    real = cb.file_identity
    monkeypatch.setattr(
        cb, "file_identity",
        lambda p: (999, 5) if str(p) == str(b / "t.exe") else real(p),
    )
    assert cb.uncoverable(groups, a) == [(b / "t.exe", "different-volume")]


def test_residue_link_count_counts_skipped_names_across_bins(tmp_path):
    a, b = _mk(tmp_path)
    (a / "t.exe").write_bytes(b"x")
    os.link(a / "t.exe", b / "t.exe")
    os.link(a / "t.exe", a / "t.exe.stale-1-2")
    os.link(a / "t.exe", b / ".door-restore-tmp-9-1")
    (b / "other.exe.stale-3").write_bytes(b"z")
    ident = cb.file_identity(a / "t.exe")
    assert cb.residue_link_count(ident, [a, b]) == 2
    assert cb.residue_link_count(ident, [a, a, b]) == 2
    assert cb.residue_link_count(ident, [a]) == 1


def test_known_bin_dirs_dedupes_and_drops_bin_dst(tmp_path, monkeypatch):
    h1, h2, missing = tmp_path / "h1", tmp_path / "h2", tmp_path / "h3"
    for h in (h1, h2):
        (h / "bin").mkdir(parents=True)
    extra = tmp_path / "extra"
    extra.mkdir()
    monkeypatch.setattr(cb, "_settings_homes", lambda: [h1, h2, missing])
    got = cb.known_bin_dirs(h1 / "bin", [extra, h2 / "bin", tmp_path / "nope"])
    assert got == [h2 / "bin", extra]
