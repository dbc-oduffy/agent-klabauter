import pytest

from coordinator_core.ops.workflow_fire import authority
from coordinator_core.session import agent_role, core
from coordinator_core.session.caller_env import bind_caller_env
from pathlib import Path


@pytest.mark.parametrize('role', ['worker', 'reviewer', 'workflow-agent', 'unknown'])
def test_non_em_submit_is_recorded_not_refused(monkeypatch: pytest.MonkeyPatch, role) -> None:
    from coordinator_core import guard_advisory_counter
    fired = []
    monkeypatch.setattr(guard_advisory_counter, 'record_advisory_fire', lambda *a: fired.append(a))
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal('actual', role, {}))
    assert authority.require_submission_em('actual', '.') is None
    assert fired == [('submit-engine-ask-non-em', 'actual', '.')]
    assert authority.require_submission_em('other', '.') is not None


@pytest.mark.parametrize('env', [{'COORDINATOR_AGENT_WORKER': '1'}, {'COORDINATOR_PARENT_SESSION_ID': 'p'}])
def test_marked_non_em_submit_is_refused_not_recorded(monkeypatch: pytest.MonkeyPatch, env) -> None:
    from coordinator_core import guard_advisory_counter
    fired = []
    monkeypatch.setattr(guard_advisory_counter, 'record_advisory_fire', lambda *a: fired.append(a))
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal('actual', 'worker', env))
    assert 'engine-fire-refused' in authority.require_submission_em('actual', '.')
    assert fired == []


def test_em_submit_records_no_advisory(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import guard_advisory_counter
    fired = []
    monkeypatch.setattr(guard_advisory_counter, 'record_advisory_fire', lambda *a: fired.append(a))
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal('actual', 'em', {}))
    assert authority.require_submission_em('actual', '.') is None
    assert fired == []


def test_root_codex_exec_registered_em_is_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry
    sid = '00000000-0000-4000-8000-000000000002'
    payload = {'hook_event_name': 'SessionStart', 'session_id': sid, 'source': 'startup'}
    role = agent_role.classify(payload, {'CODEX_THREAD_ID': sid}, **agent_role.observed_cli_launch(['codex', 'exec', '-']))
    monkeypatch.setattr(host_session_registry, 'lookup', lambda s: {'session_id': sid, 'role': role})
    monkeypatch.setattr(authority, 'caller_principal',
                        lambda *a: authority.Principal(sid, agent_role.role_for_caller({}, sid), {}))
    assert role == 'em'
    assert authority.require_submission_em(sid, '.') is None


def test_verified_em_cannot_impersonate_another_submission_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal('actual', 'em', {}))
    assert authority.require_submission_em('other', '.') is not None
    assert authority.require_submission_em('actual', '.') is None


def test_worker_cannot_select_legacy_claude_to_evade_fire_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal('worker', 'worker', {}))
    with pytest.raises(ValueError, match='verified EM'):
        authority.require_fire_authority('unused.mjs', None, cwd=None, native=False, backend='claude')


def test_unknown_native_caller_is_not_promoted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal('', 'unknown', {}))
    with pytest.raises(ValueError, match='unknown'):
        authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')


def test_actual_carried_context_beats_daemon_em_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('COORDINATOR_AGENT_ROLE', 'em')
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: 'actual-worker')
    observed = []
    monkeypatch.setattr(agent_role, 'role_for_caller',
                        lambda env, sid: observed.append((dict(env), sid)) or env.get('COORDINATOR_AGENT_ROLE', 'unknown'))
    with core.warm_served_request(), bind_caller_env({'COORDINATOR_AGENT_ROLE': 'worker'}):
        assert authority.caller_principal().role == 'worker'
    assert observed == [({'COORDINATOR_AGENT_ROLE': 'worker'}, 'actual-worker')]


def test_missing_new_warm_context_does_not_borrow_daemon_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('COORDINATOR_AGENT_ROLE', 'em')
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: '')
    with core.warm_served_request():
        caller = authority.caller_principal()
    assert caller.role == 'unknown' and caller.env == {}


