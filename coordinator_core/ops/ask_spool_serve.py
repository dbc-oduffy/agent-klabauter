"""coordinator_core.ops.ask_spool_serve -- op "ask_spool.serve": one piece of the ask-spool drain, at the native engine's order.

Only for a box whose setting `engine.native_asks` is `true`: there `ask_spool.drain.run` does nothing, and the native
`ask_spool.drain` chooses what is due and calls this for it. A thin wrapper over `ask_spool.drain.serve`.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op

OP_KEY = "ask_spool.serve"

_SCHEMA = {
    "type": "object",
    "properties": {
        "spool_id": {"type": "string", "pattern": r"^[0-9a-f]{16}$",
                     "description": "The entry to mint or launch; without it the drain's sweeps run."},
        "cleared": {"type": "boolean",
                    "description": "The caller found every blocker of the entry cleared; default false: they are judged here."},
    },
    "additionalProperties": False,
}


@register_op(OP_KEY, params_schema=_SCHEMA)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "ask_spool.serve": params `spool_id` (optional), `cleared` (optional).

    Returns {"state", "counts"}: the entry's state afterwards (null without `spool_id`) and what the pass did.
    """
    from coordinator_core.ask_spool import drain, record

    spool_id = params.get("spool_id")
    if spool_id is not None and not (isinstance(spool_id, str) and re.fullmatch(r"[0-9a-f]{16}", spool_id)):
        raise CallerFacingValidationError("ask_spool.serve: spool_id must be 16 lowercase hex characters")
    if not repo_root:
        raise CallerFacingValidationError("ask_spool.serve: no repo root")
    if not record.native_owner():
        raise CallerFacingValidationError(
            f"ask_spool.serve: this engine drains the spool itself while the setting {record.NATIVE_KEY} is not true"
        )
    root = str(repo_root)
    counts = drain.serve(root, spool_id, cleared=params.get("cleared") is True)
    if spool_id is None:
        return {"state": None, "counts": counts}
    suffixes = {
        "pending": record.PENDING_SUFFIX, "claimed": record.CLAIMED_SUFFIX,
        "minted": record.MINTED_SUFFIX, "withdrawn": record.WITHDRAWN_SUFFIX,
    }
    there = (state for state, suffix in suffixes.items() if os.path.exists(record.entry_path(root, spool_id, suffix)))
    return {"state": next(there, "absent"), "counts": counts}
