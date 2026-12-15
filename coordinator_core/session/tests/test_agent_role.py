import pytest
from coordinator_core.session import agent_role
from coordinator_core.session.agent_role import classify
SID = "00000000-0000-4000-8000-000000000001"
BASE = {"hook_event_name":"SessionStart", "session_id":SID, "source":"startup"}

@pytest.mark.parametrize('env,observed,expected', [
    ({}, {}, 'unknown'),
    ({'COORDINATOR_JOB_MODE':'cron'}, {'native_main':True}, 'unknown'),
    ({'COORDINATOR_JOB_MODE':'interactive'}, {}, 'unknown'),
    ({'COORDINATOR_AGENT_ROLE':'em'}, {'native_main':True,'exec_worker':True}, 'worker'),
    ({'COORDINATOR_AGENT_ROLE':'em','COORDINATOR_AGENT_WORKER':'1'}, {'native_main':True}, 'worker'),
    ({'COORDINATOR_AGENT_ROLE':'invalid'}, {'native_main':True}, 'unknown'),
])
def test_unknown_or_unattended_launch_never_auto_promotes(env, observed, expected):
    assert classify(BASE, env, **observed) == expected


@pytest.mark.parametrize('explicit,registered,expected', [
    ('worker','em','worker'), ('workflow-agent','em','workflow-agent'),
    ('reviewer','em','reviewer'), ('unknown','em','unknown'),
    ('invalid','em','unknown'), ('em','worker','worker'),
    ('em',None,'unknown'), (None,'em','em'), (None,None,'unknown'),
])
def test_caller_authority_never_uses_parent_or_daemon_role(monkeypatch, explicit, registered, expected):
    from coordinator_core.session.agent_role import role_for_caller
    from coordinator_core.session import host_session_registry
    row = {'session_id':SID,'role':registered} if registered else None
    monkeypatch.setattr(host_session_registry,'lookup',lambda sid:row)
    env = {'COORDINATOR_AGENT_ROLE':explicit} if explicit else {}
    assert role_for_caller(env,SID)==expected


def test_legacy_worker_marker_overrides_registered_em(monkeypatch):
    from coordinator_core.session.agent_role import role_for_caller
    from coordinator_core.session import host_session_registry
    monkeypatch.setattr(host_session_registry,'lookup',lambda sid:{'session_id':SID,'role':'em'})
    assert role_for_caller({'COORDINATOR_AGENT_WORKER':'1','COORDINATOR_AGENT_ROLE':'em'},SID)=='worker'


def test_explicit_em_marker_alone_does_not_establish_native_main():
    from coordinator_core.session.agent_role import classify
    assert classify({"hook_event_name":"SessionStart", "source":"startup", "session_id":"e29b1cb1-ddaa-44fe-9918-ece1b81fd341"}, {"COORDINATOR_AGENT_ROLE":"em"}) == "unknown"


@pytest.fixture
def harness_row(monkeypatch):
    """A live top-level Claude harness row for SID and no Codex external row."""
    from types import SimpleNamespace
    from coordinator_core.session import core, host_session_registry, harness_registry
    monkeypatch.setattr(host_session_registry, 'lookup', lambda sid: None)
    monkeypatch.setattr(harness_registry, 'lookup',
                        lambda sid: SimpleNamespace(pid=4242, start_epoch=1.0) if sid == SID else None)
    monkeypatch.setattr(core, 'stable_pid_alive', lambda pid, **kw: True)


@pytest.mark.parametrize('env,expected', [
    ({}, 'em'),
    ({'COORDINATOR_AGENT_WORKER': '1'}, 'worker'),
    ({'COORDINATOR_AGENT_WORKER': 'true', 'COORDINATOR_AGENT_ROLE': 'em'}, 'worker'),
    ({'COORDINATOR_AGENT_ROLE': 'worker'}, 'worker'),
    ({'COORDINATOR_PARENT_SESSION_ID': SID}, 'unknown'),
    ({'COORDINATOR_AGENT_ROLE': 'em'}, 'em'),
])
def test_live_harness_row_is_positive_em_evidence_unless_marked(harness_row, env, expected):
    from coordinator_core.session.agent_role import role_for_caller
    assert role_for_caller(env, SID) == expected


def test_absent_harness_row_or_dead_pid_is_unknown(harness_row, monkeypatch):
    from coordinator_core.session import core
    from coordinator_core.session.agent_role import role_for_caller
    assert role_for_caller({}, '00000000-0000-4000-8000-0000000000ff') == 'unknown'
    monkeypatch.setattr(core, 'stable_pid_alive', lambda pid, **kw: False)
    assert role_for_caller({}, SID) == 'unknown'


