"""Record contract for one box's row in the live fleet-capacity snapshot.

``FIELDS`` is the per-box key set every row carries, in render order. A row's ``state`` is one of
``STATES``. Maxima fields survive an unreachable box (carried from a last-known record, with
``maxima_source`` naming where they came from); current-use fields are ``None`` there, never stale.
The per-box last-known cache (``read_last_known`` / ``write_last_known``) lives at
``LAST_KNOWN_PATH`` (resolved lazily; ``last_known_path()``).
``gpus[]`` rows are the ``gpu_sample`` shape (``index, name, vram_total_mib, vram_used_mib,
util_pct``); ``disks[]`` rows are ``{mount, total_gb, free_gb, floor_gb}``.
A box whose cores differ in class declares ``core_classes`` (``{"p": [core idx], "e": [...]}``) in its
``box.json``; its row then carries ``core_classes`` and ``cores_by_class`` (maxima) and
``free_cores_by_class`` (use). A box with no declaration carries none of the three: a count only.
``ability`` is what the box can run (``local_ability``) and ``growth`` what its booked jobs may still take
(``box_room.growth_of``); both are ``None`` from a box on an older engine.
The persisted live snapshot (``live_snapshot_path`` / ``write_live_snapshot`` / ``read_live_snapshot``)
is what the idle-balance tick reads.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.atomic_replace import atomic_write_bytes

STATE_OK = "ok"
STATE_TIMED_OUT = "timed_out"
STATE_UNREACHABLE = "unreachable"
STATE_ERROR = "error"
STATE_OP_MISSING = "op_missing"
STATE_BUSY = "busy"
STATES = (STATE_OK, STATE_TIMED_OUT, STATE_UNREACHABLE, STATE_ERROR, STATE_OP_MISSING, STATE_BUSY)

IDENTITY_FIELDS = ("alias", "os")
MAXIMA_FIELDS = ("cores", "cpu_model", "ram_total_mb", "commit_limit_mb", "gpus", "disks",
                 "core_classes", "cores_by_class", "ability")
USE_FIELDS = (
    "cpu_pct",
    "load5",
    "ram_free_mb",
    "commit_used_mb",
    "vram_used_mib",
    "gpu_util_pct",
    "free_cores_by_class",
    "sessions",
    "jobs",
    "growth",
    "gpu_slot_holder",
    "editor_slot_holder",
    "top_cpu",
    "top_ram",
)
FIELDS = (
    ("box",) + IDENTITY_FIELDS + ("state",) + MAXIMA_FIELDS + USE_FIELDS
    + ("maxima_source", "sampled_at", "last_seen")
)

LAST_KNOWN_RELPATH = Path("group-em") / "fleet-capacity-cache.json"


def last_known_path(home: Optional[Path] = None) -> Path:
    """Stable per-box last-known cache path under settings_home(); DoE's render reads it."""
    return (Path(home) if home is not None else settings_home()) / LAST_KNOWN_RELPATH


def __getattr__(name: str) -> Path:
    if name == "LAST_KNOWN_PATH":
        return last_known_path()
    raise AttributeError(name)

_GPU_USE_KEYS = ("vram_used_mib", "util_pct")
_DISK_USE_KEYS = ("free_gb",)


def _max_gpus(gpus: Any) -> Optional[list]:
    if not isinstance(gpus, list):
        return None
    return [
        {k: (None if k in _GPU_USE_KEYS else v) for k, v in g.items()} if isinstance(g, dict) else g
        for g in gpus
    ]


def _max_disks(disks: Any) -> Optional[list]:
    if not isinstance(disks, list):
        return None
    return [
        {k: (None if k in _DISK_USE_KEYS else v) for k, v in d.items()} if isinstance(d, dict) else d
        for d in disks
    ]


def empty_row(box: str, state: str = STATE_ERROR) -> dict:
    """A row with every field present and ``None``; ``box`` and ``state`` set."""
    row: dict = {f: None for f in FIELDS}
    row["box"] = box
    row["state"] = state
    return row


def timed_out_row(box: str, last_known: Optional[dict] = None, *, state: str = STATE_TIMED_OUT,
                  maxima_source: Optional[str] = None) -> dict:
    """Row for a box that did not answer: current use ``None``, maxima carried from ``last_known``.

    ``maxima_source`` is the caller's name for ``last_known`` (a record path or label); it is
    ``None`` when no maxima are known. ``state`` may be ``unreachable`` for a box that could not
    be asked at all.
    """
    row = empty_row(box, state if state in STATES else STATE_TIMED_OUT)
    lk = last_known if isinstance(last_known, dict) else {}
    for f in IDENTITY_FIELDS:
        row[f] = lk.get(f)
    row["last_seen"] = lk.get("last_seen") if lk.get("last_seen") is not None else lk.get("sampled_at")
    carried = False
    for f in MAXIMA_FIELDS:
        v = lk.get(f)
        if f == "gpus":
            v = _max_gpus(v)
        elif f == "disks":
            v = _max_disks(v)
        if v is not None:
            row[f] = v
            carried = True
    if carried:
        row["maxima_source"] = maxima_source if maxima_source is not None else lk.get("maxima_source")
    return row


def normalize_row(box: str, raw: Optional[dict]) -> dict:
    """Project a probe reply onto ``FIELDS``; missing keys become ``None``, extras are dropped."""
    if not isinstance(raw, dict):
        return empty_row(box)
    row = {f: raw.get(f) for f in FIELDS}
    row["box"] = box
    if row["state"] not in STATES:
        row["state"] = STATE_OK
    if row["state"] == STATE_OK and row["last_seen"] is None:
        row["last_seen"] = row["sampled_at"]
    return row


def _label(host: object) -> Optional[str]:
    """First DNS label of an ssh host (``user@`` stripped, lowercased); None for an IP literal or empty."""
    if not isinstance(host, str):
        return None
    h = host.rsplit("@", 1)[-1].strip().lower()
    if not h or h.startswith("[") or re.fullmatch(r"[\d.]+", h):
        return None
    return h.split(".", 1)[0] or None


