"""Observed-state vocabulary and receiver-written receipts.

`seen` is claimed only from a row a receiver's own drain appended to `<settings home>/unimatrix/seen.jsonl`;
a router, relay, bridge or Codex event is at most `handed` or `queued`. Stdlib-only; imports no adapter.
Muse receipts distinguish adapter handoff, witnessed model input and explicit inbox read.
"""

from __future__ import annotations
import json
import os
import time
from pathlib import Path

from _unimatrix import paths

STATES = ("unknown", "not_handed", "handed", "queued", "seen", "replied")
RANK = {state: index for index, state in enumerate(STATES)}

SEEN = "seen.jsonl"
SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"
NO_RECEIPT_FAMILIES = frozenset({"claude", "codex"})

MAX_FIELD = 256
TAIL_BYTES = 1 << 20
MUSE_HANDED_TO_ADAPTER = "handed-to-adapter"
MUSE_SHOWN_TO_MODEL = "shown-to-model"
MUSE_INBOX_READ = "inbox-read"
MUSE_STAGES = (MUSE_HANDED_TO_ADAPTER, MUSE_SHOWN_TO_MODEL, MUSE_INBOX_READ)

_WORDS = {
    "replied": "replied",
    "seen": "seen at hook",
    "queued": "queued, not seen",
    "handed": "handed to",
    "not_handed": "not handed",
    "unknown": "unknown",
}


def render(state, family=None) -> str:
    """The sender-facing words for `state` (a STATES member); raises ValueError on any other state.

    `queued` for a family in NO_RECEIPT_FAMILIES, which has no receiver drain proven to write a seen
    receipt, carries `(no receiver receipt for this family)`; every other state renders unchanged."""
    words = _WORDS.get(state)
    if words is None:
        raise ValueError(f"unknown observed state: {state!r}")
    if state == "queued" and family in NO_RECEIPT_FAMILIES:
        return f"{words} (no receiver receipt for this family)"
    return words


def _home(settings_home) -> "str | Path":
    if settings_home is not None:
        return settings_home
    env = os.environ.get(SETTINGS_HOME_KEY)
    return paths.settings_home_for(env if env and env.strip() else None, Path.home())


def seen_path(settings_home=None) -> Path:
    """`<settings home>/unimatrix/seen.jsonl`, the receiver-written seen receipts on this box."""
    return paths.state_dir(_home(settings_home)) / SEEN


def write_seen(msg_id, family, session, settings_home=None) -> bool:
    """Append one seen receipt row for `msg_id`; True when written, False on any failure. Never raises.

    One O_APPEND write of one complete JSON line under 4 KiB, no lock and no spawn, so concurrent
    receiver drains never tear a row; fields are clipped to MAX_FIELD characters.
    An untyped Muse row establishes hook handoff only."""
    try:
        row = {"msg_id": str(msg_id)[:MAX_FIELD], "family": str(family)[:MAX_FIELD],
               "session": str(session)[:MAX_FIELD], "at": time.time()}
        return _append(row, settings_home)
    except Exception:
        return False


def _receipt_identity(value) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_FIELD:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def write_muse_receipt(msg_id, session, generation, stage, settings_home=None) -> bool:
    """Append a receiver-observed Muse stage for an exact destination generation.

    Call only from the receiving adapter after the named action. Model input must be
    positively witnessed; hook output and transport acceptance establish no model receipt.
    The opaque generation must identify the session's current process incarnation.
    Repeated observations are idempotent on read. Invalid identities are rejected, never clipped.
    """
    if stage not in MUSE_STAGES or not all(map(_receipt_identity, (msg_id, session, generation))):
        return False
    row = {"msg_id": msg_id, "family": "muse", "session": session, "generation": generation,
           "stage": stage, "at": time.time()}
    return _append(row, settings_home, typed=True)


def _append(row, settings_home, *, typed=False) -> bool:
    try:
        path = seen_path(settings_home)
        data = (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")
        if typed:
            # A separator object invalidates even a prior JSON row missing only its newline.
            data = b"{}\n" + data
            if len(data) >= 4096:
                return False
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(path, flags, 0o600)
        except FileNotFoundError:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, flags, 0o600)
        try:
            return os.write(fd, data) == len(data)
        finally:
            os.close(fd)
    except Exception:
        return False


def seen_rows(msg_id, settings_home=None, *, session=None, generation=None) -> list:
    """Receipt rows for `msg_id`, oldest first, read from the last TAIL_BYTES of the local seen.jsonl.

    Optional session and generation filters require exact matches. Legacy Muse rows
    establish handoff without a generation. Typed Muse stages are returned once per
    destination generation and stage; non-Muse rows retain their original shape and order.
    Missing files, malformed rows and incomplete appends yield no evidence.
    """
    key = str(msg_id)
    token = key.encode("utf-8", errors="surrogatepass")
    out = []
    muse_observations = set()
    try:
        with seen_path(settings_home).open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            start = max(0, size - TAIL_BYTES)
            partial = False
            if start:
                handle.seek(start - 1)
                partial = handle.read(1) != b"\n"
            handle.seek(start)
            lines = handle.read(TAIL_BYTES).split(b"\n")[:-1]
        if partial:
            lines = lines[1:]
    except Exception:
        return out
    for line in lines:
        if token not in line and b"\\" not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("msg_id") != key:
            continue
        if row.get("family") == "muse":
            if not _receipt_identity(row.get("session")):
                continue
            if "stage" not in row:
                row["stage"] = MUSE_HANDED_TO_ADAPTER
                row.pop("generation", None)
            else:
                at = row.get("at")
                if (row["stage"] not in MUSE_STAGES or not _receipt_identity(row.get("generation"))
                        or not _receipt_identity(row["msg_id"])
                        or isinstance(at, bool) or not isinstance(at, (int, float)) or not 0 < at < float("inf")):
                    continue
            observation = (row["session"], row.get("generation"), row["stage"])
            if observation in muse_observations:
                continue
            muse_observations.add(observation)
        if session is not None and row.get("session") != session:
            continue
        if generation is not None and row.get("generation") != generation:
            continue
        out.append(row)
    return out
