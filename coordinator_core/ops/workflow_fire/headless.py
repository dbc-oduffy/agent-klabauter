"""Harness-independent Workflow driver: durable journal, native agents and completion delivery."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import tempfile
import time
import uuid

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import auto_resume_gate
from coordinator_core.ops.workflow_fire import backend_preflight, fire, intended_stop, peer_delivery
from coordinator_core.ops.workflow_fire.backends import check as check_backend
from coordinator_core.ops.workflow_fire.budget_ledger import BudgetLedger
from coordinator_core.ops.workflow_fire.receipt import FIRE_TOKEN_ENV, publish_host_fire, read_host_fire, stamp_fire_ownership
from coordinator_core.ops.workflow_fire.session_runs import OWNER_REFRESH_FAILED, OWNER_REFRESH_FILE, journal_phase_event
from coordinator_core.ops.workflow_fire.wait import (
    DEFAULT_TIMEOUT_S, LANDED_VERIFY_INDETERMINATE, LANDED_VERIFY_INDETERMINATE_EXIT)


_CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _save(path: Path, value: dict) -> None:
    fire._pair_iso_twin(value)
    temporary = path.with_name(f'{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def _save_record(path: Path, record: dict) -> None:
    from coordinator_core.ops.workflow_fire.fire_owner_index import write_record

    if record.get('request_generation') and record.get('state') == 'exited':
        from coordinator_core.ops.workflow_fire.latest_run_state import retain_landed_revision

        retain_landed_revision(record)

    def publish() -> bytes:
        try:
            existing = json.loads(path.read_bytes())
        except (OSError, ValueError):
            existing = None
        if (isinstance(existing, dict) and existing.get('state') == 'exited'
                and existing.get('terminal_witness') and not record.get('terminal_witness')):
            record.clear()
            record.update(existing)
            return path.read_bytes()
        fire._pair_iso_twin(record)
        text = json.dumps(record, indent=2).replace('\n', os.linesep)
        return fire._publish_receipt_bytes(path, text.encode('utf-8'))

    write_record(path, record, publish)
    if record.get('plan_run_id'):
        from coordinator_core.ops.workflow_fire import plan_fire_run

        plan_fire_run.release(record)


def _driver_checkpoint(path: Path, record: dict) -> Callable[[], None]:
    lock = threading.Lock()

    def save(*, emitted_root: dict | None = None) -> None:
        # invariant: an older serialized snapshot cannot replace a newer receipt.
        with lock:
            if emitted_root is None:
                _save_record(path, record)
                return
            record['emitted_root'] = emitted_root
            try:
                _save_record(path, record)
            except OSError:
                record.pop('emitted_root', None)
                raise
            if record.get('emitted_root') != emitted_root:
                raise ValueError('fire ended before the emitted root checkpoint')

    return save


def _exit_reason(kind: str, detail: str) -> dict:
    """The owner's recorded cause of exit: kind is signal|exception|external-kill."""
    return {'kind': kind, 'detail': detail, 'at': time.time()}


def _write_driver_receipt(record_path: Path, record: dict, pid: int, exit_code: int,
                          exit_reason: dict | None = None) -> None:
    fire_id = record.get('fire_id')
    if (record.get('state') != 'exited' or type(pid) is not int or pid <= 0
            or record.get('pid') != pid or type(exit_code) is not int
            or not isinstance(fire_id, str) or not safe_id(fire_id)):
        return
    receipt = record_path.parent / 'headless' / fire_id / 'process.json'
    if record.get('driver_receipt_path') != str(receipt):
        return
    try:
        body = {'pid': pid, 'exit_code': exit_code}
        if exit_reason is not None:
            body['exit_reason'] = exit_reason
        fire._publish_receipt_bytes(receipt, json.dumps(body).encode('utf-8'))
    except OSError as exc:
        print(f'headless driver receipt for {fire_id}: {exc}', file=sys.stderr)


def _read_receipt_reason(record: dict) -> dict | None:
    """The exit_reason a prior writer left in this record's driver receipt, else None."""
    path = record.get('driver_receipt_path')
    if not isinstance(path, str) or not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    reason = data.get('exit_reason') if isinstance(data, dict) else None
    return reason if isinstance(reason, dict) else None


_PARENT_LOST: dict = {}
_OWNER_EXIT_RECORDED = threading.Event()


def _record_owner_exit(record_path: Path, reason: dict, exit_code: int) -> None:
    """Write the `[headless] owner exit:` line to stderr (worker.log) and the reason into process.json; first caller wins."""
    if _OWNER_EXIT_RECORDED.is_set():
        return
    _OWNER_EXIT_RECORDED.set()
    detail = reason['detail']
    if _PARENT_LOST:
        lost_at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(_PARENT_LOST['at']))
        from coordinator_core.timestamps import with_age
        detail = f"{detail}; parent lost at {with_age(lost_at)}"
        reason = {**reason, 'detail': detail}
    try:
        print(f"[headless] owner exit: {reason['kind']} {detail} (exit_code={exit_code})", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass
    try:
        record = fire._read_record(record_path)
        if not isinstance(record, dict):
            return
        fire_id = record.get('fire_id')
        if not isinstance(fire_id, str) or not safe_id(fire_id):
            return
        receipt = record_path.parent / 'headless' / fire_id / 'process.json'
        if record.get('driver_receipt_path') != str(receipt):
            return
        body = {'pid': os.getpid(), 'exit_code': exit_code, 'exit_reason': reason}
        fire._publish_receipt_bytes(receipt, json.dumps(body).encode('utf-8'))
    except Exception as exc:  # noqa: BLE001 -- dying: the stderr line above is already out
        print(f'[headless] owner exit receipt failed: {type(exc).__name__}: {exc}', file=sys.stderr, flush=True)


def _watch_parent(poll_s: float = 2.0, parent=None) -> bool:
    """Note, once, that the launching parent is gone; the owner outlives a launcher, so this never exits it."""
    import psutil

    try:
        parent = parent or psutil.Process(os.getppid())
        born = parent.create_time()
    except psutil.Error:
        return False
    while True:
        try:
            gone = (not parent.is_running()) or parent.create_time() != born
        except psutil.NoSuchProcess:
            gone = True
        except psutil.Error:
            gone = False
        if gone:
            _PARENT_LOST.update(at=time.time(), pid=parent.pid)
            print(f'[headless] parent pid {parent.pid} lost', file=sys.stderr, flush=True)
            return True
        time.sleep(poll_s)


def _run_owner(record_path: Path) -> int:
    """Run the owner and record why it exits: a signal, an unhandled exception, a lost parent, or a normal return."""
    import signal

    def on_signal(signum, _frame) -> None:
        try:
            name = signal.Signals(signum).name
        except ValueError:
            name = str(signum)
        _record_owner_exit(record_path, _exit_reason('signal', name), 128 + signum)
        raise SystemExit(128 + signum)

    for name in ('SIGTERM', 'SIGHUP', 'SIGBREAK'):
        signum = getattr(signal, name, None)
        if signum is not None:
            try:
                signal.signal(signum, on_signal)
            except (ValueError, OSError):
                pass
    threading.Thread(target=_watch_parent, name='owner-parent-watch', daemon=True).start()
    try:
        code = execute(record_path)['exit_code']
    except SystemExit:
        raise
    except BaseException as exc:
        import traceback

        tail = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-1500:].strip()
        _record_owner_exit(record_path, _exit_reason('exception', f'{type(exc).__name__}: {exc}\n{tail}'), 1)
        raise
    print(f'[headless] owner exit: normal exit_code={code}', file=sys.stderr, flush=True)
    return code


def _spawn_worker(command: list[str], *, cwd, env, stdout, popen=None, windows: bool | None = None) -> subprocess.Popen:
    """Start the worker outside the caller's job; a job that forbids breakaway gets one retry without it."""
    popen = subprocess.Popen if popen is None else popen
    windows = os.name == 'nt' if windows is None else windows
    kwargs: dict = {}
    base = 0
    if windows:
        base = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0x00000200)
        kwargs['creationflags'] = base | _CREATE_BREAKAWAY_FROM_JOB
    else:
        kwargs['start_new_session'] = True

    def spawn() -> subprocess.Popen:
        return popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT, **kwargs)

    try:
        return spawn()
    except OSError:
        if not windows:
            raise
        kwargs['creationflags'] = base
        return spawn()


_ORIGINAL_SPAWN_WORKER = _spawn_worker


def _pid_birth(pid: int) -> float | None:
    import psutil

    try:
        return psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def validate_private_engine_config(value, *, backend: str = 'codex') -> dict | None:
    """Validate an EM-selected native build without starting a service."""
    if value is None:
        return None
    if backend != 'codex' or os.name != 'nt':
        raise ValueError('private native engines require the Windows Codex backend')
    fields = {'door_image', 'door_provenance', 'shared_engine_root'}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError('private_engine requires door_image, door_provenance and shared_engine_root')
    result = {}
    for name in fields:
        path = value[name]
        if not isinstance(path, str) or not path or not Path(path).is_absolute() or '..' in Path(path).parts:
            raise ValueError('private_engine paths must be absolute without parent traversal')
        result[name] = str(Path(path))
    return result


def _private_source_sha() -> str:
    stamp = Path(__file__).resolve().parents[3] / 'coordinator_core' / '_engine_stamp'
    value = stamp.read_text(encoding='utf-8').strip().removeprefix('sha:')
    if re.fullmatch('[0-9a-f]{40}', value) is None:
        raise ValueError('private native execution requires a genuine stamped publication')
    return value


def _fire_content_root(repo_root: 'Path | str | None' = None) -> str:
    """The plugin content root the firing caller pinned (CLAUDE_PLUGIN_ROOT, else COORDINATOR_ROOT, the bare resolver's order), or "" when it
    pinned none. A root that is not an absolute existing directory, or that `judge_plugin_root` distrusts (a stale
    marketplace cache), is never pinned: such a fire keeps the judged projection ladder."""
    from coordinator_core.install.plugin_root_trust import judge_plugin_root
    from coordinator_core.session.caller_env import effective_caller_env

    caller = effective_caller_env()
    for key in ('CLAUDE_PLUGIN_ROOT', 'COORDINATOR_ROOT'):
        value = (caller.get(key) or '').strip()
        if value and Path(value).is_absolute() and Path(value).is_dir() and judge_plugin_root(value, repo_root=repo_root)[0]:
            return value
    return ''


class HeadlessEngineRootUnavailable(RuntimeError):
    """No published stamped engine root exists for a headless worker to run from."""


def _worker_engine_root() -> Path:
    """The published stamped engine root the worker imports from; never the caller checkout."""
    from coordinator_core.install.engine_root_for_install import resolve_engine_root_for_install
    from coordinator_core.warm.engine_root import current_engine_clone, is_engine_root

    from coordinator_core.session.caller_env import effective_caller_env

    # Inside the warm server os.environ is the server's, not the caller's; the pin rides the request.
    pin = effective_caller_env().get('COORDINATOR_DOOR_ENGINE_ROOT', '').strip()
    if pin:
        pinned_root = Path(pin).resolve()
        if not Path(pin).is_absolute() or pinned_root != current_engine_clone().resolve() or not is_engine_root(pinned_root):
            raise HeadlessEngineRootUnavailable(
                'headless Workflow engine pin must match the running stamped door engine'
            )
        return pinned_root
    resolved = resolve_engine_root_for_install()
    if resolved.kind == 'none' or resolved.root is None:
        raise HeadlessEngineRootUnavailable(
            'headless Workflow worker needs a published stamped engine root '
            f'(repos.agent_klabauter): {resolved.remediation}')
    return Path(resolved.root)


def _publish_owned_fire(record: dict, repo: Path, fire_id: str, run_id: str | None, caller_session_id: str | None) -> None:
    """Stamp the reserved fire on its run stage and bind the registered caller's status to the run.

    invariant: only the exact registered caller owns a generation; an absent or unregistered caller binds
    nothing. Each leg fails alone and none reaches the fire."""
    owner = None
    try:
        if caller_session_id:
            from coordinator_core.tui_status.session_status import registered_session_owner

            owner = registered_session_owner(caller_session_id)
            if owner is not None and owner.session_id != caller_session_id:
                owner = None
    except Exception:  # noqa: BLE001 -- status publication never fails a fire
        owner = None
    if owner is not None:
        record['registration_generation'] = owner.generation
    if not run_id:
        return
    handled = False
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import publish_request_fire, stamp_run_fire

        if owner is not None:
            generation, handled = publish_request_fire(repo, run_id, fire_id, owner,
                                                       record.get('reservation_order', record.get('reserved_at')))
            if generation is not None:
                record['request_generation'] = generation
        if not handled:
            stamp_run_fire(repo, run_id, fire_id, owner.generation if owner is not None else None)
    except Exception:  # noqa: BLE001
        pass
    if owner is None:
        return
    try:
        from coordinator_core.tui_status.session_status import SessionStatusStore

        SessionStatusStore().bind_run(owner, repo, run_id, fire_id=fire_id)
    except Exception:  # noqa: BLE001
        pass


def _named_start_run_id(script: Path, repo: object, args: dict | None) -> str | None:
    """The run id of a named start: the run script's own name when ``args.runToken`` is that run's admitted token, else None."""
    token = (args or {}).get('runToken')
    suffix = '.workflow.mjs'
    if not isinstance(token, str) or not script.name.endswith(suffix):
        return None
    candidate = script.name.removesuffix(suffix)
    try:
        from coordinator_core.ops.dispatch_emit import run_token

        return candidate if run_token.admits(Path(str(repo)), candidate, token, str(script)) else None
    except Exception:  # noqa: BLE001 - an unreadable token store proves no binding
        return None


