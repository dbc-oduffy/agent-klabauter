"""
coordinator_core.ops.warm_request_status — JSON-RPC "warm.request_status" operation.

Purpose: the poll op a caller names after a MUTATING dispatch comes back
WARM_DISPATCH_INDETERMINATE (-32004). Registered on every table `ping` is on
(D5, `docs/plans/2026-09-23-warm-dispatch-reconcile.md` C4;
`coordinator_core/contract/dispatch-ack-reconcile-contract.md` § 9).

This handler runs on the cold or pool path, where no `dispatch_ack.AckStore` is
visible: the accept process's `_serve_line` answers a poll that reaches it
directly from the store (contract § 9). A fresh CLI whose own client declined the
warm door (its clone is not the configured engine root, or warm is off for it)
lands here instead, so the handler reaches the resident engine itself:

  1. dial the breadcrumb endpoint of each candidate engine root (the configured
     root first, then this clone) with the read-only poll and return the engine's
     own answer, which carries `engine_pid` and `engine_boot_ns`;
  2. no engine answers: read the durable journal beside the engine's service
     files (`<key>.outcome.json`, `.resolution.json`, `.land.json`) and answer
     from it, with `engine_pid` / `engine_boot_ns` null;
  3. neither: `unknowable(no-resident-engine)`, never `not_received` — the only
     claim a handler that saw nothing is in a position to make.

A poll executes nothing, so dialing a root other than this clone's is safe where
a mutating dispatch is not.

Self-registration: importing this module calls register_op(...) as a
side-effect, mirroring `coordinator_core.ops.ping`.

Spec backlink: docs/plans/2026-09-23-warm-dispatch-reconcile.md § C4
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op

_NO_ENGINE = {
    "state": "unknowable",
    "reason": "no-resident-engine",
    "engine_boot_ns": None,
    "engine_pid": None,
}


def _candidate_roots() -> "list[Path]":
    """Engine roots to look in: the configured root, then this clone; each once."""
    from coordinator_core.warm import client
    from coordinator_core.warm.engine_root import current_engine_clone

    roots: "list[Path]" = []
    try:
        configured = client._configured_root()
    except Exception:  # noqa: BLE001 -- discovery never fails a poll
        configured = ""
    for raw in (configured, str(current_engine_clone())):
        if not raw:
            continue
        try:
            path = Path(raw).resolve()
        except (OSError, RuntimeError):
            continue
        if path not in roots:
            roots.append(path)
    return roots


def _may_reach_shared_engine() -> bool:
    """False for test traffic without an isolated runtime base: a test never reads the box's engine."""
    from coordinator_core.warm.client import process_is_test_marked

    return not process_is_test_marked() or bool(os.environ.get("COORDINATOR_WARM_RUNTIME_BASE"))


def _dial_resident_engine(root: Path, key: str, expect_engine: Optional[dict]) -> Optional[dict]:
    """The poll answer of the engine whose breadcrumb sits under `root`, or None."""
    from coordinator_core.warm import breadcrumb, client

    crumb = breadcrumb.read_breadcrumb(root)
    if not isinstance(crumb, dict):
        return None
    pipe = crumb.get("pipe")
    if not isinstance(pipe, str) or not pipe:
        return None
    pid = crumb.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid == os.getpid():
        return None
    answer = client._reconcile_poll(pipe, breadcrumb.endpoint_token(pipe), key, expect_engine)
    if isinstance(answer, dict) and isinstance(answer.get("state"), str):
        return answer
    return None


def _test_leg_answer(journal: Any, key: str) -> Optional[dict]:
    """The answer the run's test-leg receipt gives for a dead engine's `dispatch.test_leg` intent, or None.

    None when `key` holds no such intent with a subject, its owner still runs, or the leg is still measuring.
    An ended receipt answers `finished`; no receipt (or a dead unended one) answers `not_received` with
    `test_leg.state: not_run`."""
    from coordinator_core.warm import dispatch_ack

    intent = dispatch_ack.read_pool_intent(journal, key)
    if not isinstance(intent, dict) or intent.get("method") != "dispatch.test_leg":
        return None
    subject = intent.get("subject")
    if not isinstance(subject, dict) or not isinstance(subject.get("plan_path"), str) or not subject["plan_path"]:
        return None
    if dispatch_ack._intent_owner_alive(intent):
        return None
    from coordinator_core.ops import test_leg_job

    raw_root = intent.get("repo_root")
    root = Path(raw_root) if isinstance(raw_root, str) and raw_root else Path.cwd()
    plan_file = Path(subject["plan_path"])
    if not plan_file.is_absolute():
        plan_file = root / plan_file
    outcome = test_leg_job.durable_outcome(plan_file, root)
    if outcome is None:
        return None
    base: "dict[str, Any]" = {"engine_boot_ns": None, "engine_pid": None, "test_leg": outcome}
    if outcome["state"] == "not_run":
        return {"state": dispatch_ack.STATE_NOT_RECEIVED, "outcome": dispatch_ack.OUTCOME_NOT_DISPATCHED, **base}
    return {"state": dispatch_ack.STATE_FINISHED, "outcome": dispatch_ack.OUTCOME_RESULT, **base}


