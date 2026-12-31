"""``dispatch.minted_run``: start, refresh or abandon a run left at stage ``minted``.

Params: ``{run_id: str, action: "start" | "refresh" | "recompose" | "abandon", dry_run?: bool, initial_only?: bool}``; ``{sizing: str}`` stands for ``run_id``
and names the halted run of that sizing (``halted_run.halted_run_to_resume``). A ``run_failed`` halt of a run that
never staged is startable and abandonable.
``initial_only: true`` requires an explicit run id and an owned, never-started initial launch. It returns
an initial start receipt once, without reviving a halt, binding a token to another script or recomposing a script.
Reply: ``{ok, run_id, action, fire_args | null, landed_sha | null, refusal | null}``; a refusal
carries ``ok: false`` and a one-line ``refusal`` naming the cause. ``start`` returns ``script_path`` as an absolute path, a
stage-loop start script under ``scratch/warp``: it needs no args (it carries
``repoRoot``/``runToken`` and follows ``stage_pending`` into the staged twin); ``fire_args`` is null and
``run_script`` names the run's own script, which is never fired directly. A run script that holds its own
``workflow()`` reader is the exception: ``script_path`` is that script and ``fire_args`` its args, fired
top-level so the reader is the only nesting level. ``abandon`` writes the halt
marker, discards the run token and lands the record through ``abandoned_runs`` (``run_ids=[run_id]``).
``refresh`` is for a minted run whose script was re-emitted after its token was minted (or whose token was
discarded to ``retired``): it drops the stale escrow, re-mints a token bound to the run script under the same
run id (the replaced live record is retired; a stale retired receipt with no live record is superseded), escrows
it and then answers as ``start`` does. A run whose token is claimed or spent refuses ``run-started`` and names
the abandon. ``recompose`` re-runs the run's emit with its recorded params and, when they carry an ``em_context_digest``,
``ask_brief`` re-composed from the EM context recorded under it (``em_context_record``); params with no digest are
re-emitted unchanged. It re-mints the token bound to the rewritten script under the same run id and answers as
``start``; the same ``run-started`` refusal applies, and no recorded params, or a digest with no recorded body, refuses
``params-unrecorded`` or ``record-missing``.
The reap holds a run younger than its quiet window, so a fresh abandon replies ``landed_sha: null`` and
``note`` names the reap's skip reason; the halt marker still blocks any start.
A ``start`` reply also carries ``fire_params``, the ``workflow.fire`` route (``script_path``, ``expected`` sha256,
``executor``, ``backend``, ``args``, ``run_id``) for the script it names. The reply shows the run token only when the named
script is started top-level and must be given it.

``start`` does not start the run. Every successful start-shaped reply (also ``refresh`` and ``recompose``) carries
``started: false``, a ``message`` saying so, and ``next_action`` (``kind``, ``command``), the one starting call:
``native-workflow`` (``Workflow({scriptPath, args})`` with the real args) for an attended Claude Code caller;
``workflow-fire`` (headless, not shown in the TUI) for a caller with no native path or an autonomous session;
``unavailable`` with a ``reason`` when no route could be built; ``engine-ask-refire`` for a staged run whose
refire close was voided (``Workflow`` or headless ``engine_ask.submit`` by the same caller rule, and no
command with a ``reason`` when no sizing is recorded). A ``dry_run`` of a minted run prepared nothing and its
``next_action`` (``minted-run-start``) is the real ``start``.

An id with no run dir and no token that a parent record lists and ``release_view`` reads as released (the
``research.close`` ``released_runs``) answers ``start`` ok with ``released: true``, ``sizing`` and a ``next_action``
submitting that sizing (``engine-ask``, or headless ``engine-ask-submit`` with no native path or in an autonomous
session). ``abandon`` marks only that run ``halted`` (its sibling status and its parent record
entry); a later ``start`` refuses ``run-abandoned`` and a second ``abandon`` replies ok. A waiting, started,
landed, superseded or unreadable run is never read as released.

``abandon`` on an id with no run dir (announced, never written) only discards its token and replies
ok; with no token either it refuses ``run-not-found``. ``start`` on it always refuses: with a minted token it
refuses ``never-created`` (reply ``cause: never_created``) naming the ``dispatch.emit`` refire and the abandon;
with no token, ``run-not-found``. While the run's emit holds its liveness record (``emit_scope``, a live pid),
``start`` instead answers ``emit-pending`` with ``status: emit_pending`` and ``retry_after``; a dead pid reads gone.

A run is startable only while it is minted-only (``halted_run._is_shell``: no halt marker, progress record
absent or at ``minted``); a run past ``minted`` is refused. A staged run whose successorless refire close is voided
by the start is not started: the reply carries ``next_action``, the engine-ask refire of its sizing, which resumes
it in place. ``abandon`` also admits any run that has not landed (a ``halted`` or ``resumed`` marker, or none), or a
voidable refire close, with no live owner; a landed, closed or live-owned run is refused. In-process file
reads only on the refusal path; ``start`` waits up to ``SCRIPT_WAIT_SECS`` for a script an emit is still writing,
mints and escrows a run token when none is escrowed, and also writes one ``scratch/warp/defer-*.workflow.mjs`` file
(``dry_run`` does not apply to it) and appends the caller's session to run-stage ``driver_session_ids``
when one resolves; no git spawn.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Iterator, Optional

if TYPE_CHECKING:
    from coordinator_core.warp_live import WorkflowRetry

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import em_context_record, emit_failure, halt_resume_record
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, record_dir, run_stage_section
from coordinator_core.ops.dispatch_emit.halted_run import (
    HALTED_FILE, _is_shell, is_unstarted_mint_halt, revive_unstarted_supersede, write_halt_marker,
)
from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX, staged_twin_rel

OP_NAME = "dispatch.minted_run"
ACTION_START = "start"
ACTION_ABANDON = "abandon"
ACTION_REFRESH = "refresh"
ACTION_RECOMPOSE = em_context_record.RECOMPOSE_ACTION
ACTIONS = (ACTION_START, ACTION_ABANDON, ACTION_REFRESH, ACTION_RECOMPOSE)
REFUSAL_RUN_STARTED = "run-started"
REFUSAL_PARAMS_UNRECORDED = "params-unrecorded"
REFUSAL_NO_EM_CONTEXT = "no-em-context"
REFUSAL_RECORD_MISSING = "record-missing"
REFUSAL_RECOMPOSE_FAILED = "recompose-failed"

REFUSAL_BAD_PARAMS = "bad-params"
REFUSAL_NO_REPO = "no-repo-root"
REFUSAL_NOT_FOUND = "run-not-found"
REFUSAL_NEVER_CREATED = "never-created"
CAUSE_NEVER_CREATED = "never_created"
REFUSAL_PAST_MINTED = "run-past-minted"
REFUSAL_INITIAL_ONLY = "not-initial-start"
REFUSAL_NO_SCRIPT = "script-missing"
REFUSAL_REAP_FAILED = "reap-failed"
REFUSAL_NO_EXIT_CRITERION = "no-exit-criterion"
ROADMAP_MARKER_KEYS = ("roadmap_id", "roadmap_row", "roadmap_stub")
REFUSAL_CHILD_LIVE = "child-run-live"
REFUSAL_ABANDONED = "run-abandoned"
ABANDON_REASON = "minted-run-abandoned-by-em"


def reply(run_id: str, action: Optional[str], *, fire_args: Optional[dict] = None,
          landed_sha: Optional[str] = None, refusal: Optional[str] = None,
          script_path: Optional[str] = None, note: Optional[str] = None,
          abandonment: Optional[str] = None, skip_reason: Optional[str] = None,
          remedy: Optional[str] = None) -> dict:
    """The one reply shape; ``ok`` is false exactly when ``refusal`` is set. ``script_path``, ``note``,
    ``abandonment`` (``accepted`` or ``deferred``), ``skip_reason`` and ``remedy`` appear only when given."""
    out = {
        "ok": refusal is None,
        "run_id": run_id,
        "action": action,
        "fire_args": fire_args,
        "landed_sha": landed_sha,
        "refusal": refusal,
    }
    if script_path is not None:
        out["script_path"] = script_path
    if note is not None:
        out["note"] = note
    if abandonment is not None:
        out["abandonment"] = abandonment
    if skip_reason is not None:
        out["skip_reason"] = skip_reason
    if remedy is not None:
        out["remedy"] = remedy
    return out


def is_minted_only(run_dir: Path) -> bool:
    """True when ``run_dir`` exists and holds no work past ``minted`` (the halted_run shell predicate)."""
    return run_dir.is_dir() and _is_shell(run_dir)


def halted_run_refire_close(run_dir: Path) -> bool:
    """True when ``run_dir`` carries a ``superseded-by-refire`` close that a real start would void (read-only)."""
    from coordinator_core.ops.dispatch_emit import halted_run

    return halted_run._refire_evidence(halted_run._read(run_dir)) is not None


def _never_staged(run_dir: Path) -> bool:
    """True when the run's progress record never left ``minted`` (a ``halted`` stamp with no ``staged_at`` is
    that same state); an absent record counts. Unreadable reads False."""
    try:
        stage = json.loads((run_dir / "run-stage.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return isinstance(stage, dict) and "staged_at" not in stage and stage.get("stage") in (None, "minted", "halted")


SCRIPT_WAIT_SECS = 5.0
SCRIPT_POLL_SECS = 0.1


def wait_for_files(paths: "list[Path]", secs: float) -> bool:
    """True once every path is a file, polling up to ``secs``: the idle wait for an emit still writing its script and receipt."""
    deadline = time.monotonic() + secs
    while not all(p.is_file() for p in paths):
        if time.monotonic() >= deadline:
            return False
        time.sleep(SCRIPT_POLL_SECS)
    return True


def _wait_for_script(script: Path) -> bool:
    """True once ``script`` is a file, polling up to ``SCRIPT_WAIT_SECS``: an emit still writing lands it within seconds."""
    return wait_for_files([script], SCRIPT_WAIT_SECS)


REFUSAL_EMIT_PENDING = "emit-pending"
STATUS_EMIT_PENDING = "emit_pending"
EMIT_RETRY_AFTER_SECS = 2
#: How long after its token mint a run with no script, no failure record and no emit record still reads as emitting.
EMIT_MINT_GRACE_SECS = 10.0
_EMIT_LIVE_DIR = "emitting"
_EMIT_RECORD_FRESH_SECS = 2.0
_EMIT_RECORD_MAX_AGE_SECS = 1800.0


def _emit_record_path(repo_root: Path, run_id: str) -> Optional[Path]:
    """The emit liveness record of ``run_id``, beside its run token record; None for a malformed id or no record home."""
    from coordinator_core.ops.dispatch_emit import run_token

    base = run_token._record_path(Path(repo_root), run_id)
    return None if base is None else base.parent / _EMIT_LIVE_DIR / base.name


def _emit_record_aged(path: Path) -> bool:
    """True when the record file exists and is older than ``_EMIT_RECORD_MAX_AGE_SECS``."""
    try:
        return time.time() - path.stat().st_mtime > _EMIT_RECORD_MAX_AGE_SECS
    except OSError:
        return False


def _read_emit_record(path: Path) -> Optional[dict]:
    """The record's content; ``{}`` for a record still being written (younger than ``_EMIT_RECORD_FRESH_SECS``), None for none, a stale unreadable one, or one older than ``_EMIT_RECORD_MAX_AGE_SECS`` (a recycled pid must not keep a dead emit live)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        return None if time.time() - path.stat().st_mtime > _EMIT_RECORD_MAX_AGE_SECS else data
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        try:
            return {} if time.time() - path.stat().st_mtime < _EMIT_RECORD_FRESH_SECS else None
        except OSError:
            return None


def _holder_live(record: Optional[dict]) -> bool:
    from coordinator_core.group_em.session_registry import pid_alive

    if record is None:
        return False
    if not record:
        return True
    if not pid_alive(record.get("pid")):
        return False
    recorded, now = record.get("birth"), process_birth(record.get("pid"))
    return not (isinstance(recorded, (int, float)) and now is not None and abs(now - recorded) > 2.0)


EMIT_KIND_FIRST_SUBMIT = "first-submit"
EMIT_KIND_REFIRE = "refire"
_EMIT_KIND = EMIT_KIND_FIRST_SUBMIT
EXIT_CAUSE_UNOBSERVED = "exit-cause-unobserved"


