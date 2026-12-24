"""Shared wrapper for the preuse dispatches: per-phase wall+cpu spans and a cooperative deadline stop.

`run_phased` binds leg attribution and a hook deadline around a dispatch chain, then attaches
`slow_phase` (top leg by wall) and `spans` (top 3) to the request row via `op_row_fields`.
A guard loop calls `check_deadline(phase)` between guards; it raises `DeadlineStop`, which
`run_phased` turns into the chain's held verdict (`hold_verdict`), else `no_advisory()`, plus
`deadline_stop=<phase>`.

Invariant: a phase already running is never interrupted and its thread is not killed, but the
reply does not wait for it: the chain runs in a daemon thread and `run_phased` answers the held
verdict, else `no_advisory()`, with `deadline_stop=in_flight` once the hook deadline's reply allowance is spent.
The abandoned chain stops at its next `check_deadline`. Stdlib-only at import; the door's deadline constant is read lazily.
"""

from __future__ import annotations

import contextvars
import functools
import threading
import time
from typing import Any, Callable, Optional

from coordinator_core import dispatch_abandon
from coordinator_core.bash_guards import leg_attribution
from coordinator_core.hooks._envelope import no_advisory
from coordinator_core.telemetry import op_row_fields

# time.monotonic() instant at which the door gives up on this hook; bound by run_phased only.
_HOOK_DEADLINE: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "preuse_hook_deadline", default=None
)


# time.monotonic() instant by which the warm server's pool wait for this task ends, bound per task by
# `bind_pool_budget`; None outside a pool worker. Process-global: a pool worker runs one task at a time.
_POOL_BUDGET_END: Optional[float] = None


def bind_pool_budget(end: Optional[float]) -> None:
    """Cap the next `run_phased` hook deadline at `end` (a `time.monotonic()` instant), so the chain
    answers a verdict before the server's own wait gives its caller an error. None unbinds."""
    global _POOL_BUDGET_END
    _POOL_BUDGET_END = end


# Seconds left on the hook deadline at which `run_phased` stops waiting for the chain thread.
_REPLY_ALLOWANCE_S = 0.1

# Set when `run_phased` has stopped waiting; the abandoned chain sees it in `past_deadline`.
_ABANDONED: contextvars.ContextVar[Optional[threading.Event]] = contextvars.ContextVar(
    "preuse_chain_abandoned", default=None
)


# Verdict slot `run_phased` binds for one chain; `hold_verdict` fills it from the chain thread.
_HELD: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar("preuse_held_verdict", default=None)


def hold_verdict(out: Any, *, latest: bool = False, unfinished: Optional[Callable[[], dict]] = None) -> None:
    """Record the chain's computed verdict (first call wins unless `latest`; a non-dict or None is not held).
    A deadline stop or an in-flight abandonment after this answers `out`, not `no_advisory()`; with
    `unfinished` it answers `unfinished()` instead, called once, for a guard that was still to answer.
    A no-op outside `run_phased`."""
    slot = _HELD.get()
    if slot is not None and isinstance(out, dict) and (latest or "verdict" not in slot):
        slot.update(verdict=out, held=True, unfinished=unfinished)


def _told_not_denied(verdict: dict) -> dict:
    """A deny reworded as a message; any other verdict unchanged."""
    hso = verdict.get("hookSpecificOutput")
    if not isinstance(hso, dict) or hso.get("permissionDecision") != "deny":
        return verdict
    said = hso.get("permissionDecisionReason", "")
    return {"systemMessage": said,
            "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": said}}


def _held_or_no_advisory(slot: dict, params: dict, no_verdict: Optional[Callable[[dict], Any]]) -> Any:
    """The slot's own verdict, else that of a nested `run_phased` still running under it. A nested
    verdict that did not come through `hold_verdict` is a submission's unanswered placeholder, and
    is told, never denied, from an outer frame."""
    node: Optional[dict] = slot
    while node is not None:
        verdict = node.get("verdict")
        if verdict is not None:
            if node.get("unfinished"):
                return node["unfinished"]()
            return verdict if node is slot or node.get("held") else _told_not_denied(verdict)
        node = node.get("inner")
    return no_verdict(params) if no_verdict else no_advisory()


class DeadlineStop(Exception):
    """A guard loop saw `past_deadline()` before starting `phase`."""

    def __init__(self, phase: str) -> None:
        super().__init__(phase)
        self.phase = phase


#: Twin of `submit_engine_ask._DOOR_HOOK_READ_DEADLINE_S`, held here so the cold Bash chain does not
#: import that module's closure for one number. Pinned equal by test_preuse_phases.py.
_DOOR_HOOK_READ_DEADLINE_S = 8.0


@functools.lru_cache(maxsize=1)
def _door_deadline_s() -> float:
    return float(_DOOR_HOOK_READ_DEADLINE_S)


def already_answered() -> bool:
    """True when the `run_phased` around this one spent its deadline and gave the answer itself."""
    gone = _ABANDONED.get()
    return gone is not None and gone.is_set()