def box_alias(record: Optional[dict], local_hostname: Optional[str] = None) -> str:
    """Friendly name for a registry ``record``: its ``alias``, else the transport host's first DNS
    label, else a non-ssh transport's own box id, else the local hostname's (a record with no transport is this box)."""
    rec = record if isinstance(record, dict) else {}
    alias = rec.get("alias")
    if isinstance(alias, str) and alias.strip():
        return alias.strip().lower()
    t = rec.get("transport")
    if isinstance(t, dict) and t.get("kind") == "ssh":
        name = _label(t.get("host"))
        if name:
            return name
    if isinstance(t, dict) and isinstance(rec.get("box_id"), str) and rec["box_id"].strip():
        return rec["box_id"].strip().lower()
    return _label(local_hostname if local_hostname is not None else socket.gethostname()) or "local"


def maxima_record(row: dict) -> dict:
    """The persistable last-known record of an ``ok`` ``row``: identity, maxima and ``last_seen``."""
    rec = {f: row.get(f) for f in IDENTITY_FIELDS + MAXIMA_FIELDS}
    rec["gpus"] = _max_gpus(rec["gpus"])
    rec["disks"] = _max_disks(rec["disks"])
    rec["last_seen"] = row.get("last_seen") if row.get("last_seen") is not None else row.get("sampled_at")
    return rec


def read_last_known(path: Optional[Path] = None) -> dict:
    """``{box: maxima record}`` from the cache; a missing, unreadable or malformed file reads as ``{}``."""
    try:
        data = json.loads(Path(path if path is not None else last_known_path()).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}


