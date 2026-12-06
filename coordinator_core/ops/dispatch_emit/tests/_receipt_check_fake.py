"""Shared helper giving a faked dispatch.emit reply the engine's `receipt_verdict` (MATCH, for the reply's own path)."""

from __future__ import annotations

_FAKE_SHA = "0" * 64

RECEIPT_MATCH_FAKE_JS = (
    "function _withReceipt(reply) {\n"
    "  if (reply === null || typeof reply !== 'object' || typeof reply.path !== 'string' || !reply.path) return reply;\n"
    "  if (reply.receipt_verdict) return reply;\n"
    f"  return Object.assign({{}}, reply, {{ receipt_verdict: {{ path: reply.path, sha256: '{_FAKE_SHA}', verdict: 'MATCH' }} }});\n"
    "}\n"
)


def with_receipt(reply: dict) -> dict:
    """Return `reply` carrying a MATCH `receipt_verdict` for its own path; a reply with no path is returned unchanged."""
    path = reply.get("path")
    if not isinstance(path, str) or not path or "receipt_verdict" in reply:
        return reply
    return {**reply, "receipt_verdict": {"path": path, "sha256": _FAKE_SHA, "verdict": "MATCH"}}
