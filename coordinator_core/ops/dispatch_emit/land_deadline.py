"""One land_run-wide deadline that every read and spawn leg on the landing path checks.

A landing is many small reads with no shared budget, so a storage stall let whichever read came next
consume the whole op timeout. `scope()` binds one monotonic deadline for the op; each leg calls
`check(leg)` before it starts, and a leg past the deadline ends the landing as a named halt
(`refused="land-deadline"`, the leg in the reason). A read already blocked in the kernel cannot be
interrupted (no threads, no signals); the deadline stops the NEXT leg from starting. A blocking step
runs under `step(name, cap_secs)`, which hands its primitive a wall-clock timeout and ends the
landing as a parked not-started reply naming the step.

Invariants: `LandDeadlineExceeded` is a `BaseException`, so a `except Exception` fail-open in a leg
cannot swallow it and read an unverified check as passed. `check` is called only on legs BEFORE the
ref moves; a leg after the commit uses `expired()` and degrades to a recorded skip, so a landed
commit is never reported as anything but landed.

Charging basis: a non-reserved leg is refused on wall clock past the budget deadline or an outer
clamp. A reserved leg (integrity, commit) is charged by the scope's thread-CPU time against
`LAND_BUDGET_SECS + RESERVE_SECS`, so wall-clock wait never kills a landing whose work is in budget.
Three wall bounds still refuse a reserved leg: the server's result window, and
`WALL_HANG_CEILING_SECS` since scope entry (a true hang). The dispatcher's remaining time and the
budget's wall deadline do not: an abandoned caller's outcome is still recorded in land-legs.json.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator, Optional, TypeVar

from coordinator_core.telemetry import spawn_counter

#: Seconds one land_run may spend before its next leg halts; well under the 30s op budget.
LAND_BUDGET_SECS = 10.0

#: Wall seconds the superseded-run scan may spend: optional credit discovery, never a land budget.
SUPERSEDED_SCAN_SECS = 2.0

#: Steps whose breach the land records as owed and commits past (`reach_gate`): never a later halt's overrun.
OWED_STEPS = frozenset({"reach_claims_tree.judge_reach_claims"})

#: Legs run under `excepted()`: their time is not the land budget's, so a halt never names one as `spent_by`.
UNCHARGED_LEGS = frozenset({"land_run.superseded_scan"})

#: Seconds past `LAND_BUDGET_SECS` that only the `RESERVED_LEGS`, and every leg checked once one has
#: started in the scope, may start in, so a reviewed landing is not refused by a deadline its optional
#: legs spent. Outer clamps (dispatcher, server window) bound both deadlines and stay authoritative.
RESERVE_SECS = 3.0

#: Final name segments of the legs that draw on the reserve (`land_run.integrity`, `*.commit`).
RESERVED_LEGS = frozenset({"integrity", "_integrity", "commit"})

#: Name of the blocking step `clean_overlay_verify.reverify_on_mismatch` runs under.
REVERIFY_LEG = "clean_overlay_verify.reverify_on_mismatch"

#: Seconds of `RESERVE_SECS` held back for `REVERIFY_LEG` (0 < this < `RESERVE_SECS`). Every other reserved
#: `check`/`step` is refused once scope CPU reaches `LAND_BUDGET_SECS + RESERVE_SECS - REVERIFY_RESERVE_SECS`
#: or the hard wall deadline is within this many seconds, so an earlier integrity leg cannot spend the
#: reverify step's time on either clock. The reverify step itself takes the whole hard deadline. The
#: server window and the hang ceiling stay authoritative over the reserve: an outer clamp can still end it.
REVERIFY_RESERVE_SECS = 1.5

#: Wall seconds since scope entry after which a reserved leg is refused whatever its process time.
#: Hang bound only, never a work budget: work is charged in thread-CPU seconds against the budget.
WALL_HANG_CEILING_SECS = 25.0

REFUSED = "land-deadline"

#: Pseudo-leg naming the span from scope entry to the first `check`.
SCOPE_LEG = "land_deadline.scope_entry"

#: Monotonic clock seam; tests substitute a fake clock so nothing sleeps.
_now = time.monotonic

#: Sleep seam for `wait_in_step`; tests substitute one that advances their fake clock.
_sleep = time.sleep

T = TypeVar("T")

#: Per-thread CPU clock seam for a leg's `process_time_ms`; children's CPU is invisible to it, which
#: is why `spawns` is recorded beside it. Tests substitute a fake.
_cpu = time.thread_time


def _children_cpu_secs() -> float:
    """User+system CPU of this process's waited-for children (0.0 where `resource` is absent)."""
    try:
        import resource

        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        return usage.ru_utime + usage.ru_stime
    except (ImportError, AttributeError, OSError, ValueError):
        return 0.0


