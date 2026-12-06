"""Fleet idle-balance decision: does a capable box idle while another box has work?

``scan(rows, waits_by_box, grants_by_box, dwell, now)`` is a pure decision over records already
read; it spawns nothing, reads no file and never raises. ``rows`` are ``fleet_live.FIELDS`` rows (the
persisted fleet live snapshot): ``box``, ``state``, ``sampled_at``, optional ``age_s``, ``cores``,
``cpu_pct``, ``load5``, ``gpu_util_pct``, ``gpus[]`` (``util_pct``) and, on a heterogeneous box, ``cores_by_class`` and
``free_cores_by_class`` (``{"p": n, "e": n}``; idle counts free P-cores only). The caller carries ``dwell``
(``{box: idle-since epoch}``) across single-shot ticks and persists the returned one.

Snapshot constants: ``IDLE_UTIL_PCT`` (GPU util below it is idle; the value ``idle_capacity``
uses), ``IDLE_LOAD_PCT`` (half the cores free), ``BUSY_LOAD_PCT`` (heavily loaded),
``IDLE_DWELL_S`` (900 s of unbroken idleness before an alert), ``FRESH_S`` (a sample older than
this is stale), ``TICK_GAP_S`` (a prior idle observation older than this spans a watch gap, so the
idle clock restarts and the box reads UNMEASURED; above the 23 minute watch cron floor).

Two idle definitions coexist on purpose. ``idle_capacity.scan`` (``groupem.idle_capacity_watch``)
calls a box idle at CPU load < 10 and alerts only on a priority wait with a measured job peak. This
module (the watch tick's ``IDLE-BOX`` line) calls a box idle at a GPU under 10 percent or half the
cores free, needs no priority and no peak. ``IDLE-BOX`` is advisory, never a refusal path. A stale
or unreachable box is never idle and its load never counts as work.
"""

from __future__ import annotations

import time
from typing import Mapping, Optional

from coordinator_core.group_em.box_registry import fold_box_id

IDLE_UTIL_PCT = 10.0
VRAM_HELD_MIB = 1024.0
IDLE_LOAD_PCT = 50.0
BUSY_LOAD_PCT = 80.0
IDLE_DWELL_S = 900.0
LONG_LIVED_MIN_PCPU = 0.1
SYSTEM_COMM_PREFIXES = ("/system/", "/usr/libexec/", "/usr/sbin/", "/usr/lib/", "/sbin/", "/library/apple/", "c:\\windows\\")
SYSTEM_DAEMON_NAMES = ("systemd", "dbus-daemon", "dbus-broker", "sshd", "cron", "crond", "atd", "rsyslogd", "udevd", "agetty",
                       "networkd-dispatcher", "polkitd", "irqbalance", "chronyd", "ntpd", "multipathd", "snapd", "containerd", "dockerd")
FRESH_S = 300.0
TICK_GAP_S = 3600.0
_STATE_OK = "ok"


