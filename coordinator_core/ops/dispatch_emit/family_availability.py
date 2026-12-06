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
