"""Measured-headroom admission: grant when measured free headroom covers the job's measured peak.

``decide`` is pure over a ``capacity_record`` sample, a ``job_peaks`` peak and the grants already
made on that box. Headroom per axis is measured free minus what each held grant has yet to take; a
refusal names each short axis with its need and free amount, never a slot count, and ``held_by``
names the runs holding it. ``admit`` wraps ``decide`` with the grant ledger
(``capacity-grants.jsonl``) and the refusal ledger (``capacity-waits.jsonl``) under one lock, so
concurrent grants sum their peaks. Axes: ``vram_mib``, ``ram_mb``. A grant counts until there is
evidence its job ended (``retained``); age ends only one nobody ever saw start. ``read_booked`` returns the
pid-booked rows unfiltered. Never raises.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.group_em import capacity_record
from coordinator_core.group_em.atomic_record import holder_lock

# Default ``window_s`` of a pid booking, read by the job ledger's overrun flag; it never ends a grant.
GRANT_TTL_S = capacity_record.TTL_S
# A wait row is live while its run keeps re-asking: each refusal restamps ``seen_at``.
WAIT_TTL_S = 1800.0
# How long a grant nobody can see start, run or end keeps its booking.
UNSEEN_GRANT_S = 1800.0
# How long an open START whose process cannot be checked from here (another box's) keeps a grant: its END may be lost.
OPEN_START_S = 86400.0
_CHANNEL_TAIL_BYTES = 1024 * 1024
_LOCK_TIMEOUT_S = 2.0
_AXES = ("vram_mib", "ram_mb")
PEAK_MEASURED = "measured"
PEAK_DECLARED = "declared"
# GPU rows are present but report no used VRAM (Apple unified memory): free VRAM cannot be derived.
GPU_USAGE_UNMEASURED = "gpu-usage-unmeasured"
HELD_RUNNING = "running"
HELD_NOT_STARTED = "not-started"


def _box_dir(home: Optional[Path] = None) -> Path:
    if home is None:
        from coordinator_core._settings_home import settings_home

        home = settings_home()
    return Path(home) / "state" / "group-em" / "box"


def grants_path(home: Optional[Path] = None) -> Path:
    return _box_dir(home) / "capacity-grants.jsonl"


def _channel_path(home: Optional[Path] = None) -> Path:
    return _box_dir(home) / "admission.jsonl"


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
        # invariant: with no recorded birth, a process born after the booking is a recycled pid, never the booked one.
        granted = _num(row.get("pid_bound_at")) or _num(row.get("granted_at"))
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


def _sample_time(sample: dict, now: float) -> float:
    ts = _num(sample.get("ts"))
    return ts if ts is not None else now - (_num(sample.get("age_s")) or 0.0)


def _sample_jobs(sample: dict) -> tuple[Optional[dict], set]:
    """``(running, listed)``: ``{run: job}`` of the runs a fresh sample saw running, None when it is no
    evidence, and every run it names. A ``granted`` row is this ledger read back, never proof of a start."""
    jobs = sample.get("jobs")
    if sample.get("stale") is not False or not isinstance(jobs, list):
        return None, set()
    rows = [j for j in jobs if isinstance(j, dict)]
    return {j.get("run"): j for j in rows if j.get("granted") is not True}, {j.get("run") for j in rows}


class _LocalEvidence:
    """What this machine can say about a row's process and owner; each source is read at most once."""

    def __init__(self) -> None:
        self._box: Optional[str] = None
        self._sessions: Optional[dict] = None

    def covers(self, row: dict) -> bool:
        """True for a row of this box (or naming none): another box's pids and sessions are not visible here."""
        box = row.get("box_id")
        if box is None:
            return True
        from coordinator_core.group_em import box_registry

        if self._box is None:
            self._box = box_registry.local_box_id()
        return box_registry.same_box(box, self._box)

    def owner_alive(self, row: dict) -> Optional[bool]:
        """Whether the owner session's process lives; None when the registry has no row for it (it ended
        cleanly, or its host registers no sessions)."""
        owner = row.get("owner_sid") or row.get("requester_sid")
        if not owner:
            return None
        from coordinator_core.group_em import session_registry

        if self._sessions is None:
            # trap: read_rows() without a directory snapshots every host session, too slow under the ledger lock.
            self._sessions = {r.session_id: r.pid for r in session_registry.read_rows(session_registry.registry_dir())}
        pid = self._sessions.get(owner)
        return session_registry.pid_alive(pid) if pid else None