#: Trap: RUSAGE_CHILDREN is process-wide, so a peer thread's reaped child lands in whichever leg is open;
#: a leg's `child_cpu_ms` is an upper bound. Tests substitute a fake.
_child_cpu = _children_cpu_secs

_DEADLINE: ContextVar[Optional[float]] = ContextVar("land_run_deadline", default=None)

#: Seconds the request waited for a pool worker before the handler ran; declared by `set_queue_wait`.
_QUEUE_WAIT: ContextVar[float] = ContextVar("land_run_queue_wait", default=0.0)

#: Deadline for the reserved legs (>= `_DEADLINE`); None when unbound.
_HARD: ContextVar[Optional[float]] = ContextVar("land_run_hard_deadline", default=None)

#: Per-scope ledger of started legs as `(leg, wall_start, cpu_start, spawns_at_start, bytes_at_start)`; None outside
#: a scope.
_LEGS: ContextVar[Optional[list]] = ContextVar("land_run_legs", default=None)

#: True once a reserved leg has been recorded in the innermost scope; keeps `check` O(1) per leg.
#: Trap: a ContextVar set inside a `copy_context().run` worker never reaches the parent, unlike the
#: shared `_LEGS` list; a reserved leg must be checked in the scope's own context.
_RESERVED_OPEN: ContextVar[bool] = ContextVar("land_run_reserved_open", default=False)

#: The server's result window (seconds from submit) the request ran under; None when unbound.
_SERVER_WINDOW: ContextVar[Optional[float]] = ContextVar("land_run_server_window", default=None)


#: Which bound set a deadline: the leg budget itself, the dispatcher's remaining time, or the
#: server's result window.
BOUND_BUDGET = "budget"
BOUND_DISPATCHER = "dispatcher"
BOUND_SERVER_WINDOW = "server-window"
BOUND_WALL_CEILING = "wall-ceiling"

#: Wall deadline of the server-window clamp (earliest across nested scopes); None when unbound.
#: Authoritative for reserved legs, unlike the dispatcher clamp.
_SERVER_CLAMP: ContextVar[Optional[float]] = ContextVar("land_run_server_clamp", default=None)

#: Wall deadline at which a reserved leg is refused as a hang; `excepted()` moves it later.
_HANG_AT: ContextVar[Optional[float]] = ContextVar("land_run_hang_at", default=None)

#: `(deadline_by, hard_by)` of the innermost scope; None when unbound.
_BOUND_BY: ContextVar[Optional[tuple]] = ContextVar("land_run_bound_by", default=None)

#: Earliest outer clamp (dispatcher, server window) of the innermost scope: no `excepted` extension
#: moves a deadline past it. None when no clamp is bound.
_CEILING: ContextVar[Optional[float]] = ContextVar("land_run_ceiling", default=None)


def set_queue_wait(secs: float, window_secs: Optional[float] = None) -> None:
    """Declare the seconds this request waited for a pool worker, for `halt_reply` to report, and
    the result window, measured from submit, the reply must land inside. The window is handed in
    because the ops layer must not import the server; with no wait or no window no server-window
    clamp applies."""
    _QUEUE_WAIT.set(max(0.0, float(secs)))
    _SERVER_WINDOW.set(None if window_secs is None else float(window_secs))


def _spend_key(entry: dict) -> tuple:
    """Order legs by own process plus child CPU (ms), then wall seconds."""
    return ((entry.get("process_time_ms") or 0.0) + (entry.get("child_cpu_ms") or 0.0), entry["elapsed_secs"])


class LandDeadlineExceeded(BaseException):
    """The land_run deadline passed before leg `leg` started; `step` is True when a blocking step
    named `leg` ran out of its own deadline (see `step`)."""

    def __init__(
        self,
        leg: str,
        legs: Optional[list] = None,
        bound_by: str = BOUND_BUDGET,
        step: bool = False,
        left_secs: Optional[float] = None,
    ) -> None:
        super().__init__(leg)
        self.leg = leg
        self.legs = legs or []
        self.bound_by = bound_by
        self.step = step
        #: Seconds of op budget the step had when it was entered (0.0 when refused on entry);
        #: None when unknown or no budget was bound.
        self.left_secs = left_secs
        self.receipt = leg_receipt() if _LEGS.get() else None
        #: The budget of the scope this was raised in (None outside a scope or when unbounded).
        self.budget_secs = _SCOPE_BUDGET.get()

    @property
    def spent_by(self) -> str:
        """The started leg with the largest own process plus child CPU, the one that spent the budget;
        wall `elapsed_secs` only breaks a tie (it measures peer load). An `OWED_STEPS` leg is a spender only when
        it is the halt's own leg: its breach is recorded owed and the land commits past it. Empty with no legs."""
        spenders = [
            e for e in self.legs
            if e.get("elapsed_secs") is not None and e["leg"] not in UNCHARGED_LEGS
            and (e["leg"] not in OWED_STEPS or e["leg"] == self.leg)
        ]
        return max(spenders, key=_spend_key)["leg"] if spenders else ""


