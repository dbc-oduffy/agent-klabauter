"""Validate assigned-script delegation without promoting a worker to EM.

This is cooperative workflow scoping, not an OS security boundary. The caller
role is classified separately from the actual carried invocation context.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import NamedTuple

from coordinator_core.ops.workflow_fire import fire
from coordinator_core.ops.workflow_fire.receipt import fire_token_matches


class EngineFireRefused(ValueError):
    """A subagent or engine child tried to fire a new engine run; the message starts `engine-fire-refused:`."""


def _fire_refusal(op: str, caller: 'Principal') -> str | None:
    from coordinator_core.session.engine_fire_caller import engine_fire_refusal
    return engine_fire_refusal(op, caller.env)


class Principal(NamedTuple):
    session_id: str
    role: str
    env: dict
    grant_verified: bool = False


def fire_record_caller_session_id(principal: Principal) -> str | None:
    """Session id the fire record names as its caller: an EM or grant-verified headless EM is its own; others inherit the parent."""
    if principal.role == 'em' or principal.grant_verified:
        return principal.session_id
    return principal.env.get('COORDINATOR_PARENT_SESSION_ID')


def caller_principal(cwd: str | None = None) -> Principal:
    from coordinator_core.session import core
    from coordinator_core.session.agent_role import role_for_caller
    from coordinator_core.session.caller_env import effective_caller_env

    env = effective_caller_env()
    sid = core.attributable_session_id(cwd)
    if (not sid and not core.in_warm_served_request() and not env.get('CODEX_THREAD_ID')
            and env.get('CODEX_SESSION_ID')):
        import os
        from coordinator_core.session import host_session_registry

        thread = host_session_registry.codex_thread_for_session(env['CODEX_SESSION_ID'], os.getpid())
        if thread:
            sid = thread
            env = {**env, 'CODEX_THREAD_ID': thread}
    try:
        role = role_for_caller(env, sid)
    except (ImportError, OSError, ValueError, TypeError):
        role = 'unknown'
    return Principal(sid or '', role, env)


def _main() -> None:
    """Read-only live replay: print the caller principal's session id and role and the resolved em_family as JSON."""
    from coordinator_core.ops.dispatch_emit.em_family import em_family

    principal = caller_principal()
    print(json.dumps({'session_id': principal.session_id, 'role': principal.role, 'em_family': em_family(None)}))


def require_submission_em(session_id: str, cwd: str) -> str | None:
    """Return a refusal for a session-identity mismatch or a subagent/engine-child caller; any other non-EM caller is recorded, not refused."""
    caller = caller_principal(cwd)
    if not caller.session_id or caller.session_id != session_id:
        return 'The submitted session must match the actual invoking session.'
    if caller.role != 'em' and (refusal := _fire_refusal('engine_ask.submit', caller)):
        if not _grant_verified_headless_em(caller):
            return refusal
    if caller.role != 'em':
        _record_non_em_submit(caller.session_id, cwd)
    return None


def _record_non_em_submit(session_id: str, cwd: str) -> None:
    """Advisory only: no deny_registry irreversible class covers a non-EM submit."""
    try:
        from coordinator_core.guard_advisory_counter import record_advisory_fire
        record_advisory_fire('submit-engine-ask-non-em', session_id, cwd)
    except Exception:
        pass


def _resolve_em(caller: Principal) -> Principal:
    """Resolve an unknown caller through the legacy registry and interactive adoption paths."""
    if caller.role == 'unknown' and _legacy_registry_em(caller):
        caller = caller._replace(role='em')
    if caller.role == 'unknown':
        caller = _adopt_interactive_agy(caller)
    if caller.role == 'unknown':
        caller = _adopt_interactive_grok(caller)
    if caller.role == 'unknown':
        caller = _adopt_interactive_muse(caller)
    if caller.role == 'unknown':
        caller = _adopt_interactive_mistral(caller)
    return caller


def require_queue_authority(cwd: str | None, session_id: str | None) -> Principal:
    """The verified principal a held submission fires with later, resolved now because the drain has no caller session.

    Only an EM or a launcher-granted headless EM qualifies; `session_id` is a claim that must equal the
    invoking session. Raises ValueError naming the refusal."""
    caller = caller_principal(cwd)
    if session_id is not None and caller.session_id != session_id:
        raise ValueError('The submitted session must match the actual invoking session.')
    caller = _resolve_em(caller)
    if caller.role == 'em':
        return caller
    if _grant_verified_headless_em(caller):
        return caller._replace(grant_verified=True)
    raise ValueError('Queueing a run requires a verified EM or a granted headless EM; caller role is ' + caller.role)