def write_last_known(boxes: dict, path: Optional[Path] = None) -> None:
    """Atomically replace the cache with ``boxes`` (``{box: maxima record}``)."""
    target = Path(path if path is not None else last_known_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(target, (json.dumps(boxes, indent=2, sort_keys=True) + "\n").encode("utf-8"))


LIVE_SNAPSHOT_RELPATH = Path("group-em") / "fleet-live-snapshot.json"


def live_snapshot_path(home: Optional[Path] = None) -> Path:
    """Where the persisted fleet live snapshot lives under settings_home()."""
    return (Path(home) if home is not None else settings_home()) / LIVE_SNAPSHOT_RELPATH


def _drop_stale(boxes: dict, current_ids: set, names: set, dropped: set) -> dict:
    from coordinator_core.group_em import box_registry

    def superseded(key: str, entry: dict) -> bool:
        if key in dropped:
            return True
        if key in current_ids:
            return False
        row = entry.get("row")
        alias = row.get("alias") if isinstance(row, dict) else None
        return any(isinstance(n, str) and n and box_registry.fold_box_id(n) in names for n in (key, alias))

    return {k: v for k, v in boxes.items() if not superseded(k, v)}


def write_live_snapshot(rows: list, now: float, path: Optional[Path] = None, *, current_ids: Any = (),
                        names: Any = (), dropped: Any = (), fill: Any = ()) -> None:
    """Merge ``rows`` (one per box, keyed by ``box``) into the snapshot, each stamped ``observed_at=now``.

    A box this call did not sample keeps its prior entry and its older ``observed_at``, so a
    ``local_only`` call never erases the far boxes. A prior entry is removed when its id is in
    ``dropped``, or is not in ``current_ids`` while its folded id or alias is in ``names``. A ``fill``
    row is written only when its box has no entry. Atomic; raises OSError on an unwritable target.
    """
    from coordinator_core.group_em.atomic_record import LockTimeout, holder_lock

    target = Path(path if path is not None else live_snapshot_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with holder_lock(target, timeout=2.0):
            try:
                prior = json.loads(target.read_text("utf-8")).get("boxes", {})
            except (OSError, ValueError, AttributeError):
                prior = {}
            boxes = {k: v for k, v in prior.items() if isinstance(k, str) and isinstance(v, dict)} \
                if isinstance(prior, dict) else {}
            boxes = _drop_stale(boxes, set(current_ids), set(names), set(dropped))
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("box"), str):
                    boxes[row["box"]] = {"observed_at": now, "row": row}
            for row in fill:
                boxes.setdefault(row["box"], {"observed_at": now, "row": row})
            atomic_write_bytes(target, (json.dumps({"boxes": boxes}, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    except LockTimeout as exc:
        raise OSError(str(exc)) from exc


def read_live_snapshot(max_age_s: float, now: Optional[float] = None, path: Optional[Path] = None) -> list:
    """Every persisted row, each with ``age_s`` (seconds since its sample, else since observed) and
    ``stale`` (``age_s > max_age_s``); a stale row keeps its state and is never free capacity. A
    missing or malformed file reads as ``[]``. Never raises.
    """
    stamp = time.time() if now is None else now
    try:
        data = json.loads(Path(path if path is not None else live_snapshot_path()).read_text("utf-8"))
        entries = data.get("boxes", {}).values()
    except (OSError, ValueError, AttributeError):
        return []
    out = []
    for entry in entries:
        row = entry.get("row") if isinstance(entry, dict) else None
        if not isinstance(row, dict):
            continue
        sampled, seen = row.get("sampled_at"), entry.get("observed_at")
        base = sampled if isinstance(sampled, (int, float)) and not isinstance(sampled, bool) else seen
        age = max(0.0, stamp - base) if isinstance(base, (int, float)) and not isinstance(base, bool) else None
        out.append({**row, "age_s": age, "stale": age is None or age > max_age_s})
    return sorted(out, key=lambda r: (str(r.get("alias")), str(r.get("box"))))


def host_label(record: dict) -> Optional[str]:
    t = record.get("transport")
    return _label(t.get("host")) if isinstance(t, dict) and t.get("kind") == "ssh" else None


def root_is_this_home(root: object, home_root: str) -> bool:
    """A registry root names this box only when it is an absolute path HERE and resolves to ``home``;
    a far POSIX root resolves under the current drive on Windows and must not match."""
    try:
        path = Path(str(root))
        return path.is_absolute() and str(path.resolve()) == home_root
    except (OSError, ValueError):
        return False


def registered_boxes(home: Optional[Path] = None) -> list:
    """Registered boxes plus this box, one record per physical box, never a name list.

    A record whose id is the local id or whose root is this home is rewritten to the local id
    (``registered_as`` keeps the registry id); records sharing a transport host or a folded id
    collapse to the freshest ``registered_at``, the losers' ids kept under ``aliases``.
    """
    from coordinator_core.group_em import box_registry

    base = Path(home) if home is not None else settings_home()
    local = box_registry.local_box_id(base)
    home_root = str(base.resolve())
    records = [dict(b) for b in box_registry.read_boxes(base / "state" / "group-em")]
    this_host = _label(socket.gethostname())
    merged: dict = {}
    for rec in records:
        far_host = host_label(rec)
        # trap: a far Windows box registers the same settings root path as this one; an ssh host
        # naming another machine is never this box, whatever its root says (2026-11-28).
        root_is_here = (far_host is None or far_host == this_host) and root_is_this_home(rec.get("root"), home_root)
        if rec.get("box_id") == local or root_is_here:
            if rec.get("box_id") != local:
                rec["registered_as"] = rec.get("box_id")
                rec["box_id"] = local
            key = ("local",)
        else:
            key = ("host", host_label(rec)) if host_label(rec) else ("id", box_registry.fold_box_id(rec["box_id"]))
        kept = merged.get(key)
        if kept is None:
            merged[key] = rec
            continue
        newer, older = (rec, kept) if rec.get("registered_at", 0) > kept.get("registered_at", 0) else (kept, rec)
        newer["aliases"] = sorted({*newer.get("aliases", []), *older.get("aliases", []), older["box_id"]}
                                  - {newer["box_id"]})
        merged[key] = newer
    out = list(merged.values())
    if ("local",) not in merged:
        out.append({"box_id": local, "root": str(base)})
    return out


def _raw_names(rec: dict) -> list:
    raw = [rec.get("box_id"), rec.get("registered_as"), rec.get("alias"), host_label(rec), *(rec.get("aliases") or [])]
    return [n for n in raw if isinstance(n, str) and n]


def _names_of(rec: dict) -> set:
    from coordinator_core.group_em import box_registry

    return {box_registry.fold_box_id(n) for n in _raw_names(rec)}


BOX_SPECS_RELPATH = Path("state") / "box-specs.json"


BOX_SPECS_FRESH_S = 600.0


def _read_box_specs(home: Optional[Path] = None) -> dict:
    """``<home>/state/box-specs.json`` as a dict; ``{}`` when absent or malformed."""
    try:
        data = json.loads(((Path(home) if home is not None else settings_home()) / BOX_SPECS_RELPATH).read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _box_specs_members(home: Optional[Path] = None) -> list:
    """``member_roster``-shaped rows from the peer names SessionStart BOX SPECS reads (``peers``, else the ``boxes``
    keys, of ``<home>/state/box-specs.json``); ``[]`` when the file is absent or malformed."""
    data = _read_box_specs(home)
    names = data.get("peers")
    if not isinstance(names, list):
        names = list(data["boxes"]) if isinstance(data.get("boxes"), dict) else []
    return [{"box_id": n.strip(), "names": [n.strip()]} for n in names if isinstance(n, str) and n.strip()]


def _link_member(records: list, member_names: list, local: str, host: Optional[str]) -> None:
    from coordinator_core.group_em import box_registry

    fold = box_registry.fold_box_id
    folded = {fold(n) for n in member_names}
    for rec in records:
        mine = _names_of(rec)
        shared = mine | {fold(host)} if host and rec.get("box_id") == local else mine
        if shared & folded:
            extra = {n for n in member_names if fold(n) not in mine}
            if extra:
                rec["aliases"] = sorted({*(rec.get("aliases") or []), *extra})


def known_boxes(home: Optional[Path] = None) -> list:
    """``registered_boxes`` plus a ``roster_only`` record (no transport, ``alias`` = the member's folded id,
    ``aliases`` = its other names) for every ``member_box.member_roster`` peer no registry record or this host
    names; ``gather`` asks those live over the Unimatrix route. A record that shares a name with a member
    gains that member's other names in ``aliases``. Trap: an unverifiable membership reads as an empty
    roster, so its peers come from the BOX SPECS roster instead and stay listed with the failing route's reason."""
    from coordinator_core.group_em import box_registry, member_box

    out = registered_boxes(home)
    local = box_registry.local_box_id(Path(home) if home is not None else settings_home())
    known = set().union(*(_names_of(r) for r in out))
    host = _label(socket.gethostname())
    if host:
        known.add(host)
    roster = member_box.member_roster(home)
    for member in roster or _box_specs_members(home):
        names = [n for n in member["names"] if isinstance(n, str) and n.strip()]
        folded = {box_registry.fold_box_id(n.strip()) for n in names} | {box_registry.fold_box_id(member["box_id"])}
        if not names:
            continue
        shared = bool(folded & known)
        _link_member(out, [member["box_id"], *(n.strip() for n in names)], local, host)
        known |= folded
        if shared:
            continue
        key = box_registry.fold_box_id(member["box_id"])
        out.append({"box_id": member["box_id"], "alias": key, "roster_only": True,
                    "aliases": sorted({n for n in names if box_registry.fold_box_id(n) != key}),
                    **({} if roster else {"unverified": True})})
    return out


FREE_CORE_BUSY_PCT = 25.0
_CORE_GAP_S = 0.1
_CORE_REUSE_S = (0.2, 120.0)
_core_prev: Optional[tuple] = None


def valid_core_classes(value: object) -> Optional[dict]:
    """``{"p": [idx...], "e": [idx...]}`` when ``value`` names two or more disjoint non-empty classes of
    non-negative core indexes; None otherwise (a homogeneous or undeclared box)."""
    if not isinstance(value, dict):
        return None
    out, seen = {}, set()
    for name, idx in value.items():
        if not isinstance(name, str) or not isinstance(idx, list) or not idx:
            return None
        if any(isinstance(i, bool) or not isinstance(i, int) or i < 0 or i in seen for i in idx):
            return None
        seen.update(idx)
        out[name] = list(idx)
    return out if len(out) >= 2 else None


def read_core_classes(home: Optional[Path] = None) -> Optional[dict]:
    """This box's declared ``core_classes`` from ``<home>/state/group-em/box.json`` (top level or under
    ``capability``); None when undeclared. Never guesses a split."""
    from coordinator_core.group_em import box_registry

    try:
        data = json.loads(box_registry._identity_path(home).read_text("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cap = data.get("capability")
    return valid_core_classes(data.get("core_classes") or (cap.get("core_classes") if isinstance(cap, dict) else None))


def _core_times() -> Optional[list]:
    """Per logical core ``(idle, total)`` cumulative ticks; None on a host with no reader. No spawn."""
    if os.name == "nt":
        import ctypes

        class _Perf(ctypes.Structure):
            _fields_ = [("idle", ctypes.c_int64), ("kernel", ctypes.c_int64), ("user", ctypes.c_int64),
                        ("dpc", ctypes.c_int64), ("interrupt", ctypes.c_int64), ("count", ctypes.c_ulong)]

        buf = (_Perf * (os.cpu_count() or 1))()
        got = ctypes.c_ulong()
        if ctypes.WinDLL("ntdll").NtQuerySystemInformation(8, buf, ctypes.sizeof(buf), ctypes.byref(got)) != 0:
            return None
        return [(p.idle, p.kernel + p.user) for p in buf[: got.value // ctypes.sizeof(_Perf)]]
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            lines = [ln.split() for ln in fh if ln.startswith("cpu") and ln[3:4].isdigit()]
    except OSError:
        return None
    return [(int(f[4]) + int(f[5]), sum(int(x) for x in f[1:9])) for f in lines] or None


def read_core_busy_pct() -> Optional[list]:
    """Busy percent per logical core since the previous call (kept in-process while the engine is warm);
    a cold call takes a second reading ``_CORE_GAP_S`` later. None when the host has no reader."""
    global _core_prev
    cur, at = _core_times(), time.monotonic()
    if cur is None:
        return None
    prev = _core_prev
    if prev is None or not _CORE_REUSE_S[0] <= at - prev[0] <= _CORE_REUSE_S[1] or len(prev[1]) != len(cur):
        time.sleep(_CORE_GAP_S)
        prev, cur, at = (at, cur), _core_times(), time.monotonic()
        if cur is None or len(prev[1]) != len(cur):
            return None
    _core_prev = (at, cur)
    out = []
    for (i0, t0), (i1, t1) in zip(prev[1], cur):
        total = t1 - t0
        out.append(0.0 if total <= 0 else round(max(0.0, min(100.0, (1 - (i1 - i0) / total) * 100.0)), 1))
    return out


def class_use(core_classes: dict, busy: Optional[list]) -> tuple:
    """``(cores_by_class, free_cores_by_class)``; a core is free under ``FREE_CORE_BUSY_PCT`` busy.
    ``free`` is None when ``busy`` does not cover every declared core."""
    total = {name: len(idx) for name, idx in core_classes.items()}
    if not isinstance(busy, list) or any(i >= len(busy) for idx in core_classes.values() for i in idx):
        return total, None
    return total, {name: sum(1 for i in idx if busy[i] < FREE_CORE_BUSY_PCT) for name, idx in core_classes.items()}


def with_core_classes(raw: dict, classes: Optional[dict] = None, busy_reader: Any = None) -> dict:
    """``raw`` plus ``core_classes``, ``cores_by_class`` and ``free_cores_by_class`` when this box
    declares a split; the same dict untouched otherwise. Never raises."""
    try:
        declared = valid_core_classes(classes) if classes is not None else read_core_classes()
        if declared is None:
            return raw
        busy = (busy_reader or read_core_busy_pct)()
        total, free = class_use(declared, busy)
        return {**raw, "core_classes": declared, "cores_by_class": total, "free_cores_by_class": free}
    except Exception:  # noqa: BLE001 - the plain sample still stands
        return raw


def _has_unreal() -> bool:
    """True when a machine-local ``unreal.install_root`` or ``unreal.engines.*.root`` directory exists, or
    ``box_probe`` finds an editor by itself."""
    from coordinator_core import machine_resolver
    from coordinator_core.group_em import box_probe

    for key, value in machine_resolver.merged_flat_registry().items():
        named = key == "unreal.install_root" or (key.startswith("unreal.engines.") and key.endswith(".root"))
        if named and isinstance(value, str) and os.path.isdir(value):
            return True
    return box_probe._has_ue()


def local_ability(gpus: Any) -> dict:
    """``{cuda, metal, ue, p4, arch}`` of this box; ``gpus`` is its ``gpu_sample`` row list."""
    from coordinator_core.group_em import gpu_sample

    system, arch = gpu_sample.host_system(), gpu_sample.host_arch()
    return {
        "cuda": system in ("Windows", "Linux") and bool(gpus),
        "metal": system == "Darwin" and arch.lower() in ("arm64", "aarch64"),
        "ue": _has_unreal(),
        "p4": shutil.which("p4") is not None,
        "arch": arch,
    }


def local_growth(gpus: Any, now: Optional[float] = None) -> dict:
    """What the grants of this box may still take, from its own ledger (``box_room.growth_of``)."""
    from coordinator_core.group_em import box_registry, box_room, capacity_admit

    home, stamp = settings_home(), time.time() if now is None else now
    local = box_registry.local_box_id(home)
    held = [r for r in capacity_admit.read_held(None, home, stamp)
            if r.get("box_id") is None or box_registry.same_box(r["box_id"], local)]
    return box_room.growth_of(held, {"box_id": local, "gpus": gpus or []}, stamp)


def sample_local() -> dict:
    """This box's ``capacity_probe.sample()`` plus its per-class cores (``with_core_classes``), ``ability``
    and ``growth``; the last two are None when they cannot be read. Starts nothing more than the probe does."""
    from coordinator_core.group_em import capacity_probe

    row = with_core_classes(capacity_probe.sample())
    for name, read in (("ability", local_ability), ("growth", local_growth)):
        try:
            row[name] = read(row.get("gpus"))
        except Exception:  # noqa: BLE001 - the rest of the row still stands
            row[name] = None
    return row


DEFAULT_TIMEOUT_S = 8.0
CAPACITY_OP = "groupem.capacity_local"
_BUSY_REASONS = ("box_busy", "rate_limited", "box_lock_unavailable")
_TIMEOUT_GRACE = 1.1
# The longest `gather` waits for its boxes (two routes each), plus its own reading and writing.
GATHER_MAX_S = 2 * DEFAULT_TIMEOUT_S * _TIMEOUT_GRACE + 2.0


def _state_for_failure(res: dict) -> tuple:
    """``(state, reason)`` for a non-ok far reply. Only proof of a failed connection (``ssh_exit_255`` that
    ``box_transport.box_answered`` does not call an answer, or the injected ``ssh_unreachable``) is
    ``unreachable`` and asks the PM to power the box on; a timeout is ``timed_out``; a box that answered
    (even to refuse) or was never asked is ``error`` (or ``op_missing`` / ``busy``)."""
    from coordinator_core.group_em import box_transport

    reason = str(res.get("reason") or "unknown")
    if reason == "ssh_timeout":
        return STATE_TIMED_OUT, reason
    if reason in _BUSY_REASONS:
        return STATE_BUSY, reason
    stderr = str(res.get("stderr") or "").lower()
    if reason == "remote_error" or (
        reason.startswith("ssh_exit_") and ("method not found" in stderr or "method-not-found" in stderr)
    ):
        return STATE_OP_MISSING, reason
    if reason == "ssh_unreachable" or (reason == "ssh_exit_255" and not box_transport.box_answered(res)):
        return STATE_UNREACHABLE, reason
    return STATE_ERROR, reason


_MIB_PER_GIB = 1024


def _iso_epoch(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _gb_to_mib(value: Any) -> Optional[float]:
    return value * _MIB_PER_GIB if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _error_text(value: Any) -> Optional[str]:
    return (" ".join(value.split())[:200] or None) if isinstance(value, str) else None


def _specs_row(sample: dict, source: str) -> dict:
    """A raw capacity row from a ``probe_specs`` sample: maxima, RAM available, cpu_pct, load5, top_cpu and,
    from a relay that sends them, card memory, ``growth`` and ``ability``; no jobs."""
    gpu, gpus = sample.get("gpu"), sample.get("gpus")
    if not isinstance(gpus, list):
        gpus = [{"index": 0, "name": gpu, "vram_total_mib": None, "vram_used_mib": None, "util_pct": None}] \
            if isinstance(gpu, str) and gpu else None
    top = sample.get("top_cpu")
    error = _error_text(sample.get("engine_sample_error"))
    return {
        **({"engine_sample_error": error} if error else {}),
        "os": sample.get("os"),
        "cpu_pct": sample.get("cpu_pct"),
        "load5": sample.get("load5"),
        "top_cpu": top if isinstance(top, list) and top else None,
        "cores": sample.get("cpu_cores"),
        "ram_total_mb": _gb_to_mib(sample.get("ram_gb")),
        "ram_free_mb": _gb_to_mib(sample.get("ram_available_gb")),
        "gpus": gpus,
        "growth": sample.get("growth"),
        "ability": sample.get("ability"),
        "sampled_at": _iso_epoch(sample.get("sampled_at")),
        "maxima_source": source,
    }


def _fail(res: Any) -> dict:
    """``{"_fail": state, "reason": str, "_res": res}`` for a non-ok far reply."""
    res = res if isinstance(res, dict) else {}
    state, reason = _state_for_failure(res)
    return {"_fail": state, "reason": reason, "_res": res}


def _relay_row(record: dict, timeout: float, specs: Any) -> dict:
    """A relay-keyed registered box's outcome from its relay ``specs`` reply."""
    from coordinator_core.group_em import box_registry

    res = specs(record, timeout=timeout)
    if not isinstance(res, dict) or not res.get("ok"):
        return _fail(res)
    reply = res.get("reply")
    if not isinstance(reply, dict) or box_registry.fold_box_id(str(reply.get("box"))) not in _names_of(record):
        return {"_fail": STATE_ERROR, "reason": "wrong_box"}
    return {"_row": _specs_row(reply, "relay_specs")}


def _member_row(record: dict, timeout: float, member_specs: Any) -> dict:
    """A box's outcome from ``box_transport.query_specs_member``: the signed membership names its route.
    The reply's ``box`` must fold to one of the record's names or the member's names, else ``wrong_box``."""
    from coordinator_core.group_em import box_registry

    names = _raw_names(record)
    res = member_specs({"box_id": record["box_id"]}, names, timeout=timeout)
    if not isinstance(res, dict) or not res.get("ok"):
        return _fail(res)
    reply = res.get("reply")
    wanted = _names_of(record) | {box_registry.fold_box_id(n) for n in res.get("names") or () if isinstance(n, str)}
    if not isinstance(reply, dict) or box_registry.fold_box_id(str(reply.get("box"))) not in wanted:
        return {"_fail": STATE_ERROR, "reason": "wrong_box"}
    return {"_row": _specs_row(reply, "relay_specs")}


def _box_specs_row(record: dict) -> Optional[dict]:
    """A routeless box's outcome from its SessionStart BOX SPECS sample, when one at most ``BOX_SPECS_FRESH_S`` old
    exists; else None."""
    from coordinator_core.group_em import box_registry

    boxes = _read_box_specs().get("boxes")
    wanted = _names_of(record)
    entry = next((v for k, v in boxes.items() if box_registry.fold_box_id(k) in wanted), None) \
        if isinstance(boxes, dict) else None
    if not isinstance(entry, dict) or entry.get("error") or (entry.get("ram_gb") is None and entry.get("cpu_cores") is None):
        return None
    raw = _specs_row(entry, "box_specs")
    sampled = raw["sampled_at"]
    return {"_row": raw} if sampled is not None and abs(time.time() - sampled) <= BOX_SPECS_FRESH_S else None


def _registry_row(record: dict, timeout: float, invoke: Any, specs: Any) -> dict:
    """A registered far box's outcome over its own registry route."""
    transport = record.get("transport")
    if specs is not None and isinstance(transport, dict) and transport.get("relay_key") is not None \
            and not transport.get("invoke"):
        return _relay_row(record, timeout, specs)
    res = invoke(record, CAPACITY_OP, {}, timeout=timeout)
    if not isinstance(res, dict) or not res.get("ok"):
        return _fail(res)
    reply = res.get("reply")
    raw = reply.get("row") if isinstance(reply, dict) else None
    if not isinstance(raw, dict):
        err = reply.get("error") if isinstance(reply, dict) else None
        return {"_fail": STATE_ERROR, "reason": str(err or "bad_reply")}
    return {"_row": raw}


def _far_row(record: dict, timeout: float, invoke: Any, specs: Any = None, member_specs: Any = None) -> dict:
    """One far box's raw outcome: ``{"_row": raw}`` or ``{"_fail": state, "reason": str}``.

    A ``roster_only`` box is asked over its Unimatrix member route, or, when the membership is unverified and
    it has no route, read from its fresh BOX SPECS sample. A registered box is asked over its registry
    route first; any failure but ``busy`` or ``op_missing`` then tries the member route. When both fail the
    reason reads ``<registry reason>; unimatrix <member reason>`` and the state is the registry leg's when that
    leg's box answered (``box_answered``), else the member leg's; ``no_member_route`` leaves the registry leg alone."""
    from coordinator_core.group_em import box_transport

    if member_specs is None:
        member_specs = box_transport.query_specs_member
    if record.get("roster_only"):
        out = _member_row(record, timeout, member_specs)
        unrouted = record.get("unverified") and str(out.get("reason") or "").startswith("no_member_route")
        return (_box_specs_row(record) if unrouted else None) or out
    first = _registry_row(record, timeout, invoke, specs)
    if "_row" in first or first["_fail"] in (STATE_BUSY, STATE_OP_MISSING):
        return first
    second = _member_row(record, timeout, member_specs)
    if "_row" in second or str(second["reason"]).startswith("no_member_route"):
        return second if "_row" in second else first
    answered = box_transport.box_answered(first.get("_res") or {})
    return {"_fail": first["_fail"] if answered else second["_fail"],
            "reason": f"{first['reason']}; unimatrix {second['reason']}"}


DIAL_STATE_NAME = "fleet-dial-state.json"
#: A far box dialled this recently is not dialled again by a refresh gather.
REFRESH_REUSE_S = 30.0
#: A box that did not answer waits this long, doubling per failed pass up to ``BACKOFF_MAX_S``.
BACKOFF_BASE_S = 60.0
BACKOFF_MAX_S = 300.0

#: Reasons ``box_transport`` gives before any ssh starts.
_NOT_DIALLED = frozenset({
    "not_ssh_transport", "no_invoke_path", "transport_row_invalid", "ssh_absent", "invoke_not_coordinator_invoke",
    "op_not_allowed", "box_not_registered", "invoke_unquotable_for_shell", "relay_key_invalid", "bad_invoke_args",
})


def _refresh_far_row(record: dict, timeout: float, memory: dict) -> dict:
    """``_far_row`` with one ssh start, two when the first host fails or times out (LAN, then tunnel):
    when the registry route is dialled and fails, the member
    route is taken by a later refresh (``memory["leg"]``), not by this one."""
    from functools import partial

    from coordinator_core.group_em import box_transport

    member = partial(box_transport.query_specs_member, memory=memory)
    memory["more"] = False
    if record.get("roster_only"):
        return _member_row(record, timeout, member)
    invoke = partial(box_transport.invoke_remote, memory=memory)
    no_member = False
    if memory.get("leg") == "member":
        second = _member_row(record, timeout, member)
        if not str(second.get("reason")).startswith("no_member_route"):
            if "_row" in second:
                return second
            if second["_fail"] != STATE_BUSY and not memory.get("more"):
                memory.pop("leg", None)
            answered = memory.get("registry_answer")
            if answered and second["_fail"] in (STATE_UNREACHABLE, STATE_TIMED_OUT):
                return {"_fail": answered[0], "reason": f"{answered[1]}; unimatrix {second['reason']}"}
            return second
        memory.pop("leg", None)
        no_member = True
    first = _registry_row(record, timeout, invoke, box_transport.query_specs)
    if "_row" in first or first["_fail"] in (STATE_BUSY, STATE_OP_MISSING):
        return first
    if first["reason"] in _NOT_DIALLED:
        second = _member_row(record, timeout, member)
        return first if str(second.get("reason")).startswith("no_member_route") else second
    if box_transport.box_answered(first.get("_res") or {}):
        memory["registry_answer"] = [first["_fail"], first["reason"]]
    else:
        memory.pop("registry_answer", None)
    if not no_member:
        memory["leg"], memory["more"] = "member", True
    return first


def _read_dial_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def _held_outcome(memory: dict, now: float) -> Optional[dict]:
    """The last dial's outcome while its wait has not passed, else None."""
    at, hold, out = memory.get("at"), memory.get("wait"), memory.get("out")
    if not (isinstance(at, (int, float)) and isinstance(hold, (int, float)) and isinstance(out, dict)):
        return None
    return out if 0 <= now - at < hold else None


def _remember_dial(memory: dict, out: dict, now: float) -> None:
    """Stamp ``memory`` with a dial's outcome and the wait before the next; nothing when nothing was dialled."""
    reason = str(out.get("reason") or "")
    if out.get("_fail") == STATE_BUSY or reason in _NOT_DIALLED or reason.startswith("no_member_route"):
        return
    hold = REFRESH_REUSE_S
    if out.get("_fail") not in (STATE_UNREACHABLE, STATE_TIMED_OUT):
        memory["fails"] = 0
    elif memory.get("more"):
        hold = BACKOFF_BASE_S
    else:
        memory["fails"] = int(memory.get("fails") or 0) + 1
        hold = min(BACKOFF_BASE_S * 2 ** min(memory["fails"] - 1, 8), BACKOFF_MAX_S)
    memory.update(at=now, wait=hold, out={k: v for k, v in out.items() if k != "_res"})


def _local_row(local_sample: Any) -> dict:
    raw = (local_sample or sample_local)()
    if not isinstance(raw, dict):
        return {"_fail": STATE_ERROR, "reason": "bad_sample"}
    return {"_row": raw}


def _machine_groups(records: list) -> list:
    groups: list = []
    for rec in records:
        names, ids = _names_of(rec), [rec["box_id"]]
        for other in [g for g in groups if g[0] & names]:
            names, ids = names | other[0], other[1] + ids
            groups.remove(other)
        groups.append((names, ids))
    return [ids for _, ids in groups]


def _stamp_of(value: Any) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    parsed = _iso_epoch(value)
    return float("-inf") if parsed is None else parsed


def _fold_machines(records: list, rows: list, local: str) -> tuple:
    by_id = {r["box"]: r for r in rows}
    kept_rows, dropped = [], set()
    for ids in _machine_groups(records):
        group = [by_id[i] for i in ids]
        ok = [r for r in group if r["state"] == STATE_OK]
        if local in ids:
            kept = by_id[local]
        elif ok:
            kept = max(ok, key=lambda r: _stamp_of(r["sampled_at"]))
        else:
            kept = max(group, key=lambda r: _stamp_of(r["last_seen"]))
        others = sorted(i for i in ids if i != kept["box"])
        if others:
            kept["folded"] = others
            dropped.update(others)
        kept_rows.append(kept)
    return kept_rows, dropped


def gather(boxes: Optional[list] = None, timeout: float = DEFAULT_TIMEOUT_S, invoke: Any = None,
           local_sample: Any = None, cache_path: Optional[Path] = None, local_id: Optional[str] = None,
           now: Optional[float] = None, snapshot_path: Optional[Path] = None, specs: Any = None,
           member_specs: Any = None, refresh: bool = False) -> list:
    """One live row per machine (registered boxes plus this box), fetched in parallel; never raises.

    Records sharing a folded name are one machine and give one row (``_fold_machines``); the live snapshot
    loses the entries that row supersedes.

    ``refresh=True`` (the watch's periodic call, over the real transport) starts at most two ssh per far
    box, repeats a box's last outcome while its wait has not passed (``REFRESH_REUSE_S``, or the backoff
    of a box that does not answer) without re-stamping it in the live snapshot, and keeps that state in
    ``DIAL_STATE_NAME`` beside the snapshot. It ignores ``invoke``, ``specs`` and ``member_specs``.

    ``boxes=None`` reads the registry plus the signed-membership roster through ``known_boxes`` (one record
    per physical box); a ``roster_only`` record is asked over its Unimatrix member route.

    A far record carrying ``transport.relay_key`` and no ``invoke`` is asked the relay ``specs`` mode
    (``specs`` overrides ``box_transport.query_specs``): maxima and RAM available, ``maxima_source``
    ``relay_specs``, ``wrong_box`` when the reply names another box. A ``roster_only`` record is asked
    ``box_transport.query_specs_member`` (``member_specs`` overrides it), and so is a registered box whose own
    route failed for any reason but ``busy`` or ``op_missing`` (see ``_far_row``).

    The local box samples in-process; each far box is asked ``groupem.capacity_local`` through
    ``box_transport.invoke_remote`` (``invoke`` overrides it) on its own thread, so the call returns
    within about two ``timeout`` (one per route). A box that does not answer in time is ``timed_out``; a
    refusal by a concurrent call is ``busy``; a stamp without the op is ``op_missing``; a failed connection is
    ``unreachable``; a box that answered and refused, or was never asked, is ``error``
    (``_state_for_failure``). Non-ok rows carry the box's last-known maxima and ``last_seen`` from the cache plus
    a ``reason`` key; ok rows refresh the cache (first write); every call merges its rows into the live
    snapshot (second write, ``write_live_snapshot``; default beside ``cache_path`` when given).
    """
    from concurrent.futures import ThreadPoolExecutor, wait

    from coordinator_core.group_em import box_registry

    if invoke is None or specs is None:
        from coordinator_core.group_em import box_transport

        invoke = invoke or box_transport.invoke_remote
        specs = specs or box_transport.query_specs
    try:
        records = list(boxes) if boxes is not None else known_boxes()
        local = local_id if local_id is not None else box_registry.local_box_id()
    except Exception:  # noqa: BLE001 - degrade to the local box alone
        records, local = [], local_id or "local"
    uniq: dict = {}
    for r in records:
        if isinstance(r, dict) and isinstance(r.get("box_id"), str):
            uniq.setdefault(r["box_id"], r)
    records = list(uniq.values())
    if not any(r["box_id"] == local for r in records):
        records.append({"box_id": local})
    cache = read_last_known(cache_path)
    stamp = time.time() if now is None else now
    snapshot_target = Path(snapshot_path) if snapshot_path is not None else (
        Path(cache_path).parent / LIVE_SNAPSHOT_RELPATH.name if cache_path is not None else live_snapshot_path())
    dial_path = snapshot_target.with_name(DIAL_STATE_NAME)
    dial_state = _read_dial_state(dial_path) if refresh else {}
    held: dict = {}
    work: dict = {}
    pool = ThreadPoolExecutor(max_workers=max(1, len(records)))
    futures = {}
    for rec in records:
        if rec["box_id"] == local:
            futures[rec["box_id"]] = pool.submit(_local_row, local_sample)
        elif refresh:
            memory = dial_state.setdefault(rec["box_id"], {})
            out = _held_outcome(memory, stamp)
            if out is None:
                # A copy: a thread that outlives the wait must not mutate the state being written.
                work[rec["box_id"]] = dict(memory)
                futures[rec["box_id"]] = pool.submit(_refresh_far_row, rec, timeout, work[rec["box_id"]])
            else:
                held[rec["box_id"]] = out
        else:
            futures[rec["box_id"]] = pool.submit(_far_row, rec, timeout, invoke, specs, member_specs)
    wait(list(futures.values()), timeout=2 * timeout * _TIMEOUT_GRACE)
    pool.shutdown(wait=False, cancel_futures=True)
    rows, fresh = [], dict(cache)
    for rec in records:
        box_id = rec["box_id"]
        fut = futures.get(box_id)
        if fut is None:
            out: dict = held[box_id]
        elif not fut.done():
            out = {"_fail": STATE_TIMED_OUT, "reason": "timeout"}
        else:
            try:
                out = fut.result()
            except Exception as exc:  # noqa: BLE001 - one box never sinks the call
                out = {"_fail": STATE_ERROR, "reason": f"{type(exc).__name__}: {exc}"}
        if refresh and fut is not None and box_id != local:
            if isinstance(out.get("_row"), dict) and out["_row"].get("sampled_at") is None:
                out = {**out, "_row": {**out["_row"], "sampled_at": stamp}}
            if fut.done():
                dial_state[box_id] = work[box_id]
            _remember_dial(dial_state[box_id], out, stamp)
        raw = out.get("_row")
        if isinstance(raw, dict):
            row = normalize_row(box_id, {**raw, "state": STATE_OK})
            error = _error_text(raw.get("engine_sample_error"))
            if error:
                row["engine_sample_error"] = error
            if row["sampled_at"] is None:
                row["sampled_at"] = stamp
            row["last_seen"] = row["sampled_at"]
            if not row["alias"]:
                row["alias"] = box_alias(rec)
            declared = valid_core_classes((rec.get("capability") or {}).get("core_classes")
                                          if isinstance(rec.get("capability"), dict) else None)
            if row["core_classes"] is None and declared is not None:
                row["core_classes"], row["cores_by_class"] = declared, {k: len(v) for k, v in declared.items()}
            fresh[box_id] = maxima_record(row)
        else:
            lk = cache.get(box_id)
            row = timed_out_row(box_id, lk, state=out["_fail"], maxima_source="last_known" if lk else None)
            row["alias"] = row["alias"] or box_alias(rec)
            row["reason"] = out["reason"]
        row["box_id"] = box_id
        rows.append(row)
    if fresh != cache:
        try:
            write_last_known(fresh, cache_path)
        except OSError:
            pass  # best-effort: the rows are still returned; only last-known persistence is lost
    rows, dropped = _fold_machines(records, rows, local)
    rows = sorted(rows, key=lambda r: (str(r["alias"]), r["box"]))
    try:
        write_live_snapshot(
            [r for r in rows if r["box"] not in held], stamp, snapshot_target,
            current_ids={r["box_id"] for r in records}, names=set().union(*(_names_of(r) for r in records)),
            dropped=dropped, fill=[r for r in rows if r["box"] in held])
        if refresh:
            atomic_write_bytes(dial_path, (json.dumps(dial_state, sort_keys=True) + "\n").encode("utf-8"))
    except OSError:
        pass  # best-effort: the live snapshot is a convenience for the idle-balance tick
    return rows


_DOWN = (STATE_TIMED_OUT, STATE_UNREACHABLE)
_LABEL = {STATE_TIMED_OUT: "UNREACHABLE (timed out)", STATE_UNREACHABLE: "UNREACHABLE",
          STATE_OP_MISSING: "OP-MISSING", STATE_BUSY: "BUSY", STATE_ERROR: "ERROR"}


def _gb(mb: Any) -> str:
    return "?" if not isinstance(mb, (int, float)) else f"{mb / 1024:.0f}"


def _age(then: Any, now: float) -> str:
    if then is None:
        return "never"
    if not isinstance(then, (int, float)):
        return str(then)
    s = max(0, int(now - then))
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= size:
            return f"{s // size}{unit}"
    return f"{s}s"


def _max_text(row: dict) -> str:
    gpus = [g for g in (row.get("gpus") or []) if isinstance(g, dict)]
    gpu = ", ".join(f"{g.get('name') or '?'} {_gb(g.get('vram_total_mib'))}G" for g in gpus) or "no gpu"
    cores = row.get("cores")
    split = row.get("cores_by_class")
    classes = f" ({'+'.join(f'{n}{k}' for k, n in split.items())})" if isinstance(split, dict) and split else ""
    return f"{cores if cores is not None else '?'}c{classes} {_gb(row.get('ram_total_mb'))}G ram {gpu}"


def _num(v: Any, suffix: str = "") -> str:
    if v is None:
        return "?"
    return f"{v:.0f}{suffix}" if isinstance(v, (int, float)) else str(v)


def _now_text(row: dict) -> str:
    vram = row.get("vram_used_mib")
    commit = f"{_gb(row.get('commit_used_mb'))}/{_gb(row.get('commit_limit_mb'))}G"
    jobs = row.get("jobs")
    free = row.get("free_cores_by_class")
    free_text = f" freecores {'/'.join(f'{n}{k}' for k, n in free.items())}" if isinstance(free, dict) and free else ""
    return (f"cpu {_num(row.get('cpu_pct'), '%')}{free_text} free {_gb(row.get('ram_free_mb'))}G commit {commit} "
            f"vram {'?' if vram is None else _gb(vram)}G gpu {_num(row.get('gpu_util_pct'), '%')} "
            f"sess {_num(row.get('sessions'))} jobs {len(jobs) if isinstance(jobs, list) else '?'}")


def render(snapshot: list, now: Optional[float] = None) -> str:
    """The compact table: ``FLEET CAPACITY`` then one line per row (never dropped); a non-ok box prints
    ``unknown (<reason>)`` for NOW and its last-seen age; a ``power it on?`` line follows per down box."""
    stamp = time.time() if now is None else now
    lines = ["FLEET CAPACITY"]
    for row in snapshot:
        head = f"{row.get('alias') or row.get('box')} {row.get('os') or '?'}"
        if row.get("state") == STATE_OK:
            tail = f"NOW {_now_text(row)} | {_age(row.get('sampled_at'), stamp)} ago"
            error = _error_text(row.get("engine_sample_error"))
            if error:
                tail += f" | engine sample: {error}"
        else:
            label = _LABEL.get(row.get("state"), str(row.get("state")).upper())
            tail = (f"{label} NOW unknown ({row.get('reason') or row.get('state')}) | "
                    f"last seen {_age(row.get('last_seen'), stamp)} ago")
        known = row.get("cores") is not None or row.get("ram_total_mb") is not None
        lines.append(f"{head} | MAX {_max_text(row) if known else 'unknown'} | {tail}")
    lines.extend(power_on_items(snapshot))
    return "\n".join(lines)


def power_on_items(snapshot: list) -> list:
    """One ``power it on?`` line per UNREACHABLE (unreachable or timed-out) box, for the G-EM to raise
    with the PM; busy and op-missing boxes are up and get none."""
    return [f"power it on? {r.get('alias') or r.get('box')} is UNREACHABLE (last seen "
            f"{r.get('last_seen') if r.get('last_seen') is not None else 'never'})"
            for r in snapshot if r.get("state") in _DOWN]
