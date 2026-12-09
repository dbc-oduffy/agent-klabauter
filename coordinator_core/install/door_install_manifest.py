"""Whole-bin snapshot, restore, fingerprint and footprint for door_install.

`snapshot` copies every entry (subdirectories included) of a bin directory into a
`.door-install-backup-<UTC>/` sibling (one byte copy per inode group) before an
install mutates it; `restore` puts names, bytes, modes and hardlink grouping
back; `fingerprint` and `footprint` compare two bin states; `mirror` builds a
grouping-faithful copy without touching the source. Runnable as
`python -m coordinator_core.install.door_install_manifest BIN` (fingerprint
JSON) or `... --mirror SRC DST`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from coordinator_core.install import door_install_crossbin as _xb

SCHEMA = 3
_READABLE_SCHEMAS = (1, 2, 3)
BACKUP_PREFIX = ".door-install-backup-"
_STALE_MARK = ".stale-"
_TMP_PREFIX = ".door-restore-tmp-"
MANIFEST_NAME = "manifest.json"
KEEP_APPLIED_BACKUPS = 5


class ManifestError(RuntimeError):
    """A manifest or blob failed verification, or a restore did not converge."""


class RestoreResidual(ManifestError):
    """A restore finished everything else but left apply-owned displaced images behind.

    `kind` is `residual-busy` (the stale image would not move or unlink) or
    `residual-identity-mismatch` (it is missing or no longer matches its recorded
    file id and bytes); `paths` names the stale files of `kind`, `residuals` every
    (kind, path) pair.
    """

    def __init__(self, kind: str, paths: list[Path], residuals: list[tuple[str, Path]] | None = None) -> None:
        super().__init__(f"{kind}: " + ", ".join(str(p) for p in paths))
        self.kind = kind
        self.paths = list(paths)
        self.residuals = list(residuals) if residuals is not None else [(kind, p) for p in paths]


def _skipped(name: str) -> bool:
    return name.startswith(BACKUP_PREFIX) or _STALE_MARK in name


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _scan(bin_dst: Path) -> dict[str, dict[str, Any]]:
    """Every entry under `bin_dst` as {posix-relative name: {kind, ...}}; files carry `_id` (st_dev, st_ino) and `mode`.

    Symlinks are recorded, never followed; backup dirs, `.stale-` residue and restore tmp files are skipped.
    """
    out: dict[str, dict[str, Any]] = {}

    def walk(directory: Path, prefix: str) -> None:
        for entry in sorted(os.scandir(directory), key=lambda e: e.name):
            if _skipped(entry.name) or entry.name.startswith(_TMP_PREFIX):
                continue
            rel = prefix + entry.name
            st = os.lstat(entry.path)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = {"kind": "symlink", "target": os.readlink(entry.path)}
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = {"kind": "dir"}
                walk(Path(entry.path), rel + "/")
            elif stat.S_ISREG(st.st_mode):
                ident = (st.st_dev, st.st_ino) if st.st_ino else (st.st_dev, -len(out) - 1)
                out[rel] = {"kind": "file", "_id": ident, "mode": stat.S_IMODE(st.st_mode)}

    walk(bin_dst, "")
    return out


def _partition(scan: dict[str, dict[str, Any]]) -> list[list[str]]:
    by_id: dict[tuple[int, int], list[str]] = {}
    for name, info in scan.items():
        if info["kind"] == "file":
            by_id.setdefault(info["_id"], []).append(name)
    return sorted(sorted(names) for names in by_id.values())


def _fingerprint_of(names: dict[str, dict[str, Any]], groups: list[list[str]]) -> dict[str, Any]:
    return {"names": names, "groups": sorted(g for g in groups if len(g) > 1)}


def fingerprint(bin_dst: Path) -> dict[str, Any]:
    """Names, per-name sha256 (or symlink target), and the hardlink partition of `bin_dst`.

    Backup dirs and `.stale-` residue are excluded; singleton groups are omitted.
    """
    bin_dst = Path(bin_dst)
    scan = _scan(bin_dst)
    names: dict[str, dict[str, Any]] = {}
    for name, info in scan.items():
        if info["kind"] == "file":
            names[name] = {"kind": "file", "sha256": _sha256(bin_dst / name)}
        else:
            names[name] = {k: v for k, v in info.items() if not k.startswith("_")}
    return _fingerprint_of(names, _partition(scan))


def _group_key(fp: dict[str, Any]) -> dict[str, tuple[str, ...]]:
    key = {name: (name,) for name in fp["names"]}
    for group in fp["groups"]:
        for name in group:
            key[name] = tuple(group)
    return key


def footprint(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Diff two fingerprints into {written, relinked, removed, counts}.

    `written`: names new or whose bytes/kind changed. `relinked`: names present in
    both whose hardlink group changed (a name may be in both lists).
    `removed`: names absent after.
    """
    bn, an = before["names"], after["names"]
    bk, ak = _group_key(before), _group_key(after)
    written = sorted(n for n in an if n not in bn or bn[n] != an[n])
    removed = sorted(n for n in bn if n not in an)
    relinked = sorted(n for n in an if n in bn and bk[n] != ak[n])
    return {
        "written": written,
        "relinked": relinked,
        "removed": removed,
        "counts": {"written": len(written), "relinked": len(relinked), "removed": len(removed)},
    }