@contextmanager
def scope(budget_secs: Optional[float] = None) -> Iterator[None]:
    """Bind the op's deadlines: legs start until `budget_secs`, the reserved legs until `RESERVE_SECS`
    later; an enclosing, earlier deadline (or the dispatcher's own, less its
    reply margin) wins. `budget_secs` of None uses `LAND_BUDGET_SECS`; a `LAND_BUDGET_SECS` of None
    disables the bound."""
    budget = LAND_BUDGET_SECS if budget_secs is None else budget_secs
    deadline = None if budget is None else _now() + budget
    hard = None if deadline is None else deadline + RESERVE_SECS
    from coordinator_core import dispatch_abandon

    clamps = []
    left = dispatch_abandon.remaining()
    if left is not None:
        clamps.append((_now() + max(0.0, left - dispatch_abandon.REPLY_MARGIN_SECS), BOUND_DISPATCHER))
    window = _SERVER_WINDOW.get()
    wait = _QUEUE_WAIT.get()
    if window is not None and wait > 0.0:
        clamps.append(
            (_now() + max(0.0, window - wait - dispatch_abandon.REPLY_MARGIN_SECS), BOUND_SERVER_WINDOW)
        )
    deadline_by = hard_by = BOUND_BUDGET
    for clamp, source in clamps:
        if deadline is None or clamp < deadline:
            deadline, deadline_by = clamp, source
        if hard is None or clamp < hard:
            hard, hard_by = clamp, source
    current = _DEADLINE.get()
    if current is not None and (deadline is None or current < deadline):
        deadline = current
        deadline_by = (_BOUND_BY.get() or (deadline_by, hard_by))[0]
    current_hard = _HARD.get()
    if current_hard is not None and (hard is None or current_hard < hard):
        hard = current_hard
        hard_by = (_BOUND_BY.get() or (deadline_by, hard_by))[1]
    ceiling = min([clamp for clamp, _ in clamps] + [c for c in (_CEILING.get(),) if c is not None], default=None)
    server_clamps = [c for c, source in clamps if source == BOUND_SERVER_WINDOW] + [
        c for c in (_SERVER_CLAMP.get(),) if c is not None
    ]
    server_clamp = min(server_clamps, default=None)
    hang_at = None if deadline is None else _now() + WALL_HANG_CEILING_SECS
    outer_hang = _HANG_AT.get()
    if outer_hang is not None and (hang_at is None or outer_hang < hang_at):
        hang_at = outer_hang
    server_token = _SERVER_CLAMP.set(server_clamp)
    hang_token = _HANG_AT.set(hang_at)
    token = _DEADLINE.set(deadline)
    hard_token = _HARD.set(hard)
    bound_token = _BOUND_BY.set((deadline_by, hard_by))
    ceiling_token = _CEILING.set(ceiling)
    # Seeded with the scope's own entry: without it, time before the first `check` (imports, token
    # redemption) is in no leg, and a first-leg halt reports `legs: []` (75f803).
    spawn_token = spawn_counter.bind_scope()
    bytes_token = _bind_byte_counter()
    legs_token = _LEGS.set([_ledger_entry(SCOPE_LEG, _now())])
    open_token = _RESERVED_OPEN.set(False)
    entered_token = _REVERIFY_ENTERED.set([False])
    caps_token = _STEP_CAPS.set({})
    held_token = _HELD_BACK.set([0.0])
    budget_token = _SCOPE_BUDGET.set(budget)
    try:
        yield
    finally:
        _SCOPE_BUDGET.reset(budget_token)
        _HELD_BACK.reset(held_token)
        _STEP_CAPS.reset(caps_token)
        _REVERIFY_ENTERED.reset(entered_token)
        _RESERVED_OPEN.reset(open_token)
        _LEGS.reset(legs_token)
        _reset_byte_counter(bytes_token)
        spawn_counter.reset_scope(spawn_token)
        _CEILING.reset(ceiling_token)
        _BOUND_BY.reset(bound_token)
        _HARD.reset(hard_token)
        _DEADLINE.reset(token)
        _HANG_AT.reset(hang_token)
        _SERVER_CLAMP.reset(server_token)