def start(script_path: str, *, cwd: str | None = None, notify_to: str | None = None,
          backend: str = 'codex', concurrency_cap: int | None = fire.DEFAULT_CONCURRENCY_CAP,
          timeout_s: int = DEFAULT_TIMEOUT_S, args: dict | None = None, run_id: str | None = None,
          caller_session_id: str | None = None, expected: str | None = None,
          private_engine: dict | None = None, refire: bool = False,
          issued_deadline: object = None, caller_host: str | None = None,
          mcp_isolation: dict | None = None, land_mode: str | None = None,
          custodian: str | None = None) -> dict:
    import socket
    from dataclasses import asdict
    import math
    from coordinator_core.ops.workflow_fire.issued_deadline import (
        CustodiedWorker, DeadlineRefused, QualifiedFire, bind_issued_deadline,
        current_issued_deadline, issued_run_binding, launch_issued_custodian, parse_issued_deadline,
    )

    check_backend(backend)
    if concurrency_cap is not None and (type(concurrency_cap) is not int or concurrency_cap < 1):
        raise ValueError('concurrency_cap must be a positive integer')
    if type(timeout_s) is not int or not 1 <= timeout_s <= 86400:
        raise ValueError('timeout_s must be an integer within 1..86400')
    if args is not None and not isinstance(args, dict):
        raise ValueError('workflow args must be an object')
    private_spec = validate_private_engine_config(private_engine, backend=backend)
    private_sha = _private_source_sha() if private_spec is not None else None
    from coordinator_core.ops.workflow_fire import run_mcp_isolation

    isolation_spec = run_mcp_isolation.validate(mcp_isolation)
    from coordinator_core.warm import sandboxed_spawn

    script = Path(script_path)
    if not script.is_absolute() and cwd is not None:
        script = Path(cwd) / script
    script = script.absolute()
    supplied_bound = parse_issued_deadline(issued_deadline) if issued_deadline is not None else None
    context_bound = current_issued_deadline()
    durable_bound = issued_run_binding(cwd or str(script.parent), run_id=run_id, script_path=script)
    present_bounds = [b for b in (supplied_bound, context_bound, durable_bound) if b is not None]
    if any(b != present_bounds[0] for b in present_bounds[1:]):
        raise DeadlineRefused('binding-mismatch')
    bound = present_bounds[0] if present_bounds else None
    if bound is not None:
        timeout_s = max(1, min(timeout_s, int(math.ceil(bound.work_remaining_s()))))
    forward_to_host = sandboxed_spawn.caller_is_sandboxed()
    if not forward_to_host:
        try:
            resolved_script = script.resolve(strict=True)
            repo = fire._resolve_target_repo(resolved_script, cwd)
            fire._assert_script_under_repo_root(resolved_script, repo)
            script = resolved_script
        except PermissionError:
            forward_to_host = True
    # The caller must still read the bytes; an unreadable sibling is never delegated.
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    if expected is not None and expected != digest:
        from coordinator_core.ops.dispatch_emit.op import guard_against_fired_drift

        guard_against_fired_drift(script, expected, observed_sha256=digest)
    claimer_host = caller_host or socket.gethostname()
    if forward_to_host:
        # The host rechecks authority and real containment.
        host_cwd = str(Path(cwd).absolute()) if cwd else cwd
        repo = host_cwd or str(script.parent)
        forward = {'script_path': str(script), 'cwd': host_cwd, 'backend': backend, 'executor': 'headless',
                   'expected': digest, 'run_id': run_id, 'args': args, 'caller_session_id': caller_session_id,
                   'caller_host': claimer_host,
                   'notify_to': notify_to, 'concurrency_cap': concurrency_cap, 'timeout_s': timeout_s,
                   'refire': refire or None, 'land_mode': land_mode, 'custodian': custodian}
        if bound is not None:
            forward['issued_deadline'] = asdict(bound)
        if private_engine is not None:
            forward['private_engine'] = private_engine
        if isolation_spec is not None:
            forward['mcp_isolation'] = isolation_spec
        with bind_issued_deadline(bound):
            return sandboxed_spawn.forward_spawn_to_warm(
                'workflow.fire',
                {k: v for k, v in forward.items() if v is not None or k == 'cwd'},
                str(repo),
            )
    if bound is not None:
        bound.remaining_ns()
    worker_root = Path(__file__).resolve().parents[3] if private_spec is not None else _worker_engine_root()
    run_id = run_id or _named_start_run_id(script, repo, args)
    probe = backend_preflight.preflight(backend)
    if probe.get('refused'):
        return {**probe, 'backend_family': backend}
    registry, identifier, record_path, record = fire.reserve_fire(
        script, repo, digest, expected=expected, concurrency_cap=concurrency_cap, notify_to=notify_to,
        refire=refire, run_id=run_id,
    )
    if record.get('already_fired'):
        if bound is not None:
            resolved_run = run_id or record.get('run_id') or script.name.removesuffix('.workflow.mjs')
            expected_qf = QualifiedFire(bound.allocation_id, resolved_run, digest, record['fire_id'])
            if (record.get('issued_deadline') != asdict(bound)
                    or record.get('qualified_fire') != asdict(expected_qf)):
                raise DeadlineRefused('binding-mismatch')
        elif record.get('issued_deadline') is not None:
            raise DeadlineRefused('binding-mismatch')
        return record
    run_id = run_id or record.get('run_id')
    artifacts = registry / 'headless' / identifier
    record.update(engine_root=str(worker_root))
    content_root = _fire_content_root(repo)
    if content_root:
        record.update(content_root=content_root)
    record.update(backend_family=backend, preflight=probe.get('status', 'ok'))
    record.update(backend=backend, executor='headless', timeout_s=timeout_s,
                  args=args or {}, run_id=run_id, caller_session_id=caller_session_id,
                  script_sha256=digest, artifact_dir=str(artifacts), journal_path=str(artifacts / 'journal.jsonl'))
    if isolation_spec is not None:
        record['mcp_isolation'] = isolation_spec
    if run_id is None and bound is None:
        from coordinator_core.ops.workflow_fire import plan_fire_run

        record.update(plan_fire_run.bind(Path(str(repo)), script, caller_session_id))
    record.update({key: value for key, value in (('land_mode', land_mode), ('custodian', custodian)) if value})
    qualified = None
    if bound is not None:
        resolved_run = run_id or (script.name.removesuffix('.workflow.mjs') if script.name.endswith('.workflow.mjs') else None)
        if not resolved_run:
            raise DeadlineRefused('invalid-fire-binding')
        qualified = QualifiedFire(bound.allocation_id, resolved_run, digest, identifier)
        record.update(
            run_id=resolved_run,
            issued_deadline=asdict(bound),
            qualified_fire=asdict(qualified),
            terminal_witness_path=str(artifacts / 'terminal-witness.json'),
        )
    intake_run = record.get('run_id') or run_id
    if intake_run:
        intake_error = fire.write_fire_intake(Path(repo), intake_run, identifier, script,
                                              caller_session_id=caller_session_id, caller_host=claimer_host)
        if intake_error:
            record['intake_error'] = intake_error
    _publish_owned_fire(record, Path(repo), identifier, record.get('run_id'), caller_session_id)
    child = None
    try:
        if backend == 'codex' and caller_session_id:
            from coordinator_core.ops.workflow_fire.headless_em_grant import registered_launch_thread
            from coordinator_core.session.caller_env import effective_caller_env

            native = registered_launch_thread(effective_caller_env(), caller_session_id, str(repo))
            if native:
                record['usage_owner_session_id'] = native
        if private_spec is not None:
            from coordinator_core.ops.workflow_fire.finalizer import snapshot_contract
            record['terminal_contract'] = snapshot_contract(repo, script)
            record.update(private_engine=private_spec, source_sha=private_sha,
                          private_engine_root=str(Path(__file__).resolve().parents[3]),
                          shared_engine_root=private_spec['shared_engine_root'])
        if not shutil.which('node'):
            raise RuntimeError('headless Workflow requires node on PATH')
        fire._write_record(record_path, record)
        artifacts.mkdir(parents=True)
        log = artifacts / 'worker.log'
        token = uuid.uuid4().hex
        stamp_fire_ownership(script, identifier, token)
        env = fire.build_fire_env()
        env[FIRE_TOKEN_ENV] = token
        env['PYTHONPATH'] = str(worker_root) + os.pathsep + env.get('PYTHONPATH', '')
        command = [sys.executable, '-P', '-m', __name__, '--record', str(record_path)]
        from coordinator_core.bash_guards._heavy_command_class import admit_before_spawn_in_process

        admission = admit_before_spawn_in_process('headless-workflow-worker', 0.5)
        if not admission.admitted:
            raise RuntimeError(f'headless Workflow worker not admitted: {admission.reason}')
        if bound is not None and qualified is not None and _spawn_worker is _ORIGINAL_SPAWN_WORKER and os.name == 'posix':
            from functools import partial

            child = launch_issued_custodian(
                qualified=qualified, deadline=bound, command=command, cwd=repo,
                env=env, log_path=log, artifacts=artifacts, record_path=record_path,
                spawn_fn=lambda cmd, *, cwd, env, pass_fds=(): _spawn_worker(
                    cmd, cwd=cwd, env=env, stdout=subprocess.DEVNULL,
                    popen=partial(subprocess.Popen, pass_fds=pass_fds),
                ),
            )
            pid_birth = child.pid_birth
        else:
            if bound is not None:
                bound.remaining_ns()
            with log.open('wb') as output:
                child = _spawn_worker(command, cwd=repo, env=env, stdout=output)
            pid_birth = _pid_birth(child.pid)
        # Before the gate, a crash is execution-unknown. The worker itself marks
        # execution_started=True after observing the released gate, so the parent
        # never overwrites a quickly completed child's terminal record.
        record.update(pid=child.pid, pid_birth=pid_birth, state='running', started_at=time.time(), log_path=str(log), command=command,
                      execution_started=None, driver_receipt_path=str(artifacts / 'process.json'))
        _reserve_admission(record, admission, child.pid)
        auto_resume_gate.bind(record.get('run_id'), child.pid, pid_birth)
        fire._write_record(record_path, record)
        if bound is not None:
            bound.remaining_ns()
        (artifacts / 'start').touch()
        if isinstance(child, CustodiedWorker):
            child.release_gate()
        for _ in range(fire._LIVENESS_POLL_ATTEMPTS):
            exit_code = child.poll()
            if exit_code is not None:
                record = fire._read_record(record_path) or record
                if record.get('state') == 'running':
                    observed_at = time.time()
                    record.update(state='exited', exit_code=exit_code,
                                  ended_at=observed_at, status_checked_at=observed_at,
                                  outcome='failed' if exit_code else 'unknown',
                                  outcome_basis='headless driver exited without a terminal checkpoint',
                                  notify_owner_released=True, _annotation_version=fire._ANNOTATION_VERSION,
                                  startup_log_tail=fire._startup_log_tail(log))
                    _release_admission(record)
                    record = fire._write_record(record_path, record)
                    _write_driver_receipt(record_path, record, child.pid, exit_code,
                                          _read_receipt_reason(record) or _exit_reason('external-kill', str(exit_code)))
                    _refresh_owner_workflow(record)
                break
            time.sleep(fire._LIVENESS_POLL_INTERVAL_S)
        else:
            fire.reap_in_background(child)
        return record
    except Exception as exc:
        driver_exit = None
        if child is not None:
            exit_code = child.poll()
            if exit_code is None:
                child.kill()
                exit_code = child.wait()
            driver_exit = (child.pid, exit_code)
        record['execution_started'] = None if (artifacts / 'start').exists() else False
        _preflight_failed(record_path, record, exc, driver_exit=driver_exit)
        raise


class StagedStop(RuntimeError):
    """A `staged_only` fire reached its land: nothing lands, and the message names the run's writes against the retained baseline."""


class LandRefused(RuntimeError):
    """The land was not sent: the run's token is absent or not admitted."""


def _staged_report(repo: Path, run_id: object) -> str:
    """Each path the run wrote with its blob prefix beside the retained baseline's (`HEAD`) prefix: one `git ls-tree` call."""
    from coordinator_core.git.run import run_git
    from coordinator_core.ops.dispatch_emit import run_write_prints

    prints = run_write_prints.read(Path(repo), run_id) if isinstance(run_id, str) else None
    if not prints:
        return 'no recorded writes'
    paths = sorted(prints)
    baseline: dict[str, str] = {}
    for start in range(0, len(paths), 200):
        listed = run_git(['ls-tree', '-z', 'HEAD', '--', *paths[start:start + 200]], cwd=str(repo))
        for entry in (listed.stdout.split('\0') if listed.ok else ()):
            meta, _, name = entry.partition('\t')
            fields = meta.split()
            if name and len(fields) == 3:
                baseline[name] = fields[2]
    return ', '.join(f"{path} {(prints[path] or 'deleted')[:8]} (baseline {baseline.get(path, 'absent')[:8]})" for path in paths)


def _staged_diff_text(repo: Path, run_id: object, record: dict | None = None) -> str:
    """Row- and field-level changes of the run's writes against the retained baseline (read-only); empty when none parse.
    Each write's scope comes from the run's recorded source root and pin (`write_sources.json`, else the fire record's
    `source_root`/`source_pin`), never from the destination path; with no record it reads `unknown`."""
    from coordinator_core.ops.dispatch_emit import run_write_prints
    from coordinator_core.ops.workflow_fire import staged_baseline_diff

    prints = run_write_prints.read(Path(repo), run_id) if isinstance(run_id, str) else None
    if not prints:
        return ''
    try:
        declared = {'root': record.get('source_root'), 'pin': record.get('source_pin')} if record and record.get('source_root') else None
        sources = staged_baseline_diff.read_sources(Path(repo), str(run_id), sorted(prints), declared)
        text = staged_baseline_diff.render(staged_baseline_diff.diff_writes(Path(repo), prints, sources))
    except Exception as exc:  # noqa: BLE001 -- the blob-prefix line already stands for the owner
        return f'\nrow/field diff unavailable: {type(exc).__name__}: {exc}'
    return f'\nrow/field diff against the retained baseline (never landed or reconciled):\n{text}' if text else ''


#: Host ops whose own process writes run-stage.json; a heartbeat read-modify-write beside one can undo its stage.
_STAGE_WRITER_OPS = frozenset({'dispatch.emit', 'gate.host_run', 'dispatch.ask_stage', 'dispatch.host_land_run',
                               'dispatch.land_run', 'dispatch.terminal_commit'})


def _run_record_dir(record: dict) -> Path | None:
    from coordinator_core.ops.dispatch_emit import ask_contract

    run_id = {**record, **(record.get('emitted_root') or {})}.get('run_id')
    return ask_contract.record_dir(Path(record['repo_root']), run_id) if run_id else None


def _event_step(event: dict) -> str:
    from coordinator_core.ops.dispatch_emit import run_step

    if event.get('type') == 'invoke':
        return run_step.phase_for_op(event.get('op'))
    if event.get('type') == 'agent':
        options = event.get('options') or {}
        return run_step.phase_for_step(options.get('phase'), options.get('label'))
    return run_step.phase_for_step(event.get('phase'), None)


def _writes_run_stage(event: dict) -> bool:
    try:
        if event.get('type') == 'invoke':
            return event.get('op') in _STAGE_WRITER_OPS
        return _event_step(event) == 'committing'
    except Exception:  # noqa: BLE001 -- a malformed event fails in its own worker, not here
        return False


def _stamp_run_step(record: dict, event: dict) -> None:
    """Stamp the step a phase, agent or invoke event starts on the run's stage record; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import ask_contract

        directory = _run_record_dir(record)
        if directory is not None:
            ask_contract.stamp_agent_dispatch_at(directory, _event_step(event))
    except Exception:  # noqa: BLE001 -- a liveness stamp never fails the run
        pass


def _touch_run_step(record: dict) -> None:
    """Heartbeat the run's stage record after a reply; never raises."""
    try:
        from coordinator_core.ops.dispatch_emit import ask_contract

        directory = _run_record_dir(record)
        if directory is not None:
            ask_contract.touch_run_activity(directory)
    except Exception:  # noqa: BLE001 -- a liveness stamp never fails the run
        pass


def _land_route(operation: str, params: dict, record: dict, script: str, repo: Path) -> tuple[str, dict]:
    """The op and params a land reaches the wrapper with: a private-engine fire's wrapper accepts only `dispatch.land_run`,
    so the action is sent there with the run's token (escrowed when the action carries none) or refused naming the run."""
    if not record.get('private_engine'):
        return operation, params
    from coordinator_core.ops.dispatch_emit import run_token

    run_id = params.get('run_id') or record.get('run_id')
    token = params.get('run_token') or (run_token.escrowed(Path(repo), run_id) if isinstance(run_id, str) else None)
    if not (isinstance(run_id, str) and isinstance(token, str) and run_token.claim_admits(Path(repo), run_id, token, script)):
        raise LandRefused(f'run {run_id}: no admitted run token for dispatch.land_run; the land was not sent')
    return 'dispatch.land_run', {**params, 'run_id': run_id, 'run_token': token}


def _land(result, script: str, repo: Path, *, artifacts: Path | None = None, timeout: float = 180, record: dict | None = None) -> object:
    """Relay only the engine-authored terminal action, preserving its parameters.

    With the fire `record`: a `staged_only` fire raises `StagedStop` instead of landing, and a private-engine fire's
    action reaches the wrapper as `dispatch.land_run` carrying its run token."""
    if not isinstance(result, dict):
        return None
    action = result.get('next_action')
    if not isinstance(action, dict):
        return None
    operation = action.get('op')
    if operation not in ('dispatch.terminal_commit', 'dispatch.land_run'):
        return None
    params = action.get('params')
    if not isinstance(params, dict):
        raise ValueError('terminal next_action.params must be an object')
    if artifacts is None:
        raise ValueError('terminal action requires a durable artifact directory')
    params = {**params, 'script_path': script}
    if record:
        if record.get('land_mode') == 'staged_only':
            raise StagedStop(
                f"staged: no live custodian for run {params.get('run_id') or record.get('run_id')}; nothing landed or published; "
                f"writes against the retained baseline for owner disposition: {_staged_report(repo, params.get('run_id') or record.get('run_id'))}"
                f"{_staged_diff_text(repo, params.get('run_id') or record.get('run_id'), record)}")
        operation, params = _land_route(operation, params, record, script, repo)
        _stamp_run_step(record, {'type': 'invoke', 'op': operation})
    return _invoke_source(operation, params, str(repo), artifacts, timeout)


def _notify(record_path: Path, record: dict) -> dict:
    """Use workflow_fire's existing locked, stable-ID notification path."""
    from coordinator_core.ops.workflow_fire import completion
    from coordinator_core.ops.workflow_fire.notify import refresh_record

    refreshed = refresh_record(record_path, record)
    return completion.start_if_due(record_path, refreshed)


