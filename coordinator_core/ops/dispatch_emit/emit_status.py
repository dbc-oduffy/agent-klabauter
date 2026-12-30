"""``dispatch.emit_status``: whether the post-mint emit of one run is live, dead with a refusal, or done.

Params: ``{run_id: str}``. Reply: ``{ok, run_id, state, pid, age_s, refusal, recovery}``; a bad run id or a call with no
repo root replies ``ok: false``, ``state: null`` and a one-line ``refusal``. ``state`` is the first match of:
``live`` (the run's emit liveness record is held by a live pid; ``pid`` is null for a fresh record still being
written, ``age_s`` is the record's age; or a live fire executes the run's ``resume-script.workflow.mjs``, in which
case the reply also carries ``holder: "resume"`` and the repo-relative ``script_path``, and no recorded refusal
makes it dead), ``script-ready`` (the run script is on disk), ``dead-with-refusal`` (a recorded
``emit-failed`` refusal, or a liveness record whose pid is gone; ``refusal`` is the recorded text, else the dead-emit
text, and ``recovery`` names the exact commands), ``none`` (no record, script or refusal). ``pid`` and ``age_s`` come
from the liveness record while it exists, else null. Reads only: no record is removed and no refusal is recorded.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import emit_failure, minted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

OP_NAME = minted_run.EMIT_STATUS_OP
STATE_LIVE = "live"
STATE_SCRIPT_READY = "script-ready"
STATE_DEAD = "dead-with-refusal"
STATE_NONE = "none"
STATES = (STATE_LIVE, STATE_SCRIPT_READY, STATE_DEAD, STATE_NONE)
HOLDER_RESUME = "resume"
REFUSAL_BAD_PARAMS = "bad-params"
REFUSAL_NO_REPO = "no-repo-root"


def _reply(run_id: str, state: Optional[str], *, pid: object = None, age_s: Optional[float] = None,
           refusal: Optional[str] = None, recovery: Optional[str] = None, ok: bool = True) -> dict:
    return {"ok": ok, "run_id": run_id, "state": state, "pid": pid, "age_s": age_s, "refusal": refusal, "recovery": recovery}


ABANDONED_ACCEPTED = minted_run.ABANDONMENT_ACCEPTED
ABANDONED_DEFERRED = minted_run.ABANDONMENT_DEFERRED


def abandonment_view(root: Path, run_id: str) -> Optional[dict]:
    """The abandonment record of ``run_id``, read only: ``{"abandonment": "deferred", "witness", "remedy"}`` while a
    deferred reap still has its live witness, ``{"abandonment": "accepted"}`` once the run is retired (tracked outcome
    ``abandoned`` or a final ``abandoned`` halt marker, no live witness; a run only found dead can restart), else None. Never raises."""
    try:
        marker = minted_run.read_deferred_abandon(root, run_id)
        if marker is not None:
            witness = minted_run._positive_liveness(
                root, run_id, {"reason": "live-workflow"} if minted_run._stage_live(root, run_id) else None
            )
            if witness is not None:
                return {"abandonment": ABANDONED_DEFERRED, "witness": witness,
                        "remedy": minted_run.deferred_abandon_remedy(run_id, witness)}
        from coordinator_core.ops.dispatch_emit import halted_run, run_artifacts
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        if run_artifacts.read_tracked_outcome(root, run_id).get("state") == "abandoned":
            return {"abandonment": ABANDONED_ACCEPTED}
        halted = halted_run.read_strict(record_dir(root, run_id))
        if isinstance(halted, dict) and halted_run.abandon_is_final(halted.get("halted"), halted.get("reason")):
            return {"abandonment": ABANDONED_ACCEPTED}
    except Exception:  # noqa: BLE001 - an unreadable record is no abandonment
        return None
    return None


def emit_status(root: Path, run_id: str) -> dict:
    """The emit state of ``run_id`` under ``root`` (see the module docstring); writes nothing.

    An accepted abandonment replies state ``none`` with no refusal or recovery; a deferred one carries
    ``abandonment: "deferred"`` and its ``remedy`` beside the state."""
    view = abandonment_view(root, run_id)
    if view is not None and view["abandonment"] == ABANDONED_ACCEPTED:
        return _reply(run_id, STATE_NONE)
    reply = _emit_state(root, run_id)
    return {**reply, **view} if view is not None else reply


def _emit_state(root: Path, run_id: str) -> dict:
    path = minted_run._emit_record_path(root, run_id)
    record = minted_run._read_emit_record(path) if path is not None else None
    pid = record.get("pid") if record else None
    age_s: Optional[float] = None
    if record is not None and path is not None:
        try:
            age_s = round(max(0.0, time.time() - path.stat().st_mtime), 1)
        except OSError:
            age_s = None
    if minted_run._holder_live(record):
        return _reply(run_id, STATE_LIVE, pid=pid, age_s=age_s)
    resume = minted_run.live_resume_holder(root, run_id)
    if resume is not None:
        return {**_reply(run_id, STATE_LIVE, pid=resume["pid"]), "script_path": resume["script_path"], "holder": HOLDER_RESUME}
    if (root / RUN_DIR_ROOT / f"{run_id}{RUN_SCRIPT_SUFFIX}").is_file():
        return _reply(run_id, STATE_SCRIPT_READY)
    recorded = emit_failure.read(root, run_id)
    if recorded is not None or record is not None:
        refusal = recorded or minted_run.dead_emit_refusal(run_id, pid, record)
        return _reply(run_id, STATE_DEAD, pid=pid, age_s=age_s, refusal=refusal, recovery=minted_run.dead_emit_recovery(run_id))
    return _reply(run_id, STATE_NONE)


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.emit_status": the liveness state of one run's emit, read-only."""
    p = params if isinstance(params, dict) else {}
    run_id = p.get("run_id")
    shown = run_id if isinstance(run_id, str) else ""
    if repo_root is None:
        return _reply(shown, None, ok=False, refusal=f"{REFUSAL_NO_REPO}: {OP_NAME} requires repo_root")
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _reply(shown, None, ok=False, refusal=f'{REFUSAL_BAD_PARAMS}: run_id must be a run id; pass {{"run_id": "<id>"}}')
    # Trap: the engine keys this op `common_dir`, so repo_root arrives as `<repo>/.git`, not the worktree root.
    return emit_status(main_worktree_root(Path(repo_root)), run_id)
