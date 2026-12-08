"""Cross-bin hardlink group discovery for door_install.

Finds names in other bin directories that share a file identity with a name in
`bin_dst`, so apply can cover them or refuse before any write. Identity is
`(st_dev, st_ino)` from `os.lstat`, which CPython fills from
GetFileInformationByHandle on Windows. Metadata only: nothing here writes.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import NamedTuple, Optional

Identity = tuple[int, int]


def file_identity(path) -> Optional[Identity]:
    """`(st_dev, st_ino)` of `path` without following symlinks, or None when the path is gone or the
    filesystem reports no file id (`st_ino == 0`); such a name never joins a group. Tests
    monkeypatch this as the NTFS file-id seam."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not st.st_ino:
        return None
    return (st.st_dev, st.st_ino)


class CrossBinGroup(NamedTuple):
    """One identity present in `bin_dst` and in at least one other bin."""

    identity: Identity
    in_bin: list  # names relative to bin_dst, sorted
    outside: list  # absolute Paths in other bins, sorted


def _settings_homes() -> "list[Path]":
    """Settings homes (canonical and legacy) as door_install derives them. Tests monkeypatch this to
    tmp dirs. door_install is imported lazily to avoid an import cycle."""
    from coordinator_core.install import door_install

    return [Path(h) for h in door_install._real_settings_homes()]


def _norm(path) -> str:
    return os.path.normcase(os.path.realpath(path))


def known_bin_dirs(bin_dst, also_bin=()) -> "list[Path]":
    """`bin` under each settings home plus `also_bin`; existing directories only, `bin_dst` removed,
    deduplicated by normcased realpath."""
    target = _norm(bin_dst)
    seen = {target}
    out: list = []
    candidates = [home / "bin" for home in _settings_homes()]
    candidates.extend(Path(p) for p in (also_bin or ()))
    for cand in candidates:
        if not cand.is_dir():
            continue
        key = _norm(cand)
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
    return out


def _skipped(name: str) -> bool:
    from coordinator_core.install.door_install_manifest import BACKUP_PREFIX, _TMP_PREFIX

    return name.startswith(BACKUP_PREFIX) or name.startswith(_TMP_PREFIX) or ".stale-" in name


def regular_files(directory: Path) -> "list[Path]":
    out = []
    try:
        entries = sorted(os.scandir(directory), key=lambda e: e.name)
    except OSError:
        return out
    for entry in entries:
        if _skipped(entry.name):
            continue
        try:
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        out.append(Path(entry.path))
    return out


def residue_link_count(identity, directories) -> int:
    """Count of skipped-name files (backup blobs excluded as directories, `.stale-` residue, restore
    tmp names) in `directories` that share `identity`; they hold links but never join a group."""
    count = 0
    for directory in {_norm(d): Path(d) for d in directories}.values():
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                if not _skipped(entry.name) or entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            if file_identity(entry.path) == identity:
                count += 1
    return count


def discover_cross_bin_groups(bin_dst, other_bins) -> "list[CrossBinGroup]":
    """Groups whose identity appears among `bin_dst`'s top-level regular files and in a top-level
    regular file of some bin in `other_bins`. Skips backup dirs, `.stale-` residue and restore tmp
    names. Sorted by identity."""
    bin_dst = Path(bin_dst)
    inside: dict = {}
    for path in regular_files(bin_dst):
        ident = file_identity(path)
        if ident is not None:
            inside.setdefault(ident, []).append(path.name)
    outside: dict = {}
    for other in other_bins:
        if _norm(other) == _norm(bin_dst):
            continue
        for path in regular_files(Path(other)):
            ident = file_identity(path)
            if ident is not None and ident in inside:
                outside.setdefault(ident, []).append(path)
    return [
        CrossBinGroup(ident, sorted(inside[ident]), sorted(set(outside[ident])))
        for ident in sorted(outside)
    ]


def uncoverable(groups, bin_dst) -> "list[tuple[Path, str]]":
    """`(member, reason)` for each outside member apply cannot safely relink, decided from metadata
    only. `not-writable`: the parent directory fails `os.access(W_OK)`, or on Windows the member does
    (FILE_ATTRIBUTE_READONLY blocks the replace; a POSIX replace needs only the directory). `different-volume`: the member's
    st_dev differs from `bin_dst`'s."""
    bin_dev_ident = file_identity(bin_dst)
    out: list = []
    for group in groups:
        bin_dev = bin_dev_ident[0] if bin_dev_ident else group.identity[0]
        for member in group.outside:
            member = Path(member)
            file_blocks = os.name == "nt" and not os.access(member, os.W_OK)
            if not os.access(member.parent, os.W_OK) or file_blocks:
                out.append((member, "not-writable"))
                continue
            ident = file_identity(member)
            if ident is not None and ident[0] != bin_dev:
                out.append((member, "different-volume"))
    return out
