"""
coordinator_core.session.engine_route_state — the session's engine-route predicate.

Purpose: answers "has this session sized or launched an engine run" without importing any
hook module's mode logic, so a hook guarding writes and a hook guarding Agent dispatch
share one predicate.
"""

from __future__ import annotations

import os
import sys
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Optional
from coordinator_core import request_cwd

from coordinator_core.session_hub_path import hub_for_common

PHASE_UNFIRED = "unfired"
PHASE_IN_FLIGHT = "in_flight"
PHASE_LANDED_GREEN = "landed_green"
PHASE_HALTED = "halted"
PHASE_UNKNOWN = "unknown"


class RoutePhase(str):
    """A phase string carrying the engine run id it judged (``run_id``; None when no run was judged)."""

    run_id: Optional[str]

    def __new__(cls, phase: str, run_id: Optional[str] = None) -> "RoutePhase":
        obj = super().__new__(cls, phase)
        obj.run_id = run_id
        return obj


def native_live_run_ids(repo_root, session_id: str, prior_run_id: Optional[str] = None) -> list:
    """Engine run ids a native (non-harness) session fired that are still live: the run whose
    ``warp_live`` token names ``session_id``, else ``prior_run_id`` when the fire registry holds a
    record for it with ``execution_started`` true and a state other than ``exited`` after
    ``fire._refresh_record_state`` (a ``running`` record whose driver is gone reads ``exited``).
    The registry is read only on that fallback (no token, a prior id given, no stage-indexed fire or
    session run token for that run). Zero spawns; any
    exception returns ``[]``."""
    try:
        from coordinator_core import warp_live

        root = Path(repo_root)
        live = warp_live.live_run_for_session(root, session_id)
        if live is not None:
            return [live]
        if not prior_run_id or not _no_native_receipt_evidence(root, session_id, prior_run_id):
            return []
        from coordinator_core.ops.workflow_fire import fire

        for record in fire._list_records(fire._registry_dir(str(root))):
            if record.get("run_id") != prior_run_id or record.get("execution_started") is not True:
                continue
            if fire._refresh_record_state(record).get("state") != "exited":
                return [prior_run_id]
        return []
    except Exception:
        return []


def native_session_route_phase(repo_root: Path, session_id: str) -> RoutePhase | None:
    """Read one generation-bound headless receipt for this session and repository."""
    from coordinator_core.tui_status.session_status import SessionStatusStore

    try:
        binding = SessionStatusStore().bound_run(session_id, repo_root)
        if binding is None:
            return None
        # Imported only for a bound session: a cold hook must not pay for them.
        from coordinator_core.ops._path_guard import safe_id
        from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_stage
        from coordinator_core.ops.workflow_fire import fire
        from coordinator_core.ops.workflow_fire.session_runs import _owned_fire

        owner, run_id, fire_id = binding
        if not safe_id(run_id):
            return None
        if fire_id is None:
            stage = read_run_stage(repo_root, run_id) or {}
            if (stage.get(SUBMITTER_FIELD, stage.get("session_id")) != session_id
                    or stage.get("registration_generation") != owner.generation):
                return None
            fire_id = stage.get("fire_id")
        if not isinstance(fire_id, str) or not safe_id(fire_id):
            return None
        registry = fire._registry_dir(str(repo_root))
        record = fire._read_record(fire._record_path(registry, fire_id))
        if (not _owned_fire(record, fire_id, session_id) or record.get("run_id") != run_id
                or record.get("registration_generation") != owner.generation):
            return None
        fire_root = Path(record["repo_root"])
        if not fire_root.is_absolute() or fire_root.resolve() != repo_root.resolve():
            return None
        status = record.get("state")
        if status == "running" and fire._driver_live(record):
            return RoutePhase(PHASE_IN_FLIGHT, run_id)
        if status == "pending" and 0 <= time.time() - record.get("reserved_at", 0) <= fire._PENDING_RECLAIM_TIMEOUT_S:
            return RoutePhase(PHASE_IN_FLIGHT, run_id)
        if status == "exited":
            stage = read_run_stage(repo_root, run_id) or {}
            current_id = stage.get("fire_id")
            if (
                isinstance(current_id, str) and safe_id(current_id) and current_id != fire_id
                and stage.get("stage") not in ("halted", "landed")
                and stage.get("registration_generation") == owner.generation
            ):
                current = fire._read_record(fire._record_path(registry, current_id))
                if (
                    isinstance(current, dict) and current.get("registration_generation") == owner.generation
                    and _owned_native_fire_live(current, repo_root, session_id, run_id, current_id)
                ):
                    return RoutePhase(PHASE_IN_FLIGHT, run_id)
            exit_code = record.get("exit_code")
            if record.get("outcome") == "failed" or exit_code not in (0, None):
                return RoutePhase(PHASE_HALTED, run_id)
            if stage.get("fire_id") == fire_id:
                if stage.get("stage") == "halted":
                    return RoutePhase(PHASE_HALTED, run_id)
                if exit_code == 0 and stage.get("stage") == "landed":
                    return RoutePhase(PHASE_LANDED_GREEN, run_id)
        return RoutePhase(PHASE_UNKNOWN, run_id)
    except (OSError, ValueError, LookupError, TypeError, RuntimeError):
        return None


