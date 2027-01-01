"""Spawn-free, read-only outcome lookup of one message id or wire digest over every sender route.

Sources are plain file reads: the receiver-written seen.jsonl, the Vibe spool and drained journal,
deliveries.jsonl (relay and mirror legs), codex-outcomes.jsonl (router Codex edges) and Muse custody
files. Remote outcomes supersede local router acceptance; Muse model input and inbox reads
require correlated receiver receipts.
"""

from __future__ import annotations
import json
import os
import time
from pathlib import Path

from _unimatrix import delivery_reason, journal, observed_state, paths
from _unimatrix.adapters import grok, vibe

GROK_MSG_ID_LEN = 32  # a Grok pending file is named `<uuid4 hex>.json`

CODEX_OUTCOMES = "codex-outcomes.jsonl"
DELIVERIES = "deliveries.jsonl"
AFTER_ACK_OUTCOMES = "after-ack-outcomes.jsonl"
FAR_CONFIRM_PENDING = "far-confirm-pending"  # deliveries.jsonl `kind` of an unconfirmed far send awaiting its far receipt
FAR_CONFIRM_RESOLVED = "far-confirm-resolved"  # `kind` of the row that settles it: `outcome` confirmed or failed
NO_NATIVE_RECEIPT = "returned no native receipt"
SETTINGS_HOME_KEY = "COORDINATOR_SETTINGS_HOME"

RANK = observed_state.RANK
CODEX_EVENT_STATE = {
    "enqueued": "queued", "held": "queued", "injected": "queued", "woken": "queued",
    "harvested": "replied", "replied": "replied", "failed": "not_handed", "delivered-hook": "queued",
}

ROUTER_LOG = "unimatrix-peer-router.log"
ROUTER_LOG_TAIL_BYTES = 8 * 1024 * 1024  # a --status read looks back this far, never at the whole log
ROUTER_SENT_EVENT = "SENT"  # `<ts> SENT <peer> -> <to> <msg_id>`: the router posted the frame; the msg id is the last token, not parts[3]
ROUTER_LOG_EVENT_STATE = {"HANDED-ON-SEND": "handed", "INJECTED": "queued", "HARVESTED": "queued"}
ROUTER_DELIVERED_EVENTS = ("INJECTED", "HARVESTED")  # router-log events that prove the peer received the text; `describe` reads them delivered, never `not seen`

AGED_PREFIX = "inflight-aged"  # router AGED_OUTCOME: a held row carrying it is pending past the age bound, not a failure
LATE_PREFIX = "queued-late"  # router LATE_OUTCOME: an echo row carrying it landed after the age bound
HOLDER_GONE_OUTCOME = "holder-gone"  # router HOLDER_GONE_OUTCOME: a `held` row carrying it (and `since`, epoch seconds) means the receiver's holder process is gone and the message waits for its return
HELD_EXPIRED_RESTART = "held-expired-router-restart"  # router HELD_EXPIRED_RESTART: a `failed` row carrying it closes a message a prior router left held, its text lost
HELD_EXPIRED_DORMANT = "held-expired-dormant"  # invariant: written only on the `failed` row of a dormant-thread hold that expired unread
CODEX_STAGE_WORDS = {  # `{peer}` is filled by describe from the row's peer; only `lost` and `expired` say lost
    "expired": "held by a router that restarted and its text was lost; reported expired at the leg's next turn, never delivered",
    "expired-dormant": "expired: {peer} took no turn within the hold; never read, re-send it with --resend",
    "lost": "lost: the router failed to deliver it and it will not arrive",
    "enqueued": "waiting for {peer}'s next turn, handed to the Codex app-server queue, no echo yet",
    "held": "waiting for {peer}'s next turn, held at the router behind an earlier Codex item, no echo yet",
    "gone": "receiver gone since {since}; will deliver on return",
    "aged": "waiting for {peer}'s next turn, pending past the router's age bound, no echo yet; not a failure, a later echo moves it on",
    "woken": "the router woke {peer} to take it, no echo yet",
    "echoed": "echoed into the Codex session at the leg's turn",
    "late": "echoed into the Codex session at a later turn, after the router's age bound",
    "drained": "drained by {peer}'s hook into the model's turn, the receiver's own receipt not yet observed",
    "harvested-not-forwarded": "the peer answered but its reply was not forwarded to you",
}