def _headless(monkeypatch, tmp_path, family, extra_env=None, token_env: bool = True, role: str = 'worker') -> None:
    from coordinator_core.ops.workflow_fire import headless_em_grant as grant
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path))
    sid = 'headless-' + family
    token = grant.write_headless_em_grant(sid, family)
    env = {'CODEX_THREAD_ID': sid} if family == 'codex' else {}
    if token_env:
        env[grant.HEADLESS_EM_TOKEN_ENV] = token
    env.update(extra_env or {})
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal(sid, role, env))


def _fire():
    return authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')


@pytest.mark.parametrize('family', ['codex', 'agy', 'grok'])
def test_grant_verified_headless_em_fires(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, family) -> None:
    _headless(monkeypatch, tmp_path, family)
    assert _fire().session_id == 'headless-' + family


@pytest.mark.parametrize('family', ['codex', 'agy', 'grok'])
def test_grant_verified_headless_em_is_its_own_fire_record_caller(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, family) -> None:
    _headless(monkeypatch, tmp_path, family, {'COORDINATOR_PARENT_SESSION_ID': 'someone-else'})
    assert authority.fire_record_caller_session_id(_fire()) == 'headless-' + family


def test_unverified_principal_inherits_parent_as_fire_record_caller() -> None:
    worker = authority.Principal('w', 'worker', {'COORDINATOR_PARENT_SESSION_ID': 'parent'})
    assert authority.fire_record_caller_session_id(worker) == 'parent'
    assert authority.fire_record_caller_session_id(authority.Principal('w', 'worker', {})) is None


@pytest.mark.parametrize('family', ['codex', 'agy', 'grok'])
def test_unverified_headless_session_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, family) -> None:
    _headless(monkeypatch, tmp_path, family, token_env=False)
    with pytest.raises(ValueError, match='verified EM'):
        _fire()


def test_wrong_token_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire.headless_em_grant import HEADLESS_EM_TOKEN_ENV
    _headless(monkeypatch, tmp_path, 'codex', {HEADLESS_EM_TOKEN_ENV: 'forged'})
    with pytest.raises(ValueError, match='verified EM'):
        _fire()


@pytest.mark.parametrize('marker', [{'COORDINATOR_AGENT_WORKER': '1'}, {'COORDINATOR_AGENT_ROLE': 'worker'},
                                    {'COORDINATOR_AGENT_ROLE': 'reviewer'}])
def test_worker_marker_is_refused_despite_valid_grant(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker) -> None:
    _headless(monkeypatch, tmp_path, 'codex', marker)
    with pytest.raises(ValueError, match='verified EM'):
        _fire()


_LEGACY_SID = '00000000-0000-4000-8000-000000000009'


def _legacy_row(monkeypatch, row, argv, env=None, sid=_LEGACY_SID) -> None:
    from coordinator_core.session import host_session_registry
    import psutil
    monkeypatch.setattr(host_session_registry, 'lookup', lambda s: row)
    monkeypatch.setattr(psutil, 'Process', lambda pid: type('P', (), {'cmdline': lambda self: argv})())
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal(sid, 'unknown', env or {}))


_EM_ARGV = ['node', 'codex.js']


def test_roleless_live_row_on_an_observed_em_host_fires(monkeypatch: pytest.MonkeyPatch) -> None:
    _legacy_row(monkeypatch, {'session_id': _LEGACY_SID, 'pid': 7}, _EM_ARGV)
    caller = authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex',
                                              submitted_session_id=_LEGACY_SID)
    assert caller.role == 'em' and caller.session_id == _LEGACY_SID