def require_fire_authority(script_path: str, expected: str | None, *, cwd: str | None,
                           native: bool, backend: str, submitted_session_id: str | None = None) -> Principal:
    """Protect native firing and explicit worker callers; retain legacy Claude admission.

    `submitted_session_id` is a claim, never authority: it must equal the actual invoking session, and
    the role still comes only from the registry row or the launcher grant for that session.
    """
    caller = caller_principal(cwd)
    if submitted_session_id is not None and caller.session_id != submitted_session_id:
        raise ValueError('The submitted session must match the actual invoking session.')
    caller = _resolve_em(caller)
    if caller.role == 'em':
        return caller
    if caller.role == 'workflow-agent':
        valid, reason = assigned_script_delegation(script_path, expected, caller.env, cwd=cwd, backend=backend)
        if valid:
            return caller
        raise ValueError('Workflow delegation refused: ' + reason)
    if _grant_verified_headless_em(caller):
        return caller._replace(grant_verified=True)
    codex = (caller.env.get('COORDINATOR_AGENT_VENDOR') == 'codex'
             or caller.env.get('COORDINATOR_AGENT_PROVIDER') == 'codex'
             or bool(caller.env.get('CODEX_THREAD_ID')))
    if native or codex or caller.role in ('worker', 'reviewer'):
        raise ValueError('Workflow fire requires a verified EM or this exact assigned-script delegation; caller role is '
                         + caller.role)
    if refusal := _fire_refusal('workflow.fire', caller):
        raise EngineFireRefused(refusal)
    # The existing Claude harness keeps its own admission and guard chain.
    # An unknown legacy caller is not relabelled as an EM here.
    return caller


def _explicit_worker_marker(env: dict) -> bool:
    from coordinator_core.session.agent_role import explicit_worker_marker
    return explicit_worker_marker(env)


def _legacy_registry_em(caller: Principal) -> bool:
    """True for a live, birth-verified registry row written before rows carried a role, whose host
    process is observed (not asserted) to be an interactive Codex EM launch. A row that records any
    role, including `unknown`, is never reclassified; an explicit worker marker always refuses."""
    if not caller.session_id or _explicit_worker_marker(caller.env):
        return False
    try:
        from coordinator_core.session import agent_role, host_session_registry
        row = host_session_registry.lookup(caller.session_id)
        if not isinstance(row, dict) or row.get('role') is not None:
            return False
        import psutil
        argv = psutil.Process(row['pid']).cmdline()
        if argv and Path(argv[0].replace('\\', '/')).stem.lower() == 'node':
            argv = argv[1:]
        payload = {'hook_event_name': 'SessionStart', 'source': 'startup', 'session_id': caller.session_id}
        return agent_role.classify(payload, caller.env, **agent_role.observed_cli_launch(argv)) == 'em'
    except Exception:
        return False


def _adopt_interactive_agy(caller: Principal) -> Principal:
    """Resolve an interactive Agy EM whose SessionStart registration never landed or was recorded unknown.

    Only a caller whose carried `ANTIGRAVITY_CONVERSATION_ID` is its own session id qualifies; the
    role is then re-derived through `role_for_caller` from a row built off the observed live `agy`
    process, so a headless `-p` run, a worker marker or a dead process stays unresolved."""
    from coordinator_core.session import core
    sid, env = caller.session_id, caller.env
    if not sid or _explicit_worker_marker(env) or env.get('COORDINATOR_PARENT_SESSION_ID'):
        return caller
    conv = env.get('ANTIGRAVITY_CONVERSATION_ID')
    if not conv or core.canonical_session_env_value('ANTIGRAVITY_CONVERSATION_ID', conv) != sid:
        return caller
    try:
        from coordinator_core.session import agent_role, host_session_registry
        if host_session_registry.adopt_agy_leg(sid, env) is None:
            return caller
        role = agent_role.role_for_caller(env, sid)
    except (ImportError, OSError, ValueError, TypeError):
        return caller
    return caller._replace(role=role) if role == 'em' else caller


def _adopt_interactive_grok(caller: Principal) -> Principal:
    """Resolve an interactive Grok EM whose SessionStart registration never landed.

    Only a caller whose carried `GROK_SESSION_ID` is its own session id qualifies; the role is then
    re-derived through `role_for_caller` from a row built off the live `grok` process named by Grok's
    own `active_sessions.json`, so a headless `-p` run, a worker marker, a parent-session marker or a
    dead process stays unresolved."""
    from coordinator_core.session import core
    sid, env = caller.session_id, caller.env
    if not sid or _explicit_worker_marker(env) or env.get('COORDINATOR_PARENT_SESSION_ID'):
        return caller
    raw = env.get('GROK_SESSION_ID')
    if not raw or core.canonical_session_env_value('GROK_SESSION_ID', raw) != sid:
        return caller
    try:
        from coordinator_core.session import agent_role, host_session_registry
        if host_session_registry.adopt_grok_session(sid, env) is None:
            return caller
        role = agent_role.role_for_caller(env, sid)
    except (ImportError, OSError, ValueError, TypeError):
        return caller
    return caller._replace(role=role) if role == 'em' else caller


