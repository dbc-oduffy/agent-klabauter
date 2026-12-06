"""Lean owner-field extraction from a fire receipt without a full JSON decode.

Pure Python, host-independent. Reads the layout `fire._write_record` emits
(`json.dumps(record, indent=2, sort_keys=True)`): top-level keys sit alone on a
line indented exactly two spaces, and a JSON string can never contain a raw
newline, so a `\\n  "key": ` line start is a top-level key.
"""
from __future__ import annotations

import json

OWNER_KEYS = (
    "executor", "caller_session_id", "fire_id", "run_id", "state",
    "registration_generation", "started_at",
)


def owner_fields(raw: bytes) -> dict | None:
    """Return the owner-selection keys present at the receipt's top level.

    A key absent from the receipt is absent from the result; a key whose value
    is null maps to None. Returns None on any doubt (not the expected layout,
    duplicate key line, nested value for an owner key, undecodable token) so
    the caller takes `fire._read_record`.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.startswith("{\n") or not text.rstrip().endswith("\n}"):
        return None
    out: dict = {}
    for key in OWNER_KEYS:
        marker = f'\n  "{key}": '
        at = text.find(marker)
        if at < 0:
            continue
        if text.find(marker, at + 1) >= 0:
            return None
        start = at + len(marker)
        end = text.find("\n", start)
        if end < 0:
            return None
        token = text[start:end]
        if token.endswith(","):
            token = token[:-1]
        if not token or token[0] in "{[":
            return None
        try:
            out[key] = json.loads(token)
        except ValueError:
            return None
        if isinstance(out[key], (dict, list)):
            return None
    return out