@pytest.mark.parametrize('row,argv,env', [
    ({'session_id': _LEGACY_SID, 'pid': 7, 'role': 'unknown'}, _EM_ARGV, {}),   # recorded role is never reclassified
    ({'session_id': _LEGACY_SID, 'pid': 7}, ['node', 'codex.js', 'exec', '-'], {'COORDINATOR_PARENT_SESSION_ID': 'p'}),  # engine-issued worker
    ({'session_id': _LEGACY_SID, 'pid': 7}, _EM_ARGV, {'COORDINATOR_AGENT_WORKER': '1'}),
    (None, _EM_ARGV, {}),  # no registry row: a caller string alone grants nothing
])
def test_unverified_family_em_caller_is_still_refused(monkeypatch: pytest.MonkeyPatch, row, argv, env) -> None:
    _legacy_row(monkeypatch, row, argv, env)
    with pytest.raises(ValueError, match='verified EM'):
        authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex',
                                         submitted_session_id=_LEGACY_SID)


def test_submitted_session_that_is_not_the_invoker_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(authority, 'caller_principal', lambda *a: authority.Principal('actual', 'em', {}))
    with pytest.raises(ValueError, match='must match'):
        authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex',
                                         submitted_session_id='someone-elses-em')


@pytest.fixture
def live_claude_em(monkeypatch: pytest.MonkeyPatch) -> str:
    from types import SimpleNamespace
    from coordinator_core.session import host_session_registry, harness_registry
    sid = '00000000-0000-4000-8000-0000000000c2'
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: sid)
    monkeypatch.setattr(host_session_registry, 'lookup', lambda s: None)
    monkeypatch.setattr(harness_registry, 'lookup',
                        lambda s: SimpleNamespace(pid=4242, start_epoch=1.0) if s == sid else None)
    monkeypatch.setattr(core, 'stable_pid_alive', lambda pid, **kw: True)
    return sid


def test_claude_em_fires_native_codex_headless(live_claude_em) -> None:
    with core.warm_served_request(), bind_caller_env({}):
        principal = authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')
    assert principal.role == 'em' and principal.session_id == live_claude_em
    assert authority.fire_record_caller_session_id(principal) == live_claude_em


@pytest.mark.parametrize('env', [{'COORDINATOR_AGENT_WORKER': '1'}, {'COORDINATOR_AGENT_ROLE': 'worker'}])
def test_worker_marked_claude_session_is_still_refused(live_claude_em, env) -> None:
    with core.warm_served_request(), bind_caller_env(env):
        with pytest.raises(ValueError, match='verified EM'):
            authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')


@pytest.mark.parametrize('env,expected', [
    ({'COORDINATOR_AGENT_WORKER': 'yes'}, True),
    ({'COORDINATOR_AGENT_ROLE': 'reviewer'}, True),
    ({'COORDINATOR_AGENT_ROLE': 'em'}, False),
    ({}, False),
])
def test_refusal_surface_shares_the_role_source_marker_set(env, expected) -> None:
    assert authority._explicit_worker_marker(env) is expected is agent_role.explicit_worker_marker(env)


_AGY_SID = '5f30ae34-9887-4080-8d72-e61aaac0cedb'


