"""Deliver a row's typed artifact outputs: validate the cited PM authority, copy, record path and sha256.

One entry point, `deliver`; no spawn, one file read per cited sizing. Refusals are
ArtifactDeliveryError with a stable `code`. The record lands in `<run_dir>/artifact-delivery.json`.
"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, NamedTuple, Optional

import yaml

from coordinator_core import run_scratch
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.locked_write import LockTimeout, held_lock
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
    "preimage-mismatch",
    "reviewed-sha256-mismatch",
    "delivery-busy",
)


class ArtifactDeliveryError(ValueError):
    """A delivery was refused; `code` is a member of CODES and leads the message."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


class _Delivery(NamedTuple):
    entry: ao.ArtifactOutput
    src: Path
    dest: Path
    digest: str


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
    except (ao.ArtifactOutputError, OSError, RuntimeError) as exc:
        text = str(exc)
        code = "settings-key-missing" if text.startswith("settings-key-missing") else "destination-unresolvable"
        raise ArtifactDeliveryError(code, f"row {row_id}: {text}") from exc


@contextmanager
def _stage_copy(item: _Delivery, row_id: str):
    _, src, dest, digest = item
    run_scratch.ensure_root_entry(dest.parent, "dispatch_emit.artifact_delivery")
    fd, name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    tmp = Path(name)
    try:
        copied = hashlib.sha256()
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            for block in iter(lambda: inp.read(1 << 20), b""):
                out.write(block)
                copied.update(block)
        if copied.hexdigest() != digest:
            raise ArtifactDeliveryError("reviewed-sha256-mismatch", f"row {row_id}: {src} changed during staging")
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def _needs_publication(item: _Delivery, row_id: str) -> bool:
    entry, _, dest, digest = item
    try:
        st = dest.stat()
    except FileNotFoundError:
        actual = None
    except OSError as exc:
        raise ArtifactDeliveryError("destination-unresolvable", f"row {row_id}: {dest}: {exc}") from exc
    else:
        if not stat.S_ISREG(st.st_mode):
            raise ArtifactDeliveryError("destination-unresolvable", f"row {row_id}: {dest} is not a regular file")
        actual = _sha256(dest)
    if actual == digest:
        return False
    if entry.preimage_sha256 is not None:
        if actual != entry.preimage_sha256:
            raise ArtifactDeliveryError(
                "preimage-mismatch", f"row {row_id}: {dest} expected {entry.preimage_sha256}, found {actual or 'missing'}",
            )
    elif actual is not None:
        raise ArtifactDeliveryError("destination-exists-differs", f"row {row_id}: {dest} exists with different content")
    return True


def _plan(row, run_dir, repo_root, get, produce_dir) -> list[_Delivery]:
    """Resolve the outputs and verify staged content and authority."""
    entries = tuple(getattr(row, "artifact_outputs", ()) or ())
    if not entries:
        return []
    run_dir, repo_root = Path(run_dir), Path(repo_root)
    produce_dir = Path(produce_dir) if produce_dir is not None else run_dir
    cache: dict = {}
    plan = []
    destinations: set[Path] = set()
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
        if dest in destinations or any(p in destinations or (p.exists() and not p.is_dir()) for p in dest.parents):
            raise ArtifactDeliveryError("destination-unresolvable", f"row {row.id}: conflicting destination {dest}")
        if any(dest in other.parents for other in destinations):
            raise ArtifactDeliveryError("destination-unresolvable", f"row {row.id}: destination {dest} would be a directory")
        if entry.root == "build" and any((p / ".git").exists() for p in dest.parents):
            raise ArtifactDeliveryError("destination-unresolvable", f"row {row.id}: build destination {dest} is in a Git checkout")
        destinations.add(dest)
        try:
            src = scratch_outputs_mod.resolve(entry.produce, run_dir=produce_dir)
        except (scratch_outputs_mod.ScratchOutputError, OSError, RuntimeError) as exc:
            raise ArtifactDeliveryError("produce-missing", f"row {row.id}: {exc}") from exc
        if not src.is_file():
            raise ArtifactDeliveryError("produce-missing", f"row {row.id}: {entry.produce.root}:{entry.produce.rel} was not produced")
        digest = _sha256(src)
        if entry.reviewed_sha256 is not None and digest != entry.reviewed_sha256:
            raise ArtifactDeliveryError("reviewed-sha256-mismatch", f"row {row.id}: {src} expected {entry.reviewed_sha256}, found {digest}")
        plan.append(_Delivery(entry, src, dest, digest))
    return plan


def validate(
    row, run_dir, repo_root, get: Optional[Callable[[str], Optional[str]]] = None, produce_dir=None,
) -> None:
    """Check authority, paths, and current digests without locking or staging writes."""
    for item in _plan(row, run_dir, repo_root, get, produce_dir):
        _needs_publication(item, row.id)


def deliver(
    row, run_dir, repo_root, get: Optional[Callable[[str], Optional[str]]] = None, produce_dir=None,
) -> list:
    """Deliver every `row.artifact_outputs` entry; return the records written to `<run_dir>/artifact-delivery.json`.

    `run_dir` is the landing's record dir; the produced files are read from `produce_dir` (the row's
    sidecar dir, where its brief tells the executor to write), defaulting to `run_dir`. Delivery is
    idempotent: a retry with unchanged content re-records it. Every refusal names the row.

    Each record is {row, produce, destination, sha256, bytes}. Every entry is checked before
    publication. Build replacements require the reviewed source and destination preimage digests.
    Publishing is atomic per file. A retry can finish a batch interrupted between replacements.
    """
    plan = _plan(row, run_dir, repo_root, get, produce_dir)
    if not plan:
        return []
    try:
        with ExitStack() as stack:
            # Canonical order keeps overlapping batches from acquiring locks in reverse order.
            for dest in sorted(item.dest for item in plan):
                stack.enter_context(held_lock(Path(os.path.normcase(dest)), timeout=0, holder_label="artifact delivery"))
            updates = [item for item in plan if _needs_publication(item, row.id)]
            staged = [(item, stack.enter_context(_stage_copy(item, row.id))) for item in updates]
            for item, tmp in staged:
                if _needs_publication(item, row.id):
                    os.replace(tmp, item.dest)
            records = []
            for entry, _, dest, digest in plan:
                if _sha256(dest) != digest:
                    raise ArtifactDeliveryError("reviewed-sha256-mismatch", f"row {row.id}: published content differs at {dest}")
                records.append({
                    "row": row.id,
                    "produce": f"{entry.produce.root}:{entry.produce.rel}",
                    "destination": str(dest),
                    "sha256": digest,
                    "bytes": dest.stat().st_size,
                })
            atomic_write_bytes(Path(run_dir) / RECORD_NAME, (json.dumps(records, indent=2) + "\n").encode(), sweep=False)
    except LockTimeout as exc:
        raise ArtifactDeliveryError("delivery-busy", f"row {row.id}: {exc}") from exc
    return records
