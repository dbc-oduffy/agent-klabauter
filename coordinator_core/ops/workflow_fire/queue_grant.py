"""Queue grant: binds a held submission's principal, fire spec and payload so the drain re-verifies them at fire time.

`issue` writes `<settings home>/state/queue-grants/<sha256(token)>.json` holding an HMAC (keyed by the token) over the
principal, repo root, the fire spec bar the token, the payload sha256 and, for a grant-verified principal, the session's
headless-EM grant binding. `bind` records the minted run's four values; `verify` recomputes everything from the entry.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import secrets
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ops.workflow_fire import headless_em_grant

GRANTS_DIR = "queue-grants"
_MINT_KEYS = ("run_id", "script_path", "sha256", "fire_args")


def _grant_file(token: str) -> Path:
    stem = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return headless_em_grant._settings_home() / "state" / GRANTS_DIR / f"{stem}.json"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _headless_binding(session_id: str) -> list:
    """`[family, binding_sha256]` of the session's headless-EM grant file; ValueError when it is absent or malformed."""
    try:
        record = json.loads(headless_em_grant.grant_path(session_id).read_text(encoding="utf-8"))
        family, binding = record["family"], record["binding_sha256"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"no headless-EM grant stands for session {session_id}") from exc
    if not (isinstance(family, str) and isinstance(binding, str) and family and binding):
        raise ValueError(f"no headless-EM grant stands for session {session_id}")
    return [family, binding]


def _spec_bar_token(spec: Mapping) -> dict:
    return {k: v for k, v in spec.items() if k != "token"}


def _digest(
    token: str, session_id: str, role: str, grant_verified: bool, repo_root: str, spec: Mapping, payload_sha: str
) -> str:
    binding = _headless_binding(session_id) if grant_verified else []
    message = _canonical(
        [session_id, role, bool(grant_verified), os.path.realpath(repo_root), _spec_bar_token(spec), payload_sha, binding]
    )
    return hmac.new(token.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def _write(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def issue(principal: Any, payload_sha: str, spec: Mapping, repo_root: str = "") -> str:
    """Mint a token for `principal` firing `spec` over the payload with `payload_sha`; ValueError for a grant-verified
    principal whose headless-EM grant does not stand."""
    token = secrets.token_hex(32)
    digest = _digest(
        token, principal.session_id, principal.role, principal.grant_verified, repo_root, spec, payload_sha
    )
    _write(_grant_file(token), {"digest": digest, "session_id": principal.session_id})
    return token


def _read(token: str) -> Optional[dict]:
    try:
        record = json.loads(_grant_file(token).read_text(encoding="utf-8"))
    except (OSError, ValueError, headless_em_grant.HeadlessEmGrantError):
        return None
    return record if isinstance(record, dict) else None


def _mint_of(values: Mapping) -> dict:
    return {k: (values.get(k) or None) for k in _MINT_KEYS}


def bind(token: str, run_id: str, script_path: Optional[str], sha256: Optional[str], fire_args: Optional[dict]) -> bool:
    """Record the four values of the mint the drain is about to write; a re-mint rebinds. False when no grant stands."""
    record = _read(token)
    if record is None:
        return False
    record["bound"] = _mint_of(
        {"run_id": run_id, "script_path": script_path, "sha256": sha256, "fire_args": fire_args}
    )
    try:
        _write(_grant_file(token), record)
    except OSError:
        return False
    return True


def verify(spec: Mapping, payload_sha: str, repo_root: str, minted: Optional[Mapping] = None) -> bool:
    """True when `spec` (its principal and fields as stored) still matches what `issue` signed for this payload and
    repo, a grant-verified principal's headless-EM grant still stands, and, given `minted`, its four values equal the
    bound ones. Any absent, unreadable or mismatched grant is False; this never raises."""
    try:
        token = spec.get("token")
        principal = spec.get("principal")
        if not (isinstance(token, str) and token and isinstance(principal, Mapping) and principal.get("session_id")):
            return False
        record = _read(token)
        if record is None or not isinstance(record.get("digest"), str):
            return False
        expected = _digest(
            token, str(principal["session_id"]), str(principal.get("role") or "unknown"),
            bool(principal.get("grant_verified")), repo_root, spec, payload_sha,
        )
        if not hmac.compare_digest(expected, record["digest"]):
            return False
        if minted is not None:
            bound = record.get("bound")
            return isinstance(bound, dict) and _canonical(bound) == _canonical(_mint_of(minted))
        return True
    except (ValueError, TypeError, KeyError, OSError, headless_em_grant.HeadlessEmGrantError):
        return False


def revoke(token: Any) -> None:
    """Delete the grant of `token`; a missing grant or a non-token value is a no-op."""
    if not (isinstance(token, str) and token):
        return
    try:
        _grant_file(token).unlink()
    except (OSError, headless_em_grant.HeadlessEmGrantError):
        pass


def _issued_spool_path(repo_root: str, spool_id: str) -> Path:
    identity = _canonical([os.path.realpath(repo_root), spool_id]).encode("utf-8")
    name = hashlib.sha256(identity).hexdigest() + ".json"
    return headless_em_grant._settings_home() / "state" / "issued-spool" / name


def _issued_spool_value(payload: bytes, spec: Mapping) -> dict:
    return {
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "token_sha256": hashlib.sha256(spec["token"].encode("utf-8")).hexdigest(),
        "issued_deadline": spec["issued_deadline"],
    }


def bind_issued_spool(repo_root: str, spool_id: str, payload: bytes, spec: Mapping) -> None:
    value = _issued_spool_value(payload, spec)
    if not verify(spec, value["payload_sha256"], repo_root):
        raise ValueError("issued queue grant did not verify")
    path = _issued_spool_path(repo_root, spool_id)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".issued-spool.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_canonical(value).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp, path)
        except FileExistsError:
            if json.loads(path.read_bytes()) != value:
                raise ValueError("issued queue binding already exists")
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temp).unlink(missing_ok=True)


def issued_spool_verified(repo_root: str, spool_id: str, payload: bytes, spec: Optional[Mapping]) -> bool:
    path = _issued_spool_path(repo_root, spool_id)
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return spec is None or "issued_deadline" not in spec
    except (OSError, ValueError):
        return False
    try:
        return spec is not None and value == _issued_spool_value(payload, spec) and verify(
            spec, value["payload_sha256"], repo_root,
        )
    except (TypeError, KeyError, AttributeError):
        return False
