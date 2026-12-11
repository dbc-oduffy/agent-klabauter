"""``dispatch.record_halted_run_effected``: closes a halted no-write run with an effect receipt.

Params: ``run_id`` (string, required: the halted or resumed run), ``effect`` (non-empty string, required: what the run
effected, e.g. a sync of the land ref). Fail-closed: the op writes only when the marker is ``halted`` or ``resumed``
(a resumed run with a live successor refuses), the run withholds no path, and the run's ``declared_writes.json``
holds no non-empty entry (an unparseable one refuses too); a run that wrote or declared a path is recorded with
``dispatch.record_halted_run_landed``, which every such refusal names. Any refusal writes nothing.
On success it spends one ``upstream_behind.check`` (a clean divergence self-merges: state ``merged``; any other state is
recorded, never a refusal), rewrites the marker ``status: effected`` with ``receipt: {effect, at, land_ref_state}``
(plus ``land_ref_refusal`` and ``land_ref_remedy`` when the land ref still refuses), drops the run from the live-run and
halt-withheld indexes, and lands one scoped records commit (``commit_close_records``; a refused commit never fails the close).
Reply: ``{ok, run_id, receipt, recorded, records_commit?, records_commit_error?}`` or ``{ok: false, error}``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root

OP_NAME = "dispatch.record_halted_run_effected"
STATUS_EFFECTED = "effected"
_LANDED_OP = "dispatch.record_halted_run_landed"
_DECLARED_FILE = "declared_writes.json"


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


def _declared_problem(record: Path) -> Optional[str]:
    """The reason the run's ``declared_writes.json`` bars an effect receipt, else None; a missing file declares nothing."""
    try:
        declared = json.loads((record / _DECLARED_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return f"its {_DECLARED_FILE} is unreadable, so its declared writes cannot be ruled out"
    entries = declared if isinstance(declared, list) else [declared]
    named = [e for e in entries if isinstance(e, str) and e.strip()]
    if named or (not isinstance(declared, list) and declared):
        return f"it declared writes ({', '.join(named[:3]) or _DECLARED_FILE})"
    return None


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.record_halted_run_effected": close a halted run that wrote nothing with an effect receipt and a land-ref convergence."""
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, halted_withheld_index, upstream_behind
    from coordinator_core.ops.dispatch_emit.halted_run_close_commit import commit_close_records
    from coordinator_core.ops.dispatch_emit.halted_run_landed import _live_successor

    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    params = params if isinstance(params, dict) else {}
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _refuse(f"{OP_NAME} requires a safe string run_id")
    effect = params.get("effect")
    if not isinstance(effect, str) or not effect.strip():
        return _refuse(f"{OP_NAME} requires a non-empty string effect")
    root = main_worktree_root(Path(repo_root))
    try:
        record = ask_contract.record_dir(root, run_id)
        marker = halted_run.read_strict_run(record)
        withheld = halted_run.halted_withheld_strict(record) or halted_run._withheld_of(marker)
    except halted_run.UnreadableHaltRecord as exc:
        return _refuse(f"{exc.reason}: halt marker unreadable; {run_id} is not recorded effected")
    except ValueError as exc:
        return _refuse(str(exc))
    if marker is None:
        return _refuse(f"{run_id} has no halt record; only a halted or resumed run is recorded effected")
    status = marker.get("status")
    if status not in (halted_run.STATUS_HALTED, halted_run.STATUS_RESUMED):
        return _refuse(f"{run_id} is {status}; only a halted or resumed run is recorded effected")
    if status == halted_run.STATUS_RESUMED:
        successor = _live_successor(root, run_id)
        if successor:
            return _refuse(f"{run_id} is resumed and its successor {successor} is still live; wait for it or stop it")
    if withheld:
        return _refuse(f"{run_id} withholds {sorted(withheld)[0]}; a run with work to land is recorded with {_LANDED_OP}")
    problem = _declared_problem(record)
    if problem:
        return _refuse(f"{run_id} is not a no-write run: {problem}; record it with {_LANDED_OP}")

    verdict = upstream_behind.check(root, run_id)
    receipt: dict = {
        "effect": effect.strip(), "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "land_ref_state": verdict.state,
    }
    if verdict.refusal is not None:
        receipt["land_ref_refusal"] = verdict.refusal
        receipt["land_ref_remedy"] = verdict.remedy
    if halted_run.read_strict_run(record) != marker:
        return _refuse(f"{run_id} halt marker changed under the write; retry")
    halted_run._write(record, {**marker, "status": STATUS_EFFECTED, "receipt": receipt})
    halted_withheld_index.remove_run(root, run_id)
    halted_run._live_index_drop(record)
    reply: dict = {
        "ok": True, "run_id": run_id, "receipt": receipt,
        "recorded": (record / halted_run.HALTED_FILE).relative_to(root).as_posix(),
    }
    reply.update(commit_close_records(
        root, run_id, record, f"{OP_NAME}: {run_id} effected, land ref {verdict.state}", closed=False,
    ))
    return reply
