"""codex_held_spool -- the held-message spool a Codex PostToolUse or UserPromptSubmit hook drains.

The router (and the bridge) append one record per message that must not cost a queued turn; the
hook drain claims them. Stdlib-only and spawn-free so it runs inside the 3 s hook budget.

Row states, each `<id>` plus a suffix: `.json` pending; `.claimed` taken by a hook whose answer is not yet
written; `.hooked` the answer was written (the router records the delivery from it); `.flushed` in Codex's
native queue, not claimable; `.handed` taken by the router for a send reply.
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
CLAIMED_SUFFIX = ".claimed"
HOOKED_SUFFIX = ".hooked"
HANDED_SUFFIX = ".handed"
CLAIM_STALE_S = 120.0


class SettingsHomeError(RuntimeError):
    """The settings home cannot be resolved; the message names the key."""


@dataclass(frozen=True)
class HeldRecord:
    """One held message: `msg_id`, `sender`, `text`, `thread_id` (the Codex thread/session it is for), `peer` (the router peer name, or None) and `received` (epoch seconds).

    `client_message_id` is the native queue entry carrying the text, and `reported_at` the epoch second the sender was told it is unread; both stay out of the row while unset."""

    msg_id: str
    sender: str
    text: str
    thread_id: str | None = None
    peer: str | None = None
    received: float = 0.0
    client_message_id: str | None = None
    reported_at: float | None = None

    def to_row(self) -> dict:
        """The on-disk row; `id` (not `msg_id`) matches the router's existing held-spool rows."""
        row = {"id": self.msg_id, "sender": self.sender, "text": self.text, "thread_id": self.thread_id,
               "peer": self.peer, "received": self.received or time.time()}
        if self.client_message_id:
            row["client_message_id"] = self.client_message_id
        if self.reported_at is not None:
            row["reported_at"] = self.reported_at
        return row

    @classmethod
    def from_row(cls, row) -> "HeldRecord | None":
        """The record for a spool row, or None when `row` lacks a string id or text."""
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not isinstance(row.get("text"), str):
            return None
        received = row.get("received")
        return cls(msg_id=row["id"], sender=str(row.get("sender") or ""), text=row["text"],
                   thread_id=row["thread_id"] if isinstance(row.get("thread_id"), str) else None,
                   peer=row["peer"] if isinstance(row.get("peer"), str) else None,
                   received=float(received) if isinstance(received, (int, float)) else 0.0,
                   client_message_id=row["client_message_id"] if isinstance(row.get("client_message_id"), str) and row["client_message_id"] else None,
                   reported_at=float(row["reported_at"]) if isinstance(row.get("reported_at"), (int, float)) else None)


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

    invariant: a row is claimed by one rename to `<id>.claimed`; a concurrent claimer whose rename fails skips it, so a row is returned to at most one caller. A claimed row is not yet read: the caller writes its answer, then settle()s the ids (`.hooked`, which the router records as a delivery) or release()s them (`.json`, claimable again)."""
    if not thread_id and not peer:
        return []
    # invariant: the hook server sets CODEX_THREAD_ID to the calling thread; a subagent's thread never claims its parent's mail.
    caller = os.environ.get("CODEX_THREAD_ID", "").strip()
    if thread_id and caller and caller != thread_id:
        return []
    if release_stale(settings_home) or paths is None:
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
        # invariant: stamp before the rename, so a `.claimed` row never carries the older `.json` mtime that release_stale() would read as an abandoned claim.
        try:
            os.utime(path)
        except OSError:
            continue
        if not _move(path, CLAIMED_SUFFIX):
            continue
        mine.append(record)
    mine.sort(key=lambda r: r.received)
    return mine


def _move(path: Path, suffix: str) -> bool:
    """Rename the spool row `path` to the same id under `suffix`; False when the source is gone or the rename fails."""
    dst = path.with_suffix(suffix)
    try:
        os.replace(path, dst)
    except OSError:
        return False
    return True


def settle(settings_home, msg_ids) -> list[str]:
    """Turn each `<id>.claimed` into `<id>.hooked` once the hook answer carrying its text is written; the ids actually settled.

    An id whose `.claimed` row is gone (released or reaped by the router) is skipped, never recreated."""
    base = spool_dir(settings_home)
    return [m for m in msg_ids if _move(base / f"{_safe_id(m)}{CLAIMED_SUFFIX}", HOOKED_SUFFIX)]


def release(settings_home, msg_ids) -> list[str]:
    """Turn each `<id>.claimed` back into the pending `<id>.json` when the hook answer was not written; the ids actually released."""
    base = spool_dir(settings_home)
    return [m for m in msg_ids if _move(base / f"{_safe_id(m)}{CLAIMED_SUFFIX}", RECORD_SUFFIX)]


def release_stale(settings_home, max_age_s: float = CLAIM_STALE_S, now: float | None = None) -> list[str]:
    """Release every `<id>.claimed` untouched for over `max_age_s` back to `<id>.json`; the ids released.

    A hook killed between claim and settle leaves its row claimed; claim() stamps the row's mtime, so age is time since the claim."""
    base = spool_dir(settings_home)
    cutoff = (time.time() if now is None else now) - max_age_s
    released = []
    try:
        with os.scandir(base) as entries:
            stale = [e for e in entries if e.name.endswith(CLAIMED_SUFFIX) and e.stat().st_mtime < cutoff]
    except OSError:
        return released
    for entry in stale:
        if _move(Path(entry.path), RECORD_SUFFIX):
            released.append(entry.name[: -len(CLAIMED_SUFFIX)])
    return released


def render_context(records) -> str:
    """The additionalContext text for `records`; empty string for none. A message not received today is headed with its date."""
    n = len(records)
    if not n:
        return ""
    parts = [f"[{n} Unimatrix message{'s' if n != 1 else ''} arrived while you were away or mid-turn; oldest first]"]
    today = time.localtime()[:3]
    for i, r in enumerate(records, 1):
        sent = time.localtime(r.received or time.time())
        when = time.strftime("%H:%M:%S" if sent[:3] == today else "%Y-%m-%d %H:%M:%S", sent)
        parts.append(f"--- {i}/{n} from {r.sender} at {when} ---\n{r.text}")
    return "\n\n".join(parts)
