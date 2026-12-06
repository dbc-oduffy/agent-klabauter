"""Deliver a row's typed artifact outputs: validate the cited PM authority, copy, record path and sha256.

One entry point, `deliver`; no spawn, one file read per cited sizing. Refusals are
ArtifactDeliveryError with a stable `code`. The record lands in `<run_dir>/artifact-delivery.json`.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Callable, Optional

import yaml

from coordinator_core.ops.dispatch_emit import artifact_outputs as ao
from coordinator_core.ops.dispatch_emit import scratch_outputs as scratch_outputs_mod

RECORD_NAME = "artifact-delivery.json"

CODES = (
    "authority-missing",
    "authority-sizing-absent",
    "authority-row-absent",
    "authority-quote-not-in-row",
    "destination-mismatch",
    "destination-unresolvable",
    "settings-key-missing",
    "produce-missing",
    "destination-exists-differs",
)


class ArtifactDeliveryError(ValueError):
    """A delivery was refused; `code` is a member of CODES and leads the message."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _register_rows(repo_root: Path, sizing_rel: str, cache: dict) -> list:
    if sizing_rel not in cache:
        path = Path(repo_root) / sizing_rel
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as exc:
            raise ArtifactDeliveryError("authority-sizing-absent", f"{sizing_rel}: {exc}") from exc
        register = doc.get("requirement_register") if isinstance(doc, dict) else None
        rows = register.get("rows") if isinstance(register, dict) else None
        cache[sizing_rel] = rows if isinstance(rows, list) else []
    return cache[sizing_rel]


def _check_authority(entry: ao.ArtifactOutput, repo_root: Path, cache: dict) -> None:
    auth = entry.authority
    if auth is None or not (auth.sizing and auth.row and auth.quote and auth.destination):
        raise ArtifactDeliveryError("authority-missing", f"{entry.root}:{entry.rel} cites no complete PM authority")
    rows = _register_rows(repo_root, auth.sizing, cache)
    match = next((r for r in rows if isinstance(r, dict) and r.get("id") == auth.row), None)
    if match is None:
        raise ArtifactDeliveryError("authority-row-absent", f"{auth.sizing} has no register row {auth.row!r}")
    if auth.quote not in str(match.get("source_text") or ""):
        raise ArtifactDeliveryError("authority-quote-not-in-row", f"quote is not a substring of {auth.sizing} {auth.row}")


def _resolve(entry: ao.ArtifactOutput, get: Optional[Callable[[str], Optional[str]]], row_id: str = "?") -> tuple:
    try:
        return ao.resolve_destination(entry, get), ao.resolve_authorised_destination(entry, get, row_id)
    except ao.ArtifactOutputError as exc:
        text = str(exc)
        code = "settings-key-missing" if text.startswith("settings-key-missing") else "destination-unresolvable"
        raise ArtifactDeliveryError(code, f"row {row_id}: {text}") from exc


def _copy_atomic(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            for block in iter(lambda: inp.read(1 << 20), b""):
                out.write(block)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _plan(row, run_dir, repo_root, get, produce_dir) -> tuple:
    """Validate every entry and return `(plan, run_dir)`; copies nothing."""
    entries = tuple(getattr(row, "artifact_outputs", ()) or ())
    if not entries:
        return [], Path(run_dir)
    run_dir, repo_root = Path(run_dir), Path(repo_root)
    produce_dir = Path(produce_dir) if produce_dir is not None else run_dir
    cache: dict = {}
    plan = []
    for entry in entries:
        try:
            _check_authority(entry, repo_root, cache)
        except ArtifactDeliveryError as exc:
            if f"row {row.id}:" in str(exc):
                raise
            raise ArtifactDeliveryError(exc.code, f"row {row.id}: {str(exc)[len(exc.code) + 2:]}") from exc
        dest, authorised = _resolve(entry, get, row.id)
        if dest != authorised:
            raise ArtifactDeliveryError("destination-mismatch", f"row {row.id}: {entry.root}:{entry.rel} resolves to {dest}, authorised {authorised}")
        src = scratch_outputs_mod.resolve(entry.produce, run_dir=produce_dir)
        if not src.is_file():
            raise ArtifactDeliveryError("produce-missing", f"row {row.id}: {entry.produce.root}:{entry.produce.rel} was not produced")
        digest = _sha256(src)
        if dest.exists() and _sha256(dest) != digest:
            raise ArtifactDeliveryError("destination-exists-differs", f"row {row.id}: {dest} exists with different content")
        plan.append((entry, src, dest, digest))
    return plan, run_dir


def validate(
    row, run_dir, repo_root, get: Optional[Callable[[str], Optional[str]]] = None, produce_dir=None,
) -> None:
    """Run every `deliver` refusal check for `row` and write nothing."""
    _plan(row, run_dir, repo_root, get, produce_dir)


def deliver(
    row, run_dir, repo_root, get: Optional[Callable[[str], Optional[str]]] = None, produce_dir=None,
) -> list:
    """Deliver every `row.artifact_outputs` entry; return the records written to `<run_dir>/artifact-delivery.json`.

    `run_dir` is the landing's record dir; the produced files are read from `produce_dir` (the row's
    sidecar dir, where its brief tells the executor to write), defaulting to `run_dir`. Delivery is
    idempotent: a retry with unchanged content re-records it. Every refusal names the row.

    Each record is {row, produce, destination, sha256, bytes}. Every entry is validated before any
    file is copied, so a refusal leaves no partial delivery. An existing destination with the same
    sha256 is recorded unchanged; one with a different sha256 raises `destination-exists-differs`.
    """
    plan, run_dir = _plan(row, run_dir, repo_root, get, produce_dir)
    if not plan:
        return []
    records = []
    for entry, src, dest, digest in plan:
        if not dest.exists():
            _copy_atomic(src, dest)
        records.append(
            {
                "row": row.id,
                "produce": f"{entry.produce.root}:{entry.produce.rel}",
                "destination": str(dest),
                "sha256": digest,
                "bytes": dest.stat().st_size,
            }
        )
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / RECORD_NAME).write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    return records
