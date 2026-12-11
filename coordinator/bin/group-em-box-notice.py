#!/usr/bin/env python3
"""group-em-box-notice — compute the box-wide Group EM notice and its exact recipients.

The Group EM standing is box-wide: every live named session on the box, in any repo, is told once
when a holder takes the role and once when it ends. A hook has no transport to a peer session
(`SendMessage` is a model tool), so this module makes the notice mechanical up to the send: it
enumerates the recipients from the box roster, renders the one message text, and records an
introduction only after the holder confirms a send. The holder discharges the sends it prints.

`--kind entered`  recipients and text. A peer already introduced by this holder is not listed
                  again (re-entry is a refresh). Nothing is recorded by the render.
`--kind entered --record-sent PEER`
                  records one introduction row in the holder's send log after a successful send;
                  a failed write exits 1 and is retried, a repeat is a no-op.
`--kind ended`    stands the nomination down (holder-matched) and prints the no-Group-EM notice for
                  every live named session. Run it as the last act before the holder's session ends.

The holder defaults to the ambient session (`resolve_session_id`), so a Codex caller passes no flag.
The text asks nothing (no question mark) and states that no reply is wanted — the § Owed
introductions content rules in `skills/group-em/SKILL.md`. The introduction row is a send-log row
type `_cooldown_remaining` never reads: `intro_key` / `introduced_at`, no `offer_key`.

NEGATIVE SPEC: never sends, never passes `--supersede`, writes only the holder's own send log and
(for `ended`) the nomination records through the engine's `nomination.stand_down`.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Optional

#: Bound by `_bootstrap()`: importing this file touches neither `sys.path` nor the engine.
nomination = None
peer_roster = None
send_pass = None
NOTICE_ENDED = None
NOTICE_ENTERED = None
box_recipients = None
render_notice = None


def _bootstrap() -> None:
    """Put the engine on `sys.path` and bind the engine names the rest of the file reads."""
    global nomination, NOTICE_ENDED, NOTICE_ENTERED, box_recipients, render_notice
    global peer_roster, send_pass
    if send_pass is not None:
        return
    try:
        import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
        from cc_invoke import require_dispatch_engine_on_path

        require_dispatch_engine_on_path()
    except (ImportError, RuntimeError):
        pass  # engine already importable (tests, installed layout); a real miss fails below

    from coordinator_core.group_em import nomination as _nomination
    from coordinator_core.group_em import box_notice as _bn
    from coordinator_core.group_em import send_pass as _send_pass
    from coordinator_core.session import peer_roster as _peer_roster

    nomination = _nomination
    peer_roster, send_pass = _peer_roster, _send_pass
    NOTICE_ENDED, NOTICE_ENTERED = _bn.NOTICE_ENDED, _bn.NOTICE_ENTERED
    box_recipients, render_notice = _bn.box_recipients, _bn.render_notice


def fetch_live_agents(repo_root: str) -> Optional[list[dict[str, Any]]]:
    """The box roster (every repo), one dict per live session; `None` when it cannot be read (an
    empty box is `[]`, a failed read is not the same fact).

    A Codex subagent or child of another session is not an addressable peer and is dropped, as is
    any id that is not a safe session id (`codex:<run>` exec rows)."""
    from coordinator_core.session.machinery_paths import safe_session_id

    try:
        rows = peer_roster.build_roster(
            repo_root=repo_root, box_wide=True, raise_on_failure=True,
            raise_on_empty_snapshot=True,
        )
    except (OSError, RuntimeError):
        return None
    agents: list[dict[str, Any]] = []
    for row in rows:
        if not safe_session_id(row.session_id):
            continue
        parent = getattr(row, "parent_session_id", None)
        if row.kind == "codex" and (parent or row.role == peer_roster.ROLE_SUBAGENT):
            continue
        agents.append({"sessionId": row.session_id, "name": row.name, "cwd": row.cwd or ""})
    return agents


def _same_session(a: Any, b: Any) -> bool:
    return isinstance(a, str) and a == b


def holder_identity(agents: list[dict[str, Any]], session_id: str) -> dict[str, Optional[str]]:
    """The holder's own SendMessage name, read from the live enumeration by session id."""
    for agent in agents:
        if isinstance(agent, dict) and _same_session(agent.get("sessionId"), session_id):
            name = agent.get("name")
            return {"sessionId": session_id, "name": name if isinstance(name, str) and name else None}
    return {"sessionId": session_id, "name": None}


def _introduced(repo_root: str, holder_sid: str) -> set[str]:
    return {
        r.get("intro_key")
        for r in send_pass.read_send_log(repo_root, holder_sid)
        if r.get("kind") == "introduction" and isinstance(r.get("intro_key"), str)
    }


def _record_introduction(repo_root: str, holder_sid: str, peer_sid: str) -> bool:
    path = send_pass.send_log_path(repo_root, holder_sid)
    intro_key = send_pass.offer_key(holder_sid, peer_sid)
    if intro_key in _introduced(repo_root, holder_sid):
        return True
    row = json.dumps(
        {
            "kind": "introduction",
            "intro_key": intro_key,
            "introduced_at": time.time(),
        },
        sort_keys=True,
    )
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(row + "\n")
    except OSError:
        return False
    return True


