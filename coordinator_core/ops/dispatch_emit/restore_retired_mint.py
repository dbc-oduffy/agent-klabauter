"""Restore one wrongly retired deferred mint from its original token digest and inner script binding."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit import run_token

OP_NAME = "dispatch.restore_retired_mint"
_RESTORED_KEYS = ("run_id", "sha256", "script_path", "minted_at", "prior", "session_id", "sizing_rel", "kind", "ask_sha256")
_REQUIRED = ("sha256", "script_path", "minted_at")
_SETTLED_KINDS = ({"claimed": True}, {"spent": True}, {"halted": True}, {"escrow": True})
_STARTED_GLOBS = ("*.emitted.json", "*launch*", "*emit-receipt*", "run-outcome.json", "halted.json", "land-legs.json", "live-*.json")


def _refuse(run_id: str, reason: str) -> dict:
    return {"ok": False, "run_id": run_id, "restored": False, "reason": reason}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Restore the exact token record of a retired deferred mint with no start evidence.

    Pass {"run_id": "<original run ID>"}. Returns the original token digest and
    restored keys, or a refusal explaining which evidence prevents restore.
    """
    if repo_root is None:
        return {"ok": False, "error": f"{OP_NAME} requires repo_root"}
    run_id = params.get("run_id") if isinstance(params, dict) else None
    if not isinstance(run_id, str) or not run_id:
        return {"ok": False, "error": "run_id must be a non-empty string; pass {\"run_id\": \"<id>\"}"}
    root = Path(repo_root)
    return _restore(root, run_id)


def _eligibility(root: Path, run_id: str) -> tuple[dict, Optional[Path]]:
    """Check retirement evidence without changing either token or run records."""
    live = run_token._record_path(root, run_id)
    if live is None:
        return _refuse(run_id, "malformed run id or no record home"), None
    receipt = run_token._read_rec(root, run_id, retired=True)
    if receipt is None:
        return _refuse(run_id, "no retired receipt"), None
    if run_token._present(root, run_id):
        return _refuse(run_id, "live record present"), None
    for kind in _SETTLED_KINDS:
        if run_token._present(root, run_id, **kind):
            return _refuse(run_id, f"{next(iter(kind))} record present"), None
    missing = [k for k in _REQUIRED if receipt.get(k) is None]
    if missing:
        return _refuse(run_id, f"receipt lacks {', '.join(missing)}"), None
    if receipt.get("run_id") != run_id or not re.fullmatch(r"[0-9a-f]{64}", str(receipt["sha256"])):
        return _refuse(run_id, "retired receipt identity mismatch"), None
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

    if receipt["script_path"] != f"{RUN_DIR_ROOT}/{run_id}{RUN_SCRIPT_SUFFIX}":
        return _refuse(run_id, "retired receipt has a different inner script binding"), None
    if not run_token._fresh(receipt):
        return _refuse(run_id, "receipt minted_at is past the token TTL"), None
    cause = receipt.get("retired_cause")
    if isinstance(cause, dict) and (cause.get("matching_key") or cause.get("was_claimed")):
        return _refuse(run_id, "receipt records a supersession or claim"), None
    try:
        started = _started(root, run_id, receipt)
    except (OSError, ValueError):
        return _refuse(run_id, "run start evidence unreadable"), None
    if started is not None:
        return _refuse(run_id, f"run already started: {started}"), None
    holder = _same_ask_holder(root, run_id, receipt)
    if holder is not None:
        return _refuse(run_id, f"live record {holder} holds the same ask or sizing"), None
    return {k: receipt[k] for k in _RESTORED_KEYS if receipt.get(k) is not None}, live


def _restore(root: Path, run_id: str) -> dict:
    record, live = _eligibility(root, run_id)
    if live is None:
        return record
    record["restored_at"] = time.time()
    tmp = live.with_name(f".{live.name}.restore.{os.getpid()}.{time.time_ns()}")
    try:
        live.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(record, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        current, target = _eligibility(root, run_id)
        if target is None:
            return current
        if current != {k: v for k, v in record.items() if k != "restored_at"}:
            return _refuse(run_id, "retired receipt changed during restore")
        run_token._ptr_put(root, run_id, "live", record)
        os.link(tmp, live)
    except FileExistsError:
        return _refuse(run_id, "live record present")
    except OSError as exc:
        run_token._ptr_drop_if_absent(root, run_id, "live", live)
        return _refuse(run_id, f"live record not writable: {exc}")
    finally:
        tmp.unlink(missing_ok=True)
    run_token._index("index_mint", root, run_id, record["minted_at"])
    return {
        "ok": True,
        "run_id": run_id,
        "restored": True,
        "sha256": record["sha256"],
        "restored_keys": sorted(record),
    }


def _same_ask_holder(root: Path, run_id: str, receipt: dict) -> Optional[str]:
    """The run id of another live record carrying the receipt's `ask_sha256` or `sizing_rel`, else None."""
    ask, sizing = receipt.get("ask_sha256"), receipt.get("sizing_rel")
    for other in run_token.live_records(root):
        if other.get("run_id") == run_id:
            continue
        if (ask and other.get("ask_sha256") == ask) or (sizing and other.get("sizing_rel") == sizing):
            return str(other.get("run_id"))
    return None


def _started(root: Path, run_id: str, receipt: dict) -> Optional[str]:
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import ask_contract, minted_run, staged_stall

    emit_claim = minted_run._emit_record_path(root, run_id)
    for path in (emit_claim, root / receipt["script_path"], warp_live._submission_path(root, run_id)):
        if path is None:
            continue
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return path.name
    if staged_stall.fire_records_for_run(root, run_id):
        return "workflow fire record"
    if warp_live._has_launch(receipt, warp_live._launch_dirs(None)):
        return "workflow launch"
    run_dir = root / ask_contract.RECORD_DIR_ROOT / run_id
    try:
        raw = (run_dir / ask_contract.RUN_STAGE_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        pass
    else:
        stage = json.loads(raw)
        if not isinstance(stage, dict) or stage.get("stage") not in (None, "minted"):
            return "run stage"
        if "warp_run" in stage or "staged_at" in stage:
            return "run-stage start stamp"
    try:
        entries = tuple(run_dir.iterdir())
    except FileNotFoundError:
        return None
    for entry in entries:
        if any(entry.match(pattern) for pattern in _STARTED_GLOBS):
            return entry.name
    return None
