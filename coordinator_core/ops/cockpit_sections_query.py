"""
coordinator_core.ops.cockpit_sections_query -- "sizings.summary" and "workflow_runs.list".

Purpose: the production caller of the sizings and workflow_runs section porters. The
artifact.emit aggregate is gone (DR-351), so a section reaches a consumer only through a
registered query op; this is the handoff.columns shape. Each handler builds the EmitContext
via resolvers.resolve_context and returns the rows of the section's own collect() -- no
projection lives here.

Both ops serve newest first. A run row whose ``scope`` is ``machine`` belongs to no repo; those
follow the repo's own runs, so the cap never drops a repo run in favour of one.

Row shapes are the SizingSummary and WorkflowRun contract entities. Malformed records are
omitted from ``records`` and counted in ``malformed`` (path + reason only).

Absent ``repo_root`` -> well-formed empty payload, no raise.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.emit import resolvers
from coordinator_core.ops.emit.sections import sizings, workflow_runs
from coordinator_core.ops.fleet._common import main_worktree_root

_LOG = logging.getLogger(__name__)

#: Most ``records`` (and ``malformed`` rows) one reply carries; a longer list adds ``records_total`` (``malformed_total`` for the malformed rows).
#: Sizings past the cap are counted, not read: ``malformed`` names only those met among the newest.
RECORDS_LIMIT = 200


def _serve(
    op: str,
    collect: Callable,
    repo_root: Optional[Path],
) -> dict:
    if repo_root is None:
        _LOG.warning("%s: repo_root absent -- returning empty payload", op)
        return {"records": [], "malformed": []}
    ctx = resolvers.resolve_context(main_worktree_root(repo_root))
    records, malformed, total = collect(ctx)
    payload: dict = {
        "records": records[:RECORDS_LIMIT],
        "malformed": [{"path": m["path"], "reason": m["reason"]} for m in malformed[:RECORDS_LIMIT]],
    }
    if total > RECORDS_LIMIT:
        payload["records_total"] = total
    if len(malformed) > RECORDS_LIMIT:
        payload["malformed_total"] = len(malformed)
    return payload


def _newest_sizings(ctx) -> tuple[list[dict], list[dict], int]:
    return sizings.newest(ctx, RECORDS_LIMIT)


def _newest_runs(ctx) -> tuple[list[dict], list[dict], int]:
    records, malformed = workflow_runs.collect(ctx)
    return workflow_runs.newest_first(records), malformed, len(records)


@register_op("sizings.summary")
def _sizings_summary(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Return ``{"records": [SizingSummary rows], "malformed": [{path, reason}]}``, newest first."""
    return _serve("sizings.summary", _newest_sizings, repo_root)


@register_op("workflow_runs.list")
def _workflow_runs_list(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Return ``{"records": [WorkflowRun rows], "malformed": [{path, reason}]}``, newest first."""
    return _serve("workflow_runs.list", _newest_runs, repo_root)