CUSTODY_QUEUED = "queued"
CUSTODY_IN_MODEL = "in-model"
CUSTODY_STRANDED = "stranded"
CUSTODY_CLAIMED = "claimed"
LEGACY_CUSTODY = ("delivered",)
MUSE_CUSTODY_STATES = (CUSTODY_QUEUED, CUSTODY_IN_MODEL, CUSTODY_STRANDED, CUSTODY_CLAIMED, *LEGACY_CUSTODY)
MUSE_RECEIPT_RANK = {observed_state.MUSE_HANDED_TO_ADAPTER: 1,
                     observed_state.MUSE_INBOX_READ: 2, observed_state.MUSE_SHOWN_TO_MODEL: 3}


def read_custody_state(name) -> str:
    """The custody state a directory name denotes: a LEGACY_CUSTODY name reads as CUSTODY_IN_MODEL (alias), any other name is returned unchanged."""
    return CUSTODY_IN_MODEL if name in LEGACY_CUSTODY else name


def delivery_home() -> Path:
    """The settings home a delivery leg resolves: $COORDINATOR_SETTINGS_HOME (blank ignored), else the default home; never raises."""
    env = os.environ.get(SETTINGS_HOME_KEY)
    return paths.settings_home_for(env if env and env.strip() else None, Path.home())


def codex_outcomes_path(settings_home=None) -> Path:
    """`<settings home>/unimatrix/codex-outcomes.jsonl`, the router's Codex outcome journal."""
    return paths.state_dir(settings_home if settings_home is not None else delivery_home()) / CODEX_OUTCOMES


def after_ack_outcomes_path(settings_home=None) -> Path:
    """`<settings home>/unimatrix/after-ack-outcomes.jsonl`, the router's journal of native-discovery turns that ran after it acked the sender."""
    return paths.state_dir(settings_home if settings_home is not None else delivery_home()) / AFTER_ACK_OUTCOMES


def deliveries_path(settings_home=None) -> Path:
    """`<settings home>/unimatrix/deliveries.jsonl`, the relay and bridge delivery journal."""
    return paths.state_dir(settings_home if settings_home is not None else delivery_home()) / DELIVERIES


def enqueue_state(outcome) -> str:
    """`handed`, `not_handed` or `unknown` (an `observed_state.STATES` member) for whether the router or relay took the message, from the bridge's row.

    No row, a failed row flagged unconfirmed (the ssh leg broke after the write may have happened), or a
    failed row whose far router found no native receipt in the leg's reply (the leg may have taken it), is
    `unknown`; any other failed row is a refusal or a pre-write failure, so `not_handed`. An ok row
    marked unconfirmed (a mirror-socket write, which no far relay acked) is `unknown` too."""
    if outcome is None:
        return "unknown"
    if outcome.get("ok"):
        return "unknown" if outcome.get("unconfirmed") is True else "handed"
    error = str(outcome.get("error", ""))
    if NO_NATIVE_RECEIPT in error or delivery_reason.delivery_unconfirmed(
        error, marked=bool(outcome.get("unconfirmed")), legacy_relay=True,
    ):
        return "unknown"
    return "not_handed"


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
    """trap: a drained journal row is `queued`, not `seen`: `vibe.drain` journals before its caller puts the text in the model's turn."""
    status = vibe.message_status(key, home)
    if status.get("state") == "drained":
        where = vibe.journal_path(status["session"], home)
        return [("queued", "vibe", f"{where} (drained)", status)]
    if status.get("state") == "queued":
        where = vibe.spool_path(status["session"], home)
        return [("queued", "vibe", f"{where} (queued)", status)]
    return []