class _Channel:
    """What the admission channel beside a ledger says about the runs named in ``rows``."""

    def __init__(self, path: Optional[Path], rows: list[dict], local: _LocalEvidence) -> None:
        self._last: dict = {}
        self._covers_since: Optional[float] = None
        if path is None:
            return
        runs = {r["run"] for r in rows if isinstance(r.get("run"), str) and not (_is_booked(r) and local.covers(r))}
        if not runs:
            return
        try:
            with open(path, "rb") as fh:
                start = max(0, fh.seek(0, 2) - _CHANNEL_TAIL_BYTES)
                fh.seek(start)
                lines = fh.read().split(b"\n")
        except FileNotFoundError:
            self._covers_since = 0.0
            return
        except OSError:
            return
        lines = lines[1:] if start else lines
        first = next((rec for line in lines if (rec := _channel_line(line)) is not None), {})
        self._covers_since = _num(first.get("ts")) if start else 0.0
        names = [json.dumps(r).encode("utf-8") for r in runs]
        for line in lines:
            if any(n in line for n in names) and (rec := _channel_line(line)) is not None:
                if rec.get("run") in runs and rec.get("phase") in ("START", "END"):
                    self._last[rec["run"]] = rec

    def state(self, row: dict, local: _LocalEvidence, now: float) -> str:
        """``ended``, ``running``, ``absent`` (no line since the grant) or ``unknown`` (not readable that far back)."""
        granted = _num(row.get("granted_at")) or 0.0
        rec = self._last.get(row.get("run"))
        if rec is not None:
            at = _num(rec.get("ts")) or 0.0
            said = self._says(rec, at, local.covers(row), now)
            # An older line can be of an earlier job of that name: it proves a live process, never an end.
            if at >= granted or said == "running":
                return said
        return "absent" if self._covers_since is not None and self._covers_since <= granted else "unknown"

    @staticmethod
    def _says(rec: dict, at: float, here: bool, now: float) -> str:
        if rec["phase"] == "END":
            return "ended"
        pids = [p for p in rec.get("pids") or [] if isinstance(p, int) and not isinstance(p, bool) and p > 0]
        if rec.get("drained_from") or not here or not (pids or rec.get("dead_pids")):
            return "running" if now - at < OPEN_START_S else "ended"
        born = rec.get("create_time") if len(pids) == 1 else None
        bound = {"pid_started_at": born, "granted_at": rec.get("ts")}
        return "running" if any(_booked_alive({**bound, "pid": p}) for p in pids) else "ended"


def _channel_line(line: bytes) -> Optional[dict]:
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _ended(row: dict, dropped: bool, channel: _Channel, local: _LocalEvidence, now: float) -> bool:
    """True when ``row``'s job is over. ``dropped``: a fresh sample of its box, later than the one that saw it
    running, does not list it."""
    ttl = _num(row.get("ttl_s"))
    if ttl is not None and not _is_booked(row):
        # external-constraint: only builds before this rule wrote ttl_s; their unpinned rows keep that expiry.
        return (_num(row.get("granted_at")) or 0.0) + ttl <= now
    here = local.covers(row)
    if _is_booked(row) and here:
        return not _booked_alive(row)
    state = channel.state(row, local, now)
    if state in ("ended", "running"):
        return state == "ended"
    # trap: a sample lists open runs from a short tail of the channel, so a long job drops out of it while it
    # runs; the drop counts only when the channel was read back to the grant and names no such run.
    if dropped and state == "absent":
        return True
    if here and row.get("seen_running_at") is None:
        owner = local.owner_alive(row)
        if owner is not None:
            return not owner
    signs = (_num(row.get(k)) or 0.0 for k in ("granted_at", "seen_running_at", "progress_at", "pid_bound_at"))
    return max(signs) + max(UNSEEN_GRANT_S, _num(row.get("window_s")) or 0.0) <= now


