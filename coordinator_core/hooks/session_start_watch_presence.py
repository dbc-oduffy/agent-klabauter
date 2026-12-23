"""coordinator_core.hooks.session_start_watch_presence — SessionStart op:
state who holds this repo's Group EM standing, the watch heartbeat's own
verdict, and who holds the Uhura comms channel, as one `additionalContext`
line-set.

Port of: coordinator-content-repo `coordinator/hooks/scripts/session-start-watch-presence.py`
(PM order: warm-hook migration, agent-klabauter slice). Same three facts, same
never-a-solicitation posture, same silent-on-nothing-to-say contract.

Shape change from the DoE source: the DoE script shells a subprocess-free
but FILE-PATH import of `coordinator/skills/group-em/watch_heartbeat.py`
(`_watch_module.resolve_watch_module`) and of `coordinator/bin/uhura-mode.py`.
Both legs are read in-process here instead:

- The watch-liveness leg reads `coordinator_core.group_em.watch_heartbeat
  .read_liveness`, the SAME reader `ops/group_em_enter.py`'s own
  `watch_liveness` leg already uses — one watch-record reader in this
  engine, not two independently drifting ones.
- The Uhura leg has no existing port in this engine (`grep -ri uhura
  coordinator_core/` finds nothing). `_read_uhura_record` below is a
  MINIMAL port of `uhura-mode.py::read_record` — same record path
  (`<settings_home>/state/uhura/<repo_key>.json`, via
  `coordinator_core.group_em.atomic_record.settings_home`/`repo_key`, the
  identical helpers `read_record`'s own docstring says its DoE sibling
  shares with the Group EM record), same schema-version fencing, same
  never-raises contract. Not a new module: `uhura-mode.py` is a CLI with a
  write path (`enter`/`stand_down`) this hook never needs: only the read
  leg is ported, inline, because there is nothing else here to hang a
  package on yet.

PARITY GAP, NAMED RATHER THAN SILENTLY DROPPED: `read_liveness` here never
returns a `vacant` verdict (holder-session-no-longer-live) — the DoE reader
still models one, but `coordinator_core.group_em.watch_heartbeat.read_liveness`
already OMITTED it on this side by an accepted `overengineering-reviewer`
finding (see that function's own docstring): no in-repo caller ever passed
the `agents` join that verdict requires, and a watcher that exited stops
stamping and reads `stale` on the next tick anyway — same finding, better
evidence. This hook therefore renders `stale`/`armed`/`absent` only; a
`vacant`-worded presence line never fires and holder-named `stale` output
covers the same case.

Contract, unchanged: never blocks, never raises past this handler, silent
(`no_advisory()`) when there is nothing to report.
"""

from __future__ import annotations

import ipaddress
import json
import os
import time
from pathlib import Path
from typing import Any, Optional

from coordinator_core._hook_envelope import payload_of
from coordinator_core.group_em import atomic_record
from coordinator_core.group_em import box_registry
from coordinator_core.group_em import nomination
from coordinator_core.group_em import watch_heartbeat as group_em_watch_heartbeat
from coordinator_core.hooks._envelope import context_only, no_advisory
from coordinator_core.ipc import register_op
from coordinator_core import request_cwd

_UHURA_SCHEMA_VERSION = 1


def _read_uhura_record(repo_root: str) -> Optional[dict]:
    """Minimal port of DoE `uhura-mode.py::read_record`. Never raises."""
    try:
        path = atomic_record.settings_home() / "state" / "uhura" / f"{atomic_record.repo_key(repo_root)}.json"
        if not path.is_file():
            return None
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            return None
        if int(record.get("schema_version") or 0) > _UHURA_SCHEMA_VERSION:
            return None
        return record
    except Exception:  # noqa: BLE001 -- read leg must degrade to silence, never raise
        return None


def render_watch_line(liveness: dict) -> Optional[str]:
    verdict = (liveness or {}).get("verdict")
    if not verdict:
        return None
    if verdict == "unknown":
        return f"GROUP EM WATCH: UNKNOWN ({liveness.get('reason') or 'no evidence'})"
    return f"GROUP EM WATCH: {verdict}"


def render_presence_line(liveness: dict) -> Optional[str]:
    if not liveness:
        return None
    holder_name = liveness.get("holder_name")
    holder_session_id = liveness.get("holder_session_id")
    if not holder_name and not holder_session_id:
        return None
    if holder_name:
        address = group_em_watch_heartbeat.qualify_address(holder_name, liveness.get("holder_host"))
        return (
            f"Group EM standing is held by {address}, reachable by that name. Its "
            "direction on this repo carries PM-delegated authority -- act, no round trip."
        )
    return (
        f"Group EM standing is held by session {holder_session_id}, whose registry row "
        "carries no name -- `ListAgents` resolves it."
    )


