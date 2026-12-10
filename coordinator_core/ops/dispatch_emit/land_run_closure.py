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
from typing import Optional

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import land_run_joint as joint

#: Each leg is a full clean export plus pytest, so growth is a budget choice, not the halted-run count.
MAX_CLOSURE_LEGS = 3

REFUSED_ID = "closure-id"
REFUSED_UNRESOLVED = "closure_unresolved"
REFUSED_RED = "closure_red"
REFUSED_INCONCLUSIVE = "closure-inconclusive"
REFUSED_ALREADY_DELIVERED = "closure_already_delivered_refused"

_ACCEPTED = ("green", "pre_existing")


def _closure_id(raw: object) -> str:
    return raw if isinstance(raw, str) and raw and safe_id(raw) else ""


def _delivering_shas(root: Path, paths: list) -> list:
    """The newest commit on HEAD's history touching each of `paths`, deduplicated, by one history walk; empty when any path has none."""
    from coordinator_core.ops.emit import enrich

    found = enrich.delivering_shas(root, set(paths))
    if any(path not in found for path in paths):
        return []
    return list(dict.fromkeys(found[path] for path in paths))


def _claims(root: Path, runs: list) -> tuple:
    """``({path: (run, ref)}, refusal)``: every member's own-delta claim, the refusal naming the path and both runs when two members claim one path with unequal bytes."""
    from coordinator_core.ops.dispatch_emit import landing_closure

    wanted: dict = {}
    for run_id in runs:
        for path, ref in landing_closure._run_deltas(root, run_id).items():
            held = wanted.get(path)
            if held is None:
                wanted[path] = (run_id, ref)
                continue
            if held[1] != ref and landing_closure._blob_bytes(root, held[1]) != landing_closure._blob_bytes(root, ref):
                return wanted, f"{path} is claimed with unequal bytes by {held[0]} and {run_id}"
    return wanted, None


def _preflight(root: Path, runs: list, shas: list) -> Optional[str]:
    """The first member whose recorded status cannot take this close (landed at another sha, or neither halted nor running), named; ``None`` when every member can."""
    import json

    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract

    for run_id in runs:
        try:
            prior = json.loads((root / contract.status_rel(run_id)).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return f"{run_id} sibling status is unreadable"
        status = prior.get("status") if isinstance(prior, dict) else None
        if status == contract.STATUS_LANDED:
            landed = prior.get("sha")
            if not (isinstance(landed, str) and any(landed.startswith(s) for s in shas)):
                return f"{run_id} already landed at {landed}; nothing to record"
        elif status not in (contract.STATUS_HALTED, contract.STATUS_RUNNING):
            return f"{run_id} is {status}, not halted; only a halted run is recorded landed"
    return None


def _delivered_at_head(root: Path, repo_root: Path, seed: str, current: dict) -> Optional[dict]:
    """The reply closing the closure as already delivered when every own-delta path holds, byte for byte, the
    bytes HEAD already has (so the delta against HEAD is empty); ``None`` otherwise, leaving the landing path
    untouched. Members claiming one path with unequal bytes refuse; every member is preflighted before any close
    is written, and a close that still fails midway replies a partial receipt (``closed``, ``unclosed``) whose
    retry finishes the unclosed members. Only the runs' records are committed, through ``dispatch.record_halted_run_landed``."""
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.ops.dispatch_emit import halted_run_landed, landing_closure

    runs = list(current["runs"])
    wanted, conflict = _claims(root, runs)
    if conflict:
        return joint._refuse(conflict, REFUSED_ALREADY_DELIVERED, closure_of=seed, runs=runs)
    if not wanted:
        return None
    at_head = landing_closure._head_sources(root, sorted(wanted))
    for path, (_run, ref) in wanted.items():
        own = landing_closure._blob_bytes(root, ref)
        if own is None or at_head.get(path) != own:
            return None
    shas = _delivering_shas(root, sorted(wanted))
    if not shas:
        return None
    problem = _preflight(main_worktree_root(Path(repo_root)), runs, shas)
    if problem:
        return {
            **joint._refuse(problem, REFUSED_ALREADY_DELIVERED, closure_of=seed, runs=runs), "shas": shas,
            "closed": [], "unclosed": runs, "partial": False,
        }
    closed: dict = {}
    for run_id in runs:
        got = halted_run_landed._handler({"run_id": run_id, "shas": shas}, repo_root)
        if not got.get("ok"):
            return {
                **joint._refuse(
                    f"{run_id} bytes are already at HEAD but the landed close refused: {got.get('error')}; "
                    f"closed {', '.join(closed) or 'none'}; unclosed {', '.join(r for r in runs if r not in closed)}; "
                    "a retry closes the unclosed members",
                    REFUSED_ALREADY_DELIVERED, closure_of=seed, runs=runs,
                ),
                "shas": shas, "partial": bool(closed), "closed": list(closed),
                "unclosed": [r for r in runs if r not in closed],
            }
        closed[run_id] = got
    sha = closed[seed].get("sha") or shas[0]
    return {
        "committed": True, "sha": sha, "already_delivered": True, "already_landed": True, "error": None,
        "refused": None, "paths": [], "closure_of": seed, "runs": runs, "closed": closed,
    }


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
    if not current["unresolved"]:
        delivered = _delivered_at_head(root, repo_root, seed, current)
        if delivered is not None:
            return delivered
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
