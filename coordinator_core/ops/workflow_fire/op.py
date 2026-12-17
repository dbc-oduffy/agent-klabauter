"""
coordinator_core.ops.workflow_fire.op — JSON-RPC "workflow.fire" and
"workflow.fire_status" operations.

Purpose: thin RPC wrapper registering the two-op surface this package
exists for -- ``workflow.fire`` spawns exactly one detached ``claude -p``
child per emitted workflow script and returns the fire registry record as
the run handle; ``workflow.fire_status`` re-reads and refreshes that record
by ``fire_id``. All spawning, plugin-dir resolution, and registry I/O lives
in ``fire.py`` -- this module's only original code is param validation and
mapping library exceptions to the JSON-RPC error contract other ops in
this family use (``ValueError`` for a missing/invalid param, matching
``dispatch_emit.op``'s convention).

Spec backlink: docs/plans/2026-08-18-agent-klabauter-fires-the-workflows-it-emits.md
§ C4

Wire params -- workflow.fire:
    script_path (str, required)   -- path to the emitted workflow ``.mjs``
                                      script to fire. Must exist on disk.
    backend (str, optional)       -- ``codex`` selects the native Workflow
                                      executor and Codex workers; ``claude``
                                      keeps the existing Claude driver.
                                      Omitted preserves the legacy Claude
                                      default. ``engine_ask.submit`` selects
                                      Codex by default when firing.
    expected (str, optional)      -- the hex sha256 digest of the script the
                                      caller itself emitted -- ``dispatch.
                                      emit``'s own reply ``"sha256"`` key,
                                      threaded straight through, NEVER the
                                      script text. When supplied, checked
                                      against the on-disk bytes' digest via
                                      ``dispatch_emit.op.
                                      guard_against_fired_drift`` BEFORE the
                                      spawn -- refuses
                                      (``dispatch_emit.op.FiredDriftError``)
                                      a fire whose script changed on disk
                                      between emit and this call (a peer
                                      overwrote the deterministic emission
                                      path). Omitted, the fire is unverified
                                      -- the same behavior as before this
                                      param existed.
    model (str, optional)         -- Claude driver model; defaults to
                                      ``fire.DEFAULT_MODEL`` (cheap tier --
                                      the driver calls one tool once).
    max_turns (int, optional)     -- child turn cap; when omitted, scales
                                      with the emitted script's own declared
                                      phase and nested ``workflow({`` start
                                      count (``fire._scaled_max_turns``,
                                      floor ``fire.DEFAULT_MAX_TURNS``) rather
                                      than a bare constant that never grew
                                      with the workflow it bounds
                                      (klabauter#41). A run-bound fire that
                                      ends ``error_max_turns`` before any phase
                                      is refired once with a manifest-scaled
                                      cap (``notify.refresh_record``).
    claude_bin (str, optional)    -- the ``claude`` binary to invoke;
                                      defaults to ``"claude"`` (resolved via
                                      PATH, same as the interactive shim).
    concurrency_cap (int, optional) -- live-fire refusal threshold;
                                      omitting it admits any number of fires.
    run_id (str, optional)        -- the run this fire drives; stored on the
                                      record so ``workflow.fire_status``
                                      reports ``outcome: not_landed`` for a
                                      clean exit whose run-stage is not
                                      ``landed``.
    notify_to (str, optional)     -- peer name notified by the warm engine
                                      when it observes driver exit.
                                      Native runs checkpoint and queue their
                                      notice on completion without polling.
    timeout_s (int, optional)     -- total native execution budget, including
                                      admission, agents and terminal action;
                                      defaults to 14400, bounded to 1..86400.

Reply fields -- workflow.fire:
    the fire registry record (see ``fire.fire_workflow`` docstring): {
      "fire_id", "pid", "script_path", "repo_root", "plugin_dir",
      "claude_bin", "model", "max_turns", "command", "started_at",
      "log_path", "state", "exit_code", "exit_code_note", "outcome",
      "outcome_basis", "failure_subtype", "driver_session_id",
      "status_checked_at", "status_checked_at_iso", "log_size_bytes",
      "publish_lag_message", "_readme" }
      ``repo_root`` (claude-klabauter#41) is the resolved worktree ``cwd``
      this fire's ``script_path`` was checked against (``None`` when no
      ``repo_root`` was resolvable for this call) -- see fire-time
      refusal, below.
      ``failure_subtype`` (claude-klabauter#37) is the driver's own
      terminal ``subtype`` (e.g. ``"error_max_turns"``) whenever
      ``outcome`` is ``"failed"``; absent otherwise.
      ``publish_lag_message`` (DR-335) is non-``None`` only when the
      published engine mirror is more than 30 minutes AND more than zero
      engine-touching commits behind this fire's source tree -- see
      ``coordinator_core.warm.skew.publish_lag``/``publish_lag_message``.
      ``None`` covers both "current" and "cannot tell"; this run always
      executes the published mirror regardless of this field's value.
      ``state``, ``exit_code`` and ``outcome`` are valid only as of
      ``status_checked_at`` -- the record is NOT written when the child
      exits, so a raw file read can report a dead run as running.
      ``_readme`` carries that fact for a reader who has only the file;
      ``workflow.fire_status`` is the refreshing read.
      ``exit_code`` is permanently ``None`` for a reaped child (detached
      spawn, no surviving parent -- ``exit_code_note`` says so in-band);
      ``outcome`` (``clean`` / ``truncated`` / ``unknown``, with
      ``outcome_basis`` naming the evidence) is what separates a clean
      finish from a truncation, classified from the child's own log.
      ``outcome: "clean"`` means the DRIVER finished, NOT that any phase
      did work -- for that, open the harness's workflow journal under
      ``driver_session_id`` (absent when no result envelope was recovered).
      See ``fire.fire_status``'s docstring for the reader move.
      ``log_size_bytes`` is a cheap, non-authoritative signal only -- see
      ``fire.fire_status`` docstring: a ``0`` flags "nothing captured yet",
      a non-zero value is NOT proof any phase succeeded.

Wire params -- workflow.fire_status:
    fire_id (str, required unless run_id)
                                  -- the ``fire_id`` from a prior
                                      ``workflow.fire`` reply.
    run_id (str, optional)        -- used when ``fire_id`` is absent: the
                                      run's unique owner (its stage fire
                                      binding, else its only record) is
                                      read; no record, several records
                                      or unreadable ones give
                                      ``{"run_id": ..., "found": False,
                                      "ownership": "unavailable"|"ambiguous"}``.

Reply fields -- workflow.fire_status:
    the refreshed registry record, or ``{"fire_id": ..., "found": False}``
    if no record exists for ``fire_id``. Always carries ``backend_family``
    (the record's family, ``"claude"`` for driver fires). A headless fire
    also carries ``preflight`` (the fire-time credit/auth check status) and,
    when a worker died on a backend credit or auth failure, ``halt_reason``
    and ``halt_backend`` (typed from ``AgentBackendExhausted``).

Negative-spec:
  - Does NOT spawn a child per phase -- one child per fired workflow (see
    ``fire.py`` module docstring). Not this module's own decision to
    re-litigate; it only forwards the caller's one ``script_path``.
  - Does NOT wait on the fired child or poll it to completion -- returns
    as soon as ``fire.fire_workflow`` confirms liveness (bounded window,
    see that function's docstring).
  - Does NOT add any repo_root-resolution logic of its own -- this module
    only forwards the envelope's ``repo_root`` straight through as
    ``fire.fire_workflow(..., cwd=str(repo_root) if repo_root is not None
    else None)``. Registry placement DOES therefore depend on the
    envelope's ``repo_root`` whenever a caller supplies one: it becomes the
    ``cwd`` that ``fire.py``'s ``_registry_dir`` -> ``sessions_dir`` walks
    from. When ``repo_root`` is absent, ``fire.fire_workflow`` no longer
    falls back to the firing process's own ambient cwd -- it resolves the
    target tree from ``script_path`` itself instead, or refuses via
    ``fire.RepoRootUnresolvableError`` when even that is not a git tree
    (klabauter#37; see ``fire._resolve_target_repo``).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.backends import check as check_backend
from coordinator_core.ops.workflow_fire.intended_stop import INTENDED_STOP_OUTCOMES
from coordinator_core.ops.workflow_fire.wait import DEFAULT_TIMEOUT_S

if TYPE_CHECKING:
    from coordinator_core.ops.workflow_fire.session_runs import FireOwnership


@register_op("workflow.fire")
def _workflow_fire(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "workflow.fire" handler -- see module docstring for the
    wire contract.

    Raises:
        ValueError -- if ``script_path`` is missing.
        fire.ScriptNotFoundError -- if ``script_path`` does not exist.
        fire.RepoRootUnresolvableError -- if no ``repo_root`` was resolved
            AND ``script_path`` does not itself resolve to a git tree
            (fail-loud; never silently proceeds against the firing
            process's own ambient cwd, see klabauter#37).
        fire.ScriptOutsideRepoRootError -- if ``script_path`` does not live
            under the resolved repo root (klabauter#41 -- a fire aimed at
            the wrong tree used to spawn a child that could not read its
            own script and still reported success).
        fire.PluginDirResolutionError -- if ``--print-plugin-dir`` cannot
            be resolved (fail-loud; never silently omits the flag).
        fire.ConcurrencyCapExceededError -- if the live-fire count is at
            or above the cap.
        fire.ChildSpawnFailedError -- if no child could be spawned (OSError).
            Fast child exits return their terminal handle, never invite a duplicate fire.
        dispatch_emit.op.FiredDriftError -- if ``expected`` is supplied and
            differs from the on-disk bytes at ``script_path``.
    """
    plan = _fire_plan(params)
    refusal = _off_family_refusal(params, repo_root)
    if refusal is not None:
        return refusal
    params, plan = _family_defaults(params, plan, repo_root)
    from coordinator_core.ops.workflow_fire.authority import require_fire_authority

    principal = require_fire_authority(
        plan["script_path"], plan["expected"], cwd=str(repo_root) if repo_root is not None else None,
        native=plan["executor"] == "headless",
        backend=plan["backend"] or ("codex" if plan["executor"] == "headless" else "claude"),
        submitted_session_id=params.get("caller_session_id"),
    )
    return _fire_authorized(params, repo_root, principal, _plan=plan)


