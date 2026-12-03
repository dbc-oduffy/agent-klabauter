"""Read the unlanded-ask notice ledger and recover legacy sizing references."""

from __future__ import annotations

import json
import re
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

def recover_sizing(root: Path, run_id: str) -> str | None:
    """Recover a dated sizing by the ask key or by an exact registered ask."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.session.record_homes import home_rel

    match = re.fullmatch(r"ask-(\d{4})(\d{2})(\d{2})T\d{6}-([0-9a-f]{6})", run_id)
    if match is None:
        return None
    year, month, day, key = match.groups()
    home = root / home_rel("sizings")
    prefix = f"{year}-{month}-{day}-"
    files = [path for folder in (home, home / f"{year}-{month}") for path in folder.glob(f"{prefix}*.yaml")]
    keyed = [path for path in files if path.stem.endswith(f"-{key}")]
    if keyed:
        return keyed[0].relative_to(root).as_posix() if len(keyed) == 1 else None
    if len(files) > 64:
        return None

    def read(path: Path) -> str:
        try:
            with path.open(encoding="utf-8") as stream:
                text = stream.read(65537)
                return text if len(text) <= 65536 else ""
        except (OSError, UnicodeError):
            return ""

    run = record_dir(root, run_id)
    ask = (read(run / "ask.md") or read(run / "relayed-ask.md")).strip()
    witness = re.search(r"[\w -]{16,}", ask)
    if witness is None:
        return None
    from yaml import YAMLError, safe_load

    matches = []
    for path in files:
        text = read(path)
        if witness.group()[:24] not in text:
            continue
        try:
            sizing = safe_load(text)
        except YAMLError:
            continue
        if not isinstance(sizing, dict):
            continue
        register = sizing.get("requirement_register")
        rows = register.get("rows") if isinstance(register, dict) else None
        sources = [row.get("source_text") for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
        if ask == sizing.get("intent") or ask in sources:
            matches.append(path)
    return matches[0].relative_to(root).as_posix() if len(matches) == 1 else None