def _live_indexed_native_fire(
    repo_root: Path, session_id: str, run_id: str, script_path: str | None = None,
) -> bool | None:
    """Join an exact owned fire receipt. None means the available evidence cannot resolve liveness."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.workflow_fire import fire

    stage = read_run_stage(repo_root, run_id) or {}
    indexed_id = stage.get("fire_id")
    registry = fire._registry_dir(str(repo_root))
    indexed_live = None
    if isinstance(indexed_id, str) and safe_id(indexed_id) and stage.get("stage") not in ("halted", "landed"):
        record = fire._read_record(fire._record_path(registry, indexed_id))
        if isinstance(record, dict) and record.get("registration_generation") == stage.get("registration_generation"):
            indexed_live = _owned_native_fire_live(record, repo_root, session_id, run_id, indexed_id)
        if indexed_live:
            return True
    else:
        indexed_id = None

    if not script_path:
        return indexed_live
    from coordinator_core.ops.dispatch_emit.emission_receipt import read_script_admission

    admitted = read_script_admission(repo_root, script_path)
    if admitted is None:
        return None
    script, admission = admitted
    if not isinstance(admission, dict):
        return indexed_live if indexed_id else False
    fire_id = admission.get("fire_id")
    if not isinstance(fire_id, str) or not safe_id(fire_id):
        return None
    if fire_id == indexed_id:
        return indexed_live
    record = fire._read_record(fire._record_path(registry, fire_id))
    if not isinstance(record, dict) or Path(record.get("script_path") or "").resolve() != script:
        return None
    return _owned_native_fire_live(record, repo_root, session_id, run_id, fire_id)


def _owned_native_fire_live(
    record: dict, repo_root: Path, session_id: str, run_id: str, fire_id: str,
) -> bool | None:
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.ops.workflow_fire.session_runs import _owned_fire

    if not _owned_fire(record, fire_id, session_id) or record.get("run_id") != run_id:
        return False
    fire_root = Path(record.get("repo_root") or "")
    if not fire_root.is_absolute() or fire_root.resolve() != repo_root.resolve():
        return False
    if record.get("state") == "exited" or record.get("execution_started") is False:
        return False
    if (record.get("execution_started") is not True or record.get("state") != "running"
            or type(record.get("pid")) is not int):
        return None
    return fire._driver_live(record)


def unbound_native_route_phase(
    repo_root: Path, session_id: str, engine_run_id: str | None,
) -> RoutePhase:
    """Resolve a native run when neither a bound receipt nor a harness run is available."""
    from coordinator_core.ops.dispatch_emit import run_token

    prior_live = _live_indexed_native_fire(repo_root, session_id, engine_run_id) if engine_run_id else False
    if prior_live:
        return RoutePhase(PHASE_IN_FLIGHT, engine_run_id)
    unknown = engine_run_id if prior_live is None else None
    if engine_run_id:
        remembered = run_token.live_record(repo_root, engine_run_id)
        if remembered is not None and remembered.get("session_id") == session_id:
            script_path = remembered.get("script_path")
            if isinstance(script_path, str) and _live_indexed_native_fire(
                repo_root, session_id, engine_run_id, script_path,
            ):
                return RoutePhase(PHASE_IN_FLIGHT, engine_run_id)
    for token in run_token.session_records(repo_root, session_id):
        run_id = token["run_id"]
        script_path = token.get("script_path")
        live = _live_indexed_native_fire(
            repo_root, session_id, run_id, script_path if isinstance(script_path, str) else None,
        )
        if live:
            return RoutePhase(PHASE_IN_FLIGHT, run_id)
        if live is None:
            unknown = unknown or run_id
    if engine_run_id:
        # Imported only for a remembered run: a cold hook must not pay for them.
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

        marker = halted_run._read(record_dir(repo_root, engine_run_id))
        if marker is not None and marker.get("status") == STATUS_HALTED:
            return RoutePhase(PHASE_HALTED, engine_run_id)
    if unknown:
        return RoutePhase(PHASE_UNKNOWN, unknown)
    return RoutePhase(PHASE_UNFIRED)


def _no_native_receipt_evidence(repo_root: Path, session_id: str, engine_run_id: str | None) -> bool:
    """True when the remembered run has no stage-indexed fire and this session holds no run token,
    so the fire registry is the only remaining evidence."""
    if not engine_run_id:
        return True
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    if (read_run_stage(repo_root, engine_run_id) or {}).get("fire_id"):
        return False
    return not run_token.session_records(repo_root, session_id)


def session_route_phase(repo_root, session_id: str, engine_run_id: Optional[str] = None) -> RoutePhase:
    """The session's engine-ask phase: ``unfired``, ``in_flight``, ``landed_green``, ``halted``, or
    ``unknown`` (silent: callers treat it as no signal). ``.run_id`` is the engine run judged.

    Join: ``session_workflow_run_ids`` yields harness Workflow run ids, which do not index the engine
    record dir. Liveness comes from ``warp_live.live_run_for_session`` (the engine run id). A native
    Codex session writes no harness run id: with none, ``native_live_run_ids`` (token record, else the
    remembered run's live fire) makes ``in_flight``, a ``halted`` marker on the remembered run makes
    ``halted``, and only then ``unfired``. An ended
    run is judged from ``engine_run_id``, the id the caller remembered while the run was live; with
    none remembered the phase is ``unknown``, never a directory scan. A clean landing writes no
    ``halted.json``, so only a ``halted`` marker makes ``halted``; no marker or any other status is
    ``landed_green``. Zero spawns; any exception returns ``unknown``.
    """
    try:
        from coordinator_core import warp_live
        from coordinator_core.hooks.flag_em_poll_in_flight import session_workflow_run_ids
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

        native = native_session_route_phase(Path(repo_root), session_id)
        if native is not None:
            return native
        if not session_workflow_run_ids(session_id):
            phase = unbound_native_route_phase(Path(repo_root), session_id, engine_run_id)
            if phase in (PHASE_UNFIRED, PHASE_UNKNOWN):
                native = native_live_run_ids(repo_root, session_id, engine_run_id)
                if native:
                    return RoutePhase(PHASE_IN_FLIGHT, native[0])
                if (phase == PHASE_UNKNOWN and engine_run_id
                        and _no_native_receipt_evidence(Path(repo_root), session_id, engine_run_id)):
                    return RoutePhase(PHASE_UNFIRED)
            return phase
        live = warp_live.live_run_for_session(Path(repo_root), session_id)
        if live is not None:
            return RoutePhase(PHASE_IN_FLIGHT, live)
        if not engine_run_id:
            return RoutePhase(PHASE_UNKNOWN)
        marker = halted_run._read(record_dir(Path(repo_root), engine_run_id))
        if marker is not None and marker.get("status") == STATUS_HALTED:
            return RoutePhase(PHASE_HALTED, engine_run_id)
        return RoutePhase(PHASE_LANDED_GREEN, engine_run_id)
    except Exception:
        return RoutePhase(PHASE_UNKNOWN)


class ProbeFault(tuple):
    """The ``(True, False)`` an excepting probe returns. Equal to that tuple, so advisory
    callers read "sized"; a guard tests ``isinstance`` to fail closed instead."""


def session_sizing_state(payload: dict, session_id: str) -> tuple[bool, bool]:
    """(has_sizing, plan_pending): this session touched a sizing object, and one
    of them routed to a plan this session has not touched. An exception returns a
    ``ProbeFault`` ``(True, False)``: advisory callers read it as "sized"; guards must
    check ``isinstance(state, ProbeFault)``."""
    try:
        from coordinator_core.hooks import nudge_unrouted_sizing as sizing

        cwd = payload.get("cwd") or request_cwd.current()
        repo_root = sizing._repo_root({"cwd": cwd}) if isinstance(cwd, str) else None
        if not repo_root:
            return True, False
        rels = sizing._session_touched_sizing_files(session_id, repo_root)
        if not rels:
            # A commit releases touched.txt; a Workflow run this session launched
            # outlives it, so a session that fired the route stays sized.
            from coordinator_core.hooks.flag_em_poll_in_flight import session_workflow_run_ids

            native = native_session_route_phase(Path(repo_root), session_id)
            return native is not None or bool(session_workflow_run_ids(session_id)), False
        routes = {(sizing._load_sizing_object(repo_root, rel) or {}).get("route") for rel in rels}
        plan_pending = bool(routes & set(sizing._SKILL_BY_ROUTE)) and not (
            sizing._session_touched_plan_files(session_id, repo_root)
        )
        return True, plan_pending
    except Exception:
        return ProbeFault((True, False))


_WORKER_ROLES = ("worker", "reviewer", "workflow-agent")

#: Halt kinds that are the engine's own failure, as opposed to a gate, review, protest or touchpoint halt.
GENUINE_ENGINE_FAILURE_HALTS = frozenset({
    "engine_internal_error",
    "emit_failed",
    "staged_prompt_write_indeterminate",
    "driver_crash",
    "ipc_unreachable",
    "commit_op_failed",
})

_RECOVERY_DIRECT_HAND_WORK = "direct_hand_work"
_FAILURE_DIR = Path(".coordinator-local") / "engine-failures"
#: A failure record authorizes hand work for this long; a session that moved on is no longer in recovery.
_FAILURE_RECORD_TTL_S = 6 * 3600


_RECENT_FIRES = 16


#: Set for one `_worker_receipts` call, so its backfill ranks and scans the fires once for every receipt name.
_RANKED_FIRES: ContextVar[dict | None] = ContextVar("headless_ranked_fires", default=None)


def _newest_fires(base: Path) -> list:
    memo = _RANKED_FIRES.get()
    if memo is None:
        return _rank_fires(base)
    if base not in memo:
        memo[base] = _rank_fires(base)
    return memo[base]


def _rank_fires(base: Path) -> list:
    """The `_RECENT_FIRES` newest headless fire dirs under `base` (journal mtime), newest first."""
    fires = []
    with os.scandir(base) as entries:
        for entry in entries:
            if entry.is_dir():
                try:
                    fires.append((os.stat(os.path.join(entry.path, "journal.jsonl")).st_mtime, entry.path))
                except OSError:
                    fires.append((entry.stat().st_mtime, entry.path))
    return [path for _mtime, path in sorted(fires, reverse=True)[:_RECENT_FIRES]]


def _agent_entries(base: Path) -> dict:
    """File name -> the `os.DirEntry` of each agent file of that name under the newest fires."""
    memo = _RANKED_FIRES.get()
    key = ("agents", base)
    if memo is not None and key in memo:
        return memo[key]
    found: dict = {}
    for fire in _newest_fires(base):
        try:
            with os.scandir(os.path.join(fire, "agents")) as agents:
                for agent in agents:
                    try:
                        with os.scandir(agent.path) as entries:
                            for entry in entries:
                                found.setdefault(entry.name, []).append(entry)
                    except OSError:
                        continue
        except OSError:
            continue
    if memo is not None:
        memo[key] = found
    return found


def _recent_headless_agent_files(base: Path, name: str, limit: int = 64) -> list:
    """`name` under the agents of the newest headless fires, newest first.

    trap: globbing every fire's agents stat'ed ~10k files (640ms) on every EM hook call; a live
    worker's fire is among the newest, so only those are read."""
    memo = _RANKED_FIRES.get()
    files = []
    for entry in _agent_entries(base).get(name, ()):
        try:
            stat, path = entry.stat(), Path(entry.path)
        except OSError:
            continue
        if memo is not None:
            memo["stat", path] = stat
        files.append((stat.st_mtime, path))
    return [path for _mtime, path in sorted(files, reverse=True)[:limit]]


def _listed_stat(path: Path) -> os.stat_result:
    """The stat the agent-dir listing of this `_worker_receipts` call already holds, else a fresh one."""
    memo = _RANKED_FIRES.get()
    held = memo.get(("stat", path)) if memo is not None else None
    return held if held is not None else path.stat()


def _worker_receipts(base: Path, kind: str, key, name: str) -> list:
    """The receipt `name` that the worker pointer `kind`-`key` leads to (a lead only: the caller
    re-reads the receipt and applies its own proof). On a first miss in this process the pointers
    are filled from one scan of the recent fires; no later call lists the fires dir."""
    from coordinator_core.session import worker_pointers

    token = _RANKED_FIRES.set({})
    try:
        for _ in (0, 1):
            artifact = worker_pointers.read_pointer(base, kind, key)
            if artifact is not None:
                return [artifact / name]
            if not worker_pointers.backfill_once(
                    base, lambda n: _recent_headless_agent_files(base, n), stat_of=_listed_stat):
                break
        return []
    finally:
        _RANKED_FIRES.reset(token)


def is_non_em_worker_payload(payload) -> bool:
    """`_prove_non_em_worker`, asked once per identity inside a `warp_live.listing_scope`."""
    warp_live = sys.modules.get("coordinator_core.warp_live")
    scope = warp_live._LISTING_SCOPE.get() if warp_live else None
    if scope is None:
        return _prove_non_em_worker(payload)
    try:
        env = payload.get("env")
        env_get = env.get if hasattr(env, "get") else lambda _name: None
        key = ("is_non_em_worker_payload", repr((
            payload.get("agent_id"), payload.get("session_id"), payload.get("cwd"),
            [env_get(name) for name in _WORKER_ENV_KEYS])))
    except Exception:
        return False
    if key not in scope:
        scope[key] = _prove_non_em_worker(payload)
    return scope[key]


#: Every `payload["env"]` name `_prove_non_em_worker` reads.
_WORKER_ENV_KEYS = (
    "COORDINATOR_AGENT_WORKER", "COORDINATOR_AGENT_ROLE", "COORDINATOR_PARENT_SESSION_ID", "MUSE_SESSION_ID")


def _prove_non_em_worker(payload) -> bool:
    """True when the hook payload is a subagent or inside-engine worker call: ``agent_id`` set, or
    ``payload["env"]`` carries a truthy ``COORDINATOR_AGENT_WORKER`` or a worker-role
    ``COORDINATOR_AGENT_ROLE``. Reads only the payload, never ``os.environ``. Zero spawns.

    Fallback for engine-fired workers whose payload carries neither marker (a harness-native
    executor projects no `env` role): the payload env's `COORDINATOR_PARENT_SESSION_ID`, distinct
    from the payload's own session, plus durable proof the parent owns a bound or live run under
    the payload's repo (`SessionStatusStore.bound_run` / `warp_live.live_run_for_session` — the
    same registries Claude/Codex workers are classified from). Parent alone, a self-parent, or
    any read failure is not proof.
    """
    try:
        if payload.get("agent_id"):
            return True
        env = payload.get("env")
        if not hasattr(env, "get"):
            return False
        if env.get("COORDINATOR_AGENT_WORKER"):
            return True
        if env.get("COORDINATOR_AGENT_ROLE") in _WORKER_ROLES:
            return True
        session_id = payload.get("session_id")
        cwd = payload.get("cwd")
        if not (isinstance(session_id, str) and session_id and isinstance(cwd, str) and cwd):
            return False
        # Registry proof: the session's own SessionStart registration classified it from its
        # launch env (the role stamp that may never reach a hook payload). One verified file
        # read, no spawn; this is the same registry Claude/Codex classification uses.
        try:
            from coordinator_core.session import host_session_registry

            row = host_session_registry.lookup(session_id)
            if row and (row.get("role") in _WORKER_ROLES or row.get("parent_session_id")):
                return True
        except Exception:
            pass
        root = Path(cwd)
        from coordinator_core import warp_live

        parent = env.get("COORDINATOR_PARENT_SESSION_ID") or env.get("MUSE_SESSION_ID")
        if isinstance(parent, str) and parent and parent != session_id:
            from coordinator_core.tui_status.session_status import SessionStatusStore

            if SessionStatusStore().bound_run(parent, root) is not None:
                return True
            if warp_live.live_run_for_session(root, parent) is not None:
                return True
        # Admission proof (mid-flight): the worker's native session record names its pid; a
        # broker attempts record with that pid, beside an admission naming another session as
        # the broker root, proves the worker while it is still running (its process receipt
        # only exists after it exits).
        try:
            import json as _json
            import os as _os

            data_home = _os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
            native = Path(data_home) / "muse" / "runtime" / "muse" / "sessions" / f"{session_id}.json"
            hint = _json.loads(native.read_text(encoding="utf-8")).get("process_generation_hint", "")
            pid = int(str(hint).removeprefix("pid=")) if str(hint).startswith("pid=") else None
            if pid:
                base = hub_for_common(root / ".git") / "workflow-fires" / "headless"
                if base.is_dir():
                    attempts_files = _worker_receipts(base, "pid", pid, "attempts.json")
                    for attempts_path in attempts_files:
                        try:
                            attempts = _json.loads(attempts_path.read_text(encoding="utf-8"))
                            admission = _json.loads((attempts_path.parent / "admission.json").read_text(encoding="utf-8"))
                        except (OSError, ValueError, TypeError):
                            continue
                        broker = admission.get("session_id") if isinstance(admission, dict) else None
                        if (isinstance(attempts, list)
                                and any(isinstance(a, dict) and a.get("pid") == pid for a in attempts)
                                and isinstance(broker, str) and broker and broker != session_id):
                            return True
        except Exception:
            pass
        # Broker receipt proof: a headless workflow agent receipt naming this session as its
        # native thread under another session's broker root (the muse-workflow multiplexor
        # registers no registry row for its workers, so the receipt is the durable record).
        try:
            import json as _json

            base = hub_for_common(root / ".git") / "workflow-fires" / "headless"
            if base.is_dir():
                receipts = _worker_receipts(base, "session", session_id, "process.json")
                for receipt_path in receipts:
                    try:
                        receipt = _json.loads(receipt_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    broker = receipt.get("broker_root_session_id")
                    if (receipt.get("native_thread_id") == session_id
                            and isinstance(broker, str) and broker and broker != session_id):
                        return True
        except Exception:
            pass
        # An executor main session editing directly: its own live run, submitted by another
        # session, is durable proof it is a worker of that run, not an EM.
        live = warp_live.live_run_for_session(root, session_id)
        if live is not None:
            from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_stage

            stage = read_run_stage(root, live) or {}
            submitter = stage.get(SUBMITTER_FIELD, stage.get("session_id"))
            if isinstance(submitter, str) and submitter and submitter != session_id:
                return True
        return False
    except Exception:
        return False


def _failure_record_path(repo_root, session_id: str) -> Optional[Path]:
    from coordinator_core.ops._path_guard import safe_id

    if not repo_root or not session_id or not safe_id(session_id):
        return None
    return Path(repo_root) / _FAILURE_DIR / f"{session_id}.json"


def record_engine_failure(repo_root, session_id: str, kind: str, detail: str = "", run_id: Optional[str] = None) -> bool:
    """Leave the on-disk engine-failure record ``terminal_engine_failure_recovery_authorized``
    reads, for a failure that ended before any run record existed. Atomic, bounded, zero spawns;
    returns False (never raises) when the record could not be written."""
    try:
        import json

        path = _failure_record_path(repo_root, session_id)
        if path is None or not kind:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        record = {"session_id": session_id, "halted": kind, "detail": detail, "run_id": run_id, "at": time.time()}
        tmp.write_text(json.dumps(record), encoding="utf-8", newline="\n")
        os.replace(tmp, path)
        return True
    except Exception:
        return False


_UNREACHABLE_PENDING = "ipc_unreachable_pending"
#: A second unanswered engine call inside this window confirms the engine is down, not one dropped dial.
_UNREACHABLE_CONFIRM_WINDOW_S = 600


def record_engine_unreachable(repo_root, session_id: str, detail: str = "") -> bool:
    """Record one unanswered engine call. The first leaves a non-authorizing pending record; a second
    inside ``_UNREACHABLE_CONFIRM_WINDOW_S`` upgrades it to an authorizing ``ipc_unreachable`` record.
    Returns True when the record authorizes. Zero spawns; never raises."""
    try:
        import json

        path = _failure_record_path(repo_root, session_id)
        if path is None:
            return False
        if _failure_record_authorizes(repo_root, session_id):
            return True
        pending = False
        if path.is_file() and time.time() - path.stat().st_mtime <= _UNREACHABLE_CONFIRM_WINDOW_S:
            record = json.loads(path.read_text(encoding="utf-8"))
            pending = isinstance(record, dict) and record.get("halted") == _UNREACHABLE_PENDING
        if pending:
            return record_engine_failure(repo_root, session_id, "ipc_unreachable", detail)
        record_engine_failure(repo_root, session_id, _UNREACHABLE_PENDING, detail)
        return False
    except Exception:
        return False


def _failure_record_authorizes(repo_root, session_id: str) -> bool:
    import json

    path = _failure_record_path(repo_root, session_id)
    if path is None or not path.is_file():
        return False
    if time.time() - path.stat().st_mtime > _FAILURE_RECORD_TTL_S:
        return False
    record = json.loads(path.read_text(encoding="utf-8"))
    return (
        isinstance(record, dict)
        and record.get("session_id") == session_id
        and (record.get("halted") in GENUINE_ENGINE_FAILURE_HALTS
             or record.get("authorized_recovery") == _RECOVERY_DIRECT_HAND_WORK)
    )


def _run_failure_authorizes(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
    from coordinator_core.ops.workflow_fire import fire

    marker = halted_run._read(record_dir(root, run_id))
    if isinstance(marker, dict) and marker.get("status") == "halted" and (
        marker.get("halted") in GENUINE_ENGINE_FAILURE_HALTS
        or marker.get("authorized_recovery") == _RECOVERY_DIRECT_HAND_WORK
    ):
        return True
    fire_id = (read_run_stage(root, run_id) or {}).get("fire_id")
    if isinstance(fire_id, str):
        record = fire._read_record(fire._record_path(fire._registry_dir(str(root)), fire_id))
        if isinstance(record, dict) and record.get("outcome") == "failed" and record.get("engine_failure") is True:
            return True
    return False


def terminal_engine_failure_recovery_authorized(repo_root, session_id: str) -> bool:
    """True only when ``session_id`` has no live run on ``repo_root`` and its engine run ended in
    the engine's own failure: a bound run whose ``halted.json`` kind is in
    ``GENUINE_ENGINE_FAILURE_HALTS`` (or carries ``authorized_recovery: direct_hand_work``), a failed
    fire record marked ``engine_failure``, or a ``record_engine_failure`` record for a failure
    that left no run. Empty ids, a live run, an unreadable record or any exception is False.
    Zero spawns."""
    try:
        if not repo_root or not session_id:
            return False
        root = Path(repo_root)
        from coordinator_core import warp_live

        if warp_live.live_run_for_session(root, session_id) is not None:
            return False
        if native_live_run_ids(root, session_id):
            return False
        if _failure_record_authorizes(root, session_id):
            return True
        bound = native_session_route_phase(root, session_id)
        run_id = getattr(bound, "run_id", None)
        return bool(run_id) and _run_failure_authorizes(root, run_id)
    except Exception:
        return False
