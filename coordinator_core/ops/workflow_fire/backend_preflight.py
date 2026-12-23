"""Fire-time backend credit and auth preflight, and the mid-run backend error classifier.

`preflight` refuses a non-Claude backend with a typed reason before a worker is spawned; a probe that
cannot run allows and says so. `classify_backend_error` maps worker output onto the same reasons.
"""
from __future__ import annotations

import subprocess
from typing import Optional

from coordinator_core.agent_pipe.contract import CAUSE_LOGIN_REQUIRED, CAUSE_QUOTA, classify_exit
from coordinator_core.codex_runner import agy, resolve
from coordinator_core.ops.dispatch_emit import family_availability
from coordinator_core.ops.workflow_fire import backends

REASONS = ("credit_exhausted", "auth_expired")

_CAUSE_TO_REASON = {CAUSE_QUOTA: "credit_exhausted", CAUSE_LOGIN_REQUIRED: "auth_expired"}


def _refused(reason: str, backend: str, detail: str) -> dict:
    return {"refused": reason, "backend": backend, "detail": detail}


def _marker_reason(backend: str) -> str:
    try:
        entry = family_availability._read().get(backend)
        reason = entry.get("reason") if isinstance(entry, dict) else None
        return str(reason) if reason else f"{backend} marked out of credit"
    except Exception:
        return f"{backend} marked out of credit"


def preflight(backend: str, *, env: Optional[dict] = None, run=subprocess.run) -> dict:
    """Probe `backend` before a fire.

    Returns {"status": "ok"|"unprobed"[, "detail": str]} or {"refused": reason, "backend": backend,
    "detail": str} with reason in REASONS. Claude, grok, mistral and muse are "unprobed"; codex reads
    auth.json (no spawn); agy reads its API-key source only when env CODEX_RUNNER_ALLOW_API_KEY is on,
    and is otherwise "unprobed" (the OAuth sign-in is not checked). Raises ValueError for a backend
    outside BACKENDS.
    """
    backends.check(backend)
    if backend == "claude":
        return {"status": "unprobed"}
    try:
        if family_availability.is_unavailable(backend):
            return _refused("credit_exhausted", backend, _marker_reason(backend))
        if backend == "codex":
            if resolve.auth_mode(env) is None:
                return _refused("auth_expired", backend, "codex auth.json is missing or unreadable; run `codex login`")
            return {"status": "ok"}
        if backend == "agy":
            if not resolve.allow_api_key(env):
                return {"status": "unprobed", "detail": "agy OAuth sign-in not probed"}
            if agy.read_api_key(environ=env, run=run) is None:
                return _refused(
                    "auth_expired", backend,
                    f"no {agy.API_KEY_ENV} source (keychain service {agy.KEYCHAIN_SERVICE} or env)",
                )
            return {"status": "ok"}
    except Exception as exc:
        return {"status": "unprobed", "detail": f"{type(exc).__name__}: {exc}"}
    return {"status": "unprobed"}


def classify_backend_error(backend: str, text: Optional[str]) -> Optional[str]:
    """Reason in REASONS for worker output `text`, else None. Delegates per line to `classify_exit`."""
    if not isinstance(text, str) or not text:
        return None
    lines = text.splitlines() or [text]
    causes = {classify_exit(line) for line in lines}
    for cause in (CAUSE_QUOTA, CAUSE_LOGIN_REQUIRED):
        if cause in causes:
            return _CAUSE_TO_REASON[cause]
    return None
