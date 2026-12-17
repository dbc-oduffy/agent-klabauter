"""Durable out-of-credit marker for a model family, and the payment-failure classifier.

The marker is ``<settings_home>/family-availability.json`` (``{family: {unavailable_at, reason}}``).
An entry older than ``TTL_SECONDS`` reads as available. Reads never raise; a write is tmp + os.replace.
Stdlib only; spawns no process.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.agent_pipe.contract import PAYMENT_PATTERN

PAYMENT_KIND = "payment"
TTL_SECONDS = 6 * 60 * 60
MARKER_NAME = "family-availability.json"

_PAYMENT_RE = re.compile(PAYMENT_PATTERN, re.IGNORECASE)


def is_payment_failure(text: Optional[str]) -> bool:
    """True when ``text`` reads as an HTTP 402 / payment-required failure."""
    if not text:
        return False
    return _PAYMENT_RE.search(str(text)) is not None


def _marker_path() -> Path:
    return settings_home() / MARKER_NAME


def _read() -> dict:
    try:
        data = json.loads(_marker_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def mark_unavailable(family: str, reason: str, now: Optional[float] = None) -> None:
    """Record ``family`` as out of credit at ``now`` (epoch seconds), keeping other families' entries. The read-modify-write is unlocked: two simultaneous marks may lose one entry, which the next 402 re-marks."""
    path = _marker_path()
    data = _read()
    data[family] = {
        "unavailable_at": time.time() if now is None else now,
        "reason": str(reason)[:500],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def is_unavailable(family: str, now: Optional[float] = None) -> bool:
    """True when ``family`` is marked out of credit and the mark is younger than ``TTL_SECONDS``. Never raises."""
    try:
        entry = _read().get(family)
        if not isinstance(entry, dict):
            return False
        at = float(entry["unavailable_at"])
        current = time.time() if now is None else now
        return 0 <= current - at < TTL_SECONDS
    except Exception:
        return False


def _recovery_quota_path(family: str) -> Path:
    if family not in ("claude", "codex"):
        raise ValueError("unsupported native quota provider")
    return settings_home() / f"recovery-quota-{family}.json"


def recovery_quota_until(family: str, now: float) -> Optional[float]:
    if family not in ("claude", "codex"):
        return None
    try:
        marker = json.loads(_recovery_quota_path(family).read_bytes())
        until = marker.get("until") if isinstance(marker, dict) else None
        return until if type(until) in (float, int) and until > now else None
    except (OSError, ValueError):
        return None


def observe_recovery_quota(family: str, refusal: dict, clear: Optional[dict], now: float) -> None:
    from coordinator_core.locked_write import LockTimeout, held_lock

    path = _recovery_quota_path(family)
    identity = {key: refusal[key] for key in ("id", "fire_id", "repo_root")}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with held_lock(path, timeout=0):
            try:
                current = json.loads(path.read_bytes())
            except (OSError, ValueError):
                current = {}
            if not isinstance(current, dict):
                current = {}
            if clear:
                if all(current.get(key) == value for key, value in identity.items()):
                    path.unlink(missing_ok=True)
                return
            reset = refusal.get("reset_at")
            until = reset if type(reset) in (float, int) else now + TTL_SECONDS
            if until <= now or (type(current.get("until")) in (int, float) and current["until"] >= until):
                return
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps({**identity, "until": until}), encoding="utf-8")
            os.replace(tmp, path)
    except (OSError, LockTimeout):
        return