def test_codex_external_record_in_harness_snapshot_is_not_claude_em(harness_row, monkeypatch):
    from types import SimpleNamespace
    from coordinator_core.session import harness_registry
    from coordinator_core.session.agent_role import role_for_caller
    monkeypatch.setattr(harness_registry, 'lookup',
                        lambda sid: SimpleNamespace(pid=1, start_epoch=1.0, provider='codex'))
    assert role_for_caller({}, SID) == 'unknown'


@pytest.mark.parametrize(
    'pid,observed_birth,env,expected',
    [
        pytest.param(4242, 1234.125, {}, 'em', id='live'),
        pytest.param(None, 1234.125, {}, 'unknown', id='missing-pid'),
        pytest.param(4242, None, {}, 'unknown', id='dead-pid'),
        pytest.param(4242, 1235.125, {}, 'unknown', id='reused-pid'),
        pytest.param(4242, 1234.125, {'COORDINATOR_AGENT_WORKER': '1'}, 'worker', id='worker'),
        pytest.param(4242, 1234.125, {'COORDINATOR_PARENT_SESSION_ID': SID}, 'unknown', id='parent'),
    ],
)
def test_mistral_harness_role_requires_live_birth_and_respects_markers(
    monkeypatch, pid, observed_birth, env, expected,
):
    from types import SimpleNamespace

    import psutil
    from coordinator_core.session import host_session_registry, harness_registry, native_actor

    monkeypatch.setattr(host_session_registry, 'lookup', lambda sid: None)
    monkeypatch.setattr(host_session_registry, 'lookup_claude', lambda sid: None)
    monkeypatch.setattr(host_session_registry, 'snapshot', lambda: {
        SID: {'pid': pid, 'start_epoch': 1234.125, 'cwd': None, 'provider': 'mistral'},
    })
    monkeypatch.setattr(harness_registry, 'registry_dir', lambda: None)
    monkeypatch.setattr(native_actor, '_kernel_live_pid',
                        lambda candidate: candidate == 4242 and observed_birth is not None)
    monkeypatch.setattr(psutil, 'Process', lambda candidate: SimpleNamespace(
        is_running=lambda: True,
        create_time=lambda: observed_birth,
        status=lambda: psutil.STATUS_RUNNING,
    ))

    assert agent_role.role_for_caller(env, SID) == expected


def test_warm_served_request_carries_worker_marker(harness_row):
    from coordinator_core.session.agent_role import role_for_caller
    from coordinator_core.session.caller_env import bind_caller_env, effective_caller_env
    with bind_caller_env({'COORDINATOR_AGENT_WORKER': '1'}):
        assert role_for_caller(effective_caller_env(), SID) == 'worker'
    with bind_caller_env({}):
        assert role_for_caller(effective_caller_env(), SID) == 'em'


def test_worker_marker_is_a_caller_mode_forwarding_entry():
    from coordinator_core.warm.env_forwarding import CALLER, FORWARDING_SET
    from coordinator_core.session.agent_role import WORKER_MARKER_ENV
    assert (WORKER_MARKER_ENV, CALLER) in [tuple(e) for e in FORWARDING_SET]


@pytest.mark.parametrize('env,expected', [
    ({'COORDINATOR_AGENT_WORKER': 'yes'}, True), ({'COORDINATOR_AGENT_WORKER': '0'}, False),
    ({'COORDINATOR_AGENT_ROLE': 'reviewer'}, True), ({'COORDINATOR_AGENT_ROLE': 'em'}, False), ({}, False),
])
def test_explicit_worker_marker(env, expected):
    from coordinator_core.session.agent_role import explicit_worker_marker
    assert explicit_worker_marker(env) is expected


EXEC = ['codex', 'exec', '-']
CONTRACTS = [{'COORDINATOR_AGENT_ROLE': 'worker'}, {'COORDINATOR_AGENT_ROLE': 'reviewer'},
             {'COORDINATOR_PARENT_SESSION_ID': SID}, {'COORDINATOR_AGENT_ROLE': 'em'}]


def test_root_codex_exec_without_engine_contract_is_em():
    from coordinator_core.session.agent_role import observed_cli_launch
    assert classify(BASE, {'CODEX_THREAD_ID': SID}, **observed_cli_launch(EXEC)) == 'em'


def test_root_codex_exec_still_needs_a_session_start_payload_and_no_job_mode():
    from coordinator_core.session.agent_role import observed_cli_launch
    launch = observed_cli_launch(EXEC)
    assert classify({'hook_event_name': 'PreToolUse'}, {}, **launch) == 'unknown'
    assert classify({**BASE, 'session_id': 'x'}, {}, **launch) == 'unknown'
    assert classify(BASE, {'COORDINATOR_JOB_MODE': 'cron'}, **launch) == 'unknown'