def build_notice(
    kind: str,
    repo_root: str,
    session_id: str,
    *,
    agents: Optional[list[dict[str, Any]]] = None,
    skip_session_ids: frozenset = frozenset(),
) -> dict[str, Any]:
    """Recipients and text for `kind`. `entered` filters peers already introduced; nothing is
    recorded here (see `_record_introduction`)."""
    _bootstrap()
    if agents is None:
        agents = fetch_live_agents(repo_root)
    if agents is None:
        # Unknown, not empty: telling nobody would read as "nobody to tell".
        holder: dict[str, Optional[str]] = {"sessionId": session_id, "name": None}
        return {
            "kind": kind,
            "holder": holder,
            "message": render_notice(kind, holder),
            "recipients": [],
            "agents_unknown": True,
        }
    holder = holder_identity(agents, session_id)
    recipients = box_recipients(agents, session_id, skip_session_ids)
    if kind == NOTICE_ENTERED:
        done = _introduced(repo_root, session_id)
        recipients = [
            r for r in recipients if send_pass.offer_key(session_id, r["sessionId"]) not in done
        ]
    return {
        "kind": kind,
        "holder": holder,
        "message": render_notice(kind, holder),
        "recipients": recipients,
    }


def render_sends_block(notice: dict[str, Any]) -> str:
    """The exact sends owed, as prose lines for an `additionalContext` or a terminal."""
    if notice.get("agents_unknown"):
        return (
            f"BOX NOTICE UNKNOWN ({notice['kind']}): the box roster could not be read, so the live "
            "sessions could not be enumerated and nothing was recorded. Re-run this command."
        )
    recipients = notice["recipients"]
    if not recipients:
        return "BOX NOTICE: no live named session to tell."
    lines = [
        f"BOX NOTICE OWED ({notice['kind']}): SendMessage this text to each of "
        f"{len(recipients)} live session(s), this turn. It is informational, interrupts nothing, "
        "and exempt from § Send pass's gates.",
        "  Match each recipient to its exact live session ID before sending.",
        f"  text: {notice['message']}",
        "  to: " + ", ".join(f"{r['name']} ({r['sessionId']})" for r in recipients),
    ]
    if notice["kind"] == NOTICE_ENTERED:
        lines.append(
            "  After each successful send, run group-em-box-notice --kind entered "
            "--record-sent <peer-session-id> with the same repo and holder identity."
        )
    return "\n".join(lines)


def render_sends_pointer(notice: dict[str, Any]) -> str:
    """The injected form of `render_sends_block`: the count owed and the command that prints the sends."""
    if notice.get("agents_unknown"):
        return f"BOX NOTICE UNKNOWN ({notice['kind']}): roster unreadable; re-run group-em-box-notice."
    recipients = notice["recipients"]
    if not recipients:
        return "BOX NOTICE: no live named session to tell."
    return (
        f"BOX NOTICE OWED ({notice['kind']}): SendMessage {len(recipients)} live session(s) this turn; "
        f"text and recipients: group-em-box-notice --kind {notice['kind']} --no-record"
    )


def stand_down_holder(repo_root: str, session_id: str) -> dict[str, Any]:
    # Exit codes are the stable stand-down contract (5: not the holder).
    result = nomination.stand_down(repo_root, session_id)
    return {"ok": result.ok, "exit_code": result.exit_code, "message": result.message}


def main(argv: Optional[list[str]] = None) -> int:
    _bootstrap()
    from coordinator_core.session.core import resolve_session_id
    from coordinator_core.session.machinery_paths import safe_session_id

    parser = argparse.ArgumentParser(
        prog="group-em-box-notice",
        description="Compute the box-wide Group EM notice and its recipients. Never sends.",
    )
    parser.add_argument("--kind", required=True, choices=(NOTICE_ENTERED, NOTICE_ENDED))
    parser.add_argument("--repo", help="repo root of the standing; default cwd")
    parser.add_argument("--session-id", help="the holder; default the ambient session")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--no-record", action="store_true", help="accepted; a render never records")
    mode.add_argument("--record-sent", metavar="PEER_SESSION_ID", help="record a successful introduction")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    repo_root = args.repo or os.getcwd()
    session_id = args.session_id or resolve_session_id()
    if not session_id:
        print("group-em-box-notice: no session id (pass --session-id)", file=sys.stderr)
        return 2

    if not safe_session_id(session_id):
        parser.error("invalid holder session id")
    if args.record_sent is not None:
        peer = args.record_sent
        if args.kind != NOTICE_ENTERED or not safe_session_id(peer) or peer == session_id:
            parser.error("--record-sent requires --kind entered and a valid peer session id")
        recorded = _record_introduction(repo_root, session_id, peer)
        if args.json:
            print(json.dumps({"sessionId": peer, "recorded": recorded}))
        elif recorded:
            print(f"Introduction recorded for {peer}.")
        else:
            print(f"Introduction log write failed for {peer}. Retry --record-sent.", file=sys.stderr)
        return 0 if recorded else 1

    notice = build_notice(args.kind, repo_root, session_id)
    code = 0
    if args.kind == NOTICE_ENDED:
        notice["stand_down"] = stand_down_holder(repo_root, session_id)
        # Exit 5 (not the holder): announcing an ending that did not happen is worse than
        # silence, so the recipient list is emptied.
        if notice["stand_down"]["exit_code"] == 5:
            notice["recipients"] = []
            code = 5
    if notice.get("agents_unknown") and code == 0:
        code = 3
    if args.json:
        print(json.dumps(notice, indent=2))
    else:
        print(render_sends_block(notice))
        if "stand_down" in notice:
            print(f"stand-down: {notice['stand_down']['message']}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
