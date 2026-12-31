"""Verified sender role for cross-box Unimatrix frames: attest a session, resolve a frame, annotate it.

Stdlib-only and inert on import; the engine and the liveness stamp are imported on first use.
"""
from __future__ import annotations

import json
import re

from _unimatrix import protocol

ROLE_FIELD = "unimatrixSenderRole"
ROLES = ("group-em", "none", "unknown")
FAR_SEEN_FIELD = "unimatrixFarSeen"
FRESH_SECONDS = 120
REASONS = ("no_authenticated_peer", "stale_roster", "attestation_unknown", "not_confirmed",
           "ambiguous_sender", "relayed_by_transport_face", "sender_unresolved")
HEADER_ATTRS = ("from-role", "role-box", "role-status", "role-reason")
FRAME_FIELD = "senderRole"
_GROUP_EM = "group-em"
VERIFY_HINT = ("to verify group-em standing, confirm the sender's session row in the Unimatrix roster holds "
               "unimatrixSenderRole=group-em, or ask the sender's box for its Group EM nomination holder")

_RE = {}


def _re(key, pattern, flags=0) -> re.Pattern:
    if key not in _RE:
        _RE[key] = re.compile(pattern, flags)
    return _RE[key]


def attest(session_id, holder=None) -> dict:
    """{"role": "group-em"|"none"|"unknown"} for `session_id` from the box-wide holder.

    group-em only when the holder record is live and names exactly this session; an engine that
    cannot be imported or read is "unknown", never "none"."""
    if holder is None:
        try:
            import lib  # noqa: F401 - puts coordinator/bin/lib on sys.path
            from cc_invoke import require_dispatch_engine_on_path

            require_dispatch_engine_on_path()
            from coordinator_core.group_em import nomination
            holder = nomination.box_holder()
        except Exception:  # noqa: BLE001 - any read fault is "could not verify", not "no role"
            return {"role": "unknown"}
    if not isinstance(holder, dict):
        return {"role": "none"}
    sid = holder.get("session_id")
    if holder.get("live") is True and isinstance(sid, str) and sid and sid == session_id:
        return {"role": _GROUP_EM}
    return {"role": "none"}


def _claims_role(name) -> bool:
    """True when a session name claims the Group EM role; a teammate's `group-em-assistant` never does."""
    base = str(name or "").partition(".")[0].lower()
    return base != "group-em-assistant" and protocol.role_of(base) == _GROUP_EM


def _address(value) -> str:
    """A socket or named-pipe address normalised for equality; empty for a non-address."""
    if not isinstance(value, str):
        return ""
    text = value.removeprefix("uds:")
    if text[:2] in ("\\\\", "//"):
        return text.replace("/", "\\").casefold()
    return text


def _row_box(row) -> str:
    raw = row.get(protocol.BOX_FIELD) or row.get("box") or row.get("unimatrixRemote") or ""
    return protocol.box_id(raw) if raw else ""


def _far_rows(rows, box) -> list:
    """Far-roster mirrors on `box`, one per sessionId; a pushed mirror is a claim and never counts."""
    seen, out = set(), []
    for row in rows or ():
        if not isinstance(row, dict) or not row.get("unimatrixRemote") or row.get("unimatrixMirror"):
            continue
        if _row_box(row) != box:
            continue
        sid = row.get("sessionId")
        key = sid if isinstance(sid, str) and sid else id(row)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def _fresh(row, now) -> bool:
    from _unimatrix.proc import stamp_fresh
    return stamp_fresh(row, FAR_SEEN_FIELD, FRESH_SECONDS, now)


def _verdict(status, reason, box) -> dict:
    return {"role": _GROUP_EM, "status": status, "reason": reason, "box": box}


