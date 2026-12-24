"""``dispatch.run_terminality``: read-only answer to "is this ``state/warp`` run dir done, or still owed work?".

Params: ``run_dir`` or ``run_id`` (a bare run id resolves to its record dir); ``run_dir`` is a string: repo-relative, either slash; its parent must be the warp record root
``ask_contract.RECORD_DIR_ROOT`` and it must be an existing directory).
Reply: ``{ok, run_id, terminal, resumable, reason}`` or ``{ok: false, error}``. Spawns nothing and writes only the
``halted`` stamp ``halted_run.reconcile_terminal_fire_stage`` lays over a staged/executing stage whose fire is terminal; at
most two file reads (``halted.json``, then ``run-outcome.json`` when no marker exists), and a ``halted`` marker adds
one fire-record read plus one pid probe (a registry scan only when the marker carries no ``fire_id``).
Classification: a ``halted.json`` status of ``landed`` / ``superseded`` / ``closed`` is terminal and not resumable;
``halted`` is terminal once its owning fire driver is gone (the run returned; its refire starts a new run) and
resumable only when the halt is a ``usage_limit`` one, the only halt a workflow resume can progress; a ``halted``
marker whose fire driver is still live is neither (``halt pending``), a ``parked`` one whose ``stop_after: plan`` park is live is resumable and not terminal, and one whose liveness cannot be determined
stays terminal and says so; ``resumed`` and an unreadable marker are neither. With no marker, a recorded ``objective_loop.outcome`` in ``land_run._RECORDED_EXIT_OUTCOMES`` is
terminal. Anything else, unknown statuses included, is neither terminal nor resumable: the caller keeps the dir.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.run_terminality"

_WEDGED_REASON = "resumed with no live fire; recover via dispatch.resume_paused"


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


def _reply(run_id: str, terminal: bool, resumable: bool, reason: str) -> dict:
    return {"ok": True, "run_id": run_id, "terminal": terminal, "resumable": resumable, "reason": reason}


def _resolve_run_dir(root: Path, run_dir: str) -> tuple:
    """``(path, None)`` for an existing directory directly under the warp record root, else ``(None, reason)``."""
    from coordinator_core.ops.dispatch_emit import ask_contract

    rel = PurePosixPath(run_dir.replace("\\", "/"))
    if rel.is_absolute() or ".." in rel.parts:
        return None, f"run_dir {run_dir!r} must be a repo-relative path under {ask_contract.RECORD_DIR_ROOT}"
    target = (root / rel).resolve()
    base = (root / ask_contract.RECORD_DIR_ROOT).resolve()
    if target.parent != base or target == base:
        return None, f"run_dir {run_dir!r} is not a direct child of {ask_contract.RECORD_DIR_ROOT}"
    if not target.is_dir():
        return None, f"run_dir {run_dir!r} is not a directory"
    return target, None


def _parked_after_plan(repo_root: Path, run_id: str, marker: dict) -> bool:
    """True for an unreleased `parked` halt whose marker waits on `stop_after: plan` (or whose park file is live): owed work, resumable, never terminal."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        HALT_PARKED, HALT_WAITS_ON_FIELD, STOP_AFTER_KEY, STOP_AFTER_PLAN, record_dir, stop_after_plan_live,
    )

    if marker.get("halted") != HALT_PARKED or marker.get(halted_run.HALT_RELEASED_FIELD):
        return False
    waits_on = marker.get(HALT_WAITS_ON_FIELD)
    if isinstance(waits_on, dict) and waits_on.get(STOP_AFTER_KEY) == STOP_AFTER_PLAN:
        return True
    return stop_after_plan_live(record_dir(repo_root, run_id))


