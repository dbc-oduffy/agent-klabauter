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

SCHEMA = 2
_READABLE_SCHEMAS = (1, 2)
BACKUP_PREFIX = ".door-install-backup-"
_STALE_MARK = ".stale-"
_TMP_PREFIX = ".door-restore-tmp-"
MANIFEST_NAME = "manifest.json"
KEEP_APPLIED_BACKUPS = 5


class ManifestError(RuntimeError):
    """A manifest or blob failed verification, or a restore did not converge."""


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
    displaced: list[Path] = []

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
    for record in cross_bin:
        head_identity = _xb.file_identity(bin_dst / members[record["group"]][0])
        for member in record["members"]:
            if _sha256(Path(member)) != record["member_sha256"][member]:
                raise ManifestError(f"cross-bin member {member} did not restore to its recorded bytes")
            if head_identity is None or _xb.file_identity(member) != head_identity:
                raise ManifestError(f"cross-bin member {member} is not relinked to its group head")
    if displaced:
        manifest["displaced"] = [_displaced_name(p, bin_dst) for p in displaced]
        _write_json_atomic(manifest_path, manifest)
    survivors: list[Path] = []
    for path in displaced:
        try:
            path.unlink() if not path.is_dir() else shutil.rmtree(path)
        except OSError:
            survivors.append(path)
            print(f"[door-install] could not sweep displaced {path} (still mapped); left for a later sweep",
                  file=sys.stderr)
    if survivors:
        manifest["status"] = "restored"
        manifest["displaced"] = [_displaced_name(p, bin_dst) for p in survivors]
        _write_json_atomic(manifest_path, manifest)
    else:
        shutil.rmtree(backup)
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