def _adopt_interactive_muse(caller: Principal) -> Principal:
    """Resolve an interactive Muse EM whose SessionStart registration classified `unknown`.

    Only a caller whose carried `MUSE_SESSION_ID` is its own session id qualifies; the role is then
    re-derived through `role_for_caller` from a row rebuilt off the live `muse` process, so a headless
    `-p`/`exec` run, a worker marker, a parent-session marker or a dead process stays unresolved."""
    from coordinator_core.session import core
    sid, env = caller.session_id, caller.env
    if not sid or _explicit_worker_marker(env) or env.get('COORDINATOR_PARENT_SESSION_ID'):
        return caller
    raw = env.get('MUSE_SESSION_ID')
    if not raw or core.canonical_session_env_value('MUSE_SESSION_ID', raw) != sid:
        return caller
    try:
        from coordinator_core.session import agent_role, host_session_registry
        if host_session_registry.adopt_muse_session(sid, env) is None:
            return caller
        role = agent_role.role_for_caller(env, sid)
    except (ImportError, OSError, ValueError, TypeError):
        return caller
    return caller._replace(role=role) if role == 'em' else caller


def _adopt_interactive_mistral(caller: Principal) -> Principal:
    """Re-resolve a caller as an EM through its own live interactive Vibe session binding."""
    from coordinator_core.session import core
    sid, env = caller.session_id, caller.env
    if not sid or _explicit_worker_marker(env) or env.get('COORDINATOR_PARENT_SESSION_ID'):
        return caller
    raw = env.get('VIBE_SESSION_ID')
    if not raw or core.canonical_session_env_value('VIBE_SESSION_ID', raw) != sid:
        return caller
    try:
        from coordinator_core.session import agent_role, host_session_registry
        if host_session_registry.adopt_vibe_session(sid, env) is None:
            return caller
        role = agent_role.role_for_caller(env, sid)
    except (ImportError, OSError, ValueError, TypeError):
        return caller
    return caller._replace(role=role) if role == 'em' else caller


def _grant_verified_headless_em(caller: Principal) -> bool:
    """True for a launcher-granted headless codex|agy|grok EM; an explicit worker marker always refuses."""
    if not caller.session_id or _explicit_worker_marker(caller.env):
        return False
    from coordinator_core.ops.workflow_fire.headless_em_grant import headless_em_grant_matches
    return headless_em_grant_matches(caller.env, caller.session_id)


def assigned_script_delegation(script_path: str, expected: str | None,
                               caller_env: dict, *, cwd: str | None = None,
                               backend: str | None = None) -> tuple[bool, str]:
    """Require the same script, digest, receipt token and existing fire record.

    Ordinary operation parameters cannot supply a replacement receipt or fire
    record. No token, role or registry row is created by this check.
    """
    if not isinstance(expected, str) or re.fullmatch(r'[0-9a-f]{64}', expected) is None:
        return False, 'delegated execution requires the assigned script digest'
    try:
        script = Path(script_path).resolve(strict=True)
        repo = fire._resolve_target_repo(script, cwd)
        fire._assert_script_under_repo_root(script, repo)
        if hashlib.sha256(script.read_bytes()).hexdigest() != expected:
            return False, 'assigned script bytes changed'
        receipt = json.loads(script.with_name(script.name + '.emitted.json').read_text(encoding='utf-8'))
        if not isinstance(receipt, dict) or not fire_token_matches(receipt, caller_env):
            return False, 'assigned script receipt token does not match'
        fire_id = receipt.get('fire', {}).get('fire_id')
        if not isinstance(fire_id, str) or re.fullmatch(r'[0-9a-f]{32}', fire_id) is None:
            return False, 'assigned script receipt has no canonical fire handle'
        record = fire._read_record(fire._record_path(fire._registry_dir(repo), fire_id))
        if not isinstance(record, dict):
            return False, 'assigned fire record is missing'
        if record.get('fire_id') != fire_id or record.get('sha256') != expected:
            return False, 'assigned fire record does not bind this digest'
        recorded_script = record.get('script_path')
        if not isinstance(recorded_script, str) or Path(recorded_script).resolve() != script:
            return False, 'assigned fire record names a different script'
        recorded_repo = record.get('repo_root')
        if not isinstance(recorded_repo, str) or Path(recorded_repo).resolve() != Path(repo).resolve():
            return False, 'assigned fire record names a different repository'
        if record.get('state') not in ('pending', 'running'):
            return False, 'assigned fire is no longer active'
        owner = record.get('caller_session_id')
        if not isinstance(owner, str) or not owner or caller_env.get('COORDINATOR_PARENT_SESSION_ID') != owner:
            return False, 'assigned fire does not bind this worker parent'
        if backend is not None and record.get('backend') != backend:
            return False, 'assigned fire uses a different backend'
        return True, 'assigned script delegation verified'
    except (OSError, ValueError, TypeError, AttributeError, fire.RepoRootUnresolvableError,
            fire.ScriptOutsideRepoRootError):
        return False, 'assigned script delegation evidence is unreadable or invalid'


