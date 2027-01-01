"""codex_runner.workflow -- generic prompt/schema execution for Workflow stages.

The Codex launcher and subscription guard are shared with codex_runner. Explicit
Workflow tiers use the shared provider catalogue; no model option means the native
configured default. Caller identity is lineage, never a child's own session ID.
"""
from __future__ import annotations

from collections.abc import Iterable
from contextlib import nullcontext
import json
import hashlib
import stat
import math
import os
import sqlite3
import re
import shutil
import subprocess
import sys
from contextlib import ExitStack, contextmanager
import tempfile
import time
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import jsonschema

from coordinator_core.agent_pipe.start_context import (agy_omits_mcp, depth_reduction, depth_reduction_env,
                                                       muse_isolation, profile_for, reduction, reduction_env,
                                                       vibe_omits_mcp)
from coordinator_core.claude_plugin_flags import registered_plugin_flags
from coordinator_core.ops.workflow_fire.worker_scope import resolve_worker_scope
from coordinator_core.codex_runner import transcript_record
from coordinator_core.session import worker_pointers
from coordinator_core.codex_runner.agy import AgyUnavailable, resolve_agy
from coordinator_core.codex_runner.agy_spawn_env import AgyHomeContext, cleanup_agy_child, safe_shape_reason, shape_agy_child
from coordinator_core.codex_runner.grok import GrokUnavailable, resolve_grok
from coordinator_core.codex_runner.capture_provider import captured_usage, spawn_collector
from coordinator_core.codex_runner.usage_index import IndexNeedsPreparation, open_usage_index
from coordinator_core.codex_runner.codex_spawn_env import (
    projection_receipt, shape_codex_child, writeback_codex_auth)
from coordinator_core.codex_runner.resolve import (
    codex_family_stage_argv, darwin_observed_exec, preflight_auth, resolve_codex, resolve_native_cli,
)
from coordinator_core.codex_runner.sandbox_preflight import (
    SandboxSetupRefused,
)
from coordinator_core.codex_runner.review import (
    CREDENTIAL_CONTEXT_ENV,
    CREDENTIAL_CONTEXT_ENV_WINDOWS,
    USER_PROFILE_ENV,
    _unattended_env,
)
from coordinator_core import tenant_priority
from coordinator_core.bash_guards import _heavy_command_class as capacity
from coordinator_core.group_em import admission_post, slot_grant, slot_wait
from coordinator_core.agent_pipe.agy import family_stage_argv
from coordinator_core.agent_pipe.mistral import MistralAdapter
from coordinator_core.agent_pipe.model_tiers import (
    AGY_EFFORTS, CLAUDE_ALIASES, CLAUDE_EFFORTS, FALLBACK_TIER, GROK_EFFORTS, MISTRAL_ROLE_EFFORTS,
    MUSE_EFFORTS, TIER_NUMBERS, ZAI_GLM_REASONING_LEVELS, ModelSlotBlocked, agent_tiers, effort_for_role, resolve,
    served_mistral_model,
)
from coordinator_core.ops.workflow_fire import budget_ledger
from coordinator_core.ops.workflow_fire.receipt import FIRE_TOKEN_ENV, carry_fire_token
from coordinator_core.ops.workflow_fire.headless_agents import (AgentPolicyDenied, em_permission_mode, fill_omitted_nullable,
                                                               policy_denial, unwrap_rpc_envelope, _first_json_value, clamp_max_length,
                                                               _persona_source, _routed_agent_type, _claude_envelope,
                                                               _CLAUDE_STREAM, _EM_PERMISSION_MODES)
from coordinator_core.ops.workflow_fire.worker_preamble import with_worker_preamble
from coordinator_core._settings_home import settings_home, settings_home_basename, settings_home_child_env
from coordinator_core.ambient_tool_path import augmented_path
from coordinator_core.locked_write import LockTimeout, held_lock

DEFAULT_AGENT_PEAK_GIB = 1.0
_OWN_IDENTITY_ENV = (
    "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "COORDINATOR_AGENT_SESSION",
    "COORDINATOR_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID",
    "COORDINATOR_AGENT_MODEL", "COORDINATOR_AGENT_VENDOR", "COORDINATOR_AGENT_PROVIDER",
)


class AgentFailed(RuntimeError):
    """The worker failed, timed out, or returned data outside its schema."""


class StructuredReplyInvalid(AgentFailed):
    """A schema-bound reply stayed unparseable after local repair and one re-ask; the raw reply is on disk."""

    cause = "structured_reply_invalid"


class StructuredReplyAmbiguous(StructuredReplyInvalid):
    """A reply holds a complete JSON object and a second one in its trailing text; neither is chosen."""

    cause = "structured_reply_ambiguous"


class StageStalled(AgentFailed):
    """A Codex child's stdout and stderr stayed silent past the stall window."""


STALL_WINDOW_S = 900.0
_STALL_BACKOFF_BASE_S = 5.0
_STALL_BACKOFF_CEILING_S = 120.0
_STALL_POLL_S = 1.0
_AGY_STARTUP_LOCK = "agy-worker-mcp-cache-startup"
_AGY_STARTUP_LOCK_WAIT_S = 30.0
_AGY_STARTUP_SETTLE_S = 2.0


def _enter_agy_startup_gate(stack: ExitStack, backend: str) -> None:
    """Take the cross-process agy startup lock; a lock not taken in time is skipped, never a refusal."""
    if backend != "agy":
        return
    try:
        stack.enter_context(held_lock(settings_home() / _AGY_STARTUP_LOCK, timeout=_AGY_STARTUP_LOCK_WAIT_S,
                                      holder_label="agy-worker-startup"))
    except LockTimeout:
        return


def _agy_startup_settle(proc: subprocess.Popen, backend: str) -> None:
    """Wait out agy's MCP cache load, or the child's exit, while the startup gate is held."""
    if backend != "agy":
        return
    try:
        proc.wait(timeout=_AGY_STARTUP_SETTLE_S)
    except subprocess.TimeoutExpired:
        pass


def _stream_bytes(*handles) -> int:
    return sum(os.fstat(h.fileno()).st_size for h in handles)


def _kill_descendants(pid: int) -> None:
    """Kill every descendant of `pid`; the child itself is killed by the caller's cleanup."""
    import psutil

    for child in psutil.Process(pid).children(recursive=True):
        try:
            child.kill()
        except psutil.Error:
            pass


def _codex_schema(schema: Any) -> Any:
    """Return the unchanged schema only when it already fits native strict output.

    Open maps and optional members are Workflow semantics, not adapter defaults.
    Never close a map or require an optional member just to satisfy the CLI.
    Unsupported schemas use prompt-constrained JSON and original local validation.
    """
    allowed = {"type", "properties", "required", "additionalProperties", "items",
               "enum", "const", "description", "title", "anyOf"}

    def supported(node: Any) -> bool:
        if not isinstance(node, dict) or not set(node).issubset(allowed):
            return False
        types = node.get("type")
        types = set(types) if isinstance(types, list) else {types} if isinstance(types, str) else set()
        if "object" in types or "properties" in node:
            properties = node.get("properties")
            if not isinstance(properties, dict) or node.get("additionalProperties") is not False:
                return False
            if set(node.get("required", [])) != set(properties):
                return False
            if not all(supported(value) for value in properties.values()):
                return False
        if "array" in types and ("items" not in node or not supported(node["items"])):
            return False
        if "anyOf" in node:
            alternatives = node["anyOf"]
            if not isinstance(alternatives, list) or not alternatives or not all(map(supported, alternatives)):
                return False
        elif not types:
            return False
        return True

    return schema if isinstance(schema, dict) and schema.get("type") == "object" and supported(schema) else None


def _environment() -> dict[str, str]:
    # Do not inherit API-key opt-ins, parent session identity or Claude nesting.
    source = dict(os.environ)
    source.pop("CODEX_RUNNER_ALLOW_API_KEY", None)
    source.pop("OPENAI_API_KEY", None)
    source.pop("CODEX_API_KEY", None)
    env = _unattended_env(source, requested=False)
    # Only the headless-em-launch session holds the EM token; a worker child never does.
    env.pop("COORDINATOR_ALLOW_HEADLESS_EM_TOKEN", None)
    # The shared provider helper preserves caller identity for ordinary helper
    # subprocesses. A fresh native agent is a new session, so scrub AFTER that
    # helper (it can reinsert the bound caller even when its input was scrubbed).
    for key in _OWN_IDENTITY_ENV:
        env.pop(key, None)
    if source.get("COORDINATOR_PARENT_SESSION_ID"):
        env["COORDINATOR_PARENT_SESSION_ID"] = source["COORDINATOR_PARENT_SESSION_ID"]
    if source.get(FIRE_TOKEN_ENV):
        env[FIRE_TOKEN_ENV] = source[FIRE_TOKEN_ENV]
    # Reach a live engine, never start one: warmth stays on (an inherited WARM=0
    # is dropped) while both autostart gates are pinned off.
    env.pop('COORDINATOR_WARM', None)
    env['COORDINATOR_WARM_LISTENER_AUTOSTART'] = '0'
    env['COORDINATOR_WARM_SERVER_AUTOSTART'] = '0'
    # Native operation doors validate this stamped build using their normal
    # bootstrap ladder; never silently dispatch back into another live clone.
    from coordinator_core.warm.engine_root import current_engine_clone
    env['COORDINATOR_ENGINE_ROOT'] = str(current_engine_clone())
    # The native door uses its own override ahead of the installed sidecar.
    env['COORDINATOR_DOOR_ENGINE_ROOT'] = env['COORDINATOR_ENGINE_ROOT']
    # Native tools/hooks need these Windows and coordinator runtime locations.
    for key in ("TEMP", "TMP", "COMSPEC", "PATHEXT", "SYSTEMROOT", "MACHINE_LOCAL_REGISTRY_DIR",
                "COORDINATOR_PERMISSION_MODE",
                *USER_PROFILE_ENV, *CREDENTIAL_CONTEXT_ENV, *CREDENTIAL_CONTEXT_ENV_WINDOWS):
        if source.get(key):
            env[key] = source[key]
    raw_home = source.get("COORDINATOR_SETTINGS_HOME") or env.get("COORDINATOR_SETTINGS_HOME")
    if raw_home:
        env["COORDINATOR_SETTINGS_HOME"] = settings_home_child_env(
            {"COORDINATOR_SETTINGS_HOME": raw_home})["COORDINATOR_SETTINGS_HOME"]
    return env


def _worker_key(run_id, request_id) -> tuple[str, str] | None:
    """The (run, row) key a worker's attribution and refusal records share, else None."""
    if run_id is None or request_id is None or isinstance(run_id, bool) or isinstance(request_id, bool):
        return None
    from coordinator_core.codex_runner import worker_attribution

    try:
        return (worker_attribution._slug(str(run_id), "run_id"), worker_attribution._slug(str(request_id), "row_id"))
    except worker_attribution.WorkerRecordRefusal:
        return None


def _worker_send_refusal(backend: str, env: dict[str, str]) -> str | None:
    """The halt text carrying the worker's recorded send refusal, else None."""
    from coordinator_core.codex_runner import worker_attribution

    run, row = env.get(worker_attribution.RUN_ENV), env.get(worker_attribution.ROW_ENV)
    if not run or not row:
        return None
    try:
        text = worker_attribution.read_refusal(run, row)
    except worker_attribution.WorkerRecordRefusal:
        return None
    return f"{backend} worker send refused: {text}" if text else None


def _register_worker_owner(repo_root, thread_id, parent_session_id) -> None:
    """Write the ``em-session-id.txt`` owner back-pointer for the worker's thread under the session hub.

    Both the hyphenated and the 32-hex form of the thread id get one, since the worker claims under
    either. An existing back-pointer is kept."""
    from coordinator_core.hooks.track_dispatched_agents import publish_owner_backpointer
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.session import core

    hub = core.sessions_dir(str(main_worktree_root(Path(repo_root))))
    if not hub or not isinstance(parent_session_id, str) or not parent_session_id.strip():
        return
    thread = uuid.UUID(str(thread_id))
    for name in (str(thread), thread.hex):
        agent_dir = Path(hub) / ".agents" / name
        agent_dir.mkdir(parents=True, exist_ok=True)
        publish_owner_backpointer(agent_dir / "em-session-id.txt", parent_session_id.strip())


def _record_worker_attribution(env, proc, parent_session_id, artifact_dir, thread_id=None, repo_root=None) -> None:
    """Write the (run, row) attribution record for a spawned worker; thread_id fills in once observed,
    and with ``repo_root`` the worker's thread is then registered as owned by ``parent_session_id``.

    A failed write leaves worker-attribution-error.txt in the artifact dir and never halts the worker."""
    from coordinator_core.codex_runner import worker_attribution

    run, row = env.get(worker_attribution.RUN_ENV), env.get(worker_attribution.ROW_ENV)
    if not run or not row:
        return
    try:
        try:
            worker_sid = os.getsid(proc.pid)
        except (AttributeError, OSError):
            worker_sid = None
        if thread_id is None:
            worker_attribution.clear_refusal(run, row)
        worker_attribution.write_attribution(
            thread_id, run, row, parent_session_id, pid=proc.pid, sid=worker_sid, run_dir=artifact_dir)
        if thread_id and repo_root is not None:
            _register_worker_owner(repo_root, thread_id, parent_session_id)
    except (worker_attribution.WorkerRecordRefusal, LockTimeout, OSError, ValueError) as exc:
        try:
            (Path(artifact_dir) / "worker-attribution-error.txt").write_text(str(exc), encoding="utf-8")
        except OSError:
            pass


def _cleanup(function, *args, **kwargs) -> None:
    try:
        function(*args, **kwargs)
    except Exception:
        # Run every cleanup leg, preserving the worker's primary failure.
        pass


def _protected_observer_path(repo_root: Path, artifact_dir: Path) -> None:
    """Only broker-private metadata can carry identity observation evidence."""
    root, artifacts = Path(repo_root).absolute(), Path(artifact_dir).absolute()
    if '..' in root.parts or '..' in artifacts.parts:
        raise AgentFailed('native identity observation rejects parent traversal')
    git = root / '.git'
    if not artifacts.is_relative_to(git) or artifacts == git:
        raise AgentFailed('native identity observation requires protected repo .git artifacts')
    for path in [*reversed(artifacts.parents), artifacts]:
        try:
            info = path.lstat()
        except FileNotFoundError:
            # run_agent creates missing artifact descendants after this check.
            if path.is_relative_to(git) and path != git:
                continue
            raise AgentFailed(f'native identity observation missing ancestor: {path}')
        if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
                or getattr(info, 'st_file_attributes', 0) & 0x400):
            raise AgentFailed(f'native identity observation unsafe ancestor: {path}')
    if artifacts.resolve() != artifacts:
        raise AgentFailed('native identity observation artifacts redirect')


def _private_plain_path(value, *, directory: bool) -> Path:
    if not isinstance(value, (str, Path)):
        raise AgentFailed('private CLI requires explicit canonical paths')
    path = Path(value)
    if not path.is_absolute() or '..' in path.parts:
        raise AgentFailed('private CLI path must be absolute without traversal')
    try:
        for item in [*reversed(path.parents), path]:
            info = item.lstat()
            expected_directory = item != path or directory
            if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
                    or (not stat.S_ISDIR(info.st_mode) if expected_directory else not stat.S_ISREG(info.st_mode))):
                raise AgentFailed(f'private CLI unsafe path: {item}')
        if path.resolve() != path:
            raise AgentFailed('private CLI path is not canonical')
    except OSError as exc:
        raise AgentFailed(f'private CLI path unavailable: {path}: {exc}') from exc
    return path


def _private_json(path: Path, limit: int) -> dict:
    _private_plain_path(path, directory=False)
    try:
        with path.open('rb') as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise AgentFailed('private CLI metadata exceeds bounded size')
        value = json.loads(data)
    except (OSError, ValueError) as exc:
        raise AgentFailed(f'private CLI metadata unavailable: {exc}') from exc
    if not isinstance(value, dict):
        raise AgentFailed('private CLI metadata must be an object')
    return value