def _journal_event(event):
    """Retain a fingerprint of a terminal assignment without journaling its run token."""
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import BLOCK_OPEN

    prompt = event.get('prompt')
    if isinstance(prompt, str) and BLOCK_OPEN in prompt:
        return {**event, 'prompt': '[terminal assignment withheld]',
                'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest()}
    return event


def _observed_stage_actor(facts, record, request_id):
    from coordinator_core.session.native_actor import VerifiedCodexExecActor, validate_actor
    actor = VerifiedCodexExecActor(**{name: facts[name] for name in VerifiedCodexExecActor.__dataclass_fields__})
    if (actor.request_id != request_id or actor.fire_id != record['fire_id']
            or actor.parent_session_id != record['caller_session_id'] or actor.session_id == actor.parent_session_id):
        raise ValueError('native worker differs from issued fire and request')
    return validate_actor(actor, actor.session_id, record['repo_root'])


def _prepare_private_commit(private, event, script, record) -> str | None:
    """Bind the emitter's existing commit-agent stage, never add another commit leg."""
    from coordinator_core.ops.workflow_fire import finalizer
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import prompt_params
    options = event.get('options', {})
    if options.get('phase') != 'commit':
        return None
    if record.get('land_mode') == 'staged_only':
        raise finalizer.FinalizerRefused('staged: no live custodian for this run; the commit stage never lands or publishes')
    if (options.get('label') != 'commit'
            or options.get('agentType') != 'coordinator:git-commit-agent'):
        raise finalizer.FinalizerRefused('private halted/alternate commit stage is not supported')
    params = prompt_params(event['prompt'])
    if params is None:
        raise finalizer.FinalizerRefused('commit agent lacks the emitted terminal params block')
    result = {'next_action': {'op': 'dispatch.land_run', 'params': params}}
    request_id = str(event['id'])
    params_path = finalizer.prepare(private, result, script, request_id)
    if params_path is None:
        return None
    if 'coordinator-invoke' not in private.allowed_cli:
        raise finalizer.FinalizerRefused('private finalizer requires the committed core CLI alias')
    assignment = private.roster['terminal_finalizer']
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    command = '& ' + quote(private.private_bin / 'coordinator-invoke.exe')
    command += ' --repo ' + quote(record['repo_root']) + ' ' + assignment['operation']
    command += ' --params-file ' + quote(params_path)
    prompt = ('You are the terminal finalizer for this completed Workflow. Run exactly the '
              'following existing private coordinator CLI command once. It performs the '
              'engine-authored scoped commit in the host engine. Do not run Git, edit any '
              'file or parameters, invoke installed scripts, or retry the command. Report '
              'its actual result; your response alone is never commit evidence.\n\n' + command)
    return prompt


def _private_commit_receipt(private, request_id, record):
    from coordinator_core.ops.workflow_fire import finalizer
    # The host writes this protected receipt while the verified worker is still live.
    receipt_path = private.artifact_dir / 'terminal-finalizer-receipt.json'
    receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
    worker = private._worker(request_id)
    if (receipt.get('state') != 'completed' or receipt.get('fire_id') != record['fire_id']
            or receipt.get('request_id') != request_id or receipt.get('native_uuid') != worker.get('native_uuid')
            or receipt.get('vendor') != 'codex' or not isinstance(receipt.get('commits'), list)
            or not receipt['commits']):
        raise finalizer.FinalizerRefused('missing or mismatched protected host finalizer receipt')
    record['terminal_finalizer'] = {'receipt_path': str(receipt_path),
        'receipt_sha256': hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
        'native_uuid': receipt['native_uuid'], 'vendor': 'codex', 'request_id': request_id}
    return receipt['result']


def _executor_root() -> Path:
    """The engine tree this worker runs from: the published stamped root `start` put first on PYTHONPATH."""
    return Path(__file__).resolve().parents[3]


def _warm_reply(op: str, params: dict, repo: str, artifacts: Path, timeout: float | None = None) -> dict | None:
    """Ask the warm engine at this worker's published engine root; None means cold.

    The endpoint is keyed on this root's stamp token, so a server at another revision is
    never reached. Every outcome is written to `warm_route.json`: a fall-through is loud.
    `timeout` bounds a compute-only op's warm read; a delivered mutation waits its own
    mutation deadline. A None after delivery re-runs the op cold: a mutating op may repeat.
    `unstamped_root` means the worker ran from an unstamped tree: the cold re-run then answers -32005
    (ipc.UNSTAMPED_ENGINE_ROOT_ERROR) itself, with this reason on disk beside it.
    """
    root = _executor_root()
    note = {'op': op, 'engine_root': str(root)}

    def settle(route: str, reason: str | None = None, reply: dict | None = None):
        note.update(route=route, reason=reason)
        (artifacts / 'warm_route.json').write_text(json.dumps(note), encoding='utf-8')
        if reason is not None:
            print(f'[headless] {op} routed {route}: {reason}', file=sys.stderr, flush=True)
        return reply

    try:
        from coordinator_core.warm import client, skew

        if not client.is_warm_enabled():
            return settle('cold', 'warm_disabled')
        try:
            note['token'] = skew.compute_client_token(root)
        except skew.UnstampedEngineRootError:
            return settle('cold', 'unstamped_root')
        message = {'jsonrpc': '2.0', 'id': 1, 'method': op, 'params': params, '_origin_worktree': repo}
        try:
            (artifacts / 'warm_route.json').write_text(
                json.dumps({**note, 'route': 'in-flight', 'started_at': time.time()}), encoding='utf-8')
        except OSError:
            pass
        reply = client.try_warm_dispatch_no_spawn(message, read_deadline_secs=timeout)
        missed = client.spawn_wanted()
        if reply is None and missed:
            wait = OWNER_REDIAL_WAIT_S if timeout is None else min(OWNER_REDIAL_WAIT_S, timeout)
            from coordinator_core.ops.workflow_fire.issued_deadline import current_issued_deadline

            bound = current_issued_deadline()
            if bound is not None:
                wait = min(wait, bound.remaining_s())
            if wait > 0:
                time.sleep(wait)
                reply = client.try_warm_dispatch_no_spawn(message, read_deadline_secs=timeout)
                missed = client.spawn_wanted()
    except Exception as exc:
        return settle('cold', f'warm_preamble_error: {type(exc).__name__}: {exc}')
    if reply is not None:
        return settle('warm', None, reply)
    return settle('cold', 'no_server' if missed else 'no_warm_reply: skew, contention or closed pipe')


def _invoke_source(op: str, params: dict, repo: str, artifacts: Path, timeout: float, *, observation: dict | None = None):
    """Invoke this executor's source; emit stays in-process to keep live tokens off disk.

    Other operations use the warm engine at its own stamp or a bounded cold process.
    """
    if not isinstance(op, str) or not isinstance(params, dict):
        raise ValueError('engineOp requires an operation name and object params')
    if set(params) == {'paramsFile'}:
        path = Path(params['paramsFile']).resolve(strict=True)
        path.relative_to(Path(repo).resolve())
        params = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(params, dict):
            raise ValueError('engineOp paramsFile must contain an object')
    artifacts.mkdir(parents=True, exist_ok=True)
    if op == 'dispatch.emit':
        import asyncio
        from coordinator_core.ipc import dispatch_message
        from coordinator_core.warm.skew import compute_client_token

        # Emission can return a live token: never serialize that reply to the workspace.
        compute_client_token(_executor_root())
        if params.get('launcher_child') is True:
            params = {**params, 'headless_runner': True}
        reply = asyncio.run(dispatch_message({'jsonrpc': '2.0', 'id': 1, 'method': op,
                                             'params': params, '_origin_worktree': repo}))
        if 'error' in reply:
            raise RuntimeError(json.dumps(reply['error']))
        result = reply['result']
        if isinstance(result, dict) and isinstance(result.get('fire_args'), dict):
            result = {**result, 'fire_args': {k: v for k, v in result['fire_args'].items() if k != 'runToken'}}
        return result
    from coordinator_core.ops.workflow_fire.issued_deadline import DeadlineRefused, current_issued_deadline

    bound = current_issued_deadline()
    mono_deadline = time.monotonic() + timeout
    if bound is not None:
        timeout = min(timeout, bound.remaining_s())
    request, response = artifacts / 'request.json', artifacts / 'response.json'
    request_bytes = json.dumps({'op': op, 'params': params, 'repo_root': repo}).encode("utf-8")
    request.write_bytes(request_bytes)
    if observation is None:
        reply = _warm_reply(op, params, repo, artifacts, timeout)
    else:
        # A landing-path attestation needs a child exit and must not replay a warm mutation.
        reply = None
        route_bytes = json.dumps({
            "op": op, "engine_root": str(_executor_root()), "route": "cold", "reason": "gate_evidence",
        }).encode("utf-8")
        (artifacts / "warm_route.json").write_bytes(route_bytes)
    if reply is not None:
        response.write_text(json.dumps(reply), encoding='utf-8')
    else:
        cold_timeout = mono_deadline - time.monotonic()
        if bound is not None:
            cold_timeout = min(cold_timeout, bound.remaining_s())
        if cold_timeout <= 0:
            raise TimeoutError(f'{op} deadline expired before cold fallback')
        env = dict(os.environ, COORDINATOR_WARM='0')
        env['PYTHONPATH'] = str(_executor_root())
        with (artifacts / 'stdout.log').open('wb') as out, (artifacts / 'stderr.log').open('wb') as err:
            child = subprocess.run([sys.executable, '-P', '-m', 'coordinator_core.ops.workflow_fire.cold_operation', str(request), str(response)],
                cwd=repo, env=env, stdout=out, stderr=err, check=True, timeout=cold_timeout,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        response_bytes = response.read_bytes()
        if observation is not None:
            observation.update(
                process_exit_code=child.returncode,
                artifact_sha256={
                    name: hashlib.sha256(data).hexdigest()
                    for name, data in zip(_GATE_ARTIFACTS, (request_bytes, response_bytes, route_bytes))
                },
            )
        reply = json.loads(response_bytes)
    if 'error' in reply:
        raise RuntimeError(f'engine op {op} failed: ' + json.dumps(reply['error']))
    return reply['result']


def _host_gate_binding(record: dict) -> dict:
    return {**{key: record[key] for key in ("run_id", "fire_id", "script_path", "script_sha256")},
            **({"caller_session_id": record["caller_session_id"]} if "caller_session_id" in record else {}),
            "provider": check_backend(record["backend"]),
            "stage": "gate", "operation": "dispatch.ask_gate"}


def _emitted_host_root(result: dict, record: dict) -> dict:
    """Bind a host-observed emit to this fire's caller, script receipt and live run."""
    from coordinator_core.ops.dispatch_emit import run_token

    repo = Path(record['repo_root']).resolve()
    script = (repo / result['path']).resolve(strict=True)
    script.relative_to(repo)
    run_id = result['run_id']
    if script.name != run_id + '.workflow.mjs' or (record.get('run_id') and record['run_id'] != run_id):
        raise ValueError('emitted root run binding mismatch')
    source = script.read_bytes()
    digest = hashlib.sha256(source).hexdigest()
    receipt = json.loads(script.with_name(script.name + '.emitted.json').read_text(encoding='utf-8'))
    caller = record.get('caller_session_id')
    if not caller or receipt.get('session_id') != caller:
        raise ValueError('emitted root caller binding mismatch')
    if digest != result.get('sha256') or receipt.get('sha256') != digest:
        raise ValueError('emitted root script digest mismatch')
    token = run_token.escrowed(repo, run_id)
    if not token or not run_token.claim_admits(repo, run_id, token, str(script)):
        raise ValueError('emitted root live run binding mismatch')
    return {'run_id': run_id, 'script_path': str(script), 'script_sha256': digest,
            'caller_session_id': caller}


def _direct_start_receipt(repo: Path, path: Path, record: dict) -> dict:
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.minted_run import RUN_DIR_ROOT
    from coordinator_core.hooks.submit_engine_ask import (
        _DIRECT_START_JS, _chain_follow_values, _stage_loop_values,
    )

    run_id = record.get('run_id')
    launcher = Path(record['script_path']).resolve(strict=True)
    if not (isinstance(run_id, str) and safe_id(run_id)
            and re.fullmatch(rf'(?:defer|{re.escape(run_id)}\.start)-[0-9a-f]{{12}}\.workflow\.mjs', launcher.name)
            and launcher.parent == (repo / RUN_DIR_ROOT).resolve()):
        raise ValueError('no unstarted host-emitted root')
    rel = f'{RUN_DIR_ROOT}/{run_id}.workflow.mjs'
    if path != (repo / rel).resolve():
        raise ValueError('emitted root path binding mismatch')
    token = run_token.escrowed(repo, run_id)
    if not token:
        raise ValueError(f'no escrowed run token for {run_id}: a launcher without its run token is refused')
    values = {
        '__REPO_ROOT__': json.dumps(repo.as_posix()),
        '__RUN_ID__': json.dumps(run_id),
        '__RUN_PATH__': json.dumps(rel),
        **_stage_loop_values({'repoRoot': repo.as_posix(), 'runToken': token}),
        **_chain_follow_values(),
    }
    source = re.sub('|'.join(values), lambda match: values[match[0]], _DIRECT_START_JS).encode('utf-8')
    if record['script_sha256'] != hashlib.sha256(source).hexdigest() or launcher.read_bytes() != source:
        raise ValueError('direct-start launcher binding mismatch')
    receipt = json.loads(path.with_name(path.name + '.emitted.json').read_text(encoding='utf-8'))
    return {'path': str(path), 'run_id': run_id, 'sha256': receipt['sha256']}


def _start_host_root(record: dict, emitted_root: dict | None, script_path: str, checkpoint: Callable) -> dict:
    if record.get('emitted_root'):
        raise ValueError('no unstarted host-emitted root')
    repo = Path(record['repo_root']).resolve()
    path = (repo / script_path).resolve(strict=True)
    path.relative_to(repo)
    if emitted_root is None:
        result = _direct_start_receipt(repo, path, record)
    else:
        if str(path) != emitted_root['script_path']:
            raise ValueError('emitted root path binding mismatch')
        result = {'path': str(path), 'run_id': emitted_root['run_id'], 'sha256': emitted_root['script_sha256']}
    root = _emitted_host_root(result, record)
    source = path.read_bytes()
    if hashlib.sha256(source).hexdigest() != root['script_sha256']:
        raise ValueError('emitted root changed before host start')
    reply = {**root, 'source': source.decode('utf-8'), 'args': {'repoRoot': record['repo_root']}}
    checkpoint(emitted_root=root)
    publish_host_fire(repo, root, record['fire_id'])
    from coordinator_core.ops.dispatch_emit import ask_contract

    ask_contract.stamp_run_fire(repo, root['run_id'], record['fire_id'], record.get('registration_generation'))
    pointer = read_host_fire(repo, path) or {}
    if pointer.get('fire_id') != record['fire_id'] or pointer.get('script_sha256') != root['script_sha256']:
        raise OSError('could not publish the accepted host root')
    return reply


_GATE_ARTIFACTS = ("request", "response", "warm_route")




def _is_handover_pending(result: object) -> bool:
    """`dispatch.ask_gate`'s retryable stop-and-copy reply (§ `deferred_emit_script.py`
    `_isHandover`, the same seam): a publish handover in flight, never a verdict."""
    return isinstance(result, dict) and result.get("status") == "handover_pending"


# Trap: handover_pending is taken only across a publish handover; wait it out, bounded
# (§ deferred_emit_script.py's HANDOVER_* constants, the same shape).
_HOST_GATE_HANDOVER_MAX_ATTEMPTS = 3
_HOST_GATE_HANDOVER_WAIT_FALLBACK_S = 5.0
_HOST_GATE_HANDOVER_WAIT_CAP_S = 30.0


def _host_gate(params: dict, record: dict, artifacts: Path, timeout: float,
               digest_sink: list | None = None) -> tuple[dict, str]:
    if params.get("require_live_token") is not True:
        raise ValueError("host gate run binding requires the current live run")
    if not record.get("run_id"):
        from coordinator_core.ops.dispatch_emit import run_token

        bound_run = params.get("run_id")
        if not (isinstance(bound_run, str) and bound_run and record.get("repo_root")
                and run_token.is_live(Path(record["repo_root"]), bound_run)):
            raise ValueError("host gate run binding requires the current live run")
        record["run_id"] = bound_run
    if params.get("run_id") != record["run_id"]:
        raise ValueError("host gate run binding requires the current live run")
    started = time.monotonic()
    binding = _host_gate_binding(record)
    provider = binding["provider"]
    provider_evidence = {}
    if provider == "codex":
        from coordinator_core.codex_runner.resolve import auth_mode, preflight_auth
        from coordinator_core.ops.dispatch_emit import run_token

        if auth_mode() not in {"chatgpt", "chatgptauthtokens", "apikey"}:
            raise ValueError("Codex auth mode is unavailable; check the Codex auth record")
        preflight_auth()
        provider_evidence["codex_auth_preflight"] = "passed"
        live_at_start = run_token.is_live(Path(record["repo_root"]), record["run_id"])
    observation: dict = {}
    for _handover_attempt in range(1, _HOST_GATE_HANDOVER_MAX_ATTEMPTS + 1):
        result = _invoke_source(
            "dispatch.ask_gate", params, record["repo_root"], artifacts,
            max(0.001, timeout - (time.monotonic() - started)), observation=observation,
        )
        if not _is_handover_pending(result):
            break
        if _handover_attempt == _HOST_GATE_HANDOVER_MAX_ATTEMPTS:
            raise ValueError(
                f"host gate stayed handover_pending across {_HOST_GATE_HANDOVER_MAX_ATTEMPTS}"
                " attempts; a publish handover is in flight - retry the fire once it completes"
            )
        wait = result.get("retry_after")
        wait = (wait if isinstance(wait, (int, float)) and 0 < wait <= _HOST_GATE_HANDOVER_WAIT_CAP_S
                else _HOST_GATE_HANDOVER_WAIT_FALLBACK_S)
        remaining = timeout - (time.monotonic() - started)
        if remaining <= wait:
            raise ValueError("host gate budget exhausted waiting out handover_pending; retry the fire")
        time.sleep(min(float(wait), remaining))
    if not isinstance(result, dict) or "arm" not in result or "halt" not in result:
        raise ValueError("host gate returned no typed result")
    if type(observation.get("process_exit_code")) is not int or observation["process_exit_code"] != 0:
        raise ValueError("host gate completed without a successful observed exit")
    if provider == "codex" and result["arm"] is not None and result["halt"] is None and not live_at_start:
        raise ValueError("host gate success requires a live run at admission")
    receipt = {**binding, "arm": result["arm"], **provider_evidence, **observation,
               "result_sha256": hashlib.sha256(
                   json.dumps(result, sort_keys=True).encode("utf-8")
               ).hexdigest()}
    artifacts.mkdir(parents=True, exist_ok=True)
    path = artifacts / "consumed.json"
    _save(path, receipt)
    # Digest the bytes on disk: text-mode writes translate newlines on Windows, so a re-encoded dump differs.
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest_sink is not None:
        digest_sink.append(digest)
    return result, digest


def _staged_worker_binding(result, owner):
    """Bind the staged workflow to the bytes hashed by the gate's emitter."""
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    stage = result.get("stage_reply")
    if not isinstance(stage, dict) or "twin_sha256" not in stage:
        return None
    digest = stage["twin_sha256"]
    manifest = stage.get("manifest_handle") or {}
    manifest_digest = manifest.get("sha256") if isinstance(manifest, dict) else None
    if not all(isinstance(h, str) and len(h) == 64 and all(c in "0123456789abcdef" for c in h)
               for h in (digest, manifest_digest)):
        raise ValueError("invalid staged workflow digest")
    path = staged_twin_rel(owner["run_id"], manifest_digest)
    if stage.get("twin_path") != path:
        raise ValueError("staged workflow path differs from issued run and manifest")
    return {"depth": 1, "script_path": str(Path(owner["repo_root"]) / path), "script_sha256": digest}


def _capture_staged_contract(stage: dict, owner: dict) -> tuple[dict, dict]:
    """Bind a host-issued staged twin and snapshot its terminal contract."""
    from coordinator_core.ops.workflow_fire import finalizer

    staged_binding = _staged_worker_binding({"stage_reply": stage}, owner)
    contract = finalizer.snapshot_contract(owner["repo_root"], Path(staged_binding["script_path"]))
    files = contract["files"]
    manifest = stage["manifest_handle"]
    if (files.get(stage["twin_path"]) != staged_binding["script_sha256"]
            or files.get(manifest["path"]) != manifest["sha256"]):
        raise ValueError("terminal contract differs from host-issued workflow or manifest")
    return staged_binding, contract


def _pending_staged_twin(result, staged_binding, repo_root: Path, run_id: str) -> str | None:
    """The host-issued twin digest a `stage_pending` result hands to, else None (unbound: the fire halts)."""
    from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel

    pending = result.get("stage_pending") if isinstance(result, dict) else None
    handle = pending.get("handle") if isinstance(pending, dict) else None
    if staged_binding is None or not isinstance(handle, dict) or not isinstance(handle.get("sha256"), str):
        return None
    rel = staged_twin_rel(run_id, handle["sha256"])
    if pending.get("twin_path", rel) != rel or staged_binding["script_path"] != str(repo_root / rel):
        return None
    return staged_binding["script_sha256"]


def _is_staged_commit_binding(binding, staged_binding, root_binding=None) -> bool:
    """A commit worker names the gate-issued staged script, or the depth-0 root that issued it."""
    if binding == staged_binding:
        return True
    if not isinstance(binding, dict) or binding.get("depth") != 0:
        return False
    named = {k: v for k, v in binding.items() if k != "depth"}
    return (named == {k: v for k, v in staged_binding.items() if k != "depth"}
            or (root_binding is not None and named == root_binding))


_COMMIT_AGENT = 'coordinator:git-commit-agent'
_HALT_CONTRACT_REFUSALS = frozenset({
    'halt-staged-binding', 'halt-product-binding', 'halt-root-pin', 'halt-scope-pin', 'halt-contract-unavailable',
    'halt-commit-unverified',
})
_HALT_VERIFY_WALK_STEPS = 64
_HALT_VERIFY_WALK_DEADLINE_S = 0.2
_HALT_VERIFY_READ_BOUND_S = 0.05
_HALT_MARKER_BLOB_CAP = 2 * 1024 * 1024


def _landing_params(event, repo, root, mode):
    from coordinator_core.ops.dispatch_emit.land_run_contract import ModeAmbiguous, mode_of
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import prompt_params

    params = prompt_params(event['prompt'])
    try:
        if (params and mode_of(params) == mode and params['run_id'] == root.get('run_id')
                and Path(repo, params['script_path']) == Path(root['script_path'])):
            return params
    except (KeyError, ModeAmbiguous):
        pass
    return None


def _halt_landing_before(repo: Path, params: dict):
    """Capture the landing checkout and matching host receipt before dispatch."""
    from coordinator_core.git.git_state import head_branch, head_sha
    from coordinator_core.ops.dispatch_emit import run_token

    branch = head_branch(repo)
    tip = head_sha(repo, fresh=True)
    receipt = run_token.halt_landing(repo, params['run_id'], params['run_token'], params['script_path'])
    return branch, tip, receipt


def _verified_halt_commit(repo: Path, params: dict, before, reply: dict) -> bool:
    """Verify a fresh halt write or the host receipt used by the landing retry."""
    sha = reply.get('sha')
    if not isinstance(sha, str) or re.fullmatch(r'[0-9a-f]{40}(?:[0-9a-f]{24})?', sha) is None:
        return False

    from coordinator_core.bounded_io import IoIndeterminate
    from coordinator_core.git.call_io_scope import bounded_reads
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import _read_object
    from coordinator_core.git.git_state import head_branch, head_sha, read_commit, read_tree_spine
    from coordinator_core.ops.dispatch_emit import land_run, land_run_halt, run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
    from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE, STATUS_HALTED

    run_id = params['run_id']
    if not land_run_halt.safe_id(run_id):
        return False
    branch, old_tip, old_receipt = before
    tip = head_sha(repo, fresh=True)
    if not branch or head_branch(repo) != branch or not tip or not old_tip:
        return False
    kind = land_run_halt.marker_kind(params['halted_by'])
    reason = land_run_halt._held_reason(params['halted_by'])
    receipt = run_token.halt_landing(repo, run_id, params['run_token'], params['script_path'])
    receipt_matches = bool(receipt and receipt.get('sha') == sha and receipt.get('halted') == kind)
    # Three receipt states: a retry must replay the receipt captured before
    # dispatch, a fresh write must match the receipt the halt writer recorded,
    # and an unchanged receipt means nothing landed and is refused.
    retry = reply.get(land_run_halt.ALREADY_LANDED_KEY) is True
    if retry:
        if not receipt_matches or receipt != old_receipt:
            return False
    elif receipt != old_receipt:
        if not receipt_matches:
            return False
    elif reply.get('refused') != land_run.HALT_WRITE_REFUSED:
        return False

    directory = f'{RECORD_DIR_ROOT}/{run_id}'
    path = f'{directory}/{HALTED_FILE}'

    # The halt writer advances the checkout's first-parent history. Bound the
    # walk, including the distance from a concurrently advanced tip.
    deadline = time.monotonic() + _HALT_VERIFY_WALK_DEADLINE_S
    cursor = tip
    commit = None
    try:
        with bounded_reads(_HALT_VERIFY_READ_BOUND_S):
            for _ in range(_HALT_VERIFY_WALK_STEPS):
                if not retry and cursor == old_tip:
                    break
                if not cursor or time.monotonic() >= deadline:
                    return False
                current = read_commit(repo, cursor)
                if current is None:
                    return False
                if cursor == sha:
                    commit = current
                    if retry:
                        break
                cursor = current.parents[0] if current.parents else None
            else:
                return False
            if commit is None or len(commit.parents) != 1:
                return False
            spine = read_tree_spine(repo, [path], root_tree_sha=commit.tree)
            entry = (spine or {}).get(directory, {}).get(HALTED_FILE)
            if entry is None or entry[0] not in (0o100644, 0o100755):
                return False
            obj = _read_object(resolve_git_common_dir(repo), entry[1])
            if obj is None or obj[0] != 'blob' or len(obj[1]) > _HALT_MARKER_BLOB_CAP:
                return False
            marker = json.loads(obj[1])
            if (not isinstance(marker, dict) or marker.get('status') != STATUS_HALTED or marker.get('halted') != kind
                    or (reason is not None and marker.get('reason') != reason)):
                return False
            parent = read_commit(repo, commit.parents[0])
            if parent is None:
                return False
            prior = read_tree_spine(repo, [path], root_tree_sha=parent.tree)
            return (prior is not None and prior.get(directory, {}).get(HALTED_FILE) != entry
                    and time.monotonic() < deadline)
    except (IoIndeterminate, OSError, ValueError):
        return False


def _verify_staged_or_retired_commit(event, repo, staged_contract, root, refused_product) -> None:
    """Verify the staged commit contract, or its durable root scope once a prior product attempt retired the twin."""
    from coordinator_core.ops.workflow_fire import finalizer

    allow_retired = bool(refused_product is not None and event.get('binding') == refused_product[0])
    try:
        finalizer.verify_contract(repo, staged_contract, allow_retired=allow_retired)
    except finalizer.StagedLeafMissing:
        finalizer.verify_durable_scope(Path(repo), staged_contract, root)


_REPLAN_LABELS = frozenset({'ledger-replan', 'ledger-late', 'writes-replan'})


def verify_halt_contract(event, repo, root, staged_binding, staged_contract, refused_product, parent_binding,
                         own_added_rows=()) -> tuple[str | None, dict | None]:
    """Return (stable refusal code or None, detail) for a staged halt, using only protected bindings and bounded reads.

    A scope-pin mismatch is a drift flag, never a refusal: the checks that follow
    still run, and a halt that passes them returns (None, drift) with drift =
    {'check': 'verify_contract'|'verify_durable_scope', 'cause': '<ExcType>: <message>'}.
    A mismatch that is exactly the run's own recorded replan additions (`own_added_rows` plus the
    run record dir's widen_row/add_writes paths) is no drift; anything beyond them still flags.
    detail is None on every refusal and on a clean pass.
    """
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.workflow_fire import finalizer

    drift: dict | None = None

    def own_replan_only() -> bool:
        try:
            if not root or not root.get('run_id'):
                return False
            own = finalizer.own_replan_additions(repo, root.get('run_id'), own_added_rows)
            return finalizer.verify_own_replan_scope(Path(repo), staged_contract, root, own)
        except (finalizer.FinalizerRefused, OSError, ValueError, KeyError, TypeError):
            return False

    def note_drift(check: str, exc: BaseException) -> None:
        nonlocal drift
        if drift is None:
            drift = {'check': check, 'cause': f'{type(exc).__name__}: {exc}'[:300]}

    repo = Path(repo)
    binding = event.get('binding')
    if not _is_staged_commit_binding(binding, staged_binding, parent_binding):
        return 'halt-staged-binding', None
    retired = False
    try:
        finalizer.verify_contract(repo, staged_contract, allow_retired=True)
    except finalizer.StagedLeafMissing:
        retired = True
    except (finalizer.FinalizerRefused, OSError, ValueError, KeyError, TypeError) as exc:
        if not own_replan_only():
            note_drift('verify_contract', exc)

    if retired and not _is_staged_commit_binding(binding, staged_binding):
        return 'halt-staged-binding', None
    if not retired and not root:
        return None, drift
    if not root or not root.get('script_path') or not root.get('script_sha256') or not root.get('run_id'):
        return 'halt-root-pin', None
    if retired:
        params = _landing_params(event, repo, root, 'halted')
        if params is None or refused_product is None:
            return 'halt-product-binding', None
        product_binding, product_digest, started, ended = refused_product
        token = params['run_token']
        if (binding != product_binding or run_token._digest(token) != product_digest
                or not run_token._well_formed(root['run_id'], token, root['script_path'])):
            return 'halt-product-binding', None
        for kind in ({}, {'claimed': True}):
            try:
                with run_token._patient():
                    claim = run_token._read_rec(repo, root['run_id'], **kind)
            except run_token.TokenUnreadable:
                claim = None
            if run_token._matches(claim, root['run_id'], token, root['script_path'], repo):
                claimed_at = claim.get('claimed_at')
                if type(claimed_at) in (int, float) and started <= claimed_at <= ended:
                    break
        else:
            return 'halt-product-binding', None
    try:
        finalizer.verify_durable_scope(repo, staged_contract, root)
    except finalizer.RootPinRefused:
        return 'halt-root-pin', None
    except (finalizer.FinalizerRefused, OSError, ValueError, KeyError, TypeError) as exc:
        if not own_replan_only():
            note_drift('verify_durable_scope', exc)
    return None, drift


def _read_host_gate_receipt(path: Path, record: dict, digest: str | None) -> dict:
    if digest is None or not path.is_file():
        raise ValueError("host gate receipt missing")
    raw = path.read_bytes()
    receipt = json.loads(raw.decode("utf-8"))
    if (not isinstance(receipt, dict)
            or any(receipt.get(key) != value for key, value in _host_gate_binding(record).items())):
        raise ValueError("host gate receipt binding mismatch")
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("host gate receipt content mismatch")
    if type(receipt.get("process_exit_code")) is not int or receipt["process_exit_code"] != 0:
        raise ValueError("host gate receipt lacks a successful observed exit")
    artifacts = {"consumed": receipt}
    for name in _GATE_ARTIFACTS:
        data = path.with_name(f"{name}.json").read_bytes()
        if hashlib.sha256(data).hexdigest() != receipt["artifact_sha256"][name]:
            raise ValueError(f"host gate {name} artifact content mismatch")
        artifacts[name] = json.loads(data)
    result = artifacts["response"].get("result")
    if hashlib.sha256(json.dumps(result, sort_keys=True).encode("utf-8")).hexdigest() != receipt["result_sha256"]:
        raise ValueError("host gate response does not match the consumed result")
    return {**receipt, "artifacts": artifacts}


def _run_pinned_test_leg(
    repo: Path, output: Path, artifacts: Path, targets: list[str],
    base: str, timeout: float, baseline_output: Path | None = None,
    *, measured_sha: str | None = None, run_id: str | None = None,
) -> tuple[int, dict]:
    artifacts.mkdir(parents=True, exist_ok=True)
    temporary_output = artifacts / "test-leg-result.json"
    temporary_export = artifacts / "test-leg-baseline.json"
    engine = str(_executor_root())
    bootstrap = ("import runpy,sys;sys.path.insert(0,sys.argv.pop(1));"
                 "runpy.run_module('coordinator_core.ops.test_leg_run',run_name='__main__',alter_sys=True)")
    argv = [sys.executable, "-c", bootstrap, engine]
    if base:
        argv += ["--base-sha", base]
    if measured_sha:
        argv += ["--run-id", run_id, "--measured"]
    if baseline_output is not None:
        if not measured_sha:
            argv += ["--head-sha", "HEAD"]
        argv += ["--base-export-out", str(temporary_export)]
    argv += ["--out", str(temporary_output), "--", *targets]
    _save(artifacts / "test-leg-start.json", {"argv": argv, "cwd": str(repo), "engine_root": engine})
    with (artifacts / "test-leg.stdout").open("wb") as out, (artifacts / "test-leg.stderr").open("wb") as err:
        proc = subprocess.run(argv, cwd=repo, env=dict(os.environ, PYTHONPATH=engine),
                              stdout=out, stderr=err, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if not temporary_output.is_file():
        raise ValueError(f"test leg exited {proc.returncode} without a receipt")
    measured = json.loads(temporary_output.read_text(encoding="utf-8"))
    output.parent.mkdir(parents=True, exist_ok=True)
    _save(output, measured)
    if baseline_output is not None and temporary_export.is_file():
        pending = baseline_output.with_name(f"{baseline_output.name}.{uuid.uuid4().hex}.tmp")
        shutil.copyfile(temporary_export, pending)
        os.replace(pending, baseline_output)
    return proc.returncode, measured


class RunBaseMismatch(ValueError):
    """Typed refusal: the reverify base is none of the run's pinned bases."""

    kind = "run_base_mismatch"

    def __init__(self, base: str, pinned: list[str]):
        self.base, self.pinned = base, pinned
        super().__init__(f"{self.kind}: host Verify tests base {base!r} is not the run's pinned base {pinned!r}")


def _check_run_base(root: Path, run_dir: Path, run_id: str, manifest: dict, base: str) -> None:
    """Refuse only a base that is none of the run's own pinned bases.

    Invariant: manifest `head_sha` is HEAD at the (re)stage write, so a resumed run, or a sibling's halt
    commit landing before the restage, moves it off the run's base. The pinned bases are the write-once
    `run-base` file and the halted record's `run_base_sha`; a sibling commit must never refuse the leg.
    With neither recorded, a full sha that is an ancestor of the manifest `head_sha` is accepted."""
    from coordinator_core.git_ancestry import is_ancestor
    from coordinator_core.ops.dispatch_emit import ask_contract, ask_fanout_contract, halted_run

    pinned = ask_fanout_contract.pinned_run_base(root, run_id, manifest)
    if not pinned or base == pinned:
        return
    accepted = [pinned]
    try:
        halted = halted_run.halted_run_base(ask_contract.record_dir(root, run_id))
    except ValueError:
        halted = None
    if not halted and not ask_fanout_contract.recorded_run_base(root, run_id):
        if re.fullmatch(r"[0-9a-f]{40}", str(base)) and is_ancestor(base, pinned, cwd=str(root)) == (True, True):
            return
    if halted and halted not in accepted:
        accepted.append(halted)
    if base not in accepted:
        raise RunBaseMismatch(base, accepted)


def _record_measured_rev(manifest: dict, root: Path, run_id: str, artifacts: Path, timeout: float) -> tuple[str | None, str | None]:
    """Return the run's measured candidate SHA and any diagnostic from measuring it."""
    declared = manifest.get("review_declared_paths")
    if not isinstance(declared, list) or not declared:
        return None, None
    try:
        reply = _invoke_source("dispatch.measured_rev", {"run_id": run_id, "paths": [str(p) for p in declared]},
                               str(root), artifacts / "measured-rev", max(.1, timeout))
    except Exception as exc:  # noqa: BLE001 -- a failed measurement is recorded on the result, never raised past the leg
        return None, f"{type(exc).__name__}: {exc}"
    if isinstance(reply, dict) and reply.get("error"):
        return None, str(reply["error"])
    sha = reply.get("sha") if isinstance(reply, dict) else None
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return None, "measurement returned no candidate SHA"
    return sha, None


_EVICTED_SKIP = "evicted by this run's halt (parked out of the tree); not run"
_RECORD_NAMING_KEYS = ("failing", "failing_detail", "measured_rev", "head_rev", "rev_gap_reason")


def _name_failures_and_rev_gap(result: dict, measured: dict, root: Path, measured_sha: str | None) -> None:
    """Add the failing node ids with first error lines, and the measured rev, head rev and why they differ.

    Contract: a `fail`/`error` record always carries `failing` and a non-empty `failing_detail`; when the leg
    recovered no node id, `failing_detail` says so instead of leaving counts alone."""
    failed = result.get("status") in ("fail", "error") or bool(result.get("tests_failed"))
    if failed:
        ids = [i for i in measured.get("failing", []) if isinstance(i, str)]
        detail = [d for d in measured.get("failing_detail", []) if isinstance(d, dict)]
        if not detail:
            detail = [{"node_id": "pytest", "message": (
                f"no failing node id was recovered; {result.get('tests_failed', 0)} of {result.get('tests_run', 0)} "
                f"tests failed ({result.get('summary') or 'no summary recorded'})")}]
        result["failing"], result["failing_detail"] = ids, detail
    from coordinator_core.git import git_state

    head = git_state.head_sha(root)
    own_tree = measured.get("own_tree")
    mirror = own_tree.get("at") if isinstance(own_tree, dict) else None
    rev = measured_sha or mirror or measured.get("head_sha")
    result["measured_rev"], result["head_rev"] = rev, head
    if rev and rev == head:
        reason = "none: the measured rev equals HEAD"
    elif measured_sha:
        reason = ("the leg measures the run's pinned candidate revision (dispatch.measured_rev over the manifest's "
                  "declared paths), which is not HEAD")
    elif mirror:
        reason = f"the leg ran in the own-tree mirror at {mirror[:12]}; HEAD is {(head or 'unreadable')[:12]}"
    elif rev:
        reason = f"the leg was stamped at {rev[:12]} when it started; HEAD has since moved to {(head or 'unreadable')[:12]}"
    else:
        reason = "the leg recorded no measured rev, so no gap to HEAD can be stated"
    result["rev_gap_reason"] = reason


def _leg_is_green(exit_code: int, measured: dict) -> bool:
    """A leg that ran tests, exited 0 and recorded no failing test."""
    return (not exit_code and bool(measured.get("tests_run")) and not measured.get("tests_failed")
            and measured.get("status") in ("pass", "pass-with-skips"))


def _reread_measured_rev(root: Path, manifest: dict, measured_sha: str, leg_at: str | None) -> dict:
    """Re-read the revision a green leg measured against the pinned one: `reconciled` when every declared
    path holds the same blob at both, else a named `unreconciled` flag; never an error."""
    paths = sorted({p for key in ("review_declared_paths", "review_code_paths") for p in (manifest.get(key) or [])
                    if isinstance(p, str)})
    check = {"leg_at": leg_at, "pinned": measured_sha, "paths_compared": len(paths)}
    if not leg_at or not paths:
        return {**check, "state": "unreconciled",
                "reason": "the leg recorded no measured revision" if not leg_at else "the run declares no paths to compare"}

    def blob(rev: str, path: str) -> str | None:
        proc = subprocess.run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet", f"{rev}:{path}"],
                              capture_output=True, text=True, timeout=60,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return proc.stdout.strip() or None if proc.returncode == 0 else None

    differing = [p for p in paths if blob(leg_at, p) != blob(measured_sha, p)]
    if differing:
        return {**check, "state": "unreconciled", "differing_paths": differing,
                "reason": "the leg measured a revision whose declared paths differ from the pinned revision"}
    return {**check, "state": "reconciled"}


def _still_parked(root: Path, rel: str, row: dict) -> bool:
    """Whether an evicted path is still out of the tree: absent, or back at the base bytes the eviction left."""
    try:
        data = (root / rel).read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return True
    base = row.get("base", row.get("head"))
    return bool(base) and hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() == base


def _run_ue_legs(root: Path, run_dir: Path, ue_targets: list[str], timeout: float, params: dict, run_id: str) -> list[dict]:
    """Run each ``ue:<uproject>::<filter>`` target through the host headless leg, in order, in this process."""
    from coordinator_core.group_em import read_pass
    from coordinator_core.ue_automation import headless_contract, headless_leg

    session_id = params.get("session_id") or read_pass.caller_session_id() or run_id
    deadline = time.monotonic() + max(1.0, timeout)
    legs = []
    for index, target in enumerate(ue_targets):
        parsed = headless_contract.parse_ue_target(target)
        legs.append(headless_leg.run_headless_leg(
            run_dir, parsed.uproject, parsed.filter, max(1.0, deadline - time.monotonic()),
            session_id=session_id, run=run_id, cwd=root,
            out_name=headless_leg.LEG_OUT_NAME if index == 0 else f"test-leg-ue-{index}.json"))
    return legs


def _merge_ue_legs(record: dict, legs: list[dict]) -> None:
    """Fold headless leg records into a test-leg record: counts add, ``failing`` extends, an infra failure
    is ``error`` with a typed ``test_infra_failure`` and never a product red, a red leg is ``fail``."""
    if not legs:
        return
    record["tests_run"] = int(record.get("tests_run") or 0) + sum(leg["tests_run"] for leg in legs)
    record["tests_failed"] = int(record.get("tests_failed") or 0) + sum(leg["tests_failed"] for leg in legs)
    failing = [name for leg in legs for name in leg["failing"]]
    if failing:
        record["failing"] = [*(record.get("failing") or []), *failing]
    rhis = {leg["rhi"] for leg in legs}
    record["rhi"] = rhis.pop() if len(rhis) == 1 else "mixed"
    record["ue_legs"] = [{k: leg.get(k) for k in ("uproject", "filter", "status", "tests_run", "tests_failed",
                                                  "rhi", "log_path", "exit_code", "fixable", "summary")}
                         for leg in legs]
    infra = [leg for leg in legs if leg["status"] == "test_infra_failure"]
    if infra:
        record["test_infra_failure"] = {
            "kind": "test_infra_failure", "fixable": all(leg.get("fixable", False) for leg in infra),
            "summary": "; ".join(str(leg.get("summary") or "test_infra_failure") for leg in infra)}
        record["status"] = "error"
        record["summary"] = record["test_infra_failure"]["summary"]
    elif any(leg["status"] == "fail" for leg in legs) and record.get("status") != "error":
        record["status"] = "fail"


def _verify_test_leg(params: dict, repo: str, artifacts: Path, timeout: float, *, run_id: str) -> dict:
    root = Path(repo).resolve()
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        raise ValueError("host Verify tests requires a valid active run ID")
    from coordinator_core.session.record_homes import home_dir
    run_dir = Path(home_dir(str(root), "warp")) / run_id
    output = run_dir / "test-leg.json"
    if (root / params["out_path"]).resolve() != output or output.resolve() != output:
        raise ValueError("host Verify tests output does not belong to the active run")
    targets = params["targets"]
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(targets, list) or targets != manifest.get("test_targets"):
        raise ValueError("host Verify tests targets differ from the active run manifest")
    started_at = time.monotonic()
    ue_targets = [t for t in targets if isinstance(t, str) and t.startswith("ue:")]
    targets = [t for t in targets if t not in ue_targets]
    for target in targets:
        if not isinstance(target, str) or not target or target.startswith(("-", "@")) or any(c in target for c in "\r\n"):
            raise ValueError("host Verify tests requires repository-relative pytest selectors")
        path = target.split("::", 1)[0]
        if Path(path).is_absolute() or not (root / path).resolve().is_relative_to(root):
            raise ValueError(f"host Verify tests target is outside the repository: {path!r}")
    from coordinator_core.ue_automation import headless_contract

    for target in ue_targets:
        uproject = headless_contract.parse_ue_target(target).uproject
        if Path(uproject).is_absolute() or not (root / uproject).resolve().is_relative_to(root):
            raise ValueError(f"host Verify tests ue target is outside the repository: {uproject!r}")
    base = params.get("base", "")
    if ue_targets and not targets:
        _check_run_base(root, run_dir, run_id, manifest, base)
        from coordinator_core.ops.dispatch_emit import test_leg_freshness

        at, head = test_leg_freshness.started_stamp(root, None)
        measured = test_leg_freshness.stamp({"status": "pass", "tests_run": 0, "tests_failed": 0}, measured_at=at, head_sha=head)
        legs = _run_ue_legs(root, run_dir, ue_targets, timeout - (time.monotonic() - started_at), params, run_id)
        _merge_ue_legs(measured, legs)
        _save(output, measured)
        result = {**measured, "sidecar_path": output.relative_to(root).as_posix()}
        code_paths = [p for p in (manifest.get("review_code_paths") or []) if isinstance(p, str)]
        from coordinator_core.ops.dispatch_emit.xs_review_waiver import xs_diff_changed_lines

        result["xs_diff_lines"] = xs_diff_changed_lines(root, code_paths) if code_paths else None
        return result
    _check_run_base(root, run_dir, run_id, manifest, base)
    measured_sha, measured_rev_error = _record_measured_rev(manifest, root, run_id, artifacts, timeout)
    # Invariant: an evicted path is parked out of the tree, so naming it makes pytest exit 4 with no tests.
    from coordinator_core.ops.dispatch_emit import halt_tree_evict

    evicted = {p for p, row in halt_tree_evict._load(run_dir).items() if _still_parked(root, p, row)}
    dropped = [t for t in targets if t.split("::", 1)[0] in evicted]
    targets = [t for t in targets if t not in dropped]
    if dropped and not targets:
        measured = {"status": "pass-with-skips", "tests_run": 0, "tests_failed": 0,
                    "summary": "every target was evicted by this run's halt; nothing to run",
                    "skipped": [{"test": t, "reason": _EVICTED_SKIP} for t in dropped]}
        from coordinator_core.ops.dispatch_emit import test_leg_freshness

        at, head = test_leg_freshness.started_stamp(root, None)
        measured = test_leg_freshness.stamp(measured, measured_at=at, head_sha=head)
        if ue_targets:
            _merge_ue_legs(measured, _run_ue_legs(
                root, run_dir, ue_targets, timeout - (time.monotonic() - started_at), params, run_id))
        _save(output, measured)
        return {**measured, "evicted_targets": dropped, "sidecar_path": output.relative_to(root).as_posix(),
                **({"measured_rev_error": measured_rev_error} if measured_rev_error else {})}
    if measured_rev_error:
        measured = {"status": "error", "tests_run": 0, "tests_failed": 0,
                    "measured_rev_error": measured_rev_error, "summary": measured_rev_error}
        _save(output, measured)
        return {**measured, "sidecar_path": output.relative_to(root).as_posix()}
    pin = {"measured_sha": measured_sha, "run_id": run_id} if measured_sha else {}
    exit_code, measured = _run_pinned_test_leg(root, output, artifacts, targets, base, timeout, **pin)
    leg_at = (measured.get("own_tree") or {}).get("at")
    if measured_sha and leg_at != measured_sha:
        if _leg_is_green(exit_code, measured):
            measured["measured_rev_check"] = _reread_measured_rev(root, manifest, measured_sha, leg_at)
        else:
            measured.update(status="error", summary="test runner did not verify the measured revision")
        _save(output, measured)
    elif not exit_code and measured.get("tests_run") and measured.get("status") == "fail":
        pre = set(measured.get("pre_existing") or ())
        if measured.get("failing") and all(f in pre for f in measured["failing"]):
            measured.update(status="pass", status_after="pass", tests_failed=0, failing=[], failing_detail=[])
            _save(output, measured)
    fields = ("status", "tests_run", "tests_failed", "baseline", "baseline_method", "build_clean",
              "skipped", "summary", "importer_overrun", "tripwires_not_run", "zero_run_cause",
              "measured_at", "head_sha", "measured_rev_check")
    result = {key: measured[key] for key in fields if key in measured}
    result["sidecar_path"] = output.relative_to(root).as_posix()
    _name_failures_and_rev_gap(result, measured, root, measured_sha)
    from coordinator_core.ops.dispatch_emit.test_red_reask import reask_payload

    reask = reask_payload(measured)
    if reask:
        result["reask"] = reask
    persisted = {**measured, **{k: result[k] for k in _RECORD_NAMING_KEYS if k in result}}
    if persisted != measured:
        _save(output, persisted)
    # Invariant: a declared target that did not run is a skip, never a silent pass: 19 green tests must not
    # read as covering a regression test that was parked or absent.
    unrun = [*dropped, *(t for t in measured.get("missing_targets", []) if t not in dropped)]
    if unrun:
        result["skipped"] = [
            *result.get("skipped", []),
            *({"test": t, "reason": _EVICTED_SKIP if t in dropped else "target missing from the tree; not run"}
              for t in unrun),
        ]
        if dropped:
            result["evicted_targets"] = dropped
        if result["status"] == "pass":
            result["status"] = "pass-with-skips"
    owned_paths = {p for key in ("review_declared_paths", "review_code_paths") for p in (manifest.get(key) or [])
                   if isinstance(p, str)}
    infra = _test_infra_failure(root, artifacts, targets, measured, owned_paths=owned_paths)
    if infra:
        result["test_infra_failure"] = infra
        result["status"] = "error"
        result["summary"] = infra["summary"]
    if exit_code:
        result["status"] = "error"
    if ue_targets:
        legs = _run_ue_legs(root, run_dir, ue_targets, timeout - (time.monotonic() - started_at), params, run_id)
        _merge_ue_legs(result, legs)
        saved = json.loads(output.read_text(encoding="utf-8"))
        _merge_ue_legs(saved, legs)
        _save(output, saved)
    from coordinator_core.ops.dispatch_emit.xs_review_waiver import xs_diff_changed_lines

    code_paths = [p for p in (manifest.get("review_code_paths") or []) if isinstance(p, str)]
    result["xs_diff_lines"] = xs_diff_changed_lines(root, code_paths) if code_paths else None
    return result


def _host_overlay(params: dict, repo: str, timeout: float, *, run_id: str | None) -> dict:
    """Run deterministic clean-overlay verification directly on the unrestricted host."""
    if not isinstance(params, dict):
        raise ValueError('verify.host_overlay requires object params')
    req_run_id = params.get('run_id')
    if not isinstance(req_run_id, str) or not req_run_id or req_run_id != run_id:
        raise ValueError('verify.host_overlay run_id differs from the active workflow run')
    record_root = Path(repo).resolve()
    target_root = Path(params.get('repo_root') or repo).resolve()
    if not target_root.is_relative_to(record_root):
        raise ValueError('verify.host_overlay repo_root must be within record repo_root')
    from coordinator_core.ops.dispatch_emit.engine_command import OVERLAY_VERIFY_MODULE
    from coordinator_core.win_portability import no_console_creationflags

    # trap: python -m prepends cwd ahead of PYTHONPATH unless -P is passed, shadowing _executor_root() in older agent-klabauter trees.
    engine = str(_executor_root())
    proc = subprocess.run(
        [sys.executable, '-P', '-m', OVERLAY_VERIFY_MODULE, '--run-id', req_run_id, '--repo-root', str(target_root)],
        cwd=str(target_root),
        env=dict(os.environ, PYTHONPATH=engine),
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=timeout,
        **no_console_creationflags(),
    )
    combined = '\n'.join(part for part in (proc.stdout, proc.stderr) if part)
    lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
    return {'exit_code': proc.returncode, 'detail': lines[-1] if lines else None}


_PYTEST_USAGE, _PYTEST_NO_TESTS = 4, 5


_FIXABLE_ZERO_RUN_CAUSES = frozenset({"own_delta_missing", "run_owned_collection_failure", "collection-failure"})


def _test_infra_failure(root: Path, artifacts: Path, targets: list[str], measured: dict,
                        owned_paths: "set[str] | frozenset[str]" = frozenset()) -> dict | None:
    """A typed `test_infra_failure` when pytest exited 4 (usage error, e.g. a named target is missing) or
    5 (nothing collected) on the explicitly named `targets`; None otherwise. Invariant: an explicit target
    that ran nothing is never a pass or a vacuous verdict; the failure names the argv and the bad targets.
    `fixable` is true when a fix leg can change the outcome: a bad target is a file the run owns, the leg's
    `zero_run_cause` is own_delta_missing or a collection failure, or every bad target is on disk yet collected
    nothing. It is false for a missing target the run did not write (the targeted set is stale, not the code)."""
    phases = measured.get("pytest_phases") or []
    codes = [p.get("exit_code") for p in phases if isinstance(p, dict)] or [measured.get("pytest_exit_code")]
    bad_code = next((c for c in codes if c in (_PYTEST_USAGE, _PYTEST_NO_TESTS)), None)
    if bad_code is None and measured.get("missing_targets") and not measured.get("tests_run"):
        bad_code = _PYTEST_NO_TESTS  # every target absent: the leg stamps it without spawning pytest
    if bad_code is None or measured.get("tests_run"):
        return None
    absent = [t for t in targets if not (root / t.split("::", 1)[0]).exists()]
    bad = list(dict.fromkeys([*measured.get("missing_targets", []), *absent])) or list(targets)
    try:
        argv = json.loads((artifacts / "test-leg-start.json").read_text(encoding="utf-8")).get("argv")
    except (OSError, ValueError):
        argv = None
    meaning = "usage error" if bad_code == _PYTEST_USAGE else "no tests collected"
    bad_files = [t.split("::", 1)[0] for t in bad]
    fixable = (
        any(f in owned_paths for f in bad_files)
        or measured.get("zero_run_cause") in _FIXABLE_ZERO_RUN_CAUSES
        or all((root / f).exists() for f in bad_files)
    )
    return {"kind": "test_infra_failure", "pytest_exit_code": bad_code, "argv": argv, "bad_targets": bad,
            "fixable": fixable,
            "summary": f"test_infra_failure: pytest exit {bad_code} ({meaning}) for target(s): {', '.join(bad)}"}


def _declared_code_paths(repo: str, run_key: str, key: str = "review_code_paths") -> list[str]:
    """The run manifest's `key` list (`review_code_paths` by default), [] when the manifest is absent, unreadable
    or declares none."""
    from coordinator_core.session.record_homes import home_dir
    try:
        data = json.loads((Path(home_dir(str(repo), "warp")) / run_key / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    paths = data.get(key) if isinstance(data, dict) else None
    return [p for p in paths if isinstance(p, str)] if isinstance(paths, list) else []


def _reverify_test_leg(params: dict, repo: str, artifacts: Path, timeout: float, *, run_id: str | None = None) -> dict | None:
    """Measure the inventory before the review worker can interpret it."""
    deadline = time.monotonic() + timeout
    prefixes = params["slice_prefixes"]
    run_key = params["run_key"]
    exact_run_id = params.get("exact_run_id") or run_key
    reply = _invoke_source("review.reverify", {
        "base": params["base"], "slice_prefixes": prefixes,
        "session_id": params.get("session_id", ""), "run_key": run_key,
        **({"exact_run_id": params["exact_run_id"]} if params.get("exact_run_id") else {}),
    }, repo, artifacts / "inventories", max(.1, deadline - time.monotonic()))
    inventories = reply.get("inventories")
    if not isinstance(inventories, list):
        inventories = [reply if reply.get("error") else {"error": "review.reverify returned no inventories"}]
    from coordinator_core.ops.review_reverify import prefix_belongs_to_run

    for inventory in inventories:
        owner = inventory.get("run_key")
        prefix = inventory.get("slice_prefix")
        if (isinstance(owner, str) and owner and owner != run_key) or (
                isinstance(prefix, str) and not prefix_belongs_to_run(prefix, run_key, params["base"])):
            raise ValueError(
                f"review inventory for run {owner or prefix!r} (slice {prefix!r}) refused: "
                f"this leg is keyed to run {run_key!r}")
    errors = [inventory["error"] for inventory in inventories if inventory.get("error")]
    edited = list(dict.fromkeys(
        path for inventory in inventories for key in ("edited", "created") for path in inventory.get(key, [])
    ))
    owned = list(dict.fromkeys(path for inventory in inventories for path in inventory.get("owned", [])))
    tripwires = list(dict.fromkeys(path for inventory in inventories for path in inventory.get("tripwires", [])))
    declared_code = _declared_code_paths(repo, run_key)
    if declared_code and not errors and not edited:
        return {"edited": [], "failing": [], "failing_detail": [], "reverted": [], "status_before": "indeterminate",
                "reverify_error": f"review_scope_empty: no reviewed edit in the slice; declared code paths: {', '.join(declared_code)}",
                "review_scope_empty": True, "declared_code_paths": declared_code, "tests_run": 0, "not_run": []}
    scope = params.get("verify_scope_targets", {})
    scoped = [test for path in edited for test in scope.get(path, [])]
    from coordinator_core.ops.reverify_scope import TRIPWIRE_BOUND, _is_js_test_file

    # Every edited path with a declared scope: the declared targets replace the whole owned inventory.
    # A partly scoped edit set keeps the inventory, which is the only cover for the unscoped paths.
    owned = scoped if scoped and all(scope.get(path) for path in edited) else owned + scoped
    owned = list(dict.fromkeys(owned))
    tripwires = [target for target in tripwires if target not in owned]
    targets = owned + tripwires[:TRIPWIRE_BOUND]

    if not errors and (
        any(_is_js_test_file(target) for target in targets)
        or any(Path(path).suffix == ".js" for path in edited)
    ):
        return None  # Mixed-language reverify retains its existing Node test route.
    root = Path(repo).resolve()

    def runnable(target: str) -> bool:
        path = (root / target).resolve()
        return (not Path(target).is_absolute() and not target.startswith("-") and path.is_relative_to(root)
                and path.is_file() and path.name.startswith("test_") and path.suffix == ".py")

    pin = None
    pin_error = None
    if not errors:
        from coordinator_core.ops.dispatch_emit import exact_tests

        try:
            pin = exact_tests.read_pin(root, exact_run_id)
        except exact_tests.ExactTestsPinError as exc:
            pin_error = f"exact test pin unreadable: {exc}"

    def pinned(derived: list[str]) -> tuple[list[str], list[str]]:
        """(targets to run, derived targets that ran): the listed entries inside the derived ones when the run
        has a pin; the derived ones themselves otherwise."""
        if pin_error:
            return [], []
        if pin is None:
            return derived, derived
        kept, skipped = exact_tests.narrow(pin, derived)
        return [entry for entry in kept if runnable(entry.partition("::")[0])], [t for t in derived if t not in skipped]

    selected, ran_derived = pinned([target for target in targets if runnable(target)])
    if edited and not errors and not selected and not pin_error:
        # The inventory finds no test for a nested project (Example-Game-Repo 37933f: tools/likeness-prototype/tests);
        # the run manifest's own `test_targets` are the run's declared cover.
        fallback = [target for target in _declared_code_paths(repo, run_key, "test_targets") if runnable(target)]
        selected, ran_derived = pinned(fallback)
        targets = list(dict.fromkeys(targets + fallback))
    receipt = {"edited": edited, "failing": [], "failing_detail": [], "reverted": [],
               "status_before": "indeterminate" if errors or edited else "not_run",
               "reverify_error": "; ".join(errors) if errors else None, "tests_run": 0,
               "not_run": list(dict.fromkeys(
                   [target for target in targets if target not in ran_derived] + tripwires[TRIPWIRE_BOUND:]
                   + [target for inventory in inventories for target in inventory.get("tripwires_not_selected", []) if target not in ran_derived]
               ))}
    if errors or not edited or not selected:
        if edited and not errors:
            receipt["reverify_error"] = pin_error or (
                "no test in the run's exact test list covers the edited paths" if pin is not None
                else "reverify inventory has edits but no runnable Python test target")
        return receipt

    from coordinator_core.ops.review_mint.execute_review import _base_export_file, _test_leg_file

    output_path = _test_leg_file(run_key, "", prefixes[-1])
    export_path = root / _base_export_file(run_key, "", prefixes[-1])
    pin = {}
    try:
        if run_id:
            from coordinator_core.session.record_homes import home_dir
            from coordinator_core.ops.review_prep import run_lineage
            lineage = run_lineage(root, run_id) if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id) else frozenset()
            if run_key not in lineage:
                raise ValueError("review inventory belongs to a different run")
            # invariant: the fire's own run id can be the controller ask, whose record dir holds no manifest; the child run
            # of the same lineage that holds it is the one measured.
            run_id = next(
                (c for c in (run_id, run_key, *sorted(lineage))
                 if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", c) and (Path(home_dir(str(root), "warp")) / c / "manifest.json").is_file()),
                run_id,
            )
            run_dir = Path(home_dir(str(root), "warp")) / run_id
            manifest = json.loads((run_dir / "manifest.json").read_bytes())
            _check_run_base(root, run_dir, run_id, manifest, params["base"])
            sha, error = _record_measured_rev(manifest, root, run_id, artifacts, deadline - time.monotonic())
            if not sha:
                raise ValueError(error or "review manifest has no measured candidate")
            pin = {"measured_sha": sha, "run_id": run_id}
        exit_code, measured = _run_pinned_test_leg(
            root, root / output_path, artifacts, selected, params["base"],
            max(.1, deadline - time.monotonic()), export_path, **pin,
        )
        if pin and (measured.get("own_tree") or {}).get("at") != pin["measured_sha"]:
            raise ValueError("review runner did not verify the measured revision")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {**receipt, "reverify_error": f"host reverify test leg failed: {exc}"}
    for key in ("failing", "failing_detail", "passed_alone", "passed_at_base", "pre_existing", "tests_run",
                "zero_run_cause", "import_error", "import_error_text"):
        if key in measured:
            receipt[key] = measured[key]
    receipt["not_run"] = list(dict.fromkeys(
        receipt["not_run"] + measured.get("missing_targets", []) + measured.get("tripwires_not_run", [])
        + measured.get("not_a_test", [])
    ))
    if not exit_code and receipt["tests_run"] and measured.get("status") != "error":
        pre = set(receipt.get("pre_existing") or ())
        if receipt.get("failing") and all(f in pre for f in receipt["failing"]):
            receipt["failing"] = []
            receipt["failing_detail"] = []
            receipt["status_before"] = "pass"
        else:
            receipt["status_before"] = "pass" if measured.get("status_after") == "pass" else "fail"
    elif receipt["status_before"] == "indeterminate":
        receipt["reverify_error"] = f"host test leg returned no verified verdict (exit {exit_code})"
    receipt["sidecar_path"] = output_path
    return receipt


_OPEN_CRITERION = ('not_met', 'indeterminate', 'not_run', 'unstructured')


def _landed_verify_indeterminate(result, landing) -> str | None:
    """The verify-class halt reason when the product committed and the result's halt is tests-not-run,
    criterion indeterminate/not_run, or a manifest with no test target; None for any other halt or no commit."""
    if not (isinstance(landing, dict) and landing.get('sha') and landing.get('committed') is True):
        return None
    if not isinstance(result, dict):
        return None
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.dispatch_emit.ask_compose import HALT_TESTS_NOT_RUN

    halted = result.get('halted')
    if isinstance(halted, dict):
        halted = halted.get('halted')
    if halted == HALT_TESTS_NOT_RUN:
        return HALT_TESTS_NOT_RUN
    if landing.get('criterion_status') in _OPEN_CRITERION and failed_fire_halt.landed_whole({'landing': landing}, result):
        return 'criterion_status ' + landing['criterion_status']
    if result.get('criterion_status') in ('indeterminate', 'not_run'):
        return 'criterion_status ' + result['criterion_status']
    manifest = result.get('manifest')
    if isinstance(manifest, dict) and manifest.get('no_test_target'):
        return 'no_test_target'
    return None


def _landed_with_only_em_owed(value: dict) -> bool:
    """True when the digest's commit landed and every incomplete row is EM-owed: the refire it names is the EM's
    owed step, not a failed run (gipsy fifa-38 c2f13c3d: 18/18, committed a9dfd715, marked failed)."""
    commit = value.get('commit')
    if not (isinstance(commit, dict) and commit.get('committed') and commit.get('sha')):
        return False
    owed = {o.get('id') for o in value.get('owed') or () if isinstance(o, dict)}
    incomplete = set(value.get('incomplete') or ())
    blocked = value.get('blocked') or ()
    return bool(owed) and incomplete <= owed and not blocked and not value.get('withheld')


def _result_failure(value, *, landing: bool = False) -> str | None:
    """Recognize engine failure envelopes, rather than grep arbitrary task data.

    A Node exit of zero proves that the script returned, not that an engine ask
    completed. Only known envelope fields/wrappers are inspected; a normal
    schema result can contain nested status/error fields without failing a run.
    """
    if not isinstance(value, dict):
        return None
    if value.get('refused') or value.get('halted'):
        return 'engine refused or halted: ' + str(value.get('refused') or value.get('halted'))
    refusal = None if landing else fire._close_refusal_reason(value)
    if refusal is not None:
        return 'research.close refused: ' + refusal
    if value.get('run_id') and value.get('halted_by'):
        halted = value['halted_by']
        reason = halted.get('reason') or halted.get('halted') if isinstance(halted, dict) else halted
        return 'engine wake digest halted: ' + str(reason)
    action = value.get('next_action')
    if value.get('run_id') and isinstance(action, dict) and action.get('kind') in ('refire', 'revise_and_refire'):
        if not _landed_with_only_em_owed(value):
            return 'engine wake digest requires ' + action['kind']
    status = value.get('status')
    if status in ('emit_refused', 'failed', 'halted', 'blocked', 'refused', 'error',
                  'stage_pending', 'minted', 'sized', 'planned', 'not_committed', 'not_started'):
        return f'engine returned {status}: {value.get("error") or value.get("reason") or "not completed"}'
    if value.get('stage_pending'):
        return 'engine returned an unresolved stage_pending handoff'
    if value.get('criterion_status') in ('not_met', 'indeterminate', 'not_run', 'unstructured'):
        return 'engine criterion is ' + value['criterion_status']
    if value.get('plan_status') in ('not-stamped', 'minted', 'planned', 'open', 'blocked', 'partial', 'in_progress'):
        return 'engine plan is ' + value['plan_status'] + ': ' + str(value.get('plan_status_reason', 'not implemented'))
    if value.get('schema') == 'wake-digest':
        if value.get('outcome') in ('incomplete', 'halted') or value.get('completed') is False:
            return 'engine wake digest is ' + str(value.get('outcome', 'incomplete'))
    # A bare error envelope is failure. Do not mistake an ordinary schema object
    # with its own data/error fields (or a successful ok flag) for that envelope.
    if value.get('error') and (landing or (value.get('ok') is not True and (
            'run_id' in value or set(value) <= {
                'error', 'reason', 'detail', 'code', 'status', 'path', 'script_path'}))):
        return 'engine error: ' + str(value['error'])
    if landing and value.get('committed') is False and not (
            value.get('nothing_to_commit') or value.get('already_landed')):
        return 'terminal action did not commit'
    # Fan launchers wrap child digests; these are declared engine wrappers, not
    # arbitrary recursive traversal through a model's structured output.
    if 'parent_id' in value and isinstance(value.get('runs'), list):
        for child in value['runs']:
            failed = _result_failure(child)
            if failed:
                return failed
    if value.get('run_id') and value.get('status') == 'ok' and 'result' in value:
        child = value['result']
        failed = _result_failure(child)
        if failed:
            return failed
        action = child.get('next_action') if isinstance(child, dict) else None
        if isinstance(action, dict) and action.get('op') in ('dispatch.terminal_commit', 'dispatch.land_run'):
            # The wrapper does not carry the child's script identity. Using the
            # parent's script here would corrupt the authored terminal action.
            return 'fan child terminal action has not been relayed for ' + str(value['run_id'])
    return None


EMIT_LAND_WAIT_S = 120.0


def _emit_run_hint(params: dict, repo: str) -> str | None:
    """The premint run id a `dispatch.emit` request names, read before the emit runs; None when it names none."""
    try:
        if set(params) == {'paramsFile'}:
            path = Path(params['paramsFile']).resolve(strict=True)
            path.relative_to(Path(repo).resolve())
            params = json.loads(path.read_text(encoding='utf-8'))
        run_id = params.get('preminted_run_id')
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return run_id if isinstance(run_id, str) and run_id else None


def _await_emitted_script(result: dict, repo: Path, deadline: float) -> None:
    """Block until the emit's script and receipt are on disk, up to the fire deadline; a slow emit never reads as a missing script."""
    from coordinator_core.ops.dispatch_emit import minted_run

    script = repo / result['path']
    bound = min(deadline - time.monotonic(), EMIT_LAND_WAIT_S)
    if not minted_run.wait_for_files([script, script.with_name(script.name + '.emitted.json')], max(0.0, bound)):
        raise TimeoutError(f"the emit of run {result.get('run_id')} had not written {result['path']} when the fire deadline expired")


def _stamp_backend_halt(record: dict, exc: BaseException | None) -> None:
    """Stamp `halt_reason` and `halt_backend` from a typed `AgentBackendExhausted` anywhere on `exc`'s cause chain; a plain failure stamps nothing."""
    from coordinator_core.ops.workflow_fire.headless_agents import AgentBackendExhausted

    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, AgentBackendExhausted):
            record.update(halt_reason=exc.reason, halt_backend=exc.backend)
            return
        exc = exc.__cause__ or exc.__context__


def _halt_failed_fire(record: dict, result, error: str, driven: list | None = None) -> None:
    """Leave a halt record for every run this failed fire drove, so the failure is counted and a resumed record is not stranded."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, returned_halt

    try:
        landed = failed_fire_halt.landed_whole(record, result)
        if landed:
            record['halt_skipped'] = f'the run landed whole at {landed}'
            return
        ids = failed_fire_halt.failed_run_ids(result, record.get('script_path'))
        if not ids and isinstance(record.get('run_id'), str):
            ids.append(record['run_id'])
        ids += [r for r in (driven or []) if r not in ids]
        if not ids and (research := returned_halt.research_run_id(None, record.get('script_path'))):
            ids.append(research)
        commits: dict = {}
        cause = failed_fire_halt.stage_pending_cause(result)
        named = {'halted': failed_fire_halt.HALT_STAGE_PENDING_UNRESOLVED} if cause else {}
        if record.get('started_at'):
            named['started_at'] = record['started_at']
        repo = Path(record['repo_root'])
        reason = f'{error}: {cause}' if cause else error
        outcome = record.get('halt_commit_outcome') or {}
        marker_run = outcome.get('run_id') if outcome.get('refused') in _HALT_CONTRACT_REFUSALS else None
        record['halted_runs'] = failed_fire_halt.halt_failed_fire(
            repo, [run_id for run_id in ids if run_id != marker_run], reason, commits, result=result, **named)
        if marker_run:
            record['halted_runs'] += failed_fire_halt.halt_failed_fire(
                repo, [marker_run], reason, marker_only=True, **named)
        record['halt_commits'] = {k: {f: v.get(f) for f in ('committed', 'sha', 'error') if f in v} for k, v in commits.items()}
    except Exception as exc:
        record['halt_error'] = f'{type(exc).__name__}: {exc}'


def _cancelled_run_refusal(record: dict) -> str | None:
    """The `workflow.cancel` refusal text when this fire's run carries a live cancelled marker, else None.
    One marker read before each agent dispatch: the backstop for a fire `workflow.cancel` could not reach."""
    run_id = record.get('run_id')
    if not run_id:
        return None
    try:
        from coordinator_core.lifecycle import main_worktree_root
        from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
        from coordinator_core.ops.dispatch_emit.run_cancel import cancelled_refusal

        return cancelled_refusal(main_worktree_root(Path(record['repo_root'])) / RECORD_DIR_ROOT / run_id)
    except Exception:  # noqa: BLE001 -- an unreadable marker never stops a run on its own
        return None


def _owner_refresh_path(record: dict) -> Path | None:
    journal = record.get('journal_path')
    return Path(journal).parent / OWNER_REFRESH_FILE if isinstance(journal, str) and journal else None


def _write_owner_refresh(record: dict, evidence: dict | None) -> None:
    """Persist (or clear, for None) the fire's failed-refresh marker the owner's run slot reads; never raises."""
    path = _owner_refresh_path(record)
    if path is None:
        return
    try:
        if evidence is None:
            path.unlink(missing_ok=True)
        else:
            _save(path, evidence)
    except OSError:
        return


OWNER_REDIAL_WAIT_S = 2.0


def _refresh_owner_workflow(record: dict, remaining_s: float | None = None) -> dict | None:
    """Wake the bound Codex owner's status through the warm op; never spawns a proxy, never raises.

    Returns None when the wake was skipped (not a Codex owner, or a stale binding), else `{'state': 'ok'}` or
    the failed-refresh evidence (`state` is `refresh_failed`) when the warm op returned False, timed out or raised.
    A False first dial waits up to `OWNER_REDIAL_WAIT_S` (capped by `remaining_s`, the fire's remaining work
    time when known) for the client-respawned warm server, then dials once more; the wait is never a spawn.
    A failed refresh also leaves the marker `owner-refresh.json` beside the journal, which the owner's run slot
    renders as the stage; the next attempt clears it first so a successful refresh never publishes the stale mark.

    invariant: fires only while the owner's current registration generation and bound run are this fire's."""
    if record.get("backend") != "codex" or not record.get("registration_generation"):
        return None
    try:
        from coordinator_core.codex_status import WORKFLOW_PROGRESS
        from coordinator_core.host_hooks.codex_lifecycle import refresh_status_warm
        from coordinator_core.session.host_session_registry import lookup
        from coordinator_core.tui_status.session_status import SessionStatusStore

        sid, root = record["caller_session_id"], record["repo_root"]
        store = SessionStatusStore()
        binding = store.bound_run(sid, Path(root))
        if binding is not None:
            owner, run_id, fire_id = binding
            current = (owner.generation, run_id, fire_id)
        else:
            status = store.read(sid)
            if status is None or status.run is None:
                return None
            current = (status.owner.generation, status.run.run_id, status.run.fire_id)
        if current[:2] != (record["registration_generation"], record["run_id"]) or current[2] not in (None, record["fire_id"]):
            return None
        registered = lookup(sid) or {}
        if registered.get("provider") != "codex":
            return None
        payload = {"session_id": sid, "cwd": root}
        if isinstance(registered.get("transcript_path"), str):
            payload["transcript_path"] = registered["transcript_path"]
    except Exception:  # noqa: BLE001 -- a status wake never fails a fire
        return None
    _write_owner_refresh(record, None)
    reason = None
    try:
        acknowledged = refresh_status_warm(payload, WORKFLOW_PROGRESS)
        if not acknowledged:
            wait = OWNER_REDIAL_WAIT_S if remaining_s is None else min(OWNER_REDIAL_WAIT_S, remaining_s)
            if wait > 0:
                time.sleep(wait)
                acknowledged = refresh_status_warm(payload, WORKFLOW_PROGRESS)
        if not acknowledged:
            reason = 'warm refresh returned False (refused, overflowed or timed out)'
    except Exception as exc:  # noqa: BLE001 -- a status wake never fails a fire
        reason = f'warm refresh raised {type(exc).__name__}'
    if reason is None:
        return {'state': 'ok'}
    evidence = {'state': OWNER_REFRESH_FAILED, 'event': WORKFLOW_PROGRESS, 'reason': reason, 'at': time.time()}
    _write_owner_refresh(record, evidence)
    return evidence


def _refresh_owner_terminal(record_path: Path, record: dict) -> None:
    """Terminal owner wake: a failed refresh is kept on the fire record as `owner_refresh` terminal evidence."""
    evidence = _refresh_owner_workflow(record)
    if evidence is not None and evidence['state'] == OWNER_REFRESH_FAILED:
        record['owner_refresh'] = evidence
        try:
            _save_record(record_path, record)
        except OSError:
            return


def _reserve_admission(record: dict, admission: object, pid: int) -> None:
    """Register the spawn's headroom under the worker pid and keep (key, pid) on the fire record; never raises."""
    key = getattr(admission, 'key', None)
    if not key:
        return
    try:
        from coordinator_core.bash_guards._heavy_command_class import register_spawn

        register_spawn(key, float(getattr(admission, 'peak_gib', 0.5)), pid)
        record.update(admission_key=key, admission_pid=pid)
    except Exception:  # noqa: BLE001 -- a reservation write never fails the fire
        return


def _release_admission(record: dict) -> None:
    """Free the reservation `_reserve_admission` recorded; idempotent and never raises, so a terminal write always lands."""
    key, pid = record.get('admission_key'), record.get('admission_pid')
    if not key or not isinstance(pid, int):
        return
    try:
        from coordinator_core.bash_guards._heavy_command_class import release_spawn

        release_spawn(key, pid)
    except Exception:  # noqa: BLE001
        return


def _preflight_failed(record_path: Path, record: dict, exc: Exception, *,
                      driver_exit: tuple[int, int] | None = None) -> dict:
    """Release a failed reservation and retain the error before a driver starts."""
    record.update(state='exited', exit_code=1, outcome='failed',
                  error=f'{type(exc).__name__}: {exc}', ended_at=time.time(),
                  status_checked_at=time.time(), _annotation_version=fire._ANNOTATION_VERSION,
                  outcome_basis='headless preflight failed before execution')
    record['notify_owner_released'] = True
    _release_admission(record)
    _halt_failed_fire(record, None, record['error'])
    _save_record(record_path, record)
    if driver_exit is not None:
        _write_driver_receipt(record_path, record, *driver_exit)
    _refresh_owner_terminal(record_path, record)
    if record.get('notify_to'):
        try:
            record.update(_notify(record_path, record))
        except Exception as notify_exc:
            record['notify_error'] = f'{type(notify_exc).__name__}: {notify_exc}'
    return record


_GATE_RELAY_GUIDANCE = (
    "\n\nFor dispatch.ask_gate, use the JSON-RPC result on stdout when the command exits 0. "
    "Separate stderr diagnostics do not turn a successful gate result into a refusal. "
    "The shell tool may display both streams together. Preserve any halt in the result itself. "
    "Report a command failure for a nonzero exit, a JSON-RPC error, or a missing or invalid result."
)
_GATE_COMMAND = re.compile(r"(?<![\w.-])dispatch\.ask_gate(?![\w.-])")
_GATE_OUTPUT_LIMIT = 32_768
_GATE_TRACE_LIMIT = 256 * 1024
_GATE_EVENTS_LIMIT = 4


def _journal_gate_commands(agent_dir: Path, request_id: str, journal) -> None:
    """Copy candidate gate diagnostics from Codex's combined stream, without treating them as receipts."""
    try:
        with (agent_dir / "stdout.jsonl").open("rb") as stream:
            remaining, copied = _GATE_TRACE_LIMIT, 0
            while remaining and copied < _GATE_EVENTS_LIMIT:
                line = stream.readline(remaining)
                remaining -= len(line)
                if not line or not line.endswith(b"\n"):
                    break
                try:
                    event = json.loads(line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("type") != "item.completed":
                    continue
                item = event.get("item")
                if not isinstance(item, dict) or item.get("type") != "command_execution":
                    continue
                command = item.get("command")
                output = item.get("aggregated_output")
                if (not isinstance(command, str) or "coordinator-invoke" not in command
                        or not _GATE_COMMAND.search(command) or not isinstance(output, str)):
                    continue
                journal({
                    "type": "gate-command-output", "id": request_id, "op": "dispatch.ask_gate",
                    "tool_item_id": item.get("id"), "exit_code": item.get("exit_code"),
                    "combined_output": output[:_GATE_OUTPUT_LIMIT], "truncated": len(output) > _GATE_OUTPUT_LIMIT,
                    "verified": False,
                })
                copied += 1
    except OSError:
        # Evidence collection must preserve the original worker result or exception.
        pass


def execute(record_path: Path, *, agent_runner=None, terminal_runner=_land,
            private_engine_factory=None) -> dict:
    from coordinator_core.codex_runner.workflow import run_agent
    from coordinator_core.ops.workflow_fire.issued_deadline import bind_issued_deadline, parse_issued_deadline

    runner = agent_runner or run_agent
    record = json.loads(record_path.read_text(encoding='utf-8'))
    artifacts = Path(record['artifact_dir'])
    try:
        with (artifacts / 'execution.guard').open('x') as guard:
            guard.write(str(os.getpid()))
    except FileExistsError:
        raise RuntimeError('this workflow executor has already started; inspect its durable record')
    bound = parse_issued_deadline(record['issued_deadline']) if record.get('issued_deadline') is not None else None
    deadline = time.monotonic() + record.get('timeout_s', DEFAULT_TIMEOUT_S)

    try:
        while not (artifacts / 'start').exists():
            if bound is not None:
                bound.remaining_ns()
            if time.monotonic() > deadline:
                raise TimeoutError('parent did not release workflow start gate')
            time.sleep(.05)
        if bound is not None:
            bound.remaining_ns()
        record = json.loads(record_path.read_text(encoding='utf-8'))
        if record.get('issued_deadline') is not None:
            bound = parse_issued_deadline(record['issued_deadline'])
            bound.remaining_ns()
        record['execution_started'] = True
        _save_record(record_path, record)
        journal_stream = (artifacts / 'journal.jsonl').open('a', encoding='utf-8', buffering=1)
    except Exception as exc:
        return _preflight_failed(record_path, record, exc, driver_exit=(os.getpid(), 1))
    with journal_stream:
        return _drive_workflow(record_path, record, artifacts, deadline, journal_stream,
                               bound=bound, bind_issued_deadline=bind_issued_deadline,
                               runner=runner, terminal_runner=terminal_runner,
                               private_engine_factory=private_engine_factory)


def _drive_workflow(record_path: Path, record: dict, artifacts: Path, deadline: float, journal_stream,
                    *, bound=None, bind_issued_deadline=None,
                    runner, terminal_runner, private_engine_factory) -> dict:
    if bind_issued_deadline is None:
        from coordinator_core.ops.workflow_fire.issued_deadline import bind_issued_deadline

    def _remaining_work() -> float:
        rem = deadline - time.monotonic()
        if bound is not None:
            rem = min(rem, bound.work_remaining_s())
        return rem

    checkpoint = _driver_checkpoint(record_path, record)
    journal_lock, input_lock = threading.Lock(), threading.Lock()
    quota_lock = threading.Lock()
    def journal(event) -> None:
        with journal_lock:
            journal_stream.write(json.dumps({'at': time.time(), **_journal_event(event)}) + '\n')
    process = None
    timer = None
    cancelled: list = []
    driven_runs: list = []
    result = None
    observed_landing = None
    terminal = False
    error = None
    private = None
    ledger = BudgetLedger()
    # invariant: the key exists before any thread serialises `record`; later writes only replace its value.
    record['budget'] = {**ledger.snapshot(), 'total': None}

    def publish_budget() -> None:
        record['budget'] = {**ledger.snapshot(), 'total': None}
        journal({'type': 'budget', **record['budget']})

    try:
        script = Path(record['script_path'])
        if hashlib.sha256(script.read_bytes()).hexdigest() != record['script_sha256']:
            raise ValueError('emitted workflow changed after fire')
        if record.get('private_engine') is not None:
            from coordinator_core.ops.workflow_fire.private_engine import OwnedPrivateEngine

            spec = validate_private_engine_config(record['private_engine'], backend=record['backend'])
            from coordinator_core.ops.workflow_fire.finalizer import verify_contract
            contract = record.get('terminal_contract')
            if not isinstance(contract, dict):
                raise ValueError('private Workflow requires its pre-worker terminal contract; re-submit through workflow.fire')
            verify_contract(record['repo_root'], contract)
            factory = private_engine_factory or OwnedPrivateEngine
            private = factory(record_path, record, door_image=spec['door_image'],
                              door_provenance=spec['door_provenance'])
            private.roster['terminal_contract'] = contract
            record['private_engine_resources'] = private.resource_plan()
            checkpoint()
            remaining = _remaining_work()
            if remaining <= 0:
                raise TimeoutError('workflow deadline expired before private engine startup')
            record['private_engine_ready'] = private.start(timeout_s=min(10, remaining))
            checkpoint()
            journal({'type': 'private-engine-ready', 'binding': record['private_engine_ready']})
        if record.get('mcp_isolation') is not None:
            journal({'type': 'mcp-isolation', 'url': record['mcp_isolation']['example_retrieval_repo_url']})
        if bound is not None:
            bound.remaining_ns()
        private_flag = ['--private-cli'] if private is not None else []
        kwargs = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)}
        args_path = artifacts / 'args.json'
        args_path.write_text(json.dumps(record.get('args', {})), encoding='utf-8')
        with (artifacts / 'runtime.stderr').open('w', encoding='utf-8') as stderr:
            process = subprocess.Popen([shutil.which('node'), str(Path(__file__).with_name('runtime.mjs')), str(script), str(args_path),
                                        '--expected-sha', record['script_sha256'], '--backend', record['backend'],
                                        '--budget', json.dumps(ledger.snapshot()), *private_flag],
                                       cwd=record['repo_root'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=stderr, text=True, encoding='utf-8', **kwargs)
            timer_budget = _remaining_work() if bound is not None else max(.1, deadline - time.monotonic())
            timer = threading.Timer(max(.02, timer_budget), lambda: process.kill())
            timer.daemon = True
            timer.start()
            gate_lock = threading.Lock()
            root_lock = threading.Lock()
            gate_started = False
            gate_receipt: tuple[Path, str] | None = None
            gate_pending: Path | None = None
            gate_cause: str | None = None
            gate_done = threading.Event()
            emitted_root = None
            sizing_actor = None
            staged_binding = None
            staged_contract = None
            refused_product = None

            def check_binding(event, owner):
                expected = {key: owner[key] for key in ('script_path', 'script_sha256')}
                if event.get('binding') != {'depth': 0, **expected}:
                    raise ValueError('host operation requires its bound root workflow')

            stage_writers: set = set()
            stage_writers_lock = threading.Lock()

            def respond(event) -> None:
                try:
                    with bind_issued_deadline(bound):
                        _respond_inner(event)
                finally:
                    with stage_writers_lock:
                        stage_writers.discard(event['id'])
                        if not stage_writers:
                            _touch_run_step(record)

            def _respond_inner(event) -> None:
                nonlocal gate_started, gate_receipt, gate_pending, gate_cause, emitted_root, staged_binding, staged_contract, observed_landing, sizing_actor
                nonlocal refused_product
                reply = {'id': event['id']}
                halt_outcome = None
                halt_params = None
                halt_before = None
                product_request = False
                product_refusal = None
                try:
                    if bound is not None:
                        bound.remaining_ns()
                    remaining = _remaining_work()
                    if remaining <= 0:
                        raise TimeoutError('workflow deadline expired before queued agent dispatch')
                    if process.poll() is not None:
                        raise RuntimeError('workflow runtime exited before queued agent dispatch')
                    if event['type'] == 'invoke':
                        operation_dir = artifacts / 'operations' / str(event['id'])
                        owner = {**record, **record.get('emitted_root', {})}
                        if event['op'] == 'workflow.host_start':
                            check_binding(event, record)
                            with root_lock:
                                reply['result'] = _start_host_root(record, emitted_root,
                                                                   event['params']['script_path'], checkpoint)
                        elif event['op'] == 'gate.host_run':
                            check_binding(event, owner)
                            with gate_lock:
                                if gate_started:
                                    raise ValueError('host gate already started for this fire')
                                gate_started = True
                                gate_pending = operation_dir
                            digest_sink: list = []
                            try:
                                result, digest = _host_gate(event['params'], owner, operation_dir, remaining, digest_sink)
                                with gate_lock:
                                    stage = result.get('stage_reply')
                                    if isinstance(stage, dict) and 'twin_sha256' in stage:
                                        staged_binding, staged_contract = _capture_staged_contract(stage, owner)
                                    else:
                                        staged_binding = None
                                    gate_receipt = operation_dir / "consumed.json", digest
                            except BaseException as exc:
                                with gate_lock:
                                    gate_cause = f'{type(exc).__name__}: {exc}'
                                    if digest_sink:
                                        gate_receipt = operation_dir / "consumed.json", digest_sink[0]
                                raise
                            finally:
                                gate_done.set()
                            reply['result'] = result
                        elif event['op'] == 'gate.host_receipt':
                            check_binding(event, owner)
                            with gate_lock:
                                pending = gate_pending
                                recorded = gate_receipt
                            if recorded is None and pending is not None:
                                gate_done.wait(max(0.0, remaining))
                                with gate_lock:
                                    recorded, cause = gate_receipt, gate_cause
                                if recorded is None:
                                    raise ValueError(
                                        f'host gate outcome indeterminate: {cause or "gate.host_run still running"}; '
                                        'reconcile through the fire\'s run outcome, never refire gate.host_run')
                            if recorded is None:
                                raise ValueError('host gate receipt missing')
                            path, digest = recorded
                            reply['result'] = _read_host_gate_receipt(path, owner, digest)
                        elif event['op'] == 'workflow.staged_late_rows':
                            params = event['params']
                            if not staged_binding or event.get('binding') != staged_binding or params.get('run_id') != owner.get('run_id'):
                                raise ValueError('late requirement read differs from the host-issued staged run')
                            reply['result'] = _invoke_source('workflow.late_rows', params, record['repo_root'], operation_dir, remaining)
                        elif event['op'] == 'review.reverify.host_test_leg':
                            reply['result'] = _reverify_test_leg(event['params'], record['repo_root'], operation_dir, remaining, run_id=owner.get('run_id'))
                        elif event['op'] == 'verify.host_test_leg':
                            reply['result'] = _verify_test_leg(event['params'], record['repo_root'],
                                                               operation_dir, remaining,
                                                               run_id=owner.get('run_id') or record.get('run_id'))
                        elif event['op'] == 'verify.host_overlay':
                            if private is not None or 'COORDINATOR_CODEX_WORKER_POLICY_FILE' in os.environ:
                                raise ValueError('verify.host_overlay requires unrestricted host execution')
                            reply['result'] = _host_overlay(
                                event['params'], record['repo_root'], remaining,
                                run_id=owner.get('run_id') or record.get('run_id'),
                            )
                        elif event['op'] == 'dispatch.host_land_run':
                            if private is not None or 'COORDINATOR_CODEX_WORKER_POLICY_FILE' in os.environ:
                                raise ValueError('dispatch.host_land_run requires unrestricted host execution')
                            if record.get('land_mode') == 'staged_only':
                                raise ValueError('staged: no live custodian for this run; dispatch.host_land_run never lands it')
                            params = event['params']
                            if not isinstance(params, dict):
                                raise ValueError('dispatch.host_land_run requires object params')
                            if staged_binding is not None:
                                parent = {key: record[key] for key in ('script_path', 'script_sha256')}
                                if not _is_staged_commit_binding(event.get('binding'), staged_binding, parent):
                                    raise ValueError('commit worker differs from host-issued staged workflow')
                                if staged_contract is None:
                                    raise ValueError('missing host-issued terminal contract')
                                _verify_staged_or_retired_commit(
                                    event, record['repo_root'], staged_contract,
                                    record.get('emitted_root') or {}, refused_product,
                                )
                            else:
                                check_binding(event, owner)
                            from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan
                            canonical = chan.params_path(record['repo_root'], params.get('run_id'))
                            if canonical is None:
                                raise ValueError('dispatch.host_land_run requires a valid run_id')
                            if not chan.materialize(canonical, params):
                                raise RuntimeError(f'failed to materialize terminal commit params at {canonical}')
                            chan.clear_refusal(str(canonical))
                            product_request = True
                            leg_start = time.time()
                            land_result = _invoke_source('dispatch.land_run', params, record['repo_root'],
                                                         operation_dir, remaining)
                            leg_end = time.time()
                            reply['result'] = land_result
                            if isinstance(land_result, dict) and land_result.get('committed') is True:
                                observed_landing = land_result
                                if isinstance(land_result.get('sha'), str) and land_result['sha']:
                                    record['landing'] = land_result
                                    checkpoint()
                            elif (isinstance(land_result, dict) and land_result.get('committed') is False
                                    and isinstance(params.get('run_token'), str)):
                                from coordinator_core.ops.dispatch_emit.run_token import _digest
                                product_refusal = (event.get('binding'), _digest(params['run_token']),
                                                   leg_start, leg_end)
                        else:
                            if event['op'] == 'dispatch.ask_stage' and event.get('binding', {}).get('depth') == 0:
                                check_binding(event, owner)
                            if event['op'] == 'dispatch.emit':
                                hint = _emit_run_hint(event['params'], record['repo_root'])
                                if hint and hint not in driven_runs:
                                    driven_runs.append(hint)
                            params = event['params']
                            if event['op'] in {'dispatch.run_rag_use', 'dispatch.stage_rag_gate', 'dispatch.docs_check_rag_gate'}:
                                if params.get('run_id') and params['run_id'] == record.get('run_id'):
                                    params = {**params, 'headless_fire_id': record['fire_id']}
                            reply['result'] = _invoke_source(event['op'], params, record['repo_root'],
                                                            operation_dir, remaining)
                            if event['op'] == 'dispatch.emit' and event.get('binding', {}).get('depth') == 0:
                                check_binding(event, record)
                                result = reply['result']
                                if isinstance(result, dict) and result.get('path') and result.get('sha256'):
                                    _await_emitted_script(result, Path(record['repo_root']), deadline)
                                    with root_lock:
                                        emitted_root = _emitted_host_root(result, record)
                                    reply['result'] = {**result, 'fire_args': {
                                        k: v for k, v in result.get('fire_args', {}).items() if k != 'runToken'}}
                            elif event['op'] == 'dispatch.ask_stage' and event.get('binding', {}).get('depth') == 0:
                                result = reply.get('result')
                                if isinstance(result, dict) and 'twin_sha256' in result and isinstance(result.get('manifest_handle'), dict):
                                    with gate_lock:
                                        staged_binding, staged_contract = _capture_staged_contract(result, owner)
                    else:
                        refusal = _cancelled_run_refusal(record)
                        if refusal:
                            cancelled.append(refusal)
                            process.kill()
                            raise RuntimeError(refusal)
                        request_id = str(event['id'])
                        options = event.get('options', {})
                        stage = (options.get('phase'), options.get('label'), options.get('agentType'))
                        product_request = stage == ('commit', 'commit', _COMMIT_AGENT)
                        root = record.get('emitted_root') or {}
                        if staged_binding is not None and options.get('phase') == 'commit':
                            from coordinator_core.ops.workflow_fire import finalizer
                            parent = {key: record[key] for key in ('script_path', 'script_sha256')}
                            if stage == ('commit', 'halt-commit', _COMMIT_AGENT):
                                halt_outcome = {'fire_id': record['fire_id'], 'run_id': root.get('run_id') or record.get('run_id'),
                                                'request_id': request_id, 'committed': False,
                                                'refused': 'halt-contract-unavailable'}
                                refused, halt_drift = verify_halt_contract(
                                    event, record['repo_root'], root, staged_binding,
                                    staged_contract, refused_product, parent,
                                    own_added_rows=record.get('replan_added_rows') or ())
                                if refused:
                                    halt_outcome['refused'] = refused
                                    raise finalizer.FinalizerRefused(refused)
                                if halt_drift:
                                    halt_outcome['scope_drift'] = halt_drift
                                # The runner writes its child params from the prompt, using the
                                # durable script even when the runtime's origin is the retired twin.
                                halt_params = _landing_params(event, record['repo_root'], root or record, 'halted')
                                if halt_params is None:
                                    raise finalizer.FinalizerRefused('halt-contract-unavailable')
                                halt_before = _halt_landing_before(Path(record['repo_root']), halt_params)
                                halt_outcome.pop('refused')
                            else:
                                if not _is_staged_commit_binding(event.get('binding'), staged_binding, parent):
                                    raise ValueError('commit worker differs from host-issued staged workflow')
                                if staged_contract is None:
                                    raise ValueError('missing host-issued terminal contract')
                                _verify_staged_or_retired_commit(
                                    event, record['repo_root'], staged_contract, root, refused_product,
                                )
                        agent_dir = artifacts / 'agents' / request_id
                        gate_relay = (record['backend'] == 'codex' and options.get('phase') == 'gate'
                                      and options.get('label') == 'gate')
                        extra = {}
                        spawned = False
                        commit_prompt = None
                        native_landing = None
                        reply_stream = None
                        if private is not None:
                            commit_prompt = _prepare_private_commit(private, event, script, record)
                            def observed_spawn(pid) -> None:
                                nonlocal spawned
                                private.on_spawn(pid, request_id)
                                spawned = True
                            extra = {
                                'on_spawn': observed_spawn,
                                'on_native_thread': lambda facts: private.on_native_thread(request_id, facts),
                                'private_cli': {'env': private.worker_env(),
                                    'private_bin': str(private.private_bin),
                                    'allowed_cli': list(private.allowed_cli),
                                    'fire_id': record['fire_id'], 'request_id': request_id,
                                    'bindings_path': str(private.bindings_path)},
                            }
                        elif (sys.platform == 'darwin' and record['backend'] == 'codex'
                              and 'COORDINATOR_CODEX_WORKER_POLICY_FILE' in os.environ
                              and (options.get('label'), options.get('phase'), options.get('agentType'))
                              == ('size', 'size', 'coordinator:sizing-scout')):
                            owner = {**record, **record.get('emitted_root', {})}
                            check_binding(event, owner)
                            def observe_size(facts):
                                nonlocal sizing_actor
                                actor = _observed_stage_actor(facts, record, request_id)
                                sizing_actor = (owner['run_id'], actor)
                            extra['on_native_thread'] = observe_size
                        elif (sys.platform == 'darwin' and record['backend'] == 'codex'
                              and staged_contract is not None and staged_contract['has_request']
                              and product_request
                              and 'COORDINATOR_CODEX_WORKER_POLICY_FILE' in os.environ):
                            from coordinator_core.ops.workflow_fire.finalizer import ObservedLanding
                            from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import prompt_params
                            from coordinator_core.ops.dispatch_emit.land_run_contract import mode_of
                            issued = prompt_params(event['prompt'])
                            if issued is not None and mode_of(issued) == 'product':
                                reply_stream = tempfile.NamedTemporaryFile(prefix='coordinator-landing-', suffix='.json')
                                try:
                                    native_landing = ObservedLanding(event, record, staged_contract, reply_stream, sizing_actor=sizing_actor)
                                except BaseException:
                                    reply_stream.close()
                                    raise
                                commit_prompt = ('Run this exact command once to request the host-issued product landing. '
                                                 'It waits for the reviewed commit and prints the host reply. Report that reply.\n'
                                                 + native_landing.command)
                            verified_actor = None
                            def observe_commit_worker(facts):
                                nonlocal verified_actor
                                actor = verified_actor = _observed_stage_actor(facts, record, request_id)
                                journal({'type': 'commit-worker-observed', 'id': request_id, 'fire_id': actor.fire_id,
                                         'session_id': actor.session_id, 'pid': actor.pid,
                                         'start_epoch': actor.start_epoch, 'exe_sha256': actor.exe_sha256})
                            extra['on_native_thread'] = observe_commit_worker
                            if native_landing is not None:
                                def acknowledge_commit(sid, command):
                                    if verified_actor is None or verified_actor.session_id != sid:
                                        raise ValueError('commit request lacks observed native session')
                                    native_landing.acknowledge(verified_actor, command)
                                extra['on_native_command'] = acknowledge_commit
                        print_tailer = None
                        try:
                            prompt = commit_prompt or event['prompt']
                            if gate_relay:
                                prompt += _GATE_RELAY_GUIDANCE
                            leg_start = time.time()
                            if record.get('backend') == 'codex' and record.get('run_id'):
                                from coordinator_core.ops.dispatch_emit import run_write_prints
                                print_tailer = run_write_prints.tail_codex_writes(
                                    Path(record['repo_root']), record['run_id'], agent_dir / 'stdout.jsonl')
                            reply['result'] = runner(prompt, options,
                            repo_root=Path(record['repo_root']), artifact_dir=agent_dir,
                            backend=record['backend'], timeout_s=remaining,
                            parent_session_id=record.get('caller_session_id'),
                            request_id=request_id, fire_id=record['fire_id'], usage_meter=ledger,
                            **({'run_id': record['run_id']} if record.get('run_id') else {}),
                            **({'usage_owner_session_id': record['usage_owner_session_id']}
                               if record.get('usage_owner_session_id') else {}),
                            **({'mcp_isolation': record['mcp_isolation']}
                               if record.get('mcp_isolation') else {}),
                            **({'content_root': record['content_root']}
                               if record.get('content_root') else {}), **extra)
                            leg_end = time.time()
                            if print_tailer is not None:
                                print_tailer.stop()
                            if record.get('backend') == 'codex' and record.get('run_id'):
                                from coordinator_core.ops.dispatch_emit import run_write_prints
                                run_write_prints.record_codex_writes(
                                    Path(record['repo_root']), record['run_id'],
                                    artifacts / 'agents' / str(event['id']) / 'stdout.jsonl',
                                    window_start=leg_start)
                            if native_landing is not None:
                                if native_landing.result is None:
                                    raise ValueError('commit worker did not acknowledge its host landing request')
                                reply['result'] = native_landing.result
                                if native_landing.result.get('committed'):
                                    observed_landing = native_landing.result
                            elif commit_prompt is not None:
                                # The model reply is not proof: replace it with the host's sealed result.
                                reply['result'] = _private_commit_receipt(private, request_id, record)
                            worker_result = reply['result']
                            if (options.get('label') in _REPLAN_LABELS and isinstance(worker_result, dict)
                                    and isinstance(worker_result.get('added_rows'), list)):
                                record['replan_added_rows'] = [
                                    *(record.get('replan_added_rows') or ()),
                                    *(r for r in worker_result['added_rows'] if isinstance(r, str))]
                            if (product_request and isinstance(worker_result, dict)
                                    and worker_result.get('committed') is False):
                                params = _landing_params(event, record['repo_root'], root, 'product')
                                if params:
                                    from coordinator_core.ops.dispatch_emit.run_token import _digest
                                    product_refusal = (event.get('binding'), _digest(params['run_token']), leg_start, leg_end)
                            if (halt_outcome is not None and isinstance(worker_result, dict)
                                    and worker_result.get('committed') is True):
                                halt_outcome['refused'] = 'halt-commit-unverified'
                                if _verified_halt_commit(Path(record['repo_root']), halt_params, halt_before, worker_result):
                                    halt_outcome.update(committed=True, sha=worker_result['sha'])
                                    halt_outcome.pop('refused')
                                else:
                                    reply['result'] = {'committed': False, 'sha': None,
                                                       'refused': 'halt-commit-unverified'}
                        finally:
                            with quota_lock:
                                previous = (record.get('quota_limit'), record.get('quota_clear'))
                                fire._observe_quota_log(record, str(agent_dir / 'stdout.jsonl'), record['backend'])
                                if previous != (record.get('quota_limit'), record.get('quota_clear')):
                                    checkpoint()
                            if print_tailer is not None:
                                print_tailer.stop()
                            if reply_stream is not None:
                                reply_stream.close()
                            if gate_relay:
                                _journal_gate_commands(agent_dir, request_id, journal)
                            if private is not None and spawned:
                                private.end_worker(request_id)
                    if bound is not None:
                        bound.remaining_ns()
                except Exception as exc:
                    reply['error'] = f'{type(exc).__name__}: {exc}'
                    if isinstance(getattr(exc, 'denial', None), dict):
                        reply['denial'] = exc.denial
                journal({'type': 'agent-response', **reply})
                # invariant: released before the reply, so the step the reply triggers is stamped.
                with stage_writers_lock:
                    stage_writers.discard(event['id'])
                with input_lock:
                    if halt_outcome is not None:
                        if not halt_outcome['committed']:
                            halt_outcome.setdefault('refused', 'halt-worker-refused')
                        record['halt_commit_outcome'] = halt_outcome
                        checkpoint()
                    if event['type'] == 'agent':
                        # Taken under input_lock so snapshots stay in order on the wire and in the record.
                        publish_budget()
                        reply['budget'] = {k: v for k, v in record['budget'].items() if k != 'total'}
                    if process.poll() is None:
                        if product_request:
                            refused_product = product_refusal if 'error' not in reply else None
                        process.stdin.write(json.dumps(reply) + '\n')
                        process.stdin.flush()
            child_workflows = record.setdefault('child_workflows', [])

            def pump(*, announce_start: bool = False) -> None:
                nonlocal result, terminal, error
                journal({'type': 'started', 'pid': process.pid, 'script_path': str(script)})
                # invariant: a full agent fanout cannot queue the owner's progress behind its own work.
                with ThreadPoolExecutor(max_workers=1) as status, ThreadPoolExecutor(max_workers=8) as workers:
                    pending_agents = []
                    last_phase = None
                    refreshing = bool(announce_start and record.get('backend') == 'codex'
                                      and record.get('registration_generation'))
                    phase_lock = threading.Lock()

                    def refresh_phases() -> None:
                        nonlocal refreshing
                        observed = object()
                        while True:
                            with phase_lock:
                                if last_phase == observed:
                                    refreshing = False
                                    return
                                observed = last_phase
                            _refresh_owner_workflow(record, max(0.0, _remaining_work()))

                    if refreshing:
                        status.submit(refresh_phases)
                    try:
                        for line in process.stdout:
                            event = json.loads(line)
                            journal(event)
                            phase = journal_phase_event(event)
                            if phase is not None and phase != last_phase:
                                with phase_lock:
                                    last_phase = phase
                                    if not refreshing:
                                        refreshing = True
                                        status.submit(refresh_phases)
                            if event.get('event') == 'workflow-start':
                                child_path = event.get('script_path')
                                if isinstance(child_path, str) and child_path not in child_workflows:
                                    child_workflows.append(child_path)
                                    try:
                                        checkpoint()
                                    except OSError:
                                        pass
                            if event['type'] in ('agent', 'invoke') or event.get('event') == 'phase':
                                with stage_writers_lock:
                                    if not stage_writers:
                                        _stamp_run_step(record, event)
                            if event['type'] in ('agent', 'invoke'):
                                if _writes_run_stage(event):
                                    with stage_writers_lock:
                                        stage_writers.add(event['id'])
                                pending_agents.append(workers.submit(respond, event))
                            elif event['type'] == 'result':
                                result, terminal = event.get('result'), True
                            elif event['type'] == 'error':
                                error = event.get('error', 'runtime failed')
                        code = process.wait()
                        record.update(runtime_exit_code=code, runtime_stderr_path=str(artifacts / 'runtime.stderr'))
                        try:
                            checkpoint()
                        except OSError:
                            pass
                    finally:
                        # A timeout or malformed runtime event must not drain the
                        # entire queued fan-out after the workflow has already died.
                        for future in pending_agents:
                            future.cancel()
                if code or error or not terminal:
                    raise RuntimeError(error or f'runtime exited {code} without a completed result')

            pump(announce_start=True)
            from coordinator_core.ops.dispatch_emit.fan_launcher import MAX_STAGE_ROUNDS
            for _ in range(MAX_STAGE_ROUNDS):
                twin_sha = _pending_staged_twin(result, staged_binding, Path(record['repo_root']),
                                                {**record, **record.get('emitted_root', {})}.get('run_id'))
                if twin_sha is None:
                    break
                if bound is not None:
                    bound.remaining_ns()
                if timer:
                    timer.cancel()
                terminal, error = False, None
                process = subprocess.Popen(
                    [shutil.which('node'), str(Path(__file__).with_name('runtime.mjs')),
                     staged_binding['script_path'], str(args_path), '--staged-sha', twin_sha, '--backend', record['backend'],
                     '--budget', json.dumps(ledger.snapshot()), *private_flag],
                    cwd=record['repo_root'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=stderr, text=True, encoding='utf-8', **kwargs)
                stage_budget = _remaining_work() if bound is not None else max(.1, deadline - time.monotonic())
                timer = threading.Timer(max(.02, stage_budget), lambda: process.kill())
                timer.daemon = True
                timer.start()
                pump()
        if bound is not None:
            bound.remaining_ns()
        record.update(result=result)
        halt_refusal = (record.get('halt_commit_outcome') or {}).get('refused')
        if halt_refusal in _HALT_CONTRACT_REFUSALS:
            raise RuntimeError(halt_refusal)
        # A wake digest may still ask the terminal handler to record halt
        # artifacts. Preserve that authored action before classifying its outcome.
        with bind_issued_deadline(bound):
            if terminal_runner is _land and private is not None:
                if isinstance(result, dict) and result.get('next_action'):
                    raise RuntimeError('private Workflow returned an unconsumed terminal action')
                landing = (json.loads(Path(record['terminal_finalizer']['receipt_path']).read_text(encoding='utf-8'))['result']
                           if record.get('terminal_finalizer') else None)
            elif terminal_runner is _land and observed_landing is not None:
                landing = observed_landing
            elif terminal_runner is _land:
                remaining = deadline - time.monotonic()
                if bound is not None:
                    remaining = min(remaining, bound.remaining_s())
                if remaining <= 0:
                    raise TimeoutError('workflow deadline expired before terminal action')
                landing = _land(result, str(script), Path(record['repo_root']),
                    artifacts=artifacts / 'terminal', timeout=remaining, record=record)
            else:
                landing = terminal_runner(result, str(script), Path(record['repo_root']))
        record.update(landing=landing)  # before the deadline check: a landing that ran late has landed all the same
        if bound is not None:
            bound.remaining_ns()
        landing_failure = _result_failure(landing, landing=True)
        from coordinator_core.ops.dispatch_emit import returned_halt

        # A research stage-gate halt is classified as `halted` below, not raised as a driver failure.
        stage_halted = returned_halt.research_stage_halt(
            result, returned_halt.research_run_id(record.get('run_id'), record.get('script_path')))
        failure = landing_failure if stage_halted else _result_failure(result) or landing_failure
        awaiting = failure is None and bool(peer_delivery.pending_deliveries(result))
        stop = intended_stop.classify(result) if (failure and landing_failure is None) or awaiting else None
        refused_close = None
        if failure and landing_failure is None and stop is None and failure.startswith('research.close refused'):
            refused_close = fire.classify_returned_segment_halts(record, result)
            if refused_close is not None and refused_close[0] != 'halted':
                refused_close = None
        if stop is not None:
            record.update(outcome=stop[0], outcome_basis=stop[1], stop_kind=stop[2], driver_exit_code=0, exit_code=0)
            if failure:
                record['stop_detail'] = failure
            else:
                opened = peer_delivery.open_record(result)
                if opened is not None:
                    record['peer_delivery'] = opened
                    record.update(peer_delivery.settle(record))
        elif refused_close is not None:
            outcome, basis, halts = refused_close
            record.update(outcome=outcome, outcome_basis=basis, segment_halts=halts, driver_exit_code=0,
                          exit_code=1, error=failure)
            _halt_failed_fire(record, result, failure, driven_runs)
        elif failure:
            open_criterion = 'engine criterion is ' + str((landing or {}).get('criterion_status'))
            unverified = _landed_verify_indeterminate(result, landing) if landing_failure in (None, open_criterion) else None
            if unverified is None:
                raise RuntimeError(failure)
            record.update(exit_code=LANDED_VERIFY_INDETERMINATE_EXIT, outcome=LANDED_VERIFY_INDETERMINATE,
                          outcome_basis=f'product landed; verify indeterminate: {unverified}; {failure}')
        else:
            halted = fire.classify_returned_segment_halts(record, result)
            if halted is None:
                record.update(exit_code=0, outcome='clean', outcome_basis='headless workflow returned and terminal action accepted')
            else:
                outcome, basis, halts = halted
                record.update(outcome=outcome, outcome_basis=basis, segment_halts=halts, driver_exit_code=0,
                              exit_code=0 if outcome == 'parked' else 1)
                if outcome == 'halted':
                    _halt_failed_fire(record, result, basis, driven_runs)
    except Exception as exc:
        record.update(exit_code=1, outcome='failed', error=f'{type(exc).__name__}: {exc}', outcome_basis='headless executor error')
        _stamp_backend_halt(record, exc)
        if record.get('halt_reason'):
            record['outcome_basis'] = f"worker backend {record['halt_backend']} stopped: {record['halt_reason']}"
        journal({'type': 'failed', 'error': record['error']})
        if cancelled:
            # The cancelled marker is the run's halt; a failed-fire halt would overwrite it.
            record['error'] = cancelled[0]
        else:
            _halt_failed_fire(record, result, record['error'], driven_runs)
    except BaseException as exc:
        record.update(exit_code=1, outcome='failed', error=f'owner exited: {type(exc).__name__}',
                      outcome_basis='headless owner exited before a terminal record')
        if not cancelled:
            _halt_failed_fire(record, result, record['error'], driven_runs)
        try:
            ledger.close()
            try:
                publish_budget()
            finally:
                checkpoint()
        except Exception:  # noqa: BLE001 -- the halt marker is already written; the exit must still propagate
            pass
        raise
    finally:
        if timer:
            timer.cancel()
        if process and process.poll() is None:
            process.kill()
            process.wait()
        if private is not None:
            try:
                private.close()
                record['private_engine_cleanup'] = {'closed': True}
            except Exception as exc:
                record.update(exit_code=1, outcome='failed',
                              error=f'private engine cleanup failed: {type(exc).__name__}: {exc}',
                              outcome_basis='private engine cleanup failed')
                record['private_engine_cleanup'] = {'closed': False, 'error': str(exc)}
                journal({'type': 'private-engine-cleanup-failed', 'error': str(exc)})
    ledger.close()
    publish_budget()
    record.update(state='exited', ended_at=time.time(), status_checked_at=time.time(),
                  _annotation_version=fire._ANNOTATION_VERSION)
    record['notify_owner_released'] = True
    _release_admission(record)
    checkpoint()
    _write_driver_receipt(record_path, record, os.getpid(), record['exit_code'])
    journal({'type': 'completed', 'exit_code': record['exit_code']})
    _refresh_owner_terminal(record_path, record)
    if record.get('outcome') == 'failed' and record.get('run_id'):
        # A killed or crashed runtime never reaches the script's halt finaliser, so a `resumed` marker would
        # outlive its fire and hide the run from every halted-only lookup (a refire then mints a fresh run).
        try:
            from coordinator_core.ops.dispatch_emit.halted_run import rehalt_if_resumer_dead

            rehalt_if_resumer_dead(Path(record['repo_root']), record['run_id'], record.get('error') or 'fire failed')
        except Exception as exc:  # noqa: BLE001 -- the fire record is the truth; the hook-side re-halt covers a miss
            journal({'type': 'rehalt-failed', 'error': f'{type(exc).__name__}: {exc}'})
    if record.get('notify_to'):
        try:
            record.update(_notify(record_path, record))
        except Exception as exc:
            record['notify_error'] = f'{type(exc).__name__}: {exc}'
    return record


if __name__ == '__main__':
    from coordinator_core.spawn_policy import windowless  # console-less root: every child spawns hidden

    windowless.install()
    parser = argparse.ArgumentParser(__doc__)
    parser.add_argument('--record', type=Path, required=True)
    options = parser.parse_args()
    sys.exit(_run_owner(options.record))