def set_emit_kind(kind: Optional[str]) -> None:
    """Name the emit the next liveness records of this process belong to: ``first-submit`` (default) or ``refire`` (a dead emit was abandoned and this one replaces it)."""
    global _EMIT_KIND
    _EMIT_KIND = kind if kind in (EMIT_KIND_FIRST_SUBMIT, EMIT_KIND_REFIRE) else EMIT_KIND_FIRST_SUBMIT


def emit_kind() -> str:
    """The kind the emit records of this process carry."""
    return _EMIT_KIND


def process_birth(pid: object) -> Optional[float]:
    """Epoch seconds the process ``pid`` was created, else None (no reading, or the process is gone). Never raises."""
    try:
        import psutil

        return round(float(psutil.Process(int(pid)).create_time()), 2)  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001 - a missing birth only leaves the record without one
        return None


def record_emit_exit(repo_root: Path, run_id: str, *, exit_code: Optional[int] = None, signal_name: Optional[str] = None, error: Optional[str] = None) -> None:
    """Write the observed exit of this process's emit into its own liveness record (kept past exit), so a later reader names the cause instead of guessing. Never raises; a record another pid owns is left alone."""
    path = _emit_record_path(repo_root, run_id)
    if path is None:
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("pid") != os.getpid():
            return
        data["exit"] = {"code": exit_code, "signal": signal_name, "error": error, "at": round(time.time(), 2)}
        from coordinator_core.atomic_replace import atomic_write_bytes

        atomic_write_bytes(path, json.dumps(data).encode("utf-8"))
    except (OSError, ValueError):
        return


def observed_exit_cause(record: Optional[dict]) -> str:
    """The cause text of a dead emit's ``record``: its recorded exit, else ``exit-cause-unobserved`` (never a guessed cause)."""
    seen = (record or {}).get("exit")
    if not isinstance(seen, dict):
        return EXIT_CAUSE_UNOBSERVED
    parts = [f"{k} {seen[k]}" for k in ("signal", "code", "error") if seen.get(k) not in (None, "")]
    return "exit observed: " + (", ".join(parts) if parts else "no code or signal")


def _claim_emit_record(path: Path, run_id: str) -> Optional[str]:
    """Create the record for this call stack; its token, or None when a live holder (or an unwritable home) keeps it."""
    mine = {
        "pid": os.getpid(), "tid": threading.get_ident(), "run_id": run_id, "token": uuid.uuid4().hex,
        "birth": process_birth(os.getpid()), "kind": _EMIT_KIND,
    }
    for _ in range(2):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            if _holder_live(_read_emit_record(path)):
                return None
            path.unlink(missing_ok=True)
            continue
        except OSError:
            return None
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(json.dumps(mine).encode("utf-8"))
        except OSError:
            path.unlink(missing_ok=True)
            return None
        return mine["token"]
    return None


@contextlib.contextmanager
def emit_scope(repo_root: Path, run_id: str) -> Iterator[None]:
    """Hold the emit liveness record of ``run_id`` (this pid) for the body: written on entry, removed on exit.

    invariant: a record that cannot be written leaves the emit unmarked and never fails it; a record another live
    holder (or this call stack, nested) owns is never overwritten, and only the claimant's own token removes it."""
    path = _emit_record_path(repo_root, run_id)
    token = _claim_emit_record(path, run_id) if path is not None else None
    keep = False
    try:
        yield
    except (SystemExit, KeyboardInterrupt) as exc:
        code = exc.code if isinstance(exc, SystemExit) else None
        if token is not None and not (Path(repo_root) / RUN_DIR_ROOT / f"{run_id}{RUN_SCRIPT_SUFFIX}").is_file():
            record_emit_exit(repo_root, run_id, exit_code=code if isinstance(code, int) else None, error=type(exc).__name__)
            keep = True
        raise
    finally:
        if token is not None and path is not None and not keep:
            try:
                if (_read_emit_record(path) or {}).get("token") == token:
                    path.unlink(missing_ok=True)
            except OSError:
                pass


def _emit_in_mint_grace(repo_root: Path, run_id: str) -> bool:
    """True while a run is younger than ``EMIT_MINT_GRACE_SECS`` since its token mint and its emit has recorded no failure.
    invariant: covers the hand-off gap where the emit is running but its liveness record is not yet (or no longer) readable;
    a dead emit leaves a failure or dead-pid record that ``emit_live``/``emit_failure.read`` report first."""
    from coordinator_core.ops.dispatch_emit import run_token

    minted = run_token.minted_at(repo_root, run_id)
    if minted is None or not 0 <= time.time() - minted < EMIT_MINT_GRACE_SECS:
        return False
    return not emit_failure.read(repo_root, run_id)


def emit_live(repo_root: Path, run_id: str) -> bool:
    """True while a live pid holds the emit record of ``run_id``; a dead pid's record is removed and reads gone."""
    path = _emit_record_path(repo_root, run_id)
    if path is None:
        return False
    record = _read_emit_record(path)
    if _holder_live(record):
        return True
    if record:
        _record_dead_emit(repo_root, run_id, record)
    if record is not None or _emit_record_aged(path):
        path.unlink(missing_ok=True)
    return False


EMIT_STATUS_OP = "dispatch.emit_status"
DEAD_EMIT_RECOVERY = (
    'query {status_op} {{"run_id":"{run_id}"}}; then either {op} {{"run_id":"{run_id}","action":"abandon"}} '
    "followed by resume_paused, or re-submit the sizing refire (it resumes the same run)"
)


def dead_emit_recovery(run_id: str) -> str:
    """The exact recovery of a run whose post-mint emit died: query ``dispatch.emit_status``, then abandon and ``resume_paused``, or re-submit the sizing refire."""
    return DEAD_EMIT_RECOVERY.format(status_op=EMIT_STATUS_OP, op=OP_NAME, run_id=run_id)


def dead_emit_refusal(run_id: str, pid: object, record: Optional[dict] = None) -> str:
    """The refusal text of a run whose emit holder (``pid``) is gone with no script written: names the emit kind (``first-submit`` or ``refire``) and the observed exit cause or ``exit-cause-unobserved``; ends with ``dead_emit_recovery``."""
    kind = (record or {}).get("kind") or EMIT_KIND_FIRST_SUBMIT
    birth = (record or {}).get("birth")
    born = f", born {birth}" if birth else ""
    return (
        f"the {kind} emit of {run_id} ended without writing its script: its process (pid {pid}{born}) is gone, "
        f"{observed_exit_cause(record)}; recovery: {dead_emit_recovery(run_id)}"
    )


#: A FAT disk's 2 s time steps and a file server's own clock must not make a script look older than its emit.
_SCRIPT_CLOCK_SLACK_SECS = 5.0


def _script_of_emit(repo_root: Path, run_id: str, record: Optional[dict]) -> bool:
    """True when the run script stands and is no older than the emit process of ``record``.
    Trap: a refire's halted attempt leaves its own script under the same name until the new emit replaces it."""
    try:
        written = (Path(repo_root) / RUN_DIR_ROOT / f"{run_id}{RUN_SCRIPT_SUFFIX}").stat().st_mtime
    except OSError:
        return False
    birth = (record or {}).get("birth")
    return not ((record or {}).get("kind") == EMIT_KIND_REFIRE and isinstance(birth, (int, float)) and written < birth - _SCRIPT_CLOCK_SLACK_SECS)


def _record_dead_emit(repo_root: Path, run_id: str, record: dict) -> None:
    """Record the refusal of a run whose dead emit holder left no script of its own, and append it to the housekeeping-failures log; a script it wrote or a standing halt is left alone. A halt the refire's mint already flipped to resumed is halted again.
    Trap: ``emit_live`` removes the dead record, so this must run before the unlink."""
    if _script_of_emit(repo_root, run_id, record):
        return
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run._read(record_dir(repo_root, run_id))
        refire_flipped = record.get("kind") == EMIT_KIND_REFIRE and (marker or {}).get("status") == "resumed"
        if (marker and not refire_flipped) or live_resume_holder(repo_root, run_id) or halted_run.fire_live(repo_root, run_id):
            return
    except ValueError:
        return
    refusal = dead_emit_refusal(run_id, record.get("pid"), record)
    try:
        emit_failure.record(
            repo_root, run_id, sizing_rel=_run_sizing(repo_root, run_id), session_id=None, refusal=refusal,
        )
    except (OSError, ValueError):
        pass
    emit_failure.log_housekeeping(repo_root, __file__, refusal)


def dead_emit_run_of_sizing(repo_root: Path, sizing_rel: str) -> Optional[str]:
    """The run id of a token-held run of ``sizing_rel`` whose emit died without writing its script: its emit record names a gone pid (or the failure is already recorded as ``run_failed``), the run never staged, and no run script stands. None when there is none, a live emit holds the run, or a read fails."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rel = run_token.normalize_sizing_rel(Path(repo_root), sizing_rel)
    if not rel:
        return None
    try:
        for rec in run_token.live_records(Path(repo_root)):
            named, run_id = rec.get("sizing_rel"), rec["run_id"]
            if not isinstance(named, str) or run_token.normalize_sizing_rel(Path(repo_root), named) != rel:
                continue
            path = _emit_record_path(Path(repo_root), run_id)
            held = _read_emit_record(path) if path is not None else None
            if _script_of_emit(repo_root, run_id, held):
                continue
            run_dir = record_dir(Path(repo_root), run_id)
            if not run_dir.is_dir():
                continue
            if not _never_staged(run_dir):
                # A staged run is never abandoned: its dead refire is recorded as a halt, which the next refire resumes.
                if held:
                    emit_live(Path(repo_root), run_id)
                continue
            if held is not None and _holder_live(held):
                continue
            if held is not None or emit_failure.read(Path(repo_root), run_id):
                return run_id
    except (OSError, ValueError):
        return None
    return None


def _adopt_dead_emit_stage(repo_root: Path, run_id: str, session_id: str) -> None:
    """Adopt the stage of a dead-emit run to ``session_id`` and log the takeover; a missing stage or a failed write is left as it stands."""
    from coordinator_core.ops.dispatch_emit import resume_gate
    from coordinator_core.ops.dispatch_emit.ask_contract import adopt_run_stage_at, read_run_stage, record_dir

    stage = read_run_stage(repo_root, run_id) or {}
    driver = stage.get("session_id")
    if not isinstance(driver, str) or not driver or driver == session_id:
        return
    rd = record_dir(repo_root, run_id)
    try:
        adopt_run_stage_at(rd, session_id)
        resume_gate.record_takeover(rd, driver, session_id, "the run's emit died before any script was written; nothing was driven")
    except (OSError, ValueError):
        return


def abandon_dead_emit(repo_root: Path, run_id: str, adopt_by: Optional[str] = None) -> bool:
    """Abandon the run ``run_id`` whose emit died (the ``abandon`` action, in-process) and drop its dead emit record; True when the abandon landed.

    ``adopt_by``: the submitting session. A run whose emit died never had a script to drive, so a recorded
    driver other than ``adopt_by`` (a chained second handoff resubmits from its own session) holds nothing:
    the run's stage is adopted by ``adopt_by`` and the takeover logged, so the resume gate does not refuse the re-emit."""
    path = _emit_record_path(repo_root, run_id)
    try:
        result = _abandon(repo_root, run_id, False)
    except (OSError, ValueError):
        return False
    if adopt_by:
        _adopt_dead_emit_stage(repo_root, run_id, adopt_by)
    if path is not None:
        path.unlink(missing_ok=True)
    return bool(isinstance(result, dict) and result.get("ok"))


def emit_held_by_other(repo_root: Path, run_id: str) -> bool:
    """True when a live emit of ``run_id`` runs on another thread or process; this call stack's own (nested) hold reads False."""
    path = _emit_record_path(repo_root, run_id)
    if path is None:
        return False
    record = _read_emit_record(path)
    if not _holder_live(record):
        return False
    return not (record and record.get("pid") == os.getpid() and record.get("tid") == threading.get_ident())


STATUS_RESUME_LIVE = "resume_live"


