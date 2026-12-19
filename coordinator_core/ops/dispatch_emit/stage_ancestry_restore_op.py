"""``dispatch.restore_stage_ancestry``: return a run's record to the Stage ancestry a manifest sha names.

Params: ``{run_id, manifest_sha?}``; ``manifest_sha`` is a hex prefix (4 to 64 chars) and defaults to the
manifest sha256 the run's stage receipt pins. Source order: the ancestry retained under
``<record>/stage-ancestry/`` (`stage_ancestry.find`: manifest, run-stage and receipt restored byte-identically),
then the content-addressed stores a stage leaves behind (reader script, spill file, staged twin, each read by the
exact name of the receipt's full sha256), where only the manifest is recovered and only while the current receipt
pins it (checked before any store is read); the run-stage is then re-stamped ``staged``
through `ask_contract.write_run_stage_at`. Manifest bytes are always sha256-verified and never fabricated; a
missing source refuses naming the sha. Reply: ``{ok, run_id, manifest_sha256, manifest_path, source,
run_stage, receipt_matches_manifest}`` (``run_stage`` is ``restored`` or ``rebuilt``) or ``{ok: False, refusal}``.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_stage_receipt, nested_run_contract, reply_sidecar, stage_ancestry

OP_RESTORE_STAGE_ANCESTRY = "dispatch.restore_stage_ancestry"
_HEX_PREFIX = re.compile(r"[0-9a-f]{4,64}")
_FULL_SHA = re.compile(r"[0-9a-f]{64}")
_STAGED_INLINE = re.compile(r"^const _STAGED_INLINE = (?:_unpackStaged\()?", re.MULTILINE)
_READER_PREFIX = reply_sidecar.READER_META + "return "


def _refuse(message: str, run_id: Optional[str] = None) -> dict:
    out: dict[str, Any] = {"ok": False, "refusal": message}
    if run_id is not None:
        out["run_id"] = run_id
    return out


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _reader_candidates(root: Path, sha: str) -> list[bytes]:
    """Manifest bytes carried by the stage reader script named for the full `sha`, when it exists."""
    path = root / reply_sidecar.reader_rel(sha)
    try:
        script = path.read_text(encoding="ascii")
        if not script.startswith(_READER_PREFIX) or not script.rstrip().endswith(";"):
            return []
        literal = script[len(_READER_PREFIX):].rstrip()[:-1]
        return [json.loads(literal).encode("ascii")]
    except (OSError, ValueError, UnicodeError):
        return []


def _spill_candidates(root: Path, run_id: str, sha: str) -> list[bytes]:
    try:
        return [(root / nested_run_contract.staged_spill_rel(run_id, sha)).read_bytes()]
    except OSError:
        return []


def _twin_candidates(root: Path, run_id: str, sha: str) -> list[bytes]:
    """Manifest bytes inlined (plain or packed) in the run's staged twin named for the full `sha`, when it exists."""
    path = root / nested_run_contract.staged_twin_rel(run_id, sha)
    try:
        script = path.read_text(encoding="utf-8")
        found = _STAGED_INLINE.search(script)
        if found is None:
            return []
        payload, _ = json.JSONDecoder().raw_decode(script, found.end())
        text = payload["text"]
        pack = payload.get(nested_run_contract.STAGED_PACK_KEY)
        if pack:
            parts = text.split(pack["m"])
            for i in range(1, len(parts), 2):
                parts[i] = pack["t"][int(parts[i], 36)]
            text = "".join(parts)
        return [text.encode("ascii")]
    except (OSError, ValueError, KeyError, IndexError, TypeError, UnicodeError):
        return []


def _store_manifest(root: Path, run_id: str, sha: str) -> tuple[Optional[bytes], Optional[str]]:
    """The manifest bytes a stage store holds under the receipt-pinned full `sha` (sha-verified), and the store's name."""
    for name, candidates in (
        ("reader", lambda: _reader_candidates(root, sha)),
        ("spill", lambda: _spill_candidates(root, run_id, sha)),
        ("twin", lambda: _twin_candidates(root, run_id, sha)),
    ):
        for raw in candidates():
            if _sha(raw) == sha:
                return raw, name
    return None, None


def _receipt_pin(record: Path) -> Optional[str]:
    data = ask_stage_receipt._read_receipt(record)
    return None if data is None else str(data["manifest_handle"].get("sha256") or "") or None


def _receipt_matches(record: Path) -> bool:
    data = ask_stage_receipt._read_receipt(record)
    return data is not None and ask_stage_receipt._manifest_matches(record, data["manifest_handle"])


def _rebuild_run_stage(record: Path) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract

    ask_contract.write_run_stage_at(record, "staged")


def restore_ancestry(root: Path, params: dict) -> dict:
    """The ``dispatch.restore_stage_ancestry`` reply for `params` over the main worktree `root`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _refuse("run_id must be a single safe path segment")
    record = record_dir(root, run_id)
    if not record.is_dir():
        return _refuse(f"no run record at {record.as_posix()}", run_id)
    with stage_ancestry.hold(record):
        wanted = params.get("manifest_sha")
        if wanted is None:
            wanted = _receipt_pin(record)
            if wanted is None:
                return _refuse("manifest_sha not given and the run has no readable stage receipt to pin one", run_id)
        prefix = str(wanted).strip().lower()
        if not _HEX_PREFIX.fullmatch(prefix):
            return _refuse(f"manifest_sha {wanted!r} is not a 4 to 64 character hex prefix", run_id)
        snap = stage_ancestry.find(record, prefix)
        if snap is not None and snap.manifest is not None:
            stage_ancestry.restore(record, snap)
            source, manifest_raw = "retained", snap.manifest
            if snap.run_stage is None:
                _rebuild_run_stage(record)
                run_stage = "rebuilt"
            else:
                run_stage = "restored"
        else:
            pinned = _receipt_pin(record)
            if pinned is None or not _FULL_SHA.fullmatch(pinned) or not pinned.startswith(prefix):
                return _refuse(
                    f"the run's stage receipt does not pin a manifest with sha256 prefix {prefix!r} "
                    f"(receipt pins {pinned!r}); no store was read and nothing was changed", run_id,
                )
            manifest_raw, source = _store_manifest(root, run_id, pinned)
            if manifest_raw is None:
                return _refuse(
                    f"no retained ancestry, stage reader, spill or staged twin holds a manifest with sha256 prefix "
                    f"{prefix!r}; nothing was changed", run_id,
                )
            atomic_write_bytes(record / ask_stage_receipt.MANIFEST_NAME, manifest_raw, preserve_mode=False)
            _rebuild_run_stage(record)
            run_stage = "rebuilt"
        return {
            "ok": True, "run_id": run_id, "manifest_sha256": _sha(manifest_raw),
            "manifest_path": (record / ask_stage_receipt.MANIFEST_NAME).relative_to(root).as_posix(),
            "source": source, "run_stage": run_stage, "receipt_matches_manifest": _receipt_matches(record),
        }


@register_op(OP_RESTORE_STAGE_ANCESTRY)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.restore_stage_ancestry": restore a run's manifest, run-stage and receipt to the ancestry a manifest sha names."""
    if repo_root is None:
        return _refuse(f"{OP_RESTORE_STAGE_ANCESTRY} requires repo_root")
    try:
        return restore_ancestry(main_worktree_root(Path(repo_root)), params if isinstance(params, dict) else {})
    except (OSError, ValueError) as exc:
        return _refuse(f"{type(exc).__name__}: {exc}")
