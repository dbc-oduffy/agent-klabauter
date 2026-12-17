"""`dispatch.acceptance_em_receipts`: read-only op naming the plan rows whose acceptance command an EM ran green after the run's last declared write."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root

ACCEPTANCE_EM_RECEIPTS_OP = "dispatch.acceptance_em_receipts"


def _err(message: str) -> dict:
    return {"error": f"{ACCEPTANCE_EM_RECEIPTS_OP}: {message}", "credits": {}}


def acceptance_em_receipts(params: dict, root: Path) -> dict:
    """`{credits: {row_id: {exit: 0, recorded_at, command}}, last_write_at}` for `params` `run_id`, `plan`
    (repo-relative plan path) and `rows` (`[{row_id, command}]`). Credits nothing (`last_write_at` None)
    when the run declares no writes or none exist on disk; the crediting predicate is
    `acceptance_gate.em_receipt_credits`."""
    run_id, plan, rows = params.get("run_id"), params.get("plan"), params.get("rows")
    if not isinstance(run_id, str) or not run_id or not isinstance(plan, str) or not plan or not isinstance(rows, list):
        return _err("params.run_id (str), params.plan (str) and params.rows (list) are required")
    plan_file = (root / plan).resolve()
    if not plan_file.is_relative_to(root.resolve()):
        return _err("params.plan must stay under the repo root")

    from coordinator_core.ops.dispatch_emit.acceptance_gate import em_receipt_credits
    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import last_edit_at
    from coordinator_core.ops.dispatch_emit.measured_rev import manifest_declared_paths
    from coordinator_core.ops.plan_tasks_mutate import read_row_evidence

    try:
        declared = manifest_declared_paths(root, run_id)
    except ValueError as exc:
        return _err(str(exc))
    last_write: Optional[Any] = last_edit_at(root, declared) if declared else None
    if last_write is None:
        return {"credits": {}, "last_write_at": None}
    evidence = read_row_evidence(plan_file)
    return {
        "credits": em_receipt_credits(rows, evidence, last_write),
        "last_write_at": last_write.isoformat().replace("+00:00", "Z"),
    }


@register_op(ACCEPTANCE_EM_RECEIPTS_OP)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.acceptance_em_receipts" handler: `acceptance_em_receipts` over the worktree root."""
    if repo_root is None:
        return _err("repo_root is required")
    # Trap: the engine keys this op `common_dir`, so repo_root arrives as `<repo>/.git`, not the worktree.
    try:
        root = main_worktree_root(Path(repo_root))
    except ValueError as exc:
        return _err(str(exc))
    return acceptance_em_receipts(params, root)