def _family_defaults(params: dict, plan: dict, repo_root: Optional[Path]) -> tuple:
    """`(params, plan)` with an omitted backend and executor set to the calling EM's family (claude -> claude
    executor; another family -> that backend, headless); unchanged when either is given or no family resolves."""
    if params.get("backend") is not None or params.get("executor") is not None:
        return params, plan
    from coordinator_core.ops.dispatch_emit.em_family import em_family

    family = em_family(repo_root)
    if family is None:
        return params, plan
    check_backend(family)
    executor = "claude" if family == "claude" else "headless"
    return ({**params, "backend": family, "executor": executor},
            {**plan, "backend": family, "executor": executor})


def _off_family_refusal(params: dict, repo_root: Optional[Path]) -> Optional[dict]:
    """`{refused: bad-request}` for an explicit backend or claude executor off `em_family`; None when none resolves."""
    from coordinator_core.ops.dispatch_emit.em_family import em_family

    family = em_family(repo_root)
    if family is None:
        return None
    if params.get("backend") is not None and params["backend"] != family:
        return {"refused": "bad-request",
                "reason": f"backend {params['backend']!r} is not this EM's family ({family}); drop backend, the engine sets it."}
    if params.get("executor") == "claude" and family != "claude":
        return {"refused": "bad-request",
                "reason": f"executor 'claude' is not this EM's family ({family}); drop executor, the engine sets it."}
    return None


