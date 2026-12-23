"""How much more work each box can take beside what it already runs, for the watch.

Room is measured free memory minus what the jobs already admitted may still take. ``rows`` are
``fleet_live.FIELDS`` rows; two of their keys are read here first: ``growth`` (``growth_of``) and
``ability`` (``{cuda, metal, ue, p4, arch}``). RAM is in MB, card memory in MiB, and an
unmeasured axis is None, never 0. CPU is no axis. ``foreign_held`` and ``queued_work`` read this
box's ledgers; everything else is pure. Starts no process and never raises.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core.group_em import capacity_admit, fleet_balance, job_peaks

MIN_PEAK_SAMPLES = 3
MAX_FITS = 3
# Job types that need an Unreal install on the box (docs/pm-rulings.md #102).
UE_JOB_TYPES = frozenset({"unreal-editor", "ubt-compile"})
# A per-run name (``<slug>-workflow-<hash>``) is measured once and never comes back.
_ONE_OFF = re.compile(r"-workflow-|(?:^|[^0-9a-z])[0-9a-f]{8,}(?:$|[^0-9a-z])")
_num = fleet_balance._num


def growth_of(held: list, sample: dict, now: float) -> dict:
    """``{ram_mb, vram_mib: {gpu index as str: MiB}}`` the box's own grants may still take.

    ``held`` is ``capacity_admit.read_held`` for that box and ``sample`` its ``capacity_record`` sample.
    A booking is a peak, so the sum is an upper bound. A grant naming no card is under ``""``.
    """
    out: dict = {"ram_mb": 0.0, "vram_mib": {}}
    for row in capacity_admit.charged(held, sample, now):
        out["ram_mb"] += _num(row.get("ram_mb")) or 0.0
        vram = _num(row.get("vram_mib")) or 0.0
        if vram:
            index = row.get("gpu_index")
            key = "" if index is None else str(index)
            out["vram_mib"][key] = out["vram_mib"].get(key, 0.0) + vram
    return out


def foreign_held(home: Optional[Path] = None, now: Optional[float] = None) -> dict:
    """``{box_id: grants}`` this box's ledger holds for other boxes; a box's own grants are in its ``growth``."""
    try:
        from coordinator_core.group_em import box_registry

        local, out = box_registry.local_box_id(home), {}
        for row in capacity_admit.read_held(None, home, now):
            box = row.get("box_id")
            if isinstance(box, str) and box and not box_registry.same_box(box, local):
                out.setdefault(box, []).append(row)
        return out
    except Exception:  # contract: never raises
        return {}


def _free_ram(row: dict) -> Optional[float]:
    free, limit, used = (_num(row.get(k)) for k in ("ram_free_mb", "commit_limit_mb", "commit_used_mb"))
    if free is None or limit is None or used is None:
        return free
    return min(free, limit - used)


def _unseen(row: dict, held: object) -> list:
    """The ``held`` grants the box itself does not report: its own ``growth`` covers the rest."""
    jobs = row.get("jobs")
    runs = {j.get("run") for j in jobs if isinstance(j, dict)} if isinstance(jobs, list) else set()
    return [h for h in held or [] if isinstance(h, dict) and h.get("run") not in runs]


def room(row: dict, held: object = ()) -> dict:
    """``{ram_mb, vram_mib, gpu_index, shared}`` a further job could use now, on the card with most room.

    ``held`` is this box's ``foreign_held`` entry. ``shared`` marks unified memory, where the card's room
    is the RAM room. A row without ``growth`` has no known room: its jobs may still take any of the free memory.
    """
    out = {"ram_mb": None, "vram_mib": None, "gpu_index": None, "shared": False}
    growth = row.get("growth")
    if not isinstance(growth, dict):
        return out
    held = _unseen(row, held)
    ram = _free_ram(row)
    if ram is not None:
        ram -= (_num(growth.get("ram_mb")) or 0.0) + sum(_num(h.get("ram_mb")) or 0.0 for h in held)
        ram = max(0.0, ram)
    out["ram_mb"] = ram
    grown = growth.get("vram_mib") if isinstance(growth.get("vram_mib"), dict) else {}
    gpus = [g for g in row.get("gpus") or [] if isinstance(g, dict)]
    if any(g.get("unified") for g in gpus):
        return {**out, "vram_mib": ram, "shared": True}
    known = {str(g.get("index")) for g in gpus}
    # A booking on no known card may land on any of them, so it lowers each.
    loose = sum(_num(v) or 0.0 for k, v in grown.items() if k not in known)
    loose += sum(_num(h.get("vram_mib")) or 0.0 for h in held if str(h.get("gpu_index")) not in known)
    for g in gpus:
        total, used, index = _num(g.get("vram_total_mib")), _num(g.get("vram_used_mib")), str(g.get("index"))
        if total is None or used is None:
            continue
        taken = loose + (_num(grown.get(index)) or 0.0)
        taken += sum(_num(h.get("vram_mib")) or 0.0 for h in held if str(h.get("gpu_index")) == index)
        free = max(0.0, total - used - taken)
        if out["vram_mib"] is None or free > out["vram_mib"]:
            out["vram_mib"], out["gpu_index"] = free, g.get("index")
    return out


def can_run(job: Mapping, ability: object) -> bool:
    """False when the job needs a CUDA card or Unreal and ``ability`` does not say the box has it."""
    able = ability if isinstance(ability, dict) else {}
    if _num(job.get("vram_mib")) and able.get("cuda") is not True:
        return False
    return job.get("job_type") not in UE_JOB_TYPES or able.get("ue") is True


def _count(free: dict, need: Mapping) -> int:
    """How many such jobs go in side by side; 0 when an axis it needs is unmeasured or it has no RAM figure."""
    ram = _num(need.get("ram_mb"))
    if not ram or free["ram_mb"] is None:
        return 0
    n = free["ram_mb"] / ram
    vram = _num(need.get("vram_mib"))
    if vram:
        n = min(n, (free["vram_mib"] or 0.0) / vram)
    return int(n)


def fits(free: dict, peaks: object, ability: object = None) -> list[tuple[str, int]]:
    """``[(job type, how many)]``: the largest ``MAX_FITS`` measured job types that go in now, by RAM."""
    found = []
    for name, entry in (peaks.items() if isinstance(peaks, dict) else ()):
        if not isinstance(entry, dict) or _ONE_OFF.search(str(name)):
            continue
        if (_num(entry.get("samples")) or 0) < MIN_PEAK_SAMPLES or not can_run({**entry, "job_type": name}, ability):
            continue
        n = _count(free, entry)
        if n:
            found.append((-entry["ram_mb"], name, n))
    return [(name, n) for _, name, n in sorted(found)[:MAX_FITS]]


def queued_work(home: Optional[Path] = None, now: Optional[float] = None) -> list[dict]:
    """``[{run, job_type, ram_mb, vram_mib, need_known}]``: the live refusals and the vacant-seat waiters.

    A refusal's need is, per axis, its measured peak, else the amount on its wait row. ``need_known`` is False
    when neither exists on any axis.
    """
    from coordinator_core.group_em import slot_grant

    clock = time.time() if now is None else now
    out: list[dict] = []
    try:
        waits = capacity_admit.read_waits(home, clock)
        peaks = job_peaks._load(job_peaks._path(home)) if waits else {}
        for w in waits:
            peak = peaks.get(w.get("job_type"))
            peak = peak if isinstance(peak, dict) else {}
            need = [peak.get(a) if _num(peak.get(a)) is not None else w.get(a) for a in ("ram_mb", "vram_mib")]
            out.append(_job(w.get("run"), w.get("job_type"), *need))
    except Exception:  # contract: never raises
        pass
    try:
        base = None if home is None else Path(home) / "state" / "group-em"
        for path in slot_grant._capacity_path("x", "x", base).parent.glob("*.json"):
            t = slot_grant._read_capacity(path)
            if t is None or t.get("kind") != slot_grant.CAPACITY_WAIT_KIND or t.get("admitted_at"):
                continue
            seen = slot_grant._parse_iso(t.get("last_seen"))
            if seen is not None and clock < seen + slot_grant.CAPACITY_WAIT_TTL_S:
                out.append(_job(t.get("run"), None, t.get("declared_peak_mb"), None))
    except Exception:  # contract: never raises
        pass
    return out


def _job(run: object, job_type: object, ram: object, vram: object) -> dict:
    ram, vram = _num(ram), _num(vram)
    return {"run": run, "job_type": job_type, "ram_mb": ram, "vram_mib": vram, "need_known": ram is not None or vram is not None}


def _goes_in(job: dict, free: dict, ability: object) -> bool:
    if not can_run(job, ability) or not free["ram_mb"]:
        return False
    # An unknown need counts as fitting any room: the reader of the alert decides.
    ram, vram = job["ram_mb"] or 0.0, job["vram_mib"] or 0.0
    return ram <= free["ram_mb"] and (not vram or (free["vram_mib"] or 0.0) >= vram)


def _boxes(rows: object, held_by_box: object, now: float) -> list[tuple[str, dict, list]]:
    held = held_by_box if isinstance(held_by_box, Mapping) else {}
    return [
        (key, fleet_balance._freshest(members, now), fleet_balance._merged(held, ids))
        for key, members, ids in fleet_balance._collapse(rows)
    ]


def scan_room(
    rows: object,
    queued: list,
    dwell: Optional[Mapping[str, float]] = None,
    seen: Optional[Mapping[str, float]] = None,
    now: Optional[float] = None,
    held_by_box: Optional[Mapping[str, list]] = None,
) -> tuple[list[dict], dict, dict]:
    """``(alerts, dwell, seen)``: one alert per box with room for a queued job for ``fleet_balance.IDLE_DWELL_S``.

    An alert is ``{box, alias, room_s, ram_mb, vram_mib, run, need_known}``. ``dwell`` and ``seen`` are carried by the
    caller. A fresh row without such room ends the episode. A box with no fresh ``ok`` row proves nothing: it
    raises no alert and keeps its clock until its last fresh row is ``TICK_GAP_S`` old.
    """
    try:
        clock = time.time() if now is None else now
        since_by, last_by = (dict(m) if isinstance(m, Mapping) else {} for m in (dwell, seen))
        alerts, carried, observed = [], {}, {}
        for box, row, held in _boxes(rows, held_by_box, clock):
            since, last = _num(since_by.get(box)), _num(last_by.get(box))
            if since is None or last is None or clock - last > fleet_balance.TICK_GAP_S:
                since = None
            if not fleet_balance._measurable(row, clock):
                if since is not None and queued:
                    carried[box], observed[box] = since, last
                continue
            free = room(row, held)
            job = next((j for j in queued if _goes_in(j, free, row.get("ability"))), None)
            if job is None:
                continue
            since = clock if since is None else since
            carried[box], observed[box] = since, clock
            if clock - since >= fleet_balance.IDLE_DWELL_S:
                alerts.append({
                    "box": box, "alias": row.get("alias") or box, "room_s": clock - since, "ram_mb": free["ram_mb"],
                    "vram_mib": free["vram_mib"], "run": job["run"], "need_known": job["need_known"],
                })
        return alerts, carried, observed
    except Exception:  # contract: never raises
        return [], dict(dwell or {}), dict(seen or {})


def _gb(mb: Optional[float]) -> str:
    return "unmeasured" if mb is None else f"{mb / 1024:.0f} GB"


def _of(free: Optional[float], total: Optional[float]) -> str:
    return f"{'unmeasured' if free is None else format(free / 1024, '.0f')}/{_gb(total)} free"


def _runs_text(ability: object) -> str:
    if not isinstance(ability, dict):
        return "ability unmeasured"
    names = [label for key, label in (("cuda", "CUDA"), ("metal", "Metal"), ("ue", "UE"), ("p4", "p4")) if ability.get(key)]
    return f"runs {', '.join(names)}" if names else "runs CPU work only"


def _growth_text(growth: object) -> str:
    if not isinstance(growth, dict):
        return "growth of booked jobs unmeasured"
    vram = growth.get("vram_mib")
    card = sum(_num(v) or 0.0 for v in vram.values()) if isinstance(vram, dict) else 0.0
    return f"booked jobs may still take up to {_gb(_num(growth.get('ram_mb')))} RAM, {_gb(card)} card"


def _line(name: str, row: dict, held: list, peaks: object, now: float) -> str:
    head = f"box {name} {row.get('os') or '?'}"
    gpus = row.get("gpus")
    cards = [g for g in gpus if isinstance(g, dict)] if isinstance(gpus, list) else []
    ram_total = _num(row.get("ram_total_mb"))
    if not fleet_balance._measurable(row, now):
        state = row.get("state") or "unknown"
        if state == "ok":
            age, sampled = _num(row.get("age_s")), _num(row.get("sampled_at"))
            age = age if age is not None else (None if sampled is None else now - sampled)
            state = "stale" if age is None else f"stale, sampled {age / 60:.0f}m ago"
        totals = [f"RAM {_gb(ram_total)}", *(f"{g.get('name') or 'card'} {_gb(_num(g.get('vram_total_mib')))}" for g in cards)]
        return f"{head} | {state} | last known total {', '.join(totals)}"
    parts = [head, f"RAM {_of(_free_ram(row), ram_total)}"]
    for g in cards:
        if g.get("unified"):
            parts.append(f"{g.get('name') or 'card'} shares RAM")
            continue
        total, used = _num(g.get("vram_total_mib")), _num(g.get("vram_used_mib"))
        parts.append(f"{g.get('name') or 'card'} {_of(None if total is None or used is None else total - used, total)}")
    if not cards:
        parts.append("no measurable card" if isinstance(gpus, list) else "card memory unmeasured")
    free = room(row, held)
    parts += [_runs_text(row.get("ability")), _growth_text(row.get("growth"))]
    card = "" if not cards else ", card shares it" if free["shared"] else f", {_gb(free['vram_mib'])} card"
    parts.append(f"room {_gb(free['ram_mb'])} RAM{card}")
    also = fits(free, peaks, row.get("ability"))
    if also:
        parts.append("also fits: " + ", ".join(f"{job} x{n}" for job, n in also))
    return " | ".join(parts)


def box_lines(rows: object, held_by_box: object = None, peaks: object = None, now: Optional[float] = None) -> list[str]:
    """One printed line per physical box: totals, free memory, what it runs, room and what else fits.
    ``peaks`` is the whole job-peak store."""
    try:
        clock = time.time() if now is None else now
        return [_line(str(r.get("alias") or key), r, held, peaks, clock) for key, r, held in _boxes(rows, held_by_box, clock)]
    except Exception:  # contract: never raises
        return []