@contextmanager
def excepted() -> Iterator[Optional[float]]:
    """Time spent in this block does not count against the leg budget: both deadlines move later
    by its elapsed, never past the scope's outer clamp less `REVERIFY_RESERVE_SECS` (held for the
    reverify step until it has been entered). Yields the wall seconds the block may spend before it
    reaches that line (None when no outer clamp bounds it), for a blocking primitive to take as its timeout.
    For the landing retest, a bulk test the brightline excepts (DR-344 scope); counted, a 9-13s retest
    left no budget for the legs after it."""
    start = _now()
    ceiling_at_entry = _CEILING.get()
    entered_at_start = _REVERIFY_ENTERED.get()
    keep_at_start = 0.0 if entered_at_start and entered_at_start[0] else REVERIFY_RESERVE_SECS
    try:
        yield None if ceiling_at_entry is None else max(0.0, ceiling_at_entry - keep_at_start - start)
    finally:
        spent = _now() - start
        ceiling = _CEILING.get()
        entered = _REVERIFY_ENTERED.get()
        keep = 0.0 if entered and entered[0] else REVERIFY_RESERVE_SECS
        held = _HELD_BACK.get()
        for var in (_DEADLINE, _HARD):
            current = var.get()
            if current is not None:
                moved = current + spent
                if ceiling is None:
                    var.set(moved)
                    continue
                clipped = min(moved, max(current, ceiling - keep))
                var.set(clipped)
                if var is _HARD and held is not None:
                    held[0] = max(held[0], min(moved, max(current, ceiling)) - clipped)
        hang_at = _HANG_AT.get()
        if hang_at is not None:
            _HANG_AT.set(hang_at + spent)


def expired() -> bool:
    """True once the bound budget deadline has passed; False when none is bound."""
    deadline = _DEADLINE.get()
    return deadline is not None and _now() >= deadline


def check(leg: str) -> None:
    """Raise `LandDeadlineExceeded(leg)` when the deadline has passed, carrying the started legs'
    elapsed; otherwise record the leg's start. A no-op when no deadline is bound."""
    now = _now()
    reserved = _is_reserved(leg) or _reserved_leg_open()
    if reserved:
        bound = _reserved_refusal(now, _carve_for(leg))
    else:
        by = _BOUND_BY.get() or (BOUND_BUDGET, BOUND_BUDGET)
        bound = by[0] if expired() else None
    if bound is not None:
        raise LandDeadlineExceeded(leg, _legs_elapsed(now), bound)
    _record(leg, now)


#: `bound_by` of a step that ran out of its own cap before the op budget did.
BOUND_STEP = "step"

#: `(name, wall_deadline, bound_by, left_secs_at_entry)` of the innermost `step`; None outside one.
_STEP: ContextVar[Optional[tuple]] = ContextVar("land_run_step", default=None)


@contextmanager
def step(name: str, cap_secs: Optional[float] = None) -> Iterator[Optional[float]]:
    """A blocking step with its own wall-clock deadline: yields its seconds (the smaller of
    `cap_secs` and what the op budget has left; None when neither bounds it) for the blocking
    primitive to consume as its timeout, and records `name` in the leg ledger. The deadline is
    monotonic wall time, so the reserved-leg CPU charging never governs it. A blocked primitive
    cannot be interrupted: it polls `step_remaining` / `step_check` or takes the yielded seconds as
    its own timeout, and a breach raises `LandDeadlineExceeded(name, step=True)`. Entered with no
    time left it raises at once. Nested steps are bounded by the enclosing one."""
    now = _now()
    reserved = _is_reserved(name) or _reserved_leg_open()
    limit = (_HARD if reserved else _DEADLINE).get()
    by = _BOUND_BY.get() or (BOUND_BUDGET, BOUND_BUDGET)
    bound = by[1] if reserved else by[0]
    carve = _carve_for(name) if reserved else 0.0
    if carve and limit is not None and limit != float("inf") and bound == BOUND_BUDGET:
        limit -= carve
    held = _HELD_BACK.get()
    if reserved and held and held[0] > 0.0 and limit is not None and (name == REVERIFY_LEG or _IN_REVERIFY.get()):
        limit += held[0]
    candidates = []
    if limit is not None and limit != float("inf"):
        candidates.append((limit, bound))
    if cap_secs is not None:
        candidates.append((now + max(0.0, cap_secs), BOUND_STEP))
    outer = _STEP.get()
    if outer is not None:
        candidates.append((outer[1], outer[2]))
    deadline, bound_by = min(candidates, default=(None, BOUND_STEP), key=lambda c: c[0])
    left = None if limit is None or limit == float("inf") else max(0.0, limit - now)
    if deadline is not None and deadline <= now:
        raise LandDeadlineExceeded(name, _legs_elapsed(now), bound_by, step=True, left_secs=left)
    _record(name, now)
    caps = _STEP_CAPS.get()
    if caps is not None:
        caps[name] = None if deadline is None else deadline - now
    token = _STEP.set(None if deadline is None else (name, deadline, bound_by, left))
    if name == REVERIFY_LEG:
        entered = _REVERIFY_ENTERED.get()
        if entered is not None:
            entered[0] = True
    reverify_token = _IN_REVERIFY.set(_IN_REVERIFY.get() or name == REVERIFY_LEG)
    try:
        yield None if deadline is None else deadline - now
    finally:
        _IN_REVERIFY.reset(reverify_token)
        _STEP.reset(token)