def _journal_answer(root: Path, key: str) -> Optional[dict]:
    """The poll answer the durable journal under `root` supports for `key`, or None. Read-only."""
    from coordinator_core.warm import breadcrumb, dispatch_ack

    journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(root))
    finished = dispatch_ack.read_outcome(journal, key)
    if finished is not None:
        return {**finished, **{k: None for k in ("engine_boot_ns", "engine_pid")}}
    leg = _test_leg_answer(journal, key)
    if leg is not None:
        return leg
    resolution = dispatch_ack.read_resolution(journal, key)
    if resolution is not None:
        reconciled = {
            k: resolution[k]
            for k in ("verdict", "sha", "outcome", "session_id", "request_id", "params_digest")
            if resolution.get(k) is not None
        }
        verdict = resolution["verdict"]
        base: "dict[str, Any]" = {"engine_boot_ns": None, "engine_pid": None, "reconciled": reconciled}
        if verdict == dispatch_ack.RESOLUTION_LANDED:
            return {"state": dispatch_ack.STATE_FINISHED, "outcome": dispatch_ack.OUTCOME_RESULT, **base}
        if verdict == dispatch_ack.RESOLUTION_ABORTED:
            return {"state": dispatch_ack.STATE_NOT_RECEIVED, "outcome": dispatch_ack.OUTCOME_NOT_DISPATCHED, **base}
        return {**_NO_ENGINE, "reconciled": reconciled}
    land = dispatch_ack.read_land_intent(journal, key)
    if land is not None and land.get("kind") == dispatch_ack.LAND_KIND_SAFE_COMMIT:
        # No engine holds the worker probe: writer liveness is unknown, so the retry gate stays closed.
        return {
            **_NO_ENGINE,
            "land_record": {
                "verdict": dispatch_ack.LAND_VERDICT_INCONCLUSIVE,
                "phase": land.get("phase"),
                "settles_on": ["worker_end", "attributable_commit"],
                "retry": {"eligible": False, "settles_on": ["worker_end", "attributable_commit"]},
            },
        }
    if land is not None:
        answer = {**_NO_ENGINE, "land_record": {"verdict": dispatch_ack.LAND_VERDICT_UNRESOLVED, "phase": land.get("phase")}}
        intent = dispatch_ack.read_pool_intent(journal, key)
        engine_pid = intent.get("pid") if intent is not None else None
        worker_pid = dispatch_ack.claim_worker_gone(journal, key, engine_pid=engine_pid)
        if worker_pid is None:
            return answer
        finished = dispatch_ack.read_outcome(journal, key)
        if finished is not None:
            return {**finished, "engine_boot_ns": None, "engine_pid": None}
        return {
            **answer,
            "reason": dispatch_ack.REASON_WORKER_DEAD,
            "worker_alive": False,
            "worker_pid": worker_pid,
            "journaled": True,
        }
    return None


def _resident_unknowable_leg(roots: "list[Path]", key: str) -> Optional[dict]:
    """The receipt answer for a `dispatch.test_leg` key a resident engine called unknowable, from any root's journal."""
    from coordinator_core.warm import breadcrumb, dispatch_ack

    for root in roots:
        leg = _test_leg_answer(dispatch_ack.journal_dir_under(breadcrumb.svc_dir(root)), key)
        if leg is not None:
            return leg
    return None


def _unknowable(detail: str) -> dict:
    return {
        "state": "unknowable",
        "reason": "no-resident-engine",
        "detail": detail,
        "engine_boot_ns": None,
        "engine_pid": None,
    }


