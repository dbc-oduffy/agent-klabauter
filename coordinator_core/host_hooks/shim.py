"""Per-host hook shim: `python -m coordinator_core.host_hooks.shim --host codex|agy|grok|muse|mistral`.

Reads one hook payload on stdin, adapts it, asks the warm engine under a hard budget, and prints
the host-shaped answer. No engine verdict (down, slow, error) falls to the engine-free backstop,
then the in-process guards: the deny-class `cold_chain` for shell commands and `apply_patch` (deny only),
the Claude write chain for other mapped file writes (deny or advisory); a verdict from either is the
answer, otherwise the host's neutral fallback plus one degrade row. Any exception prints the neutral
fallback and exits 0. Cold-start imports: stdlib and host_hooks only;
warm.client and warm.telemetry load lazily.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from typing import Any, Dict, Mapping, Optional

from coordinator_core.host_hooks import step_trace
from coordinator_core.host_hooks.contract import (
    NATIVE_SPAWN_TOOLS,
    HOST_AGY,
    HOST_CODEX,
    HOST_GROK,
    HOST_MISTRAL,
    HOST_MUSE,
    HOSTS,
    HostEvent,
    neutral_fallback,
)

#: Hard wall for the engine dial; a verdict past it may still land before `LATE_VERDICT_WALL_SECS`.
DIAL_BUDGET_SECS = 0.15

#: Wall from dial start for a verdict that outruns `DIAL_BUDGET_SECS`; the dial reads this long.
LATE_VERDICT_WALL_SECS = 0.30

ENGINE_METHOD = "warm_guard.evaluate"

_SESSION_ENV = "COORDINATOR_SESSION_ID"


def _adapter(host: str) -> Any:
    if host == HOST_CODEX:
        from coordinator_core.host_hooks.codex_adapter import CodexAdapter

        return CodexAdapter()
    if host == HOST_GROK:
        from coordinator_core.host_hooks.grok_adapter import GrokAdapter

        return GrokAdapter()
    if host == HOST_AGY:
        from coordinator_core.host_hooks.agy_adapter import AgyAdapter

        return AgyAdapter()
    if host == HOST_MUSE:
        from coordinator_core.host_hooks.muse_adapter import MuseAdapter

        return MuseAdapter()
    if host == HOST_MISTRAL:
        from coordinator_core.host_hooks.mistral_adapter import MistralAdapter

        return MistralAdapter()
    raise ValueError("unknown host: %r" % (host,))


def _ensure_launch_anchor(event: HostEvent) -> None:
    """Record the session's launch cwd when no SessionStart hook did; never raises. One stat, the writer loads only on a miss."""
    try:
        if event.event != "PreToolUse" or not event.session_id or not event.cwd:
            return
        from coordinator_core._data_root import engine_data_root

        record = engine_data_root(os.environ) / "write-bump-anchor" / event.session_id / "write_bump_launch_cwd"
        if record.is_file():
            return
        from coordinator_core.bash_guards._write_bump_session_start import write_session_start_record

        write_session_start_record(event.session_id, launch_cwd=event.cwd)
    except Exception:  # noqa: BLE001 -- the anchor is advisory plumbing
        return


#: invariant: caller-owned identity only; the warm engine must never answer from its own os.environ.
_CALLER_ENV_KEYS = ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "COORDINATOR_PARENT_SESSION_ID", "MUSE_SESSION_ID")


def _with_caller_env(engine_event: Mapping[str, Any]) -> Dict[str, Any]:
    """`engine_event` with `env` carrying the caller-owned identity keys set in this process (an event's own env wins)."""
    event = dict(engine_event)
    held = event.get("env")
    env = dict(held) if isinstance(held, Mapping) else {}
    for key in _CALLER_ENV_KEYS:
        value = os.environ.get(key)
        if value and key not in env:
            env[key] = value
    event["env"] = env
    return event


# Trap: per thread, never a module global: a timed-out worker keeps running into the next call.
_worker_memo = threading.local()


def _is_worker_event(engine_event: Mapping[str, Any]) -> bool:
    """True for a subagent or inside-engine worker call: the nag, the write nudge and the cold deny never reach one.

    Answered once per `decide` for the same `engine_event` object; `decide` clears the answer at its start."""
    held = getattr(_worker_memo, "held", None)
    if held is not None and held[0] is engine_event:
        return held[1]
    with step_trace.step("worker_check"):
        from coordinator_core.session.engine_route_state import is_non_em_worker_payload

        answer = is_non_em_worker_payload(engine_event)
    _worker_memo.held = (engine_event, answer)
    return answer