def _fire_plan(params: dict) -> dict:
    """Validate `params` and resolve the fire's derived values; the checks `_workflow_fire` runs before authority."""
    notify_to = params.get("notify_to")
    if notify_to is not None and (not isinstance(notify_to, str) or not notify_to.strip()):
        raise ValueError("notify_to must be a non-empty peer name")
    script_path = params.get("script_path")
    if not script_path:
        raise ValueError("workflow.fire requires param: script_path")

    expected = params.get("expected")
    if expected is not None:
        # Imported here, not at module top -- avoids widening this
        # package's own import surface for every caller that never passes
        # ``expected`` (the ordinary case today).
        from coordinator_core.ops.dispatch_emit.op import guard_against_fired_drift

        guard_against_fired_drift(Path(script_path), expected)

    script = Path(script_path)
    if (params.get("backend") is None and params.get("executor") is None
            and script.match("scratch/warp/ask-*.workflow.mjs")):
        raise ValueError("Issued ask requires an explicit execution route. Use the submit receipt's "
                         "fire_params or recover the backend and executor from the original submit.")
    run_id = params.get("run_id")
    if params.get("refire") is True and script.match("scratch/warp/ask-*.workflow.mjs"):
        from coordinator_core.ops.dispatch_emit.run_token import is_ask_run_id

        issued_id = script.name.removesuffix(".workflow.mjs")
        if is_ask_run_id(issued_id):
            if run_id is not None and run_id != issued_id:
                raise ValueError("refire run_id differs from the issued ask script")
            run_id = issued_id
    elif run_id is None and script.match("scratch/warp/ask-*.workflow.mjs"):
        from coordinator_core.ops.dispatch_emit.run_token import is_ask_run_id

        issued_id = script.name.removesuffix(".workflow.mjs")
        if is_ask_run_id(issued_id):
            run_id = issued_id
    backend = params.get("backend")
    if backend is not None:
        check_backend(backend)
    executor = params.get("executor", "headless" if backend not in (None, "claude") else "claude")
    if executor == "claude" and backend not in (None, "claude"):
        raise ValueError(f"a {backend} backend cannot use the Claude executor")
    if params.get("private_engine") is not None and (backend != "codex" or executor != "headless"):
        raise ValueError("a private native engine requires an explicit Codex headless executor")
    if params.get("mcp_isolation") is not None:
        from coordinator_core.codex_runner.workflow import _FAMILY_BACKENDS

        if executor != "headless" or backend in _FAMILY_BACKENDS:
            raise ValueError("mcp_isolation requires the headless executor on the codex or claude backend")
    return {
        "notify_to": notify_to, "script_path": script_path, "expected": expected, "run_id": run_id,
        "backend": backend, "executor": executor,
    }


