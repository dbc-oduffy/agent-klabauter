"""``dispatch.minted_run``: start, refresh or abandon a run left at stage ``minted``.

Params: ``{run_id: str, action: "start" | "refresh" | "recompose" | "abandon", dry_run?: bool}``; ``{sizing: str}`` stands for ``run_id``
and names the halted run of that sizing (``halted_run.halted_run_to_resume``). A ``run_failed`` halt of a run that
never staged is startable and abandonable.
Reply: ``{ok, run_id, action, fire_args | null, landed_sha | null, refusal | null}``; a refusal
carries ``ok: false`` and a one-line ``refusal`` naming the cause. ``start`` returns ``script_path`` as an absolute path, a
stage-loop start script under ``scratch/warp``: fire that path with no args (it carries
``repoRoot``/``runToken`` and follows ``stage_pending`` into the staged twin); ``fire_args`` is null and
``run_script`` names the run's own script, which is never fired directly. A run script that holds its own
``workflow()`` reader is the exception: ``script_path`` is that script and ``fire_args`` its args, fired
top-level so the reader is the only nesting level. ``abandon`` writes the halt
marker, discards the run token and lands the record through ``abandoned_runs`` (``run_ids=[run_id]``).
``refresh`` is for a minted run whose script was re-emitted after its token was minted (or whose token was
discarded to ``retired``): it drops the stale escrow, re-mints a token bound to the run script under the same
run id (the replaced live record is retired; a stale retired receipt with no live record is superseded), escrows
it and then answers as ``start`` does. A run whose token is claimed or spent refuses ``run-started`` and names
the abandon. ``recompose`` re-runs the run's emit with its recorded params and ``ask_brief`` re-composed from the
EM context recorded under its ``em_context_digest`` (``em_context_record``), re-mints the token bound to the rewritten
script under the same run id and answers as ``start``; the same ``run-started`` refusal applies, and no recorded
params, digest or body refuses ``params-unrecorded``, ``no-em-context`` or ``record-missing``.
The reap holds a run younger than its quiet window, so a fresh abandon replies ``landed_sha: null`` and
``note`` names the reap's skip reason; the halt marker still blocks any start.

``abandon`` on an id with no run dir (announced, never written) only discards its token and replies
ok; with no token either it refuses ``run-not-found``. ``start`` on it always refuses: with a minted token it
refuses ``never-created`` (reply ``cause: never_created``) naming the ``dispatch.emit`` refire and the abandon;
with no token, ``run-not-found``. While the run's emit holds its liveness record (``emit_scope``, a live pid),
``start`` instead answers ``emit-pending`` with ``status: emit_pending`` and ``retry_after``; a dead pid reads gone.

A run is startable only while it is minted-only (``halted_run._is_shell``: no halt marker, progress record
absent or at ``minted``); a run past ``minted`` is refused. A staged run whose successorless refire close is voided
by the start is not started: the reply carries ``next_action``, the engine-ask refire of its sizing, which resumes
it in place. ``abandon`` also admits a ``halted`` run, or a voidable refire close, with no live owner; a landed,
closed or live-owned run is refused. In-process file
reads only on the refusal path; ``start`` waits up to ``SCRIPT_WAIT_SECS`` for a script an emit is still writing,
mints and escrows a run token when none is escrowed, and also writes one ``scratch/warp/defer-*.workflow.mjs`` file
(``dry_run`` does not apply to it) and appends the caller's session to run-stage ``driver_session_ids``
when one resolves; no git spawn.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Iterator, Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import em_context_record, emit_failure
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT
from coordinator_core.ops.dispatch_emit.halted_run import (
    _is_shell, is_unstarted_mint_halt, revive_unstarted_supersede, write_halt_marker,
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
REFUSAL_NO_SCRIPT = "script-missing"
REFUSAL_REAP_FAILED = "reap-failed"
REFUSAL_NO_EXIT_CRITERION = "no-exit-criterion"
ROADMAP_MARKER_KEYS = ("roadmap_id", "roadmap_row", "roadmap_stub")
REFUSAL_CHILD_LIVE = "child-run-live"
ABANDON_REASON = "minted-run-abandoned-by-em"


def reply(run_id: str, action: Optional[str], *, fire_args: Optional[dict] = None,
          landed_sha: Optional[str] = None, refusal: Optional[str] = None,
          script_path: Optional[str] = None, note: Optional[str] = None) -> dict:
    """The one reply shape; ``ok`` is false exactly when ``refusal`` is set. ``script_path`` and
    ``note`` appear only when given."""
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
    return out


def is_minted_only(run_dir: Path) -> bool:
    """True when ``run_dir`` exists and holds no work past ``minted`` (the halted_run shell predicate)."""
    return run_dir.is_dir() and _is_shell(run_dir)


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

    return record is not None and (not record or pid_alive(record.get("pid")))


def _claim_emit_record(path: Path, run_id: str) -> Optional[str]:
    """Create the record for this call stack; its token, or None when a live holder (or an unwritable home) keeps it."""
    mine = {"pid": os.getpid(), "tid": threading.get_ident(), "run_id": run_id, "token": uuid.uuid4().hex}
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
    try:
        yield
    finally:
        if token is not None and path is not None:
            try:
                if (_read_emit_record(path) or {}).get("token") == token:
                    path.unlink(missing_ok=True)
            except OSError:
                pass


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


def _record_dead_emit(repo_root: Path, run_id: str, record: dict) -> None:
    """Record the refusal of a run whose dead emit holder left no script; a script on disk or any halt marker is left alone.
    Trap: ``emit_live`` removes the dead record, so this must run before the unlink."""
    if (repo_root / RUN_DIR_ROOT / f"{run_id}{RUN_SCRIPT_SUFFIX}").is_file():
        return
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        if halted_run._read(record_dir(repo_root, run_id)):
            return
    except ValueError:
        return
    try:
        emit_failure.record(
            repo_root, run_id, sizing_rel=_run_sizing(repo_root, run_id), session_id=None,
            refusal=(
                f"the emit of {run_id} ended without writing its script: its process (pid {record.get('pid')}) is gone, "
                f"most likely killed when its submission outran the hook budget; re-submit the sizing, or abandon: "
                f'{OP_NAME} {{"run_id":"{run_id}","action":"abandon"}}'
            ),
        )
    except (OSError, ValueError):
        pass


def emit_held_by_other(repo_root: Path, run_id: str) -> bool:
    """True when a live emit of ``run_id`` runs on another thread or process; this call stack's own (nested) hold reads False."""
    path = _emit_record_path(repo_root, run_id)
    if path is None:
        return False
    record = _read_emit_record(path)
    if not _holder_live(record):
        return False
    return not (record and record.get("pid") == os.getpid() and record.get("tid") == threading.get_ident())


