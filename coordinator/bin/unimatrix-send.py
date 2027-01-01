#!/usr/bin/env python3
"""Send a message to another agent through the unimatrix peer router.

For Codex and agy peers: an agent's message in is answered with this command out, addressed to
the sender, never with plain text to the human at the keyboard.

    unimatrix-send.py --to <peer-name> 'Reviewed the plan: two issues, ...'
    unimatrix-send.py --list
    unimatrix-send.py --gem
    unimatrix-send.py --status <msg-id>
    unimatrix-send.py --inbox

The sender is identified from the shell this runs in: CODEX_THREAD_ID (Codex),
ANTIGRAVITY_CONVERSATION_ID (agy), the enrolled Muse shell owner, VIBE_SESSION_ID,
CLAUDE_SESSION_ID / CLAUDE_CODE_SESSION_ID, or GROK_SESSION_ID.
Vibe and Grok can also identify the session by its registry PID in the shell's ancestry.
The router maps the session to its roster name and stamps the frame with
that name and its box, so nothing is signed by hand. Reads no token and puts no credential in argv.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import sys
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from os import _Environ
    from types import ModuleType

HERE = Path(__file__).resolve().parent
# Must match the refusal text built in unimatrix-peer-router.py `_native_receipt`.
NO_NATIVE_RECEIPT = "returned no native receipt"


def _router() -> "ModuleType":
    spec = importlib.util.spec_from_file_location("unimatrix_peer_router", HERE / "unimatrix-peer-router.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


_SIBLINGS: dict = {}


def _sibling(filename, modname) -> "ModuleType":
    """The sibling script `filename`, executed once per process."""
    m = _SIBLINGS.get((filename, modname))
    if m is None:
        spec = importlib.util.spec_from_file_location(modname, HERE / filename)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _SIBLINGS[(filename, modname)] = m
    return m


def _windows():
    return os.name == "nt"


_READS = None  # path -> parsed session file, held only while one listing is built


def _session_file(roster, path) -> object:
    """The parsed session file at `path`; None when unreadable or not JSON."""
    if _READS is not None and path in _READS:
        return _READS[path]
    try:
        d = roster.read_session_json(path)
    except (OSError, ValueError) as e:
        if getattr(e, "winerror", None) in (32, 33):
            print(f"unimatrix-send: sessions file {path} stayed locked, skipped", file=sys.stderr)
        d = None
    if _READS is not None:
        _READS[path] = d
    return d


def _session_entries() -> list:
    """Live session entries (dicts) from the sessions dir; no router, so it works on every OS."""
    roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
    sess, out = roster.sessions_dir(), []
    try:
        files = sorted(os.listdir(sess))
    except OSError:
        return out
    for f in files:
        if not f.endswith(".json"):
            continue
        d = _session_file(roster, os.path.join(sess, f))
        if (isinstance(d, dict) and isinstance(d.get("name"), str) and isinstance(d.get("pid"), int)
                and roster.pid_alive(d["pid"])):
            out.append(d)
    return out


# Longer than the bridge's one far leg (`unimatrix-bridge.py :: _ssh_relay` runs with timeout=30): the
# bridge writes its deliveries row only after that leg, so a shorter wait reports a cold leg as undelivered.
RELAY_SETTLE_SECONDS = 35
# external-constraint: a cold far leg (ssh connect up to 10s, one bridge leg of 30s, retried on a jittery link)
# can enqueue at the far relay several minutes after the send; `--status` calls an unmatched receipt `failed`
# only this long after the pending row's `started`. Distinct from RELAY_SETTLE_SECONDS, which bounds the send's own wait.
FAR_CONFIRM_DEADLINE_SECONDS = 300
FAR_RECEIPTS_QUERY_SECONDS = 45  # external-constraint: the far `receipts` verb takes 3-7s over the LAN link; ssh may add a redial
# A mirror row may lack its host (`unimatrixRemote`) yet still carry the far-socket field or a box label.
_MIRROR_FIELDS = ("unimatrixRemote", "macSocketPath", "unimatrixMirror")


def _core_module(subname):
    bin_dir = os.path.dirname(os.path.abspath(__file__))
    if "_unimatrix" not in sys.modules and os.path.isdir(os.path.join(bin_dir, "_unimatrix")):
        if bin_dir not in sys.path:
            sys.path.insert(0, bin_dir)
    import importlib
    return importlib.import_module(f"_unimatrix.{subname}")


def _in_typed_box(typed, candidate) -> bool:
    """False only when `typed` carries a box suffix and `candidate` names a different box; unsuffixed names always pass."""
    typed_label = typed.partition(".")[2] if isinstance(typed, str) else ""
    cand_label = candidate.partition(".")[2] if isinstance(candidate, str) else ""
    if not typed_label or not cand_label:
        return True
    box_id = _core_module("paths").box_id
    return box_id(cand_label) == box_id(typed_label)


def _mirror_name(name, entries=None) -> str:
    """The live mirror entry's own name when `name` is that name or its far name, else ''.

    trap: the bridge keys its deliveries.jsonl row on the mirror's own name, never the bare far name.
    trap: `unimatrixBox` is the box label every local session carries; it marks a mirror only beside `unimatrixFarName`.
    `entries` is a prior `_session_entries()` snapshot; None reads the sessions dir now."""
    contract = _core_module("protocol")
    live = list(_session_entries() if entries is None else entries)

    def _is_mirror(entry) -> bool:
        return any(entry.get(f) for f in _MIRROR_FIELDS) or bool(entry.get("unimatrixBox") and entry.get("unimatrixFarName"))

    # A live local session of this exact name is the delivery. A far mirror that
    # also lists the bare name must not turn that send into a far-ack wait.
    if any(e.get("name") == name and not _is_mirror(e) for e in live):
        return ""
    mirrors = [e for e in live if _is_mirror(e)]
    typed_label = name.partition(".")[2]
    if typed_label:
        # invariant: an explicit box suffix pins the lookup to that box; a mirror named for another box never answers it.
        mirrors = [e for e in mirrors if _in_typed_box(name, e.get("name"))]
    exact = next((e["name"] for e in mirrors if name in contract.mirror_addresses(e)), "")
    if exact:
        return exact
    # A from= address differs from the live route only by case or the `-lan` label; more than one fold match stays a miss.
    if any(e.get("name") == name for e in live):
        return ""
    folded = name.casefold()
    names = {e["name"] for e in mirrors
             if any(isinstance(a, str) and a.casefold() == folded for a in contract.mirror_addresses(e))}
    return next(iter(names)) if len(names) == 1 else ""


def _launcher() -> str:
    """The sender command name a reach hint prints, from the invoked launcher's basename (`sys.argv[0]`): the `.exe` form on Windows, the native basename elsewhere; the script name when argv[0] is not a unimatrix-send launcher."""
    base = Path(sys.argv[0] if sys.argv else "").name
    if not Path(base).stem.startswith("unimatrix-send"):
        base = "unimatrix-send.py"
    return Path(base).stem + ".exe" if _windows() else base


def _live_target(cands) -> str:
    """The `--to` target of the single live candidate; '' when it carries neither an address nor a name."""
    c = cands[0] if len(cands) == 1 else {}
    return str(c.get("address") or c.get("name") or "").strip()


def _print_gem() -> int:
    """`--gem`: print the live Group EM holder and the send command that reaches it; 1 unless exactly one holder is live.

    A live record with no usable address or name is a vacant seat: no blank `--to` command is printed."""
    found = _core_module("gem_holder").resolve(_session_entries())
    state, cands = found["state"], found["candidates"]
    target = _live_target(cands) if state == "live" else ""
    if target:
        c = cands[0]
        print(f"G-EM: {c['name'] or target} (box {c['box'] or 'unknown'}, {c['evidence']})")
        print(f"reach: {_launcher()} --to {target} '<message>'")
        return 0
    if state == "ambiguous":
        print("G-EM ambiguous: several live sessions hold the seat: "
              + ", ".join(f"{c['address'] or c['name']} (box {c['box'] or 'unknown'}, {c['evidence']})" for c in cands)
              + f"; address one with {_launcher()} --to <name> '<message>'", file=sys.stderr)
    elif state == "unknown" and cands:
        c = cands[0]
        print(f"G-EM unknown: recorded holder {c['name'] or 'unnamed'} (box {c['box'] or 'unknown'}), {c['reason']}"
              + (f"; try {_launcher()} --to {c['address']} '<message>'" if c["address"].strip() else ""), file=sys.stderr)
    elif state == "unknown":
        print("G-EM unknown: the holder record could not be read and no live session is named group-em-*; "
              f"check {_launcher()} --list", file=sys.stderr)
    else:  # "vacant", or a live record with no usable address
        print("G-EM vacant: no live G-EM; no live session holds the seat", file=sys.stderr)
    return 1


def relay_outcome(name, since, receipt, wait=None, sleep=time.sleep, now=time.monotonic) -> "dict | None":
    """Match a mirror receipt to its message ID or a legacy bridge's full wire digest."""
    msg_id, digest = receipt.get("msg_id"), receipt.get("wire_digest")
    if not msg_id and not digest:
        return None
    roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
    path = roster.delivery_settings_home() / "unimatrix" / "deliveries.jsonl"
    deadline = now() + (RELAY_SETTLE_SECONDS if wait is None else wait)
    pushed = {name, name.partition(".")[0]}
    identifiers = [value for value in (msg_id, digest) if value]
    needles = ([value.encode("ascii") for value in identifiers]
               if all(isinstance(value, str) and value.isascii() for value in identifiers) else [])
    previous = None
    while True:
        matches = []
        try:
            stat = path.stat()
            snapshot = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            if snapshot != previous:
                with path.open("rb") as journal:
                    for line in journal:
                        if needles and not any(token in line for token in needles) and b"\\" not in line:
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(row, dict) or not isinstance(row.get("at"), (int, float)) or row["at"] < since:
                            continue
                        if row.get("msg_id"):
                            if row["msg_id"] != msg_id or (digest and row.get("digest") and row["digest"] != digest):
                                continue
                        elif not digest or row.get("digest") != digest:
                            continue
                        if row.get("side") == "mirror-out" and row.get("reached") in pushed:
                            matches.append({**row, "transport": "push"})
                        elif isinstance(row.get("target"), str) and row["target"].startswith(f"{name} (pid "):
                            matches.append(row)
                previous = snapshot
        except OSError:
            pass
        if matches:
            return next((row for row in matches if not row.get("ok")), matches[-1])
        if now() >= deadline:
            return None
        sleep(0.25)


def _far_receipts(remote, ref, since) -> "list | None":
    """The far relay's `receipts <ref> <since>` rows over the roster's own ssh channel to `remote`; None when the query cannot run or its reply is not `{"ok": true, "rows": [...]}`."""
    try:
        roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
        key = roster.default_key()
        roster.ensure_key_loaded(key)
        channel = roster._box_mux().for_remote(remote, key=key, direct=True, mux_options=lambda h: roster.mux_options(h, key),
                                               extra=["-o", "ConnectTimeout=10"])
        done = channel.run(f"receipts {shlex.quote(str(ref))} {since:.0f}", timeout=FAR_RECEIPTS_QUERY_SECONDS)
        if done.returncode:
            return None
        reply = json.loads(done.stdout)
    except Exception:  # fail closed: a query that cannot run leaves the send unconfirmed
        return None
    rows = reply.get("rows") if isinstance(reply, dict) and reply.get("ok") is True else None
    return rows if isinstance(rows, list) else None


def _journal_far_confirm(row) -> bool:
    """Append `row` to this box's deliveries.jsonl; False when the journal cannot be written."""
    try:
        roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
        _core_module("journal").append(_core_module("message_status").deliveries_path(roster.delivery_settings_home()), row)
        return True
    except (OSError, TimeoutError):
        return False