_RECORDED_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "apply_patch", "Bash", "PowerShell"})


@step_trace.step("engine_unreachable_record")
def _record_engine_unreachable(event: HostEvent, engine_event: Mapping[str, Any]) -> None:
    """Leave the engine-unreachable record for an EM write or shell call the warm engine could not answer; the second unanswered call within the confirm window makes it authorize hand repair of the engine itself. Zero spawns; never raises."""
    try:
        if event.event != "PreToolUse" or event.tool_name not in _RECORDED_WRITE_TOOLS or not event.session_id or not event.cwd:
            return
        if _is_worker_event(engine_event):
            return
        if event.tool_name in _SHELL_TOOLS:
            from coordinator_core.host_hooks import cold_chain

            tool_input = engine_event.get("tool_input")
            command = tool_input.get("command") if isinstance(tool_input, Mapping) else None
            if not isinstance(command, str) or not any(m in command for m in cold_chain._SHELL_WRITE_MARKS):
                return
        from coordinator_core.session.engine_route_state import record_engine_unreachable
        from coordinator_core.subagent_sandbox.engine import resolve_git_root_cheap

        root = resolve_git_root_cheap(event.cwd)
        if root:
            record_engine_unreachable(root, event.session_id, "host shim: no engine verdict")
    except Exception:  # noqa: BLE001 -- the record is plumbing; a miss leaves the deny in force
        return


def _request(engine_event: Mapping[str, Any]) -> Dict[str, Any]:
    payload = _with_caller_env(engine_event)
    payload.setdefault("permission_mode", None)
    payload["trace_guards"] = True
    request: Dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": ENGINE_METHOD,
        "params": {"payload": payload},
    }
    cwd = engine_event.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        request["_origin_worktree"] = cwd
    return request


def _dial(request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """One warm-socket round trip; the JSON-RPC response, or None on any miss."""
    from coordinator_core.warm import client

    return client.try_warm_dispatch(
        request, read_deadline_secs=max(DIAL_BUDGET_SECS, LATE_VERDICT_WALL_SECS), hook_path=True)


_inflight: list = []


@step_trace.step("dial")
def _budgeted(request: Dict[str, Any], budget: float) -> tuple:
    """(response, timed_out). Runs `_dial` on a daemon thread so the wall holds whatever it blocks on.

    A call that outruns `budget` leaves its thread in `_inflight` for `_late_response`."""
    box: Dict[str, Any] = {}
    _inflight[:] = []
    started = time.monotonic()

    def _run() -> None:
        try:
            box["response"] = _dial(request)
        except Exception:  # noqa: BLE001 -- a dial failure is a miss
            box["response"] = None

    worker = threading.Thread(target=_run, daemon=True)
    worker.start()
    worker.join(budget)
    if worker.is_alive():
        _inflight[:] = [(worker, box, started)]
        return None, True
    return box.get("response"), False


@step_trace.step("late_wait")
def _late_response() -> Optional[Dict[str, Any]]:
    """The response of the dial `_budgeted` left running, if it lands before `LATE_VERDICT_WALL_SECS`; else None."""
    if not _inflight:
        return None
    worker, box, started = _inflight[0]
    _inflight[:] = []
    worker.join(max(0.0, LATE_VERDICT_WALL_SECS - (time.monotonic() - started)))
    return None if worker.is_alive() else box.get("response")


def _fail_open_class(event: HostEvent) -> str:
    """`irreversible` when the in-process classifier names the payload irreversible-shaped, else `recoverable`."""
    try:
        from coordinator_core.host_hooks import backstop

        return "irreversible" if backstop.degrade_match(event) is not None else "recoverable"
    except Exception:  # noqa: BLE001 -- classification never changes the answer
        return "recoverable"


FAIL_OPEN_LOG_MAX_BYTES = 2 * 1024 * 1024


@step_trace.step("fail_open_log")
def _log_fail_open(host: str, event: HostEvent, kind: str, cause: str, answer: str, started: float) -> None:
    """One `door-fail-open.log` row per neutral-unknown or degraded result, the door's line shape plus `class=`.

    An irreversible-class row also warns on stderr (DR-402 loud allow). Never raises, never changes the answer."""
    try:
        from datetime import datetime, timezone

        from coordinator_core._settings_home import settings_home
        from coordinator_core.atomic_append import append_line

        klass = _fail_open_class(event)
        session = "".join((event.session_id or "").split()) or "-"
        op = ":".join(p for p in (event.event, event.tool_name) if p) or "-"
        elapsed = int((time.monotonic() - started) * 1000)
        line = "ts=%s session=%s kind=%s deadline_ms=%d elapsed_ms=%d op=%s door_pid=- leg=shim leg_ms=%d class=%s answer=%s cause=%s\n" % (
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), session, kind, int(DIAL_BUDGET_SECS * 1000),
            elapsed, op, elapsed, klass, answer, " ".join(("%s %s" % (host, cause)).split())[:160])
        state = settings_home() / "state"
        state.mkdir(parents=True, exist_ok=True)
        log_path = state / "door-fail-open.log"
        try:
            if log_path.stat().st_size > FAIL_OPEN_LOG_MAX_BYTES:
                os.replace(log_path, log_path.with_name("door-fail-open.log.1"))
        except OSError:
            pass
        append_line(log_path, line.encode("utf-8"))
        if klass == "irreversible" and answer == "neutral":
            sys.stderr.write("coordinator: the guard did not run on an irreversible-class command (%s); allowed loudly.\n" % cause)
    except Exception:  # noqa: BLE001 -- a failed log write never changes the answer
        return


