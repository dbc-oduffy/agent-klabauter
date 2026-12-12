"""``dispatch.claim_cli_write``: a row claims a declared ``writes`` path its own CLI produced.

Params: ``{"run_id": str, "row_id": str, "path": str, "cli": str, "agent_id": str}``; ``agent_id`` is
the calling executor's own agent id, which no envelope field carries to an op.
Reply on success: ``{ok, claimed, sha256, row_id, run_id}``; on refusal ``{ok: false, error}``, the
error naming the row's declared writes when ``path`` is not one of them.

The path must be in the row's ``manifest.json`` ``writes``, or strictly under one of its ``writes_under``
directories (whole path segments), and present on disk. The op appends one
hashed write TOUCH event to the executor's own ``.agents/<agent_id>`` sink through
``touch_record.append_event`` (the event the Write/Edit hook records, which the terminal commit reads
as the row's expectation) and records ``{row, path, cli, sha256}`` in the run record's
``cli_writes.json``. A repeat claim of one (row, path) replaces its entry. Never adopts a path by
mtime; no spawn, no git call.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.claim_cli_write"
CLI_WRITES_FILE = "cli_writes.json"
_STR_PARAMS = ("run_id", "row_id", "path", "cli", "agent_id")


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.claim_cli_write": record the on-disk sha of a row-declared, CLI-written path."""
    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    given = params if isinstance(params, dict) else {}
    missing = [k for k in _STR_PARAMS if not isinstance(given.get(k), str) or not given[k].strip()]
    if missing:
        return _refuse(f"{', '.join(missing)} must be non-empty string(s); pass {{{', '.join(repr(k) for k in _STR_PARAMS)}}}")
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.session import core, touch_record

    run_id, row_id, cli, agent_id = (given[k].strip() for k in ("run_id", "row_id", "cli", "agent_id"))
    if not (safe_id(run_id) and safe_id(agent_id)):
        return _refuse("run_id and agent_id must each be a single safe path segment")
    root = main_worktree_root(Path(repo_root))
    try:
        rdir = record_dir(root, run_id)
    except ValueError as exc:
        return _refuse(str(exc))
    scope = kept_work.manifest_write_scope(rdir, row_id)
    if scope is None:
        return _refuse(f"row {row_id!r} is not in run {run_id!r}'s manifest.json; nothing to claim")
    declared, prefixes = scope
    rel = kept_work._norm(given["path"])
    if rel is None or not (rel in declared or any(rel.startswith(p + "/") for p in prefixes)):
        return _refuse(
            f"{given['path']!r} is not a declared write of row {row_id!r}; "
            f"its declared writes: {declared}; its declared writes_under: {prefixes}"
        )
    sha = touch_record.compute_content_hash(root / rel)
    if not sha:
        return _refuse(f"{rel} is absent or unreadable on disk; run the CLI before claiming its output")
    hub = core.sessions_dir(str(root))
    if not hub:
        return _refuse("session hub unresolvable")
    agent_dir = Path(hub) / ".agents" / agent_id
    owner, conclusive = touch_record.agent_owner_sid(str(agent_dir))
    if not (conclusive and owner):
        return _refuse(f"agent {agent_id!r} has no recorded owning session; pass your own agent id")
    touch_record.append_event(
        touch_record.sink_path(agent_dir),
        session_id=owner,
        agent_id=agent_id,
        verb=touch_record.VERB_TOUCH,
        path=rel,
        content_hash=sha,
        kind=touch_record.KIND_WRITE,
    )
    _record(rdir, {"row": row_id, "path": rel, "cli": cli, "sha256": sha})
    return {"ok": True, "claimed": rel, "sha256": sha, "row_id": row_id, "run_id": run_id}


def _record(rdir: Path, entry: dict) -> None:
    """Upsert ``entry`` into ``<rdir>/cli_writes.json`` keyed on (row, path)."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    from coordinator_core.locked_write import held_lock

    target = rdir / CLI_WRITES_FILE
    with held_lock(target, anchor_root=rdir, holder_label=OP_NAME):
        try:
            held = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = []
        kept = [e for e in held if isinstance(e, dict) and (e.get("row"), e.get("path")) != (entry["row"], entry["path"])]
        atomic_write_bytes(target, (json.dumps([*kept, entry], indent=2) + "\n").encode("utf-8"))
