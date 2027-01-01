"""Fire the continuation run a bug blitz owes for the rows its agent-call cap did not admit.

`spool` queues the record when the parent run closes; `mint_and_fire` emits the child through
`submit_bug_blitz.evaluate(continuation=...)` and starts it with `headless.start(args=fire_args)`;
`sweep` recovers a record whose parent died before it spooled.

invariant: `continuation.fire.json` beside the record is created O_EXCL once and holds the child
stamp before anything is emitted, so every retry reuses one child and nothing mints a second.

invariant: while the asking Claude Code session may still be there, it is told once to start the child; nothing is started.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Collection, Mapping, Optional

from coordinator_core.ask_spool import record as spool_record
from coordinator_core.bug_blitz.continuation import CONTINUATION_FILE
from coordinator_core.bug_blitz.contract import SCRATCH_ROOT, blitz_script_rel

FIRE_MARKER_FILE = "continuation.fire.json"
SPOOL_REASON = "bug-blitz continuation"
_STUB = "coordinator:bug-blitz"
_RECORD_FILE = CONTINUATION_FILE
SWEEP_LOOKBACK_S = 7 * 24 * 3600
_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"
BACKOFF_BASE_S = 60
BACKOFF_MAX_S = 3600
HELD_NOTICE_PERIOD_S = 6 * 3600

Evaluate = Callable[..., dict]
Start = Callable[..., dict]


class ContinuationRefused(Exception):
    """The submit hook answered the continuation with no run."""


def _run_dir(root: Path, stamp: str) -> Path:
    return root / SCRATCH_ROOT / stamp


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def read_marker(run_dir: Path) -> Optional[dict]:
    """The fire marker beside the record, `{}` when created but unreadable, None when absent."""
    path = Path(run_dir) / FIRE_MARKER_FILE
    return _read_json(path) if path.exists() else None


def _write_marker(run_dir: Path, state: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    atomic_write_bytes(
        Path(run_dir) / FIRE_MARKER_FILE, (json.dumps(state, sort_keys=True) + "\n").encode("utf-8"), preserve_mode=False
    )


def owed(run_dir: Path) -> bool:
    """True when the dir holds a continuation record whose child has not fired."""
    if not (Path(run_dir) / _RECORD_FILE).is_file():
        return False
    marker = read_marker(run_dir)
    if marker is None:
        return True
    return not marker.get("fired")


def _backoff_s(attempts: int) -> float:
    """Seconds to wait after the `attempts`-th failed start; a duration bound, never an attempt bound."""
    return float(min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** max(0, min(attempts, 16) - 1)))


def _owed_dirs(root: Path, now: float) -> list[Path]:
    """Run dirs under `SCRATCH_ROOT` that hold an owed record and were touched within `SWEEP_LOOKBACK_S`.

    A dir whose marker carries `fire_failed` is a known pending retry: it stays live at any age."""
    found: list[Path] = []
    try:
        with os.scandir(root / SCRATCH_ROOT) as it:
            for entry in it:
                try:
                    if not entry.is_dir():
                        continue
                    path = Path(entry.path)
                    recent = now - entry.stat().st_mtime <= SWEEP_LOOKBACK_S
                    if owed(path) and (recent or (read_marker(path) or {}).get("fire_failed")):
                        found.append(path)
                except OSError:
                    continue
    except OSError:
        return []
    return found


def has_owed(repo_root: Any, now: Optional[float] = None) -> bool:
    """True when some run dir holds a continuation record not yet fired. Stats only; spawns nothing."""
    return bool(_owed_dirs(Path(repo_root), time.time() if now is None else now))


def spool(repo_root: Any, run_id: str) -> bool:
    """Queue the parent run's continuation for the drain; True when a new entry was written.

    False when the run owes none, its child already fired, or an entry for it already exists."""
    root = Path(repo_root)
    try:
        run_dir = _run_dir(root, run_id)
    except ValueError:
        return False
    if not owed(run_dir):
        return False
    from coordinator_core.bug_blitz.continuation import read_record

    rec = read_record(run_dir)
    if rec is None:
        return False
    payload = json.dumps(
        {
            "tool_name": "Workflow",
            "tool_input": {"name": _STUB, "args": {"targets": f"continuation:{run_id}"}},
            "session_id": rec.get("session_id") or "",
            "tool_use_id": f"continuation:{run_id}",
            "cwd": str(root),
            "continuation": rec,
        },
        sort_keys=True,
    ).encode("utf-8")
    _, created = spool_record.spool_ask(
        str(root),
        payload,
        session_id=str(rec.get("session_id") or ""),
        tool_use_id=f"continuation:{run_id}",
        reason=SPOOL_REASON,
    )
    return created


def _child_stamp(root: Path, parent: str) -> str:
    """A fresh run stamp later than now whose scratch dir does not exist; never the parent's."""
    moment = datetime.now(timezone.utc).replace(microsecond=0)
    while True:
        stamp = moment.strftime(_STAMP_FORMAT)
        if stamp != parent and not _run_dir(root, stamp).exists():
            return stamp
        moment += timedelta(seconds=1)


