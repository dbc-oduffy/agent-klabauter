"""Measured-headroom admission: grant when measured free headroom covers the job's measured peak.

``decide`` is pure over a ``capacity_record`` sample, a ``job_peaks`` peak and the grants already
made on that box but not yet visible in the sample. Headroom per axis is measured free minus the
held peaks; a refusal names each short axis with its need and free amount, never a slot count.
``admit`` wraps ``decide`` with the grant ledger (``capacity-grants.jsonl``) and the refusal
ledger (``capacity-waits.jsonl``) under one lock, so concurrent grants sum their peaks. Axes:
``vram_mib``, ``ram_mb``, ``cores``. A grant may be booked to a process (``pid`` plus owner, window,
expected rate); a booked row outlives its start and ``ttl_s`` until its pid is gone, and
``read_booked`` returns it unfiltered. Never raises.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.group_em import capacity_record
from coordinator_core.group_em.atomic_record import holder_lock

# A grant is held until its run shows in a sample's jobs[]; a stamp can lag one watch tick, so a
# grant outlives the record TTL before it is dropped as never started.
GRANT_TTL_S = capacity_record.TTL_S
# A wait row is live while its run keeps re-asking: each refusal restamps ``seen_at``.
WAIT_TTL_S = 1800.0
_LOCK_TIMEOUT_S = 2.0
_AXES = ("vram_mib", "ram_mb", "cores")
PEAK_MEASURED = "measured"
PEAK_DECLARED = "declared"
# GPU rows are present but report no used VRAM (Apple unified memory): free VRAM cannot be derived.
GPU_USAGE_UNMEASURED = "gpu-usage-unmeasured"


def _box_dir(home: Optional[Path] = None) -> Path:
    if home is None:
        from coordinator_core._settings_home import settings_home

        home = settings_home()
    return Path(home) / "state" / "group-em" / "box"


def grants_path(home: Optional[Path] = None) -> Path:
    return _box_dir(home) / "capacity-grants.jsonl"


def waits_path(home: Optional[Path] = None) -> Path:
    return _box_dir(home) / "capacity-waits.jsonl"


def _is_booked(row: dict) -> bool:
    pid = row.get("pid")
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def _booked_alive(row: dict) -> bool:
    from coordinator_core.group_em.session_registry import pid_alive

    if not (_is_booked(row) and pid_alive(row["pid"])):
        return False
    recorded = _num(row.get("pid_started_at"))
    from coordinator_core.ask_spool.record import pid_create_time
    from coordinator_core.group_em.job_ledger import START_TOLERANCE_S

    seen = pid_create_time(row["pid"])
    if recorded is None:
        # invariant: with no recorded birth, a process born after the grant is a recycled pid, never the booked one.
        granted = _num(row.get("granted_at"))
        return seen is None or granted is None or seen <= granted + START_TOLERANCE_S
    return seen is None or abs(recorded - seen) <= START_TOLERANCE_S


def _num(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return float(value)


def _rows(path: Path) -> list[dict]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return []
    out: list[dict] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _write_rows(path: Path, rows: list[dict]) -> None:
    body = "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows)
    atomic_write_bytes(path, body.encode("utf-8"))


def live_held(rows: list[dict], sample: dict, now: float) -> list[dict]:
    """``rows`` whose grant is unexpired and whose run is not yet in ``sample["jobs"]``."""
    started = {j.get("run") for j in (sample.get("jobs") or []) if isinstance(j, dict)}
    return [
        r
        for r in rows
        if r.get("run") not in started
        and (_num(r.get("granted_at")) or 0.0) + (_num(r.get("ttl_s")) or GRANT_TTL_S) > now
    ]


def _observed_usage(pid: int, now: float) -> Optional[dict]:
    """``{ram_mb, cores}`` the live process tree of ``pid`` already uses, or None when unreadable.

    ``cores`` is the tree's cpu time over its age, so a young busy process reads low and keeps
    most of its booking; no sleep, no sampling window.
    """
    try:
        import psutil

        root = psutil.Process(pid)
        tree = [root, *root.children(recursive=True)]
        ram = cpu = 0.0
        for p in tree:
            try:
                ram += p.memory_info().rss / (1024.0 * 1024.0)
                t = p.cpu_times()
                cpu += t.user + t.system
            except psutil.Error:
                continue
        age = max(now - root.create_time(), 1.0)
        return {"ram_mb": ram, "cores": cpu / age}
    except Exception:
        return None


def charged(held: list, now: float) -> list[dict]:
    """``held`` with each started, pid-booked grant reduced to its unmet remainder.

    A booked grant whose pid is alive is a running process: the sample's ``ram_avail_mb`` and
    ``load_pct`` already include what it uses, so charging its full peak again counts it twice.
    ``ram_mb`` and ``cores`` drop by the tree's observed use (never below 0); ``vram_mib`` stays
    whole because the sample cannot attribute used VRAM to a pid. Unbooked, dead-pid and
    unobservable grants keep their full peak. Returns copies; the ledger rows are untouched.
    """
    out: list[dict] = []
    for row in held:
        if isinstance(row, dict) and _is_booked(row) and _booked_alive(row):
            seen = _observed_usage(row["pid"], now)
            if seen is not None:
                row = dict(row)
                for axis in ("ram_mb", "cores"):
                    peak = _num(row.get(axis))
                    if peak is not None:
                        row[axis] = max(0.0, peak - seen[axis])
        out.append(row)
    return out


def read_held(sample: Optional[dict] = None, home: Optional[Path] = None, now: Optional[float] = None) -> list[dict]:
    """Unexpired grants under ``home`` whose run is not yet in ``sample["jobs"]``; never raises."""
    now = time.time() if now is None else now
    return live_held(_rows(grants_path(home)), sample if isinstance(sample, dict) else {}, now)


def read_booked(home: Optional[Path] = None) -> list[dict]:
    """Every pid-booked grant row under ``home``, started or past ``ttl_s`` or not; never raises."""
    return [r for r in _rows(grants_path(home)) if _is_booked(r)]


def record_progress(
    run: str, progress: float, home: Optional[Path] = None, now: Optional[float] = None
) -> dict:
    """Set ``progress`` (stamped ``progress_at``) on ``run``'s grant row under the ledger lock.

    ``{updated, run}``; ``updated`` False carries ``reason`` ``no_grant`` or ``ledger_unavailable``.
    Never raises.
    """
    now = time.time() if now is None else now
    gpath = grants_path(home)
    try:
        with holder_lock(gpath, timeout=_LOCK_TIMEOUT_S):
            rows = _rows(gpath)
            hit = [r for r in rows if r.get("run") == run]
            if not hit:
                return {"updated": False, "run": run, "reason": "no_grant"}
            for r in hit:
                r["progress"], r["progress_at"] = progress, now
            _write_rows(gpath, rows)
        return {"updated": True, "run": run}
    except Exception:  # contract: never raise
        return {"updated": False, "run": run, "reason": "ledger_unavailable"}


def _live_waits(rows: list[dict], now: float) -> list[dict]:
    return [w for w in rows if (_num(w.get("seen_at")) or _num(w.get("since")) or 0.0) + WAIT_TTL_S > now]


def read_waits(home: Optional[Path] = None, now: Optional[float] = None) -> list[dict]:
    """Unexpired refusal wait rows ``{run, job_type, requester_sid, priority, since, seen_at}``; never raises."""
    return _live_waits(_rows(waits_path(home)), time.time() if now is None else now)


def _peak_axes(job_peak: Optional[dict]) -> dict:
    if not isinstance(job_peak, dict):
        return {}
    return {a: v for a in _AXES if (v := _num(job_peak.get(a))) is not None}


def headroom(sample: dict, held: Optional[list] = None, now: Optional[float] = None) -> dict:
    """Free amount per axis after the held grants of ``sample``'s box.

    ``{vram_mib, ram_mb, cores, gpu_index, vram_reason}``: an axis the sample did not measure is
    None. ``vram_mib`` is the free VRAM of the freest GPU (a job runs on one GPU) and ``gpu_index``
    names it; ``vram_reason`` carries the sample's ``gpu_unavailable`` text when there is no GPU row.
    """
    sample = sample if isinstance(sample, dict) else {}
    box_id = sample.get("box_id")
    mine = [
        h
        for h in (held or [])
        if isinstance(h, dict) and (h.get("box_id") in (None, box_id))
    ]
    out: dict = {"vram_mib": None, "ram_mb": None, "cores": None, "gpu_index": None, "vram_reason": None}

    per_gpu: list[tuple[float, object]] = []
    for g in sample.get("gpus") or []:
        total, used = _num(g.get("vram_total_mib")), _num(g.get("vram_used_mib"))
        if total is None or used is None:
            continue
        taken = sum(_num(h.get("vram_mib")) or 0.0 for h in mine if h.get("gpu_index") == g.get("index"))
        per_gpu.append((total - used - taken, g.get("index")))
    if per_gpu:
        unassigned = sum(
            _num(h.get("vram_mib")) or 0.0
            for h in mine
            if h.get("gpu_index") is None or h.get("gpu_index") not in [i for _, i in per_gpu]
        )
        best = max(per_gpu, key=lambda p: p[0])
        out["vram_mib"], out["gpu_index"] = best[0] - unassigned, best[1]
    else:
        reason = sample.get("gpu_unavailable")
        if isinstance(reason, str):
            out["vram_reason"] = reason
        else:
            out["vram_reason"] = GPU_USAGE_UNMEASURED if sample.get("gpus") else capacity_record.GPU_NOT_SAMPLED

    ram = _num(sample.get("ram_avail_mb"))
    if ram is not None:
        out["ram_mb"] = ram - sum(_num(h.get("ram_mb")) or 0.0 for h in mine)

    cores = _num(sample.get("cores_logical")) or _num(sample.get("cores_physical"))
    load = _num(sample.get("load_pct"))
    if cores is not None and load is not None:
        out["cores"] = cores - cores * min(load, 100.0) / 100.0 - sum(_num(h.get("cores")) or 0.0 for h in mine)
    return out


def decide(
    box_sample: dict,
    job_peak: Optional[dict],
    held: Optional[list] = None,
    declared: Optional[dict] = None,
    now: Optional[float] = None,
) -> dict:
    """``{grant, box_id, headroom, short, peak_basis, gpu_index}`` for one job on one box.

    ``job_peak`` is a ``job_peaks.peak`` entry (measured). With none, ``declared`` (same axes) is
    used and ``peak_basis`` reads ``declared``; with neither, ``short`` is
    ``[{resource: "measurement", reason: "no_measured_peak"}]``. A missing or stale sample is
    ``reason: "no_fresh_sample"``. Otherwise ``short`` holds one ``{resource, need, free}`` per axis
    whose headroom is below the peak, in vram, ram, cores order; ``reason`` is set when the axis
    was never measured. Held grants for this box that already show in the sample's jobs are ignored;
    a started pid-booked grant is charged only its unmet remainder (see ``charged``).
    """
    sample = box_sample if isinstance(box_sample, dict) else {}
    now = time.time() if now is None else now
    box_id = sample.get("box_id")
    reply: dict = {"grant": False, "box_id": box_id, "headroom": {}, "short": [], "peak_basis": None, "gpu_index": None}

    need, basis = _peak_axes(job_peak), PEAK_MEASURED
    if not need:
        need, basis = _peak_axes(declared), PEAK_DECLARED
    if not need:
        reply["short"] = [{"resource": "measurement", "reason": "no_measured_peak"}]
        return reply
    reply["peak_basis"] = basis

    if sample.get("stale") is True:
        reply["short"] = [{"resource": "measurement", "reason": "no_fresh_sample"}]
        return reply

    free = headroom(sample, charged(live_held([h for h in (held or []) if isinstance(h, dict)], sample, now), now), now)
    reply["headroom"] = {a: free[a] for a in _AXES}
    short = []
    for axis in _AXES:
        if axis not in need:
            continue
        have = free[axis]
        if have is None:
            entry = {"resource": axis.split("_")[0], "need": need[axis], "free": None}
            entry["reason"] = free["vram_reason"] if axis == "vram_mib" else "not_measured"
            short.append(entry)
        elif have < need[axis]:
            short.append({"resource": axis.split("_")[0], "need": need[axis], "free": have})
    reply["short"] = short
    if not short:
        reply["grant"] = True
        reply["gpu_index"] = free["gpu_index"] if "vram_mib" in need else None
    return reply


def admit(
    run: str,
    job_type: str,
    box_sample: dict,
    job_peak: Optional[dict],
    home: Optional[Path] = None,
    declared: Optional[dict] = None,
    requester_sid: Optional[str] = None,
    priority: Optional[str] = None,
    now: Optional[float] = None,
    *,
    pid: Optional[int] = None,
    pid_started_at: Optional[float] = None,
    owner_sid: Optional[str] = None,
    window_s: Optional[float] = None,
    expected_rate: Optional[float] = None,
    rate_unit: Optional[str] = None,
) -> dict:
    """Decide under the ledger lock, then record: a grant row on success, a wait row on refusal.

    Grants and waits live under ``home``'s ``state/group-em/box``. A repeat ``run`` is one row:
    a re-grant replaces its grant, a repeat refusal keeps the first ``since`` and restamps
    ``seen_at``; a wait unseen for ``WAIT_TTL_S`` is dropped. A grant clears the
    run's wait. The keyword-only booking fields land on the grant row when given (``window_s``
    reads ``ttl_s`` when absent); a row carrying ``pid`` is kept by later admits until that pid is
    gone, though ``live_held`` no longer counts it. A lock or I/O failure returns the decision
    unrecorded with ``recorded: False``.
    """
    now = time.time() if now is None else now
    gpath, wpath = grants_path(home), waits_path(home)
    try:
        gpath.parent.mkdir(parents=True, exist_ok=True)
        with holder_lock(gpath, timeout=_LOCK_TIMEOUT_S):
            rows = [r for r in _rows(gpath) if r.get("run") != run]
            sample = box_sample if isinstance(box_sample, dict) else {}
            live = live_held(rows, sample, now)
            in_live = {id(r) for r in live}
            booked = [r for r in rows if id(r) not in in_live and _booked_alive(r)]
            reply = decide(sample, job_peak, live, declared, now)
            all_waits = _rows(wpath)
            waits = [w for w in _live_waits(all_waits, now) if w.get("run") != run]
            if reply["grant"]:
                axes = _peak_axes(job_peak) or _peak_axes(declared)
                live.append(
                    {
                        "run": run,
                        "job_type": job_type,
                        "box_id": reply["box_id"],
                        "gpu_index": reply["gpu_index"],
                        "granted_at": now,
                        "ttl_s": GRANT_TTL_S,
                        **{a: axes.get(a) for a in _AXES},
                    }
                )
                if pid is not None and pid_started_at is None:
                    # invariant: a pid booking carries its birth, so a recycled pid never reads as the booked process.
                    from coordinator_core.ask_spool.record import pid_create_time

                    pid_started_at = pid_create_time(pid)
                booking = {
                    "pid": pid,
                    "pid_started_at": pid_started_at,
                    "owner_sid": owner_sid,
                    "window_s": window_s if window_s is not None or pid is None else GRANT_TTL_S,
                    "expected_rate": expected_rate,
                    "rate_unit": rate_unit,
                }
                live[-1].update({k: v for k, v in booking.items() if v is not None})
                _write_rows(gpath, live + booked)
                if len(waits) != len(all_waits):
                    _write_rows(wpath, waits)
            else:
                since = next((w.get("since") for w in _live_waits(all_waits, now) if w.get("run") == run), now)
                waits.append(
                    {
                        "run": run,
                        "job_type": job_type,
                        "box_id": reply["box_id"],
                        "requester_sid": requester_sid,
                        "priority": priority,
                        "since": since,
                        "seen_at": now,
                    }
                )
                _write_rows(wpath, waits)
                _write_rows(gpath, live + booked)
        reply["recorded"] = True
    except Exception:  # contract: decide, never raise
        reply = decide(box_sample, job_peak, [], declared, now)
        reply.update(grant=False, short=[{"resource": "measurement", "reason": "ledger_unavailable"}], recorded=False)
    return reply
