"""The closure mode of ``dispatch.land_run``: land a halted run's own delta with the halted runs it needs.

``params["closure_of"]`` names a halted run. ``landing_closure.closure`` computes the runs whose own deltas it
transitively imports; the set is verified as HEAD plus those own deltas through the joint landing's test leg and
committed once through ``land_run_joint.land_ids`` (one ``Joint-Land`` trailer per run). A leg that hits an import
of a peer path only in an uncommitted edit grows the set by that path's halted owner and runs again, up to
``MAX_CLOSURE_LEGS`` legs; a plain red, or a set that still needs a path no halted run owns, refuses and lands
nothing. A set of one run is that run's own delta landed alone.
"""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import land_run_joint as joint

#: Each leg is a full clean export plus pytest, so growth is a budget choice, not the halted-run count.
MAX_CLOSURE_LEGS = 3

REFUSED_ID = "closure-id"
REFUSED_UNRESOLVED = "closure_unresolved"
REFUSED_RED = "closure_red"
REFUSED_INCONCLUSIVE = "closure-inconclusive"

_ACCEPTED = ("green", "pre_existing")


def _closure_id(raw: object) -> str:
    return raw if isinstance(raw, str) and raw and safe_id(raw) else ""


def land(worktree_root: Path, repo_root: Path, params: dict) -> dict:
    """Mode entry ``land_run`` imports: verify ``params["closure_of"]``'s closed set on HEAD, grow it on a missing
    peer import, then land it as one commit. Refusals reply ``committed: False`` with ``refused`` one of
    ``closure-id``, ``closure_unresolved``, ``closure_red``, ``closure-inconclusive`` or a joint compose refusal."""
    from coordinator_core.ops.dispatch_emit import landing_closure

    root = Path(worktree_root)
    seed = _closure_id(params.get("closure_of"))
    if not seed:
        return joint._refuse("params.closure_of needs one safe run id", REFUSED_ID)
    current = landing_closure.closure(root, seed)
    verdict, detail, seeds = "", "", []
    for attempt in range(1, MAX_CLOSURE_LEGS + 1):
        ids = list(current["runs"])
        if current["unresolved"]:
            return joint._refuse(
                f"closure of {seed} needs imports no halted run supplies: "
                + "; ".join(" ".join(str(f) for f in row) for row in current["unresolved"]),
                REFUSED_UNRESOLVED, closure_of=seed, runs=ids, unresolved=current["unresolved"],
            )
        ctx, refusal = joint._ctx_for(root, ids)
        if refusal is not None:
            return {**refusal, "closure_of": seed, "runs": ids}
        seeds = ctx["seeds"]
        if not seeds:
            verdict, failing, detail = "green", (), "no test seeds in the closure"
            break
        verdict, failing, detail = joint._leg(root, f"closure-{seed}", ctx["union"], seeds, ids)
        if verdict in _ACCEPTED:
            break
        if verdict != joint.LEG_CO_TENANT or attempt == MAX_CLOSURE_LEGS:
            break
        grown = landing_closure.grow(root, current, list(failing))
        if grown["runs"] == current["runs"] and grown["unresolved"] == current["unresolved"]:
            break
        current = grown
    if verdict not in _ACCEPTED:
        ids = list(current["runs"])
        if verdict in ("red", joint.LEG_CO_TENANT):
            return joint._refuse(
                f"closure test leg red over {', '.join(ids)}; failing: {', '.join(failing) or 'unnamed'}; nothing landed",
                REFUSED_RED, closure_of=seed, runs=ids, failing=list(failing), verdict=verdict, seeds=seeds,
            )
        return joint._refuse(
            f"closure test leg {verdict} over {', '.join(ids)}: {detail}; nothing landed",
            REFUSED_INCONCLUSIVE, closure_of=seed, runs=ids, verdict=verdict, failing=list(failing), seeds=seeds,
        )
    reply = joint.land_ids(root, repo_root, list(current["runs"]), leg=(verdict, detail))
    return {**reply, "closure_of": seed, "runs": list(current["runs"])}