def _chained_child_pending(record: dict) -> bool:
    """True when the record's run chained to a pending child run: a clean exit that handed off is not a stale halt to re-fire. An unreadable check counts as pending (fail closed)."""
    run_id, repo_root = record.get("run_id"), record.get("repo_root")
    if not run_id or not repo_root:
        return False
    try:
        from coordinator_core.ops.dispatch_emit import minted_run

        return bool(minted_run.pending_chained_child(Path(repo_root), run_id))
    except (OSError, ValueError):
        return True


def _fire_authorized(params: dict, repo_root: Optional[Path], principal, *, _plan: Optional[dict] = None) -> dict:
    """The body of `_workflow_fire` after `require_fire_authority`: validate `params` (unless `_plan` carries the
    result), then fire as `principal`. The caller owns the authority decision; the sessionless engine drain passes
    the principal a queued submission recorded."""
    from coordinator_core.ops.workflow_fire.authority import fire_record_caller_session_id

    plan = _plan or _fire_plan(params)
    notify_to, script_path, expected = plan["notify_to"], plan["script_path"], plan["expected"]
    run_id, backend, executor = plan["run_id"], plan["backend"], plan["executor"]
    if executor not in ("headless", "claude"):
        raise ValueError("executor must be headless or claude")
    from coordinator_core.ops.workflow_fire.issued_deadline import (
        DeadlineRefused, current_issued_deadline, issued_run_binding, parse_issued_deadline,
    )

    context_bound = current_issued_deadline()
    durable_bound = issued_run_binding(repo_root, run_id=run_id, script_path=script_path)
    param_bound = parse_issued_deadline(params["issued_deadline"]) if "issued_deadline" in params else None
    if param_bound is not None and durable_bound is None and context_bound is None:
        raise DeadlineRefused("binding-mismatch")
    present_bounds = [b for b in (context_bound, durable_bound, param_bound) if b is not None]
    if any(b != present_bounds[0] for b in present_bounds[1:]):
        raise DeadlineRefused("binding-mismatch")
    issued_bound = present_bounds[0] if present_bounds else None
    if issued_bound is not None and executor != "headless":
        raise DeadlineRefused("invalid-fire-binding")

    def _spawn(refire: bool) -> dict:
        if executor == "headless":
            from coordinator_core.ops.workflow_fire.headless import start, validate_private_engine_config

            private_spec = validate_private_engine_config(params.get("private_engine"), backend=backend or "codex")
            if private_spec is not None and principal.role != "em":
                raise PermissionError("only the EM may select a private native engine build")
            private_args = {'private_engine': private_spec} if private_spec is not None else {}
            if issued_bound is not None:
                private_args['issued_deadline'] = issued_bound
            for landing_key in ('land_mode', 'custodian'):
                if isinstance(params.get(landing_key), str) and params[landing_key]:
                    private_args[landing_key] = params[landing_key]
            from coordinator_core.ops.workflow_fire import run_mcp_isolation

            isolation_spec = run_mcp_isolation.validate(params.get("mcp_isolation"))
            if isolation_spec is not None:
                private_args['mcp_isolation'] = isolation_spec

            return start(
                script_path, cwd=str(repo_root) if repo_root is not None else None,
                notify_to=notify_to, backend=backend or "codex",
                concurrency_cap=params.get("concurrency_cap", fire.DEFAULT_CONCURRENCY_CAP),
                timeout_s=params.get("timeout_s", DEFAULT_TIMEOUT_S),
                args=params.get("args"), run_id=run_id,
                caller_session_id=fire_record_caller_session_id(principal),
                caller_host=params.get("caller_host") if isinstance(params.get("caller_host"), str) else None,
                expected=expected, refire=refire,
                **private_args,
            )
        return fire.fire_workflow(
            script_path,
            cwd=str(repo_root) if repo_root is not None else None,
            claude_bin=params.get("claude_bin", "claude"),
            model=params.get("model", fire.DEFAULT_MODEL),
            max_turns=params.get("max_turns"),
            concurrency_cap=params.get("concurrency_cap", fire.DEFAULT_CONCURRENCY_CAP),
            args=params.get("args") if isinstance(params.get("args"), dict) else None,
            expected=expected,
            notify_to=notify_to.strip() if notify_to else None,
            run_id=run_id,
            refire=refire,
            caller_session_id=fire_record_caller_session_id(principal),
            caller_host=params.get("caller_host") if isinstance(params.get("caller_host"), str) else None,
        )

    ask_run = isinstance(run_id, str) and run_id.startswith("ask-")
    session = getattr(principal, "session_id", None)
    try:
        record = _spawn(params.get("refire") is True)
    except (ValueError, PermissionError) as exc:
        if ask_run:
            _halt_without_launcher(repo_root, run_id, session, f"the fire refused before any launcher started: {exc}")
        raise
    if (issued_bound is None and record.get("already_fired") and params.get("refire") is not True
            and Path(script_path).match("scratch/warp/ask-*.workflow.mjs")
            and record.get("state") == "exited"
            and (record.get("exit_code") not in (0, None)
                 or (record.get("exit_code") == 0 and record.get("outcome") not in INTENDED_STOP_OUTCOMES
                     and fire._not_landed_basis(record) is not None
                     and not _chained_child_pending(record)))):
        record = _spawn(True)
    if record.get("already_fired"):
        record = {**record, "started": False,
                  "not_started": "no new fire started: this script's earlier fire is the one returned "
                                 "(already_fired; its run landed or it is not a re-checkable ask fire); "
                                 "repeat workflow.fire with refire: true to start a new one"
                                 if record.get("state") == "exited" else
                                 "no new fire started: this script's earlier fire is still live (already_fired)"}
    if notify_to is not None and not record.get("notify_to"):
        already_fired = record.get("already_fired")
        record = {**record, "notify_to": notify_to.strip()}
        try:
            record = _store_notification_record(record, repo_root)
        except OSError as exc:
            # The child exists: preserve its handle rather than inviting a second fire.
            record["notify_error"] = f"Notification target not persisted: {exc}"
        if already_fired:
            record = {**record, "already_fired": True}
    if ask_run and _no_live_launcher(record):
        cause = (
            f"the fire returned no live launcher (state {record.get('state')!r}, "
            f"execution_started {record.get('execution_started')!r}, exit_code {record.get('exit_code')!r}"
            + (", already_fired: an earlier fire of this script is the one returned" if record.get("already_fired") else "")
            + f"; fire_id {record.get('fire_id')}). Instead: start a new fire with workflow.fire refire: true through coordinator-invoke; the halt marker records this launch failure and the new fire re-runs its own checks."
        )
        record = {**record, "halted": _halt_without_launcher(repo_root, run_id, session, cause), "halt_cause": cause}
    return record