#: Longest an answer waits for its log line. The thread writes on in a resident engine.
_LOG_WAIT_SECS = 0.05


def log_unjudged(event: dict, cause: str, refused: bool, op: str = "hooks.preuse_bash_dispatch") -> None:
    """One fail-open log line for a call answered without a verdict. Never raises, never holds the answer."""
    def write() -> None:
        try:
            from coordinator_core.warm.hook_http import record_failure

            detail = f"{cause}; {'refused' if refused else 'allowed, not evaluated'}"
            record_failure(
                "PreToolUse", "guard-unjudged", detail, event.get("session_id"), op, "no-verdict"
            )
        except Exception:  # noqa: BLE001
            pass

    if already_answered():
        return
    try:
        thread = threading.Thread(target=write, daemon=True)
        thread.start()
        thread.join(_LOG_WAIT_SECS)
    except RuntimeError:  # no thread to be had
        pass


def told_unjudged(event: dict, cause: str = "ran past the hook deadline") -> dict:
    """The answer for a file, agent, search or message call its guards gave no verdict on: allowed, told and logged.
    A shell call has `preuse_bash_dispatch.no_verdict`, which refuses what cannot be got back. Never raises."""
    from coordinator_core._hook_envelope import context_only

    tool = str(event.get("tool_name") or "tool")
    log_unjudged(event, f"the {tool} guards {cause}", False, "hooks.dispatch_event")
    message = f"coordinator: the {tool} guards did not finish; allowed, not evaluated."
    return {"systemMessage": message, **context_only("PreToolUse", message)}


def past_deadline() -> bool:
    """True when the dispatch is abandoned or the earlier of the dispatcher's deadline and the
    door's hook deadline is within `REPLY_MARGIN_SECS`; False when neither is bound."""
    if dispatch_abandon.is_abandoned():
        return True
    if already_answered():
        return True
    left = dispatch_abandon.remaining()
    hook = _HOOK_DEADLINE.get()
    if hook is not None:
        hook_left = max(0.0, hook - time.monotonic())
        left = hook_left if left is None else min(left, hook_left)
    return left is not None and left <= dispatch_abandon.REPLY_MARGIN_SECS


def check_deadline(phase: str) -> None:
    """Raise `DeadlineStop(phase)` when `past_deadline()`; call before starting a guard or phase."""
    if past_deadline():
        raise DeadlineStop(phase)


def _wait_budget_s() -> float:
    """Seconds `run_phased` may wait for the chain: the earlier of the dispatcher's and the hook's
    deadline, less the reply allowance."""
    left = dispatch_abandon.remaining()
    hook = _HOOK_DEADLINE.get()
    if hook is not None:
        hook_left = hook - time.monotonic()
        left = hook_left if left is None else min(left, hook_left)
    return max(0.0, (left if left is not None else _door_deadline_s()) - _REPLY_ALLOWANCE_S)


def run_phased(
    op_name: str, params: dict, chain: Callable[[dict], Any], no_verdict: Optional[Callable[[dict], Any]] = None
) -> Any:
    """Run `chain(params)` under leg attribution and the hook deadline; attach `slow_phase` and
    `spans` to the bound request row. If the chain raises `DeadlineStop` or is still running when the
    hook deadline's reply allowance is spent, answer the verdict it passed to `hold_verdict`, else
    `no_verdict(params)` when given, else `no_advisory()`."""
    attr_token = leg_attribution.begin()
    hook_end = time.monotonic() + _door_deadline_s()
    if _POOL_BUDGET_END is not None:
        hook_end = min(hook_end, _POOL_BUDGET_END)
    deadline_token = _HOOK_DEADLINE.set(hook_end)
    held: dict[str, Any] = {}
    outer = _HELD.get()
    if outer is not None:
        outer["inner"] = held
    held_token = _HELD.set(held)
    try:
        abandoned = threading.Event()
        box: dict[str, Any] = {}
        done = threading.Event()
        ctx = contextvars.copy_context()

        def work() -> None:
            _ABANDONED.set(abandoned)
            try:
                box["value"] = chain(params)
            except BaseException as exc:  # noqa: BLE001 - relayed to the caller thread
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=ctx.run, args=(work,), daemon=True).start()
        if not done.wait(_wait_budget_s()):
            abandoned.set()
            op_row_fields.attach(deadline_stop="in_flight")
            return _held_or_no_advisory(held, params, no_verdict)
        err = box.get("error")
        if err is not None:
            raise err
        return box["value"]
    except DeadlineStop as stop:
        op_row_fields.attach(deadline_stop=stop.phase or op_name)
        return _held_or_no_advisory(held, params, no_verdict)
    finally:
        _HELD.reset(held_token)
        if outer is not None:
            outer.pop("inner", None)
        try:
            spans = leg_attribution.summary(top=3)
            if spans:
                op_row_fields.attach(slow_phase=spans[0]["name"], spans=spans)
        finally:
            _HOOK_DEADLINE.reset(deadline_token)
            leg_attribution.end(attr_token)
