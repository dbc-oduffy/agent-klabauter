"""The ``{path, sha256, bytes}`` handle contract for an op reply that feeds a later stage.

The engine writes the full reply to a run-scoped sidecar file and returns only the handle; a reader
re-reads the file by path and refuses unless its bytes match the handle. No git, no subprocess.
The sidecar is ASCII JSON, so the Python sha256 and the script-side ``_sha256Ascii`` agree.
Handle paths are repo-relative POSIX strings, contained under ``SIDECAR_ROOTS``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Mapping

from coordinator_core.ops import _path_guard
from coordinator_core.ops.dispatch_emit import grind_commit_contract as _contract
from coordinator_core.ops.dispatch_emit import launcher_staged_twin as _twin
from coordinator_core.session import record_homes

HANDLE_KEYS = ("path", "sha256", "bytes")
SIDECAR_ROOTS = (Path(record_homes.home_dir("", "warp")).as_posix(), "scratch")

SIDECAR_CAUSE = "the sidecar changed after the engine wrote it"
_FLAG = "reply-sidecar"

HANDLE_SCHEMA = {
    "type": "object",
    "required": list(HANDLE_KEYS),
    "additionalProperties": False,
    "properties": {
        "path": {"type": "string"},
        "sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "bytes": {"type": "integer", "minimum": 0},
    },
}

# No oneOf: one object with optional keys, so a validator that ignores oneOf still binds it.
STAGE_REPLY_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "manifest_handle": HANDLE_SCHEMA,
        # Trap: additionalProperties is False, so a reply key absent here is dropped by the
        # relaying agent's structured output and the launcher falls back to a stale handle sha.
        "twin_path": {"type": "string"},
        "twin_sha256": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
        "error": {"type": "string"},
        "owed_em_ids": {"type": "array", "items": {"type": "string"}},
        "owed_plan": {"type": ["string", "null"]},
        "em_owed": {"type": "object"},
        # Literals ask_contract.STOP_AFTER_PLAN / ask_stage.STAGE_WAIT_PARKED, pinned equal by test_reply_sidecar.
        # Trap: every member names its `type`; a typeless member is dropped by a strict structured-output slot.
        "parked": {"type": "string", "enum": ["plan", "stage-wait"]},
        "plan_path": {"type": ["string", "null"]},
        "plan_executing_stamp": {
            "type": "object",
            "required": ["plan", "outcome"],
            "additionalProperties": False,
            "properties": {
                "plan": {"type": "string"},
                "outcome": {"type": "string", "enum": ["stamped", "refused"]},
                "error": {"type": "string"},
            },
        },
        # Trap: ask_stage emits `remedy` on the stage-wait park; absent here it fails validation and masks the park.
        "remedy": {"type": "string"},
        "waiting": {
            "type": "object",
            "properties": {
                "blockers": {"type": "array", "items": {"type": "string"}},
                "deadline": {"type": ["string", "number", "null"]},
            },
        },
        # Literals ask_stage_receipt.ALREADY_STAGED_KEY / STAGE_IN_FLIGHT_KEY, pinned equal by test_reply_sidecar.
        "already_staged": {"type": "boolean", "const": True},
        "stage_in_flight": {"type": "object"},
        # ask_stage._family_routing_report / _interpreter_pin_report keys. Trap: absent here, every
        # family-routed stage reply is refused, first-time and already-staged alike.
        "family_routes": {"type": "object", "additionalProperties": {"type": "string"}},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "interpreter_pin_defect": {"type": "string"},
        # Every other top-level key _run_ask_stage returns; pinned by test_stage_reply_schema_names_every_key_run_ask_stage_returns.
        "research_belt": {"type": "object"},
        "materialised": {"type": "integer", "minimum": 0},
        "park_source": {"type": "object"},
        "joint_land": {"type": "object"},
        "applied": {"type": "array", "items": {"type": "string"}},
        "owed_memo_rows": {"type": "array", "items": {"type": "object"}},
        "gated_rows": {"type": "array", "items": {"type": "object"}},
        "criterion_blocking_drops": {"type": "array", "items": {"type": "object"}},
        "set_aside_reports": {"type": "array", "items": {"type": "object"}},
        "prompts_narrow_skipped": {"type": "string"},
        "merge_held_writes": {"type": "array", "items": {"type": "string"}},
    },
}

VERIFY_REPLY_JS = (
    _contract.RELAY_SHA256_JS
    + """