def sender_role(frame, rows, peer_box, now=None) -> dict | None:
    """The verified-or-unverified role verdict for a cross-box frame, or None when no role is in play.

    `rows` are session rows; only far-roster mirrors on the authenticated `peer_box` are consulted.
    Returns {"role", "status", "reason", "box"}; "box" is the authenticated box, never the frame's own."""
    if not isinstance(frame, dict):
        return None
    sender, display, _body = protocol.parse_inbound(frame)
    claimed = _claims_role(display) or _claims_role(frame.get("from_name"))
    if not peer_box or not str(peer_box).strip():
        return _verdict("unverified", "no_authenticated_peer", "") if claimed else None
    box = protocol.box_id(peer_box)
    far = _far_rows(rows, box)
    box_has_holder = any(row.get(ROLE_FIELD) == _GROUP_EM for row in far)

    def unresolved(reason) -> dict | None:
        return _verdict("unverified", reason, box) if claimed or box_has_holder else None

    provenance = frame.get("provenance")
    if isinstance(provenance, dict) and provenance.get("vendor") == "transport":
        return unresolved("relayed_by_transport_face")
    addr = _address(sender)
    matches = [row for row in far if addr and addr in (_address(row.get("macSocketPath")),
                                                       _address(row.get("messagingSocketPath")))]
    if not matches and not provenance:
        names = {display, str(display).partition(".")[0]} - {""}
        matches = [row for row in far if row.get("unimatrixFarName") in names]
    if not matches:
        return unresolved("sender_unresolved")
    if len(matches) > 1:
        return unresolved("ambiguous_sender")
    row = matches[0]
    said = row.get(ROLE_FIELD)
    if not _fresh(row, now):
        return _verdict("unverified", "stale_roster", box) if claimed or said in (_GROUP_EM, "unknown") else None
    if said == _GROUP_EM:
        return _verdict("verified", "roster", box)
    if said == "none":
        return _verdict("unverified", "not_confirmed", box) if claimed else None
    if said == "unknown" or claimed:
        return _verdict("unverified", "attestation_unknown", box)
    return None


def _value(text) -> str:
    return re.sub(r'[\x00-\x1f"<>]', "'", str(text))


def _strip_header(header) -> str:
    if _re("plain", r'<cross-session-message(?: [a-z-]+="[^"<>]*")*').fullmatch(header):
        # trap: cutting inside a quoted value joins it with the next one, into an address or name nobody checked.
        kept = "".join(f' {key}="{_neutral_text(value)}"' for key, value in
                       _re("pairs", r' ([a-z-]+)="([^"]*)"').findall(header) if key not in HEADER_ATTRS)
        return "<cross-session-message" + kept
    pattern = _re("strip", r"[\s/]*(?<![\w-])(?:" + "|".join(HEADER_ATTRS) + r")\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>\"']*)",
                  re.I)
    while True:
        stripped = pattern.sub("", header)
        if stripped == header:
            return header
        header = stripped


def _neutral_text(text) -> str:
    return _re("names", r"(?<!unverified-)(" + "|".join(HEADER_ATTRS) + ")", re.I).sub(r"unverified-\1", text)


def _neutral(value) -> object:
    """`value` with every role attribute name prefixed `unverified-`; `value` itself when it holds none."""
    text = json.dumps(value)
    out = _neutral_text(text)
    return value if out == text else json.loads(out)


def _head(content) -> str:
    """The leading wrapper header of `content` by its widest reading, '' when there is none: any case, after
    any whitespace, and past a `>` inside a quoted value. A receiver may read a header the strict wrapper
    pattern does not."""
    found = [m.group(0) for m in (
        _re("head", r"^\s*<cross-session-message[^>]*>", re.I).match(content),
        _re("head_quoted", r"""^\s*<cross-session-message(?:"[^"]*"|'[^']*'|[^>"'])*>""", re.I).match(content)) if m]
    return max(found, key=len, default="")


def escape_body(text) -> str:
    """`text` with every complete cross-session-message tag and `[Unimatrix sender role: ...]` line made inert.

    Only the opening `<` of a tag (`&lt;`) and the `[` of a verdict (`&#91;`) change; every other byte is kept
    and a second application changes nothing. A tag is complete when a `>` follows it, quoted or not."""
    if not isinstance(text, str):
        return text
    text = _re("esc_tag", r"<(?=/?cross-session-message(?![\w-])[^>]*>)", re.I).sub("&lt;", text)
    return _re("esc_verdict", r"\[(?=[ \t]*Unimatrix[ \t]+sender[ \t]+role[ \t]*:[^\]\r\n]*\])", re.I).sub("&#91;", text)