def step_remaining() -> Optional[float]:
    """Seconds left in the innermost `step` (never negative); None outside a step or when it is unbounded."""
    held = _STEP.get()
    return None if held is None else max(0.0, held[1] - _now())


def wait_in_step(probe: Callable[[], Optional[T]], interval_secs: float = 0.1) -> Optional[T]:
    """Poll `probe` until it returns a non-None value, sleeping `min(interval_secs, step_remaining())`
    between calls; None once the innermost step has no time left. Outside a step (or an unbounded one)
    `probe` runs once and its result is returned."""
    remaining = step_remaining()
    if remaining is None:
        return probe()
    while True:
        result = probe()
        if result is not None:
            return result
        remaining = step_remaining()
        if remaining is None or remaining <= 0.0:
            return None
        _sleep(min(interval_secs, remaining))


def step_check() -> None:
    """Raise `LandDeadlineExceeded(step name, step=True)` once the innermost step's deadline has
    passed; a no-op outside a step. Called between a blocking primitive's bounded waits."""
    held = _STEP.get()
    if held is not None:
        now = _now()
        if now >= held[1]:
            raise LandDeadlineExceeded(held[0], _legs_elapsed(now), held[2], step=True, left_secs=held[3])


def parked_fields(exc: LandDeadlineExceeded) -> dict:
    """The reply fields of a step breach before any ref moved: a determinate not-started answer
    naming the step, never an indeterminate timeout, the op budget left when the step began, the
    bound that ended it and the leg that spent the time. The run token stays live; a re-send proceeds."""
    fields = {
        "status": "not-started",
        "parked": True,
        "step": exc.leg,
        "bound_by": exc.bound_by,
        "left_secs": exc.left_secs,
        "spent_by": exc.spent_by,
        "legs": [{"leg": e["leg"], "elapsed_secs": e["elapsed_secs"]} for e in exc.legs],
    }
    spent = f"; budget left at entry {exc.left_secs:.2f}s" if exc.left_secs is not None else ""
    spent += f", bound by {exc.bound_by}"
    spent += f", spent by {exc.spent_by}" if exc.spent_by else ""
    receipt = receipt_fields(exc)
    fields.update(receipt)
    defect = budget_defect(exc)
    if defect is not None:
        fields["budget_defect"] = defect
    if exc.leg == REVERIFY_LEG and exc.bound_by == BOUND_STEP:
        # Example-Game-Repo 367ea1/3de2c9: the step's own wait on the detached overlay ended it, yet the reply named a
        # sub-second earlier leg as the spender, and owners read a starved budget into a normal park.
        fields["waiting_on"] = "overlay"
        fields["error"] = (
            "land-deadline: the clean overlay re-verify had no verdict inside its wait (the overlay runs "
            "detached and takes minutes); parked, not started: nothing committed. Re-send the landing once the "
            "run's overlay verdict is written; a re-send before then parks again."
        )
        return fields
    fields["error"] = (
        f"{_defect_prefix(defect)}"
        f"land-deadline: step {exc.leg} did not finish inside its deadline{spent}"
        f"{_overrun_phrase(receipt['overrun'])}; parked, not started: "
        "nothing committed, nothing verified past that step. Re-send the landing."
    )
    return fields


#: The innermost scope's budget seconds; None outside a scope or when unbounded.
_SCOPE_BUDGET: ContextVar[Optional[float]] = ContextVar("land_run_scope_budget", default=None)

#: Per-scope `{step name: seconds the step was given on entry}`; None outside a scope.
_STEP_CAPS: ContextVar[Optional[dict]] = ContextVar("land_run_step_caps", default=None)

#: One-slot cell per scope: seconds of the reserved tail an `excepted()` block left unspent for the
#: reverify step because the outer clamp would have been reached; the reverify step adds it back.
_HELD_BACK: ContextVar[Optional[list]] = ContextVar("land_run_held_back", default=None)


def set_cap(name: str, cap_secs: Optional[float]) -> None:
    """Record `cap_secs` as the bound the already-started leg `name` ran under, so the receipt measures
    its overrun; a no-op outside a scope or for a None cap."""
    caps = _STEP_CAPS.get()
    if caps is not None and cap_secs is not None:
        caps[name] = cap_secs