def retained(
    rows: list[dict], sample: Optional[dict] = None, now: Optional[float] = None, channel: Optional[Path] = None
) -> list[dict]:
    """The ``rows`` whose job has not ended.

    A grant bound to a process of this box ends with it. Any other ends when the admission ``channel``
    (``admission.jsonl`` beside the ledger) shows its END or only dead pids, when a sample that saw it running
    (``seen_running_at`` on the returned copy) is followed by one that does not, or, if no start was seen, with
    its owner session. With none of these signs it counts for ``UNSEEN_GRANT_S`` (or its longer
    ``window_s``) after its grant, last progress or last sighting.
    """
    now = time.time() if now is None else now
    sample = sample if isinstance(sample, dict) else {}
    running, listed = _sample_jobs(sample)
    sampled_at = _sample_time(sample, now)
    local = _LocalEvidence()
    posts = _Channel(channel, rows, local)
    out: list[dict] = []
    for row in rows:
        sampled = running is not None and row.get("box_id") in (None, sample.get("box_id"))
        run, seen = row.get("run"), _num(row.get("seen_running_at"))
        if sampled and run in running and not _is_booked(row):
            row = {**row, "seen_running_at": max(sampled_at, seen or 0.0)}
        dropped = sampled and seen is not None and sampled_at > seen and run not in listed
        if not _ended(row, dropped, posts, local, now):
            out.append(row)
    return out


def _observed_usage(pid: int, now: float) -> Optional[dict]:
    """``{ram_mb}`` the live process tree of ``pid`` already uses, or None when unreadable."""
    try:
        import psutil

        root = psutil.Process(pid)
        ram = 0.0
        for p in [root, *root.children(recursive=True)]:
            try:
                ram += p.memory_info().rss / (1024.0 * 1024.0)
            except psutil.Error:
                continue
        return {"ram_mb": ram}
    except Exception:
        return None


def _gpu_used(sample: dict, index: object) -> Optional[float]:
    for g in sample.get("gpus") or []:
        if isinstance(g, dict) and g.get("index") == index:
            return _num(g.get("vram_used_mib"))
    return None


def _measured_vram(sample: dict) -> Optional[dict]:
    """``{run: vram}`` the fresh sample measured per running job; None when it measured none."""
    running, _listed = _sample_jobs(sample)
    return {run: v for run, j in (running or {}).items() if (v := _num(j.get("peak_vram_mib")))} or None


def _credit_shared_vram(rows: list[dict], measured: dict, sample: dict) -> None:
    """Reduce each of ``rows`` (started, on one GPU, own VRAM unmeasured) by its share of the GPU's rise.

    The rise in used VRAM since the lowest baseline among them is counted once for the group, less what
    ``measured`` (``{run: vram}`` of started grants with their own figure) took since then: what each already
    held at that baseline is on the baseline row.
    """
    rows = [r for r in rows if _num(r.get("vram_used_at_grant_mib")) is not None]
    used = _gpu_used(sample, rows[0].get("gpu_index")) if rows else None
    total = sum(r["vram_mib"] for r in rows)
    if used is None or total <= 0:
        return
    base = min(rows, key=lambda r: r["vram_used_at_grant_mib"])
    before = base.get("vram_by_run_at_grant") if isinstance(base.get("vram_by_run_at_grant"), dict) else {}
    taken = sum(max(0.0, vram - (_num(before.get(run)) or 0.0)) for run, vram in measured.items())
    rise = used - base["vram_used_at_grant_mib"] - taken
    left = 1.0 - min(max(rise, 0.0), total) / total
    for r in rows:
        r["vram_mib"] *= left


def _usage_of(rows: list[dict], now: float) -> dict:
    """``{pid: _observed_usage}`` of the live booked ``rows``. Each read walks the process table: too slow
    under the ledger lock."""
    local = _LocalEvidence()
    return {
        r["pid"]: _observed_usage(r["pid"], now)
        for r in rows
        if _is_booked(r) and _num(r.get("ram_mb")) is not None and local.covers(r) and _booked_alive(r)
    }