def _escape_deep(value) -> object:
    """`value` with every string inside it passed through `escape_body`; `value` itself when nothing changes."""
    if isinstance(value, str):
        return escape_body(value)
    if isinstance(value, list):
        items = [_escape_deep(v) for v in value]
        return value if items == value else items
    if isinstance(value, dict):
        items = {k: _escape_deep(v) for k, v in value.items()}
        return value if items == value else items
    return value


def _escape_rest(rest) -> str:
    """`rest` (what follows a wrapper's opening tag) escaped, but for the one closing tag that ends it."""
    close = _re("close", r"</cross-session-message[ \t]*>\s*\Z", re.I).search(rest)
    cut = close.start() if close else len(rest)
    return escape_body(rest[:cut]) + rest[cut:]


def escape_frame(frame) -> dict:
    """`frame` with look-alike tags in its message body escaped and nothing else touched; `frame` itself when none."""
    message = frame.get("message") if isinstance(frame, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        header = _head(content)
        new = header + _escape_rest(content[len(header):]) if header else escape_body(content)
    else:
        new = _escape_deep(content)
    return frame if new == content else {**frame, "message": {**message, "content": new}}


def annotate(frame, result) -> dict:
    """`frame` with any sender-supplied role removed and `result` written as the receiver's own verdict.

    Only text in message.content is read as a wrapper; a role name anywhere else in the frame is neutralised.
    Strips frame["senderRole"] and the from-role / role-box / role-status / role-reason attributes of
    the outer wrapper header, then sets frame["senderRole"] and, when a wrapper exists, those
    attributes. The body is escaped by `escape_body`, apart from the leading header and the one closing tag
    that ends the content; the input is not mutated. Nothing to strip, add or escape returns `frame` itself."""
    if not isinstance(frame, dict):
        return frame
    out = {k: v for k, v in frame.items() if not (isinstance(k, str) and k.lower() == FRAME_FIELD.lower())}
    message = frame.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    text = isinstance(content, str)
    out = {k: v if k == "message" and text else _neutral(v) for k, v in out.items()}
    if text:
        message = {k: v if k == "content" else _neutral(v) for k, v in message.items()}
        out["message"] = message
    elif isinstance(message, dict) and "content" in message:
        out["message"] = {**out["message"], "content": _escape_deep(out["message"].get("content"))}
    changed = out != frame
    new_content = content
    if text:
        header = _head(content)
        if header:
            stripped = _strip_header(header[:-1])
            added = ""
            if result and protocol.wrapper_re().match(content):
                added = f' from-role="{_value(result["role"])}" role-box="{_value(result.get("box", ""))}"' \
                        f' role-status="{_value(result["status"])}"'
                if result["status"] != "verified":
                    added += f' role-reason="{_value(result.get("reason", ""))}"'
            line = ""
            if result and result.get("hint") and result["status"] != "verified" and added:
                line = f"\n[Unimatrix sender role: unverified ({_value(result.get('reason', ''))}); {_value(result['hint']).replace(']', ')')}]"
            new_content = stripped + added + ">" + line + _escape_rest(content[len(header):])
        else:
            new_content = escape_body(content)
    if result:
        info = {"role": result["role"], "status": result["status"], "box": result.get("box", "")}
        if result["status"] != "verified":
            info["reason"] = result.get("reason", "")
            if result.get("hint"):
                info["hint"] = result["hint"]
        out[FRAME_FIELD] = info
        changed = True
    if new_content != content:
        out["message"] = {**message, "content": new_content}
        changed = True
    return out if changed else frame


__all__ = ["FRAME_FIELD", "FRESH_SECONDS", "HEADER_ATTRS", "REASONS", "ROLE_FIELD", "ROLES",
           "annotate", "attest", "escape_body", "escape_frame", "sender_role"]
