"""Auto-answer issued research-belt commissions from the run's merged corpus-basis, through the commission mark op.

Only the run's `corpus-basis.md` section for a commission's decision and its cited `corpus_path`s are used;
every mark goes through `research_belt_commission_mark_op._handler`, so its issued-id check, file paths and
`commission_depended_on` refusal apply unchanged.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ops.dispatch_emit import research_belt_commission_mark_op as mark_op
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate
from coordinator_core.session import record_homes

_log = logging.getLogger(__name__)


def _section_block(text: str) -> Optional[dict]:
    m = gate._FENCE.search(text)
    if not m:
        return None
    try:
        block = gate._safe_load_yaml(m.group(1))
    except Exception:  # noqa: BLE001 -- an unparseable section covers nothing
        return None
    return block if isinstance(block, dict) else None


def _cover(block: Optional[dict]) -> Optional[tuple[str, list[str]]]:
    """`(recommended_method, corpus_paths)` of a section block with a non-blank method, else None."""
    if not block:
        return None
    method = block.get("recommended_method")
    if not (isinstance(method, str) and method.strip()):
        return None
    sources = block.get("sources")
    paths = [
        str(s["corpus_path"]).strip() for s in sources
        if isinstance(s, dict) and not gate._blank(s.get("corpus_path"))
    ] if isinstance(sources, list) else []
    return method.strip(), paths


def _read_basis(root: Path, run_dir: Path) -> Optional[dict]:
    raw = gate._read(run_dir / gate.BASIS_FILE)
    if raw is None:
        gate.ensure_run_basis(run_dir, root)
        raw = gate._read(run_dir / gate.BASIS_FILE)
    if raw is None:
        return None
    try:
        return gate._check_basis(raw)
    except gate._Bad:
        return None


def auto_answer_from_basis(root: Path, run_id: str, belt_reply: Any, plan_path: Optional[str]) -> dict:
    """Mark each open commission in `belt_reply["commissions"]` that the run's corpus-basis covers; never raises.

    A commission whose decision section has a non-empty `recommended_method` and at least one source `corpus_path`
    is marked `answered` (cites = those corpus paths). One whose section has a method but no `corpus_path` source is
    marked `not_needed` (reason quotes the section id), passing `plan_path` and `decision_id` so the op refuses a
    commission the plan names; with no `plan_path` no commission is marked `not_needed`. Every other commission,
    and any the op refuses, stays open. Returns `{"marked": [{commission_id, disposition, path}], "open": [ids]}`.
    """
    rows = belt_reply.get("commissions") if isinstance(belt_reply, dict) else None
    rows = [r for r in rows if isinstance(r, dict) and r.get("id")] if isinstance(rows, list) else []
    marked: list[dict] = []
    try:
        root = Path(root)
        run_dir = root / record_homes.home_rel("warp") / run_id
        basis = _read_basis(root, run_dir) if rows else None
        decision_of = {str(c["id"]): c.get("decision_id") for c in basis["commissions"]} if basis else {}
        for row in rows:
            cid = str(row["id"])
            try:
                reply = _mark_one(root, run_id, cid, row.get("decision_id") or decision_of.get(cid), basis, plan_path)
            except Exception:  # noqa: BLE001 -- one commission's failure leaves it open
                _log.warning("auto-answer of %s for %s failed", cid, run_id, exc_info=True)
                reply = None
            if reply:
                marked.append(reply)
    except Exception:  # noqa: BLE001 -- the caller's refusal stands
        _log.warning("auto-answer from basis for %s failed", run_id, exc_info=True)
    done = {m["commission_id"] for m in marked}
    return {"marked": marked, "open": [str(r["id"]) for r in rows if str(r["id"]) not in done]}


def _mark_one(
    root: Path, run_id: str, cid: str, decision_id: Any, basis: Optional[dict], plan_path: Optional[str],
) -> Optional[dict]:
    if not basis or gate._blank(decision_id) or str(decision_id) not in basis["sections"]:
        return None
    did = str(decision_id)
    cover = _cover(_section_block(basis["sections"][did][1]))
    if cover is None:
        return None
    method, paths = cover
    params: dict = {"run_id": run_id, "commission_id": cid}
    if paths:
        params |= {"disposition": mark_op.DISPOSITION_ANSWERED, "answer": method, "cites": paths}
    elif isinstance(plan_path, str) and plan_path.strip():
        params |= {
            "disposition": mark_op.DISPOSITION_NOT_NEEDED, "plan_path": plan_path, "decision_id": did,
            "reason": f"corpus-basis section {did} carries a recommended method and no further source: {method}",
        }
    else:
        return None
    out = mark_op._handler(params, repo_root=root)
    if not (isinstance(out, dict) and out.get("ok") is True):
        return None
    return {"commission_id": cid, "disposition": params["disposition"], "path": out.get("path")}
