"""cpu_saturation: pure decision helpers for the box CPU-saturation guard.

Busy-percent streak, the wake line, the CPU-orphan predicate, thresholds from the machine
registry, and the `contain` signature `cpu_contain` implements. Everything is injectable and
never raises; the caller (watch.py) supplies the sampled busy percent, process rows, the
orphan predicate and the protected list, so `coordinator_core/box_memory` imports nothing from
`coordinator_core/group_em`.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Protocol

from coordinator_core.box_memory import pressure
from coordinator_core.group_em.capacity_record import TTL_S

KEY_BUSY_PCT = "box.saturation_busy_pct"
KEY_TICKS = "box.saturation_ticks"
KEY_PROC_CORE_PCT = "box.saturation_proc_core_pct"
KEY_PROTECTED = "box.saturation_protected"

DEFAULT_BUSY_PCT = 90.0
DEFAULT_TICKS = 3
DEFAULT_PROC_CORE_PCT = 80.0
DEFAULT_PROTECTED = (
    "system", "registry", "smss.exe", "csrss.exe", "wininit.exe", "winlogon.exe",
    "services.exe", "lsass.exe", "svchost.exe", "explorer.exe", "dwm.exe",
    "launchd", "kernel_task", "windowserver", "systemd", "init",
    "claude", "claude.exe", "codex", "codex.exe",
)
MIN_ORPHAN_AGE_S = 5 * 60
MIN_SAMPLE_GAP_S = 30.0


def next_state(prev: Any, busy_pct: Optional[float], threshold: float, n: int = 3) -> tuple[dict, bool]:
    """Advance the over-threshold streak; fire exactly once when it reaches `n`.

    State is `{"count": int}`. A missing or malformed `prev` is the initial state; a None or
    non-numeric `busy_pct` resets without firing; `busy_pct < threshold` re-arms (at or above
    the threshold counts)."""
    count = 0
    if isinstance(prev, dict):
        raw = prev.get("count")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
            count = raw
    try:
        over = busy_pct is not None and not isinstance(busy_pct, bool) and float(busy_pct) >= float(threshold)
    except (TypeError, ValueError):
        over = False
    if not over:
        return {"count": 0}, False
    count += 1
    return {"count": count}, count == n


def _num(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _pct_txt(value: Any) -> str:
    n = _num(value)
    return "?" if n is None else f"{n:.0f}"


_STORM_KINDS_MAX = 5
_STORM_KIND_CHARS = 60


def _word(value: Any) -> str:
    return (" ".join(value.split()) if isinstance(value, str) else "") or "?"


def _storm_txt(storm: Any) -> str:
    try:
        if not isinstance(storm, dict):
            return "storm: unmeasured"
        raw = storm.get("kinds")
        kinds = []
        for k in (raw if isinstance(raw, (list, tuple)) else ())[:_STORM_KINDS_MAX]:
            k = k if isinstance(k, dict) else {}
            count = _num(k.get("count"))
            kinds.append(
                f"{_word(k.get('kind'))[:_STORM_KIND_CHARS]} x{'?' if count is None else f'{count:.0f}'} "
                f"{_pct_txt(k.get('cpu_pct'))}% {_word(k.get('session'))}@{_word(k.get('repo'))}"
            )
        rate = _num(storm.get("starts_per_s"))
        return (
            f"storm: {_pct_txt(storm.get('window_s'))}s starts>={'?' if rate is None else f'{rate:.1f}'}/s "
            f"short-lived={_pct_txt(storm.get('short_lived_pct'))}% kernel={_pct_txt(storm.get('kernel_pct'))}% "
            f"unattributed={_pct_txt(storm.get('unattributed_pct'))}% kinds: {', '.join(kinds) or 'none'}"
        )
    except Exception:
        return "storm: unmeasured"


def saturation_line(
    alias: str,
    busy: Optional[float],
    ticks: int,
    top: Any,
    load5: Optional[float] = None,
    cores: Optional[int] = None,
    *,
    storm: Any = None,
) -> str:
    """One `SATURATION` wake line naming the box, its measured load and its top processes. `top` is a
    list of `{name|comm, pid, cpu|pct|pcpu, session, repo}` dicts or preformatted strings; anything
    else renders as none. Unknown busy, load5 or cores render `?`; busy over 100 stays as measured.
    `storm` is a `proc_storm.sample` dict, rendered before `top:`; None adds nothing and any other
    value renders `storm: unmeasured`."""
    parts = []
    for p in top if isinstance(top, (list, tuple)) else ():
        if isinstance(p, dict):
            name = p.get("name") or p.get("comm") or "?"
            cpu = next((p[k] for k in ("cpu", "pct", "pcpu") if p.get(k) is not None), 0)
            pid = p.get("pid")
            text = f"{name}[{pid}]({_pct_txt(cpu)}%)" if pid is not None else f"{name}({_pct_txt(cpu)}%)"
            if p.get("session") or p.get("repo"):
                text += f" {p.get('session') or '?'}@{p.get('repo') or '?'}"
            parts.append(text)
        else:
            parts.append(str(p))
    load_n = _num(load5)
    core_n = _num(cores)
    busy_txt = "?" if _num(busy) is None else f"{_pct_txt(busy)}%"
    return (
        f"SATURATION box={alias} busy={busy_txt} load5={'?' if load_n is None else f'{load_n:.1f}'} "
        f"cores={'?' if core_n is None else f'{core_n:.0f}'} ticks={ticks} "
        f"{'' if storm is None else _storm_txt(storm) + ' '}"
        f"top: {', '.join(parts) or 'none'} -- decide what to kill"
    )


def box_busy_pct(row: Any) -> Optional[float]:
    """Busy percent of a measured box row: a `local` row's measured `cpu_pct` first, else
    load5/cores*100 for a non-Windows row carrying both, else `cpu_pct`, else None. `os` is the
    `gpu_sample.host_system` spelling."""
    if not isinstance(row, dict):
        return None
    if row.get("local") is True and _num(row.get("cpu_pct")) is not None:
        return _num(row.get("cpu_pct"))
    load5, cores = _num(row.get("load5")), _num(row.get("cores"))
    if row.get("os") != "Windows" and load5 is not None and cores is not None and cores > 0:
        return load5 / cores * 100.0
    return _num(row.get("cpu_pct"))


def _entry(raw: Any) -> tuple[int, Optional[float]]:
    if not isinstance(raw, dict):
        return 0, None
    count = raw.get("count")
    return (count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else 0), _num(
        raw.get("sampled_at")
    )


def advance_boxes(
    prev: Any,
    rows: Any,
    busy_pct: float,
    ticks: int,
    max_gap_s: float = TTL_S,
) -> tuple[dict, list]:
    """Advance every box's over-threshold streak: `(state, fired)`.

    `state` is `{box_id: {count, sampled_at}}`, JSON-safe; `fired` lists a copy of each row (plus its
    measured `busy`) whose streak just reached `ticks`. A sample counts only when fresh, measured and
    newer than the last counted one; an over-threshold sample under `MIN_SAMPLE_GAP_S` after it holds
    (a held loop does not fire on a burst); a below-threshold sample re-arms. A stale or unmeasured
    row holds, a counted sample more than `max_gap_s` after the last restarts the streak at itself, an
    absent box drops, and a malformed `prev` (including the old `{"count": n}` shape) is the initial state."""
    old = prev if isinstance(prev, dict) else {}
    state: dict = {}
    fired: list = []
    for row in rows if isinstance(rows, (list, tuple)) else ():
        box_id = row.get("box_id") if isinstance(row, dict) else None
        if not isinstance(box_id, str) or box_id in state:
            continue
        count, last = _entry(old.get(box_id))
        sampled, busy = _num(row.get("sampled_at")), box_busy_pct(row)
        counts = row.get("stale") is False and sampled is not None and busy is not None
        if counts and (last is None or sampled > last):
            if busy < busy_pct:
                count, last = 0, sampled
            elif last is None or sampled - last >= MIN_SAMPLE_GAP_S:
                base = 0 if last is not None and sampled - last > max_gap_s else count
                streak, hit = next_state({"count": base}, busy, busy_pct, ticks)
                count, last = streak["count"], sampled
                if hit:
                    fired.append({**row, "busy": busy})
        state[box_id] = {"count": count, "sampled_at": last}
    return state, fired


def is_cpu_orphan(
    row: Any,
    by_pid: dict,
    primitives: Any = None,
    now: Optional[int] = None,
    cpu_share: Optional[float] = None,
    min_core_pct: float = DEFAULT_PROC_CORE_PCT,
) -> bool:
    """True when `row` is a CPU-bound orphan: parent verified dead (`pressure.parent_dead`, the
    `is_aged_orphan` proof without its name restriction), age at least `MIN_ORPHAN_AGE_S`, and
    `cpu_share` (percent of one core) at least `min_core_pct`. Unreadable ctime reads as young;
    an absent `cpu_share` is False."""
    try:
        ctime = getattr(row, "ctime", 0)
        if not (ctime and ctime > 0) or cpu_share is None or isinstance(cpu_share, bool):
            return False
        if float(cpu_share) < float(min_core_pct):
            return False
        from coordinator_core.bash_guards._host_probe import ctime_units_per_second

        current = pressure.now_ctime() if now is None else now
        if current - ctime < MIN_ORPHAN_AGE_S * ctime_units_per_second():
            return False
        return pressure.parent_dead(row, by_pid, primitives)
    except Exception:
        return False


def thresholds(registry: Optional[dict] = None) -> dict:
    """`{busy_pct, ticks, proc_core_pct, protected}` from the merged machine registry, each with
    its coded default when the key is absent or unparsable. `registry` is injectable; None reads
    `machine_resolver.merged_flat_registry`."""
    if registry is None:
        try:
            from coordinator_core import machine_resolver

            registry = machine_resolver.merged_flat_registry()
        except Exception:
            registry = {}
    reg = registry if isinstance(registry, dict) else {}

    def _num(key: str, default: float, cast: Callable, floor: float) -> Any:
        try:
            v = cast(reg[key])
        except (KeyError, TypeError, ValueError):
            return default
        return v if v > floor else default

    raw = reg.get(KEY_PROTECTED)
    if isinstance(raw, str):
        raw = raw.split(",")
    names = [str(x).strip().lower() for x in raw if str(x).strip()] if isinstance(raw, (list, tuple)) else []
    return {
        "busy_pct": _num(KEY_BUSY_PCT, DEFAULT_BUSY_PCT, float, 0),
        "ticks": _num(KEY_TICKS, DEFAULT_TICKS, int, 0),
        "proc_core_pct": _num(KEY_PROC_CORE_PCT, DEFAULT_PROC_CORE_PCT, float, 0),
        "protected": tuple(names) if names else DEFAULT_PROTECTED,
    }


class ContainFn(Protocol):
    """Signature `cpu_contain.contain` implements (C4): `contain(rows, primitives, is_orphan,
    protected, saturated) -> list[action]`. `is_orphan(row) -> bool` and `protected` (lowercase
    names) are injected by the caller; with `saturated` False it returns `[]`. Each action is a
    dict `{pid, name, action, ok}`."""

    def __call__(
        self,
        rows: list,
        primitives: Any,
        is_orphan: Callable[[Any], bool],
        protected: Any,
        saturated: bool,
    ) -> list[dict]: ...