@pytest.fixture
def agy_leg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An interactive agy conversation with a leg record but no registry row."""
    import json
    import psutil
    from types import SimpleNamespace
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path))
    for var in ('COORDINATOR_AGENT_WORKER', 'COORDINATOR_AGENT_ROLE'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: _AGY_SID)
    monkeypatch.setattr(core, 'stable_pid_alive', lambda *a, **k: True)
    monkeypatch.setattr(core, 'ensure_session', lambda *a, **k: None)
    (tmp_path / 'work').mkdir()
    legs = tmp_path / 'unimatrix' / 'agy-legs'
    legs.mkdir(parents=True)
    (legs / f'{_AGY_SID}.json').write_text(
        json.dumps({'conversation': _AGY_SID, 'agy_pid': 501, 'cwd': str(tmp_path / 'work')}), encoding='utf-8')

    def host(name, argv):
        proc = SimpleNamespace(pid=501, name=lambda: name, cmdline=lambda: list(argv), create_time=lambda: 1.0)
        monkeypatch.setattr(psutil, 'Process', lambda p: proc)
    return host


def _agy_fire(env):
    with core.warm_served_request(), bind_caller_env(env):
        return authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')


@pytest.mark.parametrize('name,argv', [
    ('agy.exe', ['agy.exe', '--dangerously-skip-permissions']),
    ('agy', ['agy', '--dangerously-skip-permissions']),
])
def test_interactive_agy_session_without_a_registry_row_fires_as_em(agy_leg, name, argv) -> None:
    agy_leg(name, argv)
    principal = _agy_fire({'ANTIGRAVITY_CONVERSATION_ID': _AGY_SID})
    assert principal.role == 'em' and principal.session_id == _AGY_SID
    assert authority.fire_record_caller_session_id(principal) == _AGY_SID


@pytest.mark.parametrize('name,argv,env', [
    ('agy', ['agy', '-p', 'task'], {'ANTIGRAVITY_CONVERSATION_ID': _AGY_SID}),                 # headless run
    ('agy', ['agy'], {}),                                                                       # session id not carried as agy's own
    ('agy', ['agy'], {'ANTIGRAVITY_CONVERSATION_ID': '00000000-0000-4000-8000-000000000001'}),  # another conversation
    ('agy', ['agy'], {'ANTIGRAVITY_CONVERSATION_ID': _AGY_SID, 'COORDINATOR_AGENT_WORKER': '1'}),
    ('agy', ['agy'], {'ANTIGRAVITY_CONVERSATION_ID': _AGY_SID, 'COORDINATOR_PARENT_SESSION_ID': 'p'}),
])
def test_agy_caller_without_verified_interactive_evidence_is_still_refused(agy_leg, name, argv, env) -> None:
    agy_leg(name, argv)
    with pytest.raises(ValueError, match='verified EM'):
        _agy_fire(env)


_GROK_SID = '01a21334-b3fa-70b0-b317-abd3a378a142'


@pytest.fixture
def grok_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An interactive grok session listed in active_sessions.json with no host-sessions row."""
    import json
    import psutil
    from types import SimpleNamespace
    home = tmp_path / 'grok-home'
    home.mkdir()
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path))
    monkeypatch.setenv('GROK_HOME', str(home))
    for var in ('COORDINATOR_AGENT_WORKER', 'COORDINATOR_AGENT_ROLE'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: _GROK_SID)
    monkeypatch.setattr(core, 'stable_pid_alive', lambda *a, **k: True)
    monkeypatch.setattr(core, 'ensure_session', lambda *a, **k: None)
    (tmp_path / 'work').mkdir()
    (home / 'active_sessions.json').write_text(
        json.dumps([{'session_id': _GROK_SID, 'pid': 601, 'cwd': str(tmp_path / 'work')}]), encoding='utf-8')

    def host(name, argv, running=True):
        proc = SimpleNamespace(pid=601, name=lambda: name, cmdline=lambda: list(argv), create_time=lambda: 1.0,
                               is_running=lambda: running)
        monkeypatch.setattr(psutil, 'Process', lambda p: proc)
    return host


def _grok_fire(env):
    with core.warm_served_request(), bind_caller_env(env):
        return authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')


@pytest.mark.parametrize('name,argv', [
    ('grok', ['/opt/grok/bin/grok', '--dangerously-skip-permissions', '--model', 'grok-4']),
    ('grok.exe', ['grok.exe', '--dangerously-skip-permissions']),
])
def test_interactive_grok_session_without_a_registry_row_fires_as_em(grok_session, name, argv) -> None:
    grok_session(name, argv)
    principal = _grok_fire({'GROK_SESSION_ID': _GROK_SID})
    assert principal.role == 'em' and principal.session_id == _GROK_SID
    assert authority.fire_record_caller_session_id(principal) == _GROK_SID