def _resolve_far_confirm(key) -> None:
    """Resolve a pending far-confirmation row for `key` into a resolved row, once.

    Asks the far relay only while no resolved row exists. A receipt matching the wire digest is `confirmed`;
    no match is `failed` only past FAR_CONFIRM_DEADLINE_SECONDS from the row's `started`; a query that cannot run changes nothing."""
    status = _core_module("message_status")
    roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
    pending, resolved = status.far_confirm_rows(key, roster.delivery_settings_home())
    if resolved or not pending:
        return
    started = pending.get("started")
    if not isinstance(started, (int, float)) or not pending.get("remote") or not pending.get("session_ref"):
        return
    rows = _far_receipts(pending["remote"], pending["session_ref"], started - 60)
    if rows is None:
        return
    base = {"kind": status.FAR_CONFIRM_RESOLVED, "msg_id": pending.get("msg_id"), "wire_digest": pending.get("wire_digest"),
            "box": pending.get("box"), "at": time.time()}
    match = next((r for r in rows if isinstance(r, dict) and r.get("digest") == pending.get("wire_digest")), None)
    if match is not None:
        _journal_far_confirm({**base, "outcome": "confirmed", "receipt": match})
    elif time.time() - started >= FAR_CONFIRM_DEADLINE_SECONDS:
        _journal_far_confirm({**base, "outcome": "failed", "deadline": FAR_CONFIRM_DEADLINE_SECONDS})


def _pending_far_confirm(resp, shown, to_mirror_name, started, before_send) -> bool:
    """Write the pending far-confirmation row for an unconfirmed far send; False (nothing written) when the reply lacks a msg_id or wire digest or the mirror entry lacks its far host."""
    msg_id, digest = resp.get("msg_id"), resp.get("wire_digest")
    if not (isinstance(msg_id, str) and msg_id and isinstance(digest, str) and digest):
        return False
    entry = next((e for e in [*_session_entries(), *before_send] if e.get("name") == to_mirror_name), None)
    remote = entry.get("unimatrixRemote") if entry else None
    if not isinstance(remote, str) or not remote:
        return False
    return _journal_far_confirm({
        "kind": _core_module("message_status").FAR_CONFIRM_PENDING, "msg_id": msg_id, "wire_digest": digest,
        "box": entry.get("unimatrixBox") or shown.partition(".")[2] or None, "remote": remote,
        "session_ref": shown.partition(".")[0], "started": started, "at": time.time()})


def _missing_evidence(mirror_name, receipt) -> str:
    """Which evidence the far-ack wait lacked: the reply's identifiers, or a deliveries.jsonl row for the mirror name."""
    msg_id, digest = receipt.get("msg_id"), receipt.get("wire_digest")
    if not msg_id and not digest:
        return "no receipt: the router reply carried neither a msg_id nor a wire digest to match"
    if not digest:
        return (f"no wire digest in the router reply, and no matching deliveries.jsonl row for mirror name "
                f"{mirror_name} with msg_id {msg_id}")
    return f"no matching deliveries.jsonl row for mirror name {mirror_name} with the wire digest"


def enqueue_state(outcome) -> str:
    """`handed`, `not_handed` or `unknown` for whether the receiver took the message, from the bridge's row.

    No row, a failed row flagged unconfirmed (the ssh leg broke after the write may have happened), or a
    failed row whose far router found no native receipt in the leg's reply (the leg may have taken it), is
    `unknown`; any other failed row is a refusal or a pre-write failure, so `not_handed`. An ok row
    marked unconfirmed (a mirror-socket write, which no far relay acked) is `unknown` too."""
    if outcome is None:
        return "unknown"
    if outcome.get("ok"):
        return "unknown" if outcome.get("unconfirmed") is True else "handed"
    error = str(outcome.get("error", ""))
    if NO_NATIVE_RECEIPT in error or _core_module("delivery_reason").delivery_unconfirmed(
        error, marked=bool(outcome.get("unconfirmed")), legacy_relay=True,
    ):
        return "unknown"
    return "not_handed"


def _route_note(outcome) -> str:
    """` [box <box>, transport <leg>]` from the bridge's recorded row; `[box unknown]` when an older bridge's row lacks them."""
    box = outcome.get("box")
    transport = outcome.get("transport")
    if not isinstance(box, str) or not box or not isinstance(transport, str) or not transport:
        return " [box unknown]"
    return f" [box {box}, transport {transport}]"


def _reached_note(resp) -> str:
    """` (handed to <session> on <box>)` when the router named the session it handed the message to, else ''."""
    reached = resp.get("reached")
    if not isinstance(reached, str) or not reached:
        return ""
    box = resp.get("reached_box")
    return f" (handed to {reached} on {box})" if isinstance(box, str) and box else f" (handed to {reached})"


_MUSE_ROUTE = re.compile(
    r"muse-[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?(?:\.|$)", re.IGNORECASE)


def _muse_target(resp) -> bool:
    """True when the reply carries a Muse delivery state or vendor, or names a `muse-<session uuid or 8-hex prefix>` route, so its receipt is worded by delivery state."""
    named = (resp.get("reached"), resp.get("resolved_to"))
    return (resp.get("delivery_state") is not None or resp.get("vendor") == "muse"
            or any(isinstance(n, str) and _MUSE_ROUTE.match(n) for n in named))


def _sender_line(state, peer, resp) -> str:
    """The sender line for observed `state` (an `observed_state.STATES` member) naming `peer` and the receipt's msg_id (`no msg_id` when it carries none)."""
    mid = resp.get("msg_id") if isinstance(resp, dict) else None
    mid = mid if isinstance(mid, str) and mid else "no msg_id"
    words = _core_module("observed_state").render(state)
    return f"{words} {peer}: {mid}" if state == "handed" else f"{words} for {peer}: {mid}"


def _idle_queued_line(to, resp) -> "str | None":
    """The sender line for a queued receipt whose recipient has no running turn, else None.

    Receipt keys: `idle: true` (no running turn) and `woke: {"woke": bool, "pid" | "reason"}` set by the
    adapter that queued the mail. A woken recipient reads `<Vendor> woken (pid N)`. A Grok queued receipt
    (`delivers_on: next-prompt`) reads `waiting`: a live session (no `idle` key) shows it at the end of its
    turn, and only an idle one that was not woken tells the sender to ask for a nudge. Any other idle
    recipient says it will not wake until its next turn."""
    grok_queue = resp.get("delivers_on") == "next-prompt" and not (_muse_target(resp) or _MUSE_ROUTE.match(to or ""))
    if resp.get("idle") is not True and not grok_queue:
        return None
    mid = resp.get("msg_id") if isinstance(resp.get("msg_id"), str) and resp.get("msg_id") else "awaiting consumption"
    woke = resp.get("woke") if isinstance(resp.get("woke"), dict) else {}
    if woke.get("woke") is True:
        vendor = woke.get("vendor") or resp.get("vendor") or ("Grok" if grok_queue else "Codex" if resp.get("deliver_when") else "Session")
        pid = woke.get("pid")
        return f"queued for {to}: {mid}; {str(vendor).capitalize()} woken" + (f" (pid {pid})" if pid is not None else "")
    custody = resp.get("custody") if isinstance(resp.get("custody"), str) and resp["custody"] else ""
    if grok_queue and resp.get("idle") is not True:
        words = "waiting, it will appear after the session's next tool call or when its turn ends"
    elif grok_queue:
        words = "waiting, this session is not running and was not woken (ask for a nudge)"
    else:
        words = "queued, this session will not wake until its next turn (ask for a nudge)"
    return f"queued for {to}: {mid}; {words}" + (f" [custody {custody}]" if custody else "")


def _muse_state(resp, outcome=None) -> str:
    """Return the reported transport state, without asserting receiver visibility."""
    state = resp.get("delivery_state") or (outcome or {}).get("delivery_state")
    if isinstance(state, str) and state:
        return state
    return "delivery state not reported by the receiving box"


def _muse_queue_note(resp, outcome=None) -> str:
    """Describe the receiver's reported queue condition without claiming model visibility."""
    outcome = outcome or {}
    mode = resp.get("delivers_on") or outcome.get("delivers_on")
    condition = {
        "next-boundary": "adapter handoff at the next tool-result or LLM-call boundary; model visibility unknown",
        "inbox": "pending authenticated unimatrix-send --inbox read",
        "next-prompt": "delivers on the leg's next prompt",
    }.get(mode)
    custody = resp.get("custody") or outcome.get("custody") or "not written"
    if condition is None:
        condition = "receiver boundary and model visibility unknown"
        if not (resp.get("delivery_state") or outcome.get("delivery_state")):
            condition = f"{_muse_state(resp, outcome)}; {condition}"
    return f" ({condition}; custody {custody})"


def _advisory_note(outcome) -> str:
    """` [<advisory>]` when the relay's delivery row flagged the write as unconfirmed (reader had not drained), else ''."""
    advisory = outcome.get("advisory")
    return f" [{advisory}]" if isinstance(advisory, str) and advisory else ""