def _verdict(response: Any) -> Optional[Dict[str, Any]]:
    """The engine's flat verdict (`{}` is a real allow), or None when the response is no verdict."""
    if not isinstance(response, dict) or "error" in response:
        return None
    result = response.get("result")
    return result if isinstance(result, dict) else None


@step_trace.step("degrade_row")
def _degrade(kind_name: str, cause: str, session_id: str = "", op: str = "") -> None:
    try:
        from coordinator_core.warm import telemetry

        extra = {k: v for k, v in (("session_id", session_id), ("op", op)) if v}
        telemetry.record_degrade(kind=getattr(telemetry, kind_name), cause=cause, **extra)
    except Exception:  # noqa: BLE001 -- telemetry never breaks the hook
        return


_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"})


@step_trace.step("cold_chain")
def _cold_verdict(event: HostEvent, engine_event: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The in-process guard answer for a shell command or a mapped file write, or None.

    Runs only when the engine gave no verdict. A shell command and an `apply_patch` go through
    `cold_chain`, the deny-class-only chain that fits the host guard's wall; they forward a deny only.
    Any other mapped write runs the full Claude write chain and also forwards the advisory
    (`additionalContext`, the DIY nag), so a cold engine treats a codex or agy EM like the Claude path.
    A chain that ran and did not deny answers `{}`, an allow; None means the chain did not run (other
    tools, a raise, a non-dict answer). A payload carrying `agent_id` gets the subagent limits: the
    guards advise it nothing.
    """
    shell = event.tool_name in _SHELL_TOOLS
    if not shell and event.tool_name not in _WRITE_TOOLS:
        return None
    if shell or event.tool_name == "apply_patch":
        try:
            from coordinator_core.host_hooks import cold_chain

            answer = cold_chain.evaluate(dict(engine_event))
        except Exception:  # noqa: BLE001 -- a raising chain is a miss, never a hook failure
            return None
        if not isinstance(answer, dict):
            return None
        return answer if answer.get("permissionDecision") == "deny" else {}
    if _is_worker_event(engine_event):
        try:
            from coordinator_core.host_hooks.tool_policy import _merge
            from coordinator_core.write_guards.engine import evaluate as write_evaluate

            denied = _merge([write_evaluate(dict(engine_event), cwd=engine_event.get("cwd"), deny_only=True)], [])
        except Exception:  # noqa: BLE001 -- a raising chain is a miss, never a hook failure
            return None
        return denied if denied.get("permissionDecision") == "deny" else {}
    try:
        from coordinator_core.host_hooks.tool_policy import evaluate

        verdict = evaluate(dict(engine_event))
    except Exception:  # noqa: BLE001 -- a raising chain is a miss, never a hook failure
        return None
    if not isinstance(verdict, dict):
        return None
    if verdict.get("permissionDecision") == "deny":
        return verdict
    return verdict if verdict.get("additionalContext") else {}


_NUDGE_TOOLS = frozenset({"Write", "Edit", "MultiEdit"})


@step_trace.step("nudge")
def _write_nudge_verdict(event: HostEvent, engine_event: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """trap: the use-the-engine write guard's verdict for a mapped file write, shell command or apply_patch, run alone (None: none or raised); the full write chain costs ~350ms cold, over the host guard's 500ms wall, and a wall miss answers neutral."""
    tool = event.tool_name
    if (tool not in _NUDGE_TOOLS and tool != "apply_patch" and tool not in _SHELL_TOOLS) or _is_worker_event(engine_event):
        return None
    try:
        if tool in _SHELL_TOOLS:
            from coordinator_core.host_hooks import cold_chain

            return _merged(cold_chain.shell_write_advisory(engine_event))
        from coordinator_core.write_guards import nudge_em_code_dispatch

        if tool == "apply_patch":
            from coordinator_core.host_hooks.codex_tools import patch_events

            events, _warnings = patch_events(dict(engine_event))
            first = None
            for projected in events:
                merged = _merged(nudge_em_code_dispatch.check(projected))
                if merged is not None and first is None:
                    first = merged
                if merged is not None and merged.get("permissionDecision") == "deny":
                    return merged
            return first
        return _merged(nudge_em_code_dispatch.check(dict(engine_event)))
    except Exception:  # noqa: BLE001 -- a raising guard is a miss; the full chain still runs
        return None


def _merged(result: Any) -> Optional[Dict[str, Any]]:
    """The flat verdict for a guard result, or None when the guard said nothing."""
    if not result:
        return None
    from coordinator_core.host_hooks.tool_policy import _merge

    return _merge([result], []) or None


_NUDGE_IMPORT_LANES = (
    ("coordinator_core.write_guards.nudge_em_code_dispatch",),
    ("coordinator_core.host_hooks.tool_policy", "coordinator_core.session.xs_lane_budget"),
    ("coordinator_core.session.scope", "coordinator_core.session.touch_record"),
    ("coordinator_core.ops.warp_run_deliverable",),
    ("coordinator_core.group_em.gem_home", "coordinator_core.hooks._em_post_fire"),
)


def _prefetch_nudge(event: HostEvent) -> None:
    """Import the nudge guard's modules on one daemon thread per `_NUDGE_IMPORT_LANES` lane, overlapping the cold import with the launch-anchor imports. Never raises."""
    if event.tool_name not in _NUDGE_TOOLS:
        return

    def _run(lane: tuple) -> None:
        import importlib

        for name in lane:
            try:
                importlib.import_module(name)
            except Exception:  # noqa: BLE001 -- the real call site imports again and owns the failure
                return

    for lane in _NUDGE_IMPORT_LANES:
        try:
            threading.Thread(target=_run, args=(lane,), daemon=True).start()
        except Exception:  # noqa: BLE001
            return


#: What an `mcp__` call still needs imported after the engine wait: the worker check, the nag and its base reads.
_POST_WAIT_IMPORTS = (
    "coordinator_core.warp_live",
    "coordinator_core.session.op_dispatch_nag",
    "coordinator_core.host_hooks.tool_policy",
    "coordinator_core.git.git_objects",
    "coordinator_core.git.git_state",
    "coordinator_core.lifecycle",
)


def import_post_wait_modules() -> None:
    """Import `_POST_WAIT_IMPORTS`. Never raises: each real call site imports again and owns the failure."""
    import importlib

    for name in _POST_WAIT_IMPORTS:
        try:
            importlib.import_module(name)
        except Exception:  # noqa: BLE001
            return


def _prefetch_post_wait(host: str, event: HostEvent) -> None:
    """`import_post_wait_modules` on a daemon thread for a Codex `mcp__` call, overlapping the late wait."""
    if host != HOST_CODEX or not (event.tool_name or "").startswith("mcp__"):
        return
    try:
        threading.Thread(target=import_post_wait_modules, daemon=True).start()
    except Exception:  # noqa: BLE001
        return


def _start_nag(host: str, event: HostEvent, engine_event: Mapping[str, Any]) -> None:
    """Compute a Codex call's nag on a daemon thread during the late wait; `_nag_text` collects it. Never raises.

    invariant: the thread only fills its own box; an abandoned one must not set `_pending` for a later call."""
    if host != HOST_CODEX or event.event != "PreToolUse":
        return
    box: Dict[str, str] = {}
    env = dict(os.environ)

    def _run() -> None:
        box["nag"] = _compute_nag(host, event, engine_event, env)

    try:
        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
    except Exception:  # noqa: BLE001 -- `_nag_text` computes it in line
        return
    _worker_memo.nag = (event, worker, box)


@step_trace.step("nag")
def _nag_text(host: str, event: HostEvent, engine_event: Mapping[str, Any]) -> str:
    """The DIY nag for this fire, or "": the one `_start_nag` began for this `event`, else computed here."""
    early = getattr(_worker_memo, "nag", None)
    if early is not None and early[0] is event:
        early[1].join()
        nag = early[2].get("nag", "")
    else:
        nag = _compute_nag(host, event, engine_event, dict(os.environ))
    if nag:
        _pending[:] = [(event.cwd, event.session_id, nag)]
    return nag


def _compute_nag(host: str, event: HostEvent, engine_event: Mapping[str, Any], env: Dict[str, str]) -> str:
    """The DIY nag text, or "". Only a PreToolUse fire from the EM (no `agent_id`) with a cwd gets one.

    The served host stands in as the caller family when `env` names none; the nag's own role check
    still silences a worker or reviewer. Any failure is a miss.
    """
    try:
        if event.event != "PreToolUse" or not event.cwd or not event.session_id or (
                engine_event and _is_worker_event(engine_event)):
            return ""
        if not (env.get("COORDINATOR_AGENT_PROVIDER") or env.get("COORDINATOR_AGENT_VENDOR")):
            env["COORDINATOR_AGENT_PROVIDER"] = host
        from coordinator_core.session import op_dispatch_nag

        if event.tool_name in NATIVE_SPAWN_TOOLS or event.tool_name in ("subagent_spawn", "workflow"):
            return op_dispatch_nag.advisory_for_assignment(event.cwd, event.session_id, env) or ""
        return op_dispatch_nag.advisory_for_dispatch(event.cwd, event.session_id, env) or ""
    except Exception:  # noqa: BLE001 -- advisory only
        return ""


#: The last nag `_nag_text` produced: (repo_root, session_id, text). Not yet on the wire, so not yet stamped.
_pending: list = []


def take_pending_nag() -> Optional[tuple]:
    """The nag merged into the last answer as (repo_root, session_id, text), cleared; None if none."""
    taken = _pending[0] if _pending else None
    del _pending[:]
    return taken


#: The last `decide`'s evaluation, one dict: route, guards_evaluated, verdicts (ordered [{"guard", "verdict"}]),
#: chain, backstop_class. Read only through `take_evaluation`, which a caller clears before `run`: a bare read
#: would see a previous or timed-out call's.
_evaluation: list = []

CHAIN_FULL = "full"
CHAIN_BACKSTOP_ONLY = "backstop-only"
#: Cold-chain guards whose deny the backstop's own classifiers also reach (`backstop.degrade_match`): a deny by
#: one, or by the backstop itself, carries backstop_class true.
_BACKSTOP_CLASS_GUARDS = frozenset({"destructive-rm", "destructive-git-clean", "block-stash-destruction"})


def take_evaluation() -> Optional[Dict[str, Any]]:
    """The last `decide`'s {route, guards_evaluated, verdicts, chain, backstop_class}, cleared; None if no `decide` reached an evaluation.

    route is "warm" iff the dial returned the engine's verdict, else "cold". guards_evaluated names the
    backstop and every cold_chain guard that ran; a warm answer names the same set with verdict "engine"
    (the warm engine decided; per-guard outcomes are not reported), so warm and cold lists diff by name.
    verdicts carries each outcome in run order. chain is reach only, on both routes: "full" iff evaluation
    reached a guard beyond the backstop (a first-deny short circuit still qualifies), "backstop-only" iff only
    the backstop was evaluated. backstop_class is true iff a deny came from the backstop or from a guard the
    backstop classifiers also reach (`_BACKSTOP_CLASS_GUARDS`); it never changes chain. On the warm route
    the denier is not reported, so it is true iff the engine denied and a class guard was in reach.
    """
    taken = _evaluation[0] if _evaluation else None
    del _evaluation[:]
    return taken


def _note(route: str, verdicts: Optional[list] = None, backstop_class: bool = False) -> None:
    rows = [{"guard": str(g), "verdict": str(v)} for g, v in (verdicts or [])]
    reached = any(not r["guard"].startswith("backstop") for r in rows)
    _evaluation[:] = [{"route": route, "guards_evaluated": [r["guard"] for r in rows], "verdicts": rows,
                       "chain": CHAIN_FULL if reached else CHAIN_BACKSTOP_ONLY, "backstop_class": backstop_class}]


def _chain_trace(event: HostEvent, engine_event: Mapping[str, Any], answer: Any) -> list:
    """Ordered (guard, verdict) pairs for the in-process guards `_cold_verdict` just ran for this event."""
    if event.tool_name == "Bash" or event.tool_name == "apply_patch":
        try:
            from coordinator_core.host_hooks import cold_chain

            traced = cold_chain.take_trace()
            if traced:
                return traced
        except Exception:  # noqa: BLE001 -- telemetry never breaks the hook
            pass
        names = _chain_guards(event, engine_event)
        return [(n, "unrecorded") for n in names]
    if event.tool_name in _WRITE_TOOLS:
        deny = isinstance(answer, Mapping) and answer.get("permissionDecision") == "deny"
        return [("tool_policy", "deny" if deny else "allow")]
    return []


def _chain_guards(event: HostEvent, engine_event: Mapping[str, Any]) -> list:
    """Names of the in-process guards `_cold_verdict` runs for this event."""
    if event.tool_name != "Bash" and event.tool_name not in _WRITE_TOOLS:
        return []
    try:
        from coordinator_core.host_hooks import cold_chain

        tool_input = engine_event.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, Mapping) else None
        if event.tool_name == "Bash":
            return cold_chain.shell_candidates(command, subagent=bool(engine_event.get("agent_id"))) \
                if isinstance(command, str) else []
        if event.tool_name == "apply_patch":
            ran = isinstance(command, str) and any(m in command for m in cold_chain._PATCH_MARKERS)
            return list(cold_chain.PATCH_DENY_GUARDS) if ran else []
    except Exception:  # noqa: BLE001 -- telemetry never breaks the hook
        return []
    return ["tool_policy"]


