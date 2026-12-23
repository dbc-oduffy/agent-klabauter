"""ledger.post_serve_verdict: discharge or reopen a `post_landing` register row owed on a landed sha.

The only writer that marks a `post_landing` row met. The row edit runs under the register's locked write
(`requirements_ledger._mutate_register`); a refusal writes nothing. After the register write, the row's
`<row>-post-land-proof` owed-leg record is stamped discharged so it stops listing as open.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops import requirement_register as rr
from coordinator_core.ops.dispatch_emit import owed_leg_queue
from coordinator_core.ops.dispatch_emit.request_validation import Field, validate_params

POST_SERVE_MET_BY_PREFIX = "post-serve:"
VERDICTS = (rr.POST_SERVE_DISCHARGED, rr.POST_SERVE_REOPENED)

_PARAMS = (
    Field("sizing", "nonempty_str", required=True),
    Field("row_id", "nonempty_str", required=True),
    Field("verdict", "nonempty_str", required=True),
    Field("sha", "nonempty_str", required=True),
    Field("evidence", "nonempty_str", required=True),
)


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _served_commit(root: Path, sha: str, landed: object) -> Optional[str]:
    """Full sha of the commit `sha` names when it is, or descends from, the `landed` one; else None."""
    from coordinator_core.git.run import run_git

    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha) or not isinstance(landed, str) or not landed:
        return None
    named = run_git(["rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"], cwd=str(root))
    if not named.ok:
        return None
    full = named.stdout.strip()
    held = run_git(["merge-base", "--is-ancestor", landed, full], cwd=str(root))
    return full if held.returncode == 0 else None


def _apply_verdict(
    rows: list[dict], row_id: str, verdict: str, sha: str, evidence: str, landed: Optional[str] = None,
) -> list[dict]:
    """`rows` with the verdict applied to row `row_id`; MutateAbort (nothing written) when the row is
    missing, is not `post_landing`, has no owed record, or owes another sha than the `landed` one checked."""
    from coordinator_core.locked_write import MutateAbort

    target = next((r for r in rows if r.get(rr.ROW_ID) == row_id), None)
    if target is None:
        raise MutateAbort(f"ledger.post_serve_verdict: no register row {row_id!r}")
    if not rr.is_post_landing(target):
        raise MutateAbort(f"ledger.post_serve_verdict: row {row_id!r} is not a post_landing row")
    if not isinstance(target.get(rr.ROW_OWED), dict):
        raise MutateAbort(f"ledger.post_serve_verdict: row {row_id!r} has no owed landing to discharge or reopen")
    if landed is not None and target[rr.ROW_OWED].get(rr.OWED_SHA) != landed:
        raise MutateAbort(f"ledger.post_serve_verdict: row {row_id!r} was landed again meanwhile; send the verdict again")
    target[rr.ROW_POST_SERVE] = {
        rr.POST_SERVE_VERDICT: verdict,
        rr.POST_SERVE_SHA: sha,
        rr.POST_SERVE_EVIDENCE: evidence,
        rr.POST_SERVE_AT: _now(),
    }
    target.pop(rr.ROW_OWED, None)
    if verdict == rr.POST_SERVE_DISCHARGED:
        target[rr.ROW_STATUS] = rr.STATUS_MET
        met_by = [m for m in target.get(rr.ROW_MET_BY) or [] if isinstance(m, str)]
        ref = f"{POST_SERVE_MET_BY_PREFIX}{sha}"
        target[rr.ROW_MET_BY] = met_by + ([ref] if ref not in met_by else [])
    else:
        target[rr.ROW_STATUS] = rr.STATUS_OPEN
    return rows


@register_op("ledger.post_serve_verdict")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "ledger.post_serve_verdict": params `sizing` (str, repo-relative sizing path), `row_id` (str,
    a `post_landing` register row with an owed landing), `verdict` ("discharged" | "reopened"), `sha` (str,
    the served sha: the landed commit the row owes, or a descendant) and `evidence` (non-empty str). `discharged` marks the row met with
    `met_by += "post-serve:<sha>"`; `reopened` sets it open; both record `post_serve {verdict, sha,
    evidence, at}`, drop `owed`, and close the row's `<row>-post-land-proof` owed-leg record. A row that is
    not `post_landing` or has no owed landing, or a `sha` without the landed commit, refuses with nothing written. Replies `{status, row_id, sha}`
    (status the verdict), or `{"error": str}`."""
    if repo_root is None:
        return {"error": "ledger.post_serve_verdict requires repo_root"}
    refusal = validate_params("ledger.post_serve_verdict", params, _PARAMS, strict=True)
    if refusal is not None:
        return refusal
    verdict = params["verdict"]
    if verdict not in VERDICTS:
        return {"error": f"ledger.post_serve_verdict: verdict must be one of {list(VERDICTS)}, got {verdict!r}"}
    evidence = params["evidence"].strip()
    if not evidence:
        return {"error": "ledger.post_serve_verdict: evidence must be non-empty"}
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    root = main_worktree_root(Path(repo_root))
    sizing_rel = params["sizing"].replace("\\", "/")
    sha = params["sha"].strip()
    row_id = params["row_id"]
    try:
        register = rr.read_register((root / sizing_rel).read_text(encoding="utf-8")).rows
    except (OSError, ValueError):
        register = []
    owed = next((r.get(rr.ROW_OWED) for r in register if r.get(rr.ROW_ID) == row_id), None)
    landed = owed.get(rr.OWED_SHA) if isinstance(owed, dict) else None
    if landed is not None:
        served = _served_commit(root, sha, landed)
        if served is None:
            return {"error": f"ledger.post_serve_verdict: {sha!r} is not a commit that contains the landed {landed}"}
        sha = served
    try:
        rl._mutate_register(root, sizing_rel, lambda rows: _apply_verdict(rows, row_id, verdict, sha, evidence, landed))
    except rl.LedgerRefused as exc:
        return {"error": str(exc)}
    owed_leg_queue.discharge_post_land_leg(
        root, f"{row_id}-post-land-proof", sizing_rel, discharged_by=f"post-serve {verdict}", sha=sha, at=_now()
    )
    return {"status": verdict, "row_id": row_id, "sha": sha}
