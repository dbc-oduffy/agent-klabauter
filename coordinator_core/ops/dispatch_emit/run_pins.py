"""A run's sizing, plan and handoff pinned as byte copies in its record dir, so a resume reads them from `state/warp/<run_id>/pinned/` after a branch switch drops the originals."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

PINNED_DIR = "pinned"
MANIFEST_FILE = "manifest.json"
KINDS = ("sizing", "plan", "handoff")


def _pinned_dir(root: Path, run_id: str) -> Path:
    return record_dir(root, run_id) / PINNED_DIR


def _safe_rel(rel: object) -> Optional[PurePosixPath]:
    if not (isinstance(rel, str) and rel.strip()):
        return None
    path = PurePosixPath(rel.replace("\\", "/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in path.parts[0]:
        return None
    return path


def _read_manifest(pdir: Path) -> dict:
    try:
        data = json.loads((pdir / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _pinned_path(pdir: Path, kind: str, rel: PurePosixPath) -> Path:
    return pdir / kind / rel.name


def pin(root: Path, run_id: str, rels: Mapping[str, Optional[str]]) -> dict:
    """Copy each `kind -> repo-relative path` (kinds `sizing`, `plan`, `handoff`) into the run's `pinned/` dir and record `{kind: {rel, sha256}}` in `pinned/manifest.json`; return the manifest entries now held, each with its pinned `path`. A `None`, unsafe, unknown-kind or missing source is skipped and any earlier pin of that kind is kept; a re-pin of identical bytes writes nothing. Raises only ValueError on an unsafe `run_id`."""
    pdir = _pinned_dir(root, run_id)
    manifest = _read_manifest(pdir)
    changed = False
    for kind, rel in rels.items():
        safe = _safe_rel(rel)
        if kind not in KINDS or safe is None:
            continue
        try:
            data = (Path(root) / safe).read_bytes()
        except OSError:
            continue
        digest = hashlib.sha256(data).hexdigest()
        target = _pinned_path(pdir, kind, safe)
        held = manifest.get(kind)
        same = (
            isinstance(held, dict)
            and held.get("rel") == safe.as_posix()
            and held.get("sha256") == digest
            and target.is_file()
        )
        if same:
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(target, data)
        except OSError:
            continue
        manifest[kind] = {"rel": safe.as_posix(), "sha256": digest}
        changed = True
    if changed:
        try:
            atomic_write_bytes(pdir / MANIFEST_FILE, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        except OSError:
            pass
    return _entries(pdir, manifest)


def _entries(pdir: Path, manifest: Mapping[str, Any]) -> dict:
    out: dict = {}
    for kind, held in manifest.items():
        safe = _safe_rel(held.get("rel")) if isinstance(held, dict) else None
        if kind in KINDS and safe is not None:
            out[kind] = {**held, "path": _pinned_path(pdir, kind, safe)}
    return out


def resolve(root: Path, run_id: str, rel: str) -> Optional[Path]:
    """The pinned copy of the repo-relative `rel` in the run's record, or None when nothing is pinned for it, the copy is gone, or its bytes no longer match the recorded sha256. Never raises."""
    try:
        safe = _safe_rel(rel)
        if safe is None:
            return None
        pdir = _pinned_dir(root, run_id)
        for entry in _entries(pdir, _read_manifest(pdir)).values():
            if entry.get("rel") != safe.as_posix():
                continue
            path = entry["path"]
            if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == entry.get("sha256"):
                return path
        return None
    except (OSError, ValueError):
        return None
