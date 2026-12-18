"""codex_held_spool -- the held-message spool a Codex PostToolUse hook drains mid-turn.

The router (and the bridge) append one record per message that must not cost a queued turn; the
hook drain claims them. Stdlib-only and spawn-free so it runs inside the 3 s PostToolUse budget.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"
INSTALL_DIR_NAME = "unimatrix"
ROUTER_DIR_NAME = "router"
SPOOL_DIR_NAME = "held-spool"
RECORD_SUFFIX = ".json"
HOOKED_SUFFIX = ".hooked"


class SettingsHomeError(RuntimeError):
    """The settings home cannot be resolved; the message names the key."""


@dataclass(frozen=True)
class HeldRecord:
    """One held message: `msg_id`, `sender`, `text`, `thread_id` (the Codex thread/session it is for), `peer` (the router peer name, or None) and `received` (epoch seconds)."""

    msg_id: str
    sender: str
    text: str
    thread_id: str | None = None
    peer: str | None = None
    received: float = 0.0

    def to_row(self) -> dict:
        """The on-disk row; `id` (not `msg_id`) matches the router's existing held-spool rows."""
        return {"id": self.msg_id, "sender": self.sender, "text": self.text, "thread_id": self.thread_id,
                "peer": self.peer, "received": self.received or time.time()}

    @classmethod
    def from_row(cls, row) -> "HeldRecord | None":
        """The record for a spool row, or None when `row` lacks a string id or text."""
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("text"), str):
            return None
        received = row.get("received")
        return cls(msg_id=row["id"], sender=str(row.get("sender") or ""), text=row["text"],
                   thread_id=row["thread_id"] if isinstance(row.get("thread_id"), str) else None,
                   peer=row["peer"] if isinstance(row.get("peer"), str) else None,
                   received=float(received) if isinstance(received, (int, float)) else 0.0)


def resolve_settings_home(anchor=None, env=None) -> Path:
    """$COORDINATOR_SETTINGS_HOME (blank ignored), else `<home>` when `anchor` is a file installed at `<home>/unimatrix/<file>`.

    Raises SettingsHomeError naming COORDINATOR_SETTINGS_HOME when neither resolves; never a guessed path."""
    value = (os.environ if env is None else env).get(SETTINGS_HOME_KEY, "").strip()
    if value:
        return Path(value)
    if anchor:
        parent = Path(os.path.abspath(anchor)).parent
        if parent.name == INSTALL_DIR_NAME:
            return parent.parent
    raise SettingsHomeError(f"{SETTINGS_HOME_KEY} is unset and the script is not installed under <home>/{INSTALL_DIR_NAME}/")


def spool_dir(settings_home) -> Path:
    """`<settings home>/unimatrix/router/held-spool`, the router's state directory spool."""
    return Path(settings_home) / INSTALL_DIR_NAME / ROUTER_DIR_NAME / SPOOL_DIR_NAME


def _safe_id(msg_id) -> str:
    text = str(msg_id)
    if not text or any(c in text for c in "/\\") or ".." in text:
        raise ValueError(f"unsafe held-spool message id: {text!r}")
    return text


def spool_path(settings_home, msg_id) -> Path:
    """The spool file for `msg_id`; ValueError for an id carrying a path separator or `..`."""
    return spool_dir(settings_home) / f"{_safe_id(msg_id)}{RECORD_SUFFIX}"


def append(settings_home, record: HeldRecord) -> Path:
    """Write `record` atomically under the spool and return its path; a reader never sees a partial row."""
    target = spool_path(settings_home, record.msg_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            json.dump(record.to_row(), fh)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target


def has_pending(settings_home) -> bool:
    """True when the spool holds at least one unclaimed row; one directory scan, no file read."""
    try:
        with os.scandir(spool_dir(settings_home)) as entries:
            return any(e.name.endswith(RECORD_SUFFIX) for e in entries)
    except OSError:
        return False


def pending_paths(settings_home) -> list[Path]:
    """Snapshot the unclaimed row paths with one scan and no row reads."""
    try:
        with os.scandir(spool_dir(settings_home)) as entries:
            return [Path(e.path) for e in entries if e.name.endswith(RECORD_SUFFIX)]
    except OSError:
        return []


def claim(settings_home, *, thread_id=None, peer=None, paths: list[Path] | None = None) -> list[HeldRecord]:
    """Claim every pending row whose `thread_id` equals `thread_id` or whose `peer` equals `peer`, oldest first; a row lacking the `peer` field is left unclaimed, and a row is never aged out.

    Pass a pending_paths snapshot to reuse the caller's scan.

    invariant: a row is claimed by one `os.replace` to `<id>.hooked`; a concurrent claimer whose replace fails skips it, so a row is returned to at most one caller. The router later sees `<id>.hooked` and records the delivery."""
    if not thread_id and not peer:
        return []
    # invariant: the hook server sets CODEX_THREAD_ID to the calling thread; a subagent's thread never claims its parent's mail.
    caller = os.environ.get("CODEX_THREAD_ID", "").strip()
    if thread_id and caller and caller != thread_id:
        return []
    if paths is None:
        paths = pending_paths(settings_home)
    mine = []
    for path in paths:
        try:
            record = HeldRecord.from_row(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
        if record is None or not record.peer:
            continue
        if not ((thread_id and record.thread_id == thread_id) or (peer and record.peer == peer)):
            continue
        try:
            os.replace(path, path.with_suffix(HOOKED_SUFFIX))
        except OSError:
            continue
        mine.append(record)
    mine.sort(key=lambda r: r.received)
    return mine


def render_context(records) -> str:
    """The additionalContext text for `records`; empty string for none."""
    n = len(records)
    if not n:
        return ""
    parts = [f"[{n} Unimatrix message{'s' if n != 1 else ''} arrived mid-turn; oldest first]"]
    for i, r in enumerate(records, 1):
        when = time.strftime("%H:%M:%S", time.localtime(r.received or time.time()))
        parts.append(f"--- {i}/{n} from {r.sender} at {when} ---\n{r.text}")
    return "\n\n".join(parts)