@pytest.mark.parametrize('name,argv,env,running', [
    ('grok', ['grok', '-p', 'task'], {'GROK_SESSION_ID': _GROK_SID}, True),                    # headless run
    ('grok', ['grok'], {}, True),                                                              # session id not carried as grok's own
    ('grok', ['grok'], {'GROK_SESSION_ID': '00000000-0000-4000-8000-000000000001'}, True),     # another session
    ('grok', ['grok'], {'GROK_SESSION_ID': _GROK_SID, 'COORDINATOR_AGENT_WORKER': '1'}, True),
    ('grok', ['grok'], {'GROK_SESSION_ID': _GROK_SID, 'COORDINATOR_PARENT_SESSION_ID': 'p'}, True),
    ('grok', ['grok'], {'GROK_SESSION_ID': _GROK_SID}, False),                                 # dead process
    ('bash', ['bash'], {'GROK_SESSION_ID': _GROK_SID}, True),                                  # pid is not a grok host
])
def test_grok_caller_without_verified_interactive_evidence_is_still_refused(grok_session, name, argv, env, running) -> None:
    grok_session(name, argv, running)
    with pytest.raises(ValueError, match='verified EM'):
        _grok_fire(env)


@pytest.fixture
def vibe_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import json
    from types import SimpleNamespace

    import psutil

    raw = 'native-vibe-session'
    sid = core.canonical_session_env_value('VIBE_SESSION_ID', raw)
    home = tmp_path / 'vibe home'
    logs = home / 'logs' / 'session'
    meta = logs / 'unified' / sid / 'meta.json'
    lock = logs / 'active' / f'{sid}.lock.json'
    meta.parent.mkdir(parents=True)
    lock.parent.mkdir(parents=True)
    meta.write_text(json.dumps({'session_id': sid, 'origin_directory': str(tmp_path)}), encoding='utf-8')
    lock.write_text(json.dumps({'session_id': raw, 'process_id': 701}), encoding='utf-8')
    monkeypatch.setenv('VIBE_HOME', str(home))
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path))
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: sid)
    monkeypatch.setattr(core, 'ensure_session', lambda *a, **k: None)
    monkeypatch.setattr(core, 'stable_pid_alive', lambda *a, **k: True)

    argv = ['vibe']
    proc = SimpleNamespace(pid=701, name=lambda: 'vibe', cmdline=lambda: argv,
                           create_time=lambda: 1.0, is_running=lambda: True, parents=lambda: [])
    monkeypatch.setattr(psutil, 'Process', {701: proc}.__getitem__)
    return sid, raw, lock, argv


@pytest.mark.parametrize('entry', ['fire', 'queue'])
def test_interactive_vibe_without_a_registry_row_is_adopted(vibe_session, tmp_path: Path, entry) -> None:
    sid, raw, _, _ = vibe_session
    row = tmp_path / 'host-sessions' / 'mistral' / f'{sid}.json'
    assert not row.exists()
    with core.warm_served_request(), bind_caller_env({'VIBE_SESSION_ID': raw}):
        principal = _fire() if entry == 'fire' else authority.require_queue_authority(None, sid)
    assert principal.role == 'em' and principal.session_id == sid
    assert authority.fire_record_caller_session_id(principal) == sid
    assert row.is_file()


@pytest.mark.parametrize('case', ['provider-only', 'wrong-session', 'missing-lock', 'headless', 'worker', 'parent'])
def test_vibe_without_verified_interactive_evidence_is_refused(vibe_session, tmp_path: Path, case) -> None:
    sid, raw, lock, argv = vibe_session
    env = {'VIBE_SESSION_ID': raw}
    if case == 'provider-only':
        env = {'COORDINATOR_AGENT_PROVIDER': 'mistral'}
    elif case == 'wrong-session':
        env['VIBE_SESSION_ID'] = 'different-session'
    elif case == 'missing-lock':
        lock.unlink()
    elif case == 'headless':
        argv.extend(['-p', 'task'])
    elif case == 'worker':
        env['COORDINATOR_AGENT_WORKER'] = '1'
    elif case == 'parent':
        env['COORDINATOR_PARENT_SESSION_ID'] = 'parent'

    with core.warm_served_request(), bind_caller_env(env):
        with pytest.raises(ValueError, match='verified EM'):
            _fire()
        with pytest.raises(ValueError, match='verified EM'):
            authority.require_queue_authority(None, sid)
    assert not (tmp_path / 'host-sessions' / 'mistral' / f'{sid}.json').exists()