def _age(seconds) -> str:
    """`45s`, `3m05s` or `1h02m` for a non-negative age in seconds."""
    s = int(max(seconds, 0))
    return f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s" if s < 3600 else f"{s // 3600}h{s % 3600 // 60:02d}m"


_LATE_OUTCOME_PREFIX = "queued-late"  # router LATE_OUTCOME (unimatrix-peer-router.py); test_unimatrix_codex_held_steer pins the match
_DELIVERED_OUTCOME_PREFIX = "delivered"  # router delivered-hook: the Codex hook drain handed it to the model; neither waiting nor lost
_WAITING_OUTCOME_PREFIXES = ("inflight-aged", "enqueued")  # router AGED_OUTCOME and the enqueued stage: pending for the peer's turn, not lost
_WAITING_OUTCOME_EXACT = "held"  # the held stage; `held-expired-router-restart` is a lost outcome and must not match


def _is_waiting(outcome) -> bool:
    """True for an outcome that is pending the peer's next turn (aged, held, enqueued); failed and expired outcomes are lost."""
    text = str(outcome or "")
    return text == _WAITING_OUTCOME_EXACT or text.startswith(_WAITING_OUTCOME_PREFIXES)


_DELIVERY_EVIDENCE_TAGS = ("INJECTED", "HANDED-ON-SEND", "HARVESTED")  # router DELIVERY_EVIDENCE: log tags that prove the peer received the text
_DELIVERED_AFTER_TIMEOUT = "delivered-after-timeout"  # router DELIVERED_LATE_OUTCOME
_HOLD_OVERDUE = "hold-overdue"  # router HOLD_OVERDUE_OUTCOME: still held, so a resend would duplicate it


def _outcomes_for(pending, callers=None) -> dict:
    """The `outcomes` of a router `codex_pending` entry with each late or aged id that has delivery evidence read as delivered, and, when `callers` names the caller's session names, only the ids whose recorded sender is one of them (an id with no recorded sender stays).

    invariant: an id with INJECTED, HANDED-ON-SEND or HARVESTED evidence is never reported late or waiting, whichever router version answered."""
    every = pending.get("outcomes") if isinstance(pending.get("outcomes"), dict) else {}
    evidence = pending.get("evidence") if isinstance(pending.get("evidence"), dict) else {}
    senders = pending.get("senders") if isinstance(pending.get("senders"), dict) else {}
    out = {}
    for k, v in every.items():
        if callers and isinstance(senders.get(k), str) and senders[k] not in callers:
            continue
        if evidence.get(k) in _DELIVERY_EVIDENCE_TAGS and str(v).startswith((_LATE_OUTCOME_PREFIX, *_WAITING_OUTCOME_PREFIXES)):
            v = _DELIVERED_AFTER_TIMEOUT
        out[k] = v
    return out


def _caller_names(req) -> "set[str]":
    """The session names a send or resend request's caller answers to: its `as_session`, else its `as` when that is a name (not the generic `cli`)."""
    names = {v for v in (req.get("as_session"),) if isinstance(v, str) and v}
    return names or {v for v in (req.get("as"),) if isinstance(v, str) and v and v != "cli"}


def held_line(to, resp, callers=None) -> str:
    """The sender's `held for` line, with the time the hold ages out when the router stated one; the peer has not read it. A reply carrying `hold_expires_at` is a dormant hold and states that expiry instead. `callers` (see `_outcomes_for`) narrows the earlier-id tail to the caller's own ids."""
    expires = resp.get("hold_expires_at")
    dormant = isinstance(expires, (int, float))
    by = None if dormant else resp.get("deliver_by")
    when = (f", not yet read; hold ages out at {time.strftime('%H:%M:%S', time.localtime(by))}"
            if isinstance(by, (int, float)) else "")
    skipped = resp.get("steer_skipped")
    if not when and isinstance(skipped, str) and skipped:
        when = f", not yet read; delivers at next turn ({skipped})"
    every = _outcomes_for(resp, callers)
    outcomes = {k: v for k, v in every.items() if not str(v).startswith((_LATE_OUTCOME_PREFIX, _DELIVERED_OUTCOME_PREFIX))}
    waiting = {k: v for k, v in outcomes.items() if _is_waiting(v)}
    lost = {k: v for k, v in outcomes.items() if not _is_waiting(v)}
    failed = (f"; {len(waiting)} earlier waiting for {to}'s next turn, not lost ({', '.join(sorted(set(waiting.values())))})"
              if waiting else "")
    failed += f"; {len(lost)} earlier not handed off ({', '.join(sorted(set(lost.values())))})" if lost else ""
    latency = resp.get("late_latency_s") or {}
    late = "".join(f"; {k} queued late, not seen ({latency[k]}s)" if k in latency else f"; {k} queued late, not seen"
                   for k, v in sorted(every.items()) if str(v).startswith(_LATE_OUTCOME_PREFIX))
    if when and not skipped:
        when += f"; stays tracked to the {_router().INFLIGHT_AGE_BOUND_S}s inflight bound, a late echo reads delivered"
    if dormant:
        when = (f", not yet read; {to} is dormant, delivered at its next turn; "
                f"hold expires {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(expires))}")
    woke = resp.get("woke") if isinstance(resp.get("woke"), dict) else {}
    waking = "waking, " if woke.get("woke") is True else ""
    mid = next((resp[k] for k in ("msg_id", "resent") if isinstance(resp.get(k), str) and resp[k]), None)
    tag = f"; msg_id {mid}" if mid else ""
    # A far box's hold states no queue counts, so none are printed for it.
    counts = (f"{resp['pending']} pending, oldest {_age(resp.get('oldest_age_s') or 0)}"
              if "pending" in resp else "this message")
    return f"{waking}held for {to}: {counts}{when}{failed}{late}{tag}"


def _undelivered(pending) -> "tuple[int, float, int]":
    """`(count, oldest age s, late count)` over every undelivered id of a router `codex_pending` entry: its pending messages plus each id whose outcome carries the late prefix (a late id's age is the router's `late_age_s`, else its `late_latency_s`)."""
    n = pending["pending"]
    oldest = float(pending.get("oldest_age_s") or 0) if n else 0.0
    ages = pending.get("late_age_s") if isinstance(pending.get("late_age_s"), dict) else {}
    latency = pending.get("late_latency_s") if isinstance(pending.get("late_latency_s"), dict) else {}
    outcomes = _outcomes_for(pending)
    late = [k for k, v in outcomes.items() if str(v).startswith(_LATE_OUTCOME_PREFIX)]
    for k in late:
        a = ages.get(k, latency.get(k))
        if isinstance(a, (int, float)) and not isinstance(a, bool):
            oldest = max(oldest, float(a))
    return n + len(late), oldest, len(late)


def _pending_cell(pending) -> str:
    """`N, oldest <age>` from a router `codex_pending` entry, counting late-queued ids; `-` when the peer is not Codex or the router sent none."""
    if not isinstance(pending, dict) or not isinstance(pending.get("pending"), int):
        return "-"
    n, oldest, _ = _undelivered(pending)
    return f"{n}, oldest {_age(oldest)}" if n else "0"


_SHOW_ROLES = False


def _claude_row_role(name, box) -> str:
    """`em`/`agent` from session_role over the registry entry (local or far mirror) that lists as `name`; `-` when no entry or no session id.

    invariant: the evidence is the entry's own sessionId and worker marks, never the session name or this process's environment."""
    entry = _claude_entry(name, box)
    sid = entry.get("sessionId")
    if not isinstance(sid, str) or not sid:
        return "-"
    role = _core_module("session_role")
    payload = {"session_id": sid, "parent_session_id": entry.get("parent_session_id"), "agent_id": entry.get("agent_id")}
    return role.classify("claude", role.evidence_for("claude", payload, {}))


def _role_cell(name, vendor, box=None) -> str:
    """`em`/`agent` from session_role: a Claude row from its registry entry (this-box or far mirror, `box` narrows the far lookup), a this-box agy row from the leg record's conversation; `-` when no host evidence is on disk."""
    if vendor == "claude":
        try:
            return _claude_row_role(name, box)
        except Exception as exc:
            print(f"unimatrix-send: role lookup failed for {name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return "-"
    if vendor != "agy":
        return "-"
    home = _sibling("unimatrix-roster.py", "unimatrix_roster_send").delivery_settings_home() / "unimatrix" / "agy-legs"
    try:
        for f in sorted(os.listdir(home)):
            if not f.endswith(".json"):
                continue
            try:
                with open(home / f, encoding="utf-8") as fh:
                    rec = json.load(fh)
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and rec.get("name") == name:
                role = _core_module("session_role")
                conv = rec.get("conversation") or f[:-len(".json")]
                return role.classify("agy", role.evidence_for("agy", {"conversationId": conv}))
    except Exception:
        return "-"
    return "-"


def _print_rows(rows) -> None:
    print("NAME\tBOX\tTHIS-BOX\tVENDOR\tSTATE\tALIVE\tPENDING" + ("\tROLE" if _SHOW_ROLES else ""))
    for name, box, this_box, vendor, state, alive, pending in rows:
        print(f"{name}\t{box}\t{this_box}\t{vendor}\t{state}\t{alive}\t{pending}"
              + (f"\t{_role_cell(name, vendor, box if box != '-' else None)}" if _SHOW_ROLES else ""))


def _agy_alive(name) -> str:
    """`yes`/`no`/`?` for the agy process behind this-box row `name`; `-` when no leg record or presence lock names it.

    Process liveness only: STATE says whether the leg can inject a turn."""
    proc = _core_module("proc")
    home = _sibling("unimatrix-roster.py", "unimatrix_roster_send").delivery_settings_home() / "unimatrix"
    try:
        files = sorted(os.listdir(home / "agy-legs"))
    except OSError:
        files = []
    for f in files:
        if not f.endswith(".json"):
            continue
        try:
            with open(home / "agy-legs" / f, encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("name") == name:
            conv = rec.get("conversation") or f[:-len(".json")]
            return {"live": "yes", "dead": "no"}.get(proc.agy_session_state(conv, rec), "?")
    try:
        locks = sorted(os.listdir(proc.agy_presence_dir()))
    except OSError:
        return "-"
    for f in locks:
        conv = f[:-len(".lock")] if f.endswith(".lock") else ""
        if conv and f"-{hashlib.sha256(conv.encode()).hexdigest()[:10]}-on-" in name:
            return "yes" if proc.agy_presence_held(conv) else "no"
    return "-"


def _agy_leg_served(name, row) -> bool:
    """True for a this-box pending agy row whose leg record is hook-active (`proc.agy_pending_served`), or whose row says so."""
    if row.get("leg_served") is True:
        return True
    proc = _core_module("proc")
    home = _sibling("unimatrix-roster.py", "unimatrix_roster_send").delivery_settings_home()
    try:
        files = sorted(os.listdir(home / "unimatrix" / "agy-legs"))
    except OSError:
        return False
    for f in files:
        if not f.endswith(".json"):
            continue
        try:
            with open(home / "unimatrix" / "agy-legs" / f, encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict) and rec.get("name") == name:
            return proc.agy_pending_served({"conversation": f[:-len(".json")], **rec}, home)
    return False


def _grok_queued_only(name, row, owner) -> bool:
    """True for a Grok row this box owns with no accepting agent-mail listener: mail queues in its inbox, not delivered live."""
    if row.get("vendor") != "grok" or row.get("this_box") is not True or row.get("box") != owner:
        return False
    return _sibling("unimatrix-roster.py", "unimatrix_roster_send").grok_name_listening(name) is False


def _far_grok_cell(name, row, owner, local, peers, entries) -> str:
    """`ready` / `queued-only` for a Grok row another box owns, from the receive state its own box stamped on the mirror entry; '' when the entry carries none.

    invariant: a far row with no stamped state is never given one."""
    if (row.get("vendor") != "grok" or row.get("this_box") is not False or row.get("mirror_only") is True
            or name in peers or owner in ("", "-", local)):
        return ""
    entry = next((e for e in entries() if e.get("name") == name), {})
    if entry.get("canReceive") is True:
        return "ready"
    if entry.get("canReceive") is False and entry.get("receiveReason") == "no_listener":
        return "queued-only"
    return ""


def _held_overdue_cell(pending) -> str:
    """`mid-turn/held, oldest <age>` for a router `codex_pending` entry with pending > 0 whose `deliver_by` has passed; empty otherwise."""
    if not isinstance(pending, dict) or not isinstance(pending.get("pending"), int):
        return ""
    n, oldest, late = _undelivered(pending)
    by = pending.get("deliver_by")
    overdue = (pending["pending"] > 0 and isinstance(by, (int, float)) and not isinstance(by, bool)
               and by < time.time())
    return f"mid-turn/held, oldest {_age(oldest)}" if n > 0 and (late or overdue) else ""


MUSE_STATE_NOTE = ("muse queue: enrolled root steering hands off at the next tool-result or LLM-call boundary, without "
                   "interrupting tools; model visibility requires exact receiver evidence. "
                   "Poll mode holds mail for unimatrix-send --inbox from the authenticated current Muse root; "
                   "pending mail is read once and explicit inbox read is a separate receipt. "
                   "A remote Muse row's boundary may be unverified.")

LEGEND = ("STATE ready: the router holds the peer's leg and queues the text to its spool or turn hook, read at "
          "the peer's next turn; mid-turn/held, oldest <age>: a Codex peer mid-turn whose held messages are past "
          "the router's delivery bound, not a delivery break, the text lands at the start of its next turn; queued-only: a Grok session with no listener, mail waits in its inbox; "
          "session: a registered Claude session reached over its own socket as a next-priority "
          "user message. ALIVE yes is liveness the send path verifies now on this box; seen <n>s: a far row the "
          "bridge's roster poll saw on its own box n seconds ago; unknown: no such evidence, "
          "never a read receipt; unverified: a far "
          "Mistral row with no fresh origin liveness stamp, or a cached row (any this-box one, or a ready one elsewhere) "
          "with no recorded process of its own, "
          "not a live session; unreachable: an off-box row whose "
          "own recent send missed with no registration, so a send returns unreachable naming a relay route; "
          "unregistered: a name the router lists with no box, vendor or session row behind it, a dead entry, not a peer. "
          + MUSE_STATE_NOTE)


def _host_session_id(provider, prefix, name) -> "tuple[str, bool]":
    contract = _core_module("protocol")
    paths = _core_module("paths")
    tail = name[len(prefix) + 1:] if name.startswith(prefix + "-") else ""
    folder = paths.settings_home() / "host-sessions" / provider
    if contract.canonical_session_uuid(tail):
        sid = tail
    else:
        sid = ""
        try:
            files = sorted(os.listdir(folder))
        except OSError:
            files = []
        for f in files:
            row = _read_json(folder / f)
            if row.get("name") == name and isinstance(row.get("session_id"), str):
                sid = row["session_id"]
                break
    return sid, "ended_at" in _read_json(folder / f"{sid}.json") if sid else False


def _read_json(path) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def _vibe_alive(name, target=None) -> str:
    """ALIVE for a Vibe row: probed by the router row's target sid when it carries one, else by the name."""
    sid, ended = _host_session_id("mistral", "vibe", name)
    if isinstance(target, str) and target:
        sid = target
        ended = ended or "ended_at" in _read_json(_core_module("paths").settings_home() / "host-sessions"
                                                  / "mistral" / f"{sid}.json")
    if not sid:
        return "unknown"
    vibe = _core_module("adapters.vibe")
    if vibe.root_live(sid):
        return "yes"
    lock = vibe._active_dir() / f"{sid}.lock.json"
    if vibe._active_pid(lock, sid):
        return "unknown"
    return "no" if ended or lock.exists() else "unknown"


def _muse_alive(name) -> str:
    muse = _core_module("adapters.muse")
    sid, _ = _host_session_id("muse", "muse", name)
    sid = sid or muse.sid_for_name(name)
    if not sid:
        return "unknown"
    leg = muse._read(muse._legs() / f"{sid}.json")
    if leg and muse._gone(leg):
        return "no"
    return "yes" if muse._owner(sid) else "unknown"


def _claude_entry(name, box=None) -> dict:
    """The raw Claude session-registry entry named `name`, dead or alive; {} when none.

    `name` is the registry name or, given `box`, the roster NAME (`<repo>-<id>-<box slug>`) the entry lists under."""
    roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
    sess = roster.sessions_dir()
    try:
        files = sorted(os.listdir(sess))
    except OSError:
        return {}
    fallback = {}
    for f in files:
        d = _session_file(roster, os.path.join(sess, f)) if f.endswith(".json") else None
        d = d if isinstance(d, dict) else {}
        if d.get("name") == name:
            return d
        if box and d.get("name") and _core_module("protocol").agent_row(d, box).get("name") == name:
            fallback = fallback or d
    return fallback


def _claude_alive(name) -> str:
    entry = _claude_entry(name)
    pid = entry.get("pid")
    if type(pid) is not int:
        return "unknown"
    return "yes" if _core_module("proc").pid_alive(pid) else "no"


def _far_alive(name, vendor=None, box=None) -> str:
    """`seen <n>s` for a far Claude or Muse row a roster poll saw on its own box within the far-seen window, else
    `unknown` (`unverified` for a Mistral row with no fresh stamp): a relay-pushed stamp is a recency window, not observation.

    invariant: a Mistral or Vibe row needs its origin liveness stamp; a roster sighting is not evidence for it."""
    entry = _claude_entry(name, box)
    roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
    seen = entry.get(roster.FAR_SEEN_FIELD)
    if type(seen) is int and vendor not in _ROW_TARGET_PROBE_VENDORS:
        age = int(time.time() - seen / 1000)
        if 0 <= age <= roster.FAR_SEEN_MAX_AGE_SECONDS:
            return f"seen {age}s"
    if entry and _core_module("protocol").far_liveness_fresh(entry):
        return "unknown"
    return "unverified" if vendor in _ROW_TARGET_PROBE_VENDORS else "unknown"


_ROW_TARGET_PROBE_VENDORS = ("vibe", "mistral")
_ALIVE_PROBES = {"claude": _claude_alive, "muse": _muse_alive}


def _alive_cell(row) -> str:
    """The ALIVE cell for a router roster row: yes/no/unknown for Claude, Vibe and Muse (disk evidence, no spawn), the agy probe, else `-`."""
    name, vendor = row.get("name"), row.get("vendor")
    if row.get("stale") is True:
        return "no"
    if not isinstance(name, str):
        return "-"
    if vendor == "agy" and row.get("this_box") is True:
        return _agy_alive(name)
    if vendor == "grok" and row.get("this_box") is False:
        try:
            return _far_alive(name, vendor, row.get("box"))
        except Exception:
            return "unknown"
    if vendor in _ALIVE_PROBES or vendor in _ROW_TARGET_PROBE_VENDORS:
        try:
            if row.get("this_box") is False:
                return _far_alive(name, vendor, row.get("box"))
            if vendor in _ROW_TARGET_PROBE_VENDORS:
                return _vibe_alive(name, row.get("target"))
            return _ALIVE_PROBES[vendor](name)
        except Exception:
            return "unverified" if vendor in _ROW_TARGET_PROBE_VENDORS and row.get("this_box") is False else "unknown"
    return "-"


def _yes_no(flag):
    """`yes`/`no` for a bool this-box flag; `-` when the row carries none."""
    return "-" if not isinstance(flag, bool) else "yes" if flag else "no"


_IP_HOSTS_WAIT_SECONDS = 1.0
_IP_HOSTS_TTL_SECONDS = 60.0
_ip_hosts_memo = None


def _resolve_hosts(hosts, wait_seconds):
    """host -> its ip literals, for the names that answer within `wait_seconds` in all; a slow name is left out.

    trap: `getaddrinfo` has no timeout and waits 5-30 s on a powered-off box, so each name gets a daemon thread."""
    import socket
    import threading

    found = {}

    def look(host):
        try:
            found[host] = [info[4][0].split("%", 1)[0].lower()
                           for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]
        except (OSError, UnicodeError):
            pass

    threads = [threading.Thread(target=look, args=(host,), daemon=True) for host in dict.fromkeys(hosts)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + wait_seconds
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))
    return dict(found)


def _member_ip_hosts():
    """ip literal -> member host name, from the verified membership; {} when membership is unusable.

    Only called when a listed row's box stamp is an IP, so the common listing resolves nothing. Held for
    `_IP_HOSTS_TTL_SECONDS`, because a listing asks once per row."""
    global _ip_hosts_memo
    if _ip_hosts_memo is not None and time.monotonic() - _ip_hosts_memo[0] < _IP_HOSTS_TTL_SECONDS:
        return _ip_hosts_memo[1]
    try:
        roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
        mem = _sibling("unimatrix-membership.py", "unimatrix_membership_send")
        hosts = [m["host"] for m in mem.verified_members(roster.settings_home())]
    except Exception:
        return {}
    resolved = _resolve_hosts(hosts, _IP_HOSTS_WAIT_SECONDS)
    out = {}
    for host in hosts:
        for ip in resolved.get(host, ()):
            out.setdefault(ip, host)
    _ip_hosts_memo = (time.monotonic(), out)
    return out


_DASHED_IP_LABEL = re.compile(r"\d{1,3}-\d{1,3}-\d{1,3}-\d{1,3}")


def _mirror_origin_box(entry) -> str:
    """The box a pushed mirror's session runs on: the label after the first dot of its `unimatrixMirrorName`; '' when `entry` is no pushed mirror or its mirror name carries none.

    trap: a pushed mirror's `unimatrixBox` and `box` name the box that holds the mirror, never the box the session runs on."""
    if not isinstance(entry, dict) or entry.get("unimatrixMirror") is not True:
        return ""
    label = str(entry.get("unimatrixMirrorName") or "").partition(".")[2]
    if not label and _DASHED_IP_LABEL.fullmatch(str(entry.get("name") or "").rpartition(".")[2]):
        label = str(entry["name"]).rpartition(".")[2]  # a mirror pushed over an IP alias: that alias is its origin
    if not label:
        return ""
    if _DASHED_IP_LABEL.fullmatch(label):
        return _core_module("paths").box_id(label.replace("-", "."), _member_ip_hosts())
    return _core_module("paths").box_id(label)


def _owning_box(name, box, local_box, entry=None) -> str:
    """The box the session runs on: a pushed mirror `entry`'s own origin label, else the stamped box, except that a row with no box or this box's own stamped on a `...-on-<other>` name belongs to `<other>`.

    invariant: a name's `-on-<box>` suffix is minted on the owning box, so such a name stamped with this box is mislabelled."""
    origin = _mirror_origin_box(entry)
    if origin:
        return origin
    stamped = box if isinstance(box, str) and box not in ("", "-") else ""
    if stamped and stamped != local_box:
        return stamped
    owner = _core_module("paths").box_id(str(name).split(".")[0].rpartition("-on-")[2]) if "-on-" in str(name) else ""
    return owner if owner and owner != local_box else (stamped or box)


def _listed_claude_names(reachable, agents, owners) -> dict:
    """`{router name: printed NAME}`: a Claude row prints `<repo>-<id>-<box slug>` (owning box, any `.<Box>` mirror suffix dropped); every other row, and a Claude row whose printed name would collide, keeps the router's name.

    invariant: idempotent over a router that already lists the suffixed name; the router name stays the lookup key.
    trap: a mirror suffix that is not the owning box's slug is no alias to drop, so that row keeps the router's name."""
    protocol, door = _core_module("protocol"), _core_module("cloud_door")
    # A cloud session has another name in the fleet than in its own registry, and the list must show the one that works.
    fleet = {e.get("name"): door.mirror_name(e) for e in _session_entries()} if door.configured() else {}
    shown = {}
    for name in reachable:
        row = agents.get(name, {})
        listed = name
        if row.get("vendor") == "claude" and isinstance(name, str) and protocol.BOX_QUALIFIED_MARK not in name:
            listed = protocol.listed_name(fleet.get(name, name), owners.get(name))
            if "." in name and listed.startswith(name):
                listed = name
        shown[name] = listed
    taken = {}
    for name, listed in shown.items():
        taken.setdefault(listed, []).append(name)
    return {name: (listed if len(taken[listed]) == 1 else name) for name, listed in shown.items()}


def _router_row_for(name, agents, entries, local) -> dict:
    """The router list row that belongs to the reachable `name`: the row keyed by `name`, else the row keyed by the roster NAME the session registry entry called `name` derives; {} when none.

    `entries` is a zero-argument callable returning one `_session_entries()` snapshot.
    invariant: the router keys a Claude row by its roster NAME while `reachable` carries registry names, so a registry name that is not the derived one finds its row only through its entry."""
    row = agents.get(name)
    if row is not None:
        return row
    protocol = _core_module("protocol")
    memo = _minted_memo()
    for entry in entries():
        if entry.get("name") != name and protocol.minted_name(entry, memo) != name:  # an auto-titled EM is keyed by its minted name
            continue
        for known in (None, memo):
            hit = agents.get(protocol.agent_row(entry, local, known).get("name"))
            if hit is not None:
                return hit
    return {}


MISS_RECENCY_SECONDS = 15 * 60


def _miss_marker(name) -> Path:
    """The per-name file recording the last off-box send miss for `name`."""
    home = _sibling("unimatrix-roster.py", "unimatrix_roster_send").delivery_settings_home() / "unimatrix"
    return home / "send-misses" / (hashlib.sha256(name.encode("utf-8")).hexdigest()[:24] + ".json")


def _record_send_miss(name) -> None:
    """Stamp that a send to `name` just missed; best effort, never raises."""
    try:
        path = _miss_marker(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": name, "at": time.time()}), encoding="utf-8")
    except Exception:
        pass


def _recent_send_miss(name) -> bool:
    """True when a send to this exact `name` missed within `MISS_RECENCY_SECONDS`."""
    try:
        rec = json.loads(_miss_marker(name).read_text(encoding="utf-8"))
        return rec.get("name") == name and 0 <= time.time() - float(rec.get("at", 0)) <= MISS_RECENCY_SECONDS
    except Exception:
        return False


def _clear_send_miss(name) -> None:
    """Drop the recorded send miss for `name` after a send the router accepted; best effort, never raises."""
    try:
        _miss_marker(name).unlink(missing_ok=True)
    except Exception:
        pass


def _listed_unreachable(name, row, owner, local, peers, entries) -> bool:
    """True for a listed off-box row with positive evidence its own send fails: a recent recorded send miss for this exact name.

    `entries` is a zero-argument callable returning one `_session_entries()` snapshot shared across the listing.
    invariant: an unprobed or merely unregistered far row keeps `session`; only `this_box: false` rows with a real owning box qualify."""
    return (row.get("this_box") is False and row.get("mirror_only") is not True
            and owner not in ("", "-", local) and name not in peers and row.get("stale") is not True
            and _recent_send_miss(name)
            and not _mirror_name(name, entries()))


def _relay_route() -> str:
    """The command that reaches the Group EM: `--to <address>` for one live holder, else `--gem`."""
    found = _core_module("gem_holder").resolve(_session_entries())
    cands = found.get("candidates") or []
    target = _live_target(cands) if found.get("state") == "live" else ""
    if target:
        return f"{_launcher()} --to {target} '<message>'"
    return f"{_launcher()} --gem"


REPULL_TIMEOUT_SECONDS = 40


def _resend_after_repull(r, ctl, req, miss) -> dict:
    """`miss` when no mirror re-pull could be asked, else the reply to `req` sent once more after the router had the roster supervisors re-pull their mirrors.

    The re-pull is the router's `sync-mirrors` op with `repull`; a refusal or an unreachable router never turns a miss into a fault."""
    try:
        r.request_line(ctl, {"op": "sync-mirrors", "repull": True}, REPULL_TIMEOUT_SECONDS)
    except (OSError, ValueError):
        return miss
    try:
        return r.request_line(ctl, req)
    except OSError:
        return miss


def _typed_off_box_miss(r, ctl, to, error) -> str:
    """The `unreachable:` line for a send miss on a name the router lists as owned by another box; '' keeps `undelivered:`."""
    try:
        listing = r.request_line(ctl, {"op": "list", "as": "cli"})
        if not isinstance(listing, dict) or to not in (listing.get("reachable") or []):
            return ""
        row = next((x for x in listing.get("agents", []) if isinstance(x, dict) and x.get("name") == to), {})
        local = _sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send").local_box()
        owner = _owning_box(to, row.get("box", "-"), local)
        if not owner or owner in ("-", local):
            return ""
        route = _relay_route()
        _record_send_miss(to)
        return f"unreachable: {to}: {error}; relay route: {route}"
    except Exception:
        return ""


def _dropped_mirror_miss(to, error) -> str:
    """The `unreachable:` line for a miss on a name typed with a verified far member's box label whose roster mirror is absent; '' for any other name.

    invariant: a name for a far box is never answered with this box's agent list."""
    try:
        label = to.partition(".")[2]
        if not label:
            return ""
        box_id = _core_module("paths").box_id
        box = box_id(label)
        if box == box_id(_sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send").local_box()):
            return ""
        roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
        members = _sibling("unimatrix-membership.py", "unimatrix_membership_send").verified_members(roster.settings_home())
        if box not in {box_id(m["host"]) for m in members}:
            return ""
        _record_send_miss(to)
        return (f"unreachable: {to}: no roster mirror for box {box} (its roster fetch dropped; {error}); "
                f"run {_doctor_command()} for the link diagnosis")
    except Exception:
        return ""


def _down_bridges() -> list:
    """`(box, remote, why)` per signed member (or configured far-box alias when no snapshot is stored) whose bridge is down.

    Down is the link-state record reading `down`, or the autolink bridge supervisor not alive; [] when membership is unreadable."""
    try:
        al = _sibling("unimatrix-autolink.py", "unimatrix_autolink_send")
        roster = _sibling("unimatrix-roster.py", "unimatrix_roster_send")
        doctor = _sibling("unimatrix-doctor.py", "unimatrix_doctor_send")
        status, targets, _, _, _ = al.split_members(roster)
        if status == "none":
            targets = {alias: alias for alias in al.far_boxes_status(roster)[0]}
        elif status != "ok":
            return []
        down = []
        for remote, box in sorted(targets.items(), key=lambda kv: kv[1].lower()):
            state = al.read_record(roster.link_state_path(remote))
            if state.get("state") == "down":
                down.append((box, remote, f"link down since {state.get('since') or 'unknown'}"
                             + (f": {state['reason']}" if state.get("reason") else "")))
            elif not al.supervisor_live(roster, doctor.supervisor_record(al, roster, remote).get("bridge") or {}):
                down.append((box, remote, "bridge supervisor is not running"))
        return down
    except Exception:
        return []


def _down_bridge_lines() -> list:
    return [f"bridge to {box} is down ({remote}): {why}; its agents are not listed; "
            f"run {_doctor_command()} for the link diagnosis" for box, remote, why in _down_bridges()]


def _print_down_bridges() -> None:
    for line in _down_bridge_lines():
        print(line)


def _doctor_command() -> str:
    return f"{sys.executable} {HERE / 'unimatrix-doctor.py'}"


def _minted_memo() -> dict:
    """The router's sessionId -> derived-name memo (empty when unreadable), so a retitled Claude row keeps its minted name."""
    try:
        protocol = _core_module("protocol")
        return protocol.read_minted_memo(protocol.router_state_dir())
    except Exception:
        return {}


def _list_from_sessions() -> None:
    c = _sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    box = c.local_box()
    memo = _minted_memo()
    entries = _session_entries()
    rows = [c.agent_row(e, box, memo) for e in entries]
    if any(c.is_ip_literal(r["box"]) for r in rows):
        ip_hosts = _member_ip_hosts()
        for r in rows:
            if c.is_ip_literal(r["box"]):
                r["box"] = c.box_id(r["box"], ip_hosts)
    by_minted_name = {r["name"]: e for e, r in zip(entries, rows) if isinstance(e.get("name"), str)}
    for r in rows:
        r["box"] = _owning_box(r["name"], r["box"], box, by_minted_name.get(r["name"]))
    _print_rows([(r["name"], r["box"], _yes_no(r["box"] == box), r["vendor"], "local record", "-", "-") for r in rows])
    _print_down_bridges()
    if any(r["vendor"] == "muse" for r in rows):
        print(MUSE_STATE_NOTE)
    print("When the router is reachable, use unimatrix-send.py --to <listed-name> <message>.")


def _grok_target():
    """The Grok session id whose registry pid is an ancestor of this shell, else ''."""
    try:
        peer = _core_module("adapters.grok").own_session()
    except Exception:
        return ""
    return peer["target"] if peer else ""


def _muse_sender(env, parent_of=None) -> str:
    """The Muse session id whose registered process is an ancestor of this shell, else ''.

    Takes the id from MUSE_SESSION_ID or MUSE_THREAD_ID (both set must agree), accepts the enrolled leg,
    and otherwise verifies the native session registry directly, so a root the hook never enrolled still sends."""
    muse = _core_module("adapters.muse")
    sid, thread = env.get("MUSE_SESSION_ID"), env.get("MUSE_THREAD_ID")
    if sid and thread and sid != thread:
        return ""
    sid = sid or thread
    if not _core_module("protocol").canonical_session_uuid(sid):
        return ""
    if muse.live_sender({"MUSE_SESSION_ID": sid, "MUSE_THREAD_ID": sid}, parent_of=parent_of):
        return sid
    try:
        pid = muse._registered_pid(muse._native_record(sid), sid)
        if pid and muse._ancestor(pid, parent_of) and _core_module("proc").proc_start(pid):
            return sid
    except (OSError, ValueError):
        pass
    return ""


def _muse_ancestor_root(parent_of=None) -> str:
    """The Muse session id whose registered process is the nearest ancestor of this shell, else ''.

    For a Muse-descended shell with no MUSE_* var. Costs one directory read, and none when the registry is absent;
    a record counts only when `_registered_pid` accepts it and it was written after that process began."""
    try:
        muse = _core_module("adapters.muse")
        root = muse._native_record("x").parent
        if not root.is_dir():
            return ""
        import psutil
        proto = _core_module("protocol")
        by_pid = {}
        for rec in sorted(root.glob("*.json")):
            if not proto.canonical_session_uuid(rec.stem):
                continue
            pid = muse._registered_pid(rec, rec.stem)
            if not pid or pid in by_pid:
                continue
            try:
                if rec.stat().st_mtime >= psutil.Process(pid).create_time() - 1:
                    by_pid[pid] = rec.stem
            except (OSError, psutil.Error):
                continue
        if not by_pid:
            return ""
        step = parent_of or muse.proc.parent_pid
        pid = os.getpid()
        for _ in range(24):
            if pid in by_pid:
                return by_pid[pid]
            if pid is None or pid <= 1:
                return ""
            pid = step(pid)
    except (OSError, ValueError, ImportError):
        pass
    return ""


def own_target(env: "_Environ[str]" = os.environ, grok=None, parent_of=None) -> str:
    """Native sender session ID; the router verifies its live registry binding."""
    if env.get("MUSE_SESSION_ID") or env.get("MUSE_THREAD_ID"):
        muse = _muse_sender(env)
        if muse:
            return muse
        raise ValueError("no verified Muse root owns this shell")
    vibe = _core_module("adapters.vibe").live_sender(env)
    if env.get("VIBE_SESSION_ID") and env["VIBE_SESSION_ID"] != vibe:
        raise ValueError("no matching live Vibe root owns this shell")
    if not vibe and (ancestor := _muse_ancestor_root(parent_of)):
        return ancestor
    return (vibe or env.get("CODEX_THREAD_ID") or env.get("ANTIGRAVITY_CONVERSATION_ID")
            or env.get("UNIMATRIX_GROK_SESSION_ID") or env.get("CLAUDE_SESSION_ID")
            or env.get("CLAUDE_CODE_SESSION_ID") or env.get("GROK_SESSION_ID")
            or (grok or _grok_target)())


def own_session_name(entries=None, parent_of=None, start=None, max_depth: int = 16):
    """Roster name of the live session whose pid is an ancestor of this shell, else ''.

    The router stamps a CLI send with this name so a reply to the message's `from` reaches the sender."""
    try:
        contract, memo = _core_module("protocol"), _minted_memo()
        by_pid = {e["pid"]: contract.minted_name(e, memo) for e in (_session_entries() if entries is None else entries)}
        step = parent_of or _sibling("unimatrix-peer-grok.py", "unimatrix_peer_grok_send").parent_pid
        pid, seen = os.getpid() if start is None else start, set()
        for _ in range(max_depth):
            if pid in by_pid:
                return by_pid[pid]
            if pid is None or pid in seen:
                return ""
            seen.add(pid)
            pid = step(pid)
    except Exception:
        pass
    return ""


def _parent_binding(env, entries) -> "tuple[str, str]":
    """(roster name, session id) of the one live row carrying the launching session id a headless worker inherits, else ('', id or '')."""
    parent = env.get("COORDINATOR_PARENT_SESSION_ID") or ""
    memo = _minted_memo() if parent else {}
    rows = [_core_module("protocol").minted_name(e, memo) for e in entries if parent and e.get("sessionId") == parent]
    return (rows[0], parent) if len(rows) == 1 else ("", parent)


def _vibe_route(target) -> str:
    """The roster route name of the live Vibe root `target` that owns this shell, else ''."""
    try:
        vibe = _core_module("adapters.vibe")
        if target and vibe.live_sender() == target:
            return vibe.peer_row("mistral", "vibe", target)["name"]
    except (OSError, ValueError, KeyError):
        pass
    return ""


def _codex_route(target) -> str:
    """The roster name of the live session row whose target/sessionId is `target` when this shell is that Codex thread, else ''."""
    try:
        if target and os.environ.get("CODEX_THREAD_ID") == target:
            contract, memo = _core_module("protocol"), _minted_memo()
            for e in _session_entries():
                if target in (e.get("target"), e.get("sessionId")):
                    return contract.minted_name(e, memo)
    except Exception:
        pass
    return ""


def _muse_route(target, parent_of=None) -> str:
    """The roster route name of the Muse root `target` that owns this shell, else ''."""
    try:
        if target and (_muse_sender(os.environ, parent_of) == target or _muse_ancestor_root(parent_of) == target):
            return _core_module("adapters.muse").roster_row(target)["name"]
    except (OSError, ValueError, KeyError):
        pass
    return ""


def _unreachable_why(e, ctl) -> str:
    """The OSError text; a missing/refused endpoint (WinError 2 on a named pipe, ENOENT/ECONNREFUSED on a socket) is named as the router not running."""
    if isinstance(e, (FileNotFoundError, ConnectionRefusedError)):
        return f"{e}; router not running on this box: no router is listening on {ctl}"
    return str(e)


def _router_start_command() -> str:
    return f"{sys.executable} {HERE / 'unimatrix-peer-router.py'}"


def _vibe_shaped_reply(resp) -> bool:
    """True for a `{"queued": True, "msg_id": <uuid4>}` reply with no agy `spooled` or muse `delivers_on` marker (the Vibe spool's shape)."""
    mid = resp.get("msg_id")
    if not isinstance(mid, str) or "spooled" in resp or "delivers_on" in resp:
        return False
    try:
        return str(uuid.UUID(mid)) == mid.lower()
    except ValueError:
        return False


_SHORT_ID = re.compile(r"^[0-9a-f][0-9a-f-]{3,30}$", re.IGNORECASE)


def _print_status(msg_id) -> int:
    """Print the furthest observed state of a message id or wire digest over every route, with the route and evidence file when one proves it; an id nothing proves prints `unknown`. Always exits 0."""
    status = _core_module("message_status")
    if isinstance(msg_id, str) and msg_id.strip():
        _resolve_far_confirm(msg_id.strip())
    result = status.lookup(msg_id)
    line = status.describe(result)
    if line == "unknown" and isinstance(msg_id, str) and _SHORT_ID.match(msg_id.strip()):
        line = f"unknown: no message id is {msg_id.strip()}; --status needs the full id"
    if result.get("evidence"):
        line += f" [{result.get('route')}; evidence {result['evidence']}]"
    print(line)
    if result.get("local_acceptance"):
        print(f"Local router accepted the message [evidence {result['local_acceptance']}]")
    for index, attempt in enumerate(result.get("far_attempts", ()), start=1):
        box = attempt["box"]
        state = attempt["state"]
        outcome = {
            "handed": f"handed to {box}; no app receipt",
            "queued": f"queued on {box}, not seen",
            "not_handed": "failed",
            "unknown": "delivery unconfirmed",
        }[state]
        if state in ("not_handed", "unknown") and attempt["error"]:
            outcome += f": {attempt['error']}"
        leg = attempt["transport"]
        if box is not None:
            leg = f"{leg} to {box}"
        if attempt["attempt_id"]:
            leg += f", id {attempt['attempt_id']}"
        print(f"Far attempt {index} ({leg}) {outcome} [evidence {attempt['evidence']}]")
    return 0


def _print_inbox() -> int:
    """Read the current authenticated Muse root's pending batch through its adapter."""
    muse = _core_module("adapters.muse")
    emitted = False

    def emit(messages):
        nonlocal emitted
        print("\n\n".join(muse._context(message) for message in messages), flush=True)
        emitted = True

    if not muse.poll_inbox(emit):
        print("inbox refused: requires the authenticated current Muse root", file=sys.stderr)
        return 1
    if not emitted:
        print("Muse inbox empty")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="unimatrix-send.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--to", help="name of the agent to message (see --list)")
    p.add_argument("--sid", metavar="SESSION_ID", help="address one session by its session id instead of --to (the disambiguation when a name is ambiguous)")
    p.add_argument("--list", action="store_true", help="list the agents you can message")
    p.add_argument("--roles", action="store_true", help="with --list, add a ROLE column (em or agent, from session_role)")
    p.add_argument("--gem", action="store_true", help="name the live Group EM and the command that reaches it")
    p.add_argument("--status", metavar="MSG_ID", help="furthest observed state of a message id or wire digest (Muse adapter handoff, model shown or inbox read when receiver evidence exists; unknown when no evidence is available)")
    p.add_argument("--inbox", action="store_true", help="read pending messages once from the authenticated current Muse root; records inbox read")
    p.add_argument("--resend", metavar="MSG_ID", help="re-send the kept text of a message the router reported undelivered (once per id; only its original sender)")
    p.add_argument("--from", dest="sender_from", metavar="NAME", default=None,
                   help="a stable replyable name for an anonymous cli sender; replies to it route to that name's inbox")
    p.add_argument("--engine-notice", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--endpoint-dir", default=None)
    p.add_argument("--broadcast-box", metavar="TEXT", default=None,
                   help="EM-only, for box-wide outages only: send TEXT to every live session on this box, one receipt per recipient; rate-limited per sender, never crosses boxes")
    p.add_argument("text", nargs="*")
    a = p.parse_args(argv)
    global _SHOW_ROLES
    _SHOW_ROLES = bool(a.roles and a.list)
    if a.inbox:
        if any((a.text, a.to is not None, a.sid is not None, a.list, a.roles, a.gem,
                a.status is not None, a.resend is not None, a.sender_from is not None,
                a.engine_notice, a.endpoint_dir is not None, a.broadcast_box is not None)):
            p.error("--inbox takes no target, text or other mode/options")
        return _print_inbox()
    if a.engine_notice:
        if not (a.to and a.text) or any((a.sender_from is not None, a.sid, a.list, a.roles,
                                        a.gem, a.status is not None, a.resend is not None,
                                        a.broadcast_box is not None)):
            p.error("--engine-notice requires --to NAME and message text with no other send mode")
        r = _router()
        ctl = r.endpoint_path(r.ROUTER_ENDPOINT_SEED, a.endpoint_dir)
        return _send_one(r, ctl, a.to, " ".join(a.text), engine_notice=True)
    if a.broadcast_box is not None:
        clash = [n for n, v in (("message text", a.text), ("--to", a.to), ("--list", a.list), ("--gem", a.gem),
                                ("--status", a.status)) if v]
        if clash:
            p.error("--broadcast-box takes no text, --to, --list, --gem or --status; got " + ", ".join(clash))
    if a.resend is not None:
        clash = [n for n, v in (("message text", a.text), ("--to", a.to), ("--list", a.list), ("--gem", a.gem),
                                ("--status", a.status), ("--broadcast-box", a.broadcast_box)) if v]
        if clash:
            p.error("--resend takes no text, --to, --list, --gem, --status or --broadcast-box; got " + ", ".join(clash))
        r = _router()
        return _resend(r, r.endpoint_path(r.ROUTER_ENDPOINT_SEED, a.endpoint_dir), a.resend)
    if a.status is not None:
        clash = [n for n, v in (("message text", a.text), ("--to", a.to), ("--list", a.list), ("--gem", a.gem)) if v]
        if clash:
            p.error("--status takes no text, --to, --list or --gem; got " + ", ".join(clash))
        return _print_status(a.status)
    if a.gem:
        clash = [n for n, v in (("message text", a.text), ("--to", a.to), ("--list", a.list)) if v]
        if clash:
            p.error("--gem takes no text, --to or --list; got " + ", ".join(clash))
        return _print_gem()
    # The hit path stays ahead of the router import: client CPU alone is most of the caller's time budget.
    if a.list and not a.roles and a.endpoint_dir is None and a.broadcast_box is None and _list_cached():
        return 0
    r = _router()
    ctl = r.endpoint_path(r.ROUTER_ENDPOINT_SEED, a.endpoint_dir)
    if a.broadcast_box is not None:
        return _broadcast_box(r, ctl, a.broadcast_box)
    if a.list:
        return _list_agents(r, ctl)
    if a.sid and a.to:
        p.error("--sid and --to are alternatives; give one")
    if a.sid and a.text:
        return _send_one(r, ctl, "sid:" + a.sid, " ".join(a.text), a.sender_from or "")
    if a.to and a.text:
        return _send_one(r, ctl, a.to, " ".join(a.text), a.sender_from or "")
    p.error("give --to NAME or --sid SESSION_ID and the message text, or --list")


def _print_unreachable(e, ctl) -> int:
    """Print the router-unreachable lines for OSError `e`; always 1."""
    print(f"unimatrix router not reachable: {_unreachable_why(e, ctl)}", file=sys.stderr)
    if isinstance(e, (FileNotFoundError, ConnectionRefusedError)):
        print(f"start it with: {_router_start_command()}", file=sys.stderr)
    print(f"diagnose with: {_doctor_command()}", file=sys.stderr)
    return 1


def _one_row_per_session(reachable, agents, entries) -> list:
    """`reachable` with one name per session id, keeping the row stamped this-box (else the first listed); names with no session entry are never collapsed."""
    if not any("." in str(n) for n in reachable):
        return list(reachable)
    sid_of = {e.get("name"): e.get("sessionId") for e in entries() if e.get("sessionId")}
    keep = {}
    for name in reachable:
        sid = sid_of.get(name)
        if not sid:
            continue
        if sid not in keep or (agents[name].get("this_box") is True and agents[keep[sid]].get("this_box") is not True):
            keep[sid] = name
    kept = set(keep.values())
    return [n for n in reachable if n not in sid_of or n in kept]


def _resolve_roster(resp) -> "dict | None":
    """The --list reply resolved into reachable names, router rows, owning boxes, printed names, peers and pending cells; None when the reply lacks 'reachable'."""
    reachable = resp.get("reachable")
    if not isinstance(reachable, list):
        return None
    agents = {row.get("name"): row for row in resp.get("agents", []) if isinstance(row, dict)}
    local = _sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send").local_box()
    snapshot = []

    def entries() -> list:
        snapshot or snapshot.append(_session_entries())
        return snapshot[0]
    def mirror_entry(name) -> "dict | None":
        return next((e for e in entries() if e.get("name") == name), None) if "." in str(name) else None
    agents = {name: _router_row_for(name, agents, entries, local) for name in reachable}
    contract = _sibling("unimatrix-peer-contract.py", "unimatrix_peer_contract_send")
    if any(contract.is_ip_literal(str(row.get("box", ""))) for row in agents.values()):
        ip_hosts = _member_ip_hosts()
        agents = {name: ({**row, "box": contract.box_id(row["box"], ip_hosts)}
                         if contract.is_ip_literal(str(row.get("box", ""))) else row)
                  for name, row in agents.items()}
    reachable = _one_row_per_session(reachable, agents, entries)
    owners = {name: _owning_box(name, agents[name].get("box", "-"), local, mirror_entry(name))
              for name in reachable}
    return {"reachable": reachable, "agents": agents, "owners": owners, "local": local, "entries": entries,
            "router_lists_agents": isinstance(resp.get("agents"), list),
            "shown": _listed_claude_names(reachable, agents, owners),
            "peers": set(resp.get("peers", [])),
            "pend": resp.get("codex_pending") if isinstance(resp.get("codex_pending"), dict) else {}}


def _roster_failed_lines(errors) -> list:
    """One `ROSTER-FAILED <box>: verb=<verb> rc=<rc>: <reason>` line per roster-failure record of a --list reply; [] for a reply without the key (an older router)."""
    out = []
    for rec in errors if isinstance(errors, list) else ():
        if isinstance(rec, dict) and rec.get("box"):
            reason = f": {rec['reason']}" if rec.get("reason") else ""
            out.append(f"ROSTER-FAILED {rec['box']}: verb={rec.get('verb') or 'roster'} rc={rec.get('rc')}{reason}")
    return out


_NOT_NATIVE_MARKS = _MIRROR_FIELDS + ("unimatrixMirrorName", "unimatrixRemoteSocket", "unimatrixRouterPid",
                                      "unimatrixTransport")


def _holder(name, vendor, entries, local) -> "dict | None":
    """`{pid, procStart}` of the process that is this-box row `name`'s own session, else None.

    trap: router-hosted faces register the router's own pid, which outlives the session, so it is never a holder.
    trap: a Codex app-server outlives the threads it hosts, so it is never a holder either."""
    snapshot = entries()
    named = [e for e in snapshot if e.get("name") == name]
    if not named and vendor == "claude":
        protocol, memo = _core_module("protocol"), _minted_memo()
        named = [e for e in snapshot if name in (protocol.minted_name(e, memo),
                                                 protocol.agent_row(e, local, memo).get("name"))]
    router_pids = {os.getpid()} | {e.get("unimatrixRouterPid") for e in snapshot}
    for e in named:
        if vendor == "codex" and not (e.get("unimatrixRemote") or e.get("unimatrixMirror")):
            pid, start = e.get("codexPid"), e.get("codexProcStart")
            argv = _core_module("proc")._process_argv(pid) if type(pid) is int and pid > 0 else None
            if argv is None or "app-server" in argv[1:]:
                continue
        elif vendor == "grok" and not (e.get("unimatrixRemote") or e.get("unimatrixMirror")):
            pid, start = e.get("hostPid"), e.get("hostProcStart")
        elif (vendor == "claude" and not any(e.get(mark) for mark in _NOT_NATIVE_MARKS)
              and (e.get("unimatrixVendor") or e.get("vendor") or "claude") == "claude"
              and not str(e.get("sessionId") or "").startswith("peer-")):
            pid, start = e.get("pid"), e.get("procStart")
        else:
            continue
        if type(pid) is int and pid > 0 and pid not in router_pids:
            return {"pid": pid, "procStart": start}
    return None


def _seen_at(name, row) -> "int | None":
    """The far roster sighting (epoch ms) that ALIVE `seen <n>s` is computed from; None when a sighting is no evidence for the row."""
    if row.get("vendor") not in ("claude", "muse", "grok") or row.get("stale") is True:
        return None
    try:
        field = _sibling("unimatrix-roster.py", "unimatrix_roster_send").FAR_SEEN_FIELD
        seen = _claude_entry(name, row.get("box")).get(field)
    except Exception:  # like the ALIVE probe: no readable evidence is no sighting, never a failed listing
        return None
    return seen if type(seen) is int else None


def listing_rows(resp) -> "tuple[list, list] | None":
    """`(rows, footer)` for a router `list` reply; None when the reply lacks 'reachable'.

    `rows` are the published-roster rows: the seven printed cells as strings, plus `holder` ({pid, procStart} or None,
    this-box rows only) and `seen_at` (epoch ms or None, far rows only). `footer` holds the ROSTER-FAILED and
    bridge-down lines. Each session file is read once."""
    global _READS
    outer, _READS = _READS, {} if _READS is None else _READS
    try:
        roster = _resolve_roster(resp)
        if roster is None:
            return None
        rows = [_listing_row(name, roster) for name in roster["reachable"]]
        footer = _roster_failed_lines(resp.get("roster_errors")) + _down_bridge_lines()
        return rows, footer
    finally:
        _READS = outer


def _listing_row(name, roster) -> dict:
    agents, owners, shown, peers, pend, local, entries = (
        roster[k] for k in ("agents", "owners", "shown", "peers", "pend", "local", "entries"))
    row, owner = agents[name], owners[name]
    this_box = _yes_no(row.get("this_box")) if owner == row.get("box", "-") else _yes_no(False)
    # invariant: a row the owning box puts elsewhere is never probed here, whatever the router row's this_box says.
    far = this_box != "yes" and owner not in ("", "-", local)
    far_grok = _far_grok_cell(name, row, owner, local, peers, entries)
    state = ("stale" if row.get("stale") is True
             else "live" if row.get("leg_mode") == "pending" and _agy_leg_served(name, row)
             else "pending" if row.get("leg_mode") == "pending"
             else "session" if row.get("vendor") == "mistral"  # STATE shows the row kind; the ALIVE column carries liveness
             else "unreachable" if _listed_unreachable(name, row, owner, local, peers, entries)
             else "muse queue" if name in peers and row.get("vendor") == "muse"
             else "queued-only" if name in peers and _grok_queued_only(name, row, owner)
             else (_held_overdue_cell(pend.get(name)) or "ready") if name in peers
             else far_grok if far_grok
             else "unregistered" if roster["router_lists_agents"] and not row
             else "mirror-only" if row.get("mirror_only") is True else "session")
    alive = _alive_cell({**row, "name": name, **({"this_box": False} if far else {})})
    return {"name": str(shown[name]), "box": str(owner), "this_box": this_box, "vendor": str(row.get("vendor", "-")),
            "state": state, "alive": alive, "pending": _pending_cell(pend.get(name)),
            "holder": _holder(name, row.get("vendor"), entries, local) if this_box == "yes" else None,
            "seen_at": _seen_at(name, row) if this_box != "yes" else None}


def _print_listing(rows, footer) -> None:
    """Print the header, the rows' seven cells, the footer lines, the legend and the send hint."""
    cells = _core_module("roster_cache").CELLS
    _print_rows([tuple(row[key] for key in cells) for row in rows])
    for line in footer:
        print(line)
    print(LEGEND)
    print("Send with unimatrix-send.py --to <listed-name> <message>.")


def _list_cached() -> bool:
    """Print the router's published listing and its age; False when there is none that can be trusted."""
    cached = _core_module("roster_cache").read(_core_module("paths").state_dir() / "router")
    if cached is None:
        return False
    _print_listing(cached["rows"], cached["footer"])
    print(f"cached listing, {cached['age_seconds']}s old; this-box processes rechecked now")
    return True


def _list_agents(r, ctl) -> int:
    """--list: print the roster rows; falls back to local session records when the router is unreachable."""
    try:
        resp = r.request_line(ctl, {"op": "list", "as": "cli"})
    except OSError as e:
        print(f"unimatrix router not reachable ({_unreachable_why(e, ctl)}); listing local session records, "
              "not the router's roster", file=sys.stderr)
        _list_from_sessions()
        return 0
    if not resp.get("ok"):
        print(str(resp.get("error", "failed")), file=sys.stderr)
        same_stem = [n for n in resp.get("same_stem") or () if isinstance(n, str) and n]
        if same_stem:
            print("live sessions sharing its stem (pick one with --to): " + ", ".join(same_stem), file=sys.stderr)
        elif "same_stem" not in resp and resp.get("peers"):
            print("agents: " + ", ".join(resp["peers"]), file=sys.stderr)
        return 1
    built = listing_rows(resp)
    if built is None:
        print("router list reply lacks 'reachable'; restart the router", file=sys.stderr)
        return 1
    _print_listing(*built)
    return 0


def _caller_family(env) -> str:
    """The host family the caller's environment names (claude, codex, agy), else ''."""
    if env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDE_SESSION_ID"):
        return "claude"
    if env.get("CODEX_THREAD_ID"):
        return "codex"
    if env.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "agy"
    return ""


def _broadcast_box(r, ctl, text) -> int:
    """--broadcast-box: send `text` to every live same-box session through _send_one; 0 iff every send returned 0.

    Order: EM gate, rate window, roster, recipients, record the window slot, sends. The slot is spent only
    once a roster with at least one recipient is in hand, so an unreachable router does not use it up."""
    bc, role = _core_module("broadcast"), _core_module("session_role")
    family = _caller_family(os.environ)
    evidence = role.evidence_for(family, {}, os.environ) if family else {}
    if not family or not bc.caller_is_em(family, evidence):
        print("refused: --broadcast-box is EM-only", file=sys.stderr)
        return 1
    me = own_session_name()
    sender = me or evidence.get("session_id")
    if not sender:
        print("refused: --broadcast-box cannot name its sender", file=sys.stderr)
        return 1
    ok, next_allowed = bc.check_rate(sender, time.time())
    if not ok:
        print(f"refused: --broadcast-box is rate-limited; next allowed at {next_allowed}", file=sys.stderr)
        return 1
    try:
        resp = r.request_line(ctl, {"op": "list", "as": "cli"})
    except OSError as e:
        return _print_unreachable(e, ctl)
    if not resp.get("ok"):
        print(str(resp.get("error", "failed")), file=sys.stderr)
        return 1
    roster = _resolve_roster(resp)
    if roster is None:
        print("router list reply lacks 'reachable'; restart the router", file=sys.stderr)
        return 1
    rows = []
    for name in roster["reachable"]:
        row = roster["agents"][name]
        owner = roster["owners"][name]
        if name == me:
            continue
        rows.append({"name": roster["shown"][name], "box": owner,
                     "this_box": row.get("this_box") is True and owner == row.get("box"),
                     "stale": row.get("stale") is True, "alive": _alive_cell({**row, "name": name})})
    recipients = bc.select_recipients(rows, roster["local"], me)
    if not recipients:
        print("no live same-box recipients")
        return 0
    try:
        bc.record_broadcast(sender, time.time())
    except OSError as exc:
        print(f"warning: broadcast window not recorded: {exc}", file=sys.stderr)
    rcs = [_send_one(r, ctl, to, text) for to in recipients]
    return 0 if all(rc == 0 for rc in rcs) else 1


def _resend_route(ids: list) -> str:
    return "; ".join(f"re-send: unimatrix-send.py --resend {i}" for i in ids)


def footer_lines(resp) -> list:
    """The notices a router send reply carries for the sender: one `undelivered to <peer>` line per lost message with its `--resend <id>` route (waiting, `hold-overdue` and `delivered-late` entries print their own lines with no route), then the messages the router handed back for the sender's own inbox under `--- held for you (N) ---`."""
    lines = []
    undelivered = resp.get("undelivered")
    for mid, info in sorted((undelivered if isinstance(undelivered, dict) else {}).items()):
        info = info if isinstance(info, dict) else {}
        sent = info.get("sent_at")
        at = f", sent {time.strftime('%H:%M:%S', time.localtime(sent))}" if isinstance(sent, (int, float)) else ""
        peer = info.get("to") or "peer"
        if _is_waiting(info.get("outcome")):
            lines.append(f"waiting for {peer}'s next turn: {mid} ({info.get('outcome')}{at}); not lost, "
                         f"it lands when the peer's turn takes it")
            continue
        if info.get("outcome") == _HOLD_OVERDUE:
            lines.append(f"still held for {peer} past deliver_by: {mid}{at}; not lost, not yet read")
            continue
        if info.get("outcome") in ("delivered-late", _DELIVERED_AFTER_TIMEOUT):  # final state, nothing to resend
            landed = info.get("landed_at")
            after = f" (after {round(landed - sent)}s)" if isinstance(landed, (int, float)) and isinstance(sent, (int, float)) else ""
            lines.append(f"delivered late to {peer}: {mid}{after}")
            continue
        lines.append(f"undelivered to {peer}: {mid} ({info.get('outcome') or 'not handed off'}{at}); "
                     f"lost, not delivered; {_resend_route([mid])}")
    held = resp.get("held_for_you")
    if isinstance(held, str) and held:
        ids = resp.get("held_for_you_ids")
        lines += [f"--- held for you ({len(ids) if isinstance(ids, list) and ids else 1}) ---", held]
    return lines


def _earlier_route_line(resp, callers=None) -> str:
    """The `--resend` route for the ids a held reply counts under `earlier not handed off`; empty when none, or when the reply's `undelivered` entry already names them."""
    every = _outcomes_for(resp, callers)
    reported = resp.get("undelivered") if isinstance(resp.get("undelivered"), dict) else {}
    ids = sorted(k for k, v in every.items() if not str(v).startswith((_LATE_OUTCOME_PREFIX, _DELIVERED_OUTCOME_PREFIX)) and not _is_waiting(v) and k not in reported)
    return f"earlier not handed off: {_resend_route(ids)}" if ids else ""


def _send_one(r, ctl, to, text, sender_from="", *, engine_notice=False) -> int:
    """Send `text` to `to` through the router, print the receipt line and then the reply's footer notices; returns the exit code."""
    seen = []
    if engine_notice:
        rc = _send_one_reply(r, ctl, to, text, seen, engine_notice=True)
    else:
        rc = _send_one_reply(r, ctl, to, text, seen, sender_from)
    for line in footer_lines(seen[0]) if seen else ():
        print(line)
    return rc


def _resend(r, ctl, msg_id) -> int:
    """Ask the router to re-send the kept text of an undelivered message id; a refusal prints on stderr and returns 1."""
    try:
        target = own_target()
    except ValueError as exc:
        print(f"undelivered: {msg_id}: {exc}", file=sys.stderr)
        return 1
    me = own_session_name() or _vibe_route(target) or _muse_route(target) or _codex_route(target) or target
    req = {"op": "resend", "id": msg_id, "from": me, "as_target": target, "as": "cli"}
    if me != target:
        req["as_session"] = me
    try:
        resp = r.request_line(ctl, req)
    except OSError as e:
        return _print_unreachable(e, ctl)
    if not resp.get("ok"):
        print(f"resend refused: {msg_id}: {resp.get('error', 'failed')}", file=sys.stderr)
        return 1
    to = resp.get("to") or resp.get("resolved_to") or "peer"
    print(held_line(to, resp, _caller_names(req)) if resp.get("held") is True else f"re-sent {msg_id} to {to}"
          + (f": {resp['reply']}" if resp.get("reply") else ""))
    for line in footer_lines(resp):
        print(line)
    return 0


def _route_rank(entry) -> int:
    """0 for a session's own registry entry, 1 for a far entry read over ssh, 2 for a pushed mirror."""
    return 2 if entry.get("unimatrixMirror") is True else 1 if entry.get("unimatrixRemote") else 0


def superseded_live_route(to, entries) -> str:
    """The name of the better live route when `to` names a route to a session that one also reaches, else ''.

    The better route is the session's own entry, else its direct far entry, else a mirror; ties name nothing.
    `entries` is one `_session_entries()` snapshot."""
    mine = next((e for e in entries if e.get("name") == to and e.get("sessionId")), None)
    if mine is None:
        return ""
    rivals = [e for e in entries if e.get("sessionId") == mine["sessionId"] and e.get("name") != to
              and _route_rank(e) < _route_rank(mine)]
    if not rivals:
        return ""
    return str(min(rivals, key=lambda e: (_route_rank(e), str(e.get("name"))))["name"])


def _send_one_reply(r, ctl, to, text, seen, sender_from="", *, engine_notice=False) -> int:
    """The send itself, once, by the live route when `to` is superseded; prints the receipt line and appends the router's reply to `seen`; `sender_from` names an anonymous cli sender so replies reach its inbox.

    invariant: a superseded name is never sent to; an accepted send adds one `sent once` line, a refused or unconfirmed one a stderr note."""
    typed = to
    live = superseded_live_route(to, _session_entries())
    took: dict = {}
    rc = _send_one_reply_to(r, ctl, live or to, text, seen, sender_from, engine_notice=engine_notice, took=took)
    if live:
        if took.get("accepted"):
            print(f"sent once, by the live route {live}; {typed} is a superseded route to the same session, do not resend")
        else:
            print(f"{typed} is superseded by {live}, the live route to the same session", file=sys.stderr)
    return rc


def _send_one_reply_to(r, ctl, to, text, seen, sender_from="", *, engine_notice=False, took=None) -> int:
    """`_send_one_reply` for the resolved route `to`; sets `took["accepted"]` when the router took the reply."""
    took = {} if took is None else took
    started = time.time() - 1  # one second of slack: the bridge stamps `at` on its own clock read, after ours
    # Resolved before the send: a misrouted mirror is unmirrored by the roster sync while the bridge
    # records its FAILED row, so a lookup after the router's reply finds no mirror and reads success.
    to_mirror_name = _mirror_name(to)
    # trap: a send the router folds may unmirror the roster entry; the snapshot keeps it findable after the reply.
    before_send = _session_entries() if not to_mirror_name else []
    if engine_notice:
        req = {"op": "send", "to": to, "text": text, "as": "agent-klabauter-engine", "engine_notice": True}
    else:
        # The router binds the reply address before the Grok adapter queues the text.
        try:
            target = own_target()
        except ValueError as exc:
            print(f"undelivered: {to}: {exc}", file=sys.stderr)
            return 1
        req = {"op": "send", "to": to, "text": text, "as_target": target, "as": "cli"}
        if me := (own_session_name() or _vibe_route(target) or _muse_route(target) or _codex_route(target)):
            req["as_session"] = me
        elif os.environ.get("COORDINATOR_PARENT_SESSION_ID") and (inherited := _parent_binding(os.environ, _session_entries())[0]):
            req["as_session"], req["as_target"] = inherited, os.environ["COORDINATOR_PARENT_SESSION_ID"]
        elif sender_from:
            req["as_session"], req["as_session_explicit"] = sender_from, True
        if sender_from and req.get("as_session") and req["as_session"] != sender_from:
            print(f"undelivered: {to}: --from {sender_from} differs from this session's resolved name {req['as_session']}", file=sys.stderr)
            return 1
        wr = _core_module("worker_records")
        if (run_id := os.environ.get(wr.RUN_ENV)) and (row_id := os.environ.get(wr.ROW_ENV)):
            req["run"], req["row"] = run_id, row_id
    try:
        resp = r.request_line(ctl, req)
    except OSError as e:
        return _print_unreachable(e, ctl)
    seen.append(resp)
    if not resp.get("ok") and resp.get("miss") is True:
        resp = _resend_after_repull(r, ctl, req, resp)
        if resp is not seen[-1]:
            seen.append(resp)
    if not resp.get("ok"):
        error = str(resp.get("error", "failed"))
        if _core_module("delivery_reason").delivery_unconfirmed(
            error, marked=resp.get("unconfirmed") is True,
        ):
            detail = error.removeprefix("not handed off: ").removeprefix("delivery failed: ")
            print(f"delivery unconfirmed: {to}: {detail}; check before resending", file=sys.stderr)
            return 0
        if resp.get("miss") is True and (typed := _typed_off_box_miss(r, ctl, to, error)):
            print(typed, file=sys.stderr)
            return 1
        if resp.get("miss") is True and not to_mirror_name and (dropped := _dropped_mirror_miss(to, error)):
            print(dropped, file=sys.stderr)
            return 1
        if req.get("run") and req.get("row"):
            try:
                _core_module("worker_records").write_refusal(req["run"], req["row"], error)
            except Exception as exc:
                print(f"warning: send refusal not recorded for the worker row: {exc}", file=sys.stderr)
        print(f"undelivered: {to}: " + error, file=sys.stderr)
        if not engine_notice and (parent := os.environ.get("COORDINATOR_PARENT_SESSION_ID")) \
                and "no unique live sender binding" in str(resp.get("error", "")):
            body = json.dumps({"phase": "REQUEST", "session_id": parent, "declared_peak_mb": "<MB>"}, separators=(",", ":"))
            print(f"next: coordinator-invoke groupem.admission_post '{body}' (replace \"<MB>\" with the integer peak)", file=sys.stderr)
            return 1
        same_stem = [n for n in resp.get("same_stem") or () if isinstance(n, str) and n]
        if same_stem:
            print("live sessions sharing its stem (pick one with --to): " + ", ".join(same_stem), file=sys.stderr)
        elif "same_stem" not in resp and resp.get("peers"):
            print("agents: " + ", ".join(resp["peers"]), file=sys.stderr)
        return 1
    _clear_send_miss(to)
    if resp.get("queued") is True:
        if _muse_target(resp) or _MUSE_ROUTE.match(to or ""):
            print(_sender_line("queued", to, resp) + _muse_queue_note(resp))
            took["accepted"] = True
            return 0
        note = ""
        if resp.get("delivers_on") == "next-prompt":
            path = resp.get("custody") if isinstance(resp.get("custody"), str) and resp["custody"] else ""
            note = f" (delivers on the leg's next prompt; custody {path or 'not written'})"
        vibe_state = _core_module("adapters.vibe").message_status(resp.get("msg_id"))
        if (idle_line := _idle_queued_line(to, resp)) is not None:
            print(idle_line)
        elif vibe_state["state"] == "drained" and _core_module("observed_state").seen_rows(resp.get("msg_id")):
            print(f"{_core_module('observed_state').render('seen')} for {to}: {resp['msg_id']} at {vibe_state.get('drained_at') or 'unknown time'}")
        elif vibe_state["state"] == "drained":
            print(_sender_line("queued", to, resp) + f" (drained at {vibe_state.get('drained_at') or 'unknown time'}; no seen receipt yet)")
        elif vibe_state["state"] == "queued":
            print(_sender_line("queued", to, resp))
        elif _vibe_shaped_reply(resp):
            print(_sender_line("queued", to, resp) + " (no spool or journal row found)")
        else:
            print(f"queued for {to}: {resp.get('msg_id') or 'awaiting consumption'}{note}")
        took["accepted"] = True
    elif resp.get("injected") is True:
        print(f"queued for {to}: {resp.get('msg_id')}")
        took["accepted"] = True
    elif resp.get("held") is True:
        print(held_line(to, resp, _caller_names(req)))
        if route := _earlier_route_line(resp, _caller_names(req)):
            print(route)
    elif resp.get("user_message_chunk") is True:
        print(f"user_message_chunk {resp.get('session_id')}")
    elif resp.get("reply"):
        print(resp["reply"])
        took["accepted"] = True
    elif resp.get("written") is True or resp.get("msg_id"):
        resolved = resp.get("resolved_to")
        shown = resolved if isinstance(resolved, str) and resolved else to
        if shown != to and not to_mirror_name and _in_typed_box(to, shown):
            to_mirror_name = _mirror_name(shown, before_send)
        if resp.get("wire_digest") and resp.get("reached") and _in_typed_box(to, resp["reached"]):
            to_mirror_name = resp["reached"]
        outcome = relay_outcome(to_mirror_name, started, resp) if to_mirror_name else {"ok": True}
        if outcome is None:
            head = (f"unconfirmed: {shown}: no far ingest ack within {RELAY_SETTLE_SECONDS}s "
                    f"({_missing_evidence(to_mirror_name, resp)}); receiver enqueue: "
                    "unknown (a cold leg can outlast this wait). ")
            if _pending_far_confirm(resp, shown, to_mirror_name, started, before_send):
                print(head + f"check with: unimatrix-send.py --status {resp['msg_id']}; verify before resending", file=sys.stderr)
            else:
                print(head + "Ask the receiving box's relay: "
                      f"`receipts {shown.partition('.')[0]} {started - 60:.0f}` lists a row per message it enqueued "
                      f"for comparison with wire digest {resp.get('wire_digest') or 'unavailable'}; verify before resending",
                      file=sys.stderr)
            return 1
        elif not outcome.get("ok"):
            state = enqueue_state(outcome)
            status = "delivery unconfirmed" if state == "unknown" else "undelivered"
            error = str(outcome.get("error", "far relay refused"))
            print(f"{status}: {shown}: {error}"
                  + _route_note(outcome) + f"; receiver enqueue: {state}"
                  + ("; the leg may have taken it, so a retry may duplicate" if state == "unknown" else ""),
                  file=sys.stderr)
            return 0 if _core_module("delivery_reason").delivery_unconfirmed(error) else 1
        elif outcome.get("side") == "mirror-out":
            print(f"{_sender_line('handed', shown, resp)}; the relay's mirror socket forwarded it onto the push channel; "
                  "no session has confirmed reading it, so check the reply or resend")
        elif to_mirror_name and outcome.get("held") is True:
            hold = {"msg_id": resp.get("msg_id"), "hold_expires_at": outcome.get("hold_expires_at")}
            print(held_line(shown, hold) + _route_note(outcome) + _advisory_note(outcome))
        elif to_mirror_name and outcome.get("queued") is True and outcome.get("injected") is not True:
            print(f"{_sender_line('queued', shown, resp)}; the live inbox took it and the recipient reads it at its next turn"
                  + _route_note(outcome) + _advisory_note(outcome))
        elif to_mirror_name and not (outcome.get("injected") is True and outcome.get("reached_session")):
            print(f"unconfirmed: {shown}: the far relay wrote the message but gave no injection evidence "
                  "(no reached_session on the live session's inbox); verify a reply before relying on it"
                  + _route_note(outcome), file=sys.stderr)
            return 1
        elif to_mirror_name:
            muse = _muse_target(resp) or outcome.get("delivery_state") is not None
            state = resp.get("delivery_state") if isinstance(resp.get("delivery_state"), str) else outcome.get("delivery_state")
            # trap: injected:true from a far relay only means the Muse adapter wrote its queue; only delivered-native is a native hand-off, and neither is seen.
            word = "handed" if (not muse or state == "delivered-native") else "queued"
            print(_sender_line(word, shown, resp) + ("" if muse else _reached_note(resp))
                  + (_muse_queue_note(resp, outcome) if muse and word == "queued" else "")
                  + _route_note(outcome) + _advisory_note(outcome))
        elif _muse_target(resp):
            native = resp.get("delivery_state") == "delivered-native"
            print(_sender_line("handed" if native else "queued", shown, resp)
                  + ("" if native else _muse_queue_note(resp))
                  + _advisory_note(outcome))
        elif resp.get("channel") == "agent-inbox":
            print(_sender_line("queued", shown, resp) + "; waiting, not yet shown to the session" + _advisory_note(outcome))
        else:
            print(f"sent to {shown}" + _reached_note(resp) + _advisory_note(outcome))
        took["accepted"] = True
    else:
        print(f"unconfirmed: router gave no delivery receipt for {to}; the message may have reached it, "
              "check before resending", file=sys.stderr)
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    sys.exit(main())