def _private_cli_settings(private_cli, *, repo_root, artifact_dir, parent_session_id, fire_id, request_id):
    """Validate an owner-supplied binding; model options never select this path."""
    import psutil
    keys = {'env', 'private_bin', 'allowed_cli', 'fire_id', 'request_id', 'bindings_path'}
    if not isinstance(private_cli, dict) or set(private_cli) != keys:
        raise AgentFailed('private CLI owner contract keys differ')
    env = private_cli['env']
    allowed_env = {'COORDINATOR_ENGINE_ROOT', 'COORDINATOR_DOOR_ENGINE_ROOT', 'COORDINATOR_WARM',
                   'COORDINATOR_WARM_LISTENER_AUTOSTART', 'PATH'}
    required_env = allowed_env - {'COORDINATOR_DOOR_ENGINE_ROOT'}
    if (not isinstance(env, dict) or not required_env <= set(env) <= allowed_env
            or any(not isinstance(value, str) or not value or '\x00' in value for value in env.values())
            or env['COORDINATOR_WARM'] != '0' or env['COORDINATOR_WARM_LISTENER_AUTOSTART'] != '0'):
        raise AgentFailed('private CLI environment violates the owner-only whitelist')
    if (not isinstance(fire_id, str) or re.fullmatch('[0-9a-f]{32}', fire_id) is None
            or private_cli['fire_id'] != fire_id
            or isinstance(request_id, bool) or not isinstance(request_id, (str, int)) or request_id == ''
            or type(private_cli['request_id']) is not type(request_id) or private_cli['request_id'] != request_id
            or not isinstance(parent_session_id, str) or not parent_session_id):
        raise AgentFailed('private CLI fire/request/parent does not match trusted caller context')
    private_bin = _private_plain_path(private_cli['private_bin'], directory=True)
    bindings_path = _private_plain_path(private_cli['bindings_path'], directory=False)
    _protected_observer_path(repo_root, private_bin)
    _protected_observer_path(repo_root, artifact_dir)
    if (private_bin.name != 'private-bin' or bindings_path != private_bin.parent / 'worker-bindings.json'
            or not Path(artifact_dir).absolute().is_relative_to(private_bin.parent)):
        raise AgentFailed('private CLI paths do not share this protected fire namespace')
    if env['PATH'].split(os.pathsep)[0] != str(private_bin):
        raise AgentFailed('private CLI PATH must start with its exact private-bin')
    engine = _private_plain_path(env['COORDINATOR_ENGINE_ROOT'], directory=True)
    if env.get('COORDINATOR_DOOR_ENGINE_ROOT', str(engine)) != str(engine):
        raise AgentFailed('private CLI door and engine roots differ')
    sidecar_path = private_bin / 'door.private.json'
    sidecar = _private_json(sidecar_path, 65536)
    sidecar_keys = {'schema_version', 'fire_id', 'engine_root', 'engine_token', 'settings_home', 'repo_root',
                    'bindings_path', 'server_pid', 'server_creation_time_ft', 'source_sha', 'script_sha256'}
    roster = _private_json(bindings_path, 128*1024)
    if set(sidecar) != sidecar_keys or type(sidecar['schema_version']) is not int or sidecar['schema_version'] != 1:
        raise AgentFailed('private CLI ready sidecar schema differs')
    if (type(sidecar['server_pid']) is not int or sidecar['server_pid'] <= 0
            or not isinstance(sidecar['server_creation_time_ft'], str)
            or re.fullmatch('[1-9][0-9]*', sidecar['server_creation_time_ft']) is None):
        raise AgentFailed('private CLI sidecar lacks owned server identity facts')
    _private_plain_path(sidecar['settings_home'], directory=True)
    expected = {'fire_id': fire_id, 'repo_root': str(repo_root), 'engine_root': str(engine)}
    if (any(sidecar.get(k) != v or roster.get(k) != v for k, v in expected.items())
            or sidecar['bindings_path'] != str(bindings_path) or roster.get('private_bin') != str(private_bin)
            or roster.get('parent_session_id') != parent_session_id
            or type(roster.get('schema_version')) is not int or roster['schema_version'] != 1):
        raise AgentFailed('private CLI sidecar/roster differs from trusted fire roots')
    for key, pattern in [('source_sha', '[0-9a-f]{40}'), ('script_sha256', '[0-9a-f]{64}')]:
        value = sidecar[key]
        if not isinstance(value, str) or not re.fullmatch(pattern, value) or roster.get(key) != value:
            raise AgentFailed('private CLI source/script facts differ')
    if not isinstance(sidecar['engine_token'], str) or not sidecar['engine_token'] or roster.get('engine_token') != sidecar['engine_token']:
        raise AgentFailed('private CLI engine token differs')
    owner = roster.get('owner')
    current_birth = psutil.Process(os.getpid()).create_time()
    if (not isinstance(owner, dict) or type(owner.get('pid')) is not int or owner['pid'] != os.getpid()
            or isinstance(owner.get('birth'), bool) or not isinstance(owner.get('birth'), (int, float))
            or not math.isfinite(owner['birth']) or abs(owner['birth']-current_birth) > .000001):
        raise AgentFailed('private CLI roster is not owned by this live supervisor')
    aliases = private_cli['allowed_cli']
    if (not isinstance(aliases, list) or not aliases or len(aliases) > 512
            or any(not isinstance(name, str) or re.fullmatch('[a-z0-9][a-z0-9_-]*', name) is None for name in aliases)
            or len(set(aliases)) != len(aliases)
            or roster.get('allowed_cli') != aliases):
        raise AgentFailed('private CLI alias catalog differs from protected roster')
    expected_hash = roster.get('native_door_sha256')
    if not isinstance(expected_hash, str) or not re.fullmatch('[0-9a-f]{64}', expected_hash):
        raise AgentFailed('private CLI roster has no exact native image digest')
    image_facts = []
    for name in aliases:
        image = _private_plain_path(private_bin / (name + '.exe'), directory=False)
        digest = hashlib.sha256()
        with image.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024*1024), b''):
                digest.update(chunk)
        if digest.hexdigest() != expected_hash:
            raise AgentFailed(f'private CLI alias image digest differs: {name}')
        image_facts.append({'name': name, 'path': str(image), 'sha256': expected_hash})
    audit = {'private_bin': str(private_bin), 'bindings_path': str(bindings_path), 'sidecar_path': str(sidecar_path),
             'fire_id': fire_id, 'request_id': request_id, 'engine_root': str(engine),
             'source_sha': sidecar['source_sha'], 'script_sha256': sidecar['script_sha256'],
             'images': image_facts, 'runtime_verified': False}
    instruction = ('\n\nFor logical coordinator CLI commands, use only the same-basename .exe under '
                   + str(private_bin) + '. Preserve every argument exactly. The read-only private-cli.json '
                   'artifact lists the allowed CLI catalog. Do not use installed absolute .py commands or '
                   'shared forwarding scripts, and do not rewrite arbitrary Python commands.\n')
    return dict(env), instruction, audit


def _child_birth(pid: int) -> float | None:
    """Child create_time, or None when it cannot be read (child already gone)."""
    try:
        import psutil
        return psutil.Process(pid).create_time()
    except Exception:
        return None


def _attempt_recorder(artifact_dir: Path, records: list, attempt: int, ident: tuple[str, str] | None,
                      inner: Callable[[int], None] | None) -> Callable[[int], None]:
    """Spawn callback recording one attempt (index, pid, birth, projection launch_id and generation) into `attempts.json`."""
    def record(pid: int) -> None:
        records.append({"attempt": attempt, "pid": pid, "birth": _child_birth(pid),
                        "launch_id": ident[0] if ident else None, "generation": ident[1] if ident else None})
        (artifact_dir / "attempts.json").write_text(json.dumps(records), encoding="utf-8")
        worker_pointers.write_pointer(artifact_dir, worker_pointers.KIND_PID, pid)
        if inner:
            inner(pid)
    return record


def _record_terminal_receipt(receipt: dict, proc, birth: float | None) -> None:
    """Record the exact codex worker's terminal receipt; never raises, writes nothing without a canonical thread id, birth and int exit."""
    try:
        if receipt.get("backend") != "codex" or birth is None or not isinstance(proc.returncode, int):
            return
        thread = str(uuid.UUID(str(receipt.get("native_thread_id"))))
        from coordinator_core.session import host_session_registry
        host_session_registry.record_terminal_receipt(
            thread, pid=proc.pid, start_epoch=birth, exit_code=proc.returncode)
    except Exception:
        return


def _native_child_facts(proc, repo_root, parent_session_id, fire_id, request_id, expected_argv) -> dict:
    import psutil
    from coordinator_core.session.agent_role import observed_cli_launch
    child = psutil.Process(proc.pid)
    birth, argv = child.create_time(), child.cmdline()
    executable = Path(child.exe()).resolve(strict=True)
    if not expected_argv or not Path(expected_argv[0]).is_absolute():
        raise AgentFailed('native identity observation requires explicit native executable path')
    expected = Path(expected_argv[0]).resolve(strict=True)
    if not executable.samefile(expected):
        raise AgentFailed('native identity executable differs from trusted launcher executable')
    with executable.open("rb") as image:
        executable_sha256 = hashlib.file_digest(image, "sha256").hexdigest()
    if (child.name().lower().removesuffix('.exe') != 'codex'
            or not observed_cli_launch(argv).get('exec_worker')
            or child.ppid() != os.getpid() or proc.poll() is not None
            or psutil.Process(proc.pid).create_time() != birth):
        raise AgentFailed('native identity observation requires own live Codex exec child')
    return {'pid': proc.pid, 'start_epoch': birth, 'argv': argv,
            'exe': str(executable), 'exe_sha256': executable_sha256,
            'repo_root': str(repo_root), 'parent_session_id': parent_session_id,
            'fire_id': fire_id, 'request_id': request_id, 'role': 'workflow-agent',
            'evidence': 'observed-native-exec-thread-event'}


class _NativeThreadObserver:
    """Bounded regular-file observer; does not manufacture lifecycle evidence."""
    def __init__(self, path, facts, callback, abort, *, capture=None, command_started=None):
        self.path, self.facts, self.callback, self.abort = Path(path), facts, callback, abort
        self.capture = capture
        self.command_started = command_started
        self.stop = threading.Event()
        self.error = None
        self.join_attempted = False
        self.session_id = None
        self.thread = threading.Thread(target=self._watch, daemon=True, name='workflow-native-identity')

    def start(self):
        self.thread.start()

    def _watch(self):
        pending = b''
        total = events = 0
        try:
            if self.capture is None:
                info = self.path.lstat()
                if not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    raise AgentFailed('native identity stdout must be an ordinary regular file')
                source = self.path.open('rb')
            else:
                source = nullcontext(self.capture)
            with source as stream:
                while True:
                    size = 8192 if self.session_id is not None else min(8192, 1024*1024-total)
                    # pread leaves the child's inherited stdout offset untouched.
                    chunk = stream.read(size) if self.capture is None else os.pread(stream.fileno(), size, total)
                    total += len(chunk)
                    pending += chunk
                    while b'\n' in pending:
                        line, pending = pending.split(b'\n', 1)
                        if len(line) > 65536:
                            raise AgentFailed('native identity event exceeds 64KiB')
                        if not line.strip():
                            continue
                        events += 1
                        event = json.loads(line)
                        if not isinstance(event, dict):
                            raise AgentFailed('native identity event must be an object')
                        if event.get('type') == 'thread.started':
                            sid = event.get('thread_id')
                            if not isinstance(sid, str) or str(uuid.UUID(sid)) != sid:
                                raise AgentFailed('native identity event UUID is not canonical')
                            if self.session_id is not None and sid != self.session_id:
                                raise AgentFailed('conflicting native identity event UUIDs')
                            if self.session_id is None:
                                self.session_id = sid
                                self.callback({**self.facts, 'session_id': sid})
                        if self.command_started is not None and event.get('type') == 'item.started':
                            item = event.get('item')
                            if (isinstance(item, dict) and item.get('type') == 'command_execution'
                                    and self.session_id is not None):
                                self.command_started(self.session_id, item.get('command'))
                        if events >= 100 and self.session_id is None:
                            raise AgentFailed('native identity event budget exhausted')
                    if len(pending) > 65536:
                        raise AgentFailed('native identity event exceeds 64KiB')
                    if total >= 1024*1024 and self.session_id is None:
                        raise AgentFailed('native identity byte budget exhausted')
                    if not chunk:
                        if self.stop.is_set():
                            if self.session_id is None:
                                raise AgentFailed('native identity thread event missing')
                            return
                        self.stop.wait(.02)
        except BaseException as exc:
            self.error = exc
            _cleanup(self.abort)

    def finish(self):
        self.stop.set()
        self.join_attempted = True
        self.thread.join(timeout=2)
        if self.thread.is_alive():
            raise AgentFailed('native identity callback/observer did not stop within 2s')
        if self.error is not None:
            raise AgentFailed(f'native identity observation failed: {self.error}') from self.error


def _verifier_setup(backend, agent_type):
    """Extra child setup for the sandboxed macOS Codex verifier, else None."""
    if not (sys.platform == "darwin" and backend == "codex" and agent_type == "coordinator:test-runner"
            and os.environ.get("COORDINATOR_CODEX_WORKER_POLICY_FILE")):
        return None

    def prepare_verifier() -> None:
        # Seatbelt denies nice() inside the verifier. Its capped children must inherit nice 19.
        os.setpriority(os.PRIO_PROCESS, 0, 19)

    return prepare_verifier