def _carries(obj: Any, text: str) -> bool:
    if isinstance(obj, str):
        return text in obj
    if isinstance(obj, Mapping):
        return any(_carries(v, text) for v in obj.values())
    return False


def mark_if_delivered(pending: Optional[tuple], answer: Any) -> None:
    """Stamp the nag window once the writer's answer, already written and flushed, still carries the nag."""
    try:
        if pending and _carries(answer, pending[2]):
            from coordinator_core.session import op_dispatch_nag

            op_dispatch_nag.mark_nag_emitted(pending[0], pending[1])
    except Exception:  # noqa: BLE001 -- stamping never breaks the hook
        return


def _with_nag(host: str, event: HostEvent, engine_event: Mapping[str, Any], verdict: Dict[str, Any]) -> Dict[str, Any]:
    """`verdict` with the DIY nag merged into its `additionalContext`; a deny comes back untouched."""
    if verdict.get("permissionDecision") == "deny" or verdict.get("decision") == "deny":
        return verdict
    nested = verdict.get("hookSpecificOutput")
    if isinstance(nested, Mapping) and nested.get("permissionDecision") == "deny":
        return verdict
    nag = _nag_text(host, event, engine_event)
    if not nag:
        return verdict
    merged = dict(verdict)
    if isinstance(nested, Mapping) and nested.get("additionalContext"):
        merged["hookSpecificOutput"] = {**nested, "additionalContext": "%s\n%s" % (nested["additionalContext"], nag)}
        return merged
    existing = verdict.get("additionalContext")
    merged["additionalContext"] = "%s\n%s" % (existing, nag) if isinstance(existing, str) and existing else nag
    return merged


