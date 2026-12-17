"""``dispatch.land_halted_run``: lands a halted run whose scoped tests pass, as one op.

Params: ``run_id`` (required: the halted run), ``session_id`` (optional UUID, handed to the landing record).
Order: the run must hold a standing halt marker; its ``test-leg.json`` must be green and fresh against the
working-tree blobs of every withheld path (``stamp_green_leg``'s ``tested_blobs``), else the op starts the run's
scoped leg detached (``dispatch_test_leg._detached_reply``, never inline) and refuses ``test-leg-started`` with the
``job_id`` (a red ended leg refuses ``test-leg-red`` naming its failures; a run with no manifest, run base or targets
refuses naming the hand command that measures the tests); the withheld paths are then committed by ``land_remainder.land`` (its refusal
is returned verbatim) and the landing is recorded through ``record_halted_run_landed``'s handler with the commit sha.
The op writes no commit path and no marker of its own; a refusal leaves the run halted and refirable. A commit that
landed but could not be recorded replies ``ok: false`` with ``landed_sha`` and the record op's refusal.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.land_halted_run"
TEST_LEG_FILE = "test-leg.json"
REFUSED_NOT_HALTED = "not-halted"
REFUSED_NO_FRESH_GREEN_LEG = "no-fresh-green-leg"
REFUSED_NOT_RECORDED = "landed-not-recorded"
REFUSED_TEST_LEG_STARTED = "test-leg-started"
REFUSED_TEST_LEG_RED = "test-leg-red"
REFUSED_TEST_LEG_UNSTARTED = "test-leg-not-started"


def _refuse(code: str, error: str, **extra: object) -> dict:
    return {"ok": False, "landed": False, "refused": code, "error": error, **extra}


def _hand_command(root: Path, run_dir: Path) -> str:
    """The command that measures the run's scoped tests and records `test-leg.json` (`dispatch.test_leg`'s writer)."""
    from coordinator_core.ops import dispatch_test_leg as dtl

    manifest = run_dir / "manifest.json"
    targets = dtl._plan_test_targets(manifest, root) if manifest.is_file() else []
    rel = manifest.relative_to(root).as_posix() if manifest.is_file() else "<run>/manifest.json"
    return (f"{dtl._measure_command(targets)}; then record it with `coordinator-invoke dispatch.test_leg "
            f"'{{\"plan_path\":\"{rel}\",\"run_base_sha\":\"<run base sha>\"}}'`")


def _stale_reason(root: Path, run_dir: Path, withheld: "list[str]") -> Optional[str]:
    """Why `run_dir`'s `test-leg.json` does not vouch for `withheld`, or None when it is green and fresh."""
    from coordinator_core.git import commit
    from coordinator_core.ops.dispatch_emit import ledger_test_freshness as fresh

    try:
        record = json.loads((run_dir / TEST_LEG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"no readable {TEST_LEG_FILE} in the run's record dir"
    if not fresh._green_record(record):
        return f"{TEST_LEG_FILE} is not a green leg (status, tests_run or failing)"
    blobs = record.get("tested_blobs")
    if not isinstance(blobs, dict) or not blobs:
        return f"{TEST_LEG_FILE} carries no tested_blobs"
    drifted = []
    for rel in withheld:
        if not (root / rel).is_file():
            continue
        # invariant: the scoped leg stamps code only, so an unstamped docs/ or state/ record is not test drift.
        if rel not in blobs and rel.replace("\\", "/").startswith(("docs/", "state/")):
            continue
        if blobs.get(rel) != commit.checkin_blob_sha(root, rel):
            drifted.append(rel)
    return ("the tested blobs differ from the working tree (or were never tested): " + ", ".join(drifted)) if drifted else None


def _red_reason(root: Path, run_dir: Path, withheld: "list[str]") -> Optional[str]:
    """The failures an ended scoped leg recorded against the current tree, or None when no ended red record covers it.

    A red record carries no `tested_blobs`, so it covers the tree only while no withheld file is newer than the
    record's `measured_at`."""
    from datetime import datetime

    from coordinator_core.ops import test_leg_job
    from coordinator_core.ops.dispatch_emit import ledger_test_freshness as fresh

    manifest = run_dir / "manifest.json"
    if test_leg_job.journaled_verdict(manifest, root) is None:
        return None
    try:
        record = json.loads((run_dir / TEST_LEG_FILE).read_text(encoding="utf-8"))
        measured = datetime.fromisoformat(str(record["measured_at"])).timestamp()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(record, dict) or fresh._green_record(record):
        return None
    for rel in withheld:
        try:
            if (root / rel).stat().st_mtime > measured:
                return None
        except OSError:
            continue
    failing = record.get("failing")
    names = [str(f.get("nodeid", f.get("id")) if isinstance(f, dict) else f) for f in failing] if isinstance(failing, list) else []
    return "the scoped leg ended red" + (": " + ", ".join(names) if names else f" (status {record.get('status_after', record.get('status'))}, tests_run {record.get('tests_run')})")


def _scoped_leg_reply(root: Path, run_dir: Path, marker: dict, run_id: str, withheld: "list[str]") -> Optional[dict]:
    """Starts the run's scoped test leg detached against the working-tree withheld blobs and replies it, never measuring inline.

    None when the run cannot name a leg (no manifest, no run base, no test targets): the caller then refuses with the
    hand command. An ended red leg over the current tree refuses naming its failures; a live leg replies
    `test-leg-running`; otherwise the job is spawned and the reply is `test-leg-started` with its `job_id`."""
    from coordinator_core.ops import dispatch_test_leg as dtl
    from coordinator_core.ops.dispatch_emit import halted_run

    manifest = run_dir / "manifest.json"
    sha = halted_run.halted_run_base(run_dir) or marker.get(halted_run.HALT_RUN_BASE_FIELD)
    if not manifest.is_file() or not isinstance(sha, str) or not sha:
        return None
    try:
        targets = dtl._plan_test_targets(manifest, root)
        if not targets:
            return None
        red = _red_reason(root, run_dir, withheld)
        if red:
            return _refuse(REFUSED_TEST_LEG_RED, f"{run_id}: {red}; fix the failures, then re-call {OP_NAME}")
        reply = dtl._detached_reply(manifest, root, dtl._plan_id(manifest), sha, targets)
    except Exception as exc:  # noqa: BLE001 -- a non-ok path never raises
        return _refuse(REFUSED_TEST_LEG_UNSTARTED, f"{run_id}: could not start the scoped test leg ({type(exc).__name__}: {exc}); measure it: {_hand_command(root, run_dir)}")
    status = reply.get("status", REFUSED_TEST_LEG_STARTED)
    return _refuse(
        status, f"{run_id}: the scoped test leg is {'running' if status == 'test-leg-running' else 'started'} "
        f"(job {reply.get('job_id')}); re-call {OP_NAME} once it ends",
        job_id=reply.get("job_id"), receipt_path=reply.get("receipt_path"),
    )


def land(root: Path, params: dict) -> dict:
    """The op body against worktree ``root``."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, land_remainder
    from coordinator_core.ops.dispatch_emit import land_remainder_writeset as writeset
    from coordinator_core.ops.dispatch_emit import halted_run_landed

    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _refuse("run-id-unsafe", f"{OP_NAME} requires a safe string run_id")
    try:
        run_dir = ask_contract.record_dir(root, run_id)
        marker = halted_run.read_strict_run(run_dir)
    except (ValueError, halted_run.UnreadableHaltRecord) as exc:
        return _refuse(REFUSED_NOT_HALTED, f"{run_id}: halt marker unreadable ({exc}); nothing landed")
    if marker is None or marker.get("status") != halted_run.STATUS_HALTED:
        status = marker.get("status") if isinstance(marker, dict) else None
        return _refuse(REFUSED_NOT_HALTED, f"{run_id} is not halted (marker status: {status}); only a halted run lands here")
    try:
        withheld, _omitted = writeset.dirty_declared(root, run_id)
    except (ValueError, writeset.DirtyWriteSetError) as exc:
        return _refuse("dirty-check-failed", str(exc))
    problem = _stale_reason(root, run_dir, withheld)
    if problem:
        started = _scoped_leg_reply(root, run_dir, marker, run_id, withheld)
        if started is not None:
            return started
        return _refuse(REFUSED_NO_FRESH_GREEN_LEG, f"{run_id}: {problem}; measure it: {_hand_command(root, run_dir)}")
    landed = land_remainder.land(root, {"run_id": run_id})
    if not landed.get("landed") or not landed.get("sha"):
        return {"ok": False, **landed}
    record = {"run_id": run_id, "sha": landed["sha"]}
    sid = params.get("session_id")
    if isinstance(sid, str) and sid:
        record["session_id"] = sid
    recorded = halted_run_landed._handler(record, root)
    if not recorded.get("ok"):
        return _refuse(
            REFUSED_NOT_RECORDED,
            f"{run_id}: committed at {landed['sha']} but not recorded landed: {recorded.get('error')}; "
            f"run dispatch.record_halted_run_landed with that sha",
            landed_sha=landed["sha"], paths=landed.get("paths"),
        )
    return {
        "ok": True, "landed": True, "run_id": run_id, "sha": landed["sha"], "paths": landed.get("paths"),
        "landed_chunks": landed.get("landed_chunks"), "recorded": recorded.get("recorded"),
    }


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """``dispatch.land_halted_run``: params ``run_id`` (required), ``session_id`` (optional); lands a halted run
    whose scoped ``test-leg.json`` is green and fresh, then records it landed."""
    if repo_root is None:
        return _refuse("no-repo-root", f"{OP_NAME} requires a common_dir-keyed dispatch; repo_root was not supplied")
    from coordinator_core.git.call_io_scope import call_io_scope
    from coordinator_core.lifecycle import main_worktree_root

    with call_io_scope():
        return land(main_worktree_root(repo_root), params if isinstance(params, dict) else {})
