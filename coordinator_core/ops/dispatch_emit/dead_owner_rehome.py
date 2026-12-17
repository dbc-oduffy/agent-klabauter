"""Re-home a witnessed-dead session's non-terminal runs to a live owner, each with a recorded SHA.

One scandir per record root, one `head_sha` disk read per call, one liveness check per candidate. Moves
ownership and hands the new owner the named engine-ask refire; it never fires and never writes a second
dead-run marker.
"""

from __future__ import annotations

import json
import os
import re
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.ask_contract import (
    RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_STAGE_FILE, _read_json_object,
)

OP_NAME = "dispatch.rehome_dead_owner_runs"
REHOME_FILE = "rehome.json"
OWNER_NOT_DEAD = "owner-not-dead"
NO_LIVE_OWNER = "no-live-owner"
FIRE_LIVE = "fire-live"
REHALT_REASON = "owner session gone"

_ROOTS = (RECORD_DIR_ROOT, RUN_DIR_ROOT)
_SHA = re.compile(r"[0-9a-f]{40}")
_DONE_MARKERS = ("landed", "superseded", "closed")


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def host_registry() -> "types.ModuleType":
    """The host session registry module."""
    from coordinator_core.session import host_session_registry

    return host_session_registry


def death_witnessed(session_id: str) -> bool:
    """True only on a positive signal: a registry row whose pid is not running, or an unregistered external row.

    Absence, silence and recency are never a witness."""
    try:
        from coordinator_core.group_em import session_registry

        row = session_registry.find_registry_row(session_id)
        if row is not None and not session_registry.pid_alive(row.pid):
            return True
    except Exception:  # noqa: BLE001 -- an unreadable registry is doubt, not death
        pass
    try:
        return bool(host_registry().is_ended(session_id))
    except Exception:  # noqa: BLE001
        return False


def _head_sha(repo_root: Path) -> Optional[str]:
    from coordinator_core.git.git_state import head_sha

    sha = head_sha(repo_root, fresh=True)
    return sha if _is_sha(sha) else None


def _owned_runs(repo_root: Path, dead_session_id: str) -> list[tuple[str, Path]]:
    """`(run_id, dir)` of every run whose `run-stage.json` names the dead session and is not `landed`; sorted."""
    found: dict[str, Path] = {}
    for rel in _ROOTS:
        try:
            with os.scandir(Path(repo_root) / rel) as it:
                for entry in it:
                    if entry.name in found or not entry.is_dir() or not safe_id(entry.name):
                        continue
                    stage = _read_json_object(Path(entry.path) / RUN_STAGE_FILE)
                    if stage and stage.get("session_id") == dead_session_id and stage.get("stage") != "landed":
                        found[entry.name] = Path(entry.path)
        except OSError:
            continue
    return sorted(found.items())


def _next_action(root: Path, run_id: str, run_dir: Path, marker: Optional[dict]) -> Optional[tuple[dict, str]]:
    """`(refire next_action, resume stage)` for the run, None when no sizing names it."""
    from coordinator_core.ops.dispatch_emit import halt_refire
    from coordinator_core.ops.dispatch_emit.orphan_adopt import _resume_point

    sizing = (marker or {}).get("sizing_rel") or (_read_json_object(run_dir / "run.json") or {}).get("sizing_rel")
    if not isinstance(sizing, str) or not sizing:
        return None
    kind, stage, _ = _resume_point(root, run_dir)
    recorded = (marker or {}).get("halted")
    halted: str = recorded if isinstance(recorded, str) and recorded else kind
    call = f'Workflow({{name: "coordinator:engine-ask", args: {{"sizing": {json.dumps(sizing)}}}}})'
    action = halt_refire.refire_next_action(
        call=call, run_id=run_id, sizing=sizing, halted=halted, stage=stage,
        detail=f"Re-homed from dead session; resumes at stage {stage}.",
    )
    return action, stage


