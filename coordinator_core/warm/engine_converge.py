"""coordinator_core.warm.engine_converge -- background convergence of this box's
engine clone to its upstream.

A box's engine clone only caught up when that box published or ran
copy-currency-refresh, so a peer's publish left the warm engine without the new
ops. `schedule_convergence` is called from `push_cadence.on_idle_tick` (the
existing watchdog tick); it starts a daemon thread and returns without running
git. The thread runs `run_convergence_pass`: resolve the clone as
`skew._default_engine_clone` does, call `percolate.dest_refresh.fast_forward_consumer`
(fetch, then ff-only when clean and strictly behind), and write the outcome to
`<machine-local>/engine-converge.json`. A fast-forward changes
`coordinator_core/_engine_stamp`, so the next client token mismatches and
`warm.skew` evicts the stale server. The checkout a server runs from is never moved
here: that result reads `deferred_to_roll`, and the pass starts `warm.engine_roll` as
a detached process that holds the handover and rewrites the record with its outcome.

INVARIANT: a dirty or diverged clone is recorded as refused and never touched.
The fetch is a remote round trip and is exempt from the process bar only because
it runs on this background thread.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

__all__ = [
    "CONVERGE_INTERVAL_SECS",
    "RECORD_NAME",
    "record_path",
    "run_convergence_pass",
    "schedule_convergence",
    "reset_converge_for_test",
]

#: Matches `push_cadence.PUSH_CADENCE_INTERVAL_SECS`: how stale a box may sit
#: after a peer publish.
CONVERGE_INTERVAL_SECS = 600.0

RECORD_NAME = "engine-converge.json"

_lock = threading.Lock()
_last_scheduled: Optional[float] = None
_in_flight = False


def reset_converge_for_test() -> None:
    global _last_scheduled, _in_flight
    with _lock:
        _last_scheduled = None
        _in_flight = False


def record_path() -> Path:
    from coordinator_core._settings_home import machine_local_dir

    return machine_local_dir() / RECORD_NAME


def _default_fast_forward(clone: Path, *, own_hold: bool = False):
    # trap: this tree's own copy, never the clone's: a roll run from a newer tree would load the older API it is replacing.
    lib = str(Path(__file__).resolve().parents[2] / "coordinator" / "lib")
    if lib not in sys.path:
        sys.path.insert(0, lib)
    from percolate.dest_refresh import fast_forward_consumer
    from percolate.round_derived import REGENERATED_BASENAMES

    # trap: a warm handover that times out pins the OLD `_engine_source_head` back on disk; ignoring
    # only `_engine_stamp` left that record as dirt and the clone never fast-forwarded again.
    return fast_forward_consumer(
        clone,
        ignore_dirty=tuple(sorted("coordinator_core/" + name for name in REGENERATED_BASENAMES)),
        own_hold=own_hold,
    )


def _start_roll(clone: Path) -> bool:
    from coordinator_core.ops.ceremony.detached_spawn import spawn_detached
    from coordinator_core.warm.engine_roll import SCRIPT

    return spawn_detached(str(clone), str(clone / SCRIPT), ["--clone", str(clone)])


def _roll_due(clone: Path, result) -> bool:
    """True when only the handover holder may finish this: the running engine is behind, or is level with
    the old source-head record still pinned by a swap that never completed."""
    if getattr(result, "deferred_to_roll", False):
        return True
    if _outcome(result) != "level":
        return False
    from coordinator_core.warm.engine_roll import pinned_back

    return pinned_back(clone) is not None


def _refresh_installs(clone: Path, refresh: Optional[Callable[[Path], dict]]) -> dict:
    """The installs a roll refreshes (Unimatrix copy, launcher), for a checkout this pass advanced itself."""
    try:
        if refresh is None:
            from coordinator_core.warm.engine_roll import refresh_installs as refresh
        return refresh(clone)
    except Exception as exc:  # noqa: BLE001 -- a background pass must never raise
        return {"error": f"{type(exc).__name__}: {exc}"}


def _outcome(result) -> str:
    reason = getattr(result, "reason", "") or ""
    if getattr(result, "ok", False):
        return "fast_forwarded" if getattr(result, "fast_forwarded", False) else "level"
    if reason.startswith("could not fetch origin"):
        return "fetch_failed"
    if getattr(result, "dirty", False):
        return "refused_dirty"
    if getattr(result, "ahead", 0) and getattr(result, "behind", 0):
        return "refused_diverged"
    return "refused"


def _record(path: Path, payload: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))


def _roll_hold_reason() -> Optional[str]:
    """The reason text of a set engine-roll hold (its path when unreadable), or None when no hold is set."""
    from coordinator_core.warm.engine_roll import hold_path

    held = hold_path()
    if not held.exists():
        return None
    try:
        return str(json.loads(held.read_text(encoding="utf-8")).get("reason") or "") or str(held)
    except (OSError, ValueError, AttributeError):
        return str(held)


def run_convergence_pass(
    *,
    clone: Optional[Path] = None,
    fast_forward: Optional[Callable[[Path], object]] = None,
    record_to: Optional[Path] = None,
    start_roll: Optional[Callable[[Path], bool]] = None,
    refresh: Optional[Callable[[Path], dict]] = None,
    clock: Callable[[], float] = time.time,
) -> dict:
    """One bounded question: is the engine clone behind its upstream, and if
    clean, fast-forward it. Returns the recorded payload; never raises.
    """
    payload: dict = {"checked_at": clock(), "pid": os.getpid()}
    roll_due = False
    try:
        if clone is None:
            from coordinator_core.warm.skew import _default_engine_clone

            clone = _default_engine_clone()
        clone = Path(clone)
        payload["clone"] = str(clone)
        if not (clone / ".git").exists():
            payload.update(outcome="not_a_git_clone", ok=False, reason=f"{clone} has no .git")
        elif (held := _roll_hold_reason()) is not None:
            # a set engine-roll hold stops every advance, in-process fast-forward included
            payload.update(outcome="roll_held", ok=False, reason=f"hold set: {held}")
        else:
            result = (fast_forward or _default_fast_forward)(clone)
            payload.update(
                outcome=_outcome(result),
                ok=bool(getattr(result, "ok", False)),
                reason=getattr(result, "reason", "") or "",
                branch=getattr(result, "branch", None),
                upstream=getattr(result, "upstream", None),
                ahead=int(getattr(result, "ahead", 0) or 0),
                behind=int(getattr(result, "behind", 0) or 0),
                fast_forwarded=bool(getattr(result, "fast_forwarded", False)),
                dirty=bool(getattr(result, "dirty", False)),
            )
            roll_due = _roll_due(clone, result)
            if roll_due:
                payload["outcome"] = "roll_due"
            elif payload["outcome"] == "fast_forwarded":
                payload["installs"] = _refresh_installs(clone, refresh)
    except Exception as exc:  # noqa: BLE001 -- a background pass must never raise
        payload.update(outcome="error", ok=False, reason=f"{type(exc).__name__}: {exc}")
    try:
        _record(record_to if record_to is not None else record_path(), payload)
    except Exception as exc:  # noqa: BLE001 -- an unwritable record must not kill the pass
        payload["record_error"] = f"{type(exc).__name__}: {exc}"
    if roll_due:  # after the record: the roll process overwrites it with its own outcome
        try:
            payload["roll_started"] = bool((start_roll or _start_roll)(clone))
        except Exception as exc:  # noqa: BLE001 -- a failed spawn is retried by the next pass
            payload["roll_started"], payload["reason"] = False, f"{type(exc).__name__}: {exc}"
    return payload


def _pass_thread(pass_fn: Callable[[], object]) -> None:
    global _in_flight
    try:
        pass_fn()
    except Exception:  # noqa: BLE001 -- background thread must not raise
        pass
    finally:
        with _lock:
            _in_flight = False


def schedule_convergence(
    *,
    clock: Callable[[], float] = time.monotonic,
    interval_secs: float = CONVERGE_INTERVAL_SECS,
    pass_fn: Optional[Callable[[], object]] = None,
    start: Callable[[threading.Thread], None] = lambda t: t.start(),
) -> bool:
    """Start a background pass iff one is due and none is running; True iff
    started. Returns without running git: the first call after boot is due at
    once, later ones every `interval_secs`. The default pass is a no-op under
    pytest so an idle tick in a test never fetches the real clone.
    """
    global _last_scheduled, _in_flight
    if pass_fn is None:
        if "PYTEST_CURRENT_TEST" in os.environ:
            return False
        pass_fn = run_convergence_pass
    now = clock()
    with _lock:
        if _in_flight:
            return False
        if _last_scheduled is not None and now - _last_scheduled < interval_secs:
            return False
        _last_scheduled = now
        _in_flight = True
    thread = threading.Thread(
        target=_pass_thread, args=(pass_fn,), name="engine-converge", daemon=True
    )
    try:
        start(thread)
    except Exception:  # noqa: BLE001 -- a failed spawn must not wedge the in-flight flag
        with _lock:
            _in_flight = False
        return False
    return True
