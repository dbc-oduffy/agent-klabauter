"""resolve -- spawn-free durable-resolution and receipt check for derived artifacts.

``derived_artifact_refusal(root, assembled)`` is the commit-admission leg: for every staged artifact
matching the repo's ``artifact_globs`` it reads the staged (else HEAD) manifest, checks each declared
input against the closed source list, durability and pin rules, and checks the sibling receipt against
the staged blobs and rebuild argv. It reads git objects in-process, never spawns and never rebuilds.
A plumbing failure allows loudly (DR-402); a config that names an unset settings key refuses.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.git_objects import read_object
from coordinator_core.git.git_state import head_blobs
from coordinator_core.provenance.contract import (
    DIGEST_MISMATCH, FLOATING_PIN, INPUT_MISSING, INPUT_NOT_DURABLE, MANIFEST_SUFFIX, NO_MANIFEST,
    NO_RECEIPT, NOT_REPRODUCED, RECEIPT_STALE, RECEIPT_SUFFIX,
    Config, ContractError, InputKind, InputRef, Manifest, Reason, SettingsResolver, Verdict,
    load_config, manifest_path_for, parse_manifest, receipt_path_for,
)

_LOG = logging.getLogger(__name__)

_HEX40 = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_EXACT_VERSION = re.compile(r"^\d+(\.\d+){1,3}$")
_PACKAGE_PIN = re.compile(r"(^|[=@ ])v?\d+(\.\d+)+([-+.\w]*)$|[0-9a-f]{40,}$")
_FLOATING_CHARS = re.compile(r"[\^~<>*|,!]")
_FLOATING_WORDS = frozenset({"latest", "head", "main", "master", "stable", "nightly", "dev"})


def normalize_digest(value: str) -> str:
    """Lower-case hex of a digest with any ``sha256:`` prefix removed."""
    v = value.strip().lower()
    return v[len("sha256:"):] if v.startswith("sha256:") else v


def sha256_digest(data: bytes) -> str:
    """The content digest every manifest and receipt uses: lower-case sha256 hex."""
    return hashlib.sha256(data).hexdigest()


def inputs_digest(manifest: Manifest) -> str:
    """Digest of the manifest's declared inputs (kind, subject, digest, pin), order-independent."""
    rows = sorted([i.kind.value, i.subject, normalize_digest(i.digest), i.pin] for i in manifest.inputs)
    return sha256_digest(json.dumps(rows, separators=(",", ":")).encode("utf-8"))


def rebuild_argv_digest(argv: "tuple[str, ...] | list[str]") -> str:
    """Digest of the rebuild argv."""
    return sha256_digest(json.dumps(list(argv), separators=(",", ":")).encode("utf-8"))


def pin_is_floating(kind: InputKind, pin: str) -> bool:
    """True when ``pin`` is not an immutable pin for ``kind`` (empty, range, wildcard, branch word)."""
    p = pin.strip().lower()
    if not p or p in _FLOATING_WORDS or _FLOATING_CHARS.search(p) or p.endswith((".x", ".*")):
        return True
    if kind is InputKind.REPO:
        return False
    if kind is InputKind.PINNED_REPO:
        return not _HEX40.match(p)
    if kind is InputKind.WEIGHTS:
        return not _HEX64.match(normalize_digest(p))
    if kind is InputKind.ENGINE:
        return not _EXACT_VERSION.match(p)
    return not _PACKAGE_PIN.search(p)


class TreeBlobs:
    """Staged-else-HEAD blob reader over git objects; spawns nothing."""

    def __init__(self, root: Path, assembled: Mapping[str, object]) -> None:
        self.root = root
        self.assembled = assembled
        self.common = resolve_git_common_dir(root)

    def state(self, rel: str) -> str:
        """``staged``, ``deleted`` (staged away), ``head`` or ``absent``."""
        if rel in self.assembled:
            return "staged" if isinstance(self.assembled[rel], tuple) else "deleted"
        return "head" if head_blobs(self.root, [rel]).get(rel) else "absent"

    def read(self, rel: str) -> Optional[bytes]:
        """The blob bytes the next tree holds at ``rel``; None when absent or deleted. Raises ``OSError`` on an unreadable object."""
        st = self.state(rel)
        if st in ("absent", "deleted"):
            return None
        staged = self.assembled.get(rel)
        entry = staged if isinstance(staged, tuple) else head_blobs(self.root, [rel])[rel]
        obj = read_object(self.common, entry[1])
        if obj is None or obj[0] != "blob":
            raise OSError(f"blob for {rel} unreadable")
        return obj[1]


def _json_blob(blobs: TreeBlobs, rel: str) -> Optional[object]:
    data = blobs.read(rel)
    return None if data is None else json.loads(data.decode("utf-8"))


