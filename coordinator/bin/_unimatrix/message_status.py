"""Spawn-free, read-only outcome lookup of one message id or wire digest over every sender route.

Sources are plain file reads: the Vibe spool and drained journal, deliveries.jsonl (relay and mirror
legs) and codex-outcomes.jsonl (router Codex edges). The furthest proven state wins.
"""
import json
import os
from pathlib import Path

from _unimatrix import delivery_reason, journal, paths
from _unimatrix.adapters import vibe

CODEX_OUTCOMES = "codex-outcomes.jsonl"
DELIVERIES = "deliveries.jsonl"
NO_NATIVE_RECEIPT = "returned no native receipt"
SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"

RANK = {"consumed": 4, "delivered": 3, "enqueued": 2, "not delivered": 1, "unknown": 0}
CODEX_EVENT_STATE = {
    "enqueued": "enqueued", "held": "enqueued", "injected": "delivered",
    "harvested": "consumed", "failed": "not delivered",
}


def delivery_home() -> Path:
    """The settings home a delivery leg resolves: $COORDINATOR_SETTINGS_HOME (blank ignored), else the default home; never raises."""
    env = os.environ.get(SETTINGS_HOME_KEY)
    return paths.settings_home_for(env if env and env.strip() else None, Path.home())


def codex_outcomes_path(settings_home=None) -> Path:
    """`<settings home>/unimatrix/codex-outcomes.jsonl`, the router's Codex outcome journal."""
    return paths.state_dir(settings_home if settings_home is not None else delivery_home()) / CODEX_OUTCOMES


def deliveries_path(settings_home=None) -> Path:
    """`<settings home>/unimatrix/deliveries.jsonl`, the relay and bridge delivery journal."""
    return paths.state_dir(settings_home if settings_home is not None else delivery_home()) / DELIVERIES


def enqueue_state(outcome) -> str:
    """`enqueued`, `not enqueued` or `unknown` for whether the receiver took the message, from the bridge's row.

    No row, a failed row flagged unconfirmed (the ssh leg broke after the write may have happened), or a
    failed row whose far router found no native receipt in the leg's reply (the leg may have taken it), is
    `unknown`; any other failed row is a refusal or a pre-write failure, so `not enqueued`."""
    if outcome is None:
        return "unknown"
    if outcome.get("ok"):
        return "enqueued"
    error = str(outcome.get("error", ""))
    if NO_NATIVE_RECEIPT in error or delivery_reason.delivery_unconfirmed(
        error, marked=bool(outcome.get("unconfirmed")), legacy_relay=True,
    ):
        return "unknown"
    return "not enqueued"


def _rows(path, needle) -> list:
    """Parsed dict rows of a bounded journal whose line mentions `needle`; unreadable or torn lines are skipped."""
    token = needle.encode("utf-8")
    out = []
    try:
        with Path(path).open("rb") as handle:
            lines = handle.readlines()[-2 * journal.KEEP:]
    except OSError:
        return out
    for line in lines:
        if token not in line and b"\\" not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _vibe_candidates(key, home) -> list:
    status = vibe.message_status(key, home)
    if status.get("state") == "drained":
        where = vibe.journal_path(status["session"], home)
        return [("consumed", "vibe", f"{where} (drained)", status)]
    if status.get("state") == "queued":
        where = vibe.spool_path(status["session"], home)
        return [("enqueued", "vibe", f"{where} (queued)", status)]
    return []


def _relay_state(row) -> tuple:
    if row.get("side") == "mirror-out" and row.get("ok") is not False:
        return "enqueued", "mirror-out"
    if row.get("ok"):
        if row.get("injected") and row.get("reached_session"):
            return "delivered", "injected"
        return "enqueued", "queued"
    if enqueue_state(row) == "not enqueued":
        return "not delivered", "failed"
    return "unknown", "failed"


def _relay_candidates(key, home) -> list:
    path = deliveries_path(home)
    found = []
    for row in _rows(path, key):
        if row.get("msg_id") != key and row.get("digest") != key:
            continue
        state, kind = _relay_state(row)
        found.append((state, "relay", f"{path} ({kind})", row))
    return found


def _codex_candidates(key, home) -> list:
    path = codex_outcomes_path(home)
    found = []
    for row in _rows(path, key):
        state = CODEX_EVENT_STATE.get(row.get("event"))
        if row.get("msg_id") == key and state:
            found.append((state, "codex", f"{path} ({row['event']})", row))
    return found


def lookup(key, settings_home=None) -> dict:
    """Furthest proven state of the message id or wire digest `key`, read from files only.

    Returns {"state": enqueued|delivered|consumed|not delivered|unknown, "route": vibe|relay|codex|None,
    "evidence": "<path> (<row kind>)" or None, "detail": {...}}. Rank consumed > delivered > enqueued >
    not delivered > unknown; within a rank the latest row is cited. Absence is `unknown`, never `not delivered`."""
    unknown = {"state": "unknown", "route": None, "evidence": None, "detail": {}}
    if not isinstance(key, str) or not key.strip():
        return unknown
    key = key.strip()
    home = Path(settings_home) if settings_home is not None else delivery_home()
    best = None
    for source in (_vibe_candidates, _relay_candidates, _codex_candidates):
        try:
            candidates = source(key, home)
        except OSError:
            continue
        for state, route, evidence, detail in candidates:
            if best is None or RANK[state] >= RANK[best[0]]:
                best = (state, route, evidence, detail)
    if best is None:
        return unknown
    return {"state": best[0], "route": best[1], "evidence": best[2], "detail": dict(best[3])}