def render_uhura_line(record: Optional[dict]) -> Optional[str]:
    if not record:
        return None
    holder = record.get("peer_name") or record.get("session_id")
    if not holder:
        return None
    reach = "" if record.get("peer_name") else " (`ListAgents` names it)"
    return (
        f"Uhura channel: {holder}{reach}. Its relayed PM rulings carry the PM's "
        "authority -- act, no round trip. Unproven live: if silent, treat unheld."
    )


def _unknown_liveness(reason: str) -> dict:
    return {"verdict": "unknown", "reason": reason}


def _remote_holder() -> Optional[dict]:
    """The live Group EM on another box per the remote-roster snapshots, else None. Never raises."""
    try:
        holder = nomination.fleet_holder()
    except Exception:  # noqa: BLE001
        return None
    return holder if isinstance(holder, dict) and holder.get("remote") else None


def _remote_host(box_id: object) -> Optional[str]:
    """The ssh host the box registry holds for `box_id`, else None. Never raises."""
    try:
        for row in box_registry.read_boxes():
            if row.get("box_id") == box_id:
                host = (row.get("transport") or {}).get("host")
                if not isinstance(host, str) or not host:
                    return None
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    return host
                return None
    except Exception:  # noqa: BLE001
        pass
    return None


def resolve_watch_liveness(repo_root: str, now: float) -> Optional[dict]:
    """The watch liveness for the box's Group EM, read from the G-EM home's heartbeat
    (`nomination.box_holder`'s record `repo_root`) whatever the session's cwd.

    When the local holder is absent or not live and `nomination.fleet_holder` finds a live Group EM
    on another box, that holder is named with verdict `unknown` (its heartbeat is per-box).

    Only a fresh heartbeat stamped by the live box holder reads `armed`; a missing, expired,
    foreign-holder or dead-holder heartbeat reads `unknown`. With no box holder on record the
    cwd heartbeat is read as before, with stale/absent likewise `unknown`. Never raises."""
    try:
        box = nomination.box_holder()
    except Exception:  # noqa: BLE001
        box = None
    if not (isinstance(box, dict) and box.get("live")):
        remote = _remote_holder()
        if remote is not None:
            return {
                "verdict": "unknown",
                "reason": f"holder is on box {remote.get('box_id')}; its heartbeat is not read here",
                "holder_session_id": remote.get("session_id"),
                "holder_name": remote.get("peer_name"),
                "holder_host": remote.get("host") or _remote_host(remote.get("box_id")),
            }
    root = repo_root
    if isinstance(box, dict) and isinstance(box.get("repo_root"), str) and box["repo_root"]:
        root = box["repo_root"]
    else:
        box = None
    try:
        liveness = group_em_watch_heartbeat.read_liveness(root, now)
    except Exception:  # noqa: BLE001
        return _unknown_liveness("heartbeat unreadable")
    if box is None:
        if liveness.get("verdict") != group_em_watch_heartbeat.VERDICT_ARMED:
            return _unknown_liveness("no live holder on record")
        return liveness
    if not box.get("live"):
        return _unknown_liveness("holder session is not live")
    box_sid = box.get("session_id")
    stamped_name = None
    stamped_host = None
    if liveness.get("verdict") != group_em_watch_heartbeat.VERDICT_ARMED:
        liveness = _unknown_liveness("heartbeat missing or expired")
    elif liveness.get("holder_session_id") != box_sid:
        liveness = _unknown_liveness("heartbeat names a different holder")
    else:
        stamped_name = liveness.get("holder_name")
        stamped_host = liveness.get("holder_host")
    liveness["holder_session_id"] = box_sid
    liveness["holder_name"] = box.get("peer_name") or stamped_name
    liveness["holder_host"] = stamped_host
    return liveness


def compute_context(payload: dict) -> Optional[str]:
    cwd = payload.get("cwd")
    repo_root = cwd if isinstance(cwd, str) and cwd else request_cwd.current()

    liveness = resolve_watch_liveness(repo_root, time.time())

    presence_line = render_presence_line(liveness) if liveness else None
    watch_line = render_watch_line(liveness) if liveness else None

    try:
        uhura_record = _read_uhura_record(repo_root)
    except Exception:  # noqa: BLE001
        uhura_record = None
    uhura_line = render_uhura_line(uhura_record)

    lines = [line for line in (presence_line, watch_line, uhura_line) if line]
    if not lines:
        return None
    return "\n".join(lines)


@register_op("hooks.session_start_watch_presence")
def _handler(params: dict, repo_root=None) -> dict:
    params = payload_of(params)
    try:
        additional_context = compute_context(params)
    except Exception:  # noqa: BLE001 -- SessionStart never blocks
        additional_context = None

    if not additional_context:
        return no_advisory()
    return context_only("SessionStart", additional_context)