def emit_pending_reply(run_id: str, action: Optional[str] = ACTION_START) -> dict:
    """The typed wait answer for a request that arrives while the run's emit is live: ``status``/``retry_after`` ride the reply."""
    out = reply(run_id, action, refusal=(
        f"{REFUSAL_EMIT_PENDING}: the emit of {run_id} is still running; retry after {EMIT_RETRY_AFTER_SECS}s"))
    out["status"] = STATUS_EMIT_PENDING
    out["retry_after"] = EMIT_RETRY_AFTER_SECS
    return out


def _start_token(repo_root: Path, run_id: str, script_rel: str) -> Optional[str]:
    """The run's escrowed token, else a fresh one bound to ``script_rel`` and escrowed; None when no mint can bind.
    Trap: the commit leg presents ``script_rel`` to ``run_token.admits``, so the mint binds to the run script path;
    ``carry_prior`` keeps a token a running script already holds."""
    from coordinator_core.ops.dispatch_emit import run_token

    token = run_token.escrowed(repo_root, run_id)
    if token:
        return token
    prior = run_token._read_rec(repo_root, run_id) or {}
    try:
        token = run_token.mint(
            repo_root, run_id, script_rel, session_id=prior.get("session_id"),
            sizing_rel=prior.get("sizing_rel"), carry_prior=True,
        )
    except (OSError, ValueError):
        return None
    run_token.escrow(repo_root, run_id, token)
    return token