def leg_receipt(now: Optional[float] = None) -> list:
    """The current scope's timed leg receipt: one row per started leg with `leg`, `start_secs` and
    `end_secs` (offsets from scope entry), wall `elapsed_secs`, `process_time_ms`, `spawns`, the
    step's `cap_secs` (None for a plain leg) and `over_by_secs` (elapsed past the cap, else 0.0)."""
    now = _now() if now is None else now
    ledger = _LEGS.get() or []
    caps = _STEP_CAPS.get() or {}
    rows = []
    for entry, cost in zip(ledger, _legs_elapsed(now)):
        cap = caps.get(entry[0])
        start = entry[1] - ledger[0][1]
        rows.append(
            {
                "leg": entry[0],
                "start_secs": round(start, 3),
                "end_secs": round(start + cost["elapsed_secs"], 3),
                "elapsed_secs": cost["elapsed_secs"],
                "process_time_ms": cost["process_time_ms"],
                "child_cpu_ms": cost["child_cpu_ms"],
                "spawns": cost["spawns"],
                "cap_secs": None if cap is None else round(cap, 3),
                "over_by_secs": 0.0 if cap is None else round(max(0.0, cost["elapsed_secs"] - cap), 3),
            }
        )
    return rows


def _overrun(rows: list, exc: LandDeadlineExceeded) -> dict:
    """Report a breached step cap or the costliest leg. Scope entry also reports CPU and spawns."""
    over = [
        r for r in rows
        if r["over_by_secs"] > 0.0 and r["leg"] not in UNCHARGED_LEGS and (r["leg"] not in OWED_STEPS or r["leg"] == exc.leg)
    ]
    if over:
        top = max(over, key=lambda r: r["over_by_secs"])
        return {"step": top["leg"], "cap_secs": top["cap_secs"], "measured_secs": top["elapsed_secs"],
                "delta_secs": top["over_by_secs"]}
    spent = exc.spent_by
    named = [r for r in rows if r["leg"] == spent]  # a leg name recurs: report the costliest span, not the first
    row = max(named, key=_spend_key) if named else None
    if spent == SCOPE_LEG and row is not None:
        return {"step": spent, "cap_secs": None, "measured_secs": _spend_key(row)[0] / 1000.0,
                "delta_secs": None, "elapsed_secs": row["elapsed_secs"], "spawns": row.get("spawns") or 0}
    return {"step": spent, "cap_secs": None, "measured_secs": None if row is None else row["elapsed_secs"],
            "delta_secs": None}


#: Name prefixes of the land's own gates: `land_run.script_read`, `land_run.integrity` and every
#: `land_run._integrity.*` leg (prefix match, so a sub-leg under one of them is a gate too).
GATE_LEGS = ("land_run.script_read", "land_run.integrity", "land_run._integrity")


def is_gate_leg(leg: str) -> bool:
    """True when `leg` is one of the land's own gates (`GATE_LEGS`, matched as a name or a dotted prefix)."""
    return any(leg == gate or leg.startswith(gate + ".") for gate in GATE_LEGS)


def budget_defect(exc: LandDeadlineExceeded) -> Optional[dict]:
    """`{gate, measured_secs, budget_secs, caller_left_secs}` when a land gate spent this halt's budget,
    else None. The gate is the halt's overrun step (the capped step furthest past its cap, else `spent_by`);
    `caller_left_secs` is the dispatcher's remaining window now (None when unbound). A park of the
    `REVERIFY_LEG` step on its own cap is a designed park, never a gate spend: None."""
    if exc.step and exc.leg == REVERIFY_LEG and exc.bound_by == BOUND_STEP:
        return None
    rows = exc.receipt if exc.receipt is not None else _receipt_from_legs(exc.legs)
    overrun = _overrun(rows, exc)
    gate = overrun.get("step") or ""
    if not is_gate_leg(gate):
        return None
    from coordinator_core import dispatch_abandon

    left = dispatch_abandon.remaining()
    return {
        "gate": gate,
        "measured_secs": overrun["measured_secs"],
        "budget_secs": LAND_BUDGET_SECS if exc.budget_secs is None else exc.budget_secs,
        "caller_left_secs": None if left is None else round(left, 3),
    }


def _defect_prefix(defect: Optional[dict]) -> str:
    """The `land-budget-defect:` lead of a halt error naming the consuming gate; empty without a defect."""
    if defect is None:
        return ""
    measured, left = defect["measured_secs"], defect["caller_left_secs"]
    spent = "an unmeasured time" if measured is None else "%.2fs" % measured
    window = "unbounded" if left is None else "%.2fs" % left
    return (
        f"land-budget-defect: gate {defect['gate']} consumed {spent} of the {defect['budget_secs']:g}s land budget "
        f"(caller window left {window}); "
    )


