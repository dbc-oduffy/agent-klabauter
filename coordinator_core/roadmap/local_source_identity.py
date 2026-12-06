"""Verify a local source identity: an absolute pinned root plus per-file SHA-256 digests, re-hashed at plan time."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath, PureWindowsPath

MAX_IDENTITY_BYTES = 64 * 1024 * 1024
MAX_IDENTITY_FILES = 64
_CHUNK = 1024 * 1024
_HEX64 = re.compile(r"^[0-9a-fA-F]{64}$")

KIND_OK = "ok"
KIND_MISMATCH = "source-identity-mismatch"
KIND_MISSING = "source-identity-missing-file"
KIND_MALFORMED = "source-identity-malformed"


def _result(ok: bool, kind: str, detail: str, files: list[dict] | None = None) -> dict:
    return {"ok": ok, "kind": kind, "detail": detail, "files": files or []}


def _malformed(detail: str) -> dict:
    return _result(False, KIND_MALFORMED, detail)


def _escapes(rel: str) -> bool:
    if not rel or "\x00" in rel:
        return True
    if PureWindowsPath(rel).is_absolute() or PurePosixPath(rel).is_absolute():
        return True
    if rel.startswith(("/", "\\")) or PureWindowsPath(rel).drive:
        return True
    parts = re.split(r"[\\/]", rel)
    return ".." in parts


class _OverCap(Exception):
    """A file grew past the remaining byte budget while being hashed."""


def _problem(rel: str, expected: str, error: str) -> dict:
    return {"path": rel, "expected": expected, "actual": None, "error": error}


def _os_problem(rel: str, expected: str, exc: OSError) -> dict:
    if isinstance(exc, FileNotFoundError):
        return _problem(rel, expected, "missing")
    return _problem(rel, expected, f"{type(exc).__name__}: {exc}")


def _hash_file(path: Path, budget: int) -> tuple[str, int]:
    """Return (hexdigest, bytes read); raise _OverCap once more than `budget` bytes are read."""
    digest = hashlib.sha256()
    read = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK)
            if not chunk:
                break
            read += len(chunk)
            if read > budget:
                raise _OverCap
            digest.update(chunk)
    return digest.hexdigest(), read


def verify_identity(identity: object) -> dict:
    """Re-hash every file named by `identity` under its absolute root; never raises.

    Returns {"ok", "kind", "detail", "files": [{"path", "expected", "actual"}]}; kind is
    "ok", "source-identity-mismatch", "source-identity-missing-file" or
    "source-identity-malformed". Digests compare case-insensitively and are reported lowercased.
    """
    try:
        return _verify(identity)
    except Exception as exc:  # noqa: BLE001 - contract: never raises
        return _malformed(f"identity could not be verified: {type(exc).__name__}: {exc}")


def _verify(identity: object) -> dict:
    if not isinstance(identity, dict):
        return _malformed("local_source_identity must be a mapping with root and files")
    root_raw = identity.get("root")
    if not isinstance(root_raw, str) or not root_raw:
        return _malformed("local_source_identity.root must be a non-empty string")
    root = Path(root_raw)
    if not root.is_absolute():
        return _malformed(f"local_source_identity.root is not an absolute path: {root_raw}")
    entries = identity.get("files")
    if not isinstance(entries, list) or not entries:
        return _malformed("local_source_identity.files must be a non-empty list")
    if len(entries) > MAX_IDENTITY_FILES:
        return _malformed(f"local_source_identity.files has {len(entries)} entries; the limit is {MAX_IDENTITY_FILES}")

    try:
        root_resolved = root.resolve()
    except OSError as exc:
        return _malformed(f"local_source_identity.root cannot be resolved: {root_raw} ({exc})")

    planned: list[tuple[str, str, Path]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return _malformed("each local_source_identity.files entry must be a mapping with path and sha256")
        rel = entry.get("path")
        digest = entry.get("sha256")
        if not isinstance(rel, str):
            return _malformed("each local_source_identity.files entry needs a string path")
        if _escapes(rel):
            return _malformed(f"file path escapes the root (absolute or ..): {rel}")
        if not isinstance(digest, str) or not _HEX64.match(digest):
            return _malformed(f"sha256 is not 64 hex characters for {rel}")
        target = root / rel
        try:
            resolved = target.resolve()
        except OSError as exc:
            return _malformed(f"file path cannot be resolved: {rel} ({exc})")
        if not resolved.is_relative_to(root_resolved):
            return _malformed(f"file path escapes the root (symlink): {rel}")
        planned.append((rel, digest.lower(), resolved))

    problems: list[dict] = []
    total = 0
    present: list[tuple[str, str, Path]] = []
    for rel, expected, resolved in planned:
        try:
            total += resolved.stat().st_size
        except OSError as exc:
            problems.append(_os_problem(rel, expected, exc))
            continue
        present.append((rel, expected, resolved))
    if total > MAX_IDENTITY_BYTES:
        return _malformed(f"named files total {total} bytes; the limit is MAX_IDENTITY_BYTES={MAX_IDENTITY_BYTES}")

    mismatches: list[dict] = []
    remaining = MAX_IDENTITY_BYTES
    for rel, expected, resolved in present:
        try:
            actual, read = _hash_file(resolved, remaining)
        except _OverCap:
            return _malformed(f"named files grew past MAX_IDENTITY_BYTES={MAX_IDENTITY_BYTES} while hashing: {rel}")
        except OSError as exc:
            problems.append(_os_problem(rel, expected, exc))
            continue
        remaining -= read
        if actual != expected:
            mismatches.append({"path": rel, "expected": expected, "actual": actual})

    if problems:
        detail = "; ".join(f"{p['path']}: {p['error']}" for p in problems)
        files = [{"path": p["path"], "expected": p["expected"], "actual": p["actual"]} for p in problems]
        return _result(False, KIND_MISSING, f"unreadable or missing under {root_raw}: {detail}", files)
    if mismatches:
        names = ", ".join(m["path"] for m in mismatches)
        return _result(False, KIND_MISMATCH, f"digest differs under {root_raw}: {names}", mismatches)
    return _result(True, KIND_OK, f"verified {len(planned)} files under {root_raw}")
