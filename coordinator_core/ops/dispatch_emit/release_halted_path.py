"""``dispatch.release_halted_path``: the sanctioned per-path release of one halted run's hold.

Params: ``{"run_id": str, "path": str, "reason": str, "session_id"?: str}``; ``reason`` is required
and non-blank. Reply on success: ``{ok, run_id, path, released, reason}``; a repeat release is
``released: false`` and echoes the FIRST recorded reason. The path moves out of the marker's
``run_artifacts.withheld`` into ``released_paths[path] = {reason, session, at}``; ``status`` stays
``halted`` and every other withheld path keeps holding. A path is accepted when the run withholds it or
its ``manifest.json`` declares it in a row's ``writes``. A landed run holds nothing: the reply is
``{ok: true, released: false, reason: "recorded-landed"}`` and nothing is written; a run that is neither
halted nor landed is refused, except a superseded run, which owns no hold: its reply is
``{ok: true, released: false, reason: "recorded-superseded"}`` and the marker is unchanged. Reads one
run's marker and manifest, writes the marker through the halted_run writer; no spawn, no git call.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.release_halted_path"
RELEASE_RECORDED_SUPERSEDED = "recorded-superseded"


def _norm(path: object) -> str:
    text = str(path or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def _landed(rdir: Path, marker: Optional[dict]) -> bool:
    """True when the run's marker reads ``landed``, or it has no marker and its ``run-stage.json`` does."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE, _read_json_object

    if marker:
        return marker.get("status") == halted_run.STATUS_LANDED
    stage = _read_json_object(rdir / RUN_STAGE_FILE)
    return bool(stage) and stage.get("stage") == "landed"


def release_path(root: Path, run_id: str, path: str, reason: str, session_id: str = "") -> dict:
    """Release `path` from halted `run_id`'s holds, recording `reason`; the op reply dict. Never raises."""
    if not isinstance(reason, str) or not reason.strip():
        return {"ok": False, "error": "reason must be a non-empty string; say why this path stops being held"}
    rel = _norm(path) if isinstance(path, str) else ""
    if not rel:
        return {"ok": False, "error": "path must be a non-empty string; pass {\"path\": \"<repo-relative path>\"}"}
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
        from coordinator_core.ops.dispatch_emit.halted_hold_release import RELEASE_RECORDED_LANDED, RELEASED_PATHS_FIELD
        from coordinator_core.ops.dispatch_emit.halted_withheld_index import _manifest_declared

        rdir = record_dir(Path(root), run_id)
        marker = halted_run.read_strict(rdir)
        if _landed(rdir, marker):
            return {"ok": True, "run_id": run_id, "path": rel, "released": False, "reason": RELEASE_RECORDED_LANDED}
        if marker and marker.get("status") == halted_run.STATUS_SUPERSEDED:
            return {"ok": True, "run_id": run_id, "path": rel, "released": False, "reason": RELEASE_RECORDED_SUPERSEDED}
        if not marker or marker.get("status") != halted_run.STATUS_HALTED:
            hint = f". To land it past a differing kept blob, pass dropped=[\"{rel}\"] to dispatch.record_halted_run_landed" if marker else ""
            return {"ok": False, "error": f"run {run_id} is neither halted nor landed; only a halted run's hold can be released{hint}"}
        released = marker.get(RELEASED_PATHS_FIELD)
        released = dict(released) if isinstance(released, dict) else {}
        first = released.get(rel)
        if isinstance(first, dict):
            return {"ok": True, "run_id": run_id, "path": rel, "released": False, "reason": first.get("reason")}
        artifacts = marker.get("run_artifacts") if isinstance(marker.get("run_artifacts"), dict) else {}
        withheld = artifacts.get("withheld") if isinstance(artifacts.get("withheld"), dict) else {}
        keys = [k for k in withheld if _norm(k) == rel]
        if not keys and rel not in {_norm(p) for p in _manifest_declared(rdir)}:
            return {"ok": False, "error": f"run {run_id} neither withholds nor declares {rel}"}
        released[rel] = {
            "reason": reason.strip(),
            "session": session_id,
            "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        marker["run_artifacts"] = {**artifacts, "withheld": {k: v for k, v in withheld.items() if k not in keys}}
        marker[RELEASED_PATHS_FIELD] = released
        halted_run._write(rdir, marker)
        return {"ok": True, "run_id": run_id, "path": rel, "released": True, "reason": reason.strip()}
    except Exception as exc:  # noqa: BLE001 -- unreadable record or bad run id: the hold stands
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.release_halted_path": release one path of one halted run, with a reason."""
    if repo_root is None:
        return {"ok": False, "error": f"{OP_NAME} requires repo_root"}
    from coordinator_core.lifecycle import main_worktree_root

    p = params if isinstance(params, dict) else {}
    run_id = p.get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return {"ok": False, "error": "run_id must be a non-empty string; pass {\"run_id\": \"<id>\"}"}
    session = p.get("session_id")
    return release_path(
        main_worktree_root(Path(repo_root)), run_id, p.get("path"), p.get("reason"),
        session if isinstance(session, str) else "",
    )