def _record_run_id(record: dict) -> str | None:
    """The run a fire record targets: `run_id`, else `emitted_root.run_id`, else the `<id>.workflow.mjs` basename."""
    value = record.get('run_id')
    if isinstance(value, str) and value:
        return value
    emitted = record.get('emitted_root')
    if isinstance(emitted, dict) and isinstance(emitted.get('run_id'), str) and emitted['run_id']:
        return emitted['run_id']
    for container in (record, emitted):
        if isinstance(container, dict) and isinstance(container.get('script_path'), str):
            name = container['script_path'].replace('\\', '/').rsplit('/', 1)[-1]
            if name.endswith('.workflow.mjs') and len(name) > len('.workflow.mjs'):
                return name[:-len('.workflow.mjs')]
    return None


def _caller_active_run_ids(root: Path, env: dict) -> set[str]:
    """Run ids of the caller's own active assigned fires among the registry's newest records.

    Cheap record filters (state, owning session) run before `assigned_script_delegation` reads any file."""
    import os

    from coordinator_core.ops.dispatch_emit import staged_stall

    owner = env.get('COORDINATOR_PARENT_SESSION_ID')
    registry = fire._registry_dir(str(root))
    listed = []
    with os.scandir(registry) as it:
        for entry in it:
            if entry.name.endswith('.json') and entry.is_file():
                stat = entry.stat()
                listed.append((stat.st_mtime, entry.path, (stat.st_mtime_ns, stat.st_size)))
    listed.sort(reverse=True)
    runs: set[str] = set()
    for _, rec_path, sig in listed[:staged_stall.MAX_FIRE_RECORDS]:
        record = staged_stall._fire_record(rec_path, sig)
        if not isinstance(record, dict) or record.get('state') not in ('pending', 'running'):
            continue
        if record.get('caller_session_id') != owner:
            continue
        found = _record_run_id(record)
        script, digest = record.get('script_path'), record.get('sha256')
        if found and isinstance(script, str) and Path(script).is_absolute() and assigned_script_delegation(
                script, digest, env, cwd=str(root))[0]:
            runs.add(found)
    return runs


def resolve_own_run_chain_emit(run_id: object, repo_root: object,
                               caller_env: dict) -> tuple[bool, str, str | None, Path | None]:
    """`(admitted, reason, run_id, root)` for a workflow-agent chain emit of the caller's own run.

    A named `run_id` must be one the caller holds an active assigned fire for. An omitted `run_id` is derived
    from the caller's own active assigned fires: exactly one distinct run is used; none or several refuse.
    Reuses `assigned_script_delegation`; creates no token, role or record. Fails closed; `run_id` and `root`
    are None on a refusal that precedes their resolution.
    """
    env = caller_env or {}
    if env.get('COORDINATOR_AGENT_ROLE') != 'workflow-agent' or not env.get('COORDINATOR_PARENT_SESSION_ID'):
        return False, 'chain emit caller is not a workflow agent with a parent session', None, None
    if not isinstance(repo_root, (str, Path)):
        return False, 'chain emit has no repository', None, None
    if run_id is not None and run_id != '' and not isinstance(run_id, str):
        return False, 'chain emit run id is not a string', None, None
    try:
        from coordinator_core.ops.dispatch_emit.minted_run import chained_child
        from coordinator_core.ops.dispatch_emit.staged_stall import MAX_FIRE_RECORDS, fire_records_for_run

        from coordinator_core.git.repo_root import git_common_dir
        from coordinator_core.lifecycle import main_worktree_root

        common = git_common_dir(str(repo_root))
        root = Path(main_worktree_root(Path(common))) if common else Path(repo_root)
        if isinstance(run_id, str) and run_id:
            target = run_id
        else:
            owned = _caller_active_run_ids(root, env)
            if not owned:
                return False, ('caller holds no active assigned fire for this run '
                               f'(newest {MAX_FIRE_RECORDS} fire records checked)'), None, root
            if len(owned) > 1:
                return False, 'caller owns several active runs; name run_id', None, root
            target = next(iter(owned))
        if chained_child(root, target) is not None:
            return False, 'run already has a chained child', target, root
        for _, record in fire_records_for_run(root, target):
            script, digest = record.get('script_path'), record.get('sha256')
            if isinstance(script, str) and Path(script).is_absolute() and assigned_script_delegation(
                    script, digest, env, cwd=str(root))[0]:
                return True, 'own-run assigned fire verified', target, root
    except (OSError, ValueError, TypeError, AttributeError, ImportError, KeyError, LookupError):
        return False, 'own-run chain emit evidence is unreadable or invalid', None, None
    return False, 'caller holds no active assigned fire for this run', target, root


