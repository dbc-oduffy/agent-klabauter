"""Output tokens reported by the provider processes of one workflow fire."""
from __future__ import annotations

import threading


def _count(value) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def output_tokens(receipt: dict) -> int | None:
    """Return the output tokens a process receipt reports, or None when they are unknown."""
    if not isinstance(receipt, dict) or receipt.get("usage_incomplete") is True:
        return None
    events = receipt.get("usage_events")
    if not events:
        return _count(receipt.get("envelope_output_tokens"))
    if not isinstance(events, list):
        return None
    counts = [_count(event.get("output_tokens")) if isinstance(event, dict) else None for event in events]
    if any(count is None for count in counts):
        return None
    # Codex completion events carry the thread's lifetime counters.
    total = counts[-1] if receipt.get("backend") == "codex" else sum(counts)
    # A failed Mistral run exports zero counters, so its zero is not a measurement.
    return None if total == 0 and receipt.get("backend") == "mistral" else total


class BudgetLedger:
    """Thread-safe record of one fire's processes, keyed uniquely per process.

    An entry that is spawned and not yet settled is in flight and does not make the spend unknown;
    close() turns any such entry into an unknown.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self._known: dict[str, int] = {}
        self._unknown: dict[str, str] = {}

    def spawned(self, key: str) -> None:
        with self._lock:
            self._in_flight.add(key)

    def settled(self, key: str, output_tokens: int | None, reason: str | None = None) -> None:
        """Close one entry; a figure that is not a non-negative int records an unknown."""
        count = _count(output_tokens)
        with self._lock:
            self._in_flight.discard(key)
            if count is None:
                self._known.pop(key, None)
                self._unknown[key] = reason or "provider reported no usage"
            else:
                self._unknown.pop(key, None)
                self._known[key] = count

    def close(self) -> None:
        """Record every entry still in flight as unknown."""
        with self._lock:
            for key in self._in_flight:
                self._unknown[key] = "still running when the fire ended"
            self._in_flight.clear()

    def snapshot(self) -> dict:
        """Return {"spent", "known_output_tokens", "unknown"}; spent is None while any entry is unknown."""
        with self._lock:
            known = sum(self._known.values())
            unknown = [{"key": key, "reason": reason} for key, reason in self._unknown.items()]
        return {"spent": None if unknown else known, "known_output_tokens": known, "unknown": unknown}
