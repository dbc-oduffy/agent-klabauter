"""Stdlib reader of the unlanded-ask notice ledger: one json read, no git, no process probe, no spawn."""

from __future__ import annotations

import json
from pathlib import Path

STATE_DIR = ".coordinator-local/unlanded-ask"
STATE_FILE = "state.json"

_KEEP = ("run", "cause", "ended", "call", "ses", "own", "line")


def open_asks(root: Path) -> list[dict]:
    """Return one entry per ask stem whose newest notified run is not settled and whose stem no landed commit names,
    oldest `ended` first (the tick records landed stems under `landed`).

    Each entry carries `stem` (first `|` segment of the notified key), `run`, `cause`, `ended`, `call`
    and, when present, `ses`, `own`, `line`. A missing, unreadable or malformed ledger yields [].
    """
    try:
        state = json.loads((Path(root) / STATE_DIR / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(state, dict):
        return []
    notified = state.get("notified")
    settled = state.get("settled")
    if not isinstance(notified, dict):
        return []
    if not isinstance(settled, dict):
        settled = {}
    landed = state.get("landed")
    if not isinstance(landed, dict):
        landed = {}
    newest: dict[str, dict] = {}
    for key, value in notified.items():
        if not isinstance(key, str) or not isinstance(value, dict):
            continue
        stem = key.split("|", 1)[0]
        ended = value.get("ended")
        if not stem or isinstance(ended, bool) or not isinstance(ended, (int, float)):
            continue
        held = newest.get(stem)
        if held is None or ended > held["ended"]:
            entry = {k: value[k] for k in _KEEP if k in value}
            entry["stem"] = stem
            newest[stem] = entry
    asks = [e for e in newest.values() if e["stem"] not in landed and e.get("run") not in settled]
    asks.sort(key=lambda e: e["ended"])
    return asks
