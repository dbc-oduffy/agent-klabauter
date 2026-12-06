"""Remote roster snapshots: the last-known live sessions of each non-local box, read from files.

One snapshot per box at ``<directory>/remote-roster/<box_id>.json`` (``directory`` is the primary's
``state/group-em``), shaped ``{box_id, fetched_at, ok, sessions: [{session_id, name, cwd, status,
address, role, headless}], ended: [{session_id, ended_at, signal, headless}]}``; ``headless`` is True
only when the publishing box's own transcript marks the session non-interactive. An ``ended`` entry
carries it too, judged at the departure, so a worker that left before its row was ever marked stays a worker. ``read_snapshot`` is the watch-tick reader: one listdir plus one open per snapshot,
never a spawn. A stale, unreadable or ``ok=false`` snapshot reads ``reachable=False``.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

from coordinator_core.group_em import box_registry

SNAPSHOT_DIR = "remote-roster"
SNAPSHOT_TTL_S = 120.0


def snapshot_path(directory: Path, box_id: str) -> Path:
    """Where ``box_id``'s snapshot lives; raises ValueError for an unsafe box id."""
    if not box_registry._valid_id(box_id):
        raise ValueError(f"invalid box id: {box_id!r}")
    return Path(directory) / SNAPSHOT_DIR / (box_id + ".json")


def _load(path: Path, now: float, ttl_s: float) -> dict:
    down = {"reachable": False, "sessions": []}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.loads(fh.read())
    except (OSError, ValueError):
        return down
    if not isinstance(data, dict) or data.get("ok") is not True:
        return down
    fetched = data.get("fetched_at")
    sessions = data.get("sessions")
    if isinstance(fetched, bool) or not isinstance(fetched, (int, float)):
        return down
    if now - fetched > ttl_s or not isinstance(sessions, list):
        return down
    return {
        "reachable": True,
        "sessions": [s for s in sessions if isinstance(s, dict)],
        "ended": _ended_entries(data.get("ended")),
    }


def read_snapshot(
    directory: Path,
    now: Optional[float] = None,
    ttl_s: float = SNAPSHOT_TTL_S,
    local_id: Optional[str] = None,
) -> dict:
    """``{box_id: {"reachable": bool, "sessions": [...]}}`` for every non-local snapshot file."""
    when = time.time() if now is None else now
    skip = local_id if local_id is not None else box_registry.local_box_id()
    base = Path(directory) / SNAPSHOT_DIR
    try:
        names = sorted(n for n in os.listdir(base) if n.endswith(".json"))
    except OSError:
        return {}
    out: dict = {}
    for name in names:
        box_id = name[: -len(".json")]
        if box_id == skip or not box_registry._valid_id(box_id):
            continue
        out[box_id] = _load(base / name, when, ttl_s)
    return out


REFRESH_INTERVAL_S = SNAPSHOT_TTL_S / 2
_FIELDS = ("session_id", "name", "cwd", "status", "address", "role", "headless")
_PUBLISHED_FIELDS = _FIELDS + ("pid",)
#: Seconds an ``ended`` / ``pending_end`` entry is carried; watch reads it from here.
ENDED_TTL_S = 7 * 24 * 3600
SIGNAL_PID_DEAD = "pid_dead"
SIGNAL_ROOT_GONE = "root_gone"