def charged(held: list, sample: dict, now: float, usage: Optional[dict] = None) -> list[dict]:
    """``held`` with each started grant reduced to what it has yet to take. Returns copies.

    The sample's free figures already include a running job's use, so charging its full peak again
    counts it twice. Use comes from the sample's own row for the run, then the process tree for RAM;
    VRAM no process figure covers is credited per GPU (``_credit_shared_vram``). A grant that has not
    started, or whose use is unreadable, keeps its full peak. ``basis`` says which case applied.
    ``usage`` is ``_usage_of`` read ahead; a pid it lacks keeps its full RAM peak.
    """
    running, _listed = _sample_jobs(sample)
    local = _LocalEvidence()
    out: list[dict] = []
    shared: dict = {}
    measured: dict = {}
    for row in held:
        if not isinstance(row, dict):
            continue
        row = dict(row)
        out.append(row)
        mine = running is not None and row.get("box_id") in (None, sample.get("box_id"))
        job = running.get(row.get("run")) if mine else None
        alive = _is_booked(row) and local.covers(row) and _booked_alive(row)
        row["basis"] = HELD_RUNNING if job is not None or alive else HELD_NOT_STARTED
        if row["basis"] == HELD_NOT_STARTED:
            continue
        ram, ram_used = _num(row.get("ram_mb")), _num((job or {}).get("peak_ram_mb"))
        if ram is not None and ram_used is None and alive:
            tree = _observed_usage(row["pid"], now) if usage is None else usage.get(row["pid"])
            ram_used = _num((tree or {}).get("ram_mb"))
        if ram is not None and ram_used is not None:
            row["ram_mb"] = max(0.0, ram - ram_used)
        vram, vram_used = _num(row.get("vram_mib")), _num((job or {}).get("peak_vram_mib"))
        if vram_used is not None:
            measured.setdefault(row.get("gpu_index"), {})[row.get("run")] = vram_used
            if vram is not None:
                row["vram_mib"] = max(0.0, vram - vram_used)
        elif vram:
            shared.setdefault(row.get("gpu_index"), []).append(row)
    for index, rows in shared.items():
        # A measured job on no named card may sit on this one, so its use is never credited to another.
        _credit_shared_vram(rows, {**measured.get(None, {}), **measured.get(index, {})}, sample)
    return out


def read_held(sample: Optional[dict] = None, home: Optional[Path] = None, now: Optional[float] = None) -> list[dict]:
    """The grants under ``home`` whose job has not ended (``retained``), started or not; never raises.
    Pass them through ``charged`` with their sample before ``headroom``."""
    return retained(_rows(grants_path(home)), sample, now, _channel_path(home))


def read_booked(home: Optional[Path] = None) -> list[dict]:
    """Every pid-booked grant row under ``home``, its process alive or not; never raises."""
    return [r for r in _rows(grants_path(home)) if _is_booked(r)]


def record_progress(
    run: str,
    progress: Optional[float] = None,
    home: Optional[Path] = None,
    now: Optional[float] = None,
    *,
    pid: Optional[int] = None,
    pid_started_at: Optional[float] = None,
    done: bool = False,
) -> dict:
    """Update ``run``'s grant row under the ledger lock: set ``progress`` (stamped ``progress_at``), bind it to
    the started process ``pid``, or end it (``done``).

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
            local = _LocalEvidence()
            for r in hit:
                if progress is not None:
                    r["progress"], r["progress_at"] = progress, now
                if pid is not None:
                    r.pop("ttl_s", None)
                    r.pop("pid_started_at", None)
                    r["pid"], r["pid_bound_at"] = pid, now
                    if pid_started_at is not None and local.covers(r):
                        r["pid_started_at"] = pid_started_at
            _write_rows(gpath, [r for r in rows if r.get("run") != run] if done else rows)
        return {"updated": True, "run": run}
    except Exception:  # contract: never raise
        return {"updated": False, "run": run, "reason": "ledger_unavailable"}


def _live_waits(rows: list[dict], now: float) -> list[dict]:
    return [w for w in rows if (_num(w.get("seen_at")) or _num(w.get("since")) or 0.0) + WAIT_TTL_S > now]


def read_waits(home: Optional[Path] = None, now: Optional[float] = None) -> list[dict]:
    """Unexpired refusal wait rows ``{run, job_type, box_id, requester_sid, priority, since, seen_at}`` plus the
    refused need per axis (``ram_mb``, ``vram_mib``) when it was known; never raises."""
    return _live_waits(_rows(waits_path(home)), time.time() if now is None else now)


def _peak_axes(job_peak: Optional[dict]) -> dict:
    if not isinstance(job_peak, dict):
        return {}
    return {a: v for a in _AXES if (v := _num(job_peak.get(a))) is not None}


def headroom(sample: dict, held: Optional[list] = None, now: Optional[float] = None) -> dict:
    """Free amount per axis after the held grants of ``sample``'s box, each at the amount given
    (``charged`` first, or a running job is subtracted twice).

    ``{vram_mib, ram_mb, gpu_index, vram_reason}``: an axis the sample did not measure is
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
    out: dict = {"vram_mib": None, "ram_mb": None, "gpu_index": None, "vram_reason": None}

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
    return out


