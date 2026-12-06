"""
coordinator_core.session.engine_route_state — the session's engine-route predicate.

Purpose: answers "has this session sized or launched an engine run" without importing any
hook module's mode logic, so a hook guarding writes and a hook guarding Agent dispatch
share one predicate.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional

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
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_stage
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.ops.workflow_fire.session_runs import _owned_fire
    from coordinator_core.tui_status.session_status import SessionStatusStore

    try:
        binding = SessionStatusStore().bound_run(session_id, repo_root)
        if binding is None:
            return None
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
    from coordinator_core.ops.dispatch_emit import halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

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
    for token in run_token.live_records(repo_root):
        run_id = token["run_id"]
        if token.get("session_id") != session_id:
            continue
        script_path = token.get("script_path")
        live = _live_indexed_native_fire(
            repo_root, session_id, run_id, script_path if isinstance(script_path, str) else None,
        )
        if live:
            return RoutePhase(PHASE_IN_FLIGHT, run_id)
        if live is None:
            unknown = unknown or run_id
    if engine_run_id:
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
    return not any(t.get("session_id") == session_id for t in run_token.live_records(repo_root))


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

        cwd = payload.get("cwd") or os.getcwd()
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
