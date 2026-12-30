"""coordinator_core.ops.push_restore_dirt_aside -- op `push.restore_dirt_aside`:
list the dirt-aside records the push sweeper wrote, or restore one.

Args: `{list: true}` -> `{records: [...]}`; `{record: <id>}` -> `{restored, conflicted}`.
Mutating on the `record` form: restoring writes the worktree.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops.ceremony import dirt_aside

__all__ = ["push_restore_dirt_aside"]


def push_restore_dirt_aside(params: dict, worktree_root: Path) -> dict:
    """List records (`list`) or restore one (`record`); exactly one of the two is required."""
    record_id = params.get("record")
    if params.get("list"):
        return {"records": dirt_aside.list_records(worktree_root)}
    if record_id:
        try:
            return dirt_aside.restore(worktree_root, str(record_id))
        except (OSError, RuntimeError, ValueError, KeyError) as exc:
            return {"exit_code": 1, "error": f"push.restore_dirt_aside: record {record_id!r} not restored: {exc}"}
    return {"exit_code": 1, "error": "push.restore_dirt_aside: pass {list: true} or {record: <id>}"}


@register_op("push.restore_dirt_aside")
async def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC `push.restore_dirt_aside` handler.

    repo_root is the git common dir (`_OP_KEY_SCOPE = "common_dir"`); the worktree
    is derived via `main_worktree_root`, as `push.outstanding` does.
    """
    if repo_root is None:
        return {
            "exit_code": 1,
            "error": (
                "push.restore_dirt_aside: repo_root arg is None -- common_dir not supplied "
                "by engine (check _OP_KEY_SCOPE = 'common_dir')"
            ),
        }
    root = main_worktree_root(Path(repo_root))
    return await asyncio.to_thread(push_restore_dirt_aside, params or {}, root)
