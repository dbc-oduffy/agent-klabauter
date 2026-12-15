"""Frozen-snapshot record of ``dispatch.land_verified_remainder``: a ``{path: blob sha}`` set a reviewer
approved, stored under the run's record dir and landed by sha, never from the worktree.

Record: ``record_dir(root, run)/frozen-snapshots/<id>.json`` = ``{snapshot_id, run_id, blobs, frozen_at,
reattributed_from, id_scheme}``. ``id_scheme`` is ``sha256`` for an id computed here and ``external`` for an id
a caller supplied with its own blob map; an external id is stored as given and never recomputed.

Traps: ``diverged`` spawns nothing and compares in git's checkin form (CRLF worktree bytes differ from an LF
blob on every line). A 64-hex frozen sha hashes with sha256, a 40-hex one with sha1. A path whose checkin
form is refused counts as diverged. ``freeze`` from paths writes the blobs into the object store
(``hash-object -w``), so the record names objects that exist.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional, Sequence, Union

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

SNAPSHOT_DIRNAME = "frozen-snapshots"
SCHEME_COMPUTED = "sha256"
SCHEME_EXTERNAL = "external"
_LOG = logging.getLogger(__name__)
_BLOB_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _norm(path: str) -> str:
    return str(path).replace("\\", "/")


def _norm_blobs(blobs: Mapping[str, str]) -> dict[str, str]:
    return {_norm(p): str(sha) for p, sha in blobs.items()}


def snapshot_dir(root: Path, run_id: str) -> Path:
    return record_dir(Path(root), run_id) / SNAPSHOT_DIRNAME


def record_path(root: Path, run_id: str, snapshot_id: str) -> Path:
    if not isinstance(snapshot_id, str) or not safe_id(snapshot_id):
        raise ValueError(f"unsafe snapshot id: {snapshot_id!r}")
    return snapshot_dir(root, run_id) / f"{snapshot_id}.json"


def snapshot_id_of(blobs: Mapping[str, str]) -> str:
    """sha256 over the sorted ``path\\tblob\\n`` lines of ``blobs`` (paths ``/``-normalised)."""
    lines = sorted(f"{p}\t{sha}\n" for p, sha in _norm_blobs(blobs).items())
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


def _write_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def freeze(
    root: Path,
    run_id: str,
    paths_or_blobs: Union[Sequence[str], Mapping[str, str]],
    *,
    snapshot_id: Optional[str] = None,
) -> str:
    """The ``FreezeSnapshot`` contract: record the blob set and return its snapshot id.

    A path list is hashed from the worktree (one spawn, objects written). A ``{path: sha}`` map is recorded
    as given; with ``snapshot_id`` the record keeps that id (``id_scheme`` ``external``). An empty set is
    refused with ValueError, as is an external id already recorded with different blobs. Raises ``CommitRefused``
    when a path cannot be hashed."""
    root = Path(root)
    if isinstance(paths_or_blobs, Mapping):
        blobs = _norm_blobs(paths_or_blobs)
        bad = sorted(p for p, sha in blobs.items() if not _BLOB_SHA.fullmatch(sha))
        if bad:
            raise ValueError("not a git blob sha (40 or 64 lowercase hex): " + ", ".join(bad))
    else:
        from coordinator_core.git.commit import hash_worktree_blobs_via_spawn

        rels = sorted({_norm(p) for p in paths_or_blobs})
        blobs = hash_worktree_blobs_via_spawn(rels, cwd=root) if rels else {}
    if not blobs:
        raise ValueError("a frozen snapshot needs at least one path")
    external = snapshot_id is not None
    sid = snapshot_id if external else snapshot_id_of(blobs)
    record = {
        "snapshot_id": sid, "run_id": run_id, "blobs": dict(sorted(blobs.items())),
        "frozen_at": datetime.now(timezone.utc).isoformat(), "reattributed_from": [],
        "id_scheme": SCHEME_EXTERNAL if external else SCHEME_COMPUTED,
    }
    target = record_path(root, run_id, sid)
    if external and not _create_exclusive(target, record):
        existing = load(root, run_id, sid)
        if existing is not None and existing["blobs"] != record["blobs"]:
            raise ValueError(f"frozen snapshot {sid!r} already exists under run {run_id!r} with different blobs")
        if existing is None:
            _write_record(target, record)
    elif not external:
        _write_record(target, record)
    return sid


def _create_exclusive(path: Path, record: dict) -> bool:
    """Create ``path`` only if absent; False when it already exists. The record is written complete to a temp
    file and hard-linked into place, so a crash never leaves a truncated record at ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8", newline="\n")
    try:
        os.link(tmp, path)
    except FileExistsError:
        return False
    finally:
        tmp.unlink(missing_ok=True)
    return True


def load(root: Path, run_id: str, snapshot_id: str) -> Optional[dict]:
    """The ``LoadSnapshot`` contract: the record, or None when absent, unreadable or not a record."""
    try:
        data = json.loads(record_path(root, run_id, snapshot_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("blobs"), dict) or not data["blobs"]:
        return None
    return data


def diverged(root: Path, record: dict) -> list[str]:
    """The ``Diverged`` contract: sorted record paths whose worktree bytes (in checkin form) do not hash to the
    frozen blob, are missing, or have a refused checkin form. Spawns nothing."""
    from coordinator_core.ops.dispatch_emit import kept_work

    root = Path(root)
    out: list[str] = []
    for rel, want in sorted(record["blobs"].items()):
        try:
            data = (root / rel).read_bytes()
        except OSError:
            out.append(rel)
            continue
        form = kept_work.checkin_form(root, rel, data)
        algo = hashlib.sha256 if len(want) == 64 else hashlib.sha1
        if form is None or algo(b"blob %d\0" % len(form) + form).hexdigest() != want:
            out.append(rel)
    return out


def reattribute(root: Path, record: dict, to_run_id: str) -> dict:
    """Move ``record`` under ``to_run_id`` and return the rewritten record: ``run_id`` is the target and the old
    run is appended to ``reattributed_from``. A record already under the target is returned unchanged. The new
    record is written before the old file is removed, so a failure leaves the record under at least one run."""
    root = Path(root)
    old_run = record["run_id"]
    if old_run == to_run_id:
        return record
    sid = record["snapshot_id"]
    moved = {**record, "run_id": to_run_id, "reattributed_from": [*record.get("reattributed_from", []), old_run]}
    _write_record(record_path(root, to_run_id, sid), moved)
    try:
        record_path(root, old_run, sid).unlink()
    except OSError as exc:
        _LOG.warning("frozen snapshot %s now under runs %s and %s: old record not removed: %s", sid, old_run, to_run_id, exc)
    return moved
