"""Positive-witness liveness of router-written sessions-registry records (proxy faces and transport faces).

Stdlib-only, inert on import. A router stamps its own pid into every record it writes for a peer, so a
pid check on the record passes while the router lives. `peer_gone` instead asks whether the record's
actual peer has a positive death witness; there is no recency window.
"""
from __future__ import annotations

import json
from pathlib import Path

from _unimatrix import proc as _proc
from _unimatrix.paths import box_id, local_box, settings_home

HOST_SESSION_VENDORS = ("mistral", "muse", "vibe")


def _int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def router_owned(record) -> bool:
    """True for a record a router wrote for a peer or transport route, not a real session's own record."""
    if not isinstance(record, dict):
        return False
    if _int(record.get("unimatrixRouterPid")) or record.get("unimatrixTransport") is True:
        return True
    sid, pid = record.get("sessionId"), record.get("pid")
    return isinstance(sid, str) and _int(pid) and sid.startswith("peer-") and sid.endswith(f"-{pid}")


def _owner_pid(record, live_router_pids) -> "int | None":
    """The owner router pid: the stamped one, else the record pid only when it is a known router pid."""
    owner = record.get("unimatrixRouterPid")
    if _int(owner):
        return owner
    pid = record.get("pid")
    return pid if _int(pid) and pid in live_router_pids else None


def relay_mirror(record) -> bool:
    """True for a relay-owned far-box mirror record (a pushed or roster mirror), not a router face."""
    return (isinstance(record, dict) and record.get("unimatrixMirror") is True
            and record.get("unimatrixReplyInbox") is not True and not _int(record.get("unimatrixRouterPid"))
            and record.get("unimatrixTransport") is not True)


def _box_keys(record) -> list:
    keys = [record.get("unimatrixClient"), record.get("unimatrixBox"), record.get("box")]
    remote = record.get("unimatrixRemote")
    if isinstance(remote, str) and remote:
        keys.append(remote.rpartition("@")[2])
    return [k for k in keys if isinstance(k, str) and k]


def _far_mirror(record, far_rosters) -> "bool | None":
    if not isinstance(far_rosters, dict):
        return None
    socket_path = record.get("unimatrixRemoteSocket") or record.get("macSocketPath")
    if not isinstance(socket_path, str) or not socket_path:
        return None
    for key in _box_keys(record):
        rows = far_rosters.get(key)
        if rows is None:
            continue
        carried = {path for row in rows if isinstance(row, dict)
                   for path in (row.get("messagingSocketPath"), row.get("macSocketPath")) if path}
        return socket_path not in carried
    return None


def _host_session_ended(provider, sid) -> bool:
    path = settings_home() / "host-sessions" / provider / f"{sid}.json"
    try:
        row = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(row, dict) and "ended_at" in row


def _grok(record) -> "bool | None":
    host = record.get("hostPid")
    if not _int(host):
        return None
    probe = {"pid": host, "procStart": record.get("hostProcStart")}
    return _proc.holder_proven_dead(probe)


def _codex(record) -> "bool | None":
    live = _proc.codex_holder_live(record)
    return None if live is None else not live


def _agy(record, home) -> "bool | None":
    target = record.get("target")
    if not isinstance(target, str) or not target:
        return None
    exists, rec = _proc._agy_leg_record(_proc.state_dir(home), target)
    if not exists or rec is None:
        return None
    return _proc.agy_registration_dead(target, home)


def _host_session(record) -> "bool | None":
    holder = record.get("codexPid")
    if _int(holder) and _proc.holder_proven_dead({"pid": holder, "procStart": record.get("codexProcStart")}):
        return True
    target = record.get("target")
    if not isinstance(target, str) or not target:
        return None
    return True if _host_session_ended(record.get("vendor"), target) else None


def _row_identity(row, box) -> list:
    session = row.get("target") or row.get("sessionId")
    identity = [row.get("vendor") or "claude", box, session]
    if not session:
        identity.extend([row.get("messagingSocketPath"), row.get("pid"), row.get("procStart") or row.get("startedAt")])
    return identity


def _identity_backed(identity, session_rows) -> bool:
    for row in session_rows:
        if not isinstance(row, dict) or row.get("unimatrixTransport") or not row.get("messagingSocketPath"):
            continue
        row_box = box_id(row.get("unimatrixBox") or row.get("box") or local_box())
        if _row_identity(row, row_box) == list(identity) and _proc.entry_live(row):
            return True
    return False


def _transport(record, bindings, session_rows) -> "bool | None":
    if bindings is None or session_rows is None:
        return None
    binding = bindings.get(record.get("name"))
    if not isinstance(binding, dict):
        return None
    local = local_box()
    for key in ("source_id", "destination_id"):
        identity = binding.get(key)
        if not identity or len(identity) < 3 or box_id(identity[1]) != local:
            continue
        if not _identity_backed(identity, session_rows):
            return True
    return False


def peer_gone(record, *, live_router_pids, legs_home=None, transport_bindings=None, session_rows=None,
              far_rosters=None) -> "bool | None":
    """True: the record's peer has a positive death witness. False: the peer is positively live. None: no witness, keep.

    A record that is not router- or relay-written (a real session's own) is never judged. A router-written record
    whose stamped owner router pid is absent from `live_router_pids` is gone; an unstamped record has an owner only
    when its pid is itself a live router pid. Otherwise the peer is judged by vendor: grok by hostPid/hostProcStart,
    codex by its holder, agy by its leg record, mistral/muse/vibe by a proven-dead codexPid/codexProcStart
    holder or the host-session ended stamp, and a transport face by its bound identities in `transport_bindings`
    (face name -> binding) against `session_rows`. A relay-owned far mirror is gone when its far box's roster in
    `far_rosters` (box key -> rows, None when unreadable) no longer carries the mirrored socket.
    """
    if relay_mirror(record):
        return _far_mirror(record, far_rosters)
    if not router_owned(record):
        return None
    owner = _owner_pid(record, live_router_pids)
    if _int(record.get("unimatrixRouterPid")) and owner not in live_router_pids:
        return True
    vendor = record.get("vendor")
    if record.get("unimatrixTransport") is True or vendor == "transport":
        return _transport(record, transport_bindings, session_rows)
    if vendor == "grok":
        return _grok(record)
    if vendor == "codex":
        return _codex(record)
    if vendor == "agy":
        return _agy(record, legs_home)
    if vendor in HOST_SESSION_VENDORS:
        return _host_session(record)
    return None
