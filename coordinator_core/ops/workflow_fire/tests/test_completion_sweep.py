"""External submit/fire completes through the warm watchdog without caller polls."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from coordinator_core.agent_pipe import bridge, unreached
from coordinator_core.ops import engine_ask_submit
from coordinator_core.ops.workflow_fire import completion, fire, op
from coordinator_core.ops.workflow_fire.tests.test_fire import repo  # noqa: F401
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from subprocess import Popen


@pytest.fixture(autouse=True)
def fresh_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(completion, '_next_tick', 0.0)
    monkeypatch.setattr(completion, '_tickets', None)
    monkeypatch.setattr(completion, '_priority_turn', True)
    monkeypatch.setattr(completion, '_active', {})
    monkeypatch.setattr(completion, '_repo_cursor', 0)
    monkeypatch.setattr(completion, '_scans', {})
    monkeypatch.setattr(completion, '_scan_stamps', {})
    monkeypatch.setattr(completion, '_owed', {})


@pytest.mark.spawns_process
@pytest.mark.parametrize('recipient', ['codex-peer', 'agy-peer', 'grok-peer'])
def test_external_submit_fire_survives_observer_restart_and_delivers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recipient) -> None:
    # No Workflow tool and no real model invocation: the real fire path owns a
    # short-lived Python driver, while shared submission gates supply its script.
    from coordinator_core.hooks import _engine_ask_gates
    from coordinator_core.ops.workflow_fire import authority
    monkeypatch.setattr(authority, 'caller_principal', lambda cwd: authority.Principal('test-session', 'em', {'COORDINATOR_AGENT_VENDOR': 'claude'}))

    script = tmp_path / 'workflow.mjs'
    script.write_text('// emitted workflow\n', encoding='utf-8')
    driver = tmp_path / 'driver.py'
    driver.write_text("import time, json\ntime.sleep(0.55)\nprint(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'test-driver'}))\n", encoding='utf-8')
    monkeypatch.setattr(fire, '_resolve_target_repo', lambda script, cwd: str(tmp_path))
    monkeypatch.setattr(fire, '_registry_dir', lambda cwd=None: tmp_path / 'fires')
    monkeypatch.setattr(fire, 'resolve_plugin_dir', lambda: str(tmp_path))
    monkeypatch.setattr(fire, '_publish_lag_message', lambda cwd: None)
    monkeypatch.setattr(fire, 'build_fire_command', lambda *a, **kw: [sys.executable, str(driver)])
    monkeypatch.setattr(_engine_ask_gates, 'submit_ask', lambda **kw: {
        'run_id': 'run-test', 'script_path': str(script),
        'sha256': hashlib.sha256(script.read_bytes()).hexdigest(),
    })
    # Retain the handle for cleanup, but let the observer see terminal state
    # before reaping, including the POSIX zombie interval.
    children = []
    real_popen = subprocess.Popen
    def spawn(*a, **kw) -> Popen[str]:
        child = real_popen(*a, **kw)
        children.append(child)
        return child
    monkeypatch.setattr(fire.subprocess, 'Popen', spawn)
    deliveries = []
    monkeypatch.setattr(bridge, 'route', lambda message: deliveries.append(message) or SimpleNamespace(status='queued'))
    with pytest.warns(UserWarning):
        reply = engine_ask_submit._engine_ask_submit({
            'ask': 'PM text', 'ask_source': 'pm', 'caller': recipient,
            'session_id': 'test-session', 'cwd': str(tmp_path), 'fire': True,
            'executor': 'claude', 'backend': 'claude', 'notify_to': recipient,
        }, tmp_path)
    assert reply['fire']['state'] == 'running'
    assert completion.on_idle_tick([tmp_path]) is True
    assert not deliveries
    # Observe terminal state before reaping, as a persistent warm parent does.
    # POSIX zombies must not retain a live workflow slot.
    deadline = time.monotonic() + 3
    while fire._pid_alive(children[0].pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not fire._pid_alive(children[0].pid)
    # A successor has no in-memory registration; disk recovery is sufficient.
    completion._scans.clear()
    completion._active.clear()
    completion._scan_stamps.clear()
    completion._next_tick = 0.0
    assert completion.on_idle_tick([tmp_path]) is False
    assert len(deliveries) == 1
    children[0].wait(timeout=3)
    assert deliveries[0].to_identity == recipient
    record = fire._read_record(fire._record_path(tmp_path / 'fires', reply['fire']['fire_id']))
    assert record['state'] == 'exited'
    assert record['notified_at'] and record['notify_status'] == 'queued'
    completion._next_tick = 0.0
    completion.on_idle_tick([tmp_path])
    assert len(deliveries) == 1


def test_watchdog_delivery_failure_retries_without_caller_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fire, '_registry_dir', lambda cwd=None: tmp_path)
    path = tmp_path / 'fire.json'
    fire._write_record(path, {'fire_id':'fire', 'state':'exited', 'notify_to':'codex-peer'})
    monkeypatch.setattr(bridge, 'route', lambda msg: SimpleNamespace(status='unroutable', reason='offline'))
    assert completion.on_idle_tick([tmp_path])
    assert 'offline' in fire._read_record(path)['notify_error']
    monkeypatch.setattr(bridge, 'route', lambda msg: SimpleNamespace(status='queued'))
    completion._next_tick = 0.0
    assert completion.on_idle_tick([tmp_path])
    assert 'notified_at' not in fire._read_record(path)  # the second try waits
    later = time.monotonic() + unreached.PAUSES_S[0]
    monkeypatch.setattr(unreached.time, 'monotonic', lambda: later)
    completion._next_tick = 0.0
    assert not completion.on_idle_tick([tmp_path], clock=lambda: later)
    assert fire._read_record(path)['notified_at']


def test_watchdog_updates_bound_codex_title_without_a_notification_target(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import headless, notify

    path = tmp_path / 'fire.json'
    headless._save_record(path, {'fire_id': 'fire', 'state': 'running', 'pid': 12345,
                                 'executor': 'headless', 'backend': 'codex', 'run_id': 'run-a',
                                 'caller_session_id': 'codex-owner', 'registration_generation': 'generation'})
    monkeypatch.setattr(fire, '_registry_dir', lambda *_: tmp_path)
    alive = True
    titles = []

    def refresh(checkpoint):
        assert fire._read_record(path) == checkpoint
        titles.append(checkpoint)

    monkeypatch.setattr(notify, '_headless_owner_live', lambda _: alive)
    monkeypatch.setattr(headless, '_refresh_owner_workflow', refresh)
    monkeypatch.setattr(completion, 'recipient_ended', lambda _: pytest.fail('resolved a missing target'))
    monkeypatch.setattr(notify, 'notify_terminal', lambda _: pytest.fail('sent a title-only notification'))

    assert completion.on_idle_tick([tmp_path], clock=lambda: 1)
    assert titles == []
    alive = False
    assert not completion.on_idle_tick([tmp_path], clock=lambda: 3)
    assert not completion.on_idle_tick([tmp_path], clock=lambda: 5)
    assert len(titles) == 1
    assert (titles[0]['state'], titles[0]['outcome']) == ('exited', 'failed')


@pytest.mark.parametrize('missing', ['executor', 'backend', 'pid', 'caller_session_id', 'registration_generation', 'run_id'])
def test_watchdog_skips_unaddressed_runs_without_bound_codex_identity(missing):
    record = {'state': 'running', 'pid': 12345, 'executor': 'headless', 'backend': 'codex',
              'run_id': 'run-a', 'caller_session_id': 'codex-owner', 'registration_generation': 'generation'}
    record.pop(missing)
    assert not completion._pending(record)


def test_busy_kernel_lock_skips_delivery_without_changing_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import locked_write
    from coordinator_core.ops.workflow_fire import notify
    monkeypatch.setattr(locked_write, '_machine_lock_dir', lambda: tmp_path / 'locks')
    path = tmp_path / 'fire.json'
    fire._write_record(path, {'fire_id':'fire', 'state':'exited', 'notify_to':'codex-peer'})
    record = fire._read_record(path)
    persisted = path.read_bytes()
    monkeypatch.setattr(bridge, 'route', lambda msg: pytest.fail('duplicate delivery'))
    # A second fd contends on the actual OS lock, even in this same process.
    # The notification refresh must return immediately and leave disk alone.
    with locked_write.held_lock(path.resolve(), timeout=0, holder_label='active notifier'):
        assert notify.refresh_record(path, record) == record
    assert path.read_bytes() == persisted


OWNER = '11111111-1111-4111-8111-111111111111'


def _chained_parent(repo, run_id, **overrides):
    from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger
    from coordinator_core.ops.workflow_fire.tests.test_fire import (
        _CLEAN_ENVELOPE, _chained_child, _exited_record, _stage_run,
    )

    _stage_run(repo, run_id, 'sizing')
    ledger.bind_verified_route(repo, run_id, {'version': 1, 'session_id': OWNER, 'provider': 'claude'})
    child = _chained_child(repo, run_id)
    record = _exited_record(repo, log_text=_CLEAN_ENVELOPE, run_id=run_id, repo_root=str(repo), **overrides)
    path = fire._record_path(fire._registry_dir(str(repo)), record['fire_id'])
    fire._write_record(path, record)
    return child, path


@pytest.fixture
def launches(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.ops.workflow_fire import headless

    calls: list = []
    monkeypatch.setattr(headless, 'start', lambda script, **kw: calls.append((script, kw)) or {'fire_id': 'c' * 32})
    monkeypatch.setattr('coordinator_core.warm.live_runs.run_owner_holds', lambda root, name: False)
    return calls


@pytest.mark.parametrize('overrides', [{}, {'notified_at': 1.0, 'notify_to': 'codex-peer'}], ids=['no-notify-to', 'already-notified'])
def test_watchdog_starts_an_exited_chained_parent_once_across_ticks(tmp_path, repo, launches, overrides) -> None:
    child, path = _chained_parent(repo, 'run-tick', **overrides)
    assert completion.on_idle_tick([repo]) is False
    assert len(launches) == 1 and launches[0][1]['run_id'] == child
    stamp = fire._read_record(path)['chained']
    assert stamp['started'] is True and stamp['fire_id'] == 'c' * 32
    completion._next_tick = 0.0
    completion._scans.clear()
    completion._scan_stamps.clear()
    assert completion.on_idle_tick([repo]) is False
    assert len(launches) == 1


def test_two_refresh_and_notify_calls_start_the_child_once(repo, launches) -> None:
    _, path = _chained_parent(repo, 'run-twice')
    first = completion.refresh_and_notify(path)
    second = completion.refresh_and_notify(path)
    assert len(launches) == 1
    assert first['chained']['started'] is True and second['chained']['started'] is True


def test_headless_finalizer_starts_the_due_child_once(repo, launches) -> None:
    from coordinator_core.ops.workflow_fire import headless

    child, path = _chained_parent(repo, 'run-headless')
    first = headless._notify(path, fire._read_record(path))
    second = headless._notify(path, fire._read_record(path))
    assert [kw['run_id'] for _, kw in launches] == [child]
    assert first['chained']['started'] is True and second['chained']['started'] is True


def test_a_live_child_is_already_live_with_no_launch(repo, launches, monkeypatch) -> None:
    monkeypatch.setattr('coordinator_core.warm.live_runs.run_owner_holds', lambda root, name: True)
    _, path = _chained_parent(repo, 'run-live')
    stamp = completion.refresh_and_notify(path)['chained']
    assert stamp['started'] is True and stamp['already_live'] is True
    assert launches == []


def test_a_failed_start_is_not_retried_by_the_watchdog(repo, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import headless

    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise fire.ChildSpawnFailedError('no claude')

    monkeypatch.setattr(headless, 'start', boom)
    monkeypatch.setattr('coordinator_core.warm.live_runs.run_owner_holds', lambda root, name: False)
    _, path = _chained_parent(repo, 'run-fail')
    stamp = completion.refresh_and_notify(path)['chained']
    assert stamp['started'] is False and stamp['start_error'] == 'ChildSpawnFailedError'
    completion.refresh_and_notify(path)
    assert len(calls) == 1
    assert not completion._pending(fire._read_record(path))


def test_a_dead_running_chained_fire_without_notify_to_is_refreshed_and_started(repo, launches) -> None:
    child, path = _chained_parent(repo, 'run-dead', state='running')
    assert completion._pending(fire._read_record(path))
    assert completion.on_idle_tick([repo]) is False
    record = fire._read_record(path)
    assert record['state'] == 'exited' and record['chained']['started'] is True
    assert [kw['run_id'] for _, kw in launches] == [child]


def test_a_live_running_fire_without_notify_to_is_not_pending(repo) -> None:
    import os
    record = {'state': 'running', 'pid': os.getpid(), 'run_id': 'run-a', 'log_path': 'x.log'}
    assert not completion._pending(record)
    assert completion._pending({**record, 'pid': 999999})
    assert not completion._pending({**record, 'pid': 999999, 'executor': 'headless'})


def test_a_busy_lock_skips_the_start_until_the_next_tick(repo, launches, monkeypatch, tmp_path) -> None:
    from coordinator_core import locked_write
    monkeypatch.setattr(locked_write, '_machine_lock_dir', lambda: tmp_path / 'locks')
    _, path = _chained_parent(repo, 'run-busy')
    with locked_write.held_lock(path.resolve(), timeout=0, holder_label='active notifier'):
        assert completion.refresh_and_notify(path)['chained']['started'] is False
    assert launches == []
    assert completion.refresh_and_notify(path)['chained']['started'] is True
    assert len(launches) == 1


def test_deployed_watchdog_keeps_pending_completion_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import server
    calls = []
    monkeypatch.setattr(completion, 'on_idle_tick', lambda repos: calls.append('completion') or True)
    monkeypatch.setattr(server.push_cadence, 'registry_sweep_repos', lambda repos: repos)
    monkeypatch.setattr(server.push_cadence, 'on_idle_tick', lambda **kw: None)
    monkeypatch.setattr(server.idle, 'mark_invocation', lambda: calls.append('keep-alive'))
    monkeypatch.setattr(server.idle, 'should_demote', lambda **kw: False)
    monkeypatch.setattr(server.idle, 'demote_if_idle', lambda **kw: calls.append('retirement'))
    monkeypatch.setattr(server.telemetry, 'record_worker_pool_depth', lambda **kw: None)
    monkeypatch.setattr(server.telemetry, 'flush_requests', lambda *a: None)
    context = SimpleNamespace(
        served_repos=lambda: [], _token_is_stale=lambda: False, _ladder_gone=None,
        telemetry=SimpleNamespace(served_count=lambda: 1),
        close_listener=lambda: None, drain_outstanding=lambda: 0,
        _ctx_shutdown=lambda: None, worker_pool_depth=lambda: 0, engine_root='test',
        _drain_trigger=SimpleNamespace(maintain_fire_owners=lambda repos: None),
        _land_resume_tick=lambda: False, _quiet_window_tick=lambda: None,
    )
    server._ServerContext._idle_tick(context)
    assert calls == ['completion', 'keep-alive', 'retirement']

def test_watchdog_bounds_active_deliveries_and_rotates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fire, '_registry_dir', lambda cwd=None: tmp_path)
    for index in range(3):
        fire._write_record(tmp_path / f'f{index}.json', {
            'fire_id':f'f{index}', 'state':'exited', 'notify_to':f'peer-{index}'})
    delivered = []
    monkeypatch.setattr(bridge, 'route', lambda msg: delivered.append(msg.to_identity) or SimpleNamespace(status='queued'))
    for tick in range(3):
        completion._next_tick = 0.0
        completion.on_idle_tick([tmp_path])
        assert len(delivered) == tick + 1
    assert set(delivered) == {'peer-0', 'peer-1', 'peer-2'}


def test_released_kernel_lock_rereads_owner_checkpoint_without_duplicate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import locked_write
    from coordinator_core.ops.workflow_fire import notify
    monkeypatch.setattr(locked_write, '_machine_lock_dir', lambda: tmp_path / 'locks')
    path = tmp_path / 'fire.json'
    fire._write_record(path, {'fire_id':'fire', 'state':'exited', 'notify_to':'codex-peer'})
    stale = fire._read_record(path)
    monkeypatch.setattr(bridge, 'route', lambda msg: pytest.fail('repeated accepted notice'))
    with locked_write.held_lock(path.resolve(), timeout=0, holder_label='owner checkpoint'):
        fire._write_record(path, {**stale, 'notified_at':'owner-accepted', 'notify_status':'queued'})
        assert not notify.refresh_record(path, stale).get('notified_at')
    # The stale caller snapshot cannot overwrite the owner's newer checkpoint.
    refreshed = notify.refresh_record(path, stale)
    assert refreshed['notified_at'] == 'owner-accepted'
    assert fire._read_record(path) == refreshed


def test_released_kernel_lock_retries_failed_delivery_with_stable_message_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core import locked_write
    from coordinator_core.ops.workflow_fire import notify
    monkeypatch.setattr(locked_write, '_machine_lock_dir', lambda: tmp_path / 'locks')
    path = tmp_path / 'fire.json'
    fire._write_record(path, {'fire_id':'fire', 'state':'exited', 'notify_to':'codex-peer'})
    stale = fire._read_record(path)
    calls = []
    def route(message) -> SimpleNamespace:
        calls.append(message)
        return (SimpleNamespace(status='unroutable', reason='offline') if len(calls) == 1
                else SimpleNamespace(status='queued'))
    monkeypatch.setattr(bridge, 'route', route)
    with locked_write.held_lock(path.resolve(), timeout=0, holder_label='released before notice'):
        assert not notify.refresh_record(path, stale).get('notified_at')
        assert not calls
    first = notify.refresh_record(path, stale)
    assert not first.get('notified_at') and 'offline' in first['notify_error']
    second = notify.refresh_record(path, stale)
    assert second['notified_at'] and 'notify_error' not in second
    assert len(calls) == 2 and calls[0].id == calls[1].id
    assert notify.refresh_record(path, stale) == second
    assert len(calls) == 2

def test_completed_history_is_not_rescanned_until_directory_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fire, '_registry_dir', lambda cwd=None: tmp_path)
    fire._write_record(tmp_path / 'done.json', {'fire_id':'done', 'state':'exited', 'notify_to':'peer', 'notified_at':'done'})
    aged = time.time() - 600
    os.utime(tmp_path / 'done.json', (aged, aged))
    os.utime(tmp_path, (aged, aged))
    real_read = fire._read_record
    reads = []
    monkeypatch.setattr(fire, '_read_record', lambda path: reads.append(path) or real_read(path))
    assert not completion.on_idle_tick([tmp_path], clock=lambda: 100)
    assert len(reads) == 1
    completion._next_tick = 0
    assert not completion.on_idle_tick([tmp_path], clock=lambda: 101)
    assert len(reads) == 1
    fire._write_record(tmp_path / 'new.json', {'fire_id':'new', 'state':'exited', 'notify_to':'peer'})
    monkeypatch.setattr(bridge, 'route', lambda msg: SimpleNamespace(status='queued'))
    completion._next_tick = 0
    completion.on_idle_tick([tmp_path], clock=lambda: 131)
    assert real_read(tmp_path / 'new.json')['notified_at']


def test_removed_repo_releases_discovery_iterator_and_stamp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    completion._scans[tmp_path] = True
    completion._scan_stamps[tmp_path / 'a.json'] = (tmp_path, (1, 1, 1), False, ())
    assert not completion.on_idle_tick([])
    assert not completion._scans and not completion._scan_stamps


@pytest.mark.parametrize('record', [
    {'fire_id':'broken', 'state':'running', 'notify_to':'peer'},
    {'fire_id':'broken', 'state':'unknown', 'notify_to':'peer'},
    ['not-a-record'],
])
def test_malformed_history_does_not_keep_engine_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record) -> None:
    monkeypatch.setattr(fire, '_registry_dir', lambda cwd=None: tmp_path)
    (tmp_path / 'broken.json').write_text(json.dumps(record), encoding='utf-8')
    assert not completion.on_idle_tick([tmp_path])
    assert not completion._active

def test_active_selection_visits_one_key_without_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Counted(dict):
        visits = 0
        def __iter__(self):
            for key in super().__iter__():
                self.visits += 1
                yield key
    active = Counted({tmp_path / f'{i}.json': None for i in range(1000)})
    monkeypatch.setattr(completion, '_active', active)
    monkeypatch.setattr(completion, 'refresh_and_notify', lambda path: {'notified_at':'done'})
    assert completion.on_idle_tick([])
    assert active.visits == 1
    assert len(active) == 999



def test_ended_recipient_retains_terminal_artifact_without_keepalive_and_resume_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    registry = tmp_path / "fires"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda cwd=None: registry)
    sid = "00000000-0000-4000-8000-000000000001"
    owned = host_session_registry.registry_dir()
    owned.mkdir(parents=True, exist_ok=True)
    (owned / f"{sid}.json").write_text(json.dumps({
        "schema_version":1, "provider":"codex", "session_id":sid,
    }), encoding="utf-8")
    host_session_registry.unregister(sid)
    path = registry / "fire.json"
    fire._write_record(path, {"fire_id":"fire", "state":"exited", "notify_to":sid})
    monkeypatch.setattr(bridge, "route", lambda msg: pytest.fail("closed thread notified"))
    assert not completion.on_idle_tick([tmp_path], clock=lambda: 100)
    assert path.is_file() and not fire._read_record(path).get("notified_at")
    # Resume clears terminal evidence; the persisted fire becomes discoverable
    # after the bounded rescan even when the fire directory itself is unchanged.
    import os
    import psutil
    from coordinator_core.session import core
    epoch = psutil.Process(os.getpid()).create_time()
    class Host:
        pid = os.getpid()
        def name(self) -> str:
            return "codex.exe"
        def create_time(self):
            return epoch
        def parents(self):
            return [self]
    monkeypatch.setattr(psutil, "Process", lambda pid: Host())
    monkeypatch.setattr(core, "ensure_session", lambda *a, **kw: "")
    host_session_registry.register_current({"session_id":sid, "cwd":str(tmp_path)})
    assert not host_session_registry.is_ended(sid)
    calls = []
    monkeypatch.setattr(bridge, "route", lambda msg: calls.append(msg) or SimpleNamespace(status="queued"))
    assert not completion.on_idle_tick([tmp_path], clock=lambda: 131)
    assert len(calls) == 1 and fire._read_record(path)["notified_at"]


def test_ended_recipient_does_not_stop_observing_running_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    sid = "00000000-0000-4000-8000-000000000001"
    owned = host_session_registry.registry_dir()
    owned.mkdir(parents=True, exist_ok=True)
    (owned / f"{sid}.json").write_text(json.dumps({
        "schema_version":1, "provider":"codex", "session_id":sid,
    }), encoding="utf-8")
    host_session_registry.unregister(sid)
    assert completion._pending({"state":"running", "pid":1, "notify_to":sid})
    assert not completion._pending({"state":"exited", "notify_to":sid})


def test_ended_uuid_does_not_override_explicit_rebinding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.agent_pipe import roster
    from coordinator_core.session import host_session_registry
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    sid = "00000000-0000-4000-8000-000000000001"
    owned = host_session_registry.registry_dir()
    owned.mkdir(parents=True, exist_ok=True)
    (owned / f"{sid}.json").write_text(json.dumps({
        "schema_version":1, "provider":"codex", "session_id":sid,
    }), encoding="utf-8")
    host_session_registry.unregister(sid)
    roster.bind(sid, "claude", "replacement")
    assert not completion.recipient_ended(sid)


def test_unregistered_uuid_is_unknown_not_ended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    sid = "00000000-0000-4000-8000-000000000001"
    assert not completion.recipient_ended(sid)
    assert completion._pending({"state":"exited", "notify_to":sid})



def _owed_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *events: str, **extra) -> Path:
    from coordinator_core.ops.workflow_fire import peer_delivery

    monkeypatch.setattr(fire, '_registry_dir', lambda cwd=None: tmp_path)
    home = tmp_path.parent / (tmp_path.name + '-home')
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(home))
    _journal(home, *events)
    record = {'fire_id': 'owed', 'state': 'exited', 'exit_code': 0, 'outcome': 'handed_over', 'outcome_basis': 'x',
              'ended_at': time.time(), 'notified_at': 'done',
              'peer_delivery': {'state': 'pending', 'messages': [
                  {'recipient': 'machine-a', 'msg_id': 'held-m1', 'state': 'pending', 'evidence': None, 'settled_at': None}]},
              **extra}
    path = tmp_path / 'owed.json'
    fire._write_record(path, record)
    aged = time.time() - 600
    os.utime(path, (aged, aged))
    os.utime(tmp_path, (aged, aged))
    return path


def _journal(home: Path, *events: str) -> None:
    from coordinator_core.ops.workflow_fire import peer_delivery

    path = peer_delivery._message_status().codex_outcomes_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps({'at': i, 'peer': 'machine-a', 'msg_id': 'held-m1', 'event': e}) + '\n'
                            for i, e in enumerate(events, 1)), encoding='utf-8')


def test_a_journal_row_after_discovery_settles_the_owed_record_on_a_later_tick(tmp_path, monkeypatch) -> None:
    path = _owed_record(tmp_path, monkeypatch, 'held')
    assert completion.on_idle_tick([tmp_path], clock=lambda: 100) is False
    assert fire._read_record(path)['peer_delivery']['state'] == 'pending'
    assert path in completion._owed
    _journal(tmp_path.parent / (tmp_path.name + '-home'), 'held', 'harvested')
    completion._next_tick = 0
    completion.on_idle_tick([tmp_path], clock=lambda: 130)
    assert fire._read_record(path)['peer_delivery']['state'] == 'pending'
    completion._next_tick = 0
    assert completion.on_idle_tick([tmp_path], clock=lambda: 161) is False
    settled = fire._read_record(path)
    assert settled['peer_delivery']['state'] == 'delivered' and settled['peer_delivery']['messages'][0]['evidence']
    assert settled['outcome'] == 'handed_over'
    assert path not in completion._owed


def test_a_lost_message_fails_the_record_and_notifies_once(tmp_path, monkeypatch) -> None:
    path = _owed_record(tmp_path, monkeypatch, 'held', 'failed', notify_to='em')
    sent: list = []

    def notify(p):
        sent.append(p)
        return fire._write_record(p, {**fire._read_record(p), 'notified_at': 'loss-notice'})

    monkeypatch.setattr(completion, 'refresh_and_notify', notify)
    completion.on_idle_tick([tmp_path], clock=lambda: 100)
    record = fire._read_record(path)
    assert (record['outcome'], record['exit_code'], record['peer_delivery']['state']) == ('failed', 1, 'lost')
    assert sent == [path] and path not in completion._owed
    completion._next_tick = 0
    completion.on_idle_tick([tmp_path], clock=lambda: 10_000)
    assert sent == [path]


def test_the_owed_check_doubles_to_an_hour_and_not_before_it_is_due(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import peer_delivery

    path = _owed_record(tmp_path, monkeypatch, 'held')
    reads: list = []
    real = peer_delivery.refresh
    monkeypatch.setattr(peer_delivery, 'refresh', lambda p: reads.append(p) or real(p))
    now, intervals = 100.0, []
    completion.on_idle_tick([tmp_path], clock=lambda: now)
    for _ in range(8):
        intervals.append(completion._owed[path][2])
        due = completion._owed[path][1]
        completion._next_tick = 0
        completion.on_idle_tick([tmp_path], clock=lambda: due - 1)
        assert len(reads) == len(intervals)
        now = due
        completion._next_tick = 0
        completion.on_idle_tick([tmp_path], clock=lambda: now)
    assert intervals[:3] == [120.0, 240.0, 480.0] and intervals[-1] == completion.OWED_CAP_SECONDS


def test_a_stale_gone_or_retired_record_leaves_the_owed_set(tmp_path, monkeypatch) -> None:
    stale = _owed_record(tmp_path, monkeypatch, 'held', ended_at=time.time() - 8 * 24 * 3600)
    completion.on_idle_tick([tmp_path], clock=lambda: 100)
    assert stale not in completion._owed
    path = _owed_record(tmp_path, monkeypatch, 'held')
    completion._next_tick = 0
    completion._scan_stamps.clear()
    completion.on_idle_tick([tmp_path], clock=lambda: 200)
    assert path in completion._owed
    completion._next_tick = 0
    assert not completion.on_idle_tick([], clock=lambda: 300)
    assert path not in completion._owed
    completion._next_tick = 0
    completion._scan_stamps.clear()
    completion.on_idle_tick([tmp_path], clock=lambda: 400)
    assert path in completion._owed
    path.unlink()
    completion._next_tick = 0
    completion.on_idle_tick([tmp_path], clock=lambda: 10_000)
    assert path not in completion._owed


def test_a_raising_refresh_keeps_the_path_and_never_stops_the_active_delivery(tmp_path, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import peer_delivery

    path = _owed_record(tmp_path, monkeypatch, 'held', notified_at=None, notify_to='em')
    monkeypatch.setattr(peer_delivery, 'refresh', lambda p: (_ for _ in ()).throw(RuntimeError('boom')))
    seen: list = []
    monkeypatch.setattr(completion, 'refresh_and_notify', lambda p: seen.append(p) or fire._read_record(p))
    assert completion.on_idle_tick([tmp_path], clock=lambda: 100) is True
    assert path in completion._owed and path in completion._active
    assert seen


def test_an_owed_record_is_never_the_keepalive_by_itself(tmp_path, monkeypatch) -> None:
    _owed_record(tmp_path, monkeypatch, 'held')
    assert completion.on_idle_tick([tmp_path], clock=lambda: 100) is False
    assert not completion._active


def test_unreadable_override_is_unknown_not_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.agent_pipe import roster
    from coordinator_core.session import host_session_registry
    monkeypatch.setattr(host_session_registry, "is_ended", lambda target: True)
    def unreadable(target):
        raise ValueError("corrupt roster")
    monkeypatch.setattr(roster, "resolve", unreadable)
    assert not completion.recipient_ended("known-uuid")


@pytest.mark.parametrize('reason, tries', [('no binding', 1), ('codex queue: no upgrade reply', 4)])
def test_an_old_notice_nothing_can_deliver_ends_and_a_fresh_one_waits(tmp_path, monkeypatch, reason, tries) -> None:
    clock, asked = [1000.0], []
    monkeypatch.setattr(unreached.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(completion, 'recipient_ended', lambda target: False)
    monkeypatch.setattr(bridge, 'route', lambda msg: asked.append(msg) or SimpleNamespace(status='unroutable', reason=reason))
    path = tmp_path / 'f.json'
    path.write_text(json.dumps({'fire_id': 'f', 'state': 'exited', 'exit_code': 1, 'repo_root': str(tmp_path),
                                'notify_to': 'lost', 'ended_at': time.time()}), encoding='utf-8')
    for _ in range(6):
        record = completion.refresh_and_notify(path)
        clock[0] += 200
    assert len(asked) == tries and completion._pending(record) and reason in record['notify_error']
    fire._write_record(path, {**record, 'ended_at': time.time() - completion.GIVE_UP_AFTER_S - 1})
    record = completion.refresh_and_notify(path)
    assert len(asked) == tries and record['notify_given_up_at'] and not completion._pending(record)


@pytest.mark.spawns_process
@pytest.mark.parametrize("run_id", ["ask-20261225T075121-3c42ad", "warp-probe-20261225T075121-3c42ad"])
@pytest.mark.parametrize("login", [True, False], ids=["login", "empty-log"])
@pytest.mark.parametrize("wait", [True, False], ids=["already-exited", "late-exit"])
def test_unregistered_dead_driver_reaches_owner_once(repo, monkeypatch, run_id, login, wait):
    from coordinator_core.ops.dispatch_emit import auto_resume_gate, failed_fire_halt, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.warm import live_runs

    rd = record_dir(repo, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "minted", "session_id": "owner"}))
    script = repo / f"{run_id}.workflow.mjs"
    script.write_text("// synthetic workflow\n")
    terminal = json.dumps({"type": "result", "subtype": "success", "is_error": True,
                           "result": "Not logged in · Please run /login"})
    driver = repo / "driver.py"
    driver.write_text((f"print({terminal!r})\n" if login else "") + "raise SystemExit(1)\n", encoding="utf-8")
    monkeypatch.setattr(fire, "resolve_plugin_dir", lambda: str(repo))
    monkeypatch.setattr(fire, "_publish_lag_message", lambda *_: None)
    monkeypatch.setattr(fire, "build_fire_command", lambda *a, **kw: [sys.executable, str(driver)])
    monkeypatch.setattr(fire, "_LIVENESS_POLL_ATTEMPTS", 0)
    monkeypatch.setattr(live_runs, "run_stage_live", lambda *_: True)
    monkeypatch.setattr(halted_run, "_schedule_resume_build", lambda *a, **kw: None)
    monkeypatch.setattr(failed_fire_halt, "start_commit", lambda *a, **kw: None)
    monkeypatch.setattr(auto_resume_gate, "too_old", lambda *a: False)
    deliveries = []
    monkeypatch.setattr(bridge, "route", lambda m: deliveries.append(m) or SimpleNamespace(status="queued"))

    with pytest.warns(UserWarning, match="headless"):
        row = fire.fire_workflow(str(script), cwd=str(repo), run_id=run_id, notify_to="owner", wait=wait)
    assert row["state"] == ("exited" if wait else "running")
    ticket = completion._watches() / row["fire_id"]
    assert ticket.is_file() is (not wait)
    path = fire._record_path(fire._registry_dir(str(repo)), row["fire_id"])
    deadline = time.monotonic() + 3
    while fire._pid_alive(row["pid"]) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not fire._pid_alive(row["pid"])
    # The first observer is gone. The new one has no registered or served repositories.
    completion._active.clear()
    for moment in (100, 120, 140):
        completion.on_idle_tick([], clock=lambda: moment)
    ended = fire._read_record(path)
    assert ended["state"] == "exited"
    assert ended["outcome"] == "failed"
    assert not ticket.exists()
    assert ended["unlanded_halt"]["runs"] == [run_id]
    marker = halted_run.read_strict(rd)
    assert marker["status"] == "halted"
    assert len(deliveries) == 1
    assert deliveries[0].to_identity == "owner"
    assert run_id in deliveries[0].content
    if login:
        assert "login" in marker["reason"].lower()
        assert "login" in deliveries[0].content.lower()
        assert auto_resume_gate.barred(repo, run_id) == "driver-login-required"
    else:
        assert "terminal" in marker["reason"]
        assert auto_resume_gate.barred(repo, run_id) is None


def test_restart_during_a_live_driver_and_a_missing_record_do_not_launch(repo, monkeypatch):
    from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import HOLD_MARKER_PARTS

    fid = "c" * 32
    missing = "e" * 32
    folder = fire._registry_dir(str(repo))
    folder.mkdir(parents=True, exist_ok=True)
    record = fire._record_path(folder, fid)
    record.write_text(json.dumps({"state": "running", "pid": os.getpid(), "fire_id": fid,
                                  "run_id": "ask-20261225T075121-3c42ad", "repo_root": str(repo), "notify_to": "owner"}))
    seen = []
    monkeypatch.setattr(completion, "refresh_and_notify", lambda p: seen.append(p) or fire._read_record(p))
    completion.watch_driver(str(repo), fid)
    completion.watch_driver(str(repo), missing)
    folder = completion._watches()
    hold = repo.joinpath(*HOLD_MARKER_PARTS)
    hold.parent.mkdir(exist_ok=True, parents=True)
    hold.touch()
    completion.on_idle_tick([], clock=lambda: 100)
    assert not seen and (folder / fid).is_file()
    assert not (folder / missing).exists()
    hold.unlink()
    completion.on_idle_tick([], clock=lambda: 120)
    assert seen == [record]
    completion._active.clear()
    completion._next_tick = 0
    completion._active.update({repo / f"older-{i}.json": None for i in range(10)})
    completion.on_idle_tick([], clock=lambda: 140)
    assert seen == [record, record]
    assert (folder / fid).is_file()


def test_success_reporting_the_words_not_logged_in_is_not_a_login_error(repo):
    from coordinator_core.ops.workflow_fire.tests.test_fire import _exited_record

    log = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "result": "Not logged in · Please run /login"})
    record = _exited_record(repo, log_text=log)
    assert fire._classify_outcome(record)[3] != "login_required"


def test_login_failure_of_a_superseded_driver_does_not_suggest_a_restart():
    from coordinator_core.ops.workflow_fire.notify import _text

    message = _text({"fire_id": "first", "run_id": "running", "failure_subtype": "login_required",
                     "unlanded_halt": {"runs": [], "skipped": "another driver of the run is live"}})
    assert "login" in message and "first" in message
    assert "resume" not in message