function _verifyReplyText(text, handle) {
  if (typeof text !== 'string') return 'reply text is not a string';
  for (let i = 0; i < text.length; i++) {
    if (text.charCodeAt(i) > 127) return 'reply text is not ASCII';
  }
  if (text.length !== handle.bytes) return 'reply text is ' + text.length + ' bytes, handle says ' + handle.bytes;
  if (_sha256Ascii(text) !== handle.sha256) return 'reply text sha256 does not match the handle';
  try { JSON.parse(text); } catch (_e) { return 'reply text is not valid JSON'; }
  return null;
}
"""
)


READER_ROOT = "scratch/stage-readers"
# The Workflow runner's script-size limit; not ours to raise.
READER_MAX_BYTES = 524288

#: Script args a start loop passes: the loop-host flag, and the verified reply texts it already read, keyed by handle sha256.
LOOP_HOST_ARG = "_stage_loop_host"
PRE_READ_ARG = "_stage_reply_texts"

# Trap: depends on _verifyReplyText, so VERIFY_REPLY_JS must be emitted ahead of this block.
# A script a start loop started cannot call workflow() for the reader (one nesting level), so under the loop-host flag
# it returns `{ defer: h }` (neither `manifest` nor `fail`) and the loop reads at its own depth.
READ_STAGE_SIDECAR_JS = """
async function _readStageSidecar(h, root) {
  if (h === null || typeof h !== 'object') return { fail: 'handle is not an object' };
  if (typeof h.path !== 'string' || h.path === '') return { fail: 'handle path is not a non-empty string' };
  if (typeof h.sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(h.sha256)) return { fail: 'handle sha256 is not 64 lowercase hex' };
  if (typeof h.bytes !== 'number' || !Number.isInteger(h.bytes) || h.bytes < 0) return { fail: 'handle bytes is not a non-negative integer' };
  const _a = (typeof args === 'object' && args !== null) ? args : {};
  const _pre = (_a.__PRE_READ__ !== null && typeof _a.__PRE_READ__ === 'object') ? _a.__PRE_READ__[h.sha256] : undefined;
  let text;
  if (typeof _pre === 'string') {
    text = _pre;
  } else {
    if (_a.__LOOP_HOST__ === true) return { defer: h };
    const reader = String(root) + '/' + '__READER_ROOT__/' + h.sha256 + '.js';
    try {
      text = await workflow({ scriptPath: reader });
    } catch (e) {
      return { fail: 'reader ' + reader + ' did not run: ' + String(e && e.message ? e.message : e) };
    }
  }
  const bad = _verifyReplyText(text, h);
  if (bad !== null) return { fail: bad };
  try {
    return { manifest: JSON.parse(text) };
  } catch (e) {
    return { fail: 'reply text is not valid JSON' };
  }
}
""".replace("__PRE_READ__", PRE_READ_ARG).replace("__LOOP_HOST__", LOOP_HOST_ARG).replace("__READER_ROOT__", READER_ROOT)

class ReplySidecarError(ValueError):
    """A handle or its sidecar failed verification (message starts with ``RELAY_CORRUPT_HEAD``), or ``StagedTwinOverCapError``."""


def _refuse(reason: str) -> ReplySidecarError:
    return ReplySidecarError(f"{_contract.RELAY_CORRUPT_HEAD}: {reason}")


class StagedTwinOverCapError(ReplySidecarError):
    """The staged twin exceeds the Workflow runner cap; the message starts with ``STAGED_TWIN_OVER_CAP_HEAD``, never ``RELAY_CORRUPT_HEAD``."""


def _refuse_over_cap(reason: str) -> StagedTwinOverCapError:
    return StagedTwinOverCapError(reason)


def _rel_posix(path: object) -> str:
    """The repo-relative POSIX form of a handle path, or a refusal before any filesystem access."""
    if not isinstance(path, str) or not path:
        raise _refuse(f"handle path {path!r} is not a non-empty str")
    if path.startswith("/") or "\\" in path or (len(path) > 1 and path[1] == ":"):
        raise _refuse(f"handle path {path!r} is not repo-relative POSIX")
    if ".." in path.split("/"):
        raise _refuse(f"handle path {path!r} contains '..'")
    return path


def _contain(root: Path, rel: str) -> Path:
    roots = [Path(root) / r for r in SIDECAR_ROOTS]
    resolved = _path_guard.contained_path(Path(root) / rel, roots)
    if resolved is None:
        raise _refuse(f"handle path {rel!r} is outside {list(SIDECAR_ROOTS)}")
    return resolved


def _relative_to_root(root: Path, path: Path) -> str:
    p = Path(path)
    if not p.is_absolute():
        return _rel_posix(p.as_posix())
    try:
        return p.resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        raise _refuse(f"path {p.as_posix()!r} is not under the repo root") from None


def canonical_json(payload: object) -> str:
    """Key-sorted, whitespace-free, ASCII-escaped JSON: the one form the handle's sha256 and bytes cover."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _handle(rel: str, raw: bytes) -> dict:
    return {"path": rel, "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}


def reader_rel(sha256: str) -> str:
    """``scratch/stage-readers/<sha256>.js``; ``ReplySidecarError`` unless ``sha256`` is 64 lowercase hex."""
    if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise _refuse(f"reader sha256 {sha256!r} is not 64 lowercase hex")
    return f"{READER_ROOT}/{sha256}.js"


READER_META = "export const meta = { name: 'stage-reply-reader', description: 'Returns one stage reply' }\n"


def reader_script(text: str) -> str:
    """The whole Workflow script that returns ``text``; ASCII-escaped so it is a valid JS string literal.

    The runner refuses a script whose first statement is not the meta block
    (docs/research/spike-verdicts/2026-10-21-workflow-scriptpath-reader.md)."""
    return READER_META + "return " + json.dumps(text, ensure_ascii=True) + ";\n"


def _reader_body(raw: bytes) -> bytes:
    """The reader script bytes for ``raw``; ``ReplySidecarError`` when they exceed ``READER_MAX_BYTES``."""
    body = reader_script(raw.decode("ascii")).encode("ascii")
    if len(body) > READER_MAX_BYTES:
        raise _refuse(f"reader script is {len(body)} bytes, over the Workflow runner's {READER_MAX_BYTES}-byte cap")
    return body


def _reader_body_for(rel: str, raw: bytes) -> bytes | None:
    """``_reader_body(raw)``, or None for a run manifest over ``READER_MAX_BYTES``.

    Trap: a run manifest over the cap has no whole-manifest stage reader; its consumer is the staged twin
    (``_ensure_twin``, packed or split into sha-named part readers under the same cap), and
    ``read_text``/``read_reply`` read the on-disk manifest by handle.
    Any other sidecar keeps the refusal."""
    try:
        return _reader_body(raw)
    except ReplySidecarError:
        if _twin.manifest_run_id(rel) is None:
            raise
        return None


def _ensure_reader(root: Path, raw: bytes, body: bytes) -> None:
    """Leave the content-addressed reader ``body`` for ``raw`` under ``root``; no write when it is already identical."""
    target = _contain(root, reader_rel(hashlib.sha256(raw).hexdigest()))
    try:
        if target.read_bytes() == body:
            return
    except OSError:
        pass
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(body)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _ensure_twin(root: Path, rel: str, raw: bytes, source_receipt: dict | None = None) -> str | None:
    # Trap: the twin inlines the run's escrowed token while its record is live; once the token is claimed or
    # expired the next call rewrites the twin tokenless (the bytes differ); the running copy is unaffected.
    return _twin.ensure_twin(root, rel, raw, _handle(rel, raw), max_bytes=READER_MAX_BYTES, refuse=_refuse, refuse_over_cap=_refuse_over_cap, source_receipt=source_receipt, reader_script=reader_script, reader_max_bytes=READER_MAX_BYTES)


def write_reply(root: Path, path: Path, payload: Mapping) -> dict:
    """Write ``canonical_json(payload)`` at ``path`` atomically; return its handle.

    Trap: ``canonical_json`` is the one form the handle covers and a re-indented copy is refused.
    Refuses before writing anything when the reader script would exceed ``READER_MAX_BYTES``, except for a run
    manifest (``_reader_body_for``), which is written without a reader.
    """
    rel = _relative_to_root(root, path)
    target = _contain(root, rel)
    raw = canonical_json(payload).encode("ascii")
    body = _reader_body_for(rel, raw)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    if body is not None:
        _ensure_reader(root, raw, body)
    _ensure_twin(root, rel, raw)
    return _handle(rel, raw)


def handle_and_twin(root: Path, path: Path, *, source_receipt: dict | None = None) -> tuple[dict, str | None]:
    """The handle over the file's current bytes and the repo-relative staged twin written for those bytes.

    Trap: the twin is None for a sidecar with no run script/slot; never derive its path from a cached handle.
    """
    rel = _relative_to_root(root, path)
    try:
        raw = _contain(root, rel).read_bytes()
    except OSError as exc:
        raise _refuse(f"sidecar {rel!r} is unreadable: {exc}") from exc
    twin = None
    try:
        body = _reader_body_for(rel, raw)
        if body is not None:
            _ensure_reader(root, raw, body)
        twin = _ensure_twin(root, rel, raw, source_receipt)
    except UnicodeDecodeError:
        pass
    return _handle(rel, raw), twin


def handle_for(root: Path, path: Path) -> dict:
    """The handle over the file's current bytes."""
    return handle_and_twin(root, path)[0]


def _checked_handle(handle: object) -> Mapping:
    if not isinstance(handle, Mapping) or set(handle) != set(HANDLE_KEYS):
        raise _refuse(f"handle must be an object with exactly the keys {list(HANDLE_KEYS)}")
    size = handle["bytes"]
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise _refuse(f"handle bytes {size!r} is not a non-negative integer")
    return handle


def read_text(root: Path, handle: Mapping) -> str:
    """The sidecar's text when its bytes match ``handle``; else ``ReplySidecarError``, before any decode."""
    h = _checked_handle(handle)
    rel = _rel_posix(h["path"])
    target = _contain(root, rel)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise _refuse(f"sidecar {rel!r} is unreadable: {exc}") from exc
    text = raw.decode("latin-1")
    message = _contract.check_relay(_FLAG, text, str(h["bytes"]), h["sha256"], SIDECAR_CAUSE)
    if message is not None:
        raise ReplySidecarError(message)
    return text


def read_reply(root: Path, handle: Mapping) -> dict:
    """The verified sidecar parsed as JSON."""
    text = read_text(root, handle)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise _refuse(f"sidecar {handle['path']!r} is not valid JSON: {exc}") from exc
