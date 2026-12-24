"""Ship the batons a landed plan owns: its per-plan baton and its roadmap baton, at the landing sha.

Purpose: a plan reaching ``landed`` leaves its batons unshipped, so a downstream ``blocked_by``
never clears. ``batons_for_plan`` finds the unshipped batons that name the plan, ``landing_sha``
reads the sha the plan's work landed at, and ``ship_landed_plan_batons`` stamps each baton shipped.

Negative-spec:
  - A baton joins on ``deliverable_id`` equality only when the plan carries a valid one; an empty
    id never matches (``HandoffRow.deliverable_id`` is ``""`` when unset). ``governing_plan``
    equality joins regardless.
  - A baton already ``shipped`` is skipped; this module never rewrites one.
  - Nothing here raises for an unreadable plan or index: the result carries the failure.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

_SHA40 = re.compile(r"[0-9a-f]{40}")
_FENCE = re.compile(r"^```yaml plan-tasks[ \t]*\n(.*?)^```", re.MULTILINE | re.DOTALL)


def _posix(rel: str) -> str:
    return str(rel).replace("\\", "/")


def batons_for_plan(root: Path, plan_rel: str) -> list[str]:
    """Repo-relative posix paths of the plan's unshipped batons, sorted.

    A baton belongs to the plan when its ``deliverable_id`` equals the plan's valid frontmatter
    ``deliverable_id`` or its ``governing_plan`` equals *plan_rel*. A plan with no valid id joins
    on ``governing_plan`` only. A baton in state ``shipped`` is left out.
    """
    from coordinator_core import baton_index
    from coordinator_core.ops.dispatch_emit.commit_request import plan_deliverable_id

    root = Path(root)
    plan_rel = _posix(plan_rel)
    try:
        text = (root / plan_rel).read_text(encoding="utf-8").replace("\r\n", "\n")
    except (OSError, UnicodeDecodeError):
        text = ""
    did = plan_deliverable_id(text) or ""
    found = []
    for rel, row in baton_index.load(root).handoffs.items():
        if row.state == "shipped":
            continue
        if (did and row.deliverable_id == did) or _posix(row.governing_plan) == plan_rel:
            found.append(_posix(rel))
    return sorted(found)


def landing_sha(root: Path, plan_text: str) -> Optional[str]:
    """The newest coded row's 40-hex ``disposition_ref`` in spine order, else the worktree HEAD sha."""
    import yaml

    shas: list[str] = []
    match = _FENCE.search(plan_text.replace("\r\n", "\n"))
    if match is not None:
        try:
            rows = yaml.safe_load(match.group(1))
        except yaml.YAMLError:
            rows = None
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("disposition") != "coded":
                continue
            ref = str(row.get("disposition_ref") or "").strip().lower()
            if _SHA40.fullmatch(ref):
                shas.append(ref)
    if shas:
        return shas[-1]
    from coordinator_core.git.ref_cas_retry import head_sha

    return head_sha(Path(root))


def ship_landed_plan_batons(
    root: Path, plan_rel: str, sha: str, *, written_paths: list[str] | None = None,
) -> dict:
    """Ship the plan's unshipped batons at *sha*; returns ``{status, detail, batons}``.

    ``status`` is the ``baton-ship`` leg's: ``ran`` | ``discharged`` | ``failed`` |
    ``not-applicable`` (no unshipped baton, or no sha). ``batons`` lists the candidates passed to the leg.
    If supplied, ``written_paths`` receives the repo-relative paths actually changed.
    """
    from coordinator_core.ops.dispatch_emit.run_close_baton_ship import baton_ship_leg

    root = Path(root)
    if not sha:
        return {"status": "not-applicable", "detail": "no landing sha", "batons": []}
    batons = batons_for_plan(root, plan_rel)
    if not batons:
        return {"status": "not-applicable", "detail": "plan has no unshipped baton", "batons": []}
    stem = Path(_posix(plan_rel)).stem
    result = baton_ship_leg(root, f"plan-landed-{stem}", batons, sha, written_paths=written_paths)
    return {"status": result.status, "detail": result.detail, "batons": batons}