def live_resume_holder(repo_root: Path, run_id: str) -> Optional[dict]:
    """``{pid, fire_id, script_path}`` of a live fire executing ``run_id``'s ``resume-script.workflow.mjs``, else None.

    A fire is live only on a positive witness: its record is ``running`` and its pid is alive; a ``pending`` reservation
    (no pid) and an elapsed-time window are never a witness. ``script_path`` is repo-relative
    when it sits under ``repo_root``. Reads fire records only; never raises on an unreadable registry."""
    from coordinator_core.ops.dispatch_emit.run_script import RESUME_SCRIPT_FILE
    from coordinator_core.ops.dispatch_emit.staged_stall import fire_records_for_run
    from coordinator_core.group_em.session_registry import pid_alive

    for _, record in fire_records_for_run(Path(repo_root), run_id):
        script = record.get("script_path")
        if not isinstance(script, str) or script.replace("\\", "/").rsplit("/", 1)[-1] != RESUME_SCRIPT_FILE:
            continue
        state, pid = record.get("state"), record.get("pid")
        if state == "running" and pid_alive(pid):
            try:
                script = Path(script).relative_to(Path(repo_root)).as_posix()
            except ValueError:
                pass
            return {"pid": pid, "fire_id": record.get("fire_id"), "script_path": script}
    return None


def resume_live_reply(run_id: str, holder: dict) -> dict:
    """The typed answer for a refire that reaches a run whose resume script is executing: no script is composed."""
    return {
        "run_id": run_id, "path": "", "status": STATUS_RESUME_LIVE, "pid": holder.get("pid"),
        "script_path": holder.get("script_path"),
        "message": (
            f"run {run_id} is resuming: {holder.get('script_path')} is executing (pid {holder.get('pid')}); "
            f"no second script is emitted for it. Wait for that fire to end, then refire."
        ),
    }


def emit_pending_reply(run_id: str, action: Optional[str] = ACTION_START) -> dict:
    """The typed wait answer for a request that arrives while the run's emit is live: ``status``/``retry_after`` ride the reply."""
    out = reply(run_id, action, refusal=(
        f"{REFUSAL_EMIT_PENDING}: the emit of {run_id} is still running; retry after {EMIT_RETRY_AFTER_SECS}s"))
    out["status"] = STATUS_EMIT_PENDING
    out["retry_after"] = EMIT_RETRY_AFTER_SECS
    return out


def _start_token(repo_root: Path, run_id: str, script_rel: str) -> Optional[str]:
    """The run's escrowed token while it admits ``script_rel``, else one re-minted bound to it and escrowed
    (``run_token.bind_resume_token``); None when no mint can bind.
    Trap: the commit leg presents ``script_rel`` to ``run_token.admits``, so a token bound to another script is rebound."""
    from coordinator_core.ops.dispatch_emit import run_token

    return run_token.bind_resume_token(repo_root, run_id, script_rel)


REFUSAL_STALE_ENGINE = "script-stale-engine"
REFUSAL_TOKEN_UNREADABLE = "run-token-unreadable"
REFUSAL_NO_RUN_TOKEN = "no-run-token"


def script_emitted_under_other_engine(repo_root: Path, script_rel: str) -> bool:
    """True when the script's ``.emitted.json`` receipt stamps no ``engine_sha`` or one that differs from the running engine's.
    A script with no receipt, or an unknown running engine, answers False: nothing proves it stale."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record
    from coordinator_core.ops.dispatch_emit.emission_receipt import _read_receipt

    receipt = _read_receipt(repo_root / script_rel)
    if receipt is None:
        return False
    try:
        current = halt_resume_record.engine_sha()
    except Exception:  # noqa: BLE001 - an unresolvable engine proves nothing stale
        return False
    return bool(current) and receipt.get("engine_sha") != current


REFUSAL_CROSS_HOST = "cross-host-root"


def emitting_host(repo_root: Path, script_rel: str) -> Optional[str]:
    """The host kind the run's script receipt records as its emitter, else None (an old or unresolved emit)."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import _read_receipt

    host = (_read_receipt(repo_root / script_rel) or {}).get("emit_host")
    return host if isinstance(host, str) and host else None


def running_host() -> Optional[str]:
    """The host kind of the calling session on a positive signal, else None. Never raises."""
    try:
        from coordinator_core.ops.workflow_fire import native_route
        from coordinator_core.session.caller_env import effective_caller_env

        return native_route.resolve(effective_caller_env()).host
    except Exception:  # noqa: BLE001 - an unresolved host is no evidence of a mismatch
        return None


def cross_host_refusal(repo_root: Path, run_id: str, script_rel: str, running: Optional[str]) -> Optional[str]:
    """The ``cross-host-root`` refusal text when the root's recorded emitting host differs from ``running``, else None.

    Names the emitting host and the exact native call that starts the run there. A root or a caller with no
    positively known host never refuses."""
    emitted = emitting_host(repo_root, script_rel)
    if not emitted or not running or emitted == running:
        return None
    start = json.dumps({"run_id": run_id, "action": ACTION_START}, separators=(",", ":"))
    if emitted == "claude":
        script = json.dumps((repo_root / script_rel).as_posix())
        call = f"Workflow({{scriptPath: {script}, args: <fire_args of {OP_NAME} {start}>}})"
    else:
        call = f"coordinator-invoke {OP_NAME} '{start}'"
    return (
        f"{REFUSAL_CROSS_HOST}: {run_id} was emitted on a {emitted} host and cannot be started from a {running} host; "
        f"start it from the {emitted} host with: {call}"
    )


def _stage_time(stage: dict) -> Optional[float]:
    """Epoch seconds of the stage record's newest activity stamp (``last_activity_at``, else ``staged_at``); None when
    neither parses."""
    from datetime import datetime, timezone

    for key in ("last_activity_at", "staged_at"):
        value = stage.get(key)
        if isinstance(value, str) and value:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()
    return None


def staged_unfired(repo_root: Path, run_id: str, *, now: Optional[float] = None) -> bool:
    """True when the run is ``staged`` with positive evidence that no runner ever held it: no halt marker, no fire
    record naming it (``staged_stall.fire_records_for_run``), no delivered native handoff, a ``submission.json`` whose
    ``tool_use_id`` and ``transcript_path`` are both null, no ``driver_session_ids``, and no activity within
    ``warp_live.MINTED_RUNNER_GRACE_SECONDS``. A missing fire record alone proves nothing: a run a Claude EM drives
    through the native Workflow tool has none. Any unreadable record answers False. Read-only."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halted_run, staged_stall
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        rdir = record_dir(repo_root, run_id)
        if (rdir / halted_run.HALTED_FILE).exists():
            return False
        stage = json.loads((rdir / "run-stage.json").read_text(encoding="utf-8"))
        if not isinstance(stage, dict) or stage.get("stage") != "staged" or stage.get("driver_session_ids"):
            return False
        active = _stage_time(stage)
        if active is None or (time.time() if now is None else now) - active <= warp_live.MINTED_RUNNER_GRACE_SECONDS:
            return False
        submission = json.loads(warp_live._submission_path(repo_root, run_id).read_text(encoding="utf-8"))
        if not isinstance(submission, dict) or submission.get("tool_use_id") or submission.get("transcript_path"):
            return False
        return not staged_stall.fire_records_for_run(repo_root, run_id) and not staged_stall.native_handoff_attached(
            repo_root, run_id)
    except (OSError, ValueError, KeyError):
        return False


def _never_fired_resume_script(repo_root: Path, run_id: str) -> Optional[str]:
    """Repo-relative ``scratch/warp/resume-<run_id>-*.workflow.mjs`` the newest refire launch (``latest_launcher``:
    the parked ``refire-pending.json`` row, else the log) names, when `_never_fired_launcher` says no fire hosts it
    (or the run is `staged_unfired`) and the file is on disk; else None. Read-only."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        latest = halt_resume_record.latest_launcher(record_dir(repo_root, run_id))
        if latest is None:
            return None
        raw = Path(latest["script_path"])
        rel = raw.relative_to(repo_root).as_posix() if raw.is_absolute() else raw.as_posix()
        name = rel.rsplit("/", 1)[-1]
        if rel != f"{RUN_DIR_ROOT}/{name}" or not (
            name.startswith(f"resume-{run_id}-") and name.endswith(RUN_SCRIPT_SUFFIX)
        ):
            return None
        if not (repo_root / rel).is_file():
            return None
        if _never_fired_launcher(repo_root, run_id) is None and not staged_unfired(repo_root, run_id):
            return None
        return rel
    except (OSError, ValueError, KeyError):
        return None


def start_args(repo_root: Path, run_id: str, *, wait: bool = True, mint: bool = True, check_engine: bool = True,
               initial_only: bool = False, retry: Optional[WorkflowRetry] = None) -> dict:
    """``fire_args`` and ``script_path`` of the run's own script, waiting up to ``SCRIPT_WAIT_SECS`` for an emit still
    writing it. Carries ``runToken``: the escrowed token, else one minted and escrowed here.
    A predicate caller passes ``wait=False, mint=False``: no sleep, no token write, the escrowed token only.
    Initial-only admission uses the initial script and its escrowed token. Only a launcher child's token is escrowed at
    emit; for any other run whose fresh, unclaimed record names that script the reply carries no ``runToken`` and
    ``_start`` mints it once the caller holds the start."""
    from coordinator_core.ops.dispatch_emit import run_hold, run_token

    if run_hold.blocks_launch(repo_root, run_id):
        return reply(run_id, ACTION_START, refusal=run_hold.release_hint(run_id))
    script_rel = f"{RUN_DIR_ROOT}/{run_id}{RUN_SCRIPT_SUFFIX}"
    if not initial_only:
        script_rel = _never_fired_resume_script(repo_root, run_id) or script_rel
    script = repo_root / script_rel
    present = script.is_file()
    if not present:
        failed = emit_failure.read(repo_root, run_id)
        if failed:
            return reply(run_id, ACTION_START, refusal=f"{emit_failure.REFUSAL_EMIT_FAILED}: {failed}")
    if not present and (((wait or mint) and not initial_only and emit_live(repo_root, run_id)) or _emit_in_mint_grace(repo_root, run_id)):
        return emit_pending_reply(run_id)
    if not present and wait:
        failed = emit_failure.read(repo_root, run_id)
        if failed and not script.is_file():
            return reply(run_id, ACTION_START, refusal=f"{emit_failure.REFUSAL_EMIT_FAILED}: {failed}")
        present = _wait_for_script(script)
    if not present:
        waited = f" after {SCRIPT_WAIT_SECS:g}s" if wait else ""
        return reply(run_id, ACTION_START, refusal=(
            f"{REFUSAL_NO_SCRIPT}: no {script_rel}{waited}; "
            f"retry the start if the emit is still running, else abandon: {OP_NAME} "
            f'{{"run_id":"{run_id}","action":"abandon"}}'
        ))
    cross_host = cross_host_refusal(repo_root, run_id, script_rel, running_host())
    if cross_host:
        return reply(run_id, ACTION_START, refusal=cross_host)
    if mint and check_engine and script_emitted_under_other_engine(repo_root, script_rel):
        return reply(run_id, ACTION_START, refusal=(
            f"{REFUSAL_STALE_ENGINE}: {script_rel} was emitted under another engine; recompose it: {OP_NAME} "
            f'{{"run_id":"{run_id}","action":"{ACTION_RECOMPOSE}"}}'))
    fire_args = {"repoRoot": repo_root.as_posix()}
    if initial_only:
        token = run_token.escrowed(repo_root, run_id)
        live = run_token._read_rec(repo_root, run_id) or {}
        if not live and retry:
            parked = retry.retired(repo_root, run_id)
            if parked:
                live, token = parked
        if token:
            admitted = run_token._matches(live, run_id, token, script_rel, repo_root)
        else:
            admitted = (live.get("run_id") == run_id and run_token._fresh(live)
                        and run_token._same_script(repo_root, str(live.get("script_path") or ""), script_rel))
        if not admitted:
            return reply(run_id, ACTION_START, refusal=f"{REFUSAL_NO_RUN_TOKEN}: no admitted initial token for {run_id}")
    else:
        try:
            token = _start_token(repo_root, run_id, script_rel) if mint else run_token.escrowed(repo_root, run_id)
        except run_token.TokenUnreadable as exc:
            return reply(run_id, ACTION_START, refusal=f"{REFUSAL_TOKEN_UNREADABLE}: {exc}")
    if mint and not token and not initial_only:
        return reply(run_id, ACTION_START, refusal=(
            f"{REFUSAL_NO_RUN_TOKEN}: no admitted run token is escrowed for {run_id}; a start without one is refused, "
            f"recompose the run: {OP_NAME} "
            f'{{"run_id":"{run_id}","action":"{ACTION_RECOMPOSE}"}}'))
    if token:
        fire_args["runToken"] = token
    return reply(run_id, ACTION_START, fire_args=fire_args, script_path=script_rel)