def decide(
    box_sample: dict,
    job_peak: Optional[dict],
    held: Optional[list] = None,
    declared: Optional[dict] = None,
    now: Optional[float] = None,
) -> dict:
    """``{grant, box_id, headroom, short, held_by, peak_basis, gpu_index}`` for one job on one box.

    ``job_peak`` is a ``job_peaks.peak`` entry (measured). With none, ``declared`` (same axes) is
    used and ``peak_basis`` reads ``declared``; with neither, ``short`` is
    ``[{resource: "measurement", reason: "no_measured_peak"}]``. A missing or stale sample is
    ``reason: "no_fresh_sample"``. Otherwise ``short`` holds one ``{resource, need, free}`` per axis
    whose headroom is below the peak, in vram, ram order; ``reason`` is set when the axis
    was never measured, and ``held_by`` holds ``{run, basis, ram_mb, vram_mib}`` per grant charged on a
    short axis. Every row of ``held`` counts (pass ``read_held``'s, which leaves out ended jobs); a started
    one is charged only its unmet remainder (``charged``).
    """
    return _decide(box_sample, job_peak, list(held or []), declared, time.time() if now is None else now)


def _held_by(rows: list[dict], short: list[str], box_id: object) -> list[dict]:
    return [
        {"run": r.get("run"), "basis": r["basis"], "ram_mb": r.get("ram_mb"), "vram_mib": r.get("vram_mib")}
        for r in rows
        if r.get("box_id") in (None, box_id) and any(_num(r.get(axis)) for axis in short)
    ]


def _decide(
    box_sample: dict, job_peak: Optional[dict], held: list, declared: Optional[dict], now: float, usage: Optional[dict] = None
) -> dict:
    """``decide``, with the process use ``admit`` read before taking the lock."""
    sample = box_sample if isinstance(box_sample, dict) else {}
    box_id = sample.get("box_id")
    reply: dict = {
        "grant": False, "box_id": box_id, "headroom": {}, "short": [], "held_by": [], "peak_basis": None, "gpu_index": None,
    }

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

    taken = charged(held, sample, now, usage)
    free = headroom(sample, taken, now)
    reply["headroom"] = {a: free[a] for a in _AXES}
    short, short_axes = [], []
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
            short_axes.append(axis)
    reply["short"] = short
    reply["held_by"] = _held_by(taken, short_axes, box_id)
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
    defaults to ``GRANT_TTL_S``). Each write drops the rows of ended jobs (``retained``). A lock or
    I/O failure returns the decision unrecorded with ``recorded: False``.
    """
    now = time.time() if now is None else now
    gpath, wpath = grants_path(home), waits_path(home)
    try:
        gpath.parent.mkdir(parents=True, exist_ok=True)
        sample = box_sample if isinstance(box_sample, dict) else {}
        usage = _usage_of(_rows(gpath), now)
        with holder_lock(gpath, timeout=_LOCK_TIMEOUT_S):
            held = retained(_rows(gpath), sample, now, _channel_path(home))
            live = [r for r in held if r.get("run") != run]
            reply = _decide(sample, job_peak, live, declared, now, usage)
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
                    "requester_sid": requester_sid,
                    "vram_used_at_grant_mib": _gpu_used(sample, reply["gpu_index"]) if axes.get("vram_mib") else None,
                    "vram_by_run_at_grant": _measured_vram(sample) if axes.get("vram_mib") else None,
                    "window_s": window_s if window_s is not None or pid is None else GRANT_TTL_S,
                    "expected_rate": expected_rate,
                    "rate_unit": rate_unit,
                }
                live[-1].update({k: v for k, v in booking.items() if v is not None})
                _write_rows(gpath, live)
                if len(waits) != len(all_waits):
                    _write_rows(wpath, waits)
            else:
                need = _peak_axes(job_peak) or _peak_axes(declared)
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
                        **need,
                    }
                )
                _write_rows(wpath, waits)
                # invariant: a refused re-ask keeps the run's earlier grant; only its job's end drops it.
                _write_rows(gpath, held)
        reply["recorded"] = True
    except Exception:  # contract: decide, never raise
        reply = decide(box_sample, job_peak, [], declared, now)
        reply.update(grant=False, short=[{"resource": "measurement", "reason": "ledger_unavailable"}], recorded=False)
    return reply