def test_vibe_adoption_does_not_override_role_reresolution(vibe_session, monkeypatch: pytest.MonkeyPatch) -> None:
    sid, raw, _, _ = vibe_session
    from coordinator_core.session import host_session_registry
    monkeypatch.setattr(agent_role, 'role_for_caller', lambda env, session_id: 'unknown')
    with core.warm_served_request(), bind_caller_env({'VIBE_SESSION_ID': raw}):
        with pytest.raises(ValueError, match='verified EM'):
            _fire()
    assert host_session_registry.lookup(sid)['role'] == 'em'


def test_token_forwarded_via_caller_env_reaches_fire_authority(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from coordinator_core.ops.workflow_fire import headless_em_grant as grant
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path))
    sid = 'headless-forwarded'
    token = grant.write_headless_em_grant(sid, 'agy')
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: sid)
    monkeypatch.setattr(agent_role, 'role_for_caller', lambda env, s: 'unknown')
    with core.warm_served_request(), bind_caller_env({grant.HEADLESS_EM_TOKEN_ENV: token}):
        assert authority.require_fire_authority('unused.mjs', None, cwd=None, native=True,
                                                backend='codex').session_id == sid
    with core.warm_served_request(), bind_caller_env({grant.HEADLESS_EM_TOKEN_ENV: 'forged'}):
        with pytest.raises(ValueError, match='verified EM'):
            authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')


_MUSE_SID = '5a1c0de2-1111-4222-8333-444455556666'