@pytest.mark.parametrize('env', CONTRACTS)
def test_engine_spawned_codex_exec_child_stays_worker(env):
    from coordinator_core.session.agent_role import observed_cli_launch
    assert classify(BASE, env, **observed_cli_launch(EXEC)) == ('reviewer' if env.get('COORDINATOR_AGENT_ROLE') == 'reviewer' else 'worker')


def test_codex_review_child_stays_reviewer_and_subagent_stays_worker():
    from coordinator_core.session.agent_role import observed_cli_launch
    assert classify(BASE, {}, **observed_cli_launch(['codex', 'review'])) == 'reviewer'
    assert classify({**BASE, 'agent_id': 'a'}, {}, **observed_cli_launch(EXEC)) == 'worker'


def test_claude_em_classification_unchanged():
    assert classify(BASE, {}, native_main=True) == 'em'
    assert classify(BASE, {}) == 'unknown'


@pytest.mark.parametrize('argv,expected',[
    (['codex'],'em'), (['codex','app-server','--listen','stdio://'],'em'),
    (['codex','resume','--last'],'em'), (['codex','fork','--last'],'em'),
    (['codex','--model','exec'],'em'), (['codex','--model=review'],'em'),
    (['codex','-mexec','-c','reasoning_effort="high"','-a','never','e','task'],'worker'),
    (['codex','--model','gpt-6.1-sol','--config','reasoning_effort="high"','--sandbox','workspace-write','--cd','C:/repo','exec','-'],'worker'),
    (['codex','--profile','exec','review'],'reviewer'), (['codex','r'],'reviewer'),
    (['codex','--','exec'],'em'), (['codex','--','--new-flag'],'em'),
    (['codex','--new-flag','exec'],'unknown'), (['codex','--model'],'unknown'),
    (['codex','--image','one.png','exec'],'unknown'),
    (['codex','--help'],'unknown'), (['codex','exec-server'],'unknown'),
])
def test_observed_cli_audience_skips_global_values_and_handles_delimiter(argv,expected):
    from coordinator_core.session.agent_role import observed_cli_audience,observed_cli_launch
    assert observed_cli_audience(argv)==expected
    assert classify(BASE,{},**observed_cli_launch(argv))==('em' if expected=='worker' else expected)


def test_native_launch_uses_observed_full_command_line(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from coordinator_core.session.agent_role import native_launch
    argv=['codex','-m','gpt-6.1-sol','-c','a=1','-c','b=2','--profile','native','exec','-']
    host=SimpleNamespace(name=lambda:'codex.exe',cmdline=lambda:argv)
    monkeypatch.setattr(psutil,'Process',lambda pid:SimpleNamespace(parents=lambda:[host]))
    assert classify(BASE,{},**native_launch())=='em'
    assert classify(BASE,{'COORDINATOR_PARENT_SESSION_ID':SID},**native_launch())=='worker'


@pytest.mark.parametrize("argv,role", [
    (["vibe-rs", "--auto-approve", "--model", "mistral-large-4-0", "--thinking", "medium"], "em"),
    (["vibe-rs", "--auto-approve", "--continue"], "em"),
    (["vibe", "fix the build"], "em"),
    (["vibe-rs", "--auto-approve", "-p", "hi", "--output", "json"], "unknown"),
    (["vibe", "--prompt=hi"], "unknown"),
    (["vibe", "mcp", "list"], "unknown"),
    ([], "unknown"),
])
def test_vibe_launch_role(argv, role):
    assert agent_role.observed_vibe_launch(argv)["native_role"] == role


@pytest.mark.parametrize("argv,role", [
    (["muse-bin-1.4.25", "--contributor-mode", "off"], "em"),
    (["muse-bin-1.4.25", "--contributor-mode", "off", "resume", "--last"], "em"),
    (["muse-bin-1.4.25", "exec", "--contributor-mode", "off", "hi"], "worker"),
    (["muse-bin-1.4.25", "--model", "muse-wonder-1.0", "exec", "hi"], "worker"),
    (["muse-bin-1.4.25", "serve"], "unknown"),
    (["muse-bin-1.4.25", "--contributor-mode", "off", "-p", "task"], "unknown"),
    (["muse-bin-1.4.25", "--contributor-mode=off", "--print", "task"], "unknown"),
    (["muse-bin-1.4.25", "--contributor-mode", "off", "config", "list"], "unknown"),
    (["muse-bin-1.4.25", "--contributor-mode", "config"], "em"),
    ([], "unknown"),
])
def test_muse_launch_role(argv, role):
    assert agent_role.observed_muse_launch(argv)["native_role"] == role
