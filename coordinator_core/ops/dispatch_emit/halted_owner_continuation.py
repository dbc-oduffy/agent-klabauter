"""One same-lineage owner for sibling halted runs, and the bound continuation request built for the new owner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable, Optional

SEQUENCE = ("READY", "REQUEST", "GO", "ADMIT", "START")
_RECEIPT_FILE = "owner-transfer.json"


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _refuse(run_id: str, reason: str) -> dict:
    return {"ok": False, "run_id": run_id, "transferred": False, "reason": reason}


def _predecessors(root: Path, run_id: str, stage: dict) -> set[str]:
    """Every session that can hold the run: its recorded session, its recorded submitter and its fire-intake caller."""
    from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD
    from coordinator_core.ops.dispatch_emit.failed_fire_halt import submitter_of

    found = {v for v in (stage.get("session_id"), stage.get(SUBMITTER_FIELD), submitter_of(root, run_id)) if isinstance(v, str) and v}
    return found


def lineage_owner(repo_root: Path, run_ids: Iterable[str], caller: Optional[str]) -> dict:
    """Resolve `caller` as the one owner of every halted run in `run_ids`, or refuse all of them.

    Read-only. Accepted only when every run is halted, all share one sizing, the caller is no predecessor, each
    run's session and submitter are death-witnessed, no receipt names another successor, and no live fire, live
    token on the sizing or later run outside `run_ids` holds any of them. Returns {"ok": True, "owner", "run_ids",
    "sizing_rel", "predecessors"} or {"ok": False, "run_id", "transferred": False, "reason"}.
    """
    from coordinator_core.ops.dispatch_emit import dead_owner_rehome, halted_run, orphan_adopt, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

    root = Path(repo_root)
    ids = list(run_ids)
    first = ids[0] if ids and isinstance(ids[0], str) else ""
    if not ids or len(set(ids)) != len(ids) or any(not isinstance(r, str) or not r for r in ids):
        return _refuse(first, "lineage-unbound")
    if not caller:
        return _refuse(first, "caller-unidentified")
    sizings: set[str] = set()
    preds: set[str] = set()
    dirs: dict[str, Path] = {}
    for rid in ids:
        run_dir = orphan_adopt.run_dir_of(root, rid)
        stage = _read_json(run_dir / RUN_STAGE_FILE) if run_dir else None
        if run_dir is None or stage is None:
            return _refuse(rid, "predecessor-mismatch")
        try:
            marker = halted_run.read_strict(run_dir)
        except ValueError:
            marker = None
        if not marker or marker.get("status") != halted_run.STATUS_HALTED:
            return _refuse(rid, "not-halted")
        sizing = marker.get("sizing_rel") or (_read_json(run_dir / "run.json") or {}).get("sizing_rel")
        if not isinstance(sizing, str) or not sizing:
            return _refuse(rid, "sizing-mismatch")
        sizings.add(halted_run._norm(sizing))
        receipt = _read_json(run_dir / _RECEIPT_FILE)
        if receipt is not None and receipt.get("to") != caller:
            return _refuse(rid, "successor-mismatch")
        preds |= _predecessors(root, rid, stage)
        dirs[rid] = run_dir
    if len(sizings) != 1:
        return _refuse(ids[0], "sizing-mismatch")
    sizing_rel = next(iter(sizings))
    if all((_read_json(dirs[r] / _RECEIPT_FILE) or {}).get("to") == caller for r in ids):
        preds.discard(caller)
    if caller in preds:
        return _refuse(ids[0], "caller-is-predecessor")
    for rid in ids:
        if halted_run.fire_live(root, rid) or run_token._present(root, rid):
            return _refuse(rid, "successor-live")
    for pred in sorted(preds):
        if not dead_owner_rehome.death_witnessed(pred):
            return _refuse(ids[0], "predecessor-live")
    members = set(ids)
    for other in run_token.live_records(root):
        if other.get("run_id") not in members and halted_run._norm(str(other.get("sizing_rel") or "")) == sizing_rel:
            return _refuse(ids[0], "successor-live")
    for rid in ids:
        later = orphan_adopt._superseder(root, rid, sizing_rel)
        if later and later not in members:
            return _refuse(rid, "successor-live")
    return {"ok": True, "owner": caller, "run_ids": ids, "sizing_rel": sizing_rel, "predecessors": sorted(preds)}


def valid_binding(port: object, envelope: object) -> bool:
    """True when `port` is an int in 1..65535 (never a bool) and `envelope` a non-empty string."""
    return (isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536
            and isinstance(envelope, str) and bool(envelope))


def _row_ids(manifest: Optional[dict]) -> list[str]:
    out: list[str] = []
    for row in (manifest or {}).get("rows") or []:
        rid = row.get("id") if isinstance(row, dict) else row
        if isinstance(rid, str) and rid and rid not in out:
            out.append(rid)
    return out


def continuation_request(
    repo_root: Path, run_id: str, caller: str, *, port: int, envelope: str, landed_rows: Iterable[str] = (),
) -> dict:
    """The continuation request for `run_id`, bound to `caller` as actor and session plus `port` and `envelope`.

    `attempt` is recomputed from the run's own records: one more than the count of distinct prior owners
    (`adopted_from` and the recorded session, minus `caller`); no number carried by an older brief is read.
    Landed rows are those in `landed_rows` plus the run's `halted.json` / `land-legs.json` `rows_landed`; they
    are listed as preserved and never scheduled. The sequence is READY, REQUEST, GO, ADMIT, START; the request
    carries no browser step. Raises ValueError for an unbound caller, port or envelope, or an unreadable run."""
    from coordinator_core.ops.dispatch_emit import orphan_adopt
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

    if not caller or not valid_binding(port, envelope):
        raise ValueError("continuation needs a caller session, an integer port and a non-empty envelope")
    root = Path(repo_root)
    run_dir = orphan_adopt.run_dir_of(root, run_id)
    stage = _read_json(run_dir / RUN_STAGE_FILE) if run_dir else None
    if run_dir is None or stage is None:
        raise ValueError(f"no run record for {run_id}")
    prior = {s for s in (stage.get("adopted_from") or []) if isinstance(s, str)}
    if isinstance(stage.get("session_id"), str):
        prior.add(stage["session_id"])
    prior.discard(caller)
    landed = {r for r in landed_rows if isinstance(r, str)}
    for name in ("halted.json", "land-legs.json"):
        landed.update(r for r in (_read_json(run_dir / name) or {}).get("rows_landed") or [] if isinstance(r, str))
    rows = _row_ids(_read_json(run_dir / "manifest.json"))
    return {
        "run_id": run_id,
        "actor": caller,
        "session_id": caller,
        "attempt": len(prior) + 1,
        "port": port,
        "envelope": envelope,
        "sequence": list(SEQUENCE),
        "preserved_rows": [r for r in rows if r in landed],
        "scheduled_rows": [r for r in rows if r not in landed],
    }