def start_args(repo_root: Path, run_id: str, *, wait: bool = True, mint: bool = True) -> dict:
    """``fire_args`` and ``script_path`` of the run's own script, waiting up to ``SCRIPT_WAIT_SECS`` for an emit still
    writing it. Carries ``runToken``: the escrowed token, else one minted and escrowed here.
    A predicate caller passes ``wait=False, mint=False``: no sleep, no token write, the escrowed token only."""
    from coordinator_core.ops.dispatch_emit import run_token

    script_rel = f"{RUN_DIR_ROOT}/{run_id}{RUN_SCRIPT_SUFFIX}"
    script = repo_root / script_rel
    present = script.is_file()
    if not present:
        failed = emit_failure.read(repo_root, run_id)
        if failed:
            return reply(run_id, ACTION_START, refusal=f"{emit_failure.REFUSAL_EMIT_FAILED}: {failed}")
    if not present and wait:
        if emit_live(repo_root, run_id):
            return emit_pending_reply(run_id)
        failed = emit_failure.read(repo_root, run_id)
        if failed and not script.is_file():
            return reply(run_id, ACTION_START, refusal=f"{emit_failure.REFUSAL_EMIT_FAILED}: {failed}")
        present = _wait_for_script(script)
    if not present:
        return reply(run_id, ACTION_START, refusal=(
            f"{REFUSAL_NO_SCRIPT}: no {script_rel} after {SCRIPT_WAIT_SECS:g}s; "
            f"retry the start if the emit is still running, else abandon: {OP_NAME} "
            f'{{"run_id":"{run_id}","action":"abandon"}}'
        ))
    fire_args = {"repoRoot": repo_root.as_posix()}
    token = _start_token(repo_root, run_id, script_rel) if mint else run_token.escrowed(repo_root, run_id)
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


def _record_caller_as_driver(repo_root: Path, run_id: str) -> None:
    """Append the calling session to the run's ``driver_session_ids`` so the staged-stall scan reads its journals.
    Trap: no resolved session means no write (a warm engine must never record its spawner's id); an absent
    run-stage record or a failed write never fails the start."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_driver_session_at
    from coordinator_core.session.core import carried_session_id, in_warm_served_request, resolve_session_id

    session_id = carried_session_id() or ("" if in_warm_served_request() else resolve_session_id())
    if not session_id:
        return
    try:
        record_driver_session_at(repo_root / RECORD_DIR_ROOT / run_id, session_id)
    except (ValueError, OSError):
        return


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


def _start(repo_root: Path, run_id: str) -> dict:
    """The stage-loop start script for the run: ``script_path`` is that script, ``run_script`` the run's own.
    A run whose script (or staged twin) holds its own ``workflow()`` reader is the start script itself, fired with ``fire_args``.
    Trap: firing a launcher-child ``run_script`` directly ends at ``stage_pending`` with nothing starting the staged twin."""
    from coordinator_core.hooks.submit_engine_ask import write_direct_start_script

    refused = _no_criterion_refusal(repo_root, run_id, ACTION_START)
    if refused is not None:
        return refused
    args = start_args(repo_root, run_id)
    if not args["ok"]:
        return args
    _record_caller_as_driver(repo_root, run_id)
    reader = reader_script_rel(repo_root, run_id, args["script_path"])
    if reader is not None:
        out = reply(run_id, ACTION_START, fire_args=args["fire_args"], script_path=str(Path(repo_root).resolve() / reader))
        out["run_script"] = args["script_path"]
        return out
    script = write_direct_start_script(repo_root, run_id, args["script_path"], args["fire_args"])
    out = reply(run_id, ACTION_START, script_path=str(Path(script).resolve()))
    out["run_script"] = args["script_path"]
    return out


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
    prior = run_token._read_rec(repo_root, run_id) or {}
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


def _recorded_emit_params(repo_root: Path, run_id: str) -> Optional[dict]:
    """The ``dispatch.emit`` params the run was emitted with, as far as the repo recorded them, else None.
    Sources: a deferred emit's ``defer-params-*.json`` naming the run as ``preminted_run_id``/``reserved_run_id``,
    else the run's ``*.carry.json`` (its brief and launcher context) with the ask from ``relayed-ask.md``.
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
        return None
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
        return None, f"{REFUSAL_NO_EM_CONTEXT}: the recorded emit params of {run_id} carry no em_context_digest; nothing to recompose"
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

    if held is None or any(run_token._present(repo_root, run_id, **kind) for kind in ({}, {"claimed": True}, {"spent": True})):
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
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    script_rel = f"{RUN_DIR_ROOT}/{run_id}{RUN_SCRIPT_SUFFIX}"
    held = run_token._read_rec(repo_root, run_id)
    held_token = run_token.escrowed(repo_root, run_id)
    prior = held or {}
    # Trap: a held unfired token for the same ask makes the emit answer the existing script as a resend;
    # the token is retired first so the emit rewrites the script, and a failed emit restores it.
    run_token.discard(repo_root, run_id, wake=False)
    failure = None
    try:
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
    out = _start(repo_root, run_id)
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
    """True for a `run_failed` halt of a run that never staged (the fire died before its script ran): nothing to resume."""
    from coordinator_core.ops.dispatch_emit import halted_run

    marker = halted_run._read(run_dir) or {}
    return marker.get("halted") == "run_failed" and marker.get("status") == halted_run.STATUS_HALTED and _never_staged(run_dir)