def _journaled_answer(key: str) -> dict:
    """The answer the engine's on-disk ack journal gives for `key`. `unknowable` carries `reason`:
    `no-resident-engine` (with `detail`) or `worker_dead`. Never raises (a guard that cannot run allows
    and says so)."""
    try:
        from coordinator_core.warm import breadcrumb, dispatch_ack
        from coordinator_core.warm.engine_root import current_engine_clone

        root = current_engine_clone()
        answer = _journal_answer(root, key)
        if answer is not None:
            return answer
        journal = dispatch_ack.journal_dir_under(breadcrumb.svc_dir(root))
        resolution = dispatch_ack.reconcile_intent(journal, key)
        if resolution is not None:
            verdict = resolution.get("verdict")
            if verdict == dispatch_ack.RESOLUTION_LANDED:
                return {"state": "finished", "outcome": "result", "reconciled": {"verdict": verdict},
                        "engine_boot_ns": None, "engine_pid": None}
            if verdict == dispatch_ack.RESOLUTION_ABORTED:
                return {"state": "not_received", "outcome": "not-dispatched", "reconciled": {"verdict": verdict},
                        "engine_boot_ns": None, "engine_pid": None}
            return _unknowable(
                f"the engine that journaled this key's intent is gone and its effect is unresolved ({verdict}); "
                "inspect the repo HEAD before re-running"
            )
        intent = dispatch_ack.read_pool_intent(journal, key)
        if intent is not None:
            pid = intent.get("pid")
            engine_pid = pid if isinstance(pid, int) and not isinstance(pid, bool) else None
            worker_pid = dispatch_ack.claim_worker_gone(journal, key, engine_pid=engine_pid)
            claim = dispatch_ack._read_claim(journal, key)
            # A worker can outlive its engine; its live claim still means the request is running.
            worker_running = worker_pid is None and claim is not None and claim[0] != engine_pid
            if worker_pid is not None or not (worker_running or dispatch_ack._intent_owner_alive(intent)):
                # The engine journals the outcome after the worker returns: read it again.
                answer = _journal_answer(root, key)
                if answer is not None:
                    return answer
                return {
                    "state": dispatch_ack.STATE_UNKNOWABLE,
                    "reason": dispatch_ack.REASON_WORKER_DEAD,
                    "worker_alive": False,
                    "worker_pid": worker_pid,
                    "journaled": True,
                    "engine_boot_ns": None,
                    "engine_pid": engine_pid,
                }
            return {"state": "executing", "journaled": True, "engine_boot_ns": None, "engine_pid": engine_pid}
        return _unknowable(f"no resident engine store and no journal record for this key under {journal}")
    except Exception as exc:  # noqa: BLE001 -- the journal read is best effort
        return _unknowable(f"no resident engine store and the ack journal could not be read: {type(exc).__name__}: {exc}")


@register_op("warm.request_status")
def _warm_request_status(params: dict, repo_root: Path | None = None) -> dict:
    """JSON-RPC "warm.request_status" handler (cold/pool path).

    Contract (dispatch-ack-reconcile-contract.md § 9): every answer carries
    `state`, `reason` (when unknowable), `engine_boot_ns` and `engine_pid`. The
    resident engine's own answer wins; the durable journal answers when no engine
    does; `unknowable(no-resident-engine)` with a `detail` naming why only when neither knows the key.
    """
    key = params.get("key") or params.get("dispatch_key")
    if not key or not isinstance(key, str):
        raise ValueError("warm.request_status requires 'key' (non-empty string)")
    claimed = params.get("expect_engine")
    expect_engine = dict(claimed) if isinstance(claimed, dict) else None
    if not _may_reach_shared_engine():
        return _journaled_answer(key)
    try:
        roots = _candidate_roots()
    except Exception:  # noqa: BLE001 -- discovery never fails a poll
        return _journaled_answer(key)
    resident_miss = None
    for root in roots:
        try:
            answer = _dial_resident_engine(root, key, expect_engine)
        except Exception:  # noqa: BLE001 -- a failed dial falls to the next root
            answer = None
        if answer is not None and answer.get("state") == "unknowable":
            try:
                leg = _resident_unknowable_leg(roots, key)
            except Exception:  # noqa: BLE001 -- an unreadable journal leaves the resident answer
                leg = None
            if leg is not None:
                return leg
        if answer is not None and answer["state"] not in ("not_received", "unknowable"):
            return answer
        if answer is not None and resident_miss is None:
            resident_miss = answer
    for root in roots:
        try:
            answer = _journal_answer(root, key)
        except Exception:  # noqa: BLE001 -- an unreadable journal is no answer
            answer = None
        if answer is not None:
            if resident_miss is not None and answer["state"] == "unknowable" and not answer.get("journaled"):
                continue
            return answer
    return resident_miss if resident_miss is not None else _journaled_answer(key)