def _num(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _fresh(row: dict, now: float) -> bool:
    age = _num(row.get("age_s"))
    if age is None:
        sampled = _num(row.get("sampled_at"))
        if sampled is None:
            return False
        age = now - sampled
    return age <= FRESH_S


def load_pct(row: dict) -> Optional[float]:
    """The row's CPU load percent: ``cpu_pct``, else ``load5 / cores * 100``; None when unmeasured."""
    cpu = _num(row.get("cpu_pct"))
    if cpu is not None:
        return cpu
    load5, cores = _num(row.get("load5")), _num(row.get("cores"))
    if load5 is None or cores is None or cores <= 0:
        return None
    return load5 / cores * 100.0


def _gpu_idle(row: dict) -> bool:
    gpus = row.get("gpus")
    for gpu in gpus if isinstance(gpus, list) else []:
        util = _num(gpu.get("util_pct")) if isinstance(gpu, dict) else None
        if util is not None and util < IDLE_UTIL_PCT:
            return True
    util = _num(row.get("gpu_util_pct"))
    return util is not None and util < IDLE_UTIL_PCT


def _p_cores_half_free(row: dict) -> Optional[bool]:
    """Half the P-cores free on a heterogeneous row; None when the row is homogeneous."""
    free = row.get("free_cores_by_class")
    if not isinstance(free, dict):
        # A declared split whose per-core use went unmeasured is unknown, never idle: E-cores must not
        # decide a timed-job placement through the whole-box load.
        return False if isinstance(row.get("cores_by_class"), dict) else None
    total = row.get("cores_by_class")
    total_p = _num(total.get("p")) if isinstance(total, dict) else None
    free_p = _num(free.get("p"))
    if total_p is None or free_p is None or total_p <= 0:
        return False
    return free_p / total_p * 100.0 >= 100.0 - IDLE_LOAD_PCT


def _live(row: dict) -> bool:
    """True when the row reports a live session (``sessions`` > 0) or a live engine run (``jobs`` entry)."""
    sessions = _num(row.get("sessions"))
    jobs = row.get("jobs")
    return (sessions is not None and sessions > 0) or _rows(jobs)


def _vram_held(row: dict) -> bool:
    """True when a discrete GPU reports at least ``VRAM_HELD_MIB`` in use; unified memory is never VRAM."""
    raw = row.get("gpus")
    gpu_list = raw if isinstance(raw, list) else []
    measured = False
    for gpu in gpu_list:
        if not isinstance(gpu, dict) or gpu.get("unified"):
            continue
        used = _num(gpu.get("vram_used_mib"))
        measured = measured or used is not None
        if used is not None and used >= VRAM_HELD_MIB:
            return True
    unified = any(isinstance(g, dict) and g.get("unified") for g in gpu_list)
    if not measured and not unified:
        used = _num(row.get("vram_used_mib"))
        return used is not None and used >= VRAM_HELD_MIB
    return False


def is_system_daemon(comm: object) -> bool:
    """True when ``comm`` is an OS-supplied binary path (macOS/Linux/Windows system directories) or, for a bare
    basename as Linux ``ps -o comm`` yields, a ``SYSTEM_DAEMON_NAMES`` entry or ``systemd-*``; never raises."""
    if not isinstance(comm, str):
        return False
    low = comm.lower().replace("/./", "/")
    if low.startswith(SYSTEM_COMM_PREFIXES):
        return True
    return "/" not in low and "\\" not in low and (low in SYSTEM_DAEMON_NAMES or low.startswith("systemd-"))


def _long_lived(row: dict) -> bool:
    """True when a ``top_cpu`` entry with session ``?`` and ``pcpu`` of at least ``LONG_LIVED_MIN_PCPU`` sits in a tree
    at least ``IDLE_DWELL_S`` old; a zero-pcpu entry or an OS system binary (``fseventsd``) is a resting daemon, not work."""
    top = row.get("top_cpu")
    for entry in top if isinstance(top, list) else []:
        if not isinstance(entry, dict) or entry.get("session") != "?" or is_system_daemon(entry.get("comm")):
            continue
        pcpu, age = _num(entry.get("pcpu")), _num(entry.get("tree_age_s"))
        if pcpu is not None and age is not None and pcpu >= LONG_LIVED_MIN_PCPU and age >= IDLE_DWELL_S:
            return True
    return False


def is_idle(row: object, now: Optional[float] = None, grants: object = None) -> bool:
    """True for a fresh ``ok`` row with a GPU under ``IDLE_UTIL_PCT`` or half its cores free.

    A heterogeneous row carries ``free_cores_by_class`` and ``cores_by_class`` (``{"p": n, "e": n}``):
    half the P-cores free counts, E-cores never make a box idle. A homogeneous row uses ``load_pct``.
    A row with live sessions or engine runs, a booking in ``grants``, VRAM held, or a long-lived
    unattributed process tree is never idle.
    """
    try:
        if not isinstance(row, dict) or row.get("state") != _STATE_OK:
            return False
        if not _fresh(row, time.time() if now is None else now):
            return False
        if _live(row) or _rows(grants) or _vram_held(row) or _long_lived(row):
            return False
        if _gpu_idle(row):
            return True
        p_free = _p_cores_half_free(row)
        if p_free is not None:
            return p_free
        load = load_pct(row)
        return load is not None and load <= IDLE_LOAD_PCT
    except Exception:  # contract: never raises
        return False


def has_work(row: object, waits: object, grants: object, now: Optional[float] = None) -> bool:
    """True when the box has a wait or grant row, or a fresh ``ok`` sample with live sessions or engine
    runs or at ``BUSY_LOAD_PCT`` or more."""
    try:
        if _rows(waits) or _rows(grants):
            return True
        if not isinstance(row, dict) or row.get("state") != _STATE_OK:
            return False
        if not _fresh(row, time.time() if now is None else now):
            return False
        if _live(row) or _long_lived(row):
            return True
        load = load_pct(row)
        return load is not None and load >= BUSY_LOAD_PCT
    except Exception:  # contract: never raises
        return False


def _rows(value: object) -> bool:
    return isinstance(value, (list, tuple)) and any(isinstance(r, dict) for r in value)


def _names(row: dict) -> set:
    raw = [row.get("box"), row.get("alias"), row.get("registered_as"), row.get("host"), *(row.get("aliases") or [])]
    return {fold_box_id(n) for n in raw if isinstance(n, str) and n.strip()}


def _collapse(rows: object) -> list[tuple[str, list[dict], list[str]]]:
    """``(key, member rows, member box ids)`` per physical box: rows sharing any name (box id, alias,
    registered_as, host, aliases; folded) join one group keyed by its first row's box id."""
    groups: list[list] = []
    for row in rows if isinstance(rows, (list, tuple)) else []:
        box = row.get("box") if isinstance(row, dict) else None
        if not (isinstance(box, str) and box):
            continue
        names = _names(row)
        hits = [g for g in groups if g[3] & names]
        if not hits:
            groups.append([box, [row], [box], names])
            continue
        head = hits[0]
        for other in hits[1:]:
            head[1] += other[1]
            head[2] += other[2]
            head[3] |= other[3]
            groups.remove(other)
        head[1].append(row)
        head[2].append(box)
        head[3] |= names
    return [(g[0], g[1], g[2]) for g in groups]


def _freshest(members: list[dict], now: float) -> dict:
    """The member row to judge: the newest sample (smallest age), the first row on a tie."""
    def age(r: dict) -> float:
        a = _num(r.get("age_s"))
        s = _num(r.get("sampled_at"))
        return a if a is not None else (now - s if s is not None else float("inf"))

    return min(members, key=age) if len(members) > 1 else members[0]


def _merged(by_box: Mapping, ids: list[str]) -> list:
    out: list = []
    for i in ids:
        v = by_box.get(i)
        if isinstance(v, (list, tuple)):
            out.extend(v)
    return out


def _measurable(row: object, now: float) -> bool:
    return isinstance(row, dict) and row.get("state") == _STATE_OK and _fresh(row, now)


def scan(
    rows: object,
    waits_by_box: Optional[Mapping[str, list]],
    grants_by_box: Optional[Mapping[str, list]],
    dwell: Optional[Mapping[str, float]],
    now: Optional[float] = None,
) -> tuple[list[dict], dict]:
    """``(alerts, dwell)``: one alert per box idle for ``IDLE_DWELL_S`` while another box has work.

    An alert is ``{idle_box, idle_s, busy_boxes}``. The returned dwell keeps the idle-since epoch of
    each box that is still idle and drops every other box, so a box that stops idling restarts its
    clock. Two rows naming one box count once. On any failure it returns ``([], dwell as given)``.
    This is `scan_measured` without the gap bound or the UNMEASURED list.
    """
    alerts, carried, _, _ = scan_measured(rows, waits_by_box, grants_by_box, dwell, now)
    return alerts, carried


def scan_measured(
    rows: object,
    waits_by_box: Optional[Mapping[str, list]],
    grants_by_box: Optional[Mapping[str, list]],
    dwell: Optional[Mapping[str, float]],
    now: Optional[float] = None,
    seen: Optional[Mapping[str, float]] = None,
) -> tuple[list[dict], dict, list[str], dict]:
    """``(alerts, dwell, unmeasured, seen)``: `scan` plus the evidence a box's idle claim rests on.

    ``seen`` is ``{box: epoch this box was last observed idle}``, carried across ticks like ``dwell``.
    A box in the prior dwell whose observation is older than ``TICK_GAP_S`` or absent from ``seen`` (the
    watch did not tick, so the dwell record spans a gap) restarts its idle clock and is named in
    ``unmeasured``; so is a box in the prior dwell that now has no fresh ``ok`` row. An UNMEASURED box
    never alerts. With ``seen`` None no gap check runs. On any failure it returns ``([], dwell as given, [], seen as given)``.
    """
    prior = dict(dwell) if isinstance(dwell, Mapping) else {}
    last_seen = dict(seen) if isinstance(seen, Mapping) else None
    try:
        clock = time.time() if now is None else now
        waits = waits_by_box if isinstance(waits_by_box, Mapping) else {}
        grants = grants_by_box if isinstance(grants_by_box, Mapping) else {}
        groups = _collapse(rows)
        boxes = {g[0]: _freshest(g[1], clock) for g in groups}
        busy = [
            g[0] for g in groups
            if has_work(boxes[g[0]], _merged(waits, g[2]), _merged(grants, g[2]), clock)
        ]
        carried: dict = {}
        observed: dict = {}
        unmeasured: list[str] = []
        alerts: list[dict] = []
        for box in prior:
            if box not in boxes or (not _measurable(boxes[box], clock) and box not in unmeasured):
                unmeasured.append(box)
        names_by_box = {g[0]: g[2] for g in groups}
        for box, row in boxes.items():
            if not is_idle(row, clock, _merged(grants, names_by_box[box])):
                continue
            since = _num(prior.get(box))
            last = _num(last_seen.get(box)) if last_seen is not None else None
            if since is not None and last_seen is not None and (last is None or clock - last > TICK_GAP_S):
                since = None
                unmeasured.append(box)
            carried[box] = clock if since is None else since
            observed[box] = clock
            idle_s = clock - carried[box]
            others = [b for b in busy if b != box]
            if idle_s >= IDLE_DWELL_S and others:
                alerts.append({"idle_box": box, "idle_s": idle_s, "busy_boxes": others})
        return alerts, carried, unmeasured, observed
    except Exception:  # contract: scan never raises
        return [], prior, [], last_seen or {}
