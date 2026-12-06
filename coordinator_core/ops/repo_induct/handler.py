"""coordinator_core.ops.repo_induct.handler -- the "repo.induct" op.

Inducts an existing-code repo into the fleet: registers repos.<key> and its receiver inbox,
fills AGENTS.md and coordinator.local.md with the declared project_type, then registers the
Example-retrieval-repo index (detached build when absent). Returns {ok, steps}; ok is false when any step failed.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.repo_induct import _doctrine_fill, _index, _register
from coordinator_core.ops.repo_induct._contract import PARAMS_SCHEMA, make_step


@register_op("repo.induct", params_schema=PARAMS_SCHEMA)
def handle(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "repo.induct" handler; runs register, doctrine fill, index and returns {ok, steps}."""
    root = (params or {}).get("root")
    if not isinstance(root, str) or not Path(root).is_absolute():
        return {
            "ok": False,
            "steps": [
                make_step(_register.REGISTER_STEP, "failed", "root must be an absolute path"),
                make_step(_register.RECEIVER_STEP, "failed", f"not attempted: {_register.REGISTER_STEP} failed"),
            ],
        }
    repo_key = params["repo_key"]
    project_type = params["project_type"]
    if not isinstance(repo_key, str) or re.fullmatch(r"repos\.[a-z0-9_]+", repo_key) is None:
        raise ValueError("repo_key must match repos.<slug>")
    steps = _register.register_and_route(root, repo_key)
    if any(s["status"] == "failed" for s in steps):
        return {"ok": False, "steps": steps}
    steps = [
        *steps,
        *_doctrine_fill.fill_doctrine(root, repo_key, project_type),
        _index.index_step(root, repo_key),
    ]
    return {"ok": all(s["status"] != "failed" for s in steps), "steps": steps}