def _check_input(inp: InputRef, cfg: Config, blobs: TreeBlobs) -> list[Reason]:
    subject = inp.subject
    if inp.path and (cfg.is_ephemeral(inp.path) or inp.path.startswith("/") or inp.path[1:2] == ":"):
        return [Reason(INPUT_NOT_DURABLE, subject, "resolves to ephemeral or out-of-repo storage")]
    if pin_is_floating(inp.kind, inp.pin) and inp.kind is not InputKind.REPO:
        return [Reason(FLOATING_PIN, subject, f"pin {inp.pin!r} is not immutable for kind {inp.kind.value}")]
    if inp.kind is not InputKind.REPO:
        return []
    if not inp.path:
        return [Reason(INPUT_NOT_DURABLE, subject, "a repo input names a tracked path")]
    data = blobs.read(inp.path)
    if data is None:
        code = INPUT_MISSING if blobs.state(inp.path) == "deleted" else INPUT_NOT_DURABLE
        return [Reason(code, subject, "not tracked at HEAD or in the staged tree")]
    if not inp.digest or normalize_digest(inp.digest) != sha256_digest(data):
        return [Reason(DIGEST_MISMATCH, subject, "tracked blob does not match the declared digest")]
    return []


def check_artifact(root: Path, artifact: str, assembled: Mapping[str, object], cfg: Config) -> Verdict:
    """Verdict for one artifact path against the next tree (staged over HEAD). Spawns nothing."""
    blobs = TreeBlobs(Path(root), assembled)
    try:
        raw = _json_blob(blobs, manifest_path_for(artifact))
    except ValueError as exc:
        return Verdict.refused([Reason(NO_MANIFEST, artifact, f"manifest unreadable: {exc}")])
    if raw is None:
        return Verdict.refused([Reason(NO_MANIFEST, artifact, "no sibling .provenance.json manifest")])
    try:
        manifest = parse_manifest(raw)
    except ContractError as exc:
        return exc.to_verdict()
    reasons: list[Reason] = []
    for inp in manifest.inputs:
        reasons.extend(_check_input(inp, cfg, blobs))
    art = blobs.read(artifact)
    if art is not None and normalize_digest(manifest.output_digest) != sha256_digest(art):
        reasons.append(Reason(DIGEST_MISMATCH, artifact, "artifact blob does not match manifest output_digest"))
    try:
        receipt = _json_blob(blobs, receipt_path_for(artifact))
    except ValueError:
        receipt = {}
    if receipt is None:
        reasons.append(Reason(NO_RECEIPT, artifact, "no sibling .provenance.receipt.json"))
    elif not isinstance(receipt, dict):
        reasons.append(Reason(RECEIPT_STALE, artifact, "receipt is not a JSON object"))
    else:
        if (
            normalize_digest(str(receipt.get("inputs_digest", ""))) != inputs_digest(manifest)
            or normalize_digest(str(receipt.get("rebuild_argv_digest", ""))) != rebuild_argv_digest(manifest.rebuild_argv)
        ):
            reasons.append(Reason(RECEIPT_STALE, artifact, "receipt inputs or rebuild argv differ from the manifest"))
        elif normalize_digest(str(receipt.get("output_digest", ""))) != normalize_digest(manifest.output_digest):
            reasons.append(Reason(NOT_REPRODUCED, artifact, "rebuilt output digest differs from the manifest"))
    return Verdict.refused(reasons) if reasons else Verdict.ok()


def staged_artifacts(cfg: Config, assembled: Mapping[str, object]) -> list[str]:
    """Artifact paths this commit stages, directly or through a sibling manifest or receipt."""
    found: dict[str, None] = {}
    for rel in assembled:
        base = rel
        for suffix in (RECEIPT_SUFFIX, MANIFEST_SUFFIX):
            if rel.endswith(suffix):
                base = rel[: -len(suffix)]
                break
        if cfg.is_artifact(base) and isinstance(assembled.get(base, ()), tuple):
            found[base] = None
    return sorted(found)


def derived_artifact_refusal(
    root: Path, assembled: Mapping[str, object], resolver: Optional[SettingsResolver] = None,
) -> Optional[str]:
    """Refusal text when a staged derived artifact's inputs do not resolve durably or its receipt is
    missing, stale or not reproduced; None to admit. Spawn-free. An absent config or a plumbing
    failure admits and logs (DR-402)."""
    root = Path(root)
    try:
        cfg = load_config(root, resolver)
    except ContractError as exc:
        return f"derived artifact check refused: {exc.to_verdict().render()}"
    except Exception as exc:  # noqa: BLE001 -- DR-402: a guard that cannot run allows, and says so.
        _LOG.warning("derived-artifact check did not run: %s", exc)
        return None
    if cfg.inert:
        _LOG.info("derived-artifact check off: %s", cfg.note)
        return None
    lines: list[str] = []
    try:
        for artifact in staged_artifacts(cfg, assembled):
            verdict = check_artifact(root, artifact, assembled, cfg)
            if verdict.reasons:
                lines.extend(f"{artifact}: {r.render()}" for r in verdict.reasons)
    except Exception as exc:  # noqa: BLE001 -- DR-402.
        _LOG.warning("derived-artifact check did not run: %s", exc)
        return None
    if not lines:
        return None
    return (
        "derived artifact cannot land: its declared inputs do not resolve durably or it has no "
        "current reproduction receipt.\n" + "\n".join(lines) + "\n"
        "Remedy: declare inputs only from the repo, pinned repos, the engine, sha-pinned weights or "
        "lockfile-pinned packages, then run provenance verify and commit the receipt with the artifact."
    )


__all__ = [
    "check_artifact", "derived_artifact_refusal", "inputs_digest", "normalize_digest",
    "TreeBlobs", "pin_is_floating", "rebuild_argv_digest", "sha256_digest", "staged_artifacts",
]
