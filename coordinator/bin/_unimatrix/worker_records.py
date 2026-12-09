"""Headless worker attribution and send-refusal records, bin side (stdlib-only, Python 3.9-safe).

Layout, shared byte-for-byte with coordinator_core.codex_runner.worker_attribution:
  <unimatrix state>/worker-attribution/<run_id>/<row_id>.json  {thread_id, run_id, row_id, parent_session_id, pid, sid, run_dir, written_at}
  <unimatrix state>/send-refusal/<run_id>/<row_id>.json        {text, written_at}
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path

RUN_ENV = "COORDINATOR_WORKFLOW_RUN_ID"
ROW_ENV = "COORDINATOR_WORKFLOW_ROW_ID"
ATTRIBUTION_DIR = "worker-attribution"
REFUSAL_DIR = "send-refusal"
DEFAULT_MAX_AGE_S = 6 * 3600
_SLUG_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,62}[A-Za-z0-9_-])?")


class WorkerRecordRefusal(ValueError):
    """A record key or settings home was unusable; the message names what to fix."""


def _slug(value, what) -> str:
    if not isinstance(value, str) or ".." in value or _SLUG_RE.fullmatch(value) is None:
        raise WorkerRecordRefusal("%s must be a 1..64 char [A-Za-z0-9_.-] slug, got %r" % (what, value))
    return value


def _thread(value) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, AttributeError, TypeError):
        raise WorkerRecordRefusal("thread_id must be a UUID, got %r" % (value,))


def _root(kind) -> Path:
    from . import paths
    home = paths.settings_home()
    if not Path(home).is_dir():
        raise WorkerRecordRefusal(
            "settings home %s does not exist; set COORDINATOR_SETTINGS_HOME to the coordinator settings directory" % home)
    return paths.state_dir(home) / kind


def _atomic_write(path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _load(path) -> "dict | None":
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _fresh(data, max_age_s, now) -> bool:
    written = data.get("written_at")
    if not isinstance(written, (int, float)) or now - written > max_age_s:
        return False
    run_dir = data.get("run_dir")
    return not (run_dir and not os.path.isdir(run_dir))


def _prune(root, max_age_s, now) -> None:
    if not root.is_dir():
        return
    for path in root.glob("*/*.json"):
        data = _load(path)
        if data is None or not _fresh(data, max_age_s, now):
            try:
                path.unlink()
            except OSError:
                pass


def write_attribution(thread_id, run_id, row_id, parent_session_id, *, pid=None, sid=None,
                      run_dir=None, max_age_s=DEFAULT_MAX_AGE_S) -> Path:
    """Record the worker for (run_id, row_id); thread_id may be None until known. Returns the record path."""
    run_id, row_id = _slug(run_id, "run_id"), _slug(row_id, "row_id")
    tid = _thread(thread_id) if thread_id else None
    root = _root(ATTRIBUTION_DIR)
    now = time.time()
    _prune(root, max_age_s, now)
    path = root / run_id / (row_id + ".json")
    _atomic_write(path, {"thread_id": tid, "run_id": run_id, "row_id": row_id,
                         "parent_session_id": parent_session_id, "pid": pid, "sid": sid,
                         "run_dir": str(run_dir) if run_dir else None, "written_at": now})
    return path


def read_attribution_for(run_id, row_id, max_age_s=DEFAULT_MAX_AGE_S) -> "dict | None":
    """The fresh record for (run_id, row_id), else None (absent, stale, or run dir gone)."""
    path = _root(ATTRIBUTION_DIR) / _slug(run_id, "run_id") / (_slug(row_id, "row_id") + ".json")
    data = _load(path)
    return data if data is not None and _fresh(data, max_age_s, time.time()) else None


def read_attribution(thread_id, max_age_s=DEFAULT_MAX_AGE_S) -> "dict | None":
    """The newest fresh record whose thread_id matches, else None."""
    tid = _thread(thread_id)
    root, now, best = _root(ATTRIBUTION_DIR), time.time(), None
    for path in root.glob("*/*.json") if root.is_dir() else ():
        data = _load(path)
        if data and data.get("thread_id") == tid and _fresh(data, max_age_s, now):
            if best is None or data["written_at"] > best["written_at"]:
                best = data
    return best


def write_refusal(run_id, row_id, text) -> Path:
    """Record the send refusal text for (run_id, row_id). Returns the record path."""
    path = _root(REFUSAL_DIR) / _slug(run_id, "run_id") / (_slug(row_id, "row_id") + ".json")
    now = time.time()
    _prune(_root(REFUSAL_DIR), DEFAULT_MAX_AGE_S, now)
    _atomic_write(path, {"text": str(text), "written_at": now})
    return path


def read_refusal(run_id, row_id, max_age_s=DEFAULT_MAX_AGE_S) -> "str | None":
    """The refusal text for (run_id, row_id), else None (absent or stale)."""
    path = _root(REFUSAL_DIR) / _slug(run_id, "run_id") / (_slug(row_id, "row_id") + ".json")
    data = _load(path)
    if data is None or not _fresh(data, max_age_s, time.time()):
        return None
    text = data.get("text")
    return text if isinstance(text, str) else None