@pytest.fixture
def muse_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A registered muse session whose row classified unknown; the live host argv is set per test."""
    import psutil
    from types import SimpleNamespace
    from coordinator_core.session import host_session_registry
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path))
    for var in ('COORDINATOR_AGENT_WORKER', 'COORDINATOR_AGENT_ROLE'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: _MUSE_SID)
    monkeypatch.setattr(core, 'stable_pid_alive', lambda *a, **k: True)
    monkeypatch.setattr(core, 'ensure_session', lambda *a, **k: None)
    (tmp_path / 'work').mkdir()

    def make(name, argv, running=True):
        return SimpleNamespace(pid=601, name=lambda: name, cmdline=lambda: list(argv), create_time=lambda: 1.0,
                               is_running=lambda: running, parents=lambda: [])

    first = make('muse-bin-1.4.25', ['muse-bin-1.4.25', '-p', 'task'])
    first.parents = lambda: [first]
    monkeypatch.setattr(psutil, 'Process', lambda p: first)
    row = host_session_registry.register_current(
        {'session_id': _MUSE_SID, 'cwd': str(tmp_path / 'work'), 'provider': 'muse',
         'hook_event_name': 'SessionStart', 'source': 'startup'})
    assert row['role'] == 'unknown'

    def host(name, argv, running=True):
        proc = make(name, argv, running)
        monkeypatch.setattr(psutil, 'Process', lambda p: proc)
    return host


def _muse_fire(env):
    with core.warm_served_request(), bind_caller_env(env):
        return authority.require_fire_authority('unused.mjs', None, cwd=None, native=True, backend='codex')


def test_unknown_role_muse_session_with_a_live_interactive_host_fires_as_em(muse_session) -> None:
    muse_session('muse-bin-1.4.25', ['muse-bin-1.4.25', '--contributor-mode', 'off'])
    principal = _muse_fire({'MUSE_SESSION_ID': _MUSE_SID})
    assert principal.role == 'em' and principal.session_id == _MUSE_SID


@pytest.mark.parametrize('name,argv,env,running', [
    ('muse-bin-1.4.25', ['muse-bin-1.4.25', '-p', 'task'], {'MUSE_SESSION_ID': _MUSE_SID}, True),      # headless host
    ('muse-bin-1.4.25', ['muse-bin-1.4.25', 'exec', 'task'], {'MUSE_SESSION_ID': _MUSE_SID}, True),    # exec host
    ('muse-bin-1.4.25', ['muse-bin-1.4.25'], {'MUSE_SESSION_ID': _MUSE_SID}, False),                   # dead host
    ('muse-bin-1.4.25', ['muse-bin-1.4.25'], {}, True),                                                # id not carried as muse's own
    ('muse-bin-1.4.25', ['muse-bin-1.4.25'], {'MUSE_SESSION_ID': _MUSE_SID, 'COORDINATOR_AGENT_WORKER': '1'}, True),
    ('muse-bin-1.4.25', ['muse-bin-1.4.25'], {'MUSE_SESSION_ID': _MUSE_SID, 'COORDINATOR_PARENT_SESSION_ID': 'p'}, True),
])
def test_muse_caller_without_verified_interactive_evidence_is_still_refused(muse_session, name, argv, env, running) -> None:
    muse_session(name, argv, running)
    with pytest.raises(ValueError, match='verified EM'):
        _muse_fire(env)


_CODEX_SID = '019e0000-0000-7000-8000-000000000001'


def _session_only(monkeypatch: pytest.MonkeyPatch, env, mapping, calls) -> None:
    from coordinator_core.session import host_session_registry
    monkeypatch.setattr(core, 'attributable_session_id', lambda *a: '')
    monkeypatch.setattr(agent_role, 'role_for_caller',
                        lambda e, sid: 'em' if sid and e.get('CODEX_THREAD_ID') == sid else 'unknown')

    def fake(session_id, pid, directory=None):
        calls.append(session_id)
        return mapping.get(session_id)
    monkeypatch.setattr(host_session_registry, 'codex_thread_for_session', fake)
    monkeypatch.setattr('coordinator_core.session.caller_env.effective_caller_env', lambda: dict(env))


def test_session_id_only_shell_resolves_the_registered_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    _session_only(monkeypatch, {'CODEX_SESSION_ID': _CODEX_SID}, {_CODEX_SID: _CODEX_SID}, calls)
    caller = authority.caller_principal()
    assert (caller.session_id, caller.role, caller.env['CODEX_THREAD_ID']) == (_CODEX_SID, 'em', _CODEX_SID)


@pytest.mark.parametrize('sid', ['00000000-0000-4000-8000-0000000000ff', 'not-a-uuid'])
def test_foreign_or_unregistered_session_id_stays_unknown(monkeypatch: pytest.MonkeyPatch, sid) -> None:
    calls: list = []
    _session_only(monkeypatch, {'CODEX_SESSION_ID': sid}, {_CODEX_SID: _CODEX_SID}, calls)
    caller = authority.caller_principal()
    assert caller.session_id == '' and caller.role == 'unknown' and 'CODEX_THREAD_ID' not in caller.env


def test_both_ids_set_keeps_the_thread_id_and_skips_the_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    env = {'CODEX_SESSION_ID': _CODEX_SID, 'CODEX_THREAD_ID': 'other-thread'}
    _session_only(monkeypatch, env, {_CODEX_SID: _CODEX_SID}, calls)
    caller = authority.caller_principal()
    assert caller.env['CODEX_THREAD_ID'] == 'other-thread' and calls == [] and caller.role == 'unknown'


def test_warm_request_never_maps_the_session_id(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    _session_only(monkeypatch, {'CODEX_SESSION_ID': _CODEX_SID}, {_CODEX_SID: _CODEX_SID}, calls)
    with core.warm_served_request():
        caller = authority.caller_principal()
    assert calls == [] and caller.session_id == '' and caller.role == 'unknown'


def test_fallback_keeps_the_role_the_registry_gives(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list = []
    env = {'CODEX_SESSION_ID': _CODEX_SID, 'COORDINATOR_AGENT_ROLE': 'worker'}
    _session_only(monkeypatch, env, {_CODEX_SID: _CODEX_SID}, calls)
    monkeypatch.setattr(agent_role, 'role_for_caller',
                        lambda e, sid: 'worker' if e.get('COORDINATOR_AGENT_ROLE') == 'worker' else 'em')
    assert authority.caller_principal().role == 'worker'