@step_trace.step("render")
def _render(adapter: Any, event: HostEvent, verdict: Dict[str, Any]) -> Dict[str, Any]:
    return adapter.render(event, verdict)


def decide(host: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
    """The host-shaped answer for one payload. May raise; `run` owns the fail-open."""
    if host not in HOSTS:
        raise ValueError("unknown host: %r" % (host,))
    _worker_memo.held = None
    _worker_memo.nag = None
    with step_trace.step("adapt"):
        adapter = _adapter(host)
        event: HostEvent = adapter.adapt_event(payload)
        engine_event = adapter.engine_event(event)
    _note("cold")
    if engine_event is None:
        return _render(adapter, event, {})
    engine_event = _with_caller_env(engine_event)
    if host == HOST_CODEX:
        with step_trace.step("branch_creation"):
            from coordinator_core.host_hooks import branch_creation

            refused = branch_creation.match(event)
        if refused is not None:
            return _render(adapter, event, refused)
    if host == HOST_GROK:
        from coordinator_core.host_hooks import task_repo_reads

        refused = task_repo_reads.match(event)
        if refused is not None:
            return _render(adapter, event, refused)
    if host == HOST_MUSE:
        _prefetch_nudge(event)
    if host in (HOST_MUSE, HOST_MISTRAL):
        _ensure_launch_anchor(event)
    previous = os.environ.get(_SESSION_ENV)
    # An explicitly set session env wins over the hook payload: the payload names the harness
    # session, but a launcher-stamped env identity is the caller's durable binding.
    if event.session_id and previous is None:
        os.environ[_SESSION_ENV] = event.session_id
    started = time.monotonic()
    try:
        response, timed_out = _budgeted(_request(engine_event), DIAL_BUDGET_SECS)
    finally:
        if previous is None:
            os.environ.pop(_SESSION_ENV, None)
        else:
            os.environ[_SESSION_ENV] = previous
    verdict = _verdict(response)
    if verdict is not None:
        return _warm_answer(host, adapter, event, engine_event, verdict)
    with step_trace.step("backstop"):
        from coordinator_core.host_hooks import backstop

        denied = backstop.match(event)
    rows = [("backstop", "allow" if denied is None else "deny")]
    if denied is not None:
        rows += [("backstop:%s" % g, v) for g, v in backstop.take_trace() if v == "deny"]
    _note("cold", rows, denied is not None)
    if denied is not None:
        _log_fail_open(host, event, "hook_timeout" if timed_out else "cold_run", "backstop answered, no engine verdict",
                       "backstop", started)
        return _render(adapter, event, denied)
    if timed_out:
        _prefetch_post_wait(host, event)
        _start_nag(host, event, engine_event)
    late = _verdict(_late_response()) if timed_out else None
    if late is not None:
        return _warm_answer(host, adapter, event, engine_event, late)
    # Trap: the nag must answer before the cold guard chain. That chain costs ~800ms of process time, so
    # under the host guard's 500ms wall it was killed every time and the nag never reached any non-Claude EM.
    # The backstop above still holds the irreversible denies, and no other guard may deny recoverable work.
    kind, cause = _degrade_kind(timed_out)
    if response is None and not timed_out:
        _record_engine_unreachable(event, engine_event)
    nudged = _write_nudge_verdict(event, engine_event)
    if nudged is not None and nudged.get("permissionDecision") == "deny":
        _note("cold", [("backstop", "allow"), ("nudge-em-code-dispatch", "deny")])
        _log_fail_open(host, event, kind, cause, "cold", started)
        return _render(adapter, event, nudged)
    nag = _nag_text(host, event, engine_event)
    if nag:
        _log_fail_open(host, event, kind, cause, "nag", started)
        return _render(adapter, event, {"additionalContext": nag})
    if nudged is not None:
        denied_write = nudged.get("permissionDecision") == "deny"
        _note("cold", [("backstop", "allow"), ("nudge-em-code-dispatch", "deny" if denied_write else "advisory")])
        _log_fail_open(host, event, kind, cause, "cold", started)
        return _render(adapter, event, nudged)
    if event.tool_name in _NUDGE_TOOLS:
        from coordinator_core.hooks._em_write_budget import reuse_write_nudge

        with reuse_write_nudge():
            cold = _cold_verdict(event, engine_event)
    else:
        cold = _cold_verdict(event, engine_event)
    if cold is not None:
        trace = _chain_trace(event, engine_event, cold)
        denier = next((g for g, v in trace if v == "deny"), None)
        _note("cold", [("backstop", "allow")] + trace, denier in _BACKSTOP_CLASS_GUARDS)
    if cold:
        _log_fail_open(host, event, kind, cause, "cold", started)
        return _render(adapter, event, _with_nag(host, event, engine_event, cold))
    op = ":".join(p for p in (event.event, event.tool_name) if p)
    _degrade("KIND_HOOK_TIMEOUT" if timed_out else "KIND_COLD_RUN", "host_hooks.shim %s: %s" % (host, cause),
             event.session_id, op)
    _log_fail_open(host, event, kind, cause, "neutral", started)
    if cold is not None:
        return _render(adapter, event, cold)
    # An adapter may still answer a no-verdict event (muse peer messaging renders an explicit allow);
    # every other adapter renders its neutral fallback for an empty verdict. agy's neutral fallback
    # is the allow whose reason says the guard did not run, which render({}) would drop.
    if host == HOST_AGY:
        return neutral_fallback(host)
    return _render(adapter, event, {})


def _degrade_kind(timed_out: bool) -> tuple:
    """(row kind, cause) for a dial that returned no verdict."""
    if timed_out:
        return "hook_timeout", "engine dial exceeded %.0fms" % (DIAL_BUDGET_SECS * 1000)
    return "cold_run", "no engine verdict"


def _warm_answer(host: str, adapter: Any, event: HostEvent, engine_event: Mapping[str, Any], verdict: Dict[str, Any]) -> Dict[str, Any]:
    """The host-shaped answer for a verdict the engine computed."""
    verdict = dict(verdict)
    named = verdict.pop("guards_evaluated", None)
    warm_guards = [str(g) for g in named] if isinstance(named, list) and named else _chain_guards(event, engine_event)
    nested = verdict.get("hookSpecificOutput")
    warm_deny = "deny" in (verdict.get("permissionDecision"), verdict.get("decision"),
                           nested.get("permissionDecision") if isinstance(nested, Mapping) else None)
    _note("warm", [(g, "engine") for g in ["backstop"] + warm_guards],
          warm_deny and any(g in _BACKSTOP_CLASS_GUARDS for g in warm_guards))
    if event.tool_name == "apply_patch" and not warm_deny:
        from coordinator_core.hooks._em_write_budget import reuse_write_nudge

        with reuse_write_nudge():
            nudged = _write_nudge_verdict(event, engine_event)
        if nudged is not None:
            if nudged.get("permissionDecision") == "deny":
                return _render(adapter, event, nudged)
            text = nudged.get("additionalContext")
            held = verdict.get("additionalContext")
            if isinstance(text, str) and text and not _carries(verdict, text):
                verdict["additionalContext"] = "%s\n%s" % (held, text) if isinstance(held, str) and held else text
    return _render(adapter, event, _with_nag(host, event, engine_event, verdict))


def run(host: str, stdin_text: str) -> Dict[str, Any]:
    """`decide` with every failure turned into the host's neutral fallback."""
    try:
        payload = json.loads(stdin_text) if stdin_text.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        return decide(host, payload)
    except Exception:  # noqa: BLE001 -- the shim always answers
        return neutral_fallback(host) if host in HOSTS else {}


def _mark_write_nag_delivered(host: str, stdin_text: str, answer: Mapping[str, Any]) -> None:
    try:
        nested = answer.get("hookSpecificOutput") or {}
        if not (nested.get("additionalContext") or answer.get("additionalContext")):
            return
        event = _adapter(host).adapt_event(json.loads(stdin_text))
        if event.event != "PreToolUse" or event.tool_name not in (*_NUDGE_TOOLS, "NotebookEdit", "apply_patch"):
            return
        from coordinator_core.hooks._em_write_budget import mark_code_nag_delivered

        mark_code_nag_delivered({"tool_name": event.tool_name, "session_id": event.session_id, "cwd": event.cwd}, answer)
    except Exception:  # noqa: BLE001 -- the verdict is already on stdout
        return


def main(argv: Optional[list] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    host = ""
    if "--host" in args:
        index = args.index("--host")
        host = args[index + 1] if index + 1 < len(args) else ""
    try:
        stdin_text = sys.stdin.read()
    except Exception:  # noqa: BLE001
        stdin_text = ""
    take_pending_nag()
    answer = run(host, stdin_text)
    pending = take_pending_nag()
    sys.stdout.write(json.dumps(answer))
    sys.stdout.flush()
    mark_if_delivered(pending, answer)
    _mark_write_nag_delivered(host, stdin_text, answer)
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)