def _no_live_launcher(record: dict) -> bool:
    """True when `record` is an exited fire that never confirmed it began executing (and did not exit 0)."""
    return (
        record.get("state") == "exited"
        and record.get("execution_started") is not True
        and record.get("exit_code") != 0
    )


def _halt_without_launcher(repo_root: Optional[Path], run_id: str, session: object, cause: str) -> bool:
    """Halt ask run `run_id` at once with `cause` under `FIRE_SEAM_NO_LAUNCHER`; False when the run's stage record has left `minted` (live work is never halted) or the marker could not be written."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    root = Path(repo_root) if repo_root is not None else Path.cwd()
    stage = read_run_stage(root, run_id)
    if stage and stage.get("stage") != "minted":
        return False
    return drain.halt_minted_without_dispatch(root, run_id, session, 0, cause=cause, halted=drain.FIRE_SEAM_NO_LAUNCHER)


def _store_notification_record(record: dict, repo_root: Optional[Path]) -> dict:
    """Persist notification metadata beside the fire record in its selected repo."""
    cwd = record.get("repo_root") or (str(repo_root) if repo_root is not None else None)
    path = fire._record_path(fire._registry_dir(cwd), record["fire_id"])
    from coordinator_core.locked_write import LockTimeout, held_lock

    try:
        with held_lock(path.resolve(), timeout=0, holder_label="workflow.fire notification target"):
            current = fire._read_record(path) or record
            return fire._write_record(path, {**current, "notify_to": current.get("notify_to") or record["notify_to"]})
    except LockTimeout:
        return {**record, "notify_error": "Notification target not persisted: record busy; repeat the same expected-digest fire to register target"}


@register_op("workflow.fire_status")
def _workflow_fire_status(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "workflow.fire_status" handler -- see module docstring for
    the wire contract.

    Raises:
        ValueError -- if both ``fire_id`` and ``run_id`` are missing.
    """
    fire_id = params.get("fire_id")
    run_id = params.get("run_id")
    cwd = str(repo_root) if repo_root is not None else None
    if not fire_id:
        if not run_id:
            raise ValueError("workflow.fire_status requires param: fire_id (or run_id)")
        ownership = _fire_id_for_run(str(run_id), cwd)
        if ownership.fire_id is None:
            return {"run_id": run_id, "found": False, **ownership.as_reply()}
        fire_id = ownership.fire_id

    record = fire.fire_status(fire_id, cwd=cwd)
    if record is None:
        return {"fire_id": fire_id, "found": False}
    return record


def _fire_id_for_run(run_id: str, cwd: Optional[str]) -> FireOwnership:
    """Typed owner of ``run_id``: ``unique`` carries its ``fire_id``; ``ambiguous`` and ``unavailable`` carry none."""
    from coordinator_core.ops.workflow_fire.session_runs import resolve_run_fire

    return resolve_run_fire(cwd, run_id)