def _run_admitted(argv, prompt, *, env, repo_root, artifact_dir, backend,
                  options, parent_session_id, timeout_s, on_spawn, stdout, stderr,
                  request_id=None, fire_id=None, on_native_thread=None, stall_window_s=None, on_native_command=None, usage_owner_session_id=None,
                  usage_run_id=None, usage_meter=None) -> subprocess.Popen:
    """Reserve checked memory for this worker until its actual child exits.

    A stall_window_s kills the child with StageStalled once its stdout and stderr
    have not grown for that long. A usage_meter is told of each process as it
    starts and given its reported output tokens (None when unknown) as it ends."""
    deadline = time.monotonic() + timeout_s

    def remaining() -> float:
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise AgentFailed(f"{backend} agent timed out after {timeout_s}s (deadline exhausted during admission or execution)")
        return budget

    sid = parent_session_id if parent_session_id is not None else (
        os.environ.get("COORDINATOR_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    )
    if not isinstance(sid, str) or not sid.strip():
        raise AgentFailed("Workflow agent admission requires the real parent session ID")
    peak_mb = admission_post.valid_peak_mb(options.get("declaredPeakMb", DEFAULT_AGENT_PEAK_GIB * 1024))
    if not peak_mb:
        raise AgentFailed("declaredPeakMb must be a positive finite memory declaration")
    stable_key = f"{backend}-workflow"
    # Parallel broker threads have the same supervisor PID. A shared key would
    # let one sibling END release another's reservation, so reserve uniquely.
    key = f"{stable_key}-{uuid.uuid4().hex[:16]}"
    supervisor_pid = os.getpid()
    try:
        host = capacity._load_box_memory_host()
        measured = host.read_recorded_peak(host.admission_file(), stable_key)
        if measured is not None and (not math.isfinite(measured) or measured <= 0):
            raise ValueError("invalid recorded Workflow peak")
        default_peak = max(peak_mb / 1024, measured or 0)
        admitted = capacity.admit_before_spawn(
            key, default_peak, host=host, register_pid=supervisor_pid, session_id=sid,
            wait_kw={"timeout_s": min(remaining(), slot_wait.SLOT_WAIT_TIMEOUT_S)},
        )
    except Exception as exc:
        raise AgentFailed(f"Workflow memory admission unavailable: {type(exc).__name__}: {exc}") from exc
    if not admitted.admitted:
        _cleanup(capacity.release_spawn, key, supervisor_pid, host=host)
        raise AgentFailed(f"Workflow memory admission refused: {admitted.reason}")
    proc = None
    observer = None
    observed_output = None
    watchdog = None
    try:
        remaining()
        actual_peak_mb = admitted.peak_gib * 1024
        grant_record = None
        if actual_peak_mb > slot_wait.SLOT_THRESHOLD_MB:
            if not slot_grant.check_slot_grant(sid, key, peak_mb=actual_peak_mb)[0]:
                granted = slot_wait.request_and_wait(
                    sid, key, actual_peak_mb, timeout_s=min(remaining(), slot_wait.SLOT_WAIT_TIMEOUT_S)
                )
                if not granted.get("admitted"):
                    raise AgentFailed(f"Workflow slot admission refused: {granted.get('reason', 'unknown')}")
            # A grant can expire or cover less than the recorded memory peak.
            final_granted, grant_record = slot_grant.check_slot_grant(sid, key, peak_mb=actual_peak_mb)
            if not final_granted:
                raise AgentFailed("Workflow requires a live Group EM grant covering its recorded peak")
        (artifact_dir / "admission.json").write_text(json.dumps({
            "session_id": sid, "run": key, "stable_key": stable_key,
            "declared_peak_mb": actual_peak_mb, "supervisor_pid": supervisor_pid,
        }), encoding="utf-8")
        env.pop("COORDINATOR_SESSION_ID", None)
        env["COORDINATOR_PARENT_SESSION_ID"] = sid
        remaining()  # A late grant must never start work after its broker deadline.
        if on_native_thread is not None and sys.platform == 'darwin':
            # The worker-visible archive is never the source of an authenticated UUID.
            git_dir = Path(repo_root) / '.git'
            _protected_observer_path(repo_root, git_dir / 'native-observation')
            observed_output = tempfile.TemporaryFile(dir=git_dir)
            capture = observed_output
        else:
            capture = stdout
        with ExitStack() as startup_gate:
            _enter_agy_startup_gate(startup_gate, backend)
            proc = subprocess.Popen(
                argv, cwd=repo_root, env=env, stdin=subprocess.PIPE,
                stdout=capture, stderr=stderr, shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                **tenant_priority.popen_kwargs(argv, then=_verifier_setup(backend, options.get("agentType"))),
            )
            if usage_meter is not None:
                usage_meter.spawned(key)
            _agy_startup_settle(proc, backend)
        proc.birth_epoch = _child_birth(proc.pid)
        posted = admission_post.post("START", sid, pids=[proc.pid], run=key,
                                     declared_peak_mb=actual_peak_mb,
                                     slot_id=(grant_record or {}).get("slot_id"))
        admission_post.record_undelivered(artifact_dir, {"phase": "START", **posted})
        if on_spawn:
            on_spawn(proc.pid)
        _record_worker_attribution(env, proc, sid, artifact_dir)
        if on_native_thread is not None:
            facts = _native_child_facts(proc, repo_root, sid, fire_id, request_id, argv)
            caller_native_thread = on_native_thread

            def _on_thread_observed(event, _proc=proc, _sid=sid) -> None:
                caller_native_thread(event)
                _record_worker_attribution(env, _proc, _sid, artifact_dir, thread_id=event.get('session_id'),
                                           repo_root=repo_root)

            observer = _NativeThreadObserver(artifact_dir / 'stdout.jsonl', facts, _on_thread_observed, proc.kill,
                                             capture=observed_output, command_started=on_native_command)
            observer.start()
        stalled = threading.Event()
        watchdog_done = threading.Event()
        if stall_window_s is not None:
            def _watch() -> None:
                seen, last_growth = -1, time.monotonic()
                while not watchdog_done.wait(_STALL_POLL_S):
                    try:
                        size = _stream_bytes(capture, stderr)
                    except OSError:
                        return
                    if size != seen:
                        seen, last_growth = size, time.monotonic()
                    elif time.monotonic() - last_growth >= stall_window_s:
                        stalled.set()
                        _cleanup(_kill_descendants, proc.pid)
                        _cleanup(proc.kill)
                        return
            threading.Thread(target=_watch, name="stage-stall-watchdog", daemon=True).start()
        try:
            proc.communicate(prompt.encode("utf-8"), timeout=remaining())
        finally:
            watchdog_done.set()
        if stalled.is_set():
            raise StageStalled(f"{backend} stage silent for {stall_window_s}s; killed")
        if observer is not None:
            observer.finish()
        return proc
    except BaseException:
        if proc is not None:
            _cleanup(proc.kill)
            _cleanup(proc.communicate)
        raise
    finally:
        if watchdog is not None:
            watchdog.stop.set()
        if observer is not None:
            observer.stop.set()
            if not observer.join_attempted:
                observer.join_attempted = True
                observer.thread.join(timeout=2)
        try:
            if observed_output is not None:
                with observed_output:
                    observed_output.seek(0)
                    stdout.seek(0)
                    shutil.copyfileobj(observed_output, stdout)
                    stdout.truncate()
                    stdout.flush()
        finally:
            if proc is not None:
                spent, unknown_reason = None, None
                try:
                    saved = _save_process(
                        artifact_dir, proc, backend, options,
                        argv[argv.index("--model") + 1] if "--model" in argv else None,
                        broker_root_session_id=sid, broker_request_id=request_id, broker_fire_id=fire_id,
                        usage_owner_session_id=usage_owner_session_id, run_id=usage_run_id,
                        pending_capture=backend == 'codex' and bool(os.environ.get('COORDINATOR_PROVIDER_EVIDENCE_DIR')))
                    if usage_meter is not None:
                        spent = budget_ledger.output_tokens(saved)
                except Exception as exc:
                    # The receipt is an observation; the worker's own outcome stays primary.
                    unknown_reason = f"process receipt failed: {type(exc).__name__}: {exc}"
                if usage_meter is not None:
                    _cleanup(usage_meter.settled, key, spent, unknown_reason)
                _cleanup(admission_post.post, "END", sid, pids=[proc.pid], run=key)
            _cleanup(capacity.release_spawn, key, supervisor_pid, host=host)


@contextmanager
def _provider_stream(env, backend, repo, stderr, fire_id, request_id, attempt, on_spawn):
    destination = os.environ.get("COORDINATOR_PROVIDER_EVIDENCE_DIR")
    if backend != "codex" or not destination:
        yield env, stderr, on_spawn, None
        return
    root = Path(destination)
    if not root.is_absolute() or not root.is_dir() or root.resolve().is_relative_to(repo):
        raise AgentFailed("Provider evidence requires an existing host directory outside the worker checkout")
    folder = Path(stderr.name).parent
    stage = folder.name if folder.parent.name == "agents" else f"{folder.parent.name}/{folder.name}"
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer, tempfile.NamedTemporaryFile(
        dir=root, prefix="worker-", suffix=".jsonl", delete=False
    ) as evidence:
        collector = None
        identity = {}

        def start_collector(pid):
            nonlocal collector
            identity.update(fire_id=fire_id, stage=stage, pid=pid)
            header = dict(identity, type="worker.capture", request_id=request_id, attempt=attempt,
                          usage_home=env.get("CODEX_HOME"), artifact_dir=str(folder))
            evidence.write((json.dumps(header) + "\n").encode())
            evidence.flush()
            collector = spawn_collector(identity, reader, evidence)
            if on_spawn:
                on_spawn(pid)

        try:
            yield dict(env, RUST_LOG="tungstenite::protocol=trace,codex_api::sse::responses=trace"), writer, start_collector, Path(evidence.name)
        finally:
            writer.close()
            if collector is not None:
                try:
                    collector.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    collector.terminate()
                    collector.wait()
                evidence.write((json.dumps(dict(identity, type="worker.capture_end", collector_exit=collector.returncode)) + "\n").encode())


def _strip_persona_frontmatter(text: str) -> str:
    if text.startswith("---"):
        lines = text.splitlines(keepends=True)
        if lines and lines[0].strip() == "---":
            for idx in range(1, len(lines)):
                if lines[idx].strip() == "---":
                    return "".join(lines[idx + 1:]).lstrip("\r\n")
    return text


def _persona(agent_type: str | None) -> str:
    if not agent_type or agent_type == "general-purpose":
        return ""
    if not isinstance(agent_type, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*:[a-z0-9][a-z0-9-]*", agent_type):
        raise AgentFailed(f"unsupported agentType: {agent_type!r}")
    if not agent_type.startswith("coordinator:"):
        # A domain persona (e.g. game-dev:staff-game-dev) is an installed plugin agent, not a content-root one.
        from coordinator_core.hooks.block_unenumerated_agent_type import plugin_agent_model

        _, found = plugin_agent_model(agent_type)
        if found is not None and found.is_file():
            return _strip_persona_frontmatter(found.read_text(encoding="utf-8"))
        raise AgentFailed(f"agent definition missing: {agent_type}")
    path, root_value = coordinator_agent_definition(agent_type)
    if not root_value:
        raise AgentFailed(f"content root unresolved for {agent_type}")
    if path is None:
        raise AgentFailed(f"agent definition missing: {agent_type}")
    return _strip_persona_frontmatter(path.read_text(encoding="utf-8"))


def coordinator_agent_definition(agent_type: str) -> tuple[Path | None, str]:
    """`(definition path or None, content root value)` for a `coordinator:` agent type: the one lookup the
    runner's `_persona` and the compose-time agent check share, so both answer from the same root."""
    from coordinator_core.content_root import read_content_root

    root_value = read_content_root()
    if not root_value:
        return None, ""
    root = Path(root_value)
    basename = agent_type.split(":", 1)[1] + ".md"
    directories = (root / "coordinator" / "agents", root / "agents")
    from coordinator_core.hooks.block_unenumerated_agent_type import plugin_agent_model

    _, resolved = plugin_agent_model(agent_type)
    candidates = [folder / basename for folder in directories]
    if resolved is not None:
        # Share public plugin lookup without allowing a different installed
        # content root to silently replace this run's validated definitions.
        path = Path(resolved).resolve()
        if path.parent in {folder.resolve() for folder in directories}:
            candidates.insert(0, path)
    return next((path for path in candidates if path.is_file()), None), root_value


_TIER_OF_ALIAS = {alias: number for number, alias in CLAUDE_ALIASES.items()}
_TIER_RESOLVED_BACKENDS = ("codex", "grok", "claude", "agy", "muse", "mistral")
_EXPLICIT_MODEL_KEY = {"codex": "codexModel", "grok": "grokModel", "agy": "agyModel"}


def _tier_of_own_model(family: str, model: str) -> int | None:
    """The tier `family` runs `model` at, the fallback tier when it fills several; None for a model of no tier of the family."""
    tiers = [n for n in TIER_NUMBERS if resolve(family, n) == (n, model)]
    return FALLBACK_TIER if FALLBACK_TIER in tiers else tiers[0] if tiers else None


def _requested_tier(options: dict, family: str) -> int | None:
    """options.tier (an int), else the tier options.model names: a claude-column alias, or `family`'s own model id
    (dispatch.emit writes that one for an EM of the family); None when neither is set."""
    tier = options.get("tier")
    if tier is not None:
        if isinstance(tier, bool) or not isinstance(tier, int):
            raise AgentFailed(f"tier must be an integer tier number, got {tier!r}")
        return tier
    alias = options.get("model")
    if alias is None:
        return None
    name = alias.strip() if isinstance(alias, str) else ""
    tier = _TIER_OF_ALIAS.get(name)
    if tier is None and name:
        tier = _tier_of_own_model(family, name)
    if tier is None:
        raise AgentFailed(f"model must be an explicit known Workflow tier, got {alias!r}")
    return tier


def _muse_sanctioned_tier(options: dict) -> int | None:
    """Pinned tier of an installed agent definition `options.agentType` names; None when unnamed/unknown."""
    agent_type = options.get("agentType")
    if not isinstance(agent_type, str) or not agent_type.strip():
        return None
    return agent_tiers().get(agent_type.strip().rpartition(":")[2])


def _resolve_launch(family: str, options: dict) -> tuple[int | None, str]:
    """(resolved_tier, model) for a codex, grok or claude launch.

    An explicit codexModel or grokModel is the named bypass: resolved_tier is None and the model is
    the id asked for. Otherwise the tier comes from _requested_tier and the model from the numbered
    table via resolve(); an absent tier is the table's fallback tier, a null cell resolves down.
    Muse only: an unnamed request above FALLBACK_TIER reroutes to FALLBACK_TIER (C1 proved the muse
    hook cannot rewrite a spawn's model, so this launch seam is where the reroute takes effect);
    an agentType naming an installed definition keeps that definition's pinned tier instead.
    """
    key = _EXPLICIT_MODEL_KEY.get(family)
    explicit = options.get(key) if key else None
    if explicit is not None:
        if not isinstance(explicit, str) or not explicit.strip():
            raise AgentFailed(f"{key} must be a non-empty native model ID")
        return None, explicit
    try:
        if family == "muse":
            pinned = _muse_sanctioned_tier(options)
            if pinned is not None:
                return resolve(family, pinned)
            requested = _requested_tier(options, family)
            if requested is not None and requested > FALLBACK_TIER:
                return resolve(family, FALLBACK_TIER)
            return resolve(family, requested)
        return resolve(family, _requested_tier(options, family))
    except ModelSlotBlocked as exc:
        raise AgentFailed(str(exc)) from exc


def _resolved_stamp(backend: str, options: dict) -> tuple[int | None, str | None]:
    """The (resolved_tier, resolved_model) a receipt records; (None, None) for a backend the table does not route here."""
    if backend not in _TIER_RESOLVED_BACKENDS:
        return None, None
    try:
        return _resolve_launch(backend, options)
    except AgentFailed:
        return None, None


_AGY_EFFORT_LEVELS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})
_AGY_EFFORT_SUFFIX = re.compile(r"-(" + "|".join(sorted(_AGY_EFFORT_LEVELS)) + r")$")
_AGY_PAREN_EFFORT = re.compile(r"\(([^)]+)\)\s*$")


def _normalize_agy_model(model: str) -> str:
    base = re.sub(r"\s*\([^)]*\)\s*$", "", model).strip().lower().replace(" ", "-")
    # external-constraint: agy 1.6.3 display names drop the 4 these slugs keep; Helium's slug has none.
    return re.sub(r"^gemini-(carbon|neon|hydrogen)$", r"gemini-4-\1", _AGY_EFFORT_SUFFIX.sub("", base))


def _agy_model_effort(model: str | None) -> str | None:
    if not isinstance(model, str) or not model.strip():
        return None
    paren = _AGY_PAREN_EFFORT.search(model)
    if paren:
        cand = paren.group(1).strip().lower()
        if cand in _AGY_EFFORT_LEVELS:
            return cand
    suffix = _AGY_EFFORT_SUFFIX.search(model.strip().lower())
    return suffix.group(1) if suffix else None


def _model_matches(backend: str, resolved: str, observed: str) -> bool:
    """Observed model equals the resolved id; a claude alias also matches the full id that contains it."""
    if observed == resolved:
        return True
    if backend == "grok":
        # external-constraint: the grok CLI reports the build variant it serves (grok-4.5 -> grok-4.5-build).
        return observed.lower().replace("-build", "", 1) == resolved.lower().replace("-build", "", 1)
    if backend == "agy":
        # external-constraint: agy's --log-file and transcript report display/effort forms ('Gemini 4 Neon (Medium)', 'gemini-4-neon-medium').
        return _normalize_agy_model(observed) == _normalize_agy_model(resolved)
    return backend == "claude" and resolved.lower() in observed.lower()


def _halt_on_model_mismatch(receipt: dict) -> None:
    """Raise AgentFailed when the spawn observably ran a model other than the table-resolved one; an unobserved model, or an explicit codexModel/grokModel bypass (resolved_tier None), never halts."""
    resolved, observed = receipt.get("resolved_model"), receipt.get("observed_model")
    if receipt.get("resolved_tier") is None or not resolved or not observed or _model_matches(receipt.get("backend"), resolved, observed):
        return
    raise AgentFailed(
        f"{receipt.get('backend')} agent ran model {observed!r} but the tier table resolved "
        f"{resolved!r} (tier {receipt.get('resolved_tier')})"
    )


def _codex_model(options: dict) -> str:
    return _resolve_launch("codex", options)[1]


def _codex_effort(options: dict, model: str | None, env: dict) -> str | None:
    effort = options.get("effort")
    if effort is None:
        return None
    if not isinstance(effort, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", effort):
        raise AgentFailed("effort must be a non-empty native reasoning effort name")
    home = env.get("CODEX_HOME")
    base = Path(home) if home else Path(env.get("HOME") or env.get("USERPROFILE") or Path.home()) / ".codex"
    try:
        catalog = json.loads((base / "models_cache.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        catalog = None
    models = catalog.get("models", []) if isinstance(catalog, dict) else []
    for row in models if isinstance(models, list) else []:
        if not isinstance(row, dict) or row.get("slug") != model:
            continue
        levels = row.get("supported_reasoning_levels")
        if isinstance(levels, list):
            supported = {item.get("effort") for item in levels if isinstance(item, dict)}
            if supported and effort not in supported:
                raise AgentFailed(f"reasoning effort {effort!r} is unsupported by catalogued model {model!r}")
        break
    # No matching local catalogue means the native CLI remains the authority.
    return effort


def _grok_model(options: dict) -> str:
    """Native Grok id from the numbered tier table, or an explicit grokModel."""
    return _resolve_launch("grok", options)[1]


def _grok_effort(options: dict) -> str | None:
    """Pass a named reasoning effort through. Omitted effort is not invented."""
    effort = options.get("effort")
    if effort is None:
        return None
    if not isinstance(effort, str) or effort not in GROK_EFFORTS:
        raise AgentFailed(
            "effort must be a Grok reasoning effort: none, minimal, low, medium, high, xhigh, max"
        )
    return effort


def _family_event_model(event: dict) -> str | None:
    """Model a grok/agy event reports about itself, from the event or its init/result/session payload."""
    for holder in (event, event.get("init"), event.get("session"), event.get("result"), event.get("step_update"), event.get("payload")):
        if isinstance(holder, dict):
            for name in ("model", "model_id", "modelId"):
                value = holder.get(name)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


_AGY_LOG_MODEL = re.compile(r'selected model override to backend: label="([^"]+)"')


def _grok_envelope(raw: str) -> dict:
    """Normalize Grok's one-shot envelope or its native text chunks and terminal end event."""
    try:
        envelope = json.loads(raw)
    except ValueError:
        envelope = None
    if isinstance(envelope, dict) and envelope.get("type") in (None, "result"):
        return envelope
    chunks = []
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "text" and isinstance(event.get("data"), str):
            chunks.append(event["data"])
        elif kind == "end":
            return {**event, "text": "".join(chunks) if chunks else None}
    raise ValueError(_NO_END_EVENT)


def _grok_envelope_model(raw: str) -> str | None:
    """The modelUsage key with the most calls in Grok's final receipt."""
    try:
        usage = _grok_envelope(raw).get("modelUsage")
    except ValueError:
        return None
    if not isinstance(usage, dict):
        return None
    named = [(name.strip(), row) for name, row in usage.items() if isinstance(name, str) and name.strip()]
    if not named:
        return None
    def calls(item: tuple) -> int:
        count = item[1].get("modelCalls") if isinstance(item[1], dict) else None
        return count if isinstance(count, int) else 0

    return max(named, key=calls)[0]


def _agy_log_model(log: Path) -> str | None:
    """Model label agy's own --log-file reports selecting; its stream-json carries none."""
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = _AGY_LOG_MODEL.findall(text)
    return found[-1].strip() or None if found else None


def _agy_transcript_path(conv_id: str) -> Path:
    app_data = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
    base = (Path(app_data) if app_data
            else Path(os.environ.get("HOME") or os.environ.get("USERPROFILE") or Path.home()) / ".gemini" / "antigravity-cli")
    return base / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"


def _agy_transcript_usage(
    conv_id: str, fallback_model: str, fallback_effort: str, service_tier: str | None,
    flags: dict | None = None,
) -> tuple[list[dict], list[dict], str | None, str | None]:
    usages: list[dict] = []
    observations: list[dict] = []
    last_model: str | None = None
    last_effort: str | None = None
    try:
        raw = _agy_transcript_path(conv_id).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return usages, observations, None, None
    for line in raw.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
            continue
        inp = row.get("input_tokens")
        out = row.get("output_tokens")
        cache_read = row.get("cache_read_tokens", 0)
        cache_write = row.get("cache_creation_tokens", 0)
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (inp, out, cache_read, cache_write)):
            if flags is not None:
                flags["usage_incomplete"] = True
            continue
        u = {
            "input_tokens": inp,
            "output_tokens": out,
            "cache_read_input_tokens": cache_read,
            "cache_creation_input_tokens": cache_write,
        }
        raw_model = row.get("model")
        row_model = raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None
        row_effort = _agy_model_effort(row_model) or (None if fallback_effort == "unknown" else fallback_effort)
        if row_model:
            last_model = row_model
        if row_effort:
            last_effort = row_effort
        step_idx = row.get("step_index")
        usages.append(u)
        observations.append({
            "usage": u,
            "model": row_model or fallback_model,
            "effort": row_effort or fallback_effort,
            "service_tier": service_tier,
            "native_turn_id": f"step:{step_idx}" if isinstance(step_idx, int) and not isinstance(step_idx, bool) else None,
            "native_total_usage": None,
        })
    return usages, observations, last_model, last_effort


def _vibe_export_usage(
    export: Path, fallback_model: str, fallback_effort: str, service_tier: str | None,
) -> tuple[list[dict], list[dict], str | None]:
    """Usage of one vibe stage from its `--output-dir` export.json; counter keys mirror vibe-status-companion `model_usages`.

    input_tokens is the total prompt (cached_input_tokens is its read subset); a counter the export omits is
    never invented, so an export without input/output tokens maps nothing. The export's outcome and error are
    not consulted: a failed run's zero counters map as zero usage, not as unknown.
    """
    try:
        doc = json.loads(export.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return [], [], None
    block = doc.get("usage") if isinstance(doc, dict) else None
    if not isinstance(block, dict):
        return [], [], None
    config = doc.get("config")
    active = config.get("active_model") if isinstance(config, dict) else None
    model = active.strip() if isinstance(active, str) and active.strip() else None
    usage = {
        "input_tokens": block.get("input_tokens"),
        "output_tokens": block.get("output_tokens"),
        "cache_read_input_tokens": block.get("cached_input_tokens", 0),
        "cache_creation_input_tokens": block.get("cache_write_tokens", 0),
    }
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in usage.values()):
        return [], [], model
    observation = {
        "usage": usage, "model": model or fallback_model, "effort": fallback_effort,
        "service_tier": service_tier, "native_turn_id": None, "native_total_usage": None,
    }
    return [usage], [observation], model


def _vibe_export_session(export: Path) -> str | None:
    """The canonical session UUID a vibe export names, else None."""
    try:
        return str(uuid.UUID(json.loads(export.read_text(encoding="utf-8", errors="replace"))["session_id"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _event_provenance(path: Path, backend: str) -> dict:
    """Observe actual CLI output only; requested models and parent IDs are not evidence."""
    result: dict = {
        "native_thread_id": "unknown", "native_turn_id": "unknown",
        "native_total_usage": "unknown", "model": "unknown", "effort": "unknown",
        "usage": "unknown", "observed_turn_usage_total": "unknown", "service_tier": None,
    }
    try:
        if backend == "codex":
            with path.open(encoding="utf-8", errors="replace") as stream:
                lines = (line for chunk in stream for line in chunk.splitlines())
                return _observe_provenance(lines, backend, result.copy())
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    lines = raw.splitlines()
    if backend == "grok":
        result["model"] = _grok_envelope_model(raw) or "unknown"
        # The envelope spans many lines, so the per-line event loop never sees its usage.
        try:
            reported = _grok_envelope(raw).get("usage")
        except ValueError:
            reported = None
        count = reported.get("output_tokens") if isinstance(reported, dict) else None
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            result["envelope_output_tokens"] = count
    elif backend == "agy":
        result["model"] = _agy_log_model(path.with_name(_AGY_LOG_NAME)) or "unknown"
        if result["model"] != "unknown":
            result["effort"] = _agy_model_effort(result["model"]) or "unknown"
    elif backend == "muse":
        result["model"] = _muse_event_model(lines) or "unknown"
    vibe_export = path.with_name(_VIBE_EXPORT_DIR) / _VIBE_EXPORT_FILE if backend == "mistral" else None
    return _observe_provenance(lines, backend, result, vibe_export=vibe_export)


def _observe_provenance(
    lines: Iterable[str], backend: str, result: dict, vibe_export: Path | None = None,
) -> dict:
    usages = []
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if backend in _FAMILY_BACKENDS and result["model"] == "unknown":
            result["model"] = _family_event_model(event) or "unknown"
            if backend == "agy" and result["model"] != "unknown" and result["effort"] == "unknown":
                result["effort"] = _agy_model_effort(result["model"]) or "unknown"
        kind = event.get("type")
        if kind == "thread.started":
            identity = event.get("thread_id")
        elif backend in ("claude",):
            identity = event.get("session_id")
        elif backend == "grok":
            identity = event.get("sessionId") or event.get("session_id")
        elif backend == "agy":
            identity = event.get("conversation_id")
            if not isinstance(identity, str):
                for sub in ("result", "init", "session", "step_update"):
                    holder = event.get(sub)
                    if isinstance(holder, dict) and isinstance(holder.get("conversation_id"), str):
                        identity = holder["conversation_id"]
                        break
        elif backend == "muse":
            stream = event.get("stream")
            identity = stream.get("id") if isinstance(stream, dict) and stream.get("kind") == "session" else None
        else:
            identity = None
        if isinstance(identity, str):
            try:
                result["native_thread_id"] = str(uuid.UUID(identity))
            except ValueError:
                pass
        if kind in ("thread.started", "turn.started", "session.configured", "system"):
            payload = event.get("session") if isinstance(event.get("session"), dict) else event
            for target, names in (("model", ("model",)), ("effort", ("reasoning_effort", "model_reasoning_effort", "effort")),
                                  ("service_tier", ("service_tier",))):
                for name in names:
                    value = payload.get(name)
                    if isinstance(value, str) and value.strip():
                        result[target] = value
                        break
        if (kind == "turn.completed" or backend == "claude" or (backend == "grok" and kind == "usage")) and isinstance(event.get("usage"), dict):
            usages.append(event["usage"])
            result.setdefault("usage_observations", []).append({
                "usage": event["usage"], "model": event.get("model", result["model"]),
                "effort": result["effort"], "service_tier": event.get("service_tier", result["service_tier"]),
                "native_turn_id": event.get("turn_id"), "native_total_usage": event.get("total_token_usage")})
        if backend == "muse" and event.get("payload_type") == "run.usage" and isinstance(event.get("payload"), dict):
            # external-constraint: muse run.usage input_tokens is the total prompt (cached_tokens is its
            # read subset, cache_write is 0, reasoning_tokens is not summed); goal attribution rows never reach here.
            for entry in event["payload"].get("models") or []:
                if not isinstance(entry, dict):
                    result["usage_incomplete"] = True
                    continue
                usage = {"input_tokens": entry.get("input_tokens"), "output_tokens": entry.get("output_tokens"),
                         "cache_read_input_tokens": entry.get("cached_tokens"), "cache_creation_input_tokens": 0}
                if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in usage.values()):
                    result["usage_incomplete"] = True
                    continue
                usages.append(usage)
                result.setdefault("usage_observations", []).append({
                    "usage": usage, "model": entry.get("model") or result["model"],
                    "effort": result["effort"], "service_tier": result["service_tier"],
                    "native_turn_id": None, "native_total_usage": None})
    if backend == "agy" and result["native_thread_id"] != "unknown" and not usages:
        t_usages, t_obs, t_model, t_effort = _agy_transcript_usage(
            result["native_thread_id"], result["model"], result["effort"], result["service_tier"],
            flags=result,
        )
        if t_usages:
            usages.extend(t_usages)
            result.setdefault("usage_observations", []).extend(t_obs)
        if result["model"] == "unknown" and t_model:
            result["model"] = t_model
        if result["effort"] == "unknown" and t_effort:
            result["effort"] = t_effort
    if backend == "mistral" and vibe_export is not None and not usages:
        v_usages, v_obs, v_model = _vibe_export_usage(
            vibe_export, result["model"], result["effort"], result["service_tier"],
        )
        if v_usages:
            usages.extend(v_usages)
            result.setdefault("usage_observations", []).extend(v_obs)
        if result["model"] == "unknown" and v_model:
            result["model"] = v_model
    if backend == "mistral" and vibe_export is not None and result["native_thread_id"] == "unknown":
        # external-constraint: vibe's stream carries no session event the ledger can key on; its export does.
        result["native_thread_id"] = _vibe_export_session(vibe_export) or "unknown"
    if usages:
        # Preserve the event shapes (including cache counters) and sum numeric
        # token counters across completed turns without inventing missing fields.
        totals: dict = {}
        for usage in usages:
            for key, value in usage.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                    totals[key] = totals.get(key, 0) + value
        result["usage"] = totals
        result["observed_turn_usage_total"] = totals
        result["usage_events"] = usages
    return result


def _join_startup_model(receipt: dict) -> None:
    """Bind model-free exec usage to the same worker's native startup observation."""
    if receipt.get('backend') != 'codex':
        return
    try:
        sid = str(uuid.UUID(receipt['native_thread_id']))
        path = settings_home() / 'host-sessions' / 'codex' / f'{sid}.json'
        with path.open('rb') as stream:
            raw = stream.read(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return
        record = json.loads(raw)
        evidence = record.get('session_start_model_evidence', {})
        model = record.get('session_start_model')
        if (record.get('schema_version') != 1 or record.get('provider') != 'codex'
                or record.get('session_id') != sid or record.get('pid') != receipt.get('pid')
                or record.get('parent_session_id') != receipt.get('broker_root_session_id')
                or record.get('role') != 'workflow-agent'
                or evidence.get('source') != 'session_start_payload'
                or evidence.get('session_source') != 'startup'
                or record.get('session_start_model_conflict') is True
                or not isinstance(model, str) or not model.strip() or model == 'unknown'
                or record.get('session_start_model_initial', model) != model):
            return
        observations = receipt.get('usage_observations', [])
        if any(row.get('model') not in (None, 'unknown', model)
               for row in [receipt, *observations]):
            return
        # The process receipt and canonical accounting consumer retain the evidence source.
        receipt['model_evidence'] = {'session_id': sid, 'registry_path': str(path), **evidence}
        if receipt.get('model') in (None, 'unknown'):
            receipt['model'] = model
        for observation in observations:
            if observation.get('model') in (None, 'unknown'):
                observation['model'] = model
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return


def _append_canonical_usage(receipt: dict, *, prepare=False) -> dict:
    """Publish complete observed counters once per broker request under a kernel lock.

    This telemetry cannot change the worker's result. Missing native counters
    remain incomplete, rather than silently becoming zero-priced usage.
    """
    try:
        child = str(uuid.UUID(receipt['native_thread_id']))
        parent = str(uuid.UUID(receipt.get('usage_owner_session_id') or receipt['broker_root_session_id']))
    except (ValueError, TypeError, KeyError, AttributeError):
        return {'status': 'incomplete', 'reason': 'actual child/root UUID unavailable'}
    fire, request = receipt.get('broker_fire_id'), receipt.get('broker_request_id')
    if not isinstance(fire, str) or not fire or isinstance(request, bool) or not isinstance(request, (str, int)) or request == '':
        return {'status': 'incomplete', 'reason': 'stable broker fire/request identity unavailable'}
    backend = receipt.get('backend')
    events = receipt.get('usage_events')
    if backend not in ('codex', 'claude', 'grok', 'agy', 'muse', 'mistral') or not isinstance(events, list) or not events:
        return {'status': 'incomplete', 'reason': 'native usage events unavailable'}
    cached_key, written_key = ('cached_input_tokens', 'cache_write_input_tokens') if backend == 'codex' else (
        'cache_read_input_tokens', 'cache_creation_input_tokens')
    records = []
    stable_request = f'{fire}:{request}'
    observations = receipt.get('usage_observations', [])
    for index, usage in enumerate(events):
        observation = observations[index] if index < len(observations) else receipt
        keys = ('input_tokens', 'output_tokens', cached_key, written_key)
        if not isinstance(usage, dict) or any(
            isinstance(usage.get(key), bool) or not isinstance(usage.get(key), int) or usage[key] < 0
            for key in keys
        ):
            return {'status': 'incomplete', 'reason': 'native usage counters missing or invalid'}
        uncached = usage['input_tokens'] - usage[cached_key] - usage[written_key] if backend in ('codex', 'muse', 'mistral') else usage['input_tokens']
        if uncached < 0:
            return {'status': 'incomplete', 'reason': 'native cache count exceeds input'}
        totals = {'input_tokens': uncached, 'output_tokens': usage['output_tokens'],
                  'cache_read_input_tokens': usage[cached_key], 'cache_creation_input_tokens': usage[written_key]}
        if backend == 'codex' and 'ttl_12h_tokens' in usage:
            long_writes = usage['ttl_12h_tokens']
            if type(long_writes) is not int or not 0 <= long_writes <= usage[written_key]:
                return {'status': 'incomplete', 'reason': 'invalid 12h cache write count'}
            totals['ttl_12h_tokens'] = long_writes
        detail = usage.get('cache_creation')
        if backend == 'claude' and isinstance(detail, dict) and 'ephemeral_1h_input_tokens' in detail:
            hour_writes = detail['ephemeral_1h_input_tokens']
            if type(hour_writes) is not int or not 0 <= hour_writes <= usage[written_key]:
                return {'status': 'incomplete', 'reason': 'invalid 1h cache write count'}
            if hour_writes:
                totals['cache_creation'] = {'ephemeral_1h_input_tokens': hour_writes}
        payload = {
            'session_id': child, 'parent_session_id': parent,
            'request_id': observation.get('provider_response_id') or (stable_request if index == 0 else f'{stable_request}:turn:{index}'),
            'provider': backend, 'model': None if observation.get('model') == 'unknown' else observation.get('model'),
            'effort': None if observation.get('effort') == 'unknown' else observation.get('effort'),
            'service_tier': observation.get('service_tier'), 'usage_format': 'coordinator-canonical-v1', 'usage': totals,
        }
        # Codex exec's successful completion reports the thread's lifetime counters.
        # Keep the observation alongside its charge so retries can compare the
        # original counters even after a later request has advanced the thread.
        if backend == 'codex' and observations and len(events) == 1 and not observation.get('provider_response_id'):
            payload['exec_thread_total'] = totals.copy()
        owner_run = receipt.get('run_id')
        if isinstance(owner_run, str) and owner_run:
            from coordinator_core.ops.dispatch_emit.run_close import bare_run_id

            payload['run_id'] = bare_run_id(owner_run)
        if receipt.get('model_evidence'):
            payload['model_evidence'] = receipt['model_evidence']
        # Only native evidence can join canonical and native accounting streams.
        if isinstance(observation.get('native_turn_id'), str) and observation['native_turn_id'] != 'unknown':
            payload['native_turn_id'] = observation['native_turn_id']
        if isinstance(observation.get('native_total_usage'), dict):
            payload['native_total_usage'] = observation['native_total_usage']
        records.append({'type': 'coordinator_usage', 'timestamp': datetime.now(timezone.utc).isoformat(), 'payload': payload})
    try:
        path = (settings_home() / 'state' / 'codex-usage' / f'{parent}.jsonl').resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        if prepare:
            with held_lock(path, timeout=0.05), open_usage_index(path, rebuild=True):
                pass
        with held_lock(path, timeout=0.05):
            with open_usage_index(path) as index:
                latest_child = index.latest(child)
                missing = []
                for event in records:
                    payload = event['payload']
                    prior_payload = index.request(child, payload['request_id'])
                    if prior_payload and payload.get('model_evidence', {}).get('source') == 'provider_terminal_response':
                        if prior_payload.get('model') != payload['model']:
                            raise ValueError('existing provider response has a different served model')
                    original = payload.get('exec_thread_total', payload['usage'])
                    if prior_payload and prior_payload.get('exec_thread_total', prior_payload.get('usage')) != original:
                        raise ValueError('existing request has different counters; legacy aggregate or conflicting replay')
                    if not prior_payload and latest_child is not None and 'exec_thread_total' in payload:
                        previous_total = latest_child.get('exec_thread_total')
                        if not previous_total or original.keys() != previous_total.keys() or any(original[k] < previous_total[k] for k in original):
                            return {'status': 'incomplete', 'reason': 'Codex thread has no comparable previous total'}
                        delta = {k: value - previous_total[k] for k, value in original.items()}
                        if delta.get('ttl_12h_tokens', 0) > delta['cache_creation_input_tokens']:
                            return {'status': 'incomplete', 'reason': '12h writes exceed incremental writes'}
                        payload['usage'] = delta
                    if prior_payload is None:
                        missing.append(event)
                index.append(missing)
        return {'status': 'appended' if missing else 'duplicate', 'path': str(path), 'request_id': stable_request,
                'request_ids': [event['payload']['request_id'] for event in records]}
    except IndexNeedsPreparation as exc:
        return {'status': 'failed', 'reason': str(exc), 'needs_index_preparation': True}
    except Exception as exc:
        return {'status': 'failed', 'reason': f'{type(exc).__name__}: {exc}'}


def _publish_canonical_usage(receipt):
    result = _append_canonical_usage(receipt)
    if result.get('needs_index_preparation'):
        return _append_canonical_usage(receipt, prepare=True)
    return result


def _journal_captured_usage(path, receipt, artifact_dir):
    """Recover reported charges when the worker exited without native usage."""
    try:
        responses = captured_usage(path, receipt, artifact_dir)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "incomplete", "reason": str(exc)}
    observations = []
    events = []
    missing = []
    for uid, response in responses.items():
        counters = response.get("pricing_usage")
        keys = ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")
        if not isinstance(counters, dict) or any(key not in counters for key in keys):
            missing.append(uid)
            continue
        observations.append({"provider_response_id": uid, "model": response.get("model")})
        events.append(counters)
    result = _publish_canonical_usage(dict(receipt, usage_events=events, usage_observations=observations,
                                         model_evidence={"source": "provider_terminal_response"}))
    if missing:
        result.update(status="incomplete", missing_response_ids=missing)
    return result


def _record_execution(parent, fire, request, phase, *, receipt=None) -> None:
    """Persist expected execution and terminal accounting evidence in the parent's journal."""
    try:
        parent = str(uuid.UUID(parent))
        if not isinstance(fire, str) or not fire or isinstance(request, bool) or not isinstance(request, (str, int)):
            return
        payload = {'parent_session_id': parent, 'request_id': f'{fire}:{request}', 'phase': phase}
        if receipt is not None:
            usage = receipt.get('canonical_usage', {})
            payload.update(session_id=receipt.get('native_thread_id'), usage_status=usage.get('status'),
                           usage_request_ids=usage.get('request_ids', []))
        path = (settings_home() / 'state' / 'codex-usage' / f'{parent}.jsonl').resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        with held_lock(path, timeout=0.05):
            event = {'type': 'coordinator_execution', 'payload': payload}
            with ExitStack() as stack:
                try:
                    index = stack.enter_context(open_usage_index(path, rebuild=phase == 'started'))
                except (OSError, ValueError, sqlite3.Error):
                    with path.open('a+b') as stream:
                        if stream.tell():
                            stream.seek(-1, os.SEEK_END)
                            if stream.read(1) != b'\n':
                                return
                        stream.write((json.dumps(event) + '\n').encode('utf-8'))
                        stream.flush()
                        os.fsync(stream.fileno())
                else:
                    index.append([event])
    except Exception:
        return


_FAMILY_BACKENDS = ("grok", "agy", "muse", "mistral")
_AGY_LOG_NAME = "agy.log"
_VIBE_EXPORT_DIR = "vibe-export"
_VIBE_EXPORT_FILE = "export.json"
_AGY_OK = frozenset({"success", "ok", "completed", "done"})
_FENCE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n\s*```\s*$", re.DOTALL)


def _missing_final_closer(text: str) -> str:
    """The one bracket a reply ending in `}` or `]` still owes, else "". Two or more owed reads as a cut-off reply."""
    if not text.rstrip().endswith(("}", "]")):
        return ""
    owed, in_string, escaped = [], False, False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "{[":
            owed.append("}" if char == "{" else "]")
        elif char in "}]" and (not owed or owed.pop() != char):
            return ""
    return owed[0] if len(owed) == 1 and not in_string else ""


def _repair_json_text(text: str):
    """Parse a reply with literal control characters in strings, unescaped inner quotes or its last bracket missing.

    Trap: an inner quote is escaped only where the parser stops with a missing delimiter, one
    quote at a time and bounded, so structure outside strings is never rewritten.
    """
    for _ in range(text.count('"') + 1):
        try:
            return json.loads(text, strict=False)
        except json.JSONDecodeError as exc:
            if not exc.msg.startswith(("Expecting ',' delimiter", "Expecting ':' delimiter")):
                raise
            closer = _missing_final_closer(text) if exc.pos >= len(text.rstrip()) else ""
            if closer:
                return json.loads(text + closer, strict=False)
            quote = text.rfind('"', 0, exc.pos)
            if quote < 0:
                raise
            text = text[:quote] + "\\" + text[quote:]
    raise ValueError("inner-quote repair exhausted")


def _grok_json_candidates(text: str) -> list[dict]:
    """Every JSON object a reply text offers, trailing first: the answer may sit in prose."""
    try:
        return [_trailing_json(text)]
    except ValueError:
        pass
    found, decoder = [], json.JSONDecoder()
    start = text.find("{")
    while start != -1 and len(found) < 8:
        try:
            value, _end = decoder.raw_decode(text, start)
        except ValueError:
            value = None
        if isinstance(value, dict):
            found.append(value)
        start = text.find("{", start + 1)
    return found


def _grok_schema_value(raw: str, text: str, schema: dict):
    """The reply's schema-valid object when a grok stage narrates around it.

    Grok streams text chunks: narration, then the JSON answer, then more narration. The joined
    text is therefore not trailing-JSON, so each text chunk is tried on its own as well as the
    whole receipt; the first object matching `schema` wins. When none matches, the error names
    the schema and quotes the reply tail instead of leaking a bare decoder message.
    """
    candidates = [text, raw]
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "text" and isinstance(event.get("data"), str):
            candidates.append(event["data"])
    for candidate in candidates:
        for value in _grok_json_candidates(candidate):
            try:
                jsonschema.validate(fill_omitted_nullable(unwrap_rpc_envelope(value, schema), schema), schema)
            except (ValueError, jsonschema.ValidationError):
                continue
            return value
    raise ValueError(f"no JSON object matching the schema: {raw.strip()[-400:]}")


def _trailing_json(text: str):
    """Parse a reply that is JSON, a fenced JSON block, or narration ending in a JSON object.

    Raises ValueError (as json.loads does) when no object ends the text.
    """
    stripped = text.strip()
    fence = _FENCE.match(stripped)
    try:
        return json.loads(fence.group(1) if fence else stripped)
    except ValueError as whole_error:
        decoder = json.JSONDecoder()
        start = stripped.find("{")
        while start != -1:
            try:
                value, end = decoder.raw_decode(stripped, start)
            except ValueError:
                value = None
            else:
                if isinstance(value, dict) and not stripped[end:].strip().strip("`").strip():
                    return value
            start = stripped.find("{", start + 1)
        raise whole_error


def _codex_reply_value(text: str) -> tuple[object, str]:
    """Parse a codex structured reply as (value, trailing_text).

    The first complete JSON value wins; text after it is returned for a warning. Trailing text that
    itself holds a complete JSON object makes the choice ambiguous and raises
    StructuredReplyAmbiguous naming both. Any other parse failure raises JSONDecodeError unchanged.
    """
    try:
        return json.loads(text, strict=False), ""
    except json.JSONDecodeError as exc:
        if exc.msg != "Extra data":
            return _first_json_value(text, strict=False, trailing_prose_only=True), ""
        decoder = json.JSONDecoder(strict=False)
        lead = len(text) - len(text.lstrip())
        value, end = decoder.raw_decode(text, lead)
        trailing = text[end:]
        start = trailing.find("{")
        while start != -1:
            try:
                second, _end = decoder.raw_decode(trailing, start)
            except ValueError:
                second = None
            if isinstance(second, dict):
                raise StructuredReplyAmbiguous(
                    f"{StructuredReplyAmbiguous.cause}: reply holds two JSON objects; "
                    f"first={json.dumps(value, ensure_ascii=False)[:200]} "
                    f"second={json.dumps(second, ensure_ascii=False)[:200]}"
                ) from exc
            start = trailing.find("{", start + 1)
        return value, trailing.strip()


_OP_RELAY_AGENT_TYPE = "coordinator:op-relay"
_SIZING_SCOUT_AGENT_TYPE = "coordinator:sizing-scout"
_COMMIT_AGENT_TYPE = "coordinator:git-commit-agent"
_PLANNER_AGENT_TYPE = "coordinator:plan-author"
# Children that run coordinator-invoke and nothing else get only these allow rules. The rule grammar is
# grok's (Bash(<prefix>:*) is a prefix match; measured in the 2026-12-12-headless-allow-grammar synthesis
# under docs/research/grok-permission-matching/); a rejected pattern surfaces as the named cancel error.
# Literals match ask_compose's.
_INVOKE_ONLY_AGENT_TYPES = frozenset({_OP_RELAY_AGENT_TYPE, _COMMIT_AGENT_TYPE})
_RELAY_ALLOW = "Bash(coordinator-invoke:*)"
# trap: Grok rejects an allow that names a tool it does not have, and that rejection cancels the agent.
# The permission prefix for the shell is Bash. Execute(...) and PowerShell(...) are not Grok tools.
_RELAY_EXE_ALLOW = "Bash(coordinator-invoke.exe:*)"
# Trap: a headless grok cannot approve a prompt. Bash is the allow prefix for its shell tool (the prompt
# label "Execute" is display only; Execute(...) and PowerShell(...) are not rule names, measured). The
# allows are redundant under bypassPermissions; the mode is what pre-approves a call.
_SHELL_ALLOW = ("Bash",)
_PROJECT_RAG_ALLOW = "MCPTool(project-rag__*)"
# Trap: grok's headless allow gate never matches a command led by the `&` call operator (measured: every
# `--allow Bash...` rule still answers "permission required"), so grok is told the bare form; settings-home
# bin is on its PATH (_grok_child_path), which resolves sizing-assemble and coordinator-invoke by name.
# Codex's own exec policy rejects `Remove-Item -Recurse -Force` ("blocked by policy", no rule named) and the
# kill guard rejects a kill chosen by lookup; these two ops carry neither shape.
CODEX_CLEANUP_CLAUSE = (
    'To delete your own scratch directory under scratch/codex-tmp or scratch/tmp, run '
    "coordinator-invoke scratch.remove '{\"paths\":[\"<path>\"]}'; to stop a process you spawned, run "
    "coordinator-invoke proc.stop_own_child '{\"pid\":<pid>}'. Never Remove-Item -Recurse or a name or port lookup. "
)
_WINDOWS_CALL_FORM = {
    False: 'For a quoted executable use the PowerShell call operator &, followed by the quoted path. ',
    True: 'Run every command as a plain command: never lead with the & call operator or quote the executable; '
          'coordinator tools such as sizing-assemble and coordinator-invoke are on PATH, so run them by bare name. ',
}


def _settings_home_invoke() -> str:
    return f'"${{COORDINATOR_SETTINGS_HOME:-$HOME/{settings_home_basename()}}}/bin/coordinator-invoke"'


_OP_ID = re.compile(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*")


_STAGED_PROMPT_PTR = re.compile(
    r"(?<![/\w])((?:[A-Za-z]:)?(?:/[\w.@+-]+)+/(?:state|scratch)/warp/[A-Za-z0-9][A-Za-z0-9._-]*/(?:(?:prompts|briefs)/[A-Za-z0-9._-]+\.md|(?:requirements|pm-intent)\.md))")
_MAX_STAGED_PROMPT_BYTES = 256 * 1024
_MAX_STAGED_PROMPT_DEPTH = 3
_MAX_TOTAL_INLINED_PROMPT_BYTES = 512 * 1024


def _inline_staged_prompts(prompt: str, repo_root: Path, max_depth: int = _MAX_STAGED_PROMPT_DEPTH) -> str:
    """Append bounded regular-file bodies for staged prompt pointers under `repo_root` up to `max_depth`."""
    root_resolved = repo_root.resolve()
    seen: set[Path] = set()
    frontier = list(dict.fromkeys(_STAGED_PROMPT_PTR.findall(prompt)))
    total_bytes = 0
    for _ in range(max(0, max_depth)):
        if not frontier:
            break
        next_frontier: list[str] = []
        for ptr in frontier:
            header = f"[Inlined staged prompt ({ptr}) — already inlined below; do not call read_file on this path]"
            if header in prompt:
                continue
            cand = Path(ptr)
            try:
                if stat.S_ISLNK(cand.lstat().st_mode):
                    continue
                cand_resolved = cand.resolve()
                if cand_resolved in seen:
                    continue
                rel = cand_resolved.relative_to(root_resolved)
                if not rel.parts:
                    continue
                cur = root_resolved
                st = None
                rejected = False
                for part in rel.parts:
                    cur = cur / part
                    st = cur.lstat()
                    if stat.S_ISLNK(st.st_mode) or (getattr(st, "st_file_attributes", 0) & 0x400):
                        rejected = True
                        break
                if rejected or st is None or not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_STAGED_PROMPT_BYTES:
                    continue
                if total_bytes + st.st_size > _MAX_TOTAL_INLINED_PROMPT_BYTES:
                    continue
                body = cand_resolved.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                continue
            seen.add(cand_resolved)
            total_bytes += st.st_size
            prompt += f"\n\n{header}\n{body}"
            for nested in dict.fromkeys(_STAGED_PROMPT_PTR.findall(body)):
                if nested not in next_frontier:
                    next_frontier.append(nested)
        frontier = next_frontier
    return prompt


def _stderr_tail(stderr_path: Path, limit: int = 600) -> str:
    """Return up to `limit` stripped trailing characters from the last 8 KiB of `stderr_path`, else `""`."""
    try:
        with stderr_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            end = fh.tell()
            fh.seek(max(0, end - 8192), os.SEEK_SET)
            raw = fh.read()
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    return text[-limit:].strip() if text else ""


def _operation_allow(options: dict, prompt: str | None = None) -> list[str]:
    """`--allowedTools` argv for a Claude child whose agent options declare one engine `op_id`; none when undeclared.

    Each launcher form (the bare command word, the quoted settings-home path ask_compose's `_INVOKE` emits,
    the resolved launcher path, and that path quoted as a staged prompt spells it) admits `coordinator-invoke <op_id>` and nothing else under both the Bash and
    PowerShell shell tools; on Windows the `.exe` and backslash-native launcher spellings join the PowerShell
    rules (a prefix rule on the bare word never matches the path forms).
    A malformed `op_id` fails the agent. A staged prompt (`ask_staged_prompts`) is a pointer the agent
    must Read, so every record-dir prompt file the prompt itself names is admitted exactly - the
    halt-commit leg burned with "read_file on .../prompts/halt-commit.md was denied by approval
    policy" (fire 744ddb55, run ask-20261202T231245-13ce60), leaving the land_run command unread.
    """
    op_id = options.get("op_id")
    if op_id is None:
        return []
    if not isinstance(op_id, str) or not _OP_ID.fullmatch(op_id):
        raise AgentFailed(f"invalid op_id: {op_id!r}")
    from coordinator_core.ops.dispatch_emit.invoke_form import bind_settings_home, resolved_launcher_path

    words = ("coordinator-invoke", _settings_home_invoke(), resolved_launcher_path(), bind_settings_home(_settings_home_invoke()))
    shell_words = list(words)
    if os.name == "nt":
        launcher = words[2]
        for form in ("coordinator-invoke.exe", f"{launcher}.exe", launcher.replace("/", "\\"),
                     f"{launcher.replace('/', chr(92))}.exe"):
            shell_words.append(form)
    rules = [f"Bash({word} {op_id}:*)" for word in words]
    rules += [f"PowerShell({word} {op_id}:*)" for word in shell_words]
    allow = [flag for rule in rules for flag in ("--allowedTools", rule)]
    for pointer in sorted(set(_STAGED_PROMPT_PTR.findall(prompt or ""))):
        allow += ["--allowedTools", f"Read({pointer})"]
    return allow


def _sidecar_write_allow(options: dict, prompt: str, repo_root: Path) -> list[str]:
    """`--allowedTools` argv admitting Write/Edit on the leg's own declared sidecar dir and report files; none when `read_only`."""
    if _read_only_declared(options):
        return []
    from coordinator_core.ops.dispatch_emit.agent_sidecar import own_write_rules

    windows = os.name == "nt"
    root = str(repo_root) if windows else str(Path(repo_root).absolute())
    rules = own_write_rules(prompt, root, windows=windows)
    return [flag for rule in rules for flag in ("--allowedTools", rule)]


READ_ONLY_ALLOWED_TOOLS = ("Read", "Grep", "Glob")
READ_ONLY_DISALLOWED_TOOLS = ("Write", "Edit", "NotebookEdit", "Bash")


def _read_only_declared(options: dict) -> bool:
    """True when the child declares `read_only`; AgentFailed for a non-boolean or one combined with an `op_id`.

    The claude and codex backends honour it; a grok, agy, muse or mistral child declaring it is refused
    in run_agent. A `read_only` child that also declares an `op_id` is refused: that op needs the Bash
    tool this denies.
    """
    flag = options.get("read_only")
    if flag is None or flag is False:
        return False
    if flag is not True:
        raise AgentFailed(f"read_only must be a boolean: {flag!r}")
    if options.get("op_id") is not None:
        raise AgentFailed("read_only and op_id are mutually exclusive")
    return True


def _permission_mode_argv(options: dict, env: dict[str, str]) -> list[str]:
    """`--permission-mode` argv carrying the EM's approval default (`em_permission_mode`) to a Claude child.

    With no default, a child whose own allow rules cover its work (`read_only` or one `op_id`) launches on the
    CLI default; any other child is refused, because a headless worker cannot answer an approval prompt.
    """
    mode = em_permission_mode(env)
    if mode:
        return ["--permission-mode", mode]
    if _read_only_declared(options) or options.get("op_id") is not None:
        return []
    raise AgentFailed(
        "headless claude worker has no approval grant: set COORDINATOR_PERMISSION_MODE "
        f"to one of {', '.join(_EM_PERMISSION_MODES)} or use the native Workflow route")


def _read_only_tools(options: dict) -> list[str]:
    """`--allowedTools`/`--disallowedTools` argv for a Claude child declared `read_only`; none when undeclared.

    The allowed set is the read tools alone; the four write-capable file and shell tools are denied by
    name. Any other tool (an MCP tool, a subagent tool) stays under the headless default and the
    caller's own allow rules; this option does not deny it.
    """
    if not _read_only_declared(options):
        return []
    return ([a for tool in READ_ONLY_ALLOWED_TOOLS for a in ("--allowedTools", tool)]
            + [a for tool in READ_ONLY_DISALLOWED_TOOLS for a in ("--disallowedTools", tool)])


def _agy_model(options: dict) -> str:
    """Native Agy id from the numbered tier table, or an explicit agyModel."""
    return _resolve_launch("agy", options)[1]


def _agy_effort(options: dict) -> str | None:
    """Pass a named Agy reasoning effort through. Omitted effort is not invented."""
    effort = options.get("effort")
    if effort is None:
        return None
    if not isinstance(effort, str) or effort not in AGY_EFFORTS:
        raise AgentFailed(f"effort must be an Agy reasoning effort: {', '.join(sorted(AGY_EFFORTS))}")
    return effort


def _claude_effort(options: dict) -> str | None:
    """A named `claude --effort` level. Omitted effort is not invented."""
    effort = options.get("effort")
    if effort is None:
        return None
    if not isinstance(effort, str) or effort not in CLAUDE_EFFORTS:
        raise AgentFailed(f"effort must be a Claude reasoning effort: {', '.join(sorted(CLAUDE_EFFORTS))}")
    return effort


def _muse_event_model(lines: list[str]) -> str | None:
    """Model id muse's run.model.configured event reports."""
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        payload = event.get("payload") if isinstance(event, dict) else None
        if isinstance(event, dict) and event.get("payload_type") == "run.model.configured" and isinstance(payload, dict):
            model = payload.get("model_id")
            if isinstance(model, str) and model.strip():
                return model.strip()
    return None


def _mapped_model(family: str, options: dict) -> str:
    """Native model for muse or mistral from the numbered tier table; an omitted tier runs the fallback tier."""
    return _resolve_launch(family, options)[1]


def _muse_effort(options: dict) -> str | None:
    """A named muse --reasoning-effort level; omitted effort is not invented."""
    effort = options.get("effort")
    if effort is None:
        return None
    if not isinstance(effort, str) or effort not in MUSE_EFFORTS:
        raise AgentFailed(f"effort must be a muse reasoning effort: {', '.join(sorted(MUSE_EFFORTS))}")
    return effort


_ZAI_EFFORT_ALIASES: dict[str, str] = {
    "off": "low", "none": "low", "minimal": "low", "medium": "high", "xhigh": "max",
}


def _mistral_effort(options: dict, model: str) -> str:
    """Keep supported Vibe thinking overrides and use the stage role's level otherwise."""
    effort = options.get("effort")
    if effort is not None:
        if not isinstance(effort, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", effort):
            raise AgentFailed("effort must be a non-empty native thinking level name")
        if not model.startswith(("zai-glm-", "mistral-5-")):
            return effort
        mapped = _ZAI_EFFORT_ALIASES.get(effort, effort)
        if mapped in ZAI_GLM_REASONING_LEVELS:
            return mapped

    agent_type = options.get("agentType") or ""
    role = agent_type.rpartition(":")[2]
    if agent_type == _SIZING_SCOUT_AGENT_TYPE:
        role = "scout"
    elif role not in MISTRAL_ROLE_EFFORTS:
        role = "reviewer" if profile_for(agent_type) in ("read",) else "executor"
    return effort_for_role("mistral", role)


def _family_argv(backend: str, artifact_dir: Path, agent_type: str | None = None,
                 model: str | None = None, effort: str | None = None, tier: int | None = None,
                 *, no_session_log: bool = False) -> list[str]:
    """Write-capable argv for a grok/agy/muse/mistral stage (prompt via file for grok, muse and vibe; stdin for agy).

    muse and vibe run in the child's cwd (the repo root); vibe carries --auto-approve, muse keeps its own approval and sandbox; a backend
    outside _FAMILY_BACKENDS raises AgentFailed.

    Never carries grok.FORBIDDEN_FLAGS; the agy arm delegates to family_stage_argv (single builder)
    and runs unrestricted (--dangerously-skip-permissions, no sandbox, shell and file permission
    granted) per PM ruling. For agy, `model` and `effort` pass through `--model` / `--effort`
    matching Codex's separation of model and effort. A grok stage with a Workflow tier gets that
    tier's native model and, when set, its reasoning effort. Omitted model and effort stay with the
    CLI. Stages stay single-agent. A grok op-relay or commit-stage child gets only a
    coordinator-invoke allow rule. Every arm appends start_context.reduction(family, profile_for(agent_type));
    a mistral arm with a resolved Workflow tier also appends that tier's start-context depth
    (start_context.depth_reduction), selected once here so the run's start context is constant.
    """
    try:
        if backend == "grok":
            # Trap: a headless run cannot answer a prompt, so any call it is not pre-approved
            # for is cancelled (measured: docs/research/grok-permission-matching/
            # 2026-12-12-headless-allow-grammar/synthesis.md, grok 1.0.106). Every grok child
            # (general, sizing-scout, op-relay, commit) runs bypassPermissions, grok's
            # always-approve mode (PM R2, 2026-12-12); no child gets a narrower mode. An
            # invoke-only child keeps its coordinator-invoke rules as the declared call shape:
            # the absolute launcher on POSIX, because the prompt rewrite expands the
            # settings-home default into the bin directory's cli path, and the bare name,
            # which the commit prompt emits.
            permission_mode = "bypassPermissions"
            if agent_type in _INVOKE_ONLY_AGENT_TYPES:
                if os.name == "nt":
                    allows = (_RELAY_ALLOW, _RELAY_EXE_ALLOW)
                else:
                    launcher = (settings_home() / "bin" / "coordinator-invoke").as_posix()
                    allows = (f"Bash({launcher}:*)", _RELAY_ALLOW)
            else:
                # A sizing scout only reads the tree and runs the sizing tools; a code stage is
                # told to run grok's shell tool and the project-rag MCP read tools.
                if agent_type == _SIZING_SCOUT_AGENT_TYPE:
                    allows = ("Bash",)
                else:
                    allows = (*_SHELL_ALLOW, _PROJECT_RAG_ALLOW)
            output_format = "streaming-json" if agent_type == "coordinator:sizing-scout" else "json"
            argv = [*resolve_grok(), "--prompt-file", str(artifact_dir / "prompt.txt"),
                    "--output-format", output_format, "--permission-mode", permission_mode,
                    *[flag for rule in allows for flag in ("--allow", rule)],
                    "--no-subagents", "--no-auto-update", *reduction("grok", profile_for(agent_type))]
            if model:
                argv += ["--model", model]
            if effort:
                argv += ["--reasoning-effort", effort]
            return argv
        if backend == "muse":
            argv = [*_resolve_family_cli("muse"), "exec", "--json", "--contributor-mode", "off",
                    "--prompt-file", str(artifact_dir / "prompt.txt"),
                    *reduction("muse", profile_for(agent_type)),
                    *muse_isolation(enabled=no_session_log)]
            if model:
                argv += ["--model", model]
                from coordinator_core.agent_pipe.model_tiers import compaction_flags

                argv += compaction_flags(model)
            if effort:
                argv += ["--reasoning-effort", effort]
            return argv
        if backend == "mistral":
            argv = [*_resolve_family_cli("mistral"), "--prompt-file", str(artifact_dir / "prompt.txt"),
                    "--output", "streaming", "--auto-approve", "--trust",
                    "--output-dir", str(artifact_dir / _VIBE_EXPORT_DIR),
                    *reduction("mistral", profile_for(agent_type)),
                    *(depth_reduction("mistral", profile_for(agent_type), tier) if tier is not None else ())]
            if model:
                argv += ["--model", model]
            if effort:
                argv += ["--thinking", effort]
            return argv
        if backend != "agy":
            raise AgentFailed(f"unknown family backend: {backend}")
        return [*family_stage_argv(
            resolve_agy(),
            log_file=str(artifact_dir / _AGY_LOG_NAME),
            model=model,
            effort=effort,
        ), *reduction("agy", profile_for(agent_type))]
    except (GrokUnavailable, AgyUnavailable) as exc:
        raise AgentFailed(f"{backend} executable unavailable: {exc}") from exc


def _resolve_family_cli(family: str) -> list[str]:
    """[executable] for muse or mistral (vibe), honouring COORDINATOR_<FAMILY>_CLI; AgentFailed when absent."""
    found = resolve_native_cli(family)
    if not found:
        raise AgentFailed(f"{family} executable unavailable: not found on PATH or in its home bin dir")
    return [found]


def _grok_child_path(env: dict[str, str]) -> str:
    """PATH for a headless grok child: settings-home bin first (bare coordinator-invoke), git's dir last.

    The engine's own PATH may lack git; Git for Windows' cmd dir is found by one stat, no spawn.
    """
    parts = [str(settings_home() / 'bin'), env.get('PATH')]
    git = shutil.which('git', path=env.get('PATH'))
    if git:
        return os.pathsep.join(filter(None, parts))
    roots = [os.environ.get(k) for k in ('ProgramFiles', 'ProgramW6432', 'ProgramFiles(x86)')]
    for root in filter(None, roots):
        cmd_dir = Path(root) / 'Git' / 'cmd'
        if (cmd_dir / 'git.exe').is_file():
            parts.append(str(cmd_dir))
            break
    return os.pathsep.join(filter(None, parts))


def _stderr_note(stderr: Path | None) -> str:
    """The child's stderr tail, appended to a named grok failure so the cause carries the reason."""
    if stderr is None:
        return ""
    try:
        note = stderr.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return f": {note[-1000:]}" if note else ""


_NO_END_EVENT = "grok emitted no terminal end event"
_DECLARED_ARTIFACT = re.compile(r"^(?:output_path|found_path):[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)


def _declared_artifacts(prompt: str, repo_root: Path) -> list[Path]:
    """Files a stage prompt declares as its outputs (`output_path:` / `found_path:` lines), resolved against repo_root."""
    return [repo_root / match for match in _DECLARED_ARTIFACT.findall(prompt)]


def _artifacts_written(declared: list[Path]) -> bool:
    """True when at least one artifact is declared and every declared one is a non-empty file."""
    try:
        return bool(declared) and all(path.is_file() and path.stat().st_size > 0 for path in declared)
    except OSError:
        return False


def _grok_text_chunks(raw: str) -> str:
    """Concatenated `text` events of a native grok stream."""
    chunks = []
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "text" and isinstance(event.get("data"), str):
            chunks.append(event["data"])
    return "".join(chunks)


def _family_text(backend: str, stdout: Path, stderr: Path | None = None, declared: list[Path] | None = None) -> str:
    """Final response text from a grok, agy, muse or mistral receipt; an unknown backend raises AgentFailed.

    A grok stream with no terminal end event is complete only when `declared` is non-empty and every declared file exists non-empty.
    """
    if backend not in _FAMILY_BACKENDS:
        raise AgentFailed(f"unknown family backend: {backend}")
    raw = stdout.read_text(encoding="utf-8", errors="replace")
    if backend == "muse":
        terminal = None
        for line in raw.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and str(event.get("payload_type", "")).startswith("run.terminal."):
                terminal = event
        if terminal is None:
            raise ValueError("muse emitted no terminal event" + _stderr_note(stderr))
        if terminal["payload_type"] != "run.terminal.completed":
            payload = terminal.get("payload") if isinstance(terminal.get("payload"), dict) else {}
            raise ValueError(f"muse ended {terminal['payload_type']}: {payload.get('reason')}{_stderr_note(stderr)}")
        text = (terminal.get("payload") or {}).get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("muse completed with no reply text" + _stderr_note(stderr))
        return text
    if backend == "mistral":
        adapter, reply = MistralAdapter(), None
        for line in raw.splitlines():
            parsed = adapter.parse_line(line)
            if parsed is not None:
                reply = parsed[1]
        if reply is None:
            raise ValueError("vibe emitted no assistant reply" + _stderr_note(stderr))
        return reply
    if backend == "grok":
        if not raw.strip():
            raise ValueError("grok wrote nothing to stdout" + _stderr_note(stderr))
        try:
            envelope = _grok_envelope(raw)
        except ValueError as exc:
            if str(exc) == _NO_END_EVENT and _artifacts_written(declared or []):
                paths = ", ".join(str(path) for path in declared or [])
                return _grok_text_chunks(raw).strip() or f"DONE {paths}"
            raise ValueError(f"{exc}{_stderr_note(stderr)}") from exc
        text = envelope.get("text")
        if not isinstance(text, str) or not text.strip():
            stop = envelope.get("stopReason") or "unknown"
            raise ValueError(f"grok reply has no final text (stopReason {stop}){_stderr_note(stderr)}")
        return text
    result = None
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result" and isinstance(event.get("result"), dict):
            result = event["result"]
    if result is None:
        raise ValueError("agy emitted no result event")
    status = str(result.get("status", "")).lower()
    if status not in _AGY_OK:
        raise ValueError(f"agy result status {status or 'missing'}: {result.get('error') or result.get('response')}")
    response = result.get("response")
    if not isinstance(response, str) or not response.strip():
        raise ValueError("agy result has no response (a tool permission was likely denied)")
    return response


def _grok_cancellation(stdout: Path, stderr: Path) -> str | None:
    """A named error when the grok envelope reports stopReason cancelled, else None."""
    try:
        envelope = _grok_envelope(stdout.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(envelope, dict) or str(envelope.get("stopReason", "")).lower() not in ("cancelled", "canceled"):
        return None
    try:
        reason = stderr.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        reason = ""
    return "grok run cancelled (stopReason cancelled): " + (reason[-1000:] or "no stderr reason")


def _save_process(artifact_dir: Path, proc, backend: str, options: dict, requested_model,
                  *, broker_root_session_id=None, broker_request_id=None, broker_fire_id=None, usage_owner_session_id=None, provider_trace=None, pending_capture=False, agy_home_ctx: AgyHomeContext | None = None, projection_ident: tuple[str, str] | None = None, provenance: dict | None = None, run_id: str | None = None) -> dict:
    if broker_root_session_id is None:
        try:
            admission = json.loads((artifact_dir / "admission.json").read_text(encoding="utf-8"))
            broker_root_session_id = admission.get("session_id") if isinstance(admission, dict) else None
        except (OSError, ValueError):
            pass
    birth = getattr(proc, "birth_epoch", None)
    receipt = {
        "pid": proc.pid, "exit_code": proc.returncode, "backend": backend, "start_epoch": birth,
        "label": options.get("label"), "requested_model": requested_model,
        "requested_effort": options.get("effort"),
        # Broker lineage is supplied by the caller, never claimed as a native
        # parent relationship or used as the child's own session identity.
        "broker_root_session_id": broker_root_session_id,
        "usage_owner_session_id": usage_owner_session_id,
        "broker_request_id": broker_request_id, "broker_fire_id": broker_fire_id,
        **(provenance if provenance is not None else _event_provenance(artifact_dir / "stdout.jsonl", backend)),
    }
    if isinstance(run_id, str) and run_id:
        receipt['run_id'] = run_id
    _join_startup_model(receipt)
    resolved_tier, resolved_model = _resolved_stamp(backend, options)
    if backend == "mistral" and requested_model:
        resolved_model = requested_model
    observed = receipt.get("model")
    receipt.update(
        resolved_tier=resolved_tier, resolved_model=resolved_model,
        observed_model=observed.strip() if isinstance(observed, str) and observed.strip() not in ("", "unknown") else None,
    )
    if pending_capture:
        receipt['canonical_usage'] = {'status': 'incomplete', 'reason': 'provider collector still draining'}
    elif provider_trace is not None:
        receipt['canonical_usage'] = _journal_captured_usage(provider_trace, receipt, artifact_dir)
    else:
        receipt['canonical_usage'] = _publish_canonical_usage(receipt)
    private_audit = artifact_dir / 'private-cli.json'
    if private_audit.exists():
        receipt['private_cli'] = _private_json(private_audit, 1024*1024)
    projection_record = artifact_dir / 'skills-projection.json'
    if projection_record.exists():
        try:
            recorded = json.loads(projection_record.read_text(encoding='utf-8'))
            if not isinstance(recorded, dict):
                raise ValueError('record is not an object')
            receipt['skills_projection'] = recorded
            if projection_ident is not None and (recorded.get('launch_id'), recorded.get('generation')) != projection_ident:
                receipt['skills_projection'] = {'status': 'unavailable', 'reason': 'record-not-this-launch'}
        except (OSError, ValueError):
            receipt['skills_projection'] = {'status': 'unavailable', 'reason': 'record-unreadable'}
    attempts_record = artifact_dir / 'attempts.json'
    if attempts_record.exists():
        try:
            attempts = json.loads(attempts_record.read_text(encoding='utf-8'))
            receipt['attempts'] = attempts if isinstance(attempts, list) else []
        except (OSError, ValueError):
            receipt['attempts'] = []
    if agy_home_ctx is not None:
        receipt["agy_worker_home"] = {
            "status": agy_home_ctx.status,
            **({"reason": agy_home_ctx.reason} if agy_home_ctx.reason else {}),
            "omitted_mcp": agy_home_ctx.omitted_mcp,
        }
    (artifact_dir / "process.json").write_text(json.dumps(receipt), encoding="utf-8")
    worker_pointers.write_pointer(artifact_dir, worker_pointers.KIND_SESSION, receipt.get("native_thread_id"))
    _record_terminal_receipt(receipt, proc, birth)
    return receipt


def _record_leg_transcript(artifact_dir: Path, backend: str, options: dict) -> dict | None:
    """Append the transcript location and return collected agy provenance for the receipt."""
    provenance = None
    transcript = None
    try:
        native_id = None
        if backend == "agy":
            provenance = _event_provenance(artifact_dir / "stdout.jsonl", backend)
            native_id = provenance.get("native_thread_id")
        host_backend = "claude-headless" if backend == "claude" else backend
        transcript = transcript_record.host_transcript_path(
            host_backend, artifact_dir, native_id if native_id != "unknown" else None)
    except Exception as exc:
        try:
            (artifact_dir / transcript_record.ERROR_NAME).write_text(str(exc), encoding="utf-8")
        except OSError:
            pass
    chunk_key = options.get("chunkKey")
    transcript_record.record(
        artifact_dir, backend=backend, label=str(options.get("label") or artifact_dir.name),
        transcript=transcript, chunk_key=chunk_key if isinstance(chunk_key, str) and chunk_key else None)
    return provenance


def _write_commit_params(repo_root: Path, prompt: str) -> None:
    """Write the run's terminal-commit params file from the raw prompt before a commit child spawns.

    Trap: params come from the composed prompt this runner holds, never from the child's output,
    and never from persona/schema text (callers pass the raw prompt). A backend whose tool hooks
    never fire has no other writer. Never raises and never blocks the spawn.
    """
    if not (repo_root / ".git").exists():
        return
    try:
        from coordinator_core.ops.dispatch_emit import terminal_commit_params_channel as chan

        path, leg = chan.materialize_from_prompt(repo_root, prompt)
        if path is None:
            return
        if leg is None:
            chan.clear_refusal(str(path))
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        chan.note_refusal(str(path), "runner: " + leg)
    except Exception:
        return


_GATE_REASK_SECONDS = 60
_GATE_REPLY_LIMIT = 128 * 1024
# `_family_text` messages that mean the worker said nothing, as opposed to a stream it could not read.
_FAMILY_EMPTY_REPLY_MARKERS = (
    "grok wrote nothing to stdout", "grok reply has no final text", "agy result has no response",
    "muse completed with no reply text", "vibe emitted no assistant reply",
)
_GATE_SCALARS = re.compile(r'"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\b(?:true|false|null)\b')


def _gate_envelope_result(value: Any) -> Any:
    """Unwrap the JSON-RPC reply a gate relay echoes verbatim.

    Relays append sibling keys beside ``result``: ``note`` (prose), ``_execution`` (the CLI's
    exit-code/params-file trailer) and an outer ``halt: null``. Each is lossless to drop; the outer
    ``halt`` only when it is null and the result's own ``halt`` is null too, so a real halt is never
    masked. Any other key stays wrapped and fails validation.
    """
    if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
        return value
    extra = set(value) - {"jsonrpc", "id", "result"}
    result = value.get("result")
    if "result" not in value or not extra <= {"note", "_execution", "halt"}:
        return value
    if (("note" in extra and not isinstance(value["note"], str))
            or ("_execution" in extra and not isinstance(value["_execution"], dict))
            or ("halt" in extra and not (
                value["halt"] is None and isinstance(result, dict) and result.get("halt") is None))):
        return value
    return result


def _bind_gate_manifest_digest(value: Any, repo_root: Path, run_id: Any) -> Any:
    """Bind both handles' sha256 to the sealed gate receipt when path and bytes match it."""
    if not isinstance(value, dict) or not isinstance(run_id, str):
        return value
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", run_id):
        return value
    stage = value.get("stage_reply")
    outer = value.get("manifest_handle")
    inner = stage.get("manifest_handle") if isinstance(stage, dict) else None
    from coordinator_core.ops.dispatch_emit import ask_stage_receipt, reply_sidecar
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if not all(isinstance(handle, dict) and set(handle) == set(reply_sidecar.HANDLE_KEYS)
               for handle in (outer, inner)):
        return value
    root = repo_root.resolve()
    directory = record_dir(root, run_id)
    path = directory / ask_stage_receipt.MANIFEST_NAME
    if (not path.is_relative_to(root) or path.resolve() != path
            or (directory / ask_stage_receipt.RECEIPT_NAME).is_symlink()):
        return value
    expected = path.relative_to(root).as_posix()
    if any(handle["path"] != expected for handle in (outer, inner)):
        return value
    sealed = ask_stage_receipt.landed(directory, ask_stage_receipt.GATE_DIGEST)
    if sealed is None or sealed["path"] != expected:
        return value
    if any(type(handle["bytes"]) is not int or handle["bytes"] != sealed["bytes"]
           for handle in (outer, inner)):
        return value
    if outer["sha256"] == sealed["sha256"] and inner["sha256"] == sealed["sha256"]:
        return value
    return {**value, "manifest_handle": {**outer, "sha256": sealed["sha256"]},
            "stage_reply": {**stage, "manifest_handle": {**inner, "sha256": sealed["sha256"]}}}


_GATE_WRAPPER_PREFIX = re.compile(
    r'^\s*\{\s*"jsonrpc"\s*:\s*"2\.0"\s*,\s*"id"\s*:\s*'
    r'(?:-?\d+|"(?:[^"\\]|\\.)*"|null)\s*,\s*"result"\s*:\s*(?=\{)'
)


def _gate_reask_preserves_scalars(initial: str, retry: str) -> bool:
    expected = _GATE_SCALARS.findall(initial)
    if expected == _GATE_SCALARS.findall(retry):
        return True
    # A schema-bound repair may return the bare payload. Only disregard the
    # proven leading wrapper fields on a syntactically invalid JSON reply.
    try:
        json.loads(initial)
    except ValueError:
        wrapper = _GATE_WRAPPER_PREFIX.match(initial)
        if wrapper is not None:
            return _GATE_SCALARS.findall(initial[wrapper.end():]) == _GATE_SCALARS.findall(retry)
    return False


def _loopback_provider_argv(endpoint: str) -> list[str]:
    """Pin a credential-free local responder when the worker ignores user configuration."""
    port = re.fullmatch(r"http://127[.]0[.]0[.]1:([1-9][0-9]{0,4})/v1", endpoint)
    if not port or int(port[1]) > 65535:
        raise AgentFailed("local fixture requires an IPv4 loopback endpoint")
    return [
        "-c", 'model_provider="local_fixture"',
        "-c", 'model_providers.local_fixture.name="local_fixture"',
        "-c", 'model_providers.local_fixture.wire_api="responses"',
        "-c", "model_providers.local_fixture.base_url=" + json.dumps(endpoint),
    ]


def _budget_gateway_argv(capture_root: str | None, endpoint: str | None) -> list[str]:
    """Bind a capped native worker to the assessor's HTTP listener before admitting its spawn."""
    owner = os.environ.get("COORDINATOR_PAIR_BUDGET_ID")
    path = Path(capture_root) / "budget-gateway.json" if capture_root else None
    if owner is None and (path is None or not path.exists()):
        return []
    if not owner or path is None or not endpoint:
        raise AgentFailed("capped worker requires its allocation, evidence directory and gateway")
    import http.client
    from urllib.parse import urlsplit

    argv = _loopback_provider_argv(endpoint)
    try:
        binding = json.loads(path.read_bytes())
        if binding != {"endpoint": endpoint, "allocation": owner}:
            raise ValueError("gateway differs from issued allocation")
        connection = http.client.HTTPConnection("127.0.0.1", urlsplit(endpoint).port, timeout=0.5)
        try:
            connection.request("HEAD", "/cap-ready")
            response = connection.getresponse()
            if response.status != 204 or response.getheader("X-Allocation") != owner:
                raise ValueError("gateway did not confirm allocation")
        finally:
            connection.close()
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise AgentFailed(f"capped worker gateway unavailable: {exc}") from exc
    return [*argv, "-c", "model_providers.local_fixture.supports_websockets=false"]


def _restricted_worker_argv(native_cli, policy_file, repo_root, last, *, commit_worker=False, overlay_verifier=False):
    """Read the operator's filesystem allocation before launching a workflow worker."""
    path = Path(policy_file)
    if not path.is_absolute() or path.resolve().is_relative_to(repo_root):
        raise AgentFailed("worker policy must be an absolute host path outside the worker checkout")
    try:
        rules = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AgentFailed(f"cannot load configured worker policy {path}: {exc}") from exc
    if not isinstance(rules, dict) or rules.get(":root") not in ("deny", "read"):
        raise AgentFailed("worker policy requires an explicit read or deny root")
    special = {":root", ":workspace_roots", ":tmpdir"}
    for location, access in rules.items():
        if access not in ("read", "write", "deny") or not (location in special or Path(location).is_absolute()):
            raise AgentFailed(f"invalid worker policy rule for {location!r}")
    selected_lock = os.environ.get("COORDINATOR_CODEX_LANDING_LOCK")
    if commit_worker and selected_lock:
        from coordinator_core.ops.dispatch_emit.land_byte_gate import sidecar_path

        expected = sidecar_path(repo_root)
        if (Path(selected_lock) != expected or expected.resolve() != expected
                or not expected.is_file() or rules.get(selected_lock) == "deny"):
            raise AgentFailed("landing lock must be the provisioned repository sidecar")
        rules[selected_lock] = "write"
    verify_args = []
    if overlay_verifier and (verify_temp := os.environ.get("COORDINATOR_CODEX_VERIFY_TEMP")):
        directory = Path(verify_temp)
        if (not directory.is_absolute() or directory.resolve() != directory
                or directory.is_relative_to(repo_root.resolve()) or rules.get(verify_temp) != "write"
                or not directory.is_dir()):
            raise AgentFailed("overlay verifier temp requires an explicit writable host directory outside the checkout")
        verify_args = ["-c", "shell_environment_policy.set.TMPDIR=" + json.dumps(verify_temp)]
    table = ",".join(f"{json.dumps(key, ensure_ascii=False)}={json.dumps(value)}" for key, value in rules.items())
    git_config_args = []
    selected = os.environ.get("COORDINATOR_CODEX_WORKER_GIT_CONFIG")
    # A host can provision the policy and its Git configuration as one allocation.
    # The sibling's existence alone never grants the worker access.
    companion = str(path.with_suffix(".gitconfig"))
    if selected is None and rules.get(companion) == "read":
        selected = companion
    if selected is not None:
        config = Path(selected)
        if (not config.is_absolute() or config.resolve() != config
                or config.is_relative_to(repo_root.resolve()) or rules.get(selected) != "read"
                or not config.is_file()):
            raise AgentFailed("worker Git config requires an explicitly read-only host file outside the checkout")
        git_config_args = ["-c", "shell_environment_policy.set.GIT_CONFIG_GLOBAL=" + json.dumps(selected)]
    return [
        *native_cli, "exec", "--json", "--ephemeral", "--ignore-user-config",
        "-c", f"permissions.coordinator_worker.filesystem={{{table}}}",
        "-c", 'default_permissions="coordinator_worker"', "-c", 'approval_policy="never"',
        "--disable", "apps", "--disable", "plugins", "-c", "mcp_servers={}",
        "--disable", "multi_agent", "--disable", "multi_agent_v2", "-c", 'web_search="disabled"',
        *git_config_args, *verify_args, "-o", str(last),
    ]


_LENGTH_RULES = {"maxLength", "minLength", "maxItems", "minItems", "maxProperties", "minProperties"}


def _reply_diagnostic(exc: BaseException) -> str:
    """Bounded diagnostic; a schema violation leads with field path, rule, limit and actual length so the offending value cannot push them out."""
    if not isinstance(exc, jsonschema.ValidationError):
        return str(exc)[:400]
    path = "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in exc.absolute_path).lstrip(".") or "<root>"
    head = f"field {path} violates {exc.validator} {json.dumps(exc.validator_value, default=str)[:80]}"
    if exc.validator in _LENGTH_RULES and hasattr(exc.instance, "__len__"):
        head += f" (actual length {len(exc.instance)})"
    return f"{head}: {exc.message}"[:400]


def _await_codex_mcp(run_mcp_isolation, argv: list[str], url: str) -> None:
    """Check every required MCP server is declared in ``argv``, then hold the spawn until each answers; raise ``AgentFailed`` naming one missing or still down at the deadline."""
    servers = run_mcp_isolation.required_servers(url)
    try:
        run_mcp_isolation.assert_declared(argv, servers)
        run_mcp_isolation.wait_ready(servers)
    except run_mcp_isolation.McpServerUnavailable as exc:
        raise AgentFailed(str(exc)) from exc


def run_agent(
    prompt: str,
    options: dict[str, Any] | None,
    *,
    repo_root: Path,
    artifact_dir: Path,
    backend: str = "codex",
    timeout_s: float = 3600,
    on_spawn: Callable[[int], None] | None = None,
    parent_session_id: str | None = None,
    usage_owner_session_id: str | None = None,
    request_id: str | int | None = None,
    fire_id: str | None = None,
    on_native_thread: Callable[[dict], None] | None = None,
    on_native_command: Callable[[str, str], None] | None = None,
    private_cli: dict | None = None,
    run_id: str | None = None,
    mcp_isolation: dict | None = None,
    content_root: str | None = None,
    usage_meter=None,
    _gate_reask: bool = False,
    _usage_run_id: str | None = None,
) -> Any:
    """Return the schema-validated agent value; persist stdout/stderr and result.

    The caller gives each parallel agent its own artifact directory. This call
    blocks only its worker thread. Failure raises AgentFailed; it never becomes
    a success-shaped value that a Workflow could mistake for completed work.

    ``mcp_isolation`` (a validated ``run_mcp_isolation`` spec) replaces the user's MCP set for this
    spawn with only the private project-rag url on claude and codex; a family backend raises AgentFailed.

    ``content_root`` is the fire's pinned plugin content root; a codex worker projects it as ``plugin_root``
    (None keeps the judged ladder).
    """
    options = {} if options is None else options
    started = time.monotonic()
    from coordinator_core.ops.workflow_fire.rag_tools import RAG_DENY_RULES, WITHHELD, repo_mcp_file_with_rag, repo_opts_out

    withheld = repo_opts_out(repo_root)
    if withheld and mcp_isolation is not None:
        raise AgentFailed(f"{WITHHELD}; an mcp_isolation run cannot serve it")
    if withheld and backend == "agy" and (found := repo_mcp_file_with_rag(repo_root)):
        raise AgentFailed(f"{WITHHELD}, but {found} declares it")
    # external-constraint: muse has no per-run MCP switch, and grok's --deny under bypassPermissions is unproven.
    if withheld and backend in ("grok", "muse"):
        raise AgentFailed(f"{WITHHELD} and {backend} cannot be held to that; "
                          "use another backend")
    if mcp_isolation is not None and backend in _FAMILY_BACKENDS:
        raise AgentFailed(f"mcp_isolation is not supported on the {backend} backend")
    if not isinstance(prompt, str) or not isinstance(options, dict):
        raise AgentFailed("agent requires a string prompt and object options")
    if timeout_s <= 0 or timeout_s > 86400:
        raise AgentFailed("agent timeout must be within (0, 86400] seconds")
    repo_root = (Path(repo_root).absolute() if backend == 'codex' and os.name == 'nt'
                 else Path(repo_root).resolve())
    if not repo_root.is_dir():
        raise AgentFailed(f"agent cwd does not exist: {repo_root}")
    schema = options.get("schema")
    read_only = _read_only_declared(options)
    if read_only and backend in _FAMILY_BACKENDS:
        raise AgentFailed(f"read_only is not supported on the {backend} backend: it has no no-write mode")
    codex_gate = (backend == "codex" and schema is not None
                  and options.get("label") == "gate" and options.get("phase") == "gate")
    codex_structured_reply = backend == "codex" and schema is not None
    if schema is not None:
        try:
            jsonschema.validators.validator_for(schema).check_schema(schema)
        except (jsonschema.SchemaError, TypeError, AttributeError) as exc:
            raise AgentFailed(f"invalid agent schema: {exc}") from exc
    if options.get("agentType") == _COMMIT_AGENT_TYPE:
        _write_commit_params(repo_root, prompt)
    if backend in ("agy", "codex") and not _gate_reask:
        prompt = _inline_staged_prompts(prompt, repo_root)
    empty_reask_prompt = prompt
    agent_type = _routed_agent_type(options.get("agentType"), prompt)
    persona = _persona(agent_type)
    if os.name == "nt":
        from coordinator_core.ops.dispatch_emit.invoke_form import POWERSHELL, render_invoke_for_shell

        prompt = render_invoke_for_shell(prompt, POWERSHELL)
    else:
        from coordinator_core.ops.dispatch_emit.invoke_form import GROK, render_invoke_for_shell

        prompt = render_invoke_for_shell(prompt, GROK)
    source = _persona_source(agent_type) if persona else ""
    header = f"{agent_type}; {source}" if source else f"{agent_type}"
    full_prompt = (f"Agent definition ({header}):\n{persona}\n\n" if persona else "") + prompt
    if os.name == 'nt':
        full_prompt = (
            'Native execution platform: Windows. Run supplied commands with PowerShell. '
            + _WINDOWS_CALL_FORM[backend == 'grok'] +
            'Do not wrap a command in cmd.exe /c, use POSIX parameter expansion, or add literal backslash-escaped quotes. '
            'Run each coordinator-invoke as one plain command, coordinator-invoke <op> \'<json>\', by that bare name '
            '(it is on PATH): never its full path or the & operator, no Set-Location, '
            'variable assignment, pipeline or semicolon; the working directory is already set, so run no cd or '
            'Set-Location even where the task text asks for one. '
            + ('Read and write files with your own Read and Write tools, never a shell one-liner (Get-Date, Get-Content); '
               'put any params or scratch file under the repo scratch/ directory, never the system Temp directory. '
               if backend == 'grok' else 'Use Python or native PowerShell for file operations. ')
            + 'Preserve all operation arguments and JSON payloads.\n\n'
        ) + full_prompt
    else:
        full_prompt = (
            'The working directory is already the repo: run no cd or pushd, even where the task text asks for one, '
            'and never withhold a command because no cd came before it.\n\n'
        ) + full_prompt
    if backend == "codex":
        full_prompt = (
            "Codex edit tool: if the assigned stage calls for a Write or Edit on a declared "
            "path, use apply_patch for that edit. The Claude tool names in the brief describe "
            "the action, not a requirement to discover those tools. Keep the same file scope "
            "and all write evidence requirements. Do not edit when the stage is read-only.\n\n"
        ) + full_prompt
    elif backend == "grok":
        full_prompt = (
            "Grok stage tools: search_replace or write for file edits; run_terminal_command for commands. "
            "Edit, Write, Bash, and Agent in the brief name the action. Subagents are off. "
            "coordinator-invoke only when the brief names that command. "
            "The working directory is already the repo. Never run cd or pushd, even where the task text says to.\n\n"
        ) + full_prompt
    full_prompt = with_worker_preamble(backend, full_prompt)
    from coordinator_core.ops.dispatch_emit import scout_gate

    _scout_line = scout_gate.gate_line(agent_type, prompt, Path(artifact_dir).resolve())
    if _scout_line:
        full_prompt += "\n\n" + _scout_line
    if run_id:
        from coordinator_core.ops.dispatch_emit import engine_identity

        stage_label = str(options.get("label") or Path(artifact_dir).name)
        full_prompt += "\n\n" + engine_identity.PROMPT_LINE.format(run_id=run_id, stage_id=stage_label)
        on_spawn = engine_identity.spawn_recorder(repo_root, run_id, stage_label, on_spawn)
    native_schema = _codex_schema(schema) if schema is not None else None
    if schema is not None and (backend in _FAMILY_BACKENDS or (backend == "codex" and native_schema is None)):
        full_prompt += (
            "\n\nYour final response must be exactly one raw JSON value, with no Markdown fences or commentary. "
            "It must satisfy this exact JSON Schema. Preserve dynamic mapping entries and optional/nullable "
            "field semantics; do not replace argument objects with empty objects:\n"
            + json.dumps(schema, ensure_ascii=False)
        )
    if on_native_command is not None and (sys.platform != 'darwin' or on_native_thread is None):
        raise AgentFailed('native command observation requires a Darwin host-observed thread')
    if private_cli is not None and (backend != 'codex' or on_spawn is None or on_native_thread is None):
        raise AgentFailed('private CLI requires Codex and owner spawn/native identity callbacks')
    private_settings = None
    if private_cli is not None:
        private_settings = _private_cli_settings(private_cli, repo_root=repo_root, artifact_dir=artifact_dir,
            parent_session_id=parent_session_id, fire_id=fire_id, request_id=request_id)
        full_prompt += private_settings[1]
        if on_native_thread is not None:
            if backend != 'codex':
                raise AgentFailed('native identity callback requires Codex backend')
            _protected_observer_path(repo_root, artifact_dir)
    artifact_dir = Path(artifact_dir).resolve()
    artifact_dir.mkdir(parents=True, exist_ok=True)
    if on_native_thread is not None:
        _protected_observer_path(repo_root, artifact_dir)
    (artifact_dir / "prompt.txt").write_text(full_prompt, encoding="utf-8")
    env = _environment()
    env['COORDINATOR_AGENT_PROVIDER'] = backend
    env['COORDINATOR_AGENT_VENDOR'] = backend
    env['COORDINATOR_AGENT_ROLE'] = 'workflow-agent'
    if mcp_isolation is not None:
        from urllib.parse import urlsplit

        private_url = urlsplit(mcp_isolation["project_rag_url"])
        private_host = private_url.hostname or ""
        env["PROJECT_RAG_HTTP_HOST"] = f"[{private_host}]" if ":" in private_host else private_host
        env["PROJECT_RAG_HTTP_PORT"] = str(private_url.port or {"http": 80, "https": 443}[private_url.scheme])
    worker_key = _worker_key(run_id, request_id)
    if worker_key is not None:
        from coordinator_core.codex_runner.worker_attribution import ROW_ENV, RUN_ENV

        env[RUN_ENV], env[ROW_ENV] = worker_key
    if backend == 'grok':
        env['PATH'] = _grok_child_path(env)
    for key, option in (("COORDINATOR_WORKFLOW_AGENT_TYPE", "agentType"), ("COORDINATOR_WORKFLOW_AGENT_LABEL", "label")):
        value = options.get(option)
        if isinstance(value, str) and value:
            env[key] = value
    last = artifact_dir / "last.txt"
    # A reused directory must not let stale successful output mask a failure.
    last.unlink(missing_ok=True)
    worker_pointers.remove_pointers_for(artifact_dir)
    (artifact_dir / "process.json").unlink(missing_ok=True)
    (artifact_dir / 'private-cli.json').unlink(missing_ok=True)
    (artifact_dir / 'attempts.json').unlink(missing_ok=True)
    (artifact_dir / "mcp-readiness.txt").unlink(missing_ok=True)
    projection_ident: tuple[str, str] | None = None
    if backend == "codex":
        from coordinator_core.warm import sandboxed_spawn

        if sandboxed_spawn.caller_is_sandboxed():
            raise AgentFailed(
                "codex child would spawn nested in the codex sandbox without network; "
                "fire the run through the warm engine (engine_ask.submit)"
            )
        preflight_auth(env=env, requested=False)
        native_cli = resolve_codex(env=env)
        if sys.platform == 'darwin' and on_native_thread is not None:
            native_cli = darwin_observed_exec(native_cli)
        # Resolve the real native binary before private PATH can affect lookup.
        if private_settings is not None:
            env.update(private_settings[0])
            (artifact_dir / 'private-cli.json').write_text(json.dumps(private_settings[2]), encoding='utf-8')
        capture_root = os.environ.get("COORDINATOR_PROVIDER_EVIDENCE_DIR")
        worker_home_root = None
        if capture_root:
            root = Path(capture_root)
            policy_file = os.environ.get("COORDINATOR_CODEX_WORKER_POLICY_FILE")
            if not root.is_absolute() or not root.is_dir() or root.resolve().is_relative_to(repo_root) or not policy_file:
                raise AgentFailed("Persistent attribution requires a restricted worker and private evidence directory")
            rules = json.loads(Path(policy_file).read_bytes())
            if rules.get(str(root.resolve())) != "deny" or any(
                Path(path).is_absolute() and Path(path).resolve().is_relative_to(root.resolve()) and access != "deny"
                for path, access in rules.items()
            ):
                raise AgentFailed("Worker policy must deny the provider evidence directory and descendants")
            worker_home_root = Path(tempfile.mkdtemp(prefix="native-", dir=root))
        launch_projection: list = []
        try:
            shape_codex_child(env, writable_root=repo_root, worker_home_root=worker_home_root, projection_out=launch_projection,
                              plugin_root=Path(content_root) if content_root else None)
        except SandboxSetupRefused as exc:
            raise AgentFailed(str(exc)) from exc
        (artifact_dir / 'skills-projection.json').unlink(missing_ok=True)
        if launch_projection:
            projection_ident = (launch_projection[0].launch_id, launch_projection[0].generation)
            (artifact_dir / 'skills-projection.json').write_text(
                json.dumps(projection_receipt(launch_projection[0])), encoding='utf-8')
        if _gate_reask or read_only:
            argv = [
                *native_cli, "exec", "--json", "--ephemeral", "--ignore-user-config",
                "--sandbox", "read-only", "--disable", "shell_tool", "--disable", "unified_exec",
                "--disable", "plugins", "--disable", "apps", "-c", "mcp_servers={}", "-o", str(last),
            ]
        elif "COORDINATOR_CODEX_WORKER_POLICY_FILE" in os.environ:
            overlay_verifier = (options.get("agentType") == "coordinator:test-runner"
                                and options.get("label") == "overlay-verify")
            policy_file = os.environ["COORDINATOR_CODEX_WORKER_POLICY_FILE"]
            if overlay_verifier:
                policy_file = os.environ.get("COORDINATOR_CODEX_VERIFY_POLICY_FILE", policy_file)
            argv = _restricted_worker_argv(
                native_cli, policy_file, repo_root, last,
                commit_worker=options.get("agentType") == _COMMIT_AGENT_TYPE, overlay_verifier=overlay_verifier,
            )
        else:
            argv = codex_family_stage_argv(
                native_cli, "--ephemeral", "-o", str(last), *reduction("codex", profile_for(options.get("agentType"))))
        capture_root = os.environ.get("COORDINATOR_PROVIDER_EVIDENCE_DIR")
        if capture_root:
            selected_policy = os.environ.get("COORDINATOR_CODEX_WORKER_POLICY_FILE") if (_gate_reask or read_only) else (
                policy_file if "COORDINATOR_CODEX_WORKER_POLICY_FILE" in os.environ else None)
            root = Path(capture_root).resolve()
            if not selected_policy or not root.is_dir() or root.is_relative_to(repo_root):
                raise AgentFailed("Provider capture requires a private directory outside the restricted workspace")
            rules = json.loads(Path(selected_policy).read_bytes())
            if rules.get(str(root)) != "deny" or any(
                Path(path).is_absolute() and Path(path).resolve().is_relative_to(root) and access != "deny"
                for path, access in rules.items()
            ):
                raise AgentFailed("Worker policy must deny the provider evidence directory and descendants")
        endpoint = os.environ.get("COORDINATOR_LOOPBACK_FIXTURE_URL")
        budget_argv = _budget_gateway_argv(capture_root, endpoint)
        if endpoint is not None:
            if "COORDINATOR_CODEX_WORKER_POLICY_FILE" not in os.environ:
                raise AgentFailed("local fixture requires a configured worker policy")
            argv += budget_argv or _loopback_provider_argv(endpoint)
        if schema is not None:
            schema_path = artifact_dir / "schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
            if native_schema is not None:
                argv += ["--output-schema", str(schema_path)]
        if worker_home_root is not None:
            argv.remove("--ephemeral")
        if mcp_isolation is not None:
            from coordinator_core.ops.workflow_fire import run_mcp_isolation

            isolation_tail = run_mcp_isolation.codex_argv(mcp_isolation)
            if _gate_reask or read_only:
                isolation_tail = isolation_tail[:2]
            else:
                argv += isolation_tail
                _await_codex_mcp(run_mcp_isolation, argv, mcp_isolation["project_rag_url"])
        elif not withheld and options.get("agentType") == _PLANNER_AGENT_TYPE and (
                _gate_reask or read_only or "COORDINATOR_CODEX_WORKER_POLICY_FILE" in os.environ):
            from coordinator_core.install.host_install_codex import expected_url
            from coordinator_core.ops.workflow_fire import run_mcp_isolation

            planner_url = expected_url({**os.environ, **env})
            argv += run_mcp_isolation.server_argv(run_mcp_isolation.RAG_SERVER, planner_url)
            _await_codex_mcp(run_mcp_isolation, argv, planner_url)
        elif not (_gate_reask or read_only or "COORDINATOR_CODEX_WORKER_POLICY_FILE" in os.environ):
            from coordinator_core.ops.workflow_fire import run_mcp_isolation

            ordinary_tail, ordinary_note = run_mcp_isolation.ordinary_argv(env)
            argv += ordinary_tail
            if ordinary_note is not None:
                (artifact_dir / "mcp-readiness.txt").write_text(ordinary_note + "\n", encoding="utf-8")
        model = _codex_model(options)
        if model is not None:
            argv += ["--model", model]
        effort = _codex_effort(options, model, env)
        if effort is not None:
            argv += ["-c", "model_reasoning_effort=" + json.dumps(effort)]
        carry_fire_token(env)
        argv += ["-"]
    elif backend == "claude":
        claude_effort = _claude_effort(options)
        executable = shutil.which("claude", path=env.get("PATH"))
        if not executable:
            raise AgentFailed("claude executable unavailable")
        # trap: the plugin's hooks name `hook-run` bare; without this directory the worker runs unguarded, silently.
        env["PATH"] = augmented_path(env, candidates=[str(settings_home() / "bin")])
        argv = [executable, "-p", "--disable-slash-commands", *_CLAUDE_STREAM]
        if schema is not None:
            argv += ["--json-schema", json.dumps(schema)]
        claude_model = _resolve_launch("claude", options)[1]
        argv += ["--model", claude_model]
        if claude_effort is not None:
            argv += ["--effort", claude_effort]
        argv += _operation_allow(options, prompt)
        argv += _sidecar_write_allow(options, prompt, repo_root)
        argv += _read_only_tools(options)
        if options.get("workerScope"):
            scope = resolve_worker_scope()
            argv += scope.argv
            env.update(scope.env)
        else:
            # trap: the settings of some boxes do not enable the plugin, and a worker without it has no guard.
            argv += registered_plugin_flags()
        argv += _permission_mode_argv(options, env)
        if withheld:
            # Strict mode with no config loads no MCP server, so no other server name can carry it.
            argv += [*(a for rule in RAG_DENY_RULES for a in ("--disallowedTools", rule)), "--strict-mcp-config"]
        if mcp_isolation is not None:
            from coordinator_core.ops.workflow_fire import run_mcp_isolation

            isolation_tail = run_mcp_isolation.claude_argv(mcp_isolation, artifact_dir)
            argv += isolation_tail
    elif backend in _FAMILY_BACKENDS:
        family_model = {"agy": _agy_model, "grok": _grok_model,
                        "muse": lambda o: _mapped_model("muse", o),
                        "mistral": lambda o: served_mistral_model(_mapped_model("mistral", o))}[backend](options)
        family_tier = _resolve_launch("mistral", options)[0] if backend == "mistral" else None
        if backend == "mistral":
            family_effort = _mistral_effort(options, family_model)
        else:
            family_effort = {"agy": _agy_effort, "grok": _grok_effort, "muse": _muse_effort}[backend](options)
        argv = _family_argv(backend, artifact_dir, options.get("agentType"), family_model, family_effort,
                            family_tier, no_session_log=bool(options.get("noSessionLog")))
        stage_profile = profile_for(options.get("agentType"))
        env.update(reduction_env(backend, stage_profile))
        if backend == "mistral" and vibe_omits_mcp(stage_profile, withheld=withheld):
            env["VIBE_ENABLE_MCP"] = "false"
        if backend == "mistral":
            # invariant: the depth is selected once, from the same tier resolution that picked the
            # model, so every turn of the run resends a byte-identical trimmed start context.
            env.update(depth_reduction_env("mistral", stage_profile, family_tier))
    else:
        raise AgentFailed(f"unknown agent backend: {backend}")
    env[transcript_record.INDEX_ENV] = str(transcript_record.index_path(artifact_dir))
    if mcp_isolation is not None:
        from coordinator_core.ops.workflow_fire import run_mcp_isolation

        run_mcp_isolation.write_receipt(artifact_dir, backend, mcp_isolation, isolation_tail)
    stdin_text = full_prompt
    if backend == "agy":
        stdin_text = json.dumps({"event": "user", "message": {"content": full_prompt}}) + "\n"
    elif backend in ("grok", "muse", "mistral"):
        stdin_text = ""
    stall_window_s = None
    if backend in ("codex", "agy"):
        try:
            stall_window_s = float(options.get("stallWindowS", STALL_WINDOW_S))
        except (TypeError, ValueError) as exc:
            raise AgentFailed(f"stallWindowS must be a number: {exc}") from exc
    started = time.monotonic()
    agy_home_ctx: AgyHomeContext | None = None
    agy_home_ready = False
    try:
        if backend == "agy":
            agy_profile = profile_for(options.get("agentType"))
            agy_home_ctx = shape_agy_child(
                env,
                repo_root=repo_root,
                profile=agy_profile,
                omit_mcp=withheld or agy_omits_mcp(agy_profile, has_project_rag=(repo_root / ".project-rag").exists()),
            )
            if agy_home_ctx.status != "shaped" or (withheld and not agy_home_ctx.omitted_mcp):
                reason = safe_shape_reason(agy_home_ctx.reason)
                if withheld and not agy_home_ctx.omitted_mcp:
                    raise AgentFailed(f"{WITHHELD}; agy kept its MCP config: {reason}")
                raise AgentFailed(f"agy worker HOME isolation skipped: {reason}")
            agy_home_ready = True
        _record_execution(usage_owner_session_id or parent_session_id or os.environ.get('COORDINATOR_SESSION_ID') or os.environ.get('CODEX_THREAD_ID'),
                          fire_id, request_id, 'started')
        attempt = -1
        attempt_records: list = []
        while True:
            attempt += 1
            with (artifact_dir / "stdout.jsonl").open("wb") as out, (artifact_dir / "stderr.txt").open("wb") as err:
                try:
                    with _provider_stream(env, backend, repo_root, err, fire_id, request_id, attempt,
                                          _attempt_recorder(artifact_dir, attempt_records, attempt, projection_ident, on_spawn)) as (
                        child_env, child_err, child_spawn, provider_trace
                    ):
                        proc = _run_admitted(
                            argv, stdin_text, env=child_env, repo_root=repo_root, artifact_dir=artifact_dir,
                            backend=backend, options=options, parent_session_id=parent_session_id,
                            timeout_s=max(timeout_s - (time.monotonic() - started), 1e-3), on_spawn=child_spawn,
                            stdout=out, stderr=child_err, request_id=request_id, fire_id=fire_id,
                            on_native_thread=on_native_thread, stall_window_s=stall_window_s,
                            **({'on_native_command': on_native_command} if on_native_command is not None else {}),
                            **({'usage_owner_session_id': usage_owner_session_id} if usage_owner_session_id else {}),
                            **({'usage_run_id': run_id or _usage_run_id} if run_id or _usage_run_id else {}),
                            **({'usage_meter': usage_meter} if usage_meter is not None else {}),
                        )
                    break
                except StageStalled as exc:
                    backoff_s = min(_STALL_BACKOFF_BASE_S * (2 ** min(attempt, 16)), _STALL_BACKOFF_CEILING_S)
                    left_s = timeout_s - (time.monotonic() - started)
                    held = left_s <= backoff_s + 2 * (stall_window_s or 0.0) + _STALL_POLL_S
                    if held:
                        # Receipt consumers read this file by name to tell a stall from a wall timeout.
                        (artifact_dir / "stage-idle-timeout.json").write_text(json.dumps({
                            "cause": "stage_idle_timeout", "idle_seconds": stall_window_s,
                            "attempts": attempt + 1, "detail": str(exc), "held": held,
                        }), encoding="utf-8")
                        raise
                    time.sleep(backoff_s)
    except subprocess.TimeoutExpired as exc:
        raise AgentFailed(f"{backend} agent timed out after {timeout_s}s") from exc
    except OSError as exc:
        if backend == "agy" and not agy_home_ready:
            reason = "home shape unavailable"
            if withheld:
                raise AgentFailed(f"this repo withholds project-rag from workers; agy kept its MCP config: {reason}") from None
            raise AgentFailed(f"agy worker HOME isolation skipped: {reason}") from None
        raise AgentFailed(f"{backend} spawn failed: {exc}") from exc
    finally:
        provenance = (_record_leg_transcript(artifact_dir, backend, options)
                      if backend != "agy" or agy_home_ready else None)
        if backend == "codex":
            writeback_codex_auth(env)
        if agy_home_ctx is not None:
            _cleanup(cleanup_agy_child, agy_home_ctx)
    requested_model = (model if backend == "codex" else claude_model if backend == "claude"
                       else family_model if backend in _FAMILY_BACKENDS and family_model is not None else options.get("model"))
    receipt = _save_process(artifact_dir, proc, backend, options, requested_model,
                  broker_root_session_id=parent_session_id, broker_request_id=request_id,
                  broker_fire_id=fire_id, usage_owner_session_id=usage_owner_session_id, provider_trace=provider_trace,
                  agy_home_ctx=agy_home_ctx, projection_ident=projection_ident, provenance=provenance,
                  run_id=run_id or _usage_run_id)
    _record_execution(usage_owner_session_id or receipt.get('broker_root_session_id'), fire_id, request_id, 'completed', receipt=receipt)
    if proc.returncode != 0:
        msg = (
            f"{backend} agent exited {proc.returncode}; see {artifact_dir / 'stderr.txt'} "
            f"and {artifact_dir / 'stdout.jsonl'}"
        )
        tail = _stderr_tail(artifact_dir / "stderr.txt")
        if tail:
            msg = f"{msg}: {tail}"
        raise AgentFailed(msg)
    _halt_on_model_mismatch(receipt)
    text = None
    try:
        if backend == "claude":
            envelope = _claude_envelope((artifact_dir / "stdout.jsonl").read_text(encoding="utf-8"))
            if envelope.get("is_error"):
                raise AgentFailed(f"claude reported an error: {envelope.get('result', '')}")
            if isinstance(envelope.get("result"), str):
                text = envelope["result"]
            value = envelope.get("structured_output") if schema is not None else envelope.get("result")
            if schema is not None and value is None:
                value = json.loads(envelope["result"])
        elif backend in _FAMILY_BACKENDS:
            if backend == "grok":
                cancelled = _grok_cancellation(artifact_dir / "stdout.jsonl", artifact_dir / "stderr.txt")
                if cancelled:
                    raise AgentFailed(cancelled)
            try:
                text = _family_text(backend, artifact_dir / "stdout.jsonl", artifact_dir / "stderr.txt",
                                    _declared_artifacts(prompt, repo_root) if schema is None else None)
            except ValueError as empty_exc:
                if any(marker in str(empty_exc) for marker in _FAMILY_EMPTY_REPLY_MARKERS):
                    text = ""
                raise
            if schema is None:
                value = text
            elif backend == "grok":
                value = _grok_schema_value(
                    (artifact_dir / "stdout.jsonl").read_text(encoding="utf-8", errors="replace"), text, schema,
                )
            elif backend == "mistral":
                value = _first_json_value(text)
            else:
                value = _trailing_json(text)
        else:
            text = last.read_text(encoding="utf-8")
            if schema is not None and not codex_gate:
                value, trailing = _codex_reply_value(text)
                warning_path = artifact_dir / "reply-warnings.json"
                if trailing:
                    warning_path.write_text(json.dumps({
                        "warning": "trailing_text_after_json", "trailing": trailing[:400],
                        "trailing_chars": len(trailing),
                    }, ensure_ascii=False), encoding="utf-8")
                else:
                    warning_path.unlink(missing_ok=True)
            else:
                value = _first_json_value(text, strict=False, trailing_prose_only=True) if schema is not None else text
            if codex_gate:
                value = _bind_gate_manifest_digest(
                    _gate_envelope_result(value), repo_root, options.get("gateManifestRunId"),
                )
        if schema is not None:
            if not codex_gate:
                value = fill_omitted_nullable(unwrap_rpc_envelope(value, schema), schema)
                value = clamp_max_length(value, schema)
            jsonschema.validate(value, schema)
    except (OSError, ValueError, KeyError, jsonschema.ValidationError) as exc:
        # A family worker whose tool calls the harness refused stops without a reply; its
        # prose then quotes the denial, and the first JSON candidate is the denial object,
        # not the reply. That is a policy stop, not a malformed answer: a reask cannot fix
        # it (probe 021b24c8, agent 18), so it outranks both the generic failure and reask.
        if backend in _FAMILY_BACKENDS:
            _denial = policy_denial(artifact_dir)
            if _denial:
                raise AgentPolicyDenied(_denial) from exc
            if (
                schema is not None
                and not _gate_reask
                and text
                and isinstance(exc, (json.JSONDecodeError, jsonschema.ValidationError))
            ):
                if isinstance(exc, json.JSONDecodeError):
                    try:
                        mended = clamp_max_length(
                            fill_omitted_nullable(unwrap_rpc_envelope(_repair_json_text(text), schema), schema),
                            schema,
                        )
                        jsonschema.validate(mended, schema)
                    except (ValueError, jsonschema.ValidationError):
                        pass
                    else:
                        (artifact_dir / "result.json").write_text(
                            json.dumps(mended, ensure_ascii=False), encoding="utf-8"
                        )
                        return mended
                diag = _reply_diagnostic(exc)
                rem = min(_GATE_REASK_SECONDS, timeout_s - (time.monotonic() - started))
                if len(text) <= _GATE_REPLY_LIMIT and rem > 0:
                    repair_prompt = (
                        "The following reply failed JSON or JSON Schema validation. "
                        "Do not run any tools, shell commands, or file reads/edits, and do not repeat any operation. "
                        "Return ONLY one raw JSON value conforming to the required JSON Schema, preserving every valid "
                        "member and fixing only what the validation error names.\n"
                        + json.dumps({"diagnostic": diag[:400], "reply": text}, ensure_ascii=False)
                    )
                    try:
                        repaired = run_agent(
                            repair_prompt,
                            {k: v for k, v in options.items() if k not in ("agentType", "chunkKey")},
                            repo_root=repo_root,
                            artifact_dir=artifact_dir / "reply-reask",
                            backend=backend,
                            timeout_s=rem,
                            parent_session_id=parent_session_id,
                            request_id=f"{request_id}:reply-reask" if request_id is not None else None,
                            fire_id=fire_id,
                            run_id=None,
                            _usage_run_id=run_id or _usage_run_id,
                            usage_owner_session_id=usage_owner_session_id,
                            mcp_isolation=mcp_isolation,
                            content_root=content_root,
                            _gate_reask=True,
                            **({'usage_meter': usage_meter} if usage_meter is not None else {}),
                        )
                        jsonschema.validate(repaired, schema)
                    except (AgentFailed, OSError, ValueError, jsonschema.ValidationError) as second:
                        refused = _worker_send_refusal(backend, env)
                        if refused:
                            raise AgentFailed(refused) from exc
                        raise AgentFailed(
                            f"{backend} returned no schema-valid result: {diag} "
                            f"(one repair re-ask also failed: {second})"
                        ) from exc
                    (artifact_dir / "result.json").write_text(
                        json.dumps(repaired, ensure_ascii=False), encoding="utf-8"
                    )
                    return repaired
        if schema is not None and not _gate_reask and not codex_gate and text is not None and not text.strip():
            empty_remaining = timeout_s - (time.monotonic() - started)
            reask_failure: BaseException | None = None
            if empty_remaining > 0 and private_cli is None:
                try:
                    reasked = run_agent(
                        empty_reask_prompt,
                        {k: v for k, v in options.items() if k != "chunkKey"},
                        repo_root=repo_root,
                        artifact_dir=artifact_dir / "reply-reask",
                        backend=backend,
                        timeout_s=empty_remaining,
                        parent_session_id=parent_session_id,
                        request_id=f"{request_id}:reply-reask" if request_id is not None else None,
                        fire_id=fire_id,
                        run_id=None,
                        _usage_run_id=run_id or _usage_run_id,
                        usage_owner_session_id=usage_owner_session_id,
                        mcp_isolation=mcp_isolation,
                        content_root=content_root,
                        _gate_reask=True,
                        **({'usage_meter': usage_meter} if usage_meter is not None else {}),
                    )
                    jsonschema.validate(reasked, schema)
                except (AgentFailed, OSError, ValueError, jsonschema.ValidationError) as second:
                    reask_failure = second
                else:
                    (artifact_dir / "result.json").write_text(json.dumps(reasked, ensure_ascii=False), encoding="utf-8")
                    return reasked
            refused = _worker_send_refusal(backend, env)
            if refused:
                raise AgentFailed(refused) from exc
            tail = f" ({reask_failure})" if reask_failure is not None else ""
            raise StructuredReplyInvalid(
                f"{StructuredReplyInvalid.cause}: {backend} returned an empty structured reply after one re-ask{tail}; "
                f"next_action: re-fire the stage or inspect {artifact_dir}"
            ) from exc
        if not codex_structured_reply or _gate_reask:
            refused = _worker_send_refusal(backend, env)
            if refused:
                raise AgentFailed(refused) from exc
            raise AgentFailed(f"{backend} returned no schema-valid result: {_reply_diagnostic(exc)}") from exc
        diagnostic = _reply_diagnostic(exc)
        raw_path = None
        if text:
            # last.txt is unlinked on a reused directory; the journal needs a path that outlives it.
            raw_path = artifact_dir / "raw-reply.txt"
            raw_path.write_text(text, encoding="utf-8")
        if text and not codex_gate and isinstance(exc, json.JSONDecodeError):
            try:
                mended = fill_omitted_nullable(unwrap_rpc_envelope(_repair_json_text(text), schema), schema)
                jsonschema.validate(mended, schema)
            except (ValueError, jsonschema.ValidationError):
                pass
            else:
                (artifact_dir / "result.json").write_text(json.dumps(mended, ensure_ascii=False), encoding="utf-8")
                return mended
        value = {"arm": None, "halt": {"kind": "gate-reply-invalid", "reason": diagnostic}} if codex_gate else None
        if (codex_gate and isinstance(exc, json.JSONDecodeError)
                and exc.pos == len(text) and _GATE_WRAPPER_PREFIX.match(text)):
            try:
                closed = _bind_gate_manifest_digest(
                    _gate_envelope_result(json.loads(text + "}")),
                    repo_root, options.get("gateManifestRunId"),
                )
                jsonschema.validate(closed, schema)
            except (ValueError, jsonschema.ValidationError):
                pass
            else:
                (artifact_dir / "result.json").write_text(json.dumps(closed, ensure_ascii=False), encoding="utf-8")
                return closed
        remaining = min(_GATE_REASK_SECONDS, timeout_s - (time.monotonic() - started))
        if text and len(text) <= _GATE_REPLY_LIMIT and remaining > 0 and private_cli is None:
            from coordinator_core.ops.dispatch_emit.run_truth_contract import ARMS

            retry_dir = artifact_dir / ("gate-reask" if codex_gate else "reply-reask")
            context = {"diagnostic": diagnostic, "reply": text}
            if codex_gate:
                context["allowed_arm_values"] = [*ARMS, None]
            retry_data = json.dumps(
                context,
                ensure_ascii=False,
            )
            retry_prompt = (
                "Repair JSON syntax in the following data. Do not run any tools or repeat the operation. "
                "Preserve every key, value and its order, including trailing fields. "
                "Return the complete original reply with only JSON punctuation or whitespace repaired. "
                "If that is impossible, return null.\n"
                + retry_data
            )
            try:
                repaired = run_agent(
                    retry_prompt, {k: v for k, v in options.items() if k not in ("agentType", "chunkKey")},
                    repo_root=repo_root, artifact_dir=retry_dir,
                    backend=backend, timeout_s=remaining, parent_session_id=parent_session_id,
                    request_id=f"{request_id}:gate-reask" if request_id is not None else None,
                    fire_id=fire_id, run_id=run_id, usage_owner_session_id=usage_owner_session_id,
                    mcp_isolation=mcp_isolation, content_root=content_root, _gate_reask=True,
                    **({'usage_meter': usage_meter} if usage_meter is not None else {}),
                )
                repaired_text = (retry_dir / "last.txt").read_text(encoding="utf-8")
                # A schema-valid prefix can still omit acceptance or manifest fields.
                if codex_gate and _gate_reask_preserves_scalars(text, repaired_text):
                    value = repaired
                elif not codex_gate and _GATE_SCALARS.findall(text) == _GATE_SCALARS.findall(repaired_text):
                    value = repaired
            except (AgentFailed, OSError):
                pass
        if value is None:
            refused = _worker_send_refusal(backend, env)
            if refused:
                raise AgentFailed(refused) from exc
            next_action = f"; next_action: inspect the raw reply at {raw_path}" if raw_path else ""
            raise StructuredReplyInvalid(
                f"{StructuredReplyInvalid.cause}: {backend} returned no schema-valid result; "
                f"structured reply could not be repaired: {diagnostic}{next_action}"
            ) from exc
        jsonschema.validate(value, schema)
    _zero = scout_gate.zero_research_reason(agent_type, text if text is not None else value)
    if _zero:
        raise AgentFailed(_zero)
    (artifact_dir / "result.json").write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return value
