"""The step a falsifier job runs when its command ends: close the run again with the stored result.

Invariants: only a current pass restores a held `met`; an indeterminate result never stamps and never
starts another job; `settle` records its outcome on the job and never raises.
"""

from __future__ import annotations

import copy
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit import engine_falsifier, falsifier_job, run_close

_LEG_POLL_S = 0.5
#: Times a result found stale at settle may start another job.
_MAX_RESTARTS = 2


def settle(root: Path, run_id: str, job: dict) -> None:
    """`then` step of `falsifier_job.main` for a run; writes `settled` on the job file."""
    try:
        outcome = _settle(Path(root), run_id, job)
    except Exception as exc:  # noqa: BLE001 -- recorded, never raised into the job
        outcome = f"settle failed: {type(exc).__name__}: {exc}"
    try:
        falsifier_job.amend(Path(job["job_dir"]), job["token"], {"settled": outcome})
    except Exception:  # noqa: BLE001 -- the outcome note is advisory
        pass


def _await_legs(root: Path, stem: str) -> dict:
    """The close-job record once no leg is `queued`; a leg past the record's deadline no longer counts."""
    while True:
        record = run_close._load(root, stem) or {}
        legs = record.get("legs")
        if not isinstance(legs, dict):
            return record
        resolved = run_close._resolve(record, stem, datetime.now().astimezone())
        if not any(r.status == "queued" for r in resolved.values()):
            return record
        time.sleep(_LEG_POLL_S)


def _engine_pending(criterion: object) -> bool:
    if not isinstance(criterion, dict) or criterion.get("status") != "indeterminate":
        return False
    falsifier = criterion.get("falsifier")
    engine = falsifier.get("engine_run") if isinstance(falsifier, dict) else None
    return isinstance(engine, dict) and bool(engine.get("pending"))


def _with_engine_run(criterion: dict, engine: dict) -> dict:
    out = copy.deepcopy(criterion)
    held = out.get("falsifier")
    out["falsifier"] = {**(held if isinstance(held, dict) else {}), "engine_run": dict(engine)}
    return out


def _record_indeterminate(root: Path, stem: str, record: dict, engine: dict) -> None:
    criterion = record.get("criterion")
    if isinstance(criterion, dict):
        run_close.amend_close_job(root, stem, criterion=_with_engine_run(criterion, engine))
    else:
        run_close.amend_close_job(root, stem, inputs={"engine_run": engine})


def _rejudge(root: Path, plan_rel: str, record: dict, held: dict) -> str:
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
    from coordinator_core.ops.dispatch_emit.reverify_delivery import record_criterion_rejudge

    text = (root / plan_rel).read_text(encoding="utf-8").replace("\r\n", "\n")
    split = split_frontmatter(text)
    plan_id = read_fm_field_unquoted(split.fm_text, "plan_id") if split else None
    base = record.get("run_base_sha")
    return record_criterion_rejudge(
        repo_root=root, plan_id=plan_id, head_sha=record.get("terminal_sha") or "",
        criterion=copy.deepcopy(held), session_id=record.get("session_id") or "",
        run_base_sha=base if isinstance(base, str) else None, plan_path=plan_rel,
    )


def _ledger_met(held: dict) -> Optional[str]:
    rows = held.get("register_rows")
    ids = [str(r["id"]) for r in rows if isinstance(r, dict) and r.get("id")] if isinstance(rows, list) else []
    return "met: " + ", ".join(ids) if ids else None


def _settle(root: Path, run_id: str, job: dict) -> str:
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.ops.dispatch_emit import close_without_script, terminal_commit

    stem = run_close.resolve_close_job_stem(root, run_id)
    if stem is None:
        return "no close-job record; the result waits for the next close"
    record = _await_legs(root, stem)
    plan_rel = record.get("plan_rel")
    if not isinstance(plan_rel, str) or not plan_rel:
        return "the close-job record names no plan"

    engine = {**engine_falsifier.job_result(job, job.get("kind")), "how": job.get("how")}
    if engine["status"] == "indeterminate":
        engine["next"] = engine_falsifier.hand_close_next(plan_rel)
        _record_indeterminate(root, stem, record, engine)
        return f"indeterminate: {engine['reason']}"

    held_doc = engine_falsifier.read_held(root, run_id)
    paths = falsifier_job.declared_paths(root, run_id, plan_rel)
    stale = falsifier_job.stale_reason(root, job, job.get("how"), paths)
    if stale:
        restarts = int(held_doc.get("restarts") or 0)
        if restarts >= _MAX_RESTARTS:
            engine.update(
                status="indeterminate", reason=f"{stale}; restarted {restarts} times already",
                next=engine_falsifier.hand_close_next(plan_rel),
            )
            _record_indeterminate(root, stem, record, engine)
            return f"indeterminate: {engine['reason']}"
        engine_falsifier.write_held(root, run_id, {**held_doc, "restarts": restarts + 1})

    criterion = record.get("criterion")
    held = held_doc.get("held_criterion")
    held = held if isinstance(held, dict) and held.get("status") == "met" else None
    passed = engine["status"] == "pass" and not stale
    text = (root / plan_rel).read_text(encoding="utf-8")
    unguided_xs = terminal_commit._close_kind(text) == ("xs-s-run", False)

    if unguided_xs:
        if passed and held:
            run_close.amend_close_job(root, stem, criterion=_with_engine_run(held, engine))
    elif not isinstance(criterion, dict):
        if stale:
            engine = engine_falsifier.apply_engine_verdict(root, run_id, plan_rel, {"criterion": {}}, False)
            run_close.amend_close_job(root, stem, inputs={"engine_run": engine})
            return f"stale: {stale}"
        inputs: dict = {"engine_run": engine}
        if passed and held:
            _rejudge(root, plan_rel, record, held)
            met = _ledger_met(held)
            if met:
                inputs["ledger_met"] = met
        run_close.amend_close_job(root, stem, inputs=inputs)
        close_without_script._requeue_background(root, resolve_git_common_dir(root), stem)
        return f"{engine['status']}: background legs requeued"
    elif passed and held and _engine_pending(criterion):
        _rejudge(root, plan_rel, record, held)

    reply = terminal_commit._handler(
        {"plan_path": plan_rel, "run_id": stem, "session_id": record.get("session_id")},
        repo_root=resolve_git_common_dir(root),
    )
    if reply.get("error"):
        return f"close refused: {reply['error']}"
    return f"{engine['status']}: closed, plan {reply.get('plan_status')}"