def holds_workflow_reader(repo_root: Path, script_rel: str) -> bool:
    """True when the script calls ``workflow()`` itself (an emit without ``launcher_child``: its stage reader).
    Trap: a launcher child holds no ``workflow(`` bytes, so only a script that does must be started top-level;
    a wrapper starting it as a child would put that call at a second nesting level."""
    try:
        return "workflow(" in (repo_root / script_rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def reader_script_rel(repo_root: Path, run_id: str, script_rel: str) -> Optional[str]:
    """Repo-relative script that must be fired top-level because it holds a ``workflow()`` reader: the run script itself,
    else the newest staged twin of the run that does; None when neither holds one.
    Trap: a reader-holding twin behind a reader-free run script is reached by firing the twin with the run's args,
    never the run script, which would end at ``stage_pending`` with nothing starting the twin."""
    if holds_workflow_reader(repo_root, script_rel):
        return script_rel
    if not (repo_root / script_rel).is_file():
        return None
    try:
        twins = sorted(repo_root.glob(staged_twin_rel(run_id, "*")), key=lambda t: t.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for twin in twins:
        rel = twin.relative_to(repo_root).as_posix()
        if holds_workflow_reader(repo_root, rel):
            return rel
    return None


def _record_caller_as_driver(repo_root: Path, run_id: str) -> str:
    """Append the calling session to the run's ``driver_session_ids`` so the staged-stall scan reads its journals;
    returns that session, ``""`` when none resolved.
    Trap: no resolved session means no write (a warm engine must never record its spawner's id); an absent
    run-stage record or a failed write never fails the start."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_driver_session_at
    from coordinator_core.session.core import carried_session_id, in_warm_served_request, resolve_session_id

    session_id = carried_session_id() or ("" if in_warm_served_request() else resolve_session_id())
    if not session_id:
        return ""
    try:
        record_driver_session_at(repo_root / RECORD_DIR_ROOT / run_id, session_id)
    except (ValueError, OSError):
        pass
    return session_id


def roadmap_child_without_criterion(repo_root: Path, run_id: str) -> Optional[str]:
    """The sizing rel of a roadmap child (a ``roadmap_id``/``roadmap_row``/``roadmap_stub`` key at top level or in
    ``em_analysis``) whose ``exit_criterion.statement`` is blank, else None. Unreadable or unbound sizings read as None."""
    import yaml

    rel = _run_sizing(repo_root, run_id)
    if not rel:
        return None
    try:
        doc = yaml.safe_load((repo_root / rel).read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return None
    if not isinstance(doc, dict):
        return None
    analysis = doc.get("em_analysis") if isinstance(doc.get("em_analysis"), dict) else {}
    if not any(doc.get(k) or analysis.get(k) for k in ROADMAP_MARKER_KEYS):
        return None
    criterion = doc.get("exit_criterion")
    statement = criterion.get("statement") if isinstance(criterion, dict) else None
    return None if isinstance(statement, str) and statement.strip() else rel


def _no_criterion_refusal(repo_root: Path, run_id: str, action: str) -> Optional[dict]:
    rel = roadmap_child_without_criterion(repo_root, run_id)
    if rel is None:
        return None
    return reply(run_id, action, refusal=(
        f"{REFUSAL_NO_EXIT_CRITERION}: {rel} is a roadmap child with no exit_criterion.statement, so the run would halt "
        f"at the wake digest after a full fire; carry the approved roadmap row's exit criterion first: "
        f"coordinator-invoke sizing.accept_exit_criterion with a statement for {rel}"))


def _run_backend(repo_root: Path, run_id: str) -> str:
    """The run's fire backend: its run-stage.json ``backend``, else the caller env vendor, else ``codex``."""
    from coordinator_core.ops.workflow_fire.backends import BACKENDS
    from coordinator_core.session.caller_env import effective_caller_env

    try:
        stage = json.loads((repo_root / RECORD_DIR_ROOT / run_id / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stage = None
    recorded = stage.get("backend") if isinstance(stage, dict) else None
    if isinstance(recorded, str) and recorded in BACKENDS:
        return recorded
    vendor = effective_caller_env().get("COORDINATOR_AGENT_VENDOR")
    return vendor if isinstance(vendor, str) and vendor in BACKENDS else "codex"


def fire_route(repo_root: Path, run_id: str, script_path: str, fire_args: Optional[dict], *,
               backend: str, executor: str = "headless") -> dict:
    """The ``workflow.fire`` wire params that fire ``script_path`` for the run: ``expected`` is the sha256 of the
    script's bytes on disk now, ``args`` a copy of ``fire_args``. Raises ``OSError`` when the script is unreadable."""
    import hashlib

    digest = hashlib.sha256(Path(script_path).read_bytes()).hexdigest()
    return {"script_path": script_path, "expected": digest, "executor": executor, "backend": backend,
            "args": dict(fire_args or {}), "run_id": run_id}


def _caller_autonomous() -> bool:
    """True when the calling session holds an autonomous-run sentinel. Never raises."""
    try:
        from coordinator_core.session.autonomous_sentinel import sentinel_read_path
        from coordinator_core.session.core import carried_session_id, in_warm_served_request, resolve_session_id

        sid = carried_session_id() or ("" if in_warm_served_request() else resolve_session_id())
        return bool(sid) and sentinel_read_path(sid) is not None
    except Exception:  # noqa: BLE001 - no sentinel read means an attended session
        return False


def _native_caller() -> bool:
    """True when the caller has a native ``Workflow`` tool (``native_route.resolve``)."""
    from coordinator_core.ops.workflow_fire import native_route
    from coordinator_core.session.caller_env import effective_caller_env

    return native_route.resolve(effective_caller_env()).kind == native_route.NATIVE


def _mark_not_started(out: dict, run_id: str, next_action: dict) -> None:
    """Say on a successful start-shaped reply that the run has not started, and name the one starting call."""
    out["started"] = False
    out["next_action"] = next_action
    if next_action["command"] is None:
        how = f"no starting call is available: {next_action['reason']}"
    else:
        how = "start it with next_action.command"
        if next_action["command"].startswith("coordinator-invoke "):
            how += "; that runs headless and will not show in the TUI"
    out["message"] = f"run {run_id} has NOT started; {how}"


def _script_start_call(out: dict, run_id: str, fire_args: dict, no_route: Optional[str]) -> dict:
    """The one call that fires ``out``'s script: native for an attended Claude caller, else ``workflow.fire``."""
    from coordinator_core.ops.workflow_fire import native_route

    if _native_caller() and not _caller_autonomous():
        return {"kind": "native-workflow", "command": native_route.native_call(out["script_path"], fire_args, run_id)}
    params = out.get("fire_params")
    if params is None:
        return {"kind": "unavailable", "command": None,
                "reason": f"no workflow.fire route could be built ({no_route})"}
    payload = json.dumps(params, separators=(",", ":"))
    return {"kind": "workflow-fire", "command": f"coordinator-invoke workflow.fire {shlex.quote(payload)}"}


def _initial_refusal(run_id: str) -> dict:
    return reply(run_id, ACTION_START, refusal=f"{REFUSAL_INITIAL_ONLY}: {run_id} has no owned, unclaimed initial launch")


def _start_initial(repo_root: Path, run_id: str, *, dry_run: bool) -> dict:
    """Prepare an owned initial launch; the driver transition rechecks admission under lock."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.workflow_fire.wait import _unfired_run_reply
    from coordinator_core.session.core import carried_session_id, in_warm_served_request, resolve_session_id

    sid = carried_session_id() or ("" if in_warm_served_request() else resolve_session_id())
    if not sid:
        return _initial_refusal(run_id)
    observed = _unfired_run_reply(repo_root, run_id, None, caller_sid=sid) or {}
    if observed.get("state") == "pending":
        return emit_pending_reply(run_id)
    if observed.get("state") != "never_started" or read_run_stage(repo_root, run_id) is None:
        return _initial_refusal(run_id)
    if dry_run:
        refused = _no_criterion_refusal(repo_root, run_id, ACTION_START)
        return refused if refused is not None else start_args(repo_root, run_id, wait=False, mint=False, initial_only=True)
    return _start(repo_root, run_id, wait=False, initial_caller=sid)


def _release_initial_claim(repo_root: Path, run_id: str, before: bytes, claimed: bytes, *,
                           grant: dict | None = None, previous: dict | None = None) -> bool:
    """Undo this start's driver record after a failed mint: True when ``run-stage.json`` is back at ``before``.
    Nothing is written unless the file still holds exactly ``claimed`` and no halt, fire or native handoff exists.
    Trap: a ``staged`` run left with a driver and no token has no working call at all."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.ops.dispatch_emit import staged_stall
    from coordinator_core.ops.dispatch_emit.ask_contract import (
        DURABLE_STAGE_LOCK_TIMEOUT, RUN_STAGE_FILE, RunStageLockTimeout,
    )

    try:
        rd = record_dir(repo_root, run_id)
        with run_stage_section(rd, timeout=DURABLE_STAGE_LOCK_TIMEOUT):
            if ((rd / HALTED_FILE).exists() or (rd / RUN_STAGE_FILE).read_bytes() != claimed
                    or staged_stall.fire_records_for_run(repo_root, run_id)
                    or staged_stall.native_handoff_attached(repo_root, run_id)):
                return False
            if grant is not None:
                from coordinator_core.ask_spool import handoff_watch
                from coordinator_core.ops.dispatch_emit import handoff_start

                if handoff_start.recovery(rd) != grant:
                    return False
                handoff_watch.withdraw_owner(repo_root, run_id, grant)
                if previous:
                    atomic_write_bytes(rd / handoff_start.RECOVERY, json.dumps(previous).encode("utf-8"), preserve_mode=False)
                else:
                    (rd / handoff_start.RECOVERY).unlink(missing_ok=True)
            atomic_write_bytes(rd / RUN_STAGE_FILE, before)
            return True
    except (RunStageLockTimeout, OSError, ValueError):
        return False


def _without_token(fire_args: Optional[dict]) -> dict:
    """``fire_args`` for a reply a session reads: the reply lands in its transcript, and the token is the run's own."""
    return {key: value for key, value in (fire_args or {}).items() if key != "runToken"}


def _start(repo_root: Path, run_id: str, *, recomposed: bool = False, wait: bool = True, require_minted: bool = False,
           initial_caller: Optional[str] = None, retry: Optional[WorkflowRetry] = None) -> dict:
    """The stage-loop start script for the run: ``script_path`` is that script, ``run_script`` the run's own,
    and ``fire_params`` the ``workflow.fire`` route for the script actually fired.
    A run whose script (or staged twin) holds its own ``workflow()`` reader is the start script itself, fired with ``fire_args``.
    Trap: firing a launcher-child ``run_script`` directly ends at ``stage_pending`` with nothing starting the staged twin."""
    from coordinator_core.hooks.submit_engine_ask import write_direct_start_script
    from coordinator_core.ops.dispatch_emit import handoff_start

    refused = _no_criterion_refusal(repo_root, run_id, ACTION_START)
    if refused is not None:
        return refused
    if initial_caller is None and (taken := handoff_start.start_taken(repo_root, run_id)):
        return reply(run_id, ACTION_START, refusal=taken)
    rd = record_dir(repo_root, run_id)
    was_minted = require_minted or (initial_caller is None and is_minted_only(rd))
    args = start_args(repo_root, run_id, wait=wait, check_engine=not recomposed, initial_only=initial_caller is not None,
                      **({"retry": retry} if retry else {}))
    if not args["ok"]:
        if initial_caller is None and not recomposed and str(args.get("refusal") or "").startswith(REFUSAL_STALE_ENGINE):
            return _recompose(repo_root, run_id, False)
        return args
    run_dir = repo_root / RECORD_DIR_ROOT / run_id
    if initial_caller is not None:
        from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE, RunStageLockTimeout, record_driver_session_at
        from coordinator_core.ops.dispatch_emit import run_token
        from coordinator_core.ops.workflow_fire.wait import _unfired_run_reply

        caller = initial_caller
        try:
            rd = record_dir(repo_root, run_id)
            with run_stage_section(rd):
                previous = handoff_start.recovery(rd)
                if handoff_start.busy(previous):
                    return _initial_refusal(run_id)
                observed = _unfired_run_reply(repo_root, run_id, None, caller_sid=initial_caller,
                                              retry=retry) or {}
                if observed.get("state") != "never_started":
                    return _initial_refusal(run_id)
                held = args["fire_args"].get("runToken")
                parked = retry.retired(repo_root, run_id) if retry else None
                if parked and held != parked[1]:
                    return _initial_refusal(run_id)
                if not parked and held is not None and run_token.escrowed(repo_root, run_id) != held:
                    return _initial_refusal(run_id)
                before = (rd / RUN_STAGE_FILE).read_bytes()
                claimed = record_driver_session_at(rd, initial_caller, initial_only=True).read_bytes()
                if retry:
                    from coordinator_core import warp_live

                    if parked and not _restore_token(repo_root, run_id, parked[0], None):
                        _release_initial_claim(repo_root, run_id, before, claimed)
                        return _initial_refusal(run_id)
                    try:
                        warp_live.record_retry(repo_root, run_id, retry.tool_use_id, retry.transcript)
                    except OSError:
                        _release_initial_claim(repo_root, run_id, before, claimed)
                        return _initial_refusal(run_id)
                try:
                    grant = handoff_start.record_owner(repo_root, run_id, caller, initial=True)
                except (OSError, ValueError):
                    _release_initial_claim(repo_root, run_id, before, claimed)
                    return _initial_refusal(run_id)
        except RunStageLockTimeout as exc:
            return reply(run_id, ACTION_START, refusal=f"{REFUSAL_INITIAL_ONLY}: {exc}")
        except (OSError, ValueError):
            return _initial_refusal(run_id)
        if held is None:
            # Trap: a mint waits on its own locks (2 s), so it stays outside the stage section; it runs after the driver
            # record because only the one winner may mint: a racing re-mint could drop the token the winner was given.
            try:
                token = run_token.bind_resume_token(repo_root, run_id, args["script_path"])
            except run_token.TokenUnreadable:
                token = None
            if token is None and not _release_initial_claim(repo_root, run_id, before, claimed,
                                                            grant=grant, previous=previous):
                return _initial_refusal(run_id)
            if (rd / HALTED_FILE).exists():
                return _initial_refusal(run_id)
            if token is None:
                return reply(run_id, ACTION_START, refusal=(
                    f"{REFUSAL_NO_RUN_TOKEN}: no token could be minted for {run_id}; retry: {OP_NAME} "
                    f'{{"run_id":"{run_id}","action":"{ACTION_START}","initial_only":true}}'))
            args["fire_args"]["runToken"] = token
    else:
        from coordinator_core.ops.dispatch_emit import run_hold

        try:
            with run_stage_section(rd):
                if run_hold.blocks_launch(repo_root, run_id):
                    return reply(run_id, ACTION_START, refusal=run_hold.release_hint(run_id))
                if was_minted and not is_minted_only(rd):
                    return reply(run_id, ACTION_START, refusal=f"Run {run_id} changed before start. Check its status.")
                if taken := handoff_start.start_taken(repo_root, run_id):
                    return reply(run_id, ACTION_START, refusal=taken)
                caller = _record_caller_as_driver(repo_root, run_id)
                handoff_start.record_owner(repo_root, run_id, caller)
        except OSError:
            return reply(run_id, ACTION_START, refusal=f"Could not record a start for {run_id}. Check its status.")
    reader = reader_script_rel(repo_root, run_id, args["script_path"])
    shown = args["fire_args"]
    if reader is not None:
        # trap: a script started top-level reads its token from `args` alone, so here the caller must see it.
        out = reply(run_id, ACTION_START, fire_args=args["fire_args"], script_path=str(Path(repo_root).resolve() / reader))
        out["run_script"] = args["script_path"]
    else:
        script = write_direct_start_script(repo_root, run_id, args["script_path"], args["fire_args"])
        out = reply(run_id, ACTION_START, script_path=str(Path(script).resolve()))
        out["run_script"] = args["script_path"]
        shown = _without_token(shown)
    no_route = attach_fire_params(out, repo_root, run_id, shown)
    _mark_not_started(out, run_id, _script_start_call(out, run_id, shown, no_route))
    return halt_resume_record.hand_out(out, run_dir, caller)


def _start_dry_run(repo_root: Path, run_id: str) -> dict:
    """The start reply of ``dry_run``: the run's own script and the escrowed token, with no script, token, driver or marker written.
    Trap: ``revive_unstarted_supersede``, ``write_direct_start_script``, ``start_args(mint=True)`` and ``_record_caller_as_driver`` each write."""
    refused = _no_criterion_refusal(repo_root, run_id, ACTION_START)
    if refused is not None:
        return refused
    args = start_args(repo_root, run_id, wait=False, mint=False)
    if not args["ok"]:
        return args
    from coordinator_core.ops.workflow_fire import native_route

    out = reply(run_id, ACTION_START, fire_args=_without_token(args["fire_args"]), script_path=args["script_path"],
                note="dry_run: nothing written; a real start writes the start script and may mint the run token")
    out["started"] = False
    out["next_action"] = {"kind": "minted-run-start", "command": native_route.minted_start_command(run_id)}
    out["message"] = (f"run {run_id} has NOT started and nothing was prepared (dry_run); "
                      "script_path is not startable, run next_action.command")
    return out


def attach_fire_params(out: dict, repo_root: Path, run_id: str, fire_args: dict,
                       *, takeover: Optional[bool] = None) -> Optional[str]:
    """Attach the bound launcher and a takeover hint, without changing ownership.
    Returns None, or why ``fire_params`` could not be attached."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

    try:
        if takeover is None:
            takeover = ledger.route_takeover_available(repo_root, run_id)
        route = ledger.route_from_lineage(repo_root, run_id)
        backend = ledger.route_backend(route) if route else _run_backend(repo_root, run_id)
        params = fire_route(repo_root, run_id, out["script_path"], fire_args, backend=backend)
        if takeover:
            params.pop("backend")
            params["takeover"] = True
        out["fire_params"] = params
    except (OSError, ledger.RoutingUnresolved) as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _refresh(repo_root: Path, run_id: str, dry_run: bool) -> dict:
    """Re-mint the run's token bound to its current run script, keeping the run id, then answer as ``start``.
    Refuses ``run-started`` for a claimed or spent record and ``script-missing`` with no script on disk."""
    from coordinator_core.ops.dispatch_emit import run_token

    if any(run_token._present(repo_root, run_id, **kind) for kind in ({"claimed": True}, {"spent": True})):
        return reply(run_id, ACTION_REFRESH, refusal=(
            f"{REFUSAL_RUN_STARTED}: {run_id} was started (its token is claimed or spent), so its token is never "
            f'rebound; discard it: {OP_NAME} {{"run_id":"{run_id}","action":"abandon"}}'))
    if emit_live(repo_root, run_id):
        return emit_pending_reply(run_id, ACTION_REFRESH)
    refused = _no_criterion_refusal(repo_root, run_id, ACTION_REFRESH)
    if refused is not None:
        return refused
    script_rel = f"{RUN_DIR_ROOT}/{run_id}{RUN_SCRIPT_SUFFIX}"
    if not (repo_root / script_rel).is_file():
        return reply(run_id, ACTION_REFRESH, refusal=f"{REFUSAL_NO_SCRIPT}: no {script_rel} to bind a token to")
    if dry_run:
        return reply(run_id, ACTION_REFRESH, note="dry-run: token not rebound")
    try:
        with run_token._patient():
            prior = run_token._read_rec(repo_root, run_id) or {}
    except run_token.TokenUnreadable as exc:
        return reply(run_id, ACTION_REFRESH, refusal=f"{REFUSAL_TOKEN_UNREADABLE}: {exc}")
    try:
        token = run_token.mint(
            repo_root, run_id, script_rel, session_id=prior.get("session_id"),
            sizing_rel=prior.get("sizing_rel") or _run_sizing(repo_root, run_id), carry_prior=False,
        )
    except (OSError, ValueError) as exc:
        return reply(run_id, ACTION_REFRESH, refusal=f"{REFUSAL_BAD_PARAMS}: token re-mint failed: {exc}")
    run_token.escrow(repo_root, run_id, token)
    out = _start(repo_root, run_id)
    if out.get("ok"):
        out["action"] = ACTION_REFRESH
        out["note"] = "token rebound to the current run script; run id kept"
    return out


def _mtime_or_zero(path: Path) -> float:
    """The file's mtime, 0.0 when it vanished between the glob and the stat."""
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _newest_json(paths: "list[Path]") -> Optional[dict]:
    """The newest-modified readable JSON object among ``paths``, else None."""
    for path in sorted(paths, key=_mtime_or_zero, reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data:
            return data
    return None


def _chained_emit_params(run_dir: Path) -> Optional[dict]:
    """The emit params of a run another run chained to (`ask_gate`'s chain emit), read off its ``run.json``; else None."""
    from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM

    run = _newest_json([run_dir / "run.json"]) or {}
    parent, sizing = run.get("chain_parent"), run.get("sizing_rel")
    if not (isinstance(parent, str) and parent and isinstance(sizing, str) and sizing):
        return None
    if not safe_id(parent) or not (run_dir.parent / parent).is_dir():
        return None
    # trap: an emit naming `chain_parent` ignores `preminted_run_id` and mints a second run; `run.json` already holds the parent.
    return {"ask": True, "sizing_path": sizing, "fresh": True, LAUNCHER_CHILD_EMIT_PARAM: True}


def _recorded_emit_params(repo_root: Path, run_id: str) -> Optional[dict]:
    """The ``dispatch.emit`` params the run was emitted with, as far as the repo recorded them, else None.
    Sources: a deferred emit's ``defer-params-*.json`` naming the run as ``preminted_run_id``/``reserved_run_id``,
    else the run's ``*.carry.json`` (its brief and launcher context) with the ask from ``relayed-ask.md``,
    else the sizing and parent a chained run's ``run.json`` names.
    Trap: the carry holds no ask text; the run's ``relayed-ask.md`` is the ask the emit recorded."""
    warp = repo_root / "scratch" / "warp"
    try:
        spills = [p for p in warp.glob("defer-params-*.json")]
    except OSError:
        spills = []
    named = []
    for path in spills:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and run_id in (data.get("preminted_run_id"), data.get("reserved_run_id")):
            named.append(path)
    found = _newest_json(named)
    if found is not None:
        return found
    run_dir = repo_root / RECORD_DIR_ROOT / run_id
    carry = _newest_json(list(run_dir.glob("*.carry.json"))) if run_dir.is_dir() else None
    if carry is None:
        return _chained_emit_params(run_dir)
    for name, source in (("relayed-ask.md", "relayed"), ("ask.md", "pm")):
        try:
            ask = (run_dir / name).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if ask:
            return {**carry, "ask": ask, "ask_source": source}
    return None


def _recomposed_params(repo_root: Path, run_id: str) -> "tuple[Optional[dict], Optional[str]]":
    """``(emit params with ask_brief re-composed from the recorded EM context, None)`` or ``(None, refusal)``."""
    from coordinator_core.ops.sizing_intake_contract import EM_CONTEXT_MARKER, em_context_digest, with_em_context

    params = _recorded_emit_params(repo_root, run_id)
    if params is None:
        return None, (f"{REFUSAL_PARAMS_UNRECORDED}: no recorded emit params for {run_id} (no defer-params file names it and "
                      f"its run dir holds no carry); refire the ask with dispatch.emit "
                      f'{{"preminted_run_id": "{run_id}", ...the original ask params}}')
    digest = params.get("em_context_digest")
    if not isinstance(digest, str) or not digest:
        out = {k: v for k, v in params.items() if k != "_bind_chain_carry"}
        out["preminted_run_id"] = run_id
        out.setdefault("target_root", repo_root.as_posix())
        return out, None
    body = em_context_record.recorded(repo_root, digest)
    if body is None:
        return None, (f"{REFUSAL_RECORD_MISSING}: em_context {digest[:12]} has no record under "
                      f"{em_context_record.RECORD_DIR}/{digest}.md; resubmit with em_context")
    base = params.get("ask_brief")
    if not base and params.get("ask_brief_file"):
        try:
            base = (repo_root / str(params["ask_brief_file"])).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            base = None
    if isinstance(base, str) and EM_CONTEXT_MARKER in base:
        base = base.rsplit(EM_CONTEXT_MARKER, 1)[0].rstrip() or None
    out = {k: v for k, v in params.items() if k not in ("ask_brief", "ask_brief_file", "_bind_chain_carry")}
    out["ask_brief"] = with_em_context(base, body)
    out["em_context_digest"] = em_context_digest(body)
    out["preminted_run_id"] = run_id
    out.setdefault("target_root", repo_root.as_posix())
    return out, None


def _restore_token(repo_root: Path, run_id: str, held: Optional[dict], held_token: Optional[str]) -> bool:
    """Restore the discarded live record and available escrow when no replacement or claim exists."""
    from coordinator_core.ops.dispatch_emit import run_token

    if held is None or run_token.is_unreadable(held) or any(run_token._present(repo_root, run_id, **kind) for kind in ({}, {"claimed": True}, {"spent": True})):
        return False
    path = run_token._record_path(repo_root, run_id)
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        run_token._publish_record(path, json.dumps(held, sort_keys=True))
    except (OSError, run_token.RecordWriteCancelled):
        return False
    minted_at = held.get("minted_at")
    if isinstance(minted_at, (int, float)):
        run_token._index("index_mint", repo_root, run_id, minted_at)
    return held_token is None or run_token.escrow(repo_root, run_id, held_token)


def _recompose(repo_root: Path, run_id: str, dry_run: bool) -> dict:
    """Re-run the run's emit with its recorded params and ``ask_brief`` re-composed from the recorded EM context,
    re-mint the token bound to the rewritten script (run id kept), then answer as ``start``.
    Refuses ``run-started`` for a claimed or spent token, ``params-unrecorded`` with no recorded emit params and
    ``record-missing`` (naming the digest) when no body is recorded under it."""
    from coordinator_core.ops.dispatch_emit import run_token

    if any(run_token._present(repo_root, run_id, **kind) for kind in ({"claimed": True}, {"spent": True})):
        return reply(run_id, ACTION_RECOMPOSE, refusal=(
            f"{REFUSAL_RUN_STARTED}: {run_id} was started (its token is claimed or spent), so it is never "
            f'recomposed; discard it: {OP_NAME} {{"run_id":"{run_id}","action":"abandon"}}'))
    if emit_live(repo_root, run_id):
        return emit_pending_reply(run_id, ACTION_RECOMPOSE)
    params, refusal = _recomposed_params(repo_root, run_id)
    if refusal is not None:
        return reply(run_id, ACTION_RECOMPOSE, refusal=refusal)
    if dry_run:
        return reply(run_id, ACTION_RECOMPOSE, note="dry-run: emit not re-run")
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    script_rel = f"{RUN_DIR_ROOT}/{run_id}{RUN_SCRIPT_SUFFIX}"
    held = run_token._read_rec(repo_root, run_id)
    if run_token.is_unreadable(held) or run_token.escrow_unknown(repo_root, run_id):
        return reply(run_id, ACTION_RECOMPOSE, refusal=f"{REFUSAL_TOKEN_UNREADABLE}: nothing was changed for {run_id}; call again")
    held_token = run_token.escrowed(repo_root, run_id)
    prior = held or {}
    # Trap: a held unfired token for the same ask makes the emit answer the existing script as a resend;
    # the token is retired first so the emit rewrites the script, and a failed emit restores it.
    run_token.discard(repo_root, run_id, wake=False)
    failure = None
    try:
        with halted_run.rebuilding(run_id):
            emitted = _dispatch_emit(params, repo_root=repo_root)
    except Exception as exc:  # noqa: BLE001 - the emit's own refusal types vary; the reply names it
        failure = f"{type(exc).__name__}: {exc}"
    else:
        if not isinstance(emitted, dict) or emitted.get("error") or emitted.get("run_id") != run_id:
            failure = f"emit answered {emitted.get('error') if isinstance(emitted, dict) and emitted.get('error') else emitted!r} for {run_id}"
    if failure is not None:
        restored = _restore_token(repo_root, run_id, held, held_token)
        disposition = "the run's prior token is restored" if restored else "prior token restoration unconfirmed"
        return reply(run_id, ACTION_RECOMPOSE, refusal=(
            f"{REFUSAL_RECOMPOSE_FAILED}: {failure}; {disposition}; none is minted over the stale script; retry: {OP_NAME} "
            f'{{"run_id":"{run_id}","action":"{ACTION_RECOMPOSE}"}}'))
    prior = prior or run_token._read_rec(repo_root, run_id) or {}
    try:
        token = run_token.mint(
            repo_root, run_id, script_rel, session_id=prior.get("session_id"),
            sizing_rel=prior.get("sizing_rel") or _run_sizing(repo_root, run_id), carry_prior=False,
        )
    except (OSError, ValueError) as exc:
        return reply(run_id, ACTION_RECOMPOSE, refusal=f"{REFUSAL_BAD_PARAMS}: token re-mint failed: {exc}")
    run_token.escrow(repo_root, run_id, token)
    out = _start(repo_root, run_id, recomposed=True)
    if out.get("ok"):
        out["action"] = ACTION_RECOMPOSE
        out["note"] = "emit re-run with the recorded EM context; token rebound to the rewritten run script; run id kept"
    return out


def _run_sizing(repo_root: Path, run_id: str) -> Optional[str]:
    """The sizing the run is bound to: its halt marker's, else its token record's; None when neither names one."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_token

    bound = halted_run.bound_sizing_rel(repo_root, run_id)
    if bound:
        return bound
    rel = (run_token._read_rec(repo_root, run_id) or {}).get("sizing_rel")
    return rel if isinstance(rel, str) and rel else None


def _failed_before_staging(run_dir: Path) -> bool:
    """True for a `run_failed` or `driver_exited_unstaged` halt of a run that never staged (the fire died before its script ran): nothing to resume."""
    from coordinator_core.ops.dispatch_emit import halted_run

    marker = halted_run._read(run_dir) or {}
    return marker.get("halted") in ("run_failed", "driver_exited_unstaged") and marker.get("status") == halted_run.STATUS_HALTED and _never_staged(run_dir)


def _resume_in_place(repo_root: Path, run_id: str, action: str) -> dict:
    """Reply for a staged run whose refire close was just voided back to ``halted``: it is never started as a fresh mint;
    ``next_action`` names the engine-ask refire of its bound sizing, which resumes it in place."""
    sizing = _run_sizing(repo_root, run_id)
    out = reply(run_id, action, note=f"{run_id} is staged: its refire close was voided; refire its sizing to resume it in place")
    next_action = {"kind": "engine-ask-refire", "sizing": sizing, "command": None}
    if sizing:
        next_action["command"] = _sizing_submit_call(sizing, "engine-ask")["command"]
    else:
        next_action["reason"] = "no sizing is recorded for this run"
    _mark_not_started(out, run_id, next_action)
    return out


def _stage_landed(repo_root: Path, run_id: str) -> bool:
    """True when the run's stage record reads ``landed``; an absent or unreadable record is not landed."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    return (read_run_stage(repo_root, run_id) or {}).get("stage") == "landed"


def _abandonable_halt(repo_root: Path, run_dir: Path, run_id: str, dry_run: bool) -> bool:
    """True when ``run_dir`` is any run that has not landed and no owner holds and no fire is live, whatever its marker
    status (``halted``, ``resumed``, ``superseded`` with or without refire evidence or a successor, or none). A
    live fire or claimed token is the owner, as is a live token on a markerless run; a live launching session alone is not. A
    successorless ``superseded-by-refire`` close is first voided back to ``halted`` by ``revive_unstarted_supersede``
    (not on a dry run). A landed or closed marker or stage and a run with a live fire or claimed token read False."""
    from coordinator_core.ops.dispatch_emit import halted_run, run_token

    marker = halted_run._read(run_dir) or {}
    status = marker.get("status")
    # invariant: owner = fire or token liveness; the launching session being alive is no owner (a hand-stopped workflow leaves it up)
    live_token = not marker and any(r.get("run_id") == run_id for r in run_token.held_records(repo_root))
    if halted_run.fire_live(repo_root, run_id) or live_token or run_token._present(repo_root, run_id, claimed=True):
        return False
    if status in (halted_run.STATUS_LANDED, halted_run.STATUS_CLOSED):
        return False
    if status == halted_run.STATUS_SUPERSEDED and halted_run._refire_evidence(marker) is not None:
        if dry_run or revive_unstarted_supersede(repo_root, run_id):
            return True
    # Any other status (superseded without a revivable close included) is admitted while nothing executes.
    return not _stage_landed(repo_root, run_id)


def _halted_run_of_sizing(repo_root: Path, sizing: str) -> tuple:
    """`(run_id, None)` for the halted run of `sizing`, else `(None, refusal)`."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        found = halted_run.halted_run_to_resume(repo_root, sizing)
    except halted_run.AmbiguousHaltedRuns as exc:
        return None, f"{REFUSAL_BAD_PARAMS}: {exc}"
    if not found:
        return None, f"{REFUSAL_NOT_FOUND}: no halted run for sizing {sizing}"
    return found, None


# invariant: run.json chain_parent is written at mint and never rewritten, so a per-process cache is exact.
# trap: without it every drain entry re-parses every run.json dated after its ask (O(entries x runs)).
_CHAIN_PARENT_CACHE: "dict[tuple[str, str], object]" = {}


def chained_child(repo_root: Path, run_id: str, accept=None) -> Optional[str]:
    """Run id of the first run whose ``run.json`` ``chain_parent`` is ``run_id`` (and that ``accept`` admits, when given), else None. Trap: only
    warp dirs dated on or after the ask are opened: a chained child's id need not embed the ask's hash
    (6 of 15 real children do not), but it is minted after the ask."""
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.session import record_homes

    stamp = run_id.split("-")[1][:8] if run_id.count("-") >= 2 else ""
    since = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}" if stamp.isdigit() and len(stamp) == 8 else ""
    entries = wrd.listing(Path(record_homes.home_dir(str(repo_root), "warp")))
    if entries is None:
        return None
    names = sorted(e.name for e in entries if e.name != run_id and (not since or e.name[5:15] >= since))
    for name in names:
        key = (str(repo_root), name)
        if key in _CHAIN_PARENT_CACHE:
            parent = _CHAIN_PARENT_CACHE[key]
        else:
            try:
                data = json.loads((repo_root / RECORD_DIR_ROOT / name / "run.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            parent = data.get("chain_parent")
            _CHAIN_PARENT_CACHE[key] = parent
        if parent == run_id and (accept is None or accept(name)):
            return name
    return None


def live_chained_child(repo_root: Path, run_id: str) -> Optional[str]:
    """Run id of a live run whose ``run.json`` ``chain_parent`` is ``run_id``, else None; a minted, unfired child is not live."""
    from coordinator_core.warm.live_runs import run_owner_holds

    return chained_child(repo_root, run_id, lambda name: run_owner_holds(repo_root, name))


def pending_chained_child(repo_root: Path, run_id: str) -> Optional[str]:
    """Run id of a chained child that is live or still minted-only (unfired), else None; an abandoned or halted child is not pending."""
    from coordinator_core.warm.live_runs import run_owner_holds

    return chained_child(
        repo_root, run_id,
        lambda name: run_owner_holds(repo_root, name) or is_minted_only(repo_root / RECORD_DIR_ROOT / name),
    )


def chain_start_handoff(repo_root: Path, child_run_id: str) -> Optional[dict]:
    """``{status: 'start_handoff', run_id, script_path, fire_args}`` for a chained child, else None when it has no emitted script.
    Read only: no wait, no token mint, ``runToken`` rides only when already escrowed. Trap: ``script_path`` is the
    child's reader-holding script when it has one, else its run script."""
    args = start_args(repo_root, child_run_id, wait=False, mint=False)
    if not args.get("ok"):
        return None
    reader = reader_script_rel(repo_root, child_run_id, args["script_path"])
    return {
        "status": "start_handoff", "run_id": child_run_id,
        "script_path": reader or args["script_path"], "fire_args": args["fire_args"],
    }


def _self_resumed_launcher(repo_root: Path, run_dir: Path) -> bool:
    """True when ``run_dir`` is a run whose same-ID launcher never fired and left its marker `resumed`
    (`halted_run.self_resumed_never_fired`): abandon retires that launcher, not the run."""
    from coordinator_core.ops.dispatch_emit import halted_run

    try:
        return halted_run.self_resumed_never_fired(run_dir, repo_root)
    except (OSError, ValueError):
        return False


def _retire_same_id_launcher(repo_root: Path, run_id: str, dry_run: bool) -> dict:
    """Retire the never-fired same-ID launcher of ``run_id`` and keep the run: the parked launch record is dropped
    and the `resumed` marker is re-armed `halted` (its plan, halt kind and sizing kept), so `dispatch.resume_paused`
    composes the run again. `run.json` lineage, the plan and the selected rows are never touched. A dry run writes
    nothing."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record, halted_run

    if dry_run:
        return reply(run_id, ACTION_ABANDON, note="dry-run: would retire the never-fired same-ID launcher and re-arm the halt; run kept")
    rd = repo_root / RECORD_DIR_ROOT / run_id
    if halted_run.repair_marker(rd, repo_root) is None:
        from coordinator_core.ops.dispatch_emit.run_exit import CALL_RESUME, working_exit

        exit_ = working_exit(repo_root, run_id)
        tail = f"; working call: {exit_['command']}" if exit_["call"] == CALL_RESUME else ""
        return reply(run_id, ACTION_ABANDON, refusal=f"{REFUSAL_PAST_MINTED}: {run_id}'s resumed marker could not be re-armed{tail}")
    (rd / halt_resume_record.REFIRE_PENDING_FILE).unlink(missing_ok=True)
    return reply(
        run_id, ACTION_ABANDON, abandonment=ABANDONMENT_ACCEPTED,
        note="retired the never-fired same-ID launcher record; the run, its plan, run.json lineage and rows are kept and its halt is re-armed (dispatch.resume_paused resumes it)",
    )


def _abandon(repo_root: Path, run_id: str, dry_run: bool) -> dict:
    """Halt marker, token discard, then ``abandoned_runs`` reaps just this run. Trap: the marker lands
    before the reap, so a reap that skips (quiet window) still leaves the run unstartable. A live
    chained child refuses first, dry run included: the engine cannot stop its Workflow task."""
    from coordinator_core.ops.dispatch_emit import abandoned_runs, run_token

    child = live_chained_child(repo_root, run_id)
    if child:
        return reply(run_id, ACTION_ABANDON, refusal=f"{REFUSAL_CHILD_LIVE}: chained child run {child} is running; stop its Workflow task, then abandon")
    if dry_run:
        return reply(run_id, ACTION_ABANDON, note="dry-run: no marker written")
    write_halt_marker(repo_root / RECORD_DIR_ROOT / run_id, halted="abandoned", sizing_rel=_run_sizing(repo_root, run_id), reason=ABANDON_REASON)
    run_token.discard(repo_root, run_id)
    reaped = abandoned_runs._handler({"run_ids": [run_id]}, repo_root)
    if not isinstance(reaped, dict) or reaped.get("error") or reaped.get("ok") is False:
        detail = reaped.get("error") if isinstance(reaped, dict) else None
        return reply(run_id, ACTION_ABANDON, refusal=f"{REFUSAL_REAP_FAILED}: {detail or 'reap returned no result'}")
    if reaped.get("status_deferred"):
        return reply(run_id, ACTION_ABANDON, note=reaped.get("note") or "reap deferred: git status unavailable",
                     abandonment=ABANDONMENT_ACCEPTED, skip_reason="status-unavailable")
    sha = reaped.get("committed_sha")
    skip = next((x for x in reaped.get("skipped") or () if isinstance(x, dict) and x.get("run_id") == run_id), None)
    note = f"reap skipped: {skip.get('reason')}" if skip and not sha else None
    live = _positive_liveness(repo_root, run_id, skip)
    if live is None:
        _clear_deferred_abandon(repo_root, run_id)
        return reply(run_id, ACTION_ABANDON, landed_sha=sha, note=note, abandonment=ABANDONMENT_ACCEPTED,
                     skip_reason=skip.get("reason") if skip and not sha else None)
    remedy = deferred_abandon_remedy(run_id, live)
    marked = _write_deferred_abandon(repo_root, run_id, live, skip.get("reason") if skip else None)
    note = note or f"reap deferred: {live}"
    if not marked:
        note += "; the deferred-abandon marker could not be written, so the id is not refused for reuse"
    return reply(run_id, ACTION_ABANDON, landed_sha=sha, note=note,
                 abandonment=ABANDONMENT_DEFERRED, skip_reason=live, remedy=remedy)


ABANDONMENT_ACCEPTED = "accepted"
ABANDONMENT_DEFERRED = "deferred"
DEFERRED_MARKER = "abandon-deferred.json"


def _positive_liveness(repo_root: Path, run_id: str, skip: Optional[dict]) -> Optional[str]:
    """The positive liveness witness that defers an abandon's reap, else None: a live workflow stage, or a live emit holder. A recency window alone is never one; a recorded emit pid that is gone is a death verdict."""
    if isinstance(skip, dict) and skip.get("reason") == "live-workflow":
        return "live-workflow"
    path = _emit_record_path(repo_root, run_id)
    record = _read_emit_record(path) if path is not None else None
    if record is not None and _holder_live(record):
        return "live-emit-holder"
    return None


def deferred_abandon_remedy(run_id: str, witness: str) -> str:
    """The reconcile remedy named on a deferred abandonment: end the live witness, then repeat the abandon; the id is refused for reuse until then."""
    return (
        f"{run_id} still has a {witness}; stop its Workflow task or wait for it to end, then repeat "
        f'{OP_NAME} {{"run_id":"{run_id}","action":"abandon"}}; the id is refused for reuse until it is reconciled'
    )


DEFERRED_DIR = "deferred-abandons"


def _deferred_dir(repo_root: Path) -> Optional[Path]:
    """`<engine_record_dir>/deferred-abandons`, the home of the markers; None when the repo has no record dir."""
    from coordinator_core.ops.dispatch_emit.engine_record_home import engine_record_dir

    home = engine_record_dir(Path(repo_root))
    return None if home is None else home / DEFERRED_DIR


def _legacy_marker_path(repo_root: Path, run_id: str) -> Path:
    return Path(repo_root) / RECORD_DIR_ROOT / run_id / DEFERRED_MARKER


def _deferred_marker_path(repo_root: Path, run_id: str) -> Path:
    """Where a marker is written: the marker dir, or the run dir when the repo has no record dir."""
    home = _deferred_dir(repo_root)
    return _legacy_marker_path(repo_root, run_id) if home is None else home / f"{run_id}.json"


def _write_deferred_abandon(repo_root: Path, run_id: str, witness: str, skip_reason: Optional[str]) -> bool:
    """Write the deferred-abandon marker; False when it could not be written, so the id-reuse refusal has no marker to read."""
    import json
    import time

    path = _deferred_marker_path(repo_root, run_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"run_id": run_id, "witness": witness, "skip_reason": skip_reason, "at": time.time(),
                        "sizing_rel": _run_sizing(repo_root, run_id)}),
            encoding="utf-8",
        )
    except OSError:
        return False
    return True


def _clear_deferred_abandon(repo_root: Path, run_id: str) -> None:
    """Remove the marker (new place and any run-dir one), then the marker dir when it is empty."""
    for path in (_deferred_marker_path(repo_root, run_id), _legacy_marker_path(repo_root, run_id)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    home = _deferred_dir(repo_root)
    if home is not None:
        try:
            home.rmdir()
        except OSError:
            pass


def read_deferred_abandon(repo_root: Path, run_id: str) -> Optional[dict]:
    """The recorded deferred-abandon marker of ``run_id`` (the marker dir first, then the run dir an older engine wrote), else None (absent or unreadable)."""
    import json

    for path in (_deferred_marker_path(repo_root, run_id), _legacy_marker_path(repo_root, run_id)):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def adopt_legacy_deferred(repo_root: Path, run_ids: Iterable[str]) -> int:
    """Move the run-dir markers of ``run_ids`` to the marker dir; the count moved. A run dir the caller did not name is not read."""
    home = _deferred_dir(repo_root)
    if home is None:
        return 0
    moved = 0
    for run_id in run_ids:
        old = _legacy_marker_path(repo_root, run_id)
        try:
            text = old.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            home.mkdir(parents=True, exist_ok=True)
            (home / f"{run_id}.json").write_text(text, encoding="utf-8")
            old.unlink(missing_ok=True)
        except OSError:
            continue
        moved += 1
    return moved


def reconcile_deferred_abandon(repo_root: Path, run_id: str) -> Optional[dict]:
    """Reconcile the run token, launcher record and durable run state of a deferred abandonment: the marker (with its ``remedy``) while a live workflow or live emit holder remains, else None after the marker and any stray run token are dropped, so the id is retired."""
    marker = read_deferred_abandon(repo_root, run_id)
    if marker is None:
        return None
    witness = _positive_liveness(
        repo_root, run_id, {"reason": "live-workflow"} if _stage_live(repo_root, run_id) else None
    )
    if witness is not None:
        return {**marker, "witness": witness, "remedy": deferred_abandon_remedy(run_id, witness)}
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        if run_token._read_rec(repo_root, run_id) is not None:
            run_token.discard(repo_root, run_id)
    except (OSError, ValueError):
        pass
    _clear_deferred_abandon(repo_root, run_id)
    return None


def _stage_live(repo_root: Path, run_id: str) -> bool:
    from coordinator_core.warm.live_runs import run_stage_live

    try:
        return bool(run_stage_live(repo_root, run_id))
    except Exception:  # noqa: BLE001 - an unreadable liveness read is no witness
        return False


def unreconciled_deferred_abandon_of_sizing(repo_root: Path, sizing_rel: str) -> Optional[dict]:
    """The first run bound to ``sizing_rel`` whose deferred abandonment is still unreconciled (its marker with ``remedy``), else None. Reconciles each marker it meets."""
    import os

    from coordinator_core.ops.dispatch_emit import run_token

    rel = run_token.normalize_sizing_rel(Path(repo_root), sizing_rel) or sizing_rel
    home = _deferred_dir(Path(repo_root))
    if home is None or not home.is_dir():
        return None
    try:
        with os.scandir(home) as it:
            entries = [e.name[: -len(".json")] for e in it if e.name.endswith(".json") and e.is_file()]
    except OSError:
        return None
    for name in sorted(entries):
        marker = read_deferred_abandon(Path(repo_root), name)
        if marker is None:
            continue
        named = marker.get("sizing_rel")
        if isinstance(named, str) and (run_token.normalize_sizing_rel(Path(repo_root), named) or named) != rel:
            continue
        held = reconcile_deferred_abandon(Path(repo_root), name)
        if held is not None:
            return held
    return None


def _clear_dirless_mint(repo_root: Path, run_id: str, dry_run: bool) -> Optional[dict]:
    """Abandon of an id whose token record exists but whose run dir never landed: discard the token
    (and its escrow); no marker, no reap, nothing to commit. None when no token record exists."""
    from coordinator_core.ops.dispatch_emit import run_token

    if run_token._read_rec(repo_root, run_id) is None and run_token.escrowed(repo_root, run_id) is None:
        return None
    if dry_run:
        return reply(run_id, ACTION_ABANDON, note="dry-run: token not discarded")
    run_token.discard(repo_root, run_id)
    return reply(run_id, ACTION_ABANDON, note=f"no {RECORD_DIR_ROOT}/{run_id}: stray mint token discarded")


def _minted_token_exists(repo_root: Path, run_id: str) -> bool:
    """True when the id was minted (a token record or its escrow exists) though no run dir landed."""
    from coordinator_core.ops.dispatch_emit import run_token

    return run_token._read_rec(repo_root, run_id) is not None or run_token.escrowed(repo_root, run_id) is not None


def _never_created(run_id: str) -> dict:
    """Typed refusal for a minted id whose emit never created its run dir: names the refire and the abandon.
    Trap: the emit may still be in flight; a start retried once the dir lands succeeds."""
    out = reply(run_id, ACTION_START, refusal=(
        f"{REFUSAL_NEVER_CREATED}: {run_id} was minted but its emit never created {RECORD_DIR_ROOT}/{run_id}; "
        f'refire the ask with dispatch.emit {{"preminted_run_id": "{run_id}", ...the original ask params}} '
        f'(or retry start if the emit is still running), or discard it: {OP_NAME} {{"run_id":"{run_id}","action":"abandon"}}'
    ))
    out["cause"] = CAUSE_NEVER_CREATED
    return out


def _never_fired_launcher(root: Path, run_id: str) -> Optional[str]:
    """The launcher id when `run_id` is halt-marked, passes the shared resume gate (`halt_pauses.resume_gate_refusal`)
    and no fire hosts it: `warp_live.run_has_no_runner`, or a parked resume launcher past its launch grace with no
    fire registered since. None for a live fire, a gate refusal or no halt marker; read-only, an unreadable
    record answers None (unknown is not dead)."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_record, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        if not (record_dir(root, run_id) / halted_run.HALTED_FILE).is_file():
            return None
        if halt_pauses.resume_gate_refusal(root, run_id) is not None:
            return None
        launcher_id = halt_pauses._never_fired_launchers(root).get(run_id)
        if launcher_id is None and not warp_live.run_has_no_runner(root, run_id):
            return None
        if launcher_id is None:
            latest = halt_resume_record.latest_launcher(record_dir(root, run_id))
            launcher_id = Path(latest["script_path"]).name.split(".")[0] if latest else "none-recorded"
        return launcher_id
    except (OSError, ValueError, KeyError):
        return None


def _parent_record(root: Path, run_id: str, contract) -> Optional[tuple]:
    """``(record_path, raw, ParentRecord, SiblingRun)`` of the readable parent record listing ``run_id``, else None."""
    from coordinator_core.ops.dispatch_emit import sibling_status

    parent_id = sibling_status._parent_of_run(root, run_id)
    if parent_id is None:
        return None
    path = root / contract.parent_record_rel(parent_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        parent = contract.ParentRecord.from_json(data)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    run = next((r for r in parent.runs if r.run_id == run_id), None)
    return None if run is None else (path, data, parent, run)


def _released_run(root: Path, run_id: str) -> Optional[tuple]:
    """``("released" | "abandoned", record_path, raw, parent_id, slice_sizing)`` for a run a close freed that never
    started, or that this op abandoned; None otherwise. Read-only; an unreadable status file is never released."""
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.ops.dispatch_emit import run_close
    from coordinator_core.warp_fire import fire_command

    status_path = root / contract.status_rel(run_id)
    status = None
    if status_path.exists():
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(status, dict):
            return None
    record = _parent_record(root, run_id, contract)
    if record is None:
        return None
    path, data, parent, run = record
    found = (path, data, parent.parent_id, run.slice_sizing)
    halted_here = (status or {}).get("reason") == ABANDON_REASON or run.hold_reason == ABANDON_REASON
    if halted_here and (status or {}).get("status", run.status) == contract.STATUS_HALTED:
        return ("abandoned", *found)
    try:
        statuses, view = run_close.release_view(root, parent)
    except (OSError, ValueError, KeyError):
        return None
    # ``released`` names sizings, so a same-sizing run that is not waiting must not match.
    waiting = statuses.get(run_id) in (contract.STATUS_AFTER, contract.STATUS_QUEUED)
    if waiting and run.slice_sizing and fire_command(run.slice_sizing) in view["released"]:
        return ("released", *found)
    return None


def _sizing_submit_call(sizing: str, kind: str) -> dict:
    """The call submitting ``sizing``: the ``engine-ask`` workflow for an attended native caller, else a headless
    ``engine_ask.submit`` under ``kind`` suffixed ``-submit``."""
    from coordinator_core.warp_fire import INVOKE_SUBMIT_COMMAND, fire_command

    if _native_caller() and not _caller_autonomous():
        return {"kind": kind, "command": fire_command(sizing)}
    payload = json.dumps({"sizing": sizing, "executor": "headless"}, separators=(",", ":"))
    return {"kind": f"{kind}-submit", "command": f"{INVOKE_SUBMIT_COMMAND} {shlex.quote(payload)}"}


def _start_released(run_id: str, sizing: str, dry_run: bool) -> dict:
    """``start`` of a released run: no script exists, so the starting call submits its slice sizing."""
    out = reply(run_id, ACTION_START)
    out["released"] = True
    out["sizing"] = sizing
    _mark_not_started(out, run_id, _sizing_submit_call(sizing, "engine-ask"))
    prefix = f"run {run_id} is released by research.close. "
    out["message"] = prefix + out["message"] + (" Nothing was prepared (dry_run)." if dry_run else "")
    return out


def _abandon_released(root: Path, run_id: str, found: tuple, dry_run: bool) -> dict:
    """Halt one released, unstarted run in its sibling status and its own parent-record entry."""
    from coordinator_core.ops.dispatch_emit import ask_fanout_contract as contract
    from coordinator_core.session import claimed_write

    state, record_path, data, parent_id, _sizing = found
    if state == "abandoned":
        return reply(run_id, ACTION_ABANDON, abandonment=ABANDONMENT_ACCEPTED, note="already abandoned")
    if dry_run:
        return reply(run_id, ACTION_ABANDON, note="dry-run: released run not abandoned")
    entry = {"status": contract.STATUS_HALTED, "parent_id": parent_id, "reason": ABANDON_REASON}
    status_path = root / contract.status_rel(run_id)
    status_path.parent.mkdir(parents=True, exist_ok=True)
    claimed_write.replace_text(status_path, json.dumps(entry, sort_keys=True) + "\n")
    for item in data.get("runs", ()):
        if item.get("run_id") == run_id:
            item["status"] = contract.STATUS_HALTED
            item["hold_reason"] = ABANDON_REASON
    claimed_write.replace_text(record_path, json.dumps(data, indent=2, sort_keys=True) + "\n")
    return reply(run_id, ACTION_ABANDON, abandonment=ABANDONMENT_ACCEPTED, note="released run abandoned before it started")


def _resumed_refusal_detail(root: Path, run_id: str) -> "tuple[str, bool]":
    """Refusal suffix for a ``resumed`` run: its newest launcher, ``launched_at``, and whether a driver exists (a
    live fire, or a heartbeat since the launch inside the runner grace). The launcher is offered as a call only
    when nothing has driven it: ``Workflow`` for an attended native caller, else ``workflow.fire``.
    Returns ``(suffix, offers_start)``; ``("", False)`` for any other run or an unreadable record. Writes nothing."""
    from datetime import datetime, timezone

    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halt_resume_record, halted_run

    rd = root / RECORD_DIR_ROOT / run_id
    try:
        if (halted_run._read(rd) or {}).get("status") != "resumed":
            return "", False
        latest = halt_resume_record.latest_launcher(rd)
        if latest is None:
            return "", False
        script, launched = latest["script_path"], latest["launched_at"]
        try:
            stage = json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stage = {}
        stamp = stage.get("last_activity_at") if isinstance(stage, dict) else None
        beat = _stage_time({"last_activity_at": stamp})
        driven = beat is not None and beat >= launched
        live = halted_run.fire_live(root, run_id) or (
            driven and time.time() - beat <= warp_live.MINTED_RUNNER_GRACE_SECONDS)
        at = datetime.fromtimestamp(launched, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return "", False
    heard = f"last_activity_at {stamp}" if stamp else "no last_activity_at"
    out = (f"; resumed by {script}, launched_at {at}: "
           f"{'a live driver exists' if live else 'no live driver'}, {heard}")
    if live or driven:
        return out, False
    fired = {"script_path": str(Path(root).resolve() / script)}
    if _native_caller() and not _caller_autonomous():
        return out + f'; start it with: Workflow({json.dumps({"scriptPath": fired["script_path"]})})', True
    no_route = attach_fire_params(fired, root, run_id, {})
    call = _script_start_call(fired, run_id, {}, no_route)
    if call["command"] is None:
        return out + f"; no starting call is available: {call['reason']}", False
    return out + f"; start it headless (not shown in the TUI) with: {call['command']}", True


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.minted_run": start or abandon one minted-only run."""
    p = params if isinstance(params, dict) else {}
    run_id = p.get("run_id")
    sizing = p.get("sizing")
    action = p.get("action")
    shown = run_id if isinstance(run_id, str) else ""
    initial_only = p.get("initial_only", False)
    if not isinstance(initial_only, bool) or (initial_only and (action != ACTION_START or run_id is None)):
        return reply(shown, action, refusal=f"{REFUSAL_BAD_PARAMS}: initial_only requires action start and an explicit run_id")
    if repo_root is None:
        return reply(shown, action if action in ACTIONS else None, refusal=f"{REFUSAL_NO_REPO}: {OP_NAME} requires repo_root")
    if run_id is None and isinstance(sizing, str) and sizing:
        if action not in ACTIONS:
            return reply("", None, refusal=f"{REFUSAL_BAD_PARAMS}: action must be one of {', '.join(ACTIONS)}")
        run_id, refusal = _halted_run_of_sizing(main_worktree_root(Path(repo_root)), sizing)
        if refusal:
            return reply("", action, refusal=refusal)
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return reply(shown, None, refusal=f'{REFUSAL_BAD_PARAMS}: run_id must be a run id; pass {{"run_id": "<id>", "action": "start|refresh|recompose|abandon"}} or {{"sizing": "<sizing_rel>", "action": ...}}')
    if action not in ACTIONS:
        return reply(run_id, None, refusal=f"{REFUSAL_BAD_PARAMS}: action must be one of {', '.join(ACTIONS)}")
    # Trap: the engine keys this op `common_dir`, so repo_root arrives as `<repo>/.git`, not the worktree root.
    root = main_worktree_root(Path(repo_root))
    if action in (ACTION_START, ACTION_REFRESH, ACTION_RECOMPOSE):
        from coordinator_core.ops.dispatch_emit import run_hold

        if run_hold.blocks_launch(root, run_id):
            return reply(run_id, action, refusal=run_hold.release_hint(run_id))
    if initial_only:
        return _start_initial(root, run_id, dry_run=bool(p.get("dry_run")))
    run_dir = root / RECORD_DIR_ROOT / run_id
    if not run_dir.is_dir():
        if action == ACTION_ABANDON:
            cleared = _clear_dirless_mint(root, run_id, bool(p.get("dry_run")))
            if cleared is not None:
                return cleared
        if action == ACTION_START and emit_live(root, run_id):
            return emit_pending_reply(run_id)
        if action == ACTION_START and _minted_token_exists(root, run_id):
            return _never_created(run_id)
        if action in (ACTION_START, ACTION_ABANDON) and not _minted_token_exists(root, run_id) and not emit_live(root, run_id):
            found = _released_run(root, run_id)
            if found is not None:
                if action == ACTION_ABANDON:
                    return _abandon_released(root, run_id, found, bool(p.get("dry_run")))
                state, _record_path, _raw, _parent_id, slice_sizing = found
                if state == "released":
                    return _start_released(run_id, slice_sizing, bool(p.get("dry_run")))
                return reply(run_id, action, refusal=(
                    f"{REFUSAL_ABANDONED}: {run_id} was released by research.close and then abandoned; no call starts it"))
        return reply(run_id, action, refusal=f"{REFUSAL_NOT_FOUND}: no {RECORD_DIR_ROOT}/{run_id}")
    if action == ACTION_ABANDON and _self_resumed_launcher(root, run_dir):
        return _retire_same_id_launcher(root, run_id, bool(p.get("dry_run")))
    # A refire close whose successor never launched is voided here, so the prior run is not stranded past minted.
    starting = action in (ACTION_START, ACTION_REFRESH, ACTION_RECOMPOSE)
    staged = not _never_staged(run_dir)
    dry_run = bool(p.get("dry_run"))
    revivable = starting and dry_run and halted_run_refire_close(run_dir)
    revived = starting and not dry_run and revive_unstarted_supersede(root, run_id)
    if revived and staged:
        return _resume_in_place(root, run_id, action)
    never_fired = (_never_fired_launcher(root, run_id) or "") if action == ACTION_START and not revived else ""
    unfired = action == ACTION_START and not revived and not never_fired and staged_unfired(root, run_id)
    minted_only = is_minted_only(run_dir)
    if not (revived or revivable or never_fired or unfired or minted_only or (starting and is_unstarted_mint_halt(run_dir))
            or _failed_before_staging(run_dir)
            or (action == ACTION_ABANDON and _abandonable_halt(root, run_dir, run_id, bool(p.get("dry_run"))))):
        from coordinator_core.ops.dispatch_emit.run_exit import working_exit

        detail, offers_start = _resumed_refusal_detail(root, run_id) if action == ACTION_START else ("", False)
        exit_ = {} if offers_start else working_exit(root, run_id)
        hint = f"; working call: {exit_['command']}" if exit_.get("command") else ""
        return reply(run_id, action, refusal=(
            f"{REFUSAL_PAST_MINTED}: {run_id} is past stage minted or halt-marked{detail}{hint}"))
    if action == ACTION_REFRESH:
        return _refresh(root, run_id, bool(p.get("dry_run")))
    if action == ACTION_RECOMPOSE:
        return _recompose(root, run_id, bool(p.get("dry_run")))
    if action == ACTION_START and dry_run:
        return _start_dry_run(root, run_id)
    if action == ACTION_START:
        out = _start(root, run_id, require_minted=minted_only)
        why = ("staged_unfired: no fire record, handoff or driver holds this staged run" if unfired
               else f"launcher_never_fired {never_fired}" if never_fired else None)
        if why and out.get("ok"):
            out["note"] = "; ".join(filter(None, (why, out.get("note"))))
        return out
    return _abandon(root, run_id, bool(p.get("dry_run")))