def _claim_marker(run_dir: Path, parent_root: Path, parent: str) -> tuple[Optional[dict], bool]:
    """(marker state, created): create the marker O_EXCL with a fresh child stamp, else read the existing one."""
    path = run_dir / FIRE_MARKER_FILE
    state = {"child_stamp": _child_stamp(parent_root, parent), "attempts": 0}
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return read_marker(run_dir), False
    try:
        os.write(fd, (json.dumps(state, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    return state, True


def _fire_cause(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:200]}"


def _emit_child(root: Path, rec: Mapping[str, Any], child: str, evaluate: Optional[Evaluate]) -> dict:
    """The child's `{script_path, sha256, fire_args}` from the submit hook's continuation mode."""
    if evaluate is None:
        from coordinator_core.hooks.submit_bug_blitz import evaluate as evaluate_fn
    else:
        evaluate_fn = evaluate
    parent = str(rec["parent_stamp"])
    envelope = evaluate_fn(
        {
            "tool_name": "Workflow",
            "tool_input": {"name": _STUB, "args": {"targets": f"continuation:{parent}"}},
            "session_id": str(rec.get("session_id") or ""),
            "tool_use_id": f"continuation:{parent}",
            "cwd": str(root),
        },
        continuation=rec,
        run_id=child,
    )
    hso = envelope.get("hookSpecificOutput") if isinstance(envelope, dict) else None
    hso = hso if isinstance(hso, dict) else {}
    updated = hso.get("updatedInput")
    if hso.get("permissionDecision") != "allow" or not isinstance(updated, dict) or not updated.get("scriptPath"):
        raise ContinuationRefused(str(hso.get("permissionDecisionReason") or "the submit hook answered without a run")[:300])
    script = str(updated["scriptPath"])
    fire_args = updated.get("args")
    if not isinstance(fire_args, dict):
        raise ContinuationRefused("the submit hook answered without fire args")
    return {
        "script_path": script,
        "sha256": hashlib.sha256(Path(script).read_bytes()).hexdigest(),
        "fire_args": fire_args,
    }


def _start(root: Path, child: str, emitted: Mapping[str, Any], rec: Mapping[str, Any], start: Optional[Start]) -> dict:
    if start is None:
        from coordinator_core.ops.workflow_fire import headless

        start = headless.start
    handle = start(
        emitted["script_path"],
        cwd=str(root),
        args=emitted["fire_args"],
        run_id=child,
        backend=str(rec.get("backend") or "claude"),
        expected=emitted["sha256"],
    )
    handle = handle if isinstance(handle, dict) else {}
    if handle.get("state") == "exited" and handle.get("execution_started") is False:
        raise RuntimeError(f"fire {handle.get('fire_id')} exited before execution: {handle.get('startup_log_tail') or ''}"[:300])
    return handle


def _tell_owner(root: Path, owner: str, child: str, emitted: Mapping[str, Any]) -> bool:
    from coordinator_core.ops.dispatch_emit import handoff_start

    text = (f"Run {child} takes the rows your bug blitz had no room for, and it is yours to start. Start it with the "
            f"Workflow tool: scriptPath {emitted['script_path']}, args {json.dumps(emitted['fire_args'], sort_keys=True)}")
    return handoff_start.notify(root, child, owner, "continuation-start", text)


def _was_taken(root: Path, child: str) -> bool:
    """True when the child's token shows that somebody got to work on it."""
    from coordinator_core.ops.dispatch_emit import run_token

    return any(run_token._present(root, child, **{kind: True}) for kind in ("claimed", "spent", "halted", "retired"))


def mint_and_fire(
    repo_root: Any,
    rec: Mapping[str, Any],
    *,
    evaluate: Optional[Evaluate] = None,
    start: Optional[Start] = None,
    now: Optional[float] = None,
) -> dict:
    """Emit and fire the child run for continuation record `rec`; `{status, child_stamp, ...}`.

    status `fired` (this call started it), `already` (a marker says it was started or is being),
    `theirs` (the asking session may still be there: it is told, and the record stays owed),
    `held` (a start failed or its backoff deadline has not passed; `fire_failed` names the cause and
    `retry_at` the deadline). No attempt count stops a run: a later call past `retry_at` starts the same
    child, because the marker keeps the child stamp and the emitted script."""
    root = Path(repo_root)
    clock = time.time() if now is None else now
    parent = str(rec["parent_stamp"])
    run_dir = _run_dir(root, parent)
    state, created = _claim_marker(run_dir, root, parent)
    if state is None:
        return {"status": "already"}
    if not created and state.get("fired"):
        return {"status": "already", "child_stamp": state.get("child_stamp"), "fired": state["fired"]}
    if not state.get("child_stamp"):
        state = {**state, "child_stamp": _child_stamp(root, parent)}
    attempts = int(state.get("attempts") or 0)
    retry_at = float(state.get("retry_at") or 0.0)
    if state.get("fire_failed") and clock < retry_at:
        return {"status": "held", "child_stamp": state["child_stamp"], "fire_failed": state["fire_failed"], "retry_at": retry_at}
    child = str(state["child_stamp"])
    from coordinator_core.ask_spool.handoff_watch import _may_be_there

    owner = str(rec.get("session_id") or "")
    if state.get("told") and _was_taken(root, child):
        state = {k: v for k, v in state.items() if k != "fire_args"}
        _write_marker(run_dir, {**state, "fired": True})
        return {"status": "already", "child_stamp": child, "fired": True}
    theirs = bool(owner) and _may_be_there(root, owner)
    if theirs and state.get("told"):
        return {"status": "theirs", "child_stamp": child}
    if not theirs:
        state = {**state, "attempts": attempts + 1}
        _write_marker(run_dir, state)
    try:
        emitted = {k: state[k] for k in ("script_path", "sha256", "fire_args")} if state.get("fire_args") else None
        if emitted is None:
            emitted = _emit_child(root, rec, child, evaluate)
            state = {**state, **emitted}
            _write_marker(run_dir, state)
        if theirs:
            if _tell_owner(root, owner, child, emitted):
                state = {k: v for k, v in state.items() if k not in ("fire_failed", "retry_at")}
                _write_marker(run_dir, {**state, "told": clock})
            return {"status": "theirs", "child_stamp": child}
        handle = _start(root, child, emitted, rec, start)
    except Exception as exc:  # noqa: BLE001 - typed onto the marker; a later call past the deadline retries
        retry_at = clock + _backoff_s(state["attempts"])
        state = {**state, "fire_failed": _fire_cause(exc), "retry_at": retry_at}
        _write_marker(run_dir, state)
        return {"status": "held", "child_stamp": child, "fire_failed": state["fire_failed"], "retry_at": retry_at}
    state = {k: v for k, v in state.items() if k not in ("fire_args", "fire_failed", "retry_at", "noticed_at")}
    state["fired"] = handle.get("fire_id") or True
    _write_marker(run_dir, state)
    return {"status": "fired", "child_stamp": child, "fired": state["fired"]}


def _parent_ended(root: Path, rec: Mapping[str, Any], run_dir: Path, now: float) -> bool:
    """True when the parent run holds nothing: its token is neither live nor claimed. A parent that
    minted no token is read as ended only once its record is older than the token TTL."""
    from coordinator_core.ops.dispatch_emit import run_token

    if not rec.get("parent_token"):
        try:
            return now - (run_dir / _RECORD_FILE).stat().st_mtime >= run_token.TTL_SECONDS
        except OSError:
            return False
    parent = str(rec.get("parent_stamp") or "")
    try:
        return not (run_token.is_live(root, parent) or run_token._read_rec(root, parent, claimed=True) is not None)
    except Exception:  # noqa: BLE001 - an unreadable token store holds the parent
        return False


def _notice_due(run_dir: Path, now: float) -> bool:
    """True once per `HELD_NOTICE_PERIOD_S` per marker; stamps `noticed_at` on the marker when it is."""
    marker = read_marker(run_dir)
    if not marker:
        return False
    if now - float(marker.get("noticed_at") or 0.0) < HELD_NOTICE_PERIOD_S:
        return False
    _write_marker(run_dir, {**marker, "noticed_at": now})
    return True


def sweep(
    repo_root: Any,
    *,
    now: Optional[float] = None,
    evaluate: Optional[Evaluate] = None,
    start: Optional[Start] = None,
    on_held: Optional[Callable[[Mapping[str, Any], dict], None]] = None,
    skip: Collection[str] = (),
) -> dict:
    """Fire the child of every owed record whose parent run has ended; counts `{fired, failed, held}`.

    Bounded to run dirs under `SCRATCH_ROOT` touched within `SWEEP_LOOKBACK_S`; a parent stamp in `skip`
    (one the caller just attempted) is left alone. A held record is counted and retried by a later sweep
    past its deadline; `on_held(record, result)` runs once per `HELD_NOTICE_PERIOD_S` per marker. Never raises."""
    from coordinator_core.bug_blitz.continuation import read_record

    root = Path(repo_root)
    clock = time.time() if now is None else now
    counts = {"fired": 0, "failed": 0, "held": 0}
    for run_dir in _owed_dirs(root, clock):
        try:
            rec = read_record(run_dir)
            if rec is None or not rec.get("parent_stamp") or rec["parent_stamp"] in skip:
                continue
            if not _parent_ended(root, rec, run_dir, clock):
                continue
            try:
                result = mint_and_fire(root, rec, evaluate=evaluate, start=start, now=clock)
            except Exception:  # noqa: BLE001 - the marker holds the cause; the next sweep retries
                counts["failed"] += 1
                continue
            if result["status"] == "fired":
                counts["fired"] += 1
            elif result["status"] == "held":
                counts["held"] += 1
                if on_held is not None and _notice_due(run_dir, clock):
                    on_held(rec, result)
        except Exception:  # noqa: BLE001 - one unreadable dir never blocks the rest
            continue
    return counts


__all__ = [
    "FIRE_MARKER_FILE",
    "ContinuationRefused",
    "has_owed",
    "mint_and_fire",
    "owed",
    "read_marker",
    "spool",
    "sweep",
]