def _ended_entries(rows: object) -> list:
    """Well-formed ``{session_id, ended_at, signal}`` dicts of ``rows``; anything else is dropped."""
    if not isinstance(rows, list):
        return []
    out = []
    for e in rows:
        if not (isinstance(e, dict) and isinstance(e.get("session_id"), str) and e["session_id"]):
            continue
        at = e.get("ended_at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        entry = {"session_id": e["session_id"], "ended_at": at, "signal": e.get("signal")}
        if e.get("headless") is True:
            entry["headless"] = True
        out.append(entry)
    return out


def _pending_entries(rows: object) -> list:
    if not isinstance(rows, list):
        return []
    out = []
    for e in rows:
        if not (isinstance(e, dict) and isinstance(e.get("session_id"), str) and e["session_id"]):
            continue
        at = e.get("first_absent_at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            continue
        entry = {
            "session_id": e["session_id"],
            "pid": e.get("pid"),
            "cwd": e.get("cwd"),
            "first_absent_at": at,
        }
        if e.get("headless") is True:
            entry["headless"] = True
        out.append(entry)
    return out


def _end_signal(pid: object, cwd: object) -> Optional[str]:
    """``pid_dead`` for a numeric pid that no longer lives, ``root_gone`` for a pid-less row whose
    absolute cwd is gone, else None (a pid that cannot be judged is never ended)."""
    from coordinator_core.group_em import session_registry

    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return None if session_registry.pid_alive(pid) else SIGNAL_PID_DEAD
    if pid is None and isinstance(cwd, str) and os.path.isabs(cwd) and not os.path.exists(cwd):
        return SIGNAL_ROOT_GONE
    return None


def _judge_departures(prior: Optional[dict], current_ids: set, now: float) -> tuple:
    """``(ended, pending_end)`` for this publish from the prior published file.

    A prior session (or pending row) absent from ``current_ids`` is ended when its pid is dead or its
    root is gone, else carried in ``pending_end`` and re-judged next publish.
    """
    prior = prior or {}
    ttl = ENDED_TTL_S
    ended = {
        e["session_id"]: e
        for e in _ended_entries(prior.get("ended"))
        if now - e["ended_at"] < ttl and e["session_id"] not in current_ids
    }
    candidates: dict = {}
    for row in _trim(prior.get("sessions"), _PUBLISHED_FIELDS):
        if not is_top_level_row(row):
            continue
        candidates[row["session_id"]] = (
            row.get("pid"), row.get("cwd"), now, row.get("headless") is True
        )
    for e in _pending_entries(prior.get("pending_end")):
        candidates[e["session_id"]] = (
            e["pid"], e["cwd"], e["first_absent_at"], e.get("headless") is True
        )
    pending = []
    for sid, (pid, cwd, first_absent, headless) in candidates.items():
        if sid in current_ids or sid in ended:
            continue
        headless = headless or _transcript_headless(sid)
        signal = _end_signal(pid, cwd)
        if signal is not None:
            ended[sid] = {"session_id": sid, "ended_at": now, "signal": signal}
            if headless:
                ended[sid]["headless"] = True
        elif now - first_absent < ttl:
            entry = {"session_id": sid, "pid": pid, "cwd": cwd, "first_absent_at": first_absent}
            if headless:
                entry["headless"] = True
            pending.append(entry)
    return list(ended.values()), pending


NON_SESSION_ROLES = ("subagent", "worker_leg")


TRANSPORT_NAME_PREFIX = "unimatrix-transport-"
TRANSPORT_ID_PREFIX = "peer-unimatrix-transport-"


def is_transport_face(row: object) -> bool:
    """True for a router transport face: a truthy ``transport``, a ``unimatrix-transport-`` name,
    or a ``peer-unimatrix-transport-`` ``session_id``/``sessionId``. Never a session."""
    if not isinstance(row, dict):
        return False
    if row.get("transport"):
        return True
    name = row.get("name")
    if isinstance(name, str) and name.startswith(TRANSPORT_NAME_PREFIX):
        return True
    for key in ("session_id", "sessionId"):
        sid = row.get(key)
        if isinstance(sid, str) and sid.startswith(TRANSPORT_ID_PREFIX):
            return True
    return False


def is_top_level_row(row: object) -> bool:
    """False for a subagent or worker-leg ``role`` and for a transport face (``is_transport_face``);
    any other row is a session."""
    if not isinstance(row, dict):
        return True
    return row.get("role") not in NON_SESSION_ROLES and not is_transport_face(row)


def _trim(rows: object, fields: tuple = _FIELDS) -> list:
    if not isinstance(rows, list):
        return []
    return [
        {k: row.get(k) for k in fields}
        for row in rows
        if isinstance(row, dict) and isinstance(row.get("session_id"), str) and row["session_id"]
    ]


def _with_headless(row: dict) -> dict:
    """``row`` with ``headless: True`` when this box's own transcript records a non-interactive launch.

    Evidence is positive-only: an unreadable transcript leaves the row unmarked.
    """
    if row.get("headless") is True:
        return row
    sid = row.get("session_id")
    if isinstance(sid, str) and sid and _transcript_headless(sid):
        return {**row, "headless": True}
    return row


def _transcript_headless(session_id: str) -> bool:
    """True when this box's own transcript for ``session_id`` records a non-interactive launch; never raises."""
    try:
        from coordinator_core.group_em import read_pass

        return read_pass.is_headless_worker_peer(session_id) is True
    except Exception:  # noqa: BLE001 -- a transcript read never fails a publish
        return False


def _raw(path: Path) -> Optional[dict]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.loads(fh.read())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_published(path: Path) -> list:
    """Trimmed sessions of the snapshot file at `path`, any age; [] when unreadable."""
    return _trim((_raw(path) or {}).get("sessions"))


def _write_snapshot(
    directory: Path,
    box_id: str,
    ok: bool,
    sessions: list,
    now: float,
    ended: Optional[list] = None,
    pending_end: Optional[list] = None,
) -> bool:
    from coordinator_core.atomic_replace import atomic_write_bytes

    record = {
        "box_id": box_id,
        "fetched_at": now,
        "ok": ok,
        "sessions": sessions,
        "ended": _ended_entries(ended),
    }
    if pending_end:
        record["pending_end"] = _pending_entries(pending_end)
    try:
        path = snapshot_path(directory, box_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return True


def _fetch_fs(box: dict, now: float, ttl_s: float) -> Optional[tuple]:
    """The far box's own published snapshot of itself, or None when absent, stale or not ok."""
    root = box.get("root")
    if not isinstance(root, str):
        return None
    loaded = _load(snapshot_path(Path(root) / "state" / "group-em", box["box_id"]), now, ttl_s)
    if not loaded["reachable"]:
        return None
    return _trim(loaded["sessions"]), loaded.get("ended", [])


def _fetch(directory: Path, box: dict, now: float, runner, ttl_s: float) -> Optional[tuple]:
    """``(sessions, ended)`` of ``box`` via the transport ``node_transport.select`` picks; None on any failure.

    The fs transport is read here with the caller's clock and ttl (the seam call carries neither).
    """
    from coordinator_core.group_em import node_transport

    transport = node_transport.select(box, directory, runner)
    if transport.kind == "fs":
        return _fetch_fs(box, now, ttl_s)
    res = transport.list_sessions(box)
    if not res.get("ok"):
        return None
    return _trim(res.get("sessions")), _ended_entries(res.get("ended"))


def refresh_box(
    directory: Path,
    box: dict,
    now: Optional[float] = None,
    runner=None,
    ttl_s: float = SNAPSHOT_TTL_S,
) -> bool:
    """Fetch ``box`` and write its snapshot under ``directory``; True iff the fetch succeeded.

    The fetch dispatches through ``node_transport.select``, so every node refreshes any registered
    peer the same way. A failure writes ``ok=false`` carrying the prior sessions forward (they
    are never deleted) and never raises. Spawns for ssh boxes: call off the tick.
    """
    when = time.time() if now is None else now
    try:
        box_id = box["box_id"]
        fetched = _fetch(directory, box, when, runner, ttl_s)
        if fetched is not None:
            return _write_snapshot(directory, box_id, True, fetched[0], when, ended=fetched[1])
        prior = _raw(snapshot_path(directory, box_id))
        kept = _trim(prior.get("sessions")) if prior else []
        kept_ended = _ended_entries(prior.get("ended")) if prior else []
        _write_snapshot(directory, box_id, False, kept, when, ended=kept_ended)
    except Exception:  # noqa: BLE001 -- a refresh failure must never reach the watch loop
        return False
    return False


def publish_local(
    directory: Path,
    sessions: Optional[list] = None,
    now: Optional[float] = None,
    local_id: Optional[str] = None,
) -> bool:
    """Write this box's own live roster as its snapshot (the fs source other boxes read).

    ``sessions`` defaults to the box-wide harness roster. A box with no identity (``local``)
    publishes nothing. Never raises.
    """
    when = time.time() if now is None else now
    box_id = local_id if local_id is not None else box_registry.local_box_id()
    if box_id == box_registry.LOCAL_BOX_ID:
        return False
    try:
        if sessions is None:
            import dataclasses

            from coordinator_core.session import peer_roster

            sessions = [dataclasses.asdict(r) for r in peer_roster.build_roster(box_wide=True)]
        current = _trim(
            [_with_headless(s) for s in sessions if is_top_level_row(s)], _PUBLISHED_FIELDS
        )
        ended, pending = _judge_departures(
            _raw(snapshot_path(directory, box_id)), {s["session_id"] for s in current}, when
        )
        return _write_snapshot(directory, box_id, True, current, when, ended=ended, pending_end=pending)
    except Exception:  # noqa: BLE001
        return False


def publish_due(
    directory: Optional[Path] = None,
    now: Optional[float] = None,
    interval_s: float = REFRESH_INTERVAL_S,
    local_id: Optional[str] = None,
    sessions: Optional[list] = None,
) -> bool:
    """Publish this box's own snapshot when it is absent or older than ``interval_s``; True iff written.

    File work only, never a remote fetch. ``directory`` defaults to the primary's group-em state dir.
    ``sessions`` (rows the caller already built) is published as given; the box-wide roster is
    built only when it is None and the snapshot is stale, never on a fresh snapshot.
    """
    when = time.time() if now is None else now
    box_id = local_id if local_id is not None else box_registry.local_box_id()
    if box_id == box_registry.LOCAL_BOX_ID:
        return False
    try:
        if directory is None:
            directory = box_registry._group_em_dir()
        data = _raw(snapshot_path(directory, box_id))
        fetched = data.get("fetched_at") if data else None
        if isinstance(fetched, (int, float)) and not isinstance(fetched, bool) and when - fetched < interval_s:
            return False
        return publish_local(directory, sessions, when, box_id)
    except Exception:  # noqa: BLE001
        return False


def refresh_due(
    directory: Path,
    now: Optional[float] = None,
    interval_s: float = REFRESH_INTERVAL_S,
    local_id: Optional[str] = None,
) -> bool:
    """True when this box's own snapshot or any registered non-local box's is older than ``interval_s``."""
    when = time.time() if now is None else now
    skip = local_id if local_id is not None else box_registry.local_box_id()
    ids = [b["box_id"] for b in box_registry.read_boxes(directory) if b["box_id"] != skip]
    if skip != box_registry.LOCAL_BOX_ID:
        ids.append(skip)
    for box_id in ids:
        data = _raw(snapshot_path(directory, box_id))
        fetched = data.get("fetched_at") if data else None
        if isinstance(fetched, bool) or not isinstance(fetched, (int, float)):
            return True
        if when - fetched >= interval_s:
            return True
    return False


def refresh(
    directory: Path,
    now: Optional[float] = None,
    runner=None,
    local_sessions: Optional[list] = None,
    interval_s: float = REFRESH_INTERVAL_S,
    ttl_s: float = SNAPSHOT_TTL_S,
    local_id: Optional[str] = None,
) -> dict:
    """Refresh every due snapshot (each non-local box, then this box's own); ``{box_id: ok}``.

    Runs from watch's CLI loop in a background thread, never inside the tick.
    """
    when = time.time() if now is None else now
    skip = local_id if local_id is not None else box_registry.local_box_id()
    out: dict = {}

    def due(box_id: str) -> bool:
        data = _raw(snapshot_path(directory, box_id))
        fetched = data.get("fetched_at") if data else None
        if isinstance(fetched, bool) or not isinstance(fetched, (int, float)):
            return True
        return when - fetched >= interval_s

    for box in box_registry.read_boxes(directory):
        if box["box_id"] != skip and due(box["box_id"]):
            out[box["box_id"]] = refresh_box(directory, box, when, runner, ttl_s)
    if skip != box_registry.LOCAL_BOX_ID and due(skip):
        out[skip] = publish_local(directory, local_sessions, when, skip)
    return out
