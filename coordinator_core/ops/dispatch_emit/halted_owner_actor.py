"""Resolve the one bound actor of an inherited or transferred run when its engine identities disagree."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Iterable, Optional

from coordinator_core.session import record_homes

CODE = "LIVE_ENGINE_ACTOR_UNBOUND"
_RECEIPT_FILE = "owner-transfer.json"
_OP = "dispatch.transfer_halted_run_owner"


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def engine_sessions(repo_root: Path, run_id: str) -> set[str]:
    """Sessions named by the run's `engine-identity.jsonl` lines (`session_id` or `actor`); empty when unreadable."""
    from coordinator_core.ops.dispatch_emit import engine_identity

    found: set[str] = set()
    try:
        text = engine_identity._receipt_path(Path(repo_root), run_id).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return found
    for raw in text.splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            found.update(v for v in (row.get("session_id"), row.get("actor")) if isinstance(v, str) and v)
    return found


def live_sessions(repo_root: Path, related: Iterable[str]) -> set[str]:
    """The members of `related` that `session.liveness` reports live; empty when liveness is unreadable."""
    from coordinator_core.session import liveness

    try:
        return set(liveness.live_session_ids(cwd=str(repo_root))) & {r for r in related if r}
    except Exception:  # noqa: BLE001 -- liveness is evidence; an unreadable set is an empty one
        return set()


def resolve_bound_actor(
    repo_root: Path, run_id: str, caller: Optional[str], *,
    engine: Optional[Iterable[str]] = None, live: Optional[Iterable[str]] = None,
) -> dict:
    """Pick exactly one bound actor for `run_id`, or refuse with the owner-bound remedy. Read-only.

    Candidates are the run's engine-identity sessions plus the live sessions tied to the run (the caller always
    counts as live). One candidate is the actor. Several resolve to the session named by the run's
    `owner-transfer.json` when it owns `run-stage.json` and is live; else to the caller when
    `halted_owner_continuation.lineage_owner` makes the caller the run's lineage owner. Otherwise returns
    {"ok": False, "reason": "LIVE_ENGINE_ACTOR_UNBOUND", "remedy", "receipt_path", "receipt_digest"} naming
    `coordinator-invoke dispatch.transfer_halted_run_owner` and the receipt it writes. Mints and writes nothing.
    `engine` and `live` replace the on-disk reads."""
    from coordinator_core.ops.dispatch_emit import halted_owner_continuation, orphan_adopt
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

    root = Path(repo_root)
    run_dir = orphan_adopt.run_dir_of(root, run_id)
    receipt_path = run_dir / _RECEIPT_FILE if run_dir else None
    receipt = _read_json(receipt_path) if receipt_path else None
    stage = _read_json(run_dir / RUN_STAGE_FILE) if run_dir else None
    eng = set(engine) if engine is not None else engine_sessions(root, run_id)
    related = {*(eng), *(s for s in (caller, (stage or {}).get("session_id"), (receipt or {}).get("to"),
                                     (receipt or {}).get("from")) if isinstance(s, str))}
    alive = set(live) if live is not None else live_sessions(root, related)
    if caller:
        alive.add(caller)
    candidates = sorted(eng | alive)
    if len(candidates) == 1:
        return {"ok": True, "run_id": run_id, "actor": candidates[0], "via": "unique-candidate"}
    owner = (receipt or {}).get("to")
    if candidates and owner in alive and (stage or {}).get("session_id") == owner:
        return {"ok": True, "run_id": run_id, "actor": owner, "via": _RECEIPT_FILE}
    if caller and caller in candidates and run_dir is not None:
        lineage = halted_owner_continuation.lineage_owner(root, [run_id], caller)
        if lineage.get("ok") is True:
            return {"ok": True, "run_id": run_id, "actor": lineage["owner"], "via": "lineage-owner"}
    rel = receipt_path.relative_to(root).as_posix() if receipt_path is not None else f"{record_homes.home_rel('warp')}/{run_id}/{_RECEIPT_FILE}"
    digest = None
    if receipt_path is not None:
        try:
            digest = hashlib.sha256(receipt_path.read_bytes()).hexdigest()
        except OSError:
            digest = None
    return {
        "ok": False, "run_id": run_id, "reason": CODE, "candidates": candidates,
        "receipt_path": rel, "receipt_digest": digest,
        "remedy": f"coordinator-invoke {_OP} for run {run_id} as the session that should own it; it writes {rel}, "
                  f"whose `to` is then the run's one bound actor",
    }