def _write_rehome(run_dir: Path, record: dict) -> None:
    atomic_write_bytes(run_dir / REHOME_FILE, (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _verified(run_dir: Path, owner: str) -> bool:
    stage = _read_json_object(run_dir / RUN_STAGE_FILE) or {}
    rehome = _read_json_object(run_dir / REHOME_FILE) or {}
    return stage.get("session_id") == owner and _is_sha(rehome.get("sha"))


def _rehome_one(
    root: Path, run_id: str, run_dir: Path, dead: str, owner: str, sha: str, dry_run: bool
) -> dict:
    """One run's entry `{run_id, from, to, sha, run_base_sha, resume_stage, next_action}` or `{run_id, reason}`."""
    from coordinator_core.ops.dispatch_emit import halted_run as hr
    from coordinator_core.ops.dispatch_emit.ask_contract import adopt_run_stage_at
    from coordinator_core.ops.dispatch_emit.orphan_adopt import adopt_orphaned_run

    marker = hr._read(run_dir)
    status = (marker or {}).get("status")
    if status in _DONE_MARKERS:
        return {"run_id": run_id, "reason": "terminal-marker"}
    if status == hr.STATUS_RESUMED:
        if hr.fire_live(root, run_id):
            return {"run_id": run_id, "reason": FIRE_LIVE}
        if not dry_run:
            if not hr.rehalt_if_resumer_dead(root, run_id, REHALT_REASON):
                return {"run_id": run_id, "reason": FIRE_LIVE}
            marker = hr._read(run_dir)
    if marker is None:
        reply = adopt_orphaned_run(root, run_id, owner, dry_run=dry_run)
        if not reply.get("ok"):
            return {"run_id": run_id, "reason": str(reply.get("reason"))}
        action, stage = reply["next_action"], reply["resume_stage"]
    else:
        built = _next_action(root, run_id, run_dir, marker)
        if built is None:
            return {"run_id": run_id, "reason": "no-sizing"}
        action, stage = built
        if not dry_run:
            hr._write(run_dir, {**marker, hr.HALT_NEXT_ACTION_FIELD: action})
            adopt_run_stage_at(run_dir, owner)
    base = (marker or {}).get(hr.HALT_RUN_BASE_FIELD) or (_read_json_object(run_dir / "run.json") or {}).get("run_base_sha")
    base = base if _is_sha(base) else None
    entry = {
        "run_id": run_id, "from": dead, "to": owner, "sha": sha, "run_base_sha": base,
        "resume_stage": stage, "next_action": action,
    }
    if dry_run:
        return entry
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _write_rehome(run_dir, {"from": dead, "to": owner, "sha": sha, "run_base_sha": base, "at": at})
    if not _verified(run_dir, owner):
        return {"run_id": run_id, "reason": "unverified-write"}
    return entry


def rehome_dead_owner_runs(
    repo_root: Path, dead_session_id: str, *, candidates: Sequence[str], dry_run: bool = False
) -> dict:
    """Re-home every non-terminal run `dead_session_id` owns to the first acceptable candidate.

    Reply `{ok, dead_session_id, rehomed: [{run_id, from, to, sha, run_base_sha, resume_stage, next_action}],
    failed: [{run_id, reason}], reason?}`. `ok` is True only when no run failed. `reason` is
    "owner-not-dead" without a positive death witness, "no-live-owner" when no candidate takes a run. An
    entry is `rehomed` only after `run-stage.json` names the new owner and `rehome.json` carries a 40-hex
    `sha`. Unless `dry_run`, writes those two files and the run's halt marker; a run with no halt marker is first
    adopted through `adopt_orphaned_run`, which writes `halted.json` then `run-stage.json`. Never raises."""
    root = Path(repo_root)
    reply: dict = {"ok": False, "dead_session_id": dead_session_id, "rehomed": [], "failed": []}
    try:
        if not isinstance(dead_session_id, str) or not dead_session_id or not death_witnessed(dead_session_id):
            return {**reply, "reason": OWNER_NOT_DEAD}
        runs = _owned_runs(root, dead_session_id)
        pool = [c for c in candidates if isinstance(c, str) and c and c != dead_session_id]
        if not runs:
            return {**reply, "ok": True}
        sha = _head_sha(root)
        if sha is None:
            reply["failed"] = [{"run_id": rid, "reason": "no-head-sha"} for rid, _ in runs]
            return reply
        from coordinator_core.ops.dispatch_emit.orphan_adopt import _foreign_adopter_repo

        usable = [c for c in pool if _foreign_adopter_repo(root, c) is None]
        for run_id, run_dir in runs:
            if not usable:
                reply["failed"].append({"run_id": run_id, "reason": NO_LIVE_OWNER})
                continue
            result: dict = {"run_id": run_id, "reason": NO_LIVE_OWNER}
            for owner in usable:
                try:
                    result = _rehome_one(root, run_id, run_dir, dead_session_id, owner, sha, dry_run)
                except Exception as exc:  # noqa: BLE001 -- a run that cannot move is reported, never raised
                    result = {"run_id": run_id, "reason": f"error: {type(exc).__name__}: {exc}"[:200]}
                if "to" in result or result["reason"] in (FIRE_LIVE, "terminal-marker", "no-sizing"):
                    break
            (reply["rehomed"] if "to" in result else reply["failed"]).append(result)
        reply["ok"] = not reply["failed"]
        if not reply["rehomed"] and any(f["reason"] == NO_LIVE_OWNER for f in reply["failed"]):
            reply["reason"] = NO_LIVE_OWNER
    except Exception as exc:  # noqa: BLE001
        reply["ok"] = False
        reply["reason"] = f"error: {type(exc).__name__}: {exc}"[:200]
    return reply


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.rehome_dead_owner_runs": re-home a dead session's runs to a live owner.

    Params `{dead_session_id, candidates?, dry_run?}`; candidates default to the live sessions of this repo,
    sorted. Explicit `candidates` are not liveness-checked; only the foreign-repo filter applies. Reply as `rehome_dead_owner_runs`. Re-executes nothing."""
    from coordinator_core.lifecycle import main_worktree_root

    if repo_root is None:
        return {"error": f"{OP_NAME} requires repo_root"}
    params = params if isinstance(params, dict) else {}
    dead = params.get("dead_session_id")
    if not isinstance(dead, str) or not dead:
        return {"error": f"{OP_NAME} requires dead_session_id"}
    root = main_worktree_root(Path(repo_root))
    candidates = params.get("candidates")
    if not isinstance(candidates, list):
        from coordinator_core.session.liveness import live_session_ids

        candidates = sorted(live_session_ids(cwd=str(root)) - {dead})
    return rehome_dead_owner_runs(root, dead, candidates=candidates, dry_run=params.get("dry_run") is True)