def receipt_fields(exc: LandDeadlineExceeded) -> dict:
    """`leg_receipt` (see `leg_receipt`, costed from the halt's own ledger snapshot) and `overrun` for a halt reply."""
    rows = exc.receipt if exc.receipt is not None else _receipt_from_legs(exc.legs)
    return {"leg_receipt": rows, "overrun": _overrun(rows, exc)}


def _receipt_from_legs(legs: list) -> list:
    """Receipt rows from a halt's carried legs when the scope has already unwound (no timestamps)."""
    return [
        {"leg": e["leg"], "start_secs": None, "end_secs": None, "elapsed_secs": e["elapsed_secs"],
         "process_time_ms": e.get("process_time_ms"), "child_cpu_ms": e.get("child_cpu_ms"),
         "spawns": e.get("spawns"),
         "cap_secs": None, "over_by_secs": 0.0}
        for e in legs
    ]


def _overrun_phrase(overrun: dict) -> str:
    if not overrun.get("step"):
        return ""
    if overrun["delta_secs"] is not None:
        return (f"; step {overrun['step']} ran {overrun['measured_secs']:.2f}s against its "
                f"{overrun['cap_secs']:.2f}s bound, over by {overrun['delta_secs']:.2f}s")
    measured = overrun["measured_secs"]
    if overrun["step"] == SCOPE_LEG and measured is not None:
        return (f"; {SCOPE_LEG} recorded {measured * 1000.0:.1f}ms CPU, "
                f"{overrun['spawns']} spawns, {overrun['elapsed_secs']:.2f}s elapsed")
    return f"; the budget was spent by {overrun['step']}" + ("" if measured is None else f" ({measured:.2f}s)")


#: True inside the `REVERIFY_LEG` step (and steps nested in it): its legs draw on the whole reserve.
_IN_REVERIFY: ContextVar[bool] = ContextVar("land_run_in_reverify", default=False)


#: One-slot cell per scope, set once the `REVERIFY_LEG` step has been entered: the carve is released then.
_REVERIFY_ENTERED: ContextVar[Optional[list]] = ContextVar("land_run_reverify_entered", default=None)


def _carve_for(leg: str) -> float:
    """Seconds of the reserve held back from `leg`: none for the reverify step, legs inside it, or any
    leg once the scope has entered the reverify step (a later commit keeps its pre-carve bound)."""
    if leg == REVERIFY_LEG or _IN_REVERIFY.get():
        return 0.0
    entered = _REVERIFY_ENTERED.get()
    return 0.0 if entered and entered[0] else REVERIFY_RESERVE_SECS


def _reserved_refusal(now: float, carve: float = 0.0) -> Optional[str]:
    """The bound that refuses a reserved leg, or None. Charged by scope thread-CPU against
    budget plus reserve less `carve`; wall time refuses only past the server window or the hang
    ceiling, or, for a carved leg whose hard deadline is the budget's own, inside the last `carve` seconds."""
    hard = _HARD.get()
    if hard is None:
        return None
    server = _SERVER_CLAMP.get()
    if server is not None and now >= server:
        return BOUND_SERVER_WINDOW
    hang_at = _HANG_AT.get()
    if hang_at is not None and now >= hang_at:
        return BOUND_WALL_CEILING
    by = _BOUND_BY.get() or (BOUND_BUDGET, BOUND_BUDGET)
    if carve and by[1] == BOUND_BUDGET and 0.0 <= hard - now < carve:
        return BOUND_BUDGET
    ledger = _LEGS.get()
    if ledger and LAND_BUDGET_SECS is not None and _cpu() - ledger[0][2] >= LAND_BUDGET_SECS + RESERVE_SECS - carve:
        return BOUND_BUDGET
    return None


def _record(leg: str, now: float) -> None:
    """Append `leg` to the scope ledger and latch the reserved-open flag (O(1) per leg)."""
    ledger = _LEGS.get()
    if ledger is not None:
        ledger.append(_ledger_entry(leg, now))
        if _is_reserved(leg):
            _RESERVED_OPEN.set(True)


def mark(leg: str) -> None:
    """Record `leg` as started without ever refusing: names a span of the ledger so a halt's
    `leg_costs` attributes the time before the next `check` to it. A no-op outside a scope."""
    _record(leg, _now())


def _bind_byte_counter():
    from coordinator_core.git import commit

    return commit.bind_byte_counter()


def _reset_byte_counter(token) -> None:
    from coordinator_core.git import commit

    commit.reset_byte_counter(token)


def _bytes_read() -> int:
    from coordinator_core.git import commit

    return commit.bytes_read_total()


def _ledger_entry(leg: str, now: float) -> tuple:
    return (leg, now, _cpu(), spawn_counter.scope_spawns(), _bytes_read(), _child_cpu())