def _resume_in_place(repo_root: Path, run_id: str, action: str) -> dict:
    """Reply for a staged run whose refire close was just voided back to ``halted``: it is never started as a fresh mint;
    ``next_action`` names the engine-ask refire of its bound sizing, which resumes it in place."""
    sizing = _run_sizing(repo_root, run_id)
    out = reply(run_id, action, note=f"{run_id} is staged: its refire close was voided; refire its sizing to resume it in place")
    out["next_action"] = {
        "kind": "engine-ask-refire", "sizing": sizing,
        "command": f'Workflow({{name: "coordinator:engine-ask", args: {{"sizing": "{sizing}"}}}})',
    }
    return out


def _abandonable_halt(repo_root: Path, run_dir: Path, run_id: str, dry_run: bool) -> bool:
    """True when ``run_dir`` holds a ``halted`` marker, or a successorless ``superseded-by-refire`` close that
    ``revive_unstarted_supersede`` voids back to ``halted`` (not on a dry run), with no live owner.
    A landed, closed or other-superseded marker, and a run an owning session holds, read False."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.warm.live_runs import run_owner_holds

    marker = halted_run._read(run_dir) or {}
    status = marker.get("status")
    if run_owner_holds(repo_root, run_id):
        return False
    if status == halted_run.STATUS_HALTED:
        return True
    evidence = halted_run._refire_evidence(marker)
    if status != halted_run.STATUS_SUPERSEDED or evidence is None:
        return False
    return dry_run or revive_unstarted_supersede(repo_root, run_id)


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


def chained_child(repo_root: Path, run_id: str, accept=None) -> Optional[str]:
    """Run id of the first run whose ``run.json`` ``chain_parent`` is ``run_id`` (and that ``accept`` admits, when given), else None. Trap: only
    warp dirs dated on or after the ask are opened: a chained child's id need not embed the ask's hash
    (6 of 15 real children do not), but it is minted after the ask."""
    from coordinator_core.session import record_homes

    stamp = run_id.split("-")[1][:8] if run_id.count("-") >= 2 else ""
    since = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}" if stamp.isdigit() and len(stamp) == 8 else ""
    try:
        names = sorted(e.name for e in os.scandir(record_homes.home_dir(str(repo_root), "warp")) if e.name != run_id and (not since or e.name[5:15] >= since))
    except OSError:
        return None
    for name in names:
        try:
            data = json.loads((repo_root / RECORD_DIR_ROOT / name / "run.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("chain_parent") == run_id and (accept is None or accept(name)):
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
    sha = reaped.get("committed_sha")
    skip = next((x for x in reaped.get("skipped") or () if isinstance(x, dict) and x.get("run_id") == run_id), None)
    note = f"reap skipped: {skip.get('reason')}" if skip and not sha else None
    return reply(run_id, ACTION_ABANDON, landed_sha=sha, note=note)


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


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.minted_run": start or abandon one minted-only run."""
    p = params if isinstance(params, dict) else {}
    run_id = p.get("run_id")
    sizing = p.get("sizing")
    action = p.get("action")
    shown = run_id if isinstance(run_id, str) else ""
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
        return reply(run_id, action, refusal=f"{REFUSAL_NOT_FOUND}: no {RECORD_DIR_ROOT}/{run_id}")
    # A refire close whose successor never launched is voided here, so the prior run is not stranded past minted.
    starting = action in (ACTION_START, ACTION_REFRESH, ACTION_RECOMPOSE)
    staged = not _never_staged(run_dir)
    revived = starting and revive_unstarted_supersede(root, run_id)
    if revived and staged:
        return _resume_in_place(root, run_id, action)
    if not (revived or is_minted_only(run_dir) or (starting and is_unstarted_mint_halt(run_dir))
            or _failed_before_staging(run_dir)
            or (action == ACTION_ABANDON and _abandonable_halt(root, run_dir, run_id, bool(p.get("dry_run"))))):
        return reply(run_id, action, refusal=f"{REFUSAL_PAST_MINTED}: {run_id} is past stage minted or halt-marked")
    if action == ACTION_REFRESH:
        return _refresh(root, run_id, bool(p.get("dry_run")))
    if action == ACTION_RECOMPOSE:
        return _recompose(root, run_id, bool(p.get("dry_run")))
    if action == ACTION_START:
        return _start(root, run_id)
    return _abandon(root, run_id, bool(p.get("dry_run")))
