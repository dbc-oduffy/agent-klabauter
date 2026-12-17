"""Headless worker attribution and send-refusal records, runner side.

invariant: the on-disk layout is byte-compatible with coordinator/bin/_unimatrix/worker_records.py (the 3.9-safe bin reader/writer).
  <settings home>/unimatrix/worker-attribution/<run_id>/<row_id>.json
  <settings home>/unimatrix/send-refusal/<run_id>/<row_id>.json
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes

RUN_ENV = "COORDINATOR_WORKFLOW_RUN_ID"
ROW_ENV = "COORDINATOR_WORKFLOW_ROW_ID"
ATTRIBUTION_DIR = "worker-attribution"
REFUSAL_DIR = "send-refusal"
DEFAULT_MAX_AGE_S = 6 * 3600
_SLUG_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,62}[A-Za-z0-9_-])?")


class WorkerRecordRefusal(ValueError):
    """A record key or the settings home was unusable; the message names what to fix."""


def _slug(value: object, what: str) -> str:
    if not isinstance(value, str) or ".." in value or _SLUG_RE.fullmatch(value) is None:
        raise WorkerRecordRefusal(f"{what} must be a 1..64 char [A-Za-z0-9_.-] slug, got {value!r}")
    return value


def _thread(value: object) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise WorkerRecordRefusal(f"thread_id must be a UUID, got {value!r}") from None


def _root(kind: str) -> Path:
    home = settings_home()
    if not Path(home).is_dir():
        raise WorkerRecordRefusal(
            f"settings home {home} does not exist; set COORDINATOR_SETTINGS_HOME to the coordinator settings directory")
    return Path(home) / "unimatrix" / kind


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, json.dumps(payload).encode("utf-8"))


def _load(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _fresh(data: dict[str, Any], max_age_s: float, now: float) -> bool:
    written = data.get("written_at")
    if not isinstance(written, (int, float)) or now - written > max_age_s:
        return False
    run_dir = data.get("run_dir")
    return not (run_dir and not os.path.isdir(run_dir))


def _prune(root: Path, max_age_s: float, now: float) -> None:
    if not root.is_dir():
        return
    for path in root.glob("*/*.json"):
        data = _load(path)
        if data is None or not _fresh(data, max_age_s, now):
            try:
                path.unlink()
            except OSError:
                pass


def write_attribution(thread_id: str | None, run_id: str, row_id: str, parent_session_id: str | None, *,
                      pid: int | None = None, sid: int | None = None, run_dir: str | os.PathLike[str] | None = None,
                      max_age_s: float = DEFAULT_MAX_AGE_S) -> Path:
    """Record the worker for (run_id, row_id); thread_id may be None until known. Returns the record path."""
    run_id, row_id = _slug(run_id, "run_id"), _slug(row_id, "row_id")
    tid = _thread(thread_id) if thread_id else None
    root = _root(ATTRIBUTION_DIR)
    now = time.time()
    _prune(root, max_age_s, now)
    path = root / run_id / f"{row_id}.json"
    _write(path, {"thread_id": tid, "run_id": run_id, "row_id": row_id,
                  "parent_session_id": parent_session_id, "pid": pid, "sid": sid,
                  "run_dir": str(run_dir) if run_dir else None, "written_at": now})
    return path


def read_attribution_for(run_id: str, row_id: str, max_age_s: float = DEFAULT_MAX_AGE_S) -> dict[str, Any] | None:
    """The fresh record for (run_id, row_id), else None (absent, stale, or run dir gone)."""
    path = _root(ATTRIBUTION_DIR) / _slug(run_id, "run_id") / f"{_slug(row_id, 'row_id')}.json"
    data = _load(path)
    return data if data is not None and _fresh(data, max_age_s, time.time()) else None


def read_attributions_for_run(run_id: str, max_age_s: float = DEFAULT_MAX_AGE_S) -> list[dict[str, Any]]:
    """Every fresh record of ``run_id``, whatever its row key (the engine keys a worker by its broker request id)."""
    run_dir = _root(ATTRIBUTION_DIR) / _slug(run_id, "run_id")
    now = time.time()
    records = (_load(path) for path in sorted(run_dir.glob("*.json"))) if run_dir.is_dir() else ()
    return [data for data in records if data is not None and _fresh(data, max_age_s, now)]


def read_attribution(thread_id: str, max_age_s: float = DEFAULT_MAX_AGE_S) -> dict[str, Any] | None:
    """The newest fresh record whose thread_id matches, else None."""
    tid = _thread(thread_id)
    root, now = _root(ATTRIBUTION_DIR), time.time()
    best: dict[str, Any] | None = None
    for path in root.glob("*/*.json") if root.is_dir() else ():
        data = _load(path)
        if data and data.get("thread_id") == tid and _fresh(data, max_age_s, now):
            if best is None or data["written_at"] > best["written_at"]:
                best = data
    return best


def write_refusal(run_id: str, row_id: str, text: str) -> Path:
    """Record the send refusal text for (run_id, row_id). Returns the record path."""
    path = _root(REFUSAL_DIR) / _slug(run_id, "run_id") / f"{_slug(row_id, 'row_id')}.json"
    now = time.time()
    _prune(_root(REFUSAL_DIR), DEFAULT_MAX_AGE_S, now)
    _write(path, {"text": str(text), "written_at": now})
    return path


def clear_refusal(run_id: str, row_id: str) -> None:
    """Drop any refusal left for (run_id, row_id) by an earlier attempt of the same row."""
    path = _root(REFUSAL_DIR) / _slug(run_id, "run_id") / f"{_slug(row_id, 'row_id')}.json"
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def read_refusal(run_id: str, row_id: str, max_age_s: float = DEFAULT_MAX_AGE_S) -> str | None:
    """The refusal text for (run_id, row_id), else None (absent or stale)."""
    path = _root(REFUSAL_DIR) / _slug(run_id, "run_id") / f"{_slug(row_id, 'row_id')}.json"
    data = _load(path)
    if data is None or not _fresh(data, max_age_s, time.time()):
        return None
    text = data.get("text")
    return text if isinstance(text, str) else None