def resolve_own_launcher_child_emit(run_id: object, repo_root: object, caller_env: dict) -> tuple[bool, str]:
    """`(admitted, reason)` for a workflow-agent launcher-child emit naming `run_id`.

    Admitted only when the caller's parent session holds an active, verified assigned fire of a
    `scratch/warp/<parent_id>.launcher.workflow.mjs` script whose CHILDREN literal names `run_id`, and
    `run_id`'s run token is live. Creates no token, role or record; fails closed.
    """
    env = caller_env or {}
    if env.get('COORDINATOR_AGENT_ROLE') != 'workflow-agent' or not env.get('COORDINATOR_PARENT_SESSION_ID'):
        return False, 'launcher-child emit caller is not a workflow agent with a parent session'
    if not isinstance(run_id, str) or not run_id or not isinstance(repo_root, (str, Path)):
        return False, 'launcher-child emit names no run or repository'
    try:
        import os

        from coordinator_core.git.repo_root import git_common_dir
        from coordinator_core.lifecycle import main_worktree_root
        from coordinator_core.ops.dispatch_emit import run_token, staged_stall
        from coordinator_core.ops.dispatch_emit.fan_launcher import launcher_rel

        common = git_common_dir(str(repo_root))
        root = Path(main_worktree_root(Path(common))) if common else Path(repo_root)
        if not run_token.is_live(root, run_id):
            return False, 'launcher-child run token is not live'
        owner = env['COORDINATOR_PARENT_SESSION_ID']
        listed = []
        with os.scandir(fire._registry_dir(str(root))) as it:
            for entry in it:
                if entry.name.endswith('.json') and entry.is_file():
                    stat = entry.stat()
                    listed.append((stat.st_mtime, entry.path, (stat.st_mtime_ns, stat.st_size)))
        listed.sort(reverse=True)
        suffix = '.launcher.workflow.mjs'
        for _, rec_path, sig in listed[:staged_stall.MAX_FIRE_RECORDS]:
            record = staged_stall._fire_record(rec_path, sig)
            if not isinstance(record, dict) or record.get('state') not in ('pending', 'running'):
                continue
            if record.get('caller_session_id') != owner:
                continue
            script, digest = record.get('script_path'), record.get('sha256')
            if not isinstance(script, str) or not Path(script).is_absolute():
                continue
            name = Path(script).name
            parent_id = name[:-len(suffix)] if name.endswith(suffix) else ''
            if not parent_id or Path(script).resolve() != (root / launcher_rel(parent_id)).resolve():
                continue
            if not assigned_script_delegation(script, digest, env, cwd=str(root))[0]:
                continue
            match = re.search(r'^const CHILDREN = (.*);$', Path(script).read_text(encoding='utf-8'), re.M)
            children = json.loads(match.group(1)) if match else []
            if any(isinstance(c, dict) and c.get('run_id') == run_id for c in children):
                return True, 'own-run launcher child verified'
    except (OSError, ValueError, TypeError, AttributeError, ImportError, KeyError, LookupError):
        return False, 'launcher-child emit evidence is unreadable or invalid'
    return False, 'caller holds no active launcher fire naming this run'


def own_run_chain_emit_delegation(run_id: object, repo_root: object, caller_env: dict) -> tuple[bool, str]:
    """True when a workflow-agent caller holds its own active assigned fire for `run_id` (derived when omitted) and no child of that run exists."""
    return resolve_own_run_chain_emit(run_id, repo_root, caller_env)[:2]


if __name__ == '__main__':
    _main()