def _agy_candidates(key, home) -> list:
    """An Agy message in `<state dir>/agy-legs/*.receipts.jsonl` is `seen`; one still in `*.queue.jsonl`, `*.queue.claimed.*` or `*.doorbell/<id>.msg` is `queued`."""
    state_dir = paths.state_dir(home) / "agy-legs"
    if not state_dir.is_dir():
        return []
    found = []
    token = key.encode("utf-8")
    for rpath in sorted(state_dir.glob("*.receipts.jsonl")):
        try:
            raw = rpath.read_bytes()
        except OSError:
            continue
        if token not in raw and b"\\" not in raw:
            continue
        for line in raw.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("id") == key:
                found.append(("seen", "agy", f"{rpath} (seen)", row))
    for pattern in ("*.queue.jsonl", "*.queue.claimed.*"):
        for qpath in sorted(state_dir.glob(pattern)):
            try:
                raw = qpath.read_bytes()
            except OSError:
                continue
            if token not in raw and b"\\" not in raw:
                continue
            for line in raw.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("id") == key:
                    found.append(("queued", "agy", f"{qpath} (queued)", row))
    if "/" not in key and "\\" not in key and key not in (".", ".."):
        for dmsg in sorted(state_dir.glob(f"*.doorbell/{key}.msg")):
            if dmsg.is_file():
                found.append(("queued", "agy", f"{dmsg} (queued)", {"id": key}))
    return found


def _grok_candidates(key, home) -> list:
    """A Grok message still in `<grok home>/unimatrix-inbox/*/pending/<id>.json` is `queued`: no turn has carried it yet.

    Only a 32-hex id is looked up. invariant: the pending file is deleted once a turn carrying it has started, and the
    seen.jsonl row outranks a leftover file, so this never reads a proven message as pending."""
    if len(key) != GROK_MSG_ID_LEN or any(char not in "0123456789abcdef" for char in key):
        return []
    found = []
    for path in sorted((grok.grok_home() / "unimatrix-inbox").glob(f"*/pending/{key}.json")):
        record = grok._read_json(path)
        if not isinstance(record, dict) or record.get("role") != "agent":
            continue
        queued = record.get("queued_at")
        detail = {"msg_id": key, "session_id": path.parent.parent.name, "sender": record.get("sender"),
                  "queued_at": None if isinstance(queued, bool) or not isinstance(queued, (int, float)) else queued}
        found.append(("queued", "grok", f"{path} (pending)", detail))
    return found


def _age_words(seconds) -> str:
    seconds = max(0, int(seconds))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"


