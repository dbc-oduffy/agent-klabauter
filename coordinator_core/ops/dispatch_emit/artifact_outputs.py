"""Plan-row `artifact_outputs:` entries: parse, validate and resolve typed deliverables outside git scope.

Pure: no spawn, no settings read at parse time. An entry produces one file under the
row's run dir and names one destination (`<root>:<rel>`, root in DEST_ROOTS) plus the
PM authority for it. An artifact output is never a tracked write.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Mapping, NamedTuple, Optional, Sequence

from coordinator_core.ops.dispatch_emit import scratch_outputs as scratch_outputs_mod
from coordinator_core.ops.dispatch_emit.scratch_outputs import ScratchOutput

DEST_ROOT_KEYS = {"desktop": "paths.desktop_root", "build": "paths.build_root"}
DEST_ROOTS = tuple(DEST_ROOT_KEYS)
AUTHORITY_KEYS = ("sizing", "row", "quote", "destination")
_SHA256 = re.compile(r"[0-9a-fA-F]{64}")


class ArtifactOutputError(ValueError):
    """An artifact_outputs entry is malformed or cannot be resolved; names the row and entry."""


class Authority(NamedTuple):
    """The PM authority an entry cites: sizing path, register row id, verbatim quote, attested destination."""

    sizing: str
    row: str
    quote: str
    destination: str


class ArtifactOutput(NamedTuple):
    """One validated entry: `produce` is a run_dir ScratchOutput, `root`/`rel` the destination, `authority` the citation."""

    produce: ScratchOutput
    root: str
    rel: str
    authority: Authority
    preimage_sha256: Optional[str] = None
    reviewed_sha256: Optional[str] = None


def _refuse(row_id: str, entry: object, why: str) -> ArtifactOutputError:
    return ArtifactOutputError(f"row {row_id!r} artifact_outputs entry {entry!r}: {why}")


def _split_dest(row_id: str, entry: object, text: object, label: str) -> tuple:
    if not isinstance(text, str):
        raise _refuse(row_id, entry, f"{label} is not a string")
    root, sep, rel = text.partition(":")
    if not sep or root not in DEST_ROOTS:
        raise _refuse(row_id, entry, f"{label} {text!r}: missing or unknown root; expected '<root>:<rel>' with root in {DEST_ROOTS}")
    try:
        checked = scratch_outputs_mod.parse(row_id, ["run_dir:" + rel])[0]
    except scratch_outputs_mod.ScratchOutputError as exc:
        raise _refuse(row_id, entry, f"{label} {text!r}: {exc}") from exc
    return root, checked.rel


def _parse_one(row_id: str, entry: object) -> ArtifactOutput:
    if not isinstance(entry, Mapping):
        raise _refuse(row_id, entry, "not a mapping")
    extra = sorted(set(entry) - {"produce", "deliver_to", "authority", "preimage_sha256", "reviewed_sha256"})
    if extra:
        raise _refuse(row_id, entry, f"unknown key(s) {extra}")
    produce_raw = entry.get("produce")
    try:
        produce = scratch_outputs_mod.parse(row_id, [produce_raw])[0]
    except scratch_outputs_mod.ScratchOutputError as exc:
        raise _refuse(row_id, entry, f"produce: {exc}") from exc
    if produce.root != "run_dir":
        raise _refuse(row_id, entry, "produce must be a 'run_dir:<rel>' path")
    root, rel = _split_dest(row_id, entry, entry.get("deliver_to"), "deliver_to")
    auth_raw = entry.get("authority")
    if not isinstance(auth_raw, Mapping) or not auth_raw:
        raise _refuse(row_id, entry, "authority-missing: an artifact output cites the PM authority for its destination")
    missing = [k for k in AUTHORITY_KEYS if not isinstance(auth_raw.get(k), str) or not auth_raw.get(k).strip()]
    if missing:
        raise _refuse(row_id, entry, f"authority-missing: authority lacks {missing}")
    extra_auth = sorted(set(auth_raw) - set(AUTHORITY_KEYS))
    if extra_auth:
        raise _refuse(row_id, entry, f"authority has unknown key(s) {extra_auth}")
    _split_dest(row_id, entry, auth_raw["destination"], "authority.destination")
    authority = Authority(auth_raw["sizing"], auth_raw["row"], auth_raw["quote"], auth_raw["destination"])
    digests = {}
    for key in ("preimage_sha256", "reviewed_sha256"):
        if key in entry:
            digest = entry[key]
            if root != "build" or not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                raise _refuse(row_id, entry, f"{key} must be a 64-digit SHA256 for a build output")
            digests[key] = digest.lower()
    if "preimage_sha256" in digests and "reviewed_sha256" not in digests:
        raise _refuse(row_id, entry, "preimage_sha256 requires reviewed_sha256")
    return ArtifactOutput(produce, root, rel, authority, **digests)


def parse(row_id: str, raw: Optional[Sequence[object]]) -> tuple:
    """Validate a row's raw `artifact_outputs` list into a tuple of ArtifactOutput.

    Raises ArtifactOutputError naming the row and entry on any malformed entry or missing authority.
    """
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise _refuse(row_id, raw, "artifact_outputs is not a list")
    return tuple(_parse_one(row_id, e) for e in raw)


def _resolve_under_root(root: str, rel: str, get: Optional[Callable[[str], Optional[str]]]) -> Path:
    key = DEST_ROOT_KEYS.get(root)
    if key is None:
        raise ArtifactOutputError(f"artifact_outputs destination root {root!r} is unknown")
    if get is None:
        from coordinator_core import machine_resolver

        get = machine_resolver.registry_get
    raw = get(key)
    if not raw:
        raise ArtifactOutputError(f"settings-key-missing: {key}")
    base = Path(raw).resolve()
    target = (base / rel).resolve()
    if base not in target.parents:
        raise ArtifactOutputError(f"artifact_outputs destination {root}:{rel}: resolves to {target}, outside {base}")
    return target


def resolve_destination(entry: ArtifactOutput, get: Optional[Callable[[str], Optional[str]]] = None) -> Path:
    """Return the absolute path of `entry.deliver_to`, symlinks resolved and guaranteed under its root.

    The root reads its settings key through `machine_resolver.registry_get` (or `get`).
    An unset key raises ArtifactOutputError with `settings-key-missing` and the key name.
    """
    return _resolve_under_root(entry.root, entry.rel, get)


def resolve_authorised_destination(
    entry: ArtifactOutput, get: Optional[Callable[[str], Optional[str]]] = None, row_id: str = "?"
) -> Path:
    """Return the absolute path of `entry.authority.destination`, the comparand for the exact-destination check."""
    root, rel = _split_dest(row_id, entry, entry.authority.destination, "authority.destination")
    return _resolve_under_root(root, rel, get)
