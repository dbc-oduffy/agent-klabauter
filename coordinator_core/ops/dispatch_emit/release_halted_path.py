"""``dispatch.release_halted_path``: the sanctioned per-path release of one halted run's hold.

Params: ``{"run_id": str, "path": str, "reason": str, "session_id"?: str}``; ``reason`` is required
and non-blank. Reply on success: ``{ok, run_id, path, released, reason, park_reevaluation}``; a repeat release is
``released: false`` and echoes the FIRST recorded reason. A halted run that neither withholds nor declares the
path replies ``{ok: true, released: false, reason: "not-held"}``: its hold is already gone. On those three halted
replies ``park_reevaluation`` lists each un-started waiter parked on the run (``stage_wait.release_on_holder_release``:
``{waiter, owner, action: "release-uncontended"|"still-held", started?}``); a waiter drops the run only when
``pause_resume.wait_released`` holds, and a failed re-evaluation adds ``park_reevaluation_error`` without failing
the release. The path moves out of the marker's
``run_artifacts.withheld`` into ``released_paths[path] = {reason, session, at}``; ``status`` stays
``halted`` and every other withheld path keeps holding. A path is accepted when the run withholds it or
its ``manifest.json`` declares it in a row's ``writes``. A landed run holds nothing: the reply is
``{ok: true, released: false, reason: "recorded-landed"}`` and nothing is written; a run that is neither
halted nor landed is refused, except a superseded run, which owns no hold: its reply is
``{ok: true, released: false, reason: "recorded-superseded"}``, and the path also leaves its
``run_artifacts.withheld`` (recorded in ``released_paths``) and its halt-withheld entry, so peers stop attributing
it to that run; status, evidence and other paths stay, and a path neither record names writes nothing. A markerless run
that never staged (no manifest; run-stage absent or ``minted``) and still declares the path in the live write
index releases just that path from the declaration, journalled ``{reason, session, at}`` in
``orphan-released-paths.json`` under its record dir (a repeat replies ``released: false`` with the first reason);
a live or claimed token of that run refuses and changes nothing. Any other markerless run is first settled
through ``abandoned_runs.mark_abandoned_if_stopped`` (owner dead, never started, or no owner signal of any kind, and no live owner, stage, fire or token),
then released as a halted run; a run that predicate leaves untouched is refused. A release ends a run found dead
(marker ``abandoned``): its reason names the op and the session, and no sweep restarts it. Reads one
run's marker and manifest, writes the marker through the halted_run writer (a superseded release also the
halt-withheld entry); no spawn, no git call.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.release_halted_path"
ORPHAN_RELEASE_JOURNAL = "orphan-released-paths.json"
RELEASE_RECORDED_SUPERSEDED = "recorded-superseded"
RELEASE_NOT_HELD = "not-held"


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


def _with_park_reevaluation(root: Path, run_id: str, reply: dict) -> dict:
    """`reply` plus `park_reevaluation`: the holder's parked waiters re-evaluated through the wait_released check.
    A failure adds `park_reevaluation_error` and leaves the release reply ok."""
    try:
        from coordinator_core.ops.dispatch_emit import stage_wait

        return {**reply, "park_reevaluation": stage_wait.release_on_holder_release(Path(root), run_id)}
    except Exception as exc:  # noqa: BLE001 -- the release stands; the waiters stay parked
        return {**reply, "park_reevaluation": [], "park_reevaluation_error": f"{type(exc).__name__}: {exc}"}


def _release_never_staged(root: Path, rdir: Path, run_id: str, rel: str, reason: str, session_id: str) -> Optional[dict]:
    """The reply for a markerless run that never staged (no manifest, run-stage absent or `minted`), or None
    when the run is not that shape or holds no declaration of `rel` (the caller refuses as before).
    A live or claimed token of the run refuses; otherwise `rel` leaves the run's live-index declaration and
    the release is journalled in `ORPHAN_RELEASE_JOURNAL` under the run's record dir."""
    from coordinator_core.ops.dispatch_emit import live_run_writes, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE, _read_json_object

    stage = _read_json_object(rdir / RUN_STAGE_FILE)
    if (rdir / "manifest.json").exists() or (stage and stage.get("stage") != "minted"):
        return None
    journal_path = rdir / ORPHAN_RELEASE_JOURNAL
    journal = _read_json_object(journal_path) or {}
    first = journal.get(rel)
    if isinstance(first, dict):
        return {"ok": True, "run_id": run_id, "path": rel, "released": False, "reason": first.get("reason")}
    if not live_run_writes.declared_in_index(root, run_id, rel):
        return None
    if run_token.is_live(root, run_id) or run_token._read_rec(root, run_id, claimed=True) is not None:
        return {"ok": False, "error": f"run {run_id} still has a live fire; its declaration of {rel} cannot be released until the fire ends"}
    journal[rel] = {"reason": reason, "session": session_id, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    tmp = journal_path.with_name(journal_path.name + ".tmp")
    tmp.write_text(json.dumps(journal, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(journal_path)
    if not live_run_writes.index_release_path(root, run_id, rel):
        journal.pop(rel)
        tmp.write_text(json.dumps(journal, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp.replace(journal_path)
        return {"ok": False, "error": f"could not drop {rel} from run {run_id}'s live write declaration; nothing released"}
    return {"ok": True, "run_id": run_id, "path": rel, "released": True, "reason": reason}


def _stage_last_signal(stage_path: Path) -> float:
    """Epoch seconds of the run's latest own stage stamp (`last_activity_at`, `started_at`, `plan_started_at`),
    else the stage file's mtime: a copied or rewritten file with an old stamp is not fresh activity."""
    from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object
    from coordinator_core.warm import live_runs

    stamps = []
    for key in ("last_activity_at", "started_at", "plan_started_at"):
        parsed = live_runs._parse_ts((_read_json_object(stage_path) or {}).get(key))
        if parsed is not None:
            stamps.append(parsed.timestamp())
    return max(stamps) if stamps else stage_path.stat().st_mtime


def settle_stopped(root: Path, run_id: str, *, op: str = OP_NAME, session_id: Optional[str] = None) -> bool:
    """Mark a markerless, non-terminal run `abandoned` when nothing executes it; True when the marker was written.
    `abandoned_runs.mark_abandoned_if_stopped` settles an owner-dead or never-started run. A run whose owner reads
    unknown with no signal at all (no fire, token, live session or fresh stage; its stage file older than the
    freshness window) is settled the same way; any live signal leaves it untouched."""
    from coordinator_core.ops.dispatch_emit import abandoned_runs, halted_run, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_STAGE_FILE
    from coordinator_core.warm import live_runs

    if abandoned_runs.mark_abandoned_if_stopped(root, run_id, op=op, session_id=session_id):
        return True
    rec = root / RECORD_DIR_ROOT / run_id
    try:
        if not rec.is_dir() or (rec / halted_run.HALTED_FILE).exists() or abandoned_runs._terminal_state(root, run_id):
            return False
        if live_runs.run_holds_paths(root, run_id)[1] != "owner-unknown":
            return False
        if live_runs.run_owner_holds(root, run_id) or live_runs.run_stage_live(root, run_id) or halted_run.fire_live(root, run_id):
            return False
        if run_token.is_live(root, run_id) or run_token._read_rec(root, run_id, claimed=True) is not None:
            return False
        if time.time() - _stage_last_signal(rec / RUN_STAGE_FILE) <= live_runs.FRESHNESS_WINDOW.total_seconds():
            return False
        if not halted_run.record_unrecorded_halt(
            rec,
            {"halted": abandoned_runs.HALTED_KIND, "sizing_rel": abandoned_runs._run_sizing(rec), "reason": halted_run.released_reason(op, session_id, "run stopped with no owner signal and no halt record")},
        ):
            return False
    except Exception:  # noqa: BLE001 -- doubt leaves the run untouched
        return False
    abandoned_runs.write_dead_outcome(root, run_id)
    return True


def _terminal_reason(rdir: Path, marker: Optional[dict]) -> Optional[str]:
    """`recorded-landed` / `recorded-superseded` when the run is over for good, else None. Pure read."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.halted_hold_release import RELEASE_RECORDED_LANDED

    if _landed(rdir, marker):
        return RELEASE_RECORDED_LANDED
    if marker and marker.get("status") == halted_run.STATUS_SUPERSEDED:
        return RELEASE_RECORDED_SUPERSEDED
    return None


def _forget_superseded_path(root: Path, rdir: Path, run_id: str, marker: dict, rel: str, reason: str, session_id: str) -> None:
    """Drop `rel` from a superseded run's withheld map and halt-withheld entry; writes nothing when neither names it."""
    from coordinator_core.ops.dispatch_emit import halted_run, halted_withheld_index
    from coordinator_core.ops.dispatch_emit.halted_hold_release import RELEASED_PATHS_FIELD

    artifacts = marker.get("run_artifacts") if isinstance(marker.get("run_artifacts"), dict) else {}
    withheld = artifacts.get("withheld") if isinstance(artifacts.get("withheld"), dict) else {}
    keys = {k for k in withheld if _norm(k) == rel}
    entry = halted_withheld_index.run_entry(root, run_id)
    listed = entry is not None and any(_norm(p) == rel for p in entry.paths)
    if keys or listed:
        released = marker.get(RELEASED_PATHS_FIELD)
        halted_run._write(rdir, {
            **marker,
            "run_artifacts": {**artifacts, "withheld": {k: v for k, v in withheld.items() if k not in keys}},
            RELEASED_PATHS_FIELD: {
                rel: _release_record(reason, session_id),
                **(released if isinstance(released, dict) else {}),  # the first reason given for a path stays
            },
        })
    if listed:
        # invariant: the old `at_ns` stays older than the marker; a fresh entry reads as a still-halted run.
        halted_withheld_index.add_run(root, run_id, [p for p in entry.paths if _norm(p) != rel], at_ns=entry.at_ns)


def _release_record(reason: str, session_id: str) -> dict:
    return {"reason": reason, "session": session_id, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}


def _path_not_held(rdir: Path, marker: dict, rel: str) -> Optional[tuple]:
    """For a halted `marker`: `(first released reason, raw)` when `rel` was already released, `(not-held, ...)`
    when the run neither withholds nor declares it, else None (held). Pure read."""
    from coordinator_core.ops.dispatch_emit.halted_hold_release import RELEASED_PATHS_FIELD
    from coordinator_core.ops.dispatch_emit.halted_withheld_index import _manifest_declared

    released = marker.get(RELEASED_PATHS_FIELD)
    first = released.get(rel) if isinstance(released, dict) else None
    if isinstance(first, dict):
        return (first.get("reason"),)
    artifacts = marker.get("run_artifacts") if isinstance(marker.get("run_artifacts"), dict) else {}
    withheld = artifacts.get("withheld") if isinstance(artifacts.get("withheld"), dict) else {}
    if any(_norm(k) == rel for k in withheld) or rel in {_norm(p) for p in _manifest_declared(rdir)}:
        return None
    return (RELEASE_NOT_HELD,)


def hold_reason(root: Path, run_id: str, path: str) -> Optional[str]:
    """None when `run_id` holds `path`; else the not-held reason `release_path` answers (`recorded-landed`,
    `recorded-superseded`, the first released reason, `not-held`). Read-only (never settles or writes); an
    unreadable record or any error answers None: the hold stands. A run with no halted marker that is not
    landed (a live declaring run) holds."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        rel = _norm(path)
        if not rel:
            return None
        rdir = record_dir(Path(root), run_id)
        marker = halted_run.read_strict(rdir)
        terminal = _terminal_reason(rdir, marker)
        if terminal:
            return terminal
        if not marker or marker.get("status") != halted_run.STATUS_HALTED:
            return None
        hit = _path_not_held(rdir, marker, rel)
        if hit is None:
            return None
        reason = hit[0]
        return reason if isinstance(reason, str) and reason else "released"
    except Exception:  # noqa: BLE001 -- the hold stands
        return None


def release_call(root: Path, run_id: str, path: str) -> Optional[str]:
    """The ``dispatch.release_halted_path`` call that frees ``run_id``'s hold on ``path``, as refusal
    text; None when the op would not release it (run not ``halted``, or ``hold_reason`` answers) or the
    marker cannot be read. Read-only; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import halted_run
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        rel = _norm(path)
        marker = halted_run.read_strict(record_dir(Path(root), run_id))
        if not rel or not marker or marker.get("status") != halted_run.STATUS_HALTED:
            return None
        if hold_reason(root, run_id, rel) is not None:
            return None
        params = {"run_id": run_id, "path": rel, "reason": "<why this halt no longer protects the path>"}
        return f"{OP_NAME} {json.dumps(params)}"
    except Exception:  # noqa: BLE001 -- no call is named
        return None


def _release_suffix(root: Path, run_id: Optional[str], path: str) -> str:
    """``"; release with <call>"`` when ``release_call`` names one for ``run_id``'s hold on ``path``, else ``""``."""
    call = release_call(root, run_id, path) if run_id else None
    return f"; release with {call}" if call else ""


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
        from coordinator_core.ops.dispatch_emit.halted_hold_release import RELEASED_PATHS_FIELD

        rdir = record_dir(Path(root), run_id)
        marker = halted_run.read_strict(rdir)
        terminal = _terminal_reason(rdir, marker)
        if terminal:
            if terminal == RELEASE_RECORDED_SUPERSEDED:
                _forget_superseded_path(Path(root), rdir, run_id, marker, rel, reason.strip(), session_id)
            return {"ok": True, "run_id": run_id, "path": rel, "released": False, "reason": terminal}
        if not marker:
            orphan = _release_never_staged(root, rdir, run_id, rel, reason.strip(), session_id)
            if orphan is not None:
                return orphan
            if settle_stopped(Path(root), run_id, session_id=session_id):
                reply = release_path(root, run_id, path, reason, session_id)
                from coordinator_core.ops.dispatch_emit.run_record_set import commit_run_record

                committed = commit_run_record(Path(root), Path(root), run_id, f"warp: record abandoned run {run_id}")
                return {**reply, "record_commit": committed} if committed else reply
        if marker is None or marker.get("status") != halted_run.STATUS_HALTED:
            hint = f". To land it past a differing kept blob, pass dropped=[\"{rel}\"] to dispatch.record_halted_run_landed" if marker else ""
            return {"ok": False, "error": f"run {run_id} is neither halted nor landed; only a halted run's hold can be released{hint}"}
        not_held = _path_not_held(rdir, marker, rel)
        if not_held is not None:
            return _with_park_reevaluation(
                root, run_id, {"ok": True, "run_id": run_id, "path": rel, "released": False, "reason": not_held[0]}
            )
        released = marker.get(RELEASED_PATHS_FIELD)
        released = dict(released) if isinstance(released, dict) else {}
        artifacts = marker.get("run_artifacts") if isinstance(marker.get("run_artifacts"), dict) else {}
        withheld = artifacts.get("withheld") if isinstance(artifacts.get("withheld"), dict) else {}
        keys = [k for k in withheld if _norm(k) == rel]
        released[rel] = _release_record(reason.strip(), session_id)
        marker["run_artifacts"] = {**artifacts, "withheld": {k: v for k, v in withheld.items() if k not in keys}}
        marker[RELEASED_PATHS_FIELD] = released
        halted_run._write(rdir, marker)
        reply = _with_park_reevaluation(
            root, run_id, {"ok": True, "run_id": run_id, "path": rel, "released": True, "reason": reason.strip()}
        )
        from coordinator_core.ops.dispatch_emit import abandoned_runs

        if abandoned_runs.end_released(Path(root), run_id, OP_NAME, session_id):
            from coordinator_core.ops.dispatch_emit.run_record_set import commit_run_record

            committed = commit_run_record(Path(root), Path(root), run_id, f"warp: record released run {run_id}")
            return {**reply, "record_commit": committed} if committed else reply
        return reply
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