def _seen_candidates(key, home) -> list:
    path = observed_state.seen_path(home)
    rows = observed_state.seen_rows(key, home)
    found = [("seen", str(row.get("family") or "unknown"), f"{path} (seen)", row)
             for row in rows if row.get("family") != "muse"]
    muse_rows = [row for row in rows if row.get("family") == "muse"]
    if not muse_rows:
        return found
    custody = muse_custody(key, home)
    destination = {}
    if custody:
        try:
            destination = json.loads(Path(custody["path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return found
        if not isinstance(destination, dict) or destination.get("id", key) != key:
            return found
    session, generation = destination.get("session"), destination.get("generation")
    if "generation" in destination and not all(isinstance(value, str) and value.strip()
                                               for value in (session, generation)):
        return found
    if custody and not generation:
        pid, start = destination.get("pid"), destination.get("proc_start")
        if type(pid) is int and pid > 0 and isinstance(start, str) and start.strip():
            generation = f"pid={pid};start={start}"
    can_correlate = not custody or (destination.get("id") == key and bool(generation))
    if can_correlate and not (session and generation):
        # A unique receiver handoff identifies reaped or legacy custody.
        handoffs = {(row["session"], row["generation"]) for row in muse_rows
                    if row.get("generation") and row["stage"] == observed_state.MUSE_HANDED_TO_ADAPTER
                    and (not session or row["session"] == session)
                    and (not generation or row["generation"] == generation)}
        if len(handoffs) == 1:
            session, generation = handoffs.pop()
    correlated = (observed_state.seen_rows(key, home, session=session, generation=generation)
                  if can_correlate and isinstance(session, str) and session
                  and isinstance(generation, str) and generation else [])
    for row in correlated:
        if row.get("family") != "muse":
            continue
        stage = row["stage"]
        state = "queued" if stage == observed_state.MUSE_HANDED_TO_ADAPTER else "seen"
        found.append((state, "muse", f"{path} ({stage})", row))
    for row in muse_rows:
        if not row.get("generation") and (not session or row["session"] == session):
            found.append(("queued", "muse", f"{path} (legacy handoff)", row))
    return found


def _relay_state(row) -> tuple:
    """invariant: a relay or bridge row is never above `queued`; a `seen` or `replied` in its `observed` key is ignored and the row is inferred from ok/side."""
    if row.get("ok") is False and row.get("unconfirmed") is True:
        return "unknown", "failed"
    if row.get("ok") is True and row.get("unconfirmed") is True:
        return "unknown", "unconfirmed"
    observed = row.get("observed")
    if observed in ("handed", "queued", "not_handed", "unknown"):
        return observed, "observed"
    if row.get("side") == "mirror-out" and row.get("ok") is not False:
        return "handed", "mirror-out"
    if row.get("ok"):
        return "handed", "injected" if row.get("injected") and row.get("reached_session") else "queued"
    if enqueue_state(row) == "not_handed":
        return "not_handed", "failed"
    return "unknown", "failed"


def far_confirm_rows(key, home) -> tuple:
    """`(pending, resolved)`: the latest far-confirmation rows in deliveries.jsonl for the message id or wire digest `key`, None for an absent one.

    `unimatrix-send.py` writes the pending row when a far send printed `unconfirmed:` and the resolved row (`outcome` `confirmed` or `failed`) when `--status` settles it."""
    path = deliveries_path(home)
    found = {FAR_CONFIRM_PENDING: None, FAR_CONFIRM_RESOLVED: None}
    for row in _rows(path, key):
        if row.get("kind") in found and key in (row.get("msg_id"), row.get("wire_digest")):
            found[row["kind"]] = row
    return found[FAR_CONFIRM_PENDING], found[FAR_CONFIRM_RESOLVED]


def _far_confirm_candidates(key, home) -> list:
    pending, resolved = far_confirm_rows(key, home)
    path = deliveries_path(home)
    if resolved and resolved.get("outcome") in ("confirmed", "failed"):
        state = "queued" if resolved["outcome"] == "confirmed" else "not_handed"
        return [(state, "far-confirm", f"{path} ({FAR_CONFIRM_RESOLVED})", resolved)]
    if pending:
        return [("unknown", "far-confirm", f"{path} ({FAR_CONFIRM_PENDING})", pending)]
    return []


def _relay_candidates(key, home) -> list:
    path = deliveries_path(home)
    rows = [row for row in _rows(path, key) if row.get("kind") not in (FAR_CONFIRM_PENDING, FAR_CONFIRM_RESOLVED)]
    exact = [row for row in rows if row.get("msg_id") == key]
    matches = exact
    if not exact and len(key) == 64 and all(char in "0123456789abcdef" for char in key):
        matches = [row for row in rows if row.get("digest") == key]
    found = []
    for row in matches:
        state, kind = _relay_state(row)
        found.append((state, "relay", f"{path} ({kind})", row))
    return found


def _codex_candidates(key, home) -> list:
    path = codex_outcomes_path(home)
    found = []
    for row in _rows(path, key):
        state = CODEX_EVENT_STATE.get(row.get("event"))
        if row.get("event") == "harvested" and row.get("forwarded") is False:
            state = "queued"  # a sender-side harvest whose reply never reached the sender is not a receiver reply
        if row.get("msg_id") == key and state:
            found.append((state, "codex", f"{path} ({row['event']})", row))
    return found


def _after_ack_candidates(key, home) -> list:
    path = after_ack_outcomes_path(home)
    found = []
    for row in _rows(path, key):
        if row.get("msg_id") != key:
            continue
        if row.get("event") == "turn-ok":
            found.append(("handed", "after-ack", f"{path} (turn-ok)", row))
        elif row.get("event") == "turn-failed":
            found.append(("not_handed", "after-ack", f"{path} (turn-failed)", row))
    return found


def router_log_path(settings_home=None) -> Path:
    """`<settings home>/unimatrix/router/unimatrix-peer-router.log`, the router's plain-text event log."""
    return paths.state_dir(settings_home if settings_home is not None else delivery_home()) / "router" / ROUTER_LOG


def _router_log_tail(path) -> bytes:
    """The last ROUTER_LOG_TAIL_BYTES of the router log, cut to whole lines; b"" when unreadable. Never reads the whole file."""
    with Path(path).open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - ROUTER_LOG_TAIL_BYTES)
        handle.seek(start)
        data = handle.read()
    if start:
        data = data.partition(b"\n")[2]  # the first line is cut mid-way
    return data


def _router_log_candidates(key, home) -> list:
    """Delivery events the router logged for `key` in the log's tail window: HANDED-ON-SEND is `handed`, INJECTED and HARVESTED are `queued`.

    invariant: HARVESTED is `queued`, not `replied`: the log line does not say whether the reply reached the sender; only a codex-outcomes `harvested` row does."""
    path = router_log_path(home)
    token = key.encode("utf-8")
    found = []
    try:
        data = _router_log_tail(path)
    except OSError:
        return found
    for line in data.split(b"\n"):
        if token not in line:
            continue
        text = line.decode("utf-8", "replace")
        tokens = text.split()
        if len(tokens) == 6 and tokens[1] == ROUTER_SENT_EVENT and tokens[3] == "->" and tokens[5] == key:
            found.append(("handed", "router-log", f"{path} ({ROUTER_SENT_EVENT})",
                          {"event": ROUTER_SENT_EVENT, "peer": tokens[2], "to": tokens[4], "msg_id": key, "at": tokens[0]}))
            continue
        parts = text.split(None, 4)
        if len(parts) < 4:
            continue
        state = ROUTER_LOG_EVENT_STATE.get(parts[1])
        if state and key in parts[3].split(","):
            found.append((state, "router-log", f"{path} ({parts[1]})", {"event": parts[1], "peer": parts[2], "msg_id": key, "at": parts[0]}))
    return found


def muse_custody(msg_id, settings_home=None) -> "dict | None":
    """`{"state": queued|claimed|in-model|stranded, "path": <custody file>}` for a Muse message id on this box, else None.

    Reads `<state dir>/muse-legs/custody/<msg_id>.<state>`; `delivered` reads as the historical `in-model` alias.
    Neither alias establishes model input.
    A state outside MUSE_CUSTODY_STATES (`retired`) is not reported. Furthest state wins when two files exist."""
    if not isinstance(msg_id, str) or not msg_id.strip() or "/" in msg_id or "\\" in msg_id or msg_id.strip() in (".", ".."):
        return None
    home = Path(settings_home) if settings_home is not None else delivery_home()
    base = paths.state_dir(home) / "muse-legs" / "custody"
    order = (CUSTODY_QUEUED, CUSTODY_STRANDED, CUSTODY_CLAIMED, CUSTODY_IN_MODEL)
    best = None
    for name in MUSE_CUSTODY_STATES:
        path = base / f"{msg_id.strip()}.{name}"
        if path.is_file():
            state = read_custody_state(name)
            if best is None or order.index(state) > order.index(best["state"]):
                best = {"state": state, "path": str(path)}
    return best


def _muse_candidates(key, home) -> list:
    found = muse_custody(key, home)
    if found is None:
        return []
    state = "queued"
    if found["state"] == CUSTODY_STRANDED:
        state = "not_handed"
    elif found["state"] == CUSTODY_IN_MODEL:
        found["stage"] = observed_state.MUSE_HANDED_TO_ADAPTER
        found["msg_id"] = key
    return [(state, "muse", f"{found['path']} ({found['state']})", found)]


def codex_stage(row) -> "str | None":
    """The `CODEX_STAGE_WORDS` key a router-written `codex-outcomes.jsonl` row denotes (`enqueued`, `held`, `aged`, `echoed`, `late`, `expired`, `expired-dormant`), else None for a row with no Codex event (a seen.jsonl row, a relay row).

    `failed` with outcome HELD_EXPIRED_RESTART is `expired`, with HELD_EXPIRED_DORMANT `expired-dormant`, any other `failed` is `lost`, all under `not_handed`;
    `harvested` with `forwarded: false` is `harvested-not-forwarded`, under `queued`.

    invariant: a stage is evidence over an unchanged `observed_state` state; no Codex event is above `queued` except a forwarded or unmarked `harvested` (replied)."""
    if not isinstance(row, dict):
        return None
    event, outcome = row.get("event"), str(row.get("outcome") or "")
    if event == "harvested":
        return "harvested-not-forwarded" if row.get("forwarded") is False else None
    if event == "failed":
        if outcome == HELD_EXPIRED_DORMANT:
            return "expired-dormant"
        return "expired" if outcome == HELD_EXPIRED_RESTART else "lost"
    if event == "delivered-hook":
        return "drained"
    if event == "woken":
        return "woken"
    if event == "held":
        if outcome == HOLDER_GONE_OUTCOME:
            return "gone"
        return "aged" if outcome.startswith(AGED_PREFIX) else "held"
    if event == "injected":
        return "late" if outcome.startswith(LATE_PREFIX) else "echoed"
    return "enqueued" if event == "enqueued" else None


def describe(result) -> str:
    """The sender-facing words for a `lookup` result: a far-box `handed` reads `handed to <box>, seen not observable from this box`, a local `handed` reads `handed to a session on this box, seen not observable`, any other state its `observed_state.render` words.

    A Codex-route `queued` or `not_handed` result appends its `CODEX_STAGE_WORDS` stage after a colon, so queued, handed, aged, echoed and expired rows read differently."""
    state = result.get("state", "unknown")
    detail = result.get("detail") or {}
    if result.get("route") == "muse":
        stage = detail.get("stage")
        words = {
            observed_state.MUSE_HANDED_TO_ADAPTER: "handed to Muse adapter; model visibility unknown",
            observed_state.MUSE_SHOWN_TO_MODEL: "shown to model",
            observed_state.MUSE_INBOX_READ: "read from Muse inbox; model visibility unknown",
        }.get(stage)
        if words:
            return f"{words} (msg_id {detail['msg_id']})" if detail.get("msg_id") else words
        if state == "queued" and detail.get("state") == CUSTODY_CLAIMED:
            return "Muse adapter claim pending; model visibility unknown"
        if state == "queued":
            return "queued, not seen; Muse receiver observation unknown"
    if result.get("route") == "far-confirm":
        box = detail.get("box") or "the far box"
        if detail.get("outcome") == "confirmed":
            return (f"handed to {box}: the far relay enqueued it (receipt matches wire digest {detail.get('wire_digest')}); "
                    "no app receipt, seen not observable from this box")
        if detail.get("outcome") == "failed":
            return (f"failed: not enqueued on {box}: no far receipt matched wire digest {detail.get('wire_digest')} "
                    f"within {detail.get('deadline')}s of the send")
        return f"delivery unconfirmed: no far receipt from {box} yet for wire digest {detail.get('wire_digest')}"
    if state == "handed" and result.get("far_box"):
        return f"handed to {result['far_box']}, seen not observable from this box, no app receipt"
    if state == "unknown" and detail.get("unconfirmed") is True:
        return "delivery unconfirmed"
    if result.get("remote_outcome"):
        if state == "not_handed":
            return "undelivered"
        if state == "unknown":
            return "delivery unconfirmed"
    if state == "not_handed" and detail.get("side") == "router-folded":
        return f"undelivered: {detail.get('error') or 'no live inbox for ' + str(detail.get('target'))}"
    if result.get("route") == "after-ack":
        who = f"{detail.get('vendor')} {detail.get('target')}"
        if state == "not_handed":
            return f"not handed: the turn to {who} failed after the router acked: {detail.get('error')}"
        if state == "handed":
            if detail.get("vendor") == "muse":
                return f"handed to Muse queue for {detail.get('target')}; receiver observation unknown"
            return f"delivered to {who}, seen not observable"
    if state == "handed" and result.get("route") == "router-log" and detail.get("event") == ROUTER_SENT_EVENT:
        return f"pending recipient confirmation for {detail.get('to')} after acceptance by the router (SENT)"
    if state == "handed" and detail.get("side") == "router-sent":
        return "pending recipient confirmation after local router acceptance"
    if state == "handed":
        return "handed to a session on this box, seen not observable"
    if state == "queued" and result.get("route") == "router-log" and detail.get("event") in ROUTER_DELIVERED_EVENTS:
        return f"delivered to {detail.get('peer') or 'the target'} by the router ({detail['event']}), seen not observable from this box"
    if state == "queued" and result.get("route") == "grok":
        queued = detail.get("queued_at")
        age = time.time() - queued if isinstance(queued, (int, float)) else 0
        if age < grok.SHOWN_BOUND_S:
            return "waiting, not shown yet"
        return (f"waiting: no turn has carried it in {_age_words(age)}; "
                "still pending, tried again at the session's next turn")
    if state == "seen" and result.get("route") == "grok":
        return "shown: a turn carried it to the session"
    base = observed_state.render(state, result.get("route"))
    stage = codex_stage(result.get("detail")) if state in ("queued", "not_handed") and result.get("route") == "codex" else None
    client_id = detail.get("client_message_id") if result.get("route") == "codex" else None
    witness = f" (app-server client message id {client_id})" if client_id else ""
    if not stage:
        return f"{base}{witness}"
    peer = detail.get("peer") or "the target"
    since = detail.get("since")
    since_text = time.strftime("%H:%M:%S", time.localtime(since)) if isinstance(since, (int, float)) else "an unrecorded time"
    return f"{base}: {CODEX_STAGE_WORDS[stage].format(peer=peer, since=since_text)}{witness}"


def lookup(key, settings_home=None) -> dict:
    """Furthest proven state of the message id or wire digest `key`, read from files only.

    Returns {"state": <observed_state.STATES member>, "route": vibe|relay|codex|muse|<seen row family>|None,
    "evidence": "<path> (<row kind>)" or None, "detail": {...}, "far_box": <box name> or None}. Rank
    replied > seen > queued > handed > not_handed > unknown; within a rank the latest row is cited.
    `seen` only from a receiver receipt, including exact Muse model or inbox evidence; `replied` only from a Codex
    `harvested` event. A `handed` row a bridge wrote for a far box sets `far_box`. Absence is `unknown`.
    When present, `far_attempts` lists the latest outcome per recorded attempt in first-seen order.
    `local_acceptance` cites independent router evidence for the message. An explicit SSH failure
    can have an unrecorded destination (`box` is None)."""
    unknown = {"state": "unknown", "route": None, "evidence": None, "detail": {}, "far_box": None}
    if not isinstance(key, str) or not key.strip():
        return unknown
    key = key.strip()
    home = Path(settings_home) if settings_home is not None else delivery_home()
    best = None
    local_acceptance = None
    far_attempts = {}
    for source in (_seen_candidates, _agy_candidates, _vibe_candidates, _grok_candidates, _relay_candidates, _far_confirm_candidates, _codex_candidates, _muse_candidates, _after_ack_candidates, _router_log_candidates):
        try:
            candidates = source(key, home)
        except OSError:
            continue
        for state, route, evidence, detail in candidates:
            local_handoff = state == "handed" and (
                    (route == "router-log" and detail.get("event") == ROUTER_SENT_EVENT)
                    or (route == "relay" and detail.get("ok") is True
                        and (detail.get("side") == "router-sent" or detail.get("transport") == "local")))
            if local_handoff:
                local_acceptance = evidence
            box = detail.get("box")
            known_box = isinstance(box, str) and box not in ("", "unknown")
            transport = detail.get("transport")
            # SSH identifies the far leg even when a failure row has no destination.
            ssh_failure = transport == "ssh" and detail.get("ok") is False
            mirror = detail.get("side") == "mirror-out"
            bridge = (detail.get("side") is None and transport in ("ssh", "tunnel", "socket")
                      and (known_box or ssh_failure)
                      and (detail.get("observed") in ("handed", "queued", "not_handed", "unknown")
                           or detail.get("unconfirmed") is True))
            unconfirmed_ok = state == "unknown" and detail.get("ok") is True and detail.get("unconfirmed") is True
            if (route == "relay" and detail.get("msg_id") == key and (mirror or bridge)
                    and (unconfirmed_ok or detail.get("ok") is (state in ("handed", "queued")))):
                attempt_id = detail.get("attempt_id")
                attempt_key = attempt_id if isinstance(attempt_id, str) and attempt_id else len(far_attempts)
                far_attempts[attempt_key] = (
                    (state, route, evidence, detail),
                    {"state": state, "box": box if known_box else None, "transport": transport or "mirror-out",
                     "error": detail.get("error"), "evidence": evidence, "attempt_id": attempt_id},
                )
                continue
            if local_handoff and best and best[0] == "not_handed" and best[1] in ("after-ack", "codex"):
                continue
            if (route == "codex" and best and best[1] == "codex" and best[0] == state
                    and codex_stage(best[3]) == "woken" and codex_stage(detail) in ("enqueued", "held", "aged")):
                continue  # a later held or aged row never masks the wake; only an echo supersedes it
            if best and RANK[state] == RANK[best[0]]:
                rank = MUSE_RECEIPT_RANK.get(detail.get("stage"), 0) if route == "muse" else 0
                previous = MUSE_RECEIPT_RANK.get(best[3].get("stage"), 0) if best[1] == "muse" else 0
                if rank < previous or (rank == previous and route == best[1] == "muse"
                                       and best[3].get("generation") and not detail.get("generation")):
                    continue
            if best is None or RANK[state] >= RANK[best[0]] or (
                    route == "after-ack" and state == "not_handed" and RANK[best[0]] <= RANK["handed"]) or (
                    route == "codex" and codex_stage(detail) in ("expired", "expired-dormant") and RANK[best[0]] <= RANK["queued"]):
                best = (state, route, evidence, detail)
    remote_outcome = False
    if far_attempts:
        # A refusal on a separate attempt cannot settle an earlier uncertain write.
        outcome, _ = max(reversed(far_attempts.values()),
                         key=lambda entry: (entry[0][0] != "not_handed", RANK[entry[0][0]]))
        # A queue or receipt on another route is stronger than a sender-side transport result.
        if best is None or (RANK[best[0]] <= RANK["handed"] and best[1] not in ("after-ack", "codex")):
            best = outcome
            remote_outcome = True
    if best is None:
        return unknown
    detail = dict(best[3])
    far_box = (detail.get("box") if best[0] == "handed" and best[1] == "relay" and detail.get("side") not in ("relay-in", "router-sent")
               and detail.get("transport") != "local" else None)
    result = {"state": best[0], "route": best[1], "evidence": best[2], "detail": detail, "far_box": far_box}
    if far_attempts:
        result["far_attempts"] = [attempt for _, attempt in far_attempts.values()]
        result["remote_outcome"] = remote_outcome
        if local_acceptance:
            result["local_acceptance"] = local_acceptance
    return result


_DELIVERED_CODEX_STAGES = ("echoed", "late", "drained", "harvested-not-forwarded")


def _delivered(result) -> bool:
    state, route, detail = result.get("state"), result.get("route"), result.get("detail") or {}
    if route == "muse":
        return detail.get("stage") in (observed_state.MUSE_SHOWN_TO_MODEL, observed_state.MUSE_INBOX_READ)
    if state in ("seen", "replied"):
        return True
    if route == "codex":
        return codex_stage(detail) in _DELIVERED_CODEX_STAGES
    if route == "router-log":
        return detail.get("event") in (*ROUTER_DELIVERED_EVENTS, "HANDED-ON-SEND")
    if route == "after-ack":
        return state == "handed" and detail.get("vendor") != "muse"
    if route == "vibe":
        return detail.get("state") == "drained"
    return False


def delivery_verdict(key, settings_home=None) -> tuple:
    """`(verdict, result)` for message id `key`: verdict is `delivered`, `lost` or `pending`; `result` is the `lookup` result that decided it.

    `lost` is a `not_handed` result, or a Codex journal whose last row for `key` is a plain `failed`.
    Everything unproven (`unknown`, router `SENT`, Codex held, aged, gone, enqueued, woken,
    Muse queue or adapter handoff awaiting model or inbox evidence) is `pending`.

    invariant: `lookup` ranks `not_handed` below `queued`, so a `held` row hides a later plain `failed`; this reads the Codex journal to see it."""
    result = lookup(key, settings_home)
    if _delivered(result):
        return "delivered", result
    if result.get("state") == "not_handed":
        return "lost", result
    if result.get("route") == "muse":
        return "pending", result
    home = Path(settings_home) if settings_home is not None else delivery_home()
    try:
        candidates = _codex_candidates(str(key).strip(), home)
    except OSError:
        candidates = []
    if candidates and candidates[-1][3].get("event") == "failed":
        state, route, evidence, detail = candidates[-1]
        return "lost", {"state": state, "route": route, "evidence": evidence, "detail": dict(detail), "far_box": None}
    return "pending", result