def _is_reserved(leg: str) -> bool:
    """True for the integrity and commit legs and the sub-legs under them, which may spend the
    reserved tail of the budget."""
    return any(seg in RESERVED_LEGS for seg in leg.split("."))


def _reserved_leg_open() -> bool:
    """True once a reserved leg has started in this scope: the integrity leg stays open until the
    commit, so every leg checked after it draws on the reserve."""
    return bool(_RESERVED_OPEN.get())


def _legs_elapsed(now: float) -> list:
    """Each started leg's cost: its start to the next leg's start, the last to `now`. Entries carry
    `leg`, wall `elapsed_secs`, thread-CPU `process_time_ms`, `spawns` made in the scope and
    worktree `bytes_read` by `checkin_blob_sha`."""
    ledger = _LEGS.get() or []
    ends = [entry[1:] for entry in ledger[1:]] + [
        (now, _cpu(), spawn_counter.scope_spawns(), _bytes_read(), _child_cpu())
    ]
    return [
        {
            "leg": name,
            "elapsed_secs": max(0.0, end_wall - wall),
            "process_time_ms": round(max(0.0, end_cpu - cpu) * 1000.0, 1),
            "child_cpu_ms": round(max(0.0, end_child - child) * 1000.0, 1),
            "spawns": max(0, end_spawns - spawns),
            "bytes_read": max(0, end_bytes - nbytes),
        }
        for (name, wall, cpu, spawns, nbytes, child), (end_wall, end_cpu, end_spawns, end_bytes, end_child)
        in zip(ledger, ends)
    ]


def leg_costs() -> list:
    """The current scope's started legs as `[{leg, elapsed_secs, process_time_ms, spawns, bytes_read}]`, the
    last leg costed up to now; empty outside a scope."""
    return _legs_elapsed(_now())


def hand_land_remedy(run_id: str, paths: list) -> dict:
    """The single call that lands `run_id`'s `paths` by hand: `{op, params: {run_id, paths, message}}`."""
    from coordinator_core.ops.ceremony.hand_land import OP_NAME as HAND_LAND_OP

    return {
        "op": HAND_LAND_OP,
        "params": {"run_id": run_id, "paths": list(paths),
                   "message": f"land {run_id} by hand after repeated land-budget-defect"},
    }


def _repeat_defect_remedy(defect: Optional[dict], root: object, run_id: object, paths: object) -> Optional[dict]:
    """The `hand_land_remedy` when this halt is a budget defect and the run's newest recorded attempt was
    one too (the current halt is not recorded yet); None otherwise, or without a root, run id or paths."""
    if defect is None or root is None or not isinstance(run_id, str) or not run_id:
        return None
    named = [p for p in (paths or ()) if isinstance(p, str) and p]
    if not named:
        return None
    from pathlib import Path

    from coordinator_core.ops.dispatch_emit import land_leg_record

    if land_leg_record.prior_budget_defect_halts(Path(root), run_id) < 1:
        return None
    return hand_land_remedy(run_id, named)


def halt_reply(
    exc: LandDeadlineExceeded, root: object = None, run_id: object = None, paths: object = None,
) -> dict:
    """The named halt a deadline-ended landing answers: nothing committed, safe to re-fire. A halt a land
    gate (`GATE_LEGS`) spent the budget of answers `budget_defect` and an error starting
    `land-budget-defect:`; `refused` stays `REFUSED`. With `root`, `run_id` and non-empty `paths`, a
    defect halt that follows a recorded defect halt of the same run names `ceremony.hand_land` in its
    error and in `remedy` instead of "Re-fire the landing."."""
    receipt = receipt_fields(exc)
    defect = budget_defect(exc)
    remedy = _repeat_defect_remedy(defect, root, run_id, paths)
    tail = (
        f"Re-firing cannot fix this; land by hand: {remedy['op']} {{run_id, paths, message}}"
        if remedy is not None else "Re-fire the landing."
    )
    return {
        "committed": False,
        "sha": None,
        "error": (
            f"{_defect_prefix(defect)}"
            f"land-deadline: leg {exc.leg} did not start inside the land_run budget"
            f"{_overrun_phrase(receipt['overrun'])}; "
            f"nothing committed, nothing verified past that leg. {tail}"
        ),
        **({} if defect is None else {"budget_defect": defect}),
        **({} if remedy is None else {"remedy": remedy}),
        **receipt,
        "refused": REFUSED,
        "leg": exc.leg,
        "queue_wait_secs": _QUEUE_WAIT.get(),
        "bound_by": exc.bound_by,
        "legs": [{"leg": e["leg"], "elapsed_secs": e["elapsed_secs"]} for e in exc.legs],
        "leg_costs": list(exc.legs),
    }