def _write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _cross_bin_records(
    cross_bin: Iterable[Any], entries: dict[str, dict[str, Any]], sha_by_gid: dict[int, str]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for group in cross_bin:
        head = entries.get(group.in_bin[0]) if group.in_bin else None
        if head is None or head["kind"] != "file":
            raise ManifestError(f"cross-bin group {list(group.identity)} has no in-bin file member")
        member_sha: dict[str, str] = {}
        for member in group.outside:
            digest = _sha256(Path(member))
            if digest != sha_by_gid[head["group"]]:
                raise ManifestError(f"cross-bin member {member} does not share bytes with its group")
            member_sha[str(member)] = digest
        records.append({
            "group": head["group"],
            "identity": [int(group.identity[0]), int(group.identity[1])],
            "members": [str(m) for m in group.outside],
            "member_sha256": member_sha,
        })
    return records


def snapshot(bin_dst: Path, cross_bin: Iterable[Any] = ()) -> Path:
    """Back up every entry under `bin_dst`; return the path of the written `manifest.json`.

    `cross_bin` (CrossBinGroup items) names hardlink-group members living in other bin
    directories; they are recorded (paths, identity, sha256) so `restore` relinks them to
    the restored group head. Their bytes are not copied: the in-bin head's blob serves.
    The manifest is written last (tmp + replace), so a snapshot that dies midway
    leaves no manifest for `--undo` to trust.
    """
    bin_dst = Path(bin_dst)
    now = datetime.now(timezone.utc)
    backup = bin_dst / f"{BACKUP_PREFIX}{now.strftime('%Y%m%dT%H%M%S%fZ')}-{os.getpid()}"
    backup.mkdir(exist_ok=False)
    blobs = backup / "blobs"
    try:
        blobs.mkdir()
        scan = _scan(bin_dst)
        entries: dict[str, dict[str, Any]] = {}
        groups: dict[str, str] = {}
        gid_by_ident: dict[tuple[int, int], int] = {}
        sha_by_gid: dict[int, str] = {}
        for name, info in scan.items():
            if info["kind"] != "file":
                entries[name] = {k: v for k, v in info.items() if not k.startswith("_")}
                continue
            ident = info["_id"]
            if ident not in gid_by_ident:
                gid = len(gid_by_ident)
                gid_by_ident[ident] = gid
                rel = f"blobs/{gid}.bin"
                shutil.copyfile(bin_dst / name, backup / rel)
                groups[str(gid)] = rel
                sha_by_gid[gid] = _sha256(backup / rel)
            gid = gid_by_ident[ident]
            entries[name] = {"kind": "file", "group": gid, "sha256": sha_by_gid[gid], "mode": info["mode"]}
        fp_names = {
            n: ({"kind": "file", "sha256": e["sha256"]} if e["kind"] == "file" else dict(e))
            for n, e in entries.items()
        }
        manifest = {
            "schema": SCHEMA,
            "bin_dst": str(bin_dst),
            "created": now.isoformat(),
            "status": "pre-apply",
            "entries": entries,
            "groups": groups,
            "fingerprint": _fingerprint_of(fp_names, _partition(scan)),
            "cross_bin": _cross_bin_records(cross_bin, entries, sha_by_gid),
            "displacements": [],
        }
        path = backup / MANIFEST_NAME
        _write_json_atomic(path, manifest)
    except BaseException:
        shutil.rmtree(backup, ignore_errors=True)
        raise
    return path


def mark(manifest: Path, status: str, footprint_data: dict[str, Any] | None = None) -> None:
    """Record `status` (and the post-apply footprint) in the manifest."""
    path = Path(manifest)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["status"] = status
    if footprint_data is not None:
        data["footprint"] = footprint_data
    _write_json_atomic(path, data)


def _from_record(bin_dst: Path, text: str) -> Path:
    path = Path(text)
    return path if path.is_absolute() else bin_dst / path


def _id_list(path: Path) -> list[int] | None:
    ident = _xb.file_identity(path)
    return None if ident is None else [int(ident[0]), int(ident[1])]


def record_displacement(manifest_path: Path, stale: Path, name: Path) -> None:
    """Append an apply-owned displacement {stale, name, file_id, sha256} to the manifest.

    `stale` is the renamed-aside file, `name` the canonical path it was displaced from;
    both are stored relative to `bin_dst` when inside it. Undo and prune act only on
    recorded entries.
    """
    manifest_path = Path(manifest_path)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    bin_dst = Path(data["bin_dst"])
    stale = Path(stale)
    data.setdefault("displacements", []).append({
        "stale": _displaced_name(stale, bin_dst),
        "name": _displaced_name(Path(name), bin_dst),
        "file_id": _id_list(stale),
        "sha256": _sha256(stale),
    })
    _write_json_atomic(manifest_path, data)


def drop_displacement(manifest_path: Path, stale: Path) -> None:
    """Remove the displacement recorded for `stale` (the apply unlinked it at once)."""
    manifest_path = Path(manifest_path)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    bin_dst = Path(data["bin_dst"])
    key = _displaced_name(Path(stale), bin_dst)
    kept = [d for d in data.get("displacements") or [] if d["stale"] != key]
    if len(kept) != len(data.get("displacements") or []):
        data["displacements"] = kept
        _write_json_atomic(manifest_path, data)


def _matches_record(path: Path, record: dict[str, Any]) -> bool:
    """True when `path` is a regular file still holding the recorded file id and bytes."""
    try:
        if path.is_symlink() or not path.is_file():
            return False
        if record.get("file_id") is not None and _id_list(path) != record["file_id"]:
            return False
        return _sha256(path) == record["sha256"]
    except OSError:
        return False


def prune(bin_dst: Path, keep: int, current: Path) -> list[Path]:
    """Remove the oldest `applied` backup dirs under `bin_dst` beyond the newest `keep`.

    `current` is never removed; a dir whose manifest is missing, unreadable or not `applied`
    (a failed or half-rolled-back apply) is kept for `--undo`. Returns the removed dirs.
    """
    applied: list[Path] = []
    for backup in sorted(Path(bin_dst).glob(BACKUP_PREFIX + "*")):
        try:
            status = json.loads((backup / MANIFEST_NAME).read_text(encoding="utf-8")).get("status")
        except (OSError, ValueError):
            continue
        if status == "applied" and backup != Path(current):
            applied.append(backup)
    removed = applied[: max(0, len(applied) - max(0, keep - 1))]
    for backup in removed:
        try:
            recorded = json.loads((backup / MANIFEST_NAME).read_text(encoding="utf-8")).get("displacements") or []
            root = Path(bin_dst)
            for record in recorded:
                stale = _from_record(root, record["stale"])
                if _STALE_MARK in stale.name and _matches_record(stale, record):
                    try:
                        stale.unlink()
                    except OSError:
                        pass
        except (OSError, ValueError, KeyError):
            pass
        shutil.rmtree(backup, ignore_errors=True)
    return removed


def mirror(bin_dst: Path, dest: Path) -> Path:
    """Copy `bin_dst`'s entries into `dest` keeping hardlink grouping; write nothing to `bin_dst`."""
    bin_dst, dest = Path(bin_dst), Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    first: dict[tuple[int, int], Path] = {}
    for name, info in _scan(bin_dst).items():
        target = dest / name
        if info["kind"] == "symlink":
            os.symlink(info["target"], target)
        elif info["kind"] == "dir":
            target.mkdir(exist_ok=True)
        elif info["_id"] in first:
            os.link(first[info["_id"]], target)
        else:
            shutil.copy2(bin_dst / name, target)
            first[info["_id"]] = target
    return dest


def _aside(path: Path) -> Path:
    """Rename a busy `path` to a `.stale-<pid>-<ts>` sibling so its name is free."""
    stamp = int(time.time())
    while True:
        displaced = path.with_name(f"{path.name}{_STALE_MARK}{os.getpid()}-{stamp}")
        if not os.path.lexists(displaced):
            break
        stamp += 1
    os.replace(path, displaced)
    return displaced


class _Displaced(list):
    """Paths renamed aside by this restore; `append` records the file id the path holds at displacement time."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.ids: dict[Path, list[int] | None] = {}

    def append(self, path: Path) -> None:  # type: ignore[override]
        self.ids[path] = _id_list(path)
        super().append(path)


_RESIDUAL_BUSY = "residual-busy"
_RESIDUAL_MISMATCH = "residual-identity-mismatch"

# Seam: called between the identity verification and the delete of an owned stale path.
_between_verify_and_delete: Any = None


def _delete_owned(path: Path, expected: list[int] | None) -> str | None:
    """Delete `path` only while it still holds the recorded file id `expected`.

    Returns None when removed (or already gone), `residual-identity-mismatch` when the object at
    `path` is not the recorded one (left untouched), `residual-busy` when it cannot be removed.
    A file is opened first and its identity read from the held fd; immediately before the unlink the
    path is re-read and must still name that fd's object, else the swap is a named residual.
    A record with no file id (legacy manifest) is deleted unverified.
    """
    if not os.path.lexists(path):
        return None
    held: list[int] | None = expected
    fd = None
    try:
        is_dir = path.is_dir() and not path.is_symlink()
        if not is_dir and os.name != "nt":
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            except OSError:
                fd = None
            if fd is not None:
                st = os.fstat(fd)
                held = [int(st.st_dev), int(st.st_ino)] if st.st_ino else expected
        if expected is not None and (held != expected or _id_list(path) != expected):
            return _RESIDUAL_MISMATCH
        if _between_verify_and_delete is not None:
            _between_verify_and_delete(path)
        if expected is not None and _id_list(path) != held:
            return _RESIDUAL_MISMATCH
        try:
            if is_dir:
                shutil.rmtree(path)
            else:
                path.unlink()
        except FileNotFoundError:
            return None
        except OSError:
            return _RESIDUAL_BUSY
        return None
    except OSError:
        return _RESIDUAL_BUSY
    finally:
        if fd is not None:
            os.close(fd)


def _displaced_ids(displaced: "_Displaced", bin_dst: Path) -> dict[str, list[int] | None]:
    return {_displaced_name(p, bin_dst): displaced.ids.get(p) for p in displaced}


def _remove(path: Path, displaced: list[Path]) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    except PermissionError:
        displaced.append(_aside(path))


def _place(tmp: Path, dest: Path, displaced: list[Path]) -> None:
    """`os.replace(tmp, dest)`, renaming a mapped `dest` aside when the replace is refused."""
    try:
        os.replace(tmp, dest)
        return
    except PermissionError:
        if not os.path.lexists(dest):
            raise
    aside = _aside(dest)
    try:
        os.replace(tmp, dest)
    except BaseException:
        os.replace(aside, dest)
        raise
    displaced.append(aside)


def _displaced_name(path: Path, bin_dst: Path) -> str:
    """`path` relative to `bin_dst` in posix form; an absolute path for a displaced cross-bin member."""
    try:
        return path.relative_to(bin_dst).as_posix()
    except ValueError:
        return str(path)


def _verify_blobs(manifest: dict[str, Any], backup: Path) -> None:
    sha_by_group: dict[str, str] = {}
    for name, entry in manifest["entries"].items():
        if entry["kind"] == "file":
            sha_by_group[str(entry["group"])] = entry["sha256"]
    for gid, rel in manifest["groups"].items():
        blob = backup / rel
        if not blob.is_file():
            raise ManifestError(f"backup blob missing: {blob}")
        if _sha256(blob) != sha_by_group.get(gid):
            raise ManifestError(f"backup blob sha256 mismatch: {blob}")


def _surviving_member(manifest: dict[str, Any], gid: int) -> Path | None:
    """An outside member of group `gid` that is still a regular file holding its recorded bytes, so
    restore links the group head to it and the member keeps its original file identity."""
    for record in manifest.get("cross_bin") or []:
        if record["group"] != gid:
            continue
        for member in record["members"]:
            path = Path(member)
            if path.is_symlink() or not path.is_file():
                continue
            if _sha256(path) == record["member_sha256"][member]:
                return path
    return None


def restore(manifest_path: Path) -> int:
    """Restore the bin recorded in `manifest_path`; return the number of names restored.

    Verifies every blob first (raising `ManifestError` with the bin untouched), then
    removes names that did not exist, rewrites each hardlink group through a tmp
    sibling and `os.replace`, relinks the other names, re-makes symlinks, verifies the
    fingerprint and removes the backup dir. Busy images are renamed aside.
    """
    manifest_path = Path(manifest_path)
    backup = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema") not in _READABLE_SCHEMAS:
        raise ManifestError(f"unsupported manifest schema: {manifest.get('schema')!r}")
    bin_dst = Path(manifest["bin_dst"])
    _verify_blobs(manifest, backup)
    for record in manifest.get("cross_bin") or []:
        for member in record["members"]:
            if not Path(member).parent.is_dir():
                raise ManifestError(f"cross-bin member {member} has no parent directory; bin untouched")
    entries: dict[str, dict[str, Any]] = manifest["entries"]
    if manifest.get("status") == "residual" and manifest.get("cleanup_only") and manifest.get("displaced"):
        return _finish_cleanup(manifest_path, manifest, bin_dst, entries)
    displaced = _Displaced()
    owned_ids: dict[str, Any] = manifest.get("displaced_ids") or {}
    for owned in manifest.get("displaced") or []:
        owned_path = _from_record(bin_dst, owned)
        if _STALE_MARK in owned_path.name and os.path.lexists(owned_path):
            displaced.append(owned_path)
            displaced.ids[owned_path] = owned_ids.get(owned)
    busy: list[Path] = []
    mismatched: list[Path] = []
    moved_back: dict[str, dict[str, Any]] = {}
    handled: set[str] = set()
    for record in manifest.get("displacements") or []:
        stale = _from_record(bin_dst, record["stale"])
        name = record["name"]
        entry = entries.get(name)
        if entry is None or entry["kind"] != "file":
            continue
        if not _matches_record(stale, record):
            mismatched.append(stale)
            handled.add(record["stale"])
        elif name in moved_back or record["sha256"] != entry["sha256"]:
            continue
        else:
            moved_back[name] = record

    for name in sorted(_scan(bin_dst)):
        if name not in entries and os.path.lexists(bin_dst / name):
            _remove(bin_dst / name, displaced)

    members: dict[int, list[str]] = {}
    for name, entry in sorted(entries.items()):
        if entry["kind"] == "file":
            members.setdefault(entry["group"], []).append(name)
        elif entry["kind"] == "dir":
            path = bin_dst / name
            if os.path.lexists(path) and (path.is_symlink() or not path.is_dir()):
                _remove(path, displaced)
            path.mkdir(exist_ok=True)
        else:
            path = bin_dst / name
            if os.path.lexists(path):
                _remove(path, displaced)
            os.symlink(entry["target"], path)

    for gid, names in sorted(members.items()):
        back = next((n for n in names if n in moved_back), None)
        if back is not None:
            for name in names:
                if name != back:
                    moved_back.pop(name, None)
            target = bin_dst / back
            stale = _from_record(bin_dst, moved_back[back]["stale"])
            if os.path.lexists(target):
                _remove(target, displaced)
            try:
                os.replace(stale, target)
            except OSError:
                busy.append(stale)
                del moved_back[back]
                back = None
            else:
                handled.add(moved_back[back]["stale"])
        if back is not None:
            for name in names:
                if name == back:
                    continue
                path = bin_dst / name
                if os.path.lexists(path):
                    _remove(path, displaced)
                os.link(bin_dst / back, path)
            continue
        for name in names:
            moved_back.pop(name, None)
        head = bin_dst / names[0]
        if head.is_dir() and not head.is_symlink():
            _remove(head, displaced)
        tmp = bin_dst / f"{_TMP_PREFIX}{os.getpid()}-{gid}"
        survivor = _surviving_member(manifest, gid)
        if os.path.lexists(tmp):
            tmp.unlink()
        if survivor is not None:
            os.link(survivor, tmp)
        else:
            shutil.copyfile(backup / manifest["groups"][str(gid)], tmp)
        os.chmod(tmp, entries[names[0]]["mode"])
        _place(tmp, head, displaced)
        for name in names[1:]:
            path = bin_dst / name
            if os.path.lexists(path):
                _remove(path, displaced)
            os.link(head, path)

    cross_bin: list[dict[str, Any]] = manifest.get("cross_bin") or []
    for record in cross_bin:
        head = bin_dst / members[record["group"]][0]
        for index, member in enumerate(record["members"]):
            dest = Path(member)
            head_identity = _xb.file_identity(head)
            if head_identity is not None and _xb.file_identity(dest) == head_identity:
                continue
            tmp = dest.with_name(f"{_TMP_PREFIX}{os.getpid()}-x{record['group']}-{index}")
            if os.path.lexists(tmp):
                tmp.unlink()
            os.link(head, tmp)
            _place(tmp, dest, displaced)

    if fingerprint(bin_dst) != manifest["fingerprint"]:
        raise ManifestError(f"restore of {bin_dst} did not converge to the recorded fingerprint")
    _verify_cross_bin(manifest, bin_dst, members)
    for name, record in moved_back.items():
        recorded_id = record.get("file_id")
        if recorded_id is not None and _id_list(bin_dst / name) != recorded_id:
            raise ManifestError(f"{name} was moved back but its file id differs from the recorded one")
    for record in manifest.get("displacements") or []:
        stale = _from_record(bin_dst, record["stale"])
        if record["stale"] in handled or stale in busy:
            continue
        if not os.path.lexists(stale):
            handled.add(record["stale"])
        elif not _matches_record(stale, record):
            mismatched.append(stale)
            handled.add(record["stale"])
        else:
            outcome = _delete_owned(stale, record.get("file_id"))
            if outcome is None:
                handled.add(record["stale"])
            elif outcome == _RESIDUAL_MISMATCH:
                mismatched.append(stale)
                handled.add(record["stale"])
            else:
                busy.append(stale)
    if handled:
        manifest["displacements"] = [d for d in manifest.get("displacements") or [] if d["stale"] not in handled]
    if displaced:
        manifest["displaced"] = [_displaced_name(p, bin_dst) for p in displaced]
        manifest["displaced_ids"] = _displaced_ids(displaced, bin_dst)
    if displaced or handled:
        _write_json_atomic(manifest_path, manifest)
    survivors: list[Path] = []
    survivor_kind: dict[Path, str] = {}
    for path in displaced:
        outcome = _delete_owned(path, displaced.ids.get(path))
        if outcome is not None:
            survivors.append(path)
            survivor_kind[path] = outcome
            print(f"[door-install] could not sweep displaced {path} ({outcome}); left for a later sweep",
                  file=sys.stderr)
    id_mismatched = [p for p in survivors if survivor_kind[p] == _RESIDUAL_MISMATCH]
    if busy or mismatched or survivors:
        manifest["status"] = "residual"
        manifest["displaced"] = [_displaced_name(p, bin_dst) for p in survivors]
        manifest["displaced_ids"] = _displaced_ids(displaced, bin_dst)
        manifest["displaced_ids"] = {k: v for k, v in manifest["displaced_ids"].items() if k in manifest["displaced"]}
        manifest["cleanup_only"] = not (busy or mismatched)
        manifest["restored_ids"] = {
            name: _id_list(bin_dst / name) for name in entries if entries[name]["kind"] == "file"
        }
        _write_json_atomic(manifest_path, manifest)
        raise RestoreResidual(
            _RESIDUAL_BUSY if busy or not (mismatched or id_mismatched) else _RESIDUAL_MISMATCH,
            busy or mismatched + id_mismatched or survivors,
            [(_RESIDUAL_BUSY, p) for p in busy]
            + [(_RESIDUAL_MISMATCH, p) for p in mismatched]
            + [(survivor_kind[p], p) for p in survivors],
        )
    shutil.rmtree(backup)
    return len(entries)


def _verify_cross_bin(manifest: dict[str, Any], bin_dst: Path, members: dict[int, list[str]]) -> None:
    for record in manifest.get("cross_bin") or []:
        head_identity = _xb.file_identity(bin_dst / members[record["group"]][0])
        for member in record["members"]:
            if _sha256(Path(member)) != record["member_sha256"][member]:
                raise ManifestError(f"cross-bin member {member} did not restore to its recorded bytes")
            if head_identity is None or _xb.file_identity(member) != head_identity:
                raise ManifestError(f"cross-bin member {member} is not relinked to its group head")


def _finish_cleanup(manifest_path: Path, manifest: dict[str, Any], bin_dst: Path, entries: dict[str, dict[str, Any]]) -> int:
    """invariant: the owned stale paths are removed only after names, bytes, file ids and cross-bin links verify."""
    if fingerprint(bin_dst) != manifest["fingerprint"]:
        raise ManifestError(f"restored {bin_dst} no longer matches the recorded fingerprint; residual kept")
    members: dict[int, list[str]] = {}
    for name, entry in sorted(entries.items()):
        if entry["kind"] == "file":
            members.setdefault(entry["group"], []).append(name)
    _verify_cross_bin(manifest, bin_dst, members)
    for name, recorded_id in (manifest.get("restored_ids") or {}).items():
        if recorded_id is not None and _id_list(bin_dst / name) != recorded_id:
            raise ManifestError(f"{name} file id differs from the verified restore; residual kept")
    remaining: list[Path] = []
    remaining_kind: dict[Path, str] = {}
    owned_ids: dict[str, Any] = manifest.get("displaced_ids") or {}
    for owned in manifest["displaced"]:
        path = _from_record(bin_dst, owned)
        if _STALE_MARK not in path.name or not os.path.lexists(path):
            continue
        outcome = _delete_owned(path, owned_ids.get(owned))
        if outcome is not None:
            remaining.append(path)
            remaining_kind[path] = outcome
    if remaining:
        manifest["displaced"] = [_displaced_name(p, bin_dst) for p in remaining]
        manifest["displaced_ids"] = {k: v for k, v in owned_ids.items() if k in manifest["displaced"]}
        _write_json_atomic(manifest_path, manifest)
        kinds = set(remaining_kind.values())
        raise RestoreResidual(
            _RESIDUAL_BUSY if _RESIDUAL_BUSY in kinds else _RESIDUAL_MISMATCH,
            remaining,
            [(remaining_kind[p], p) for p in remaining],
        )
    shutil.rmtree(manifest_path.parent)
    return len(entries)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bin", nargs="?", help="print the fingerprint JSON of this bin directory")
    parser.add_argument("--mirror", nargs=2, metavar=("SRC", "DST"), help="copy SRC's entries into DST keeping hardlink grouping")
    args = parser.parse_args(argv)
    if args.mirror:
        mirror(Path(args.mirror[0]), Path(args.mirror[1]))
        return 0
    if not args.bin:
        parser.error("a bin directory or --mirror SRC DST is required")
    print(json.dumps(fingerprint(Path(args.bin)), indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