def _classify_marker(repo_root: Path, run_id: str, marker: dict, *, reconcile: bool = True) -> dict:
    """The `{ok, run_id, terminal, resumable, reason}` verdict for one read `halted.json` payload: the one classifier
    behind `dispatch.run_terminality` and `blocker_check._run_end`. `reconcile=False` skips the fire-stage stamp
    write, for a read-only caller."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.halt_driver_liveness import LIVE, UNKNOWN, halt_driver_state

    status = marker.get("status")
    if status in (halted_run.STATUS_LANDED, halted_run.STATUS_SUPERSEDED, halted_run.STATUS_CLOSED):
        return _reply(run_id, True, False, f"halt marker {status}")
    if reconcile and status in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        halted_run.reconcile_terminal_fire_stage(record_dir(repo_root, run_id), repo_root)
    if status == halted_run.STATUS_HALTED:
        resumable = halted_run.halt_is_resumable(marker.get("halted"))
        if _parked_after_plan(repo_root, run_id, marker):
            return _reply(run_id, False, True, "parked after plan; resume via dispatch.resume_paused")
        if marker.get(halted_run.HALT_RELEASED_FIELD):
            return _reply(run_id, True, resumable, "halt released; refire starts a new run")
        driver = halt_driver_state(repo_root, run_id, marker)
        if driver["state"] == LIVE:
            return _reply(
                run_id, False, False,
                f"halt pending: fire {driver['fire_id']} driver still live; terminal when it exits",
            )
        if driver["state"] == UNKNOWN:
            return _reply(
                run_id, True, resumable,
                f"halted run; refire starts a new run (driver liveness unknown: {driver['reason']})",
            )
        return _reply(run_id, True, resumable, "halted run; refire starts a new run")
    if status == halted_run.STATUS_RESUMED:
        if marker.get(halted_run.STALL_CLEARED_FIELD):
            return _reply(run_id, False, False, "staged stall cleared; the run is live")
        if halted_run.resumed_marker_is_wedged(record_dir(repo_root, run_id), repo_root):
            return _reply(run_id, False, True, _WEDGED_REASON)
        return _reply(run_id, False, False, "resumed by a successor run")
    return _reply(run_id, False, False, "unrecognised halt marker status")


classify_marker = _classify_marker


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.run_terminality": classify one warp run dir as terminal, resumable or neither."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run
    from coordinator_core.ops.dispatch_emit.land_run import _RECORDED_EXIT_OUTCOMES

    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    from coordinator_core.lifecycle import main_worktree_root

    # Trap: a `show_top` request may arrive as a subdirectory of the worktree, or as its `.git`.
    try:
        origin = Path(repo_root)
        repo_root = next((d for d in (origin, *origin.parents) if (d / ".git").exists()), None) or main_worktree_root(origin)
    except ValueError as exc:
        return _refuse(f"{OP_NAME}: {exc}")
    params = params if isinstance(params, dict) else {}
    run_dir = params.get("run_dir")
    run_id_param = params.get("run_id")
    if run_dir is None and isinstance(run_id_param, str) and run_id_param.strip() and "/" not in run_id_param \
            and "\\" not in run_id_param:
        run_dir = f"{ask_contract.RECORD_DIR_ROOT}/{run_id_param.strip()}"
    if not isinstance(run_dir, str) or not run_dir.strip():
        return _refuse(f"{OP_NAME} requires a string run_dir or run_id")
    target, why = _resolve_run_dir(Path(repo_root), run_dir.strip())
    if target is None:
        return _refuse(why)
    run_id = target.name
    try:
        marker = halted_run.read_strict(target)
    except ValueError:
        return _reply(run_id, False, False, "unreadable halt marker")
    if marker is not None:
        return _classify_marker(Path(repo_root), run_id, marker)
    recorded = (ask_contract.read_run_outcome(Path(repo_root), run_id) or {}).get("objective_loop")
    outcome = recorded.get("outcome") if isinstance(recorded, dict) else None
    if outcome in _RECORDED_EXIT_OUTCOMES:
        return _reply(run_id, True, False, f"run outcome {outcome}")
    return _reply(run_id, False, False, "no halt marker or terminal outcome")
