"""Completion probes never spawn tasklist or wait for a live driver."""
import os
from types import SimpleNamespace

import pytest

from coordinator_core.ops.workflow_fire import fire


@pytest.mark.parametrize('state,expected', [(True, True), (False, False), (None, True)])
def test_windows_native_probe_never_spawns(monkeypatch, state, expected):
    from coordinator_core.ask_spool import record

    monkeypatch.setattr(fire.sys, 'platform', 'win32')
    monkeypatch.setattr(record, 'win_pid_state', lambda pid: state)
    monkeypatch.setattr(fire.subprocess, 'run', lambda *a, **k: pytest.fail('probe spawned'))
    assert fire._pid_alive(123) is expected


@pytest.mark.parametrize('status,expected', [('running', True), ('zombie', False)])
def test_posix_zombie_is_terminal_without_reaping(monkeypatch, status, expected):
    import psutil

    monkeypatch.setattr(fire.sys, 'platform', 'linux')
    monkeypatch.setattr(psutil, 'Process', lambda pid: SimpleNamespace(
        is_running=lambda: True, status=lambda: status))
    monkeypatch.setattr(fire.os, 'waitpid', lambda *a: pytest.fail('probe reaped'), raising=False)
    assert fire._pid_alive(123) is expected


def test_own_live_process_is_alive():
    assert fire._pid_alive(os.getpid())


def _running(tmp_path, monkeypatch, fire_id, **fields):
    registry = tmp_path / 'registry'
    registry.mkdir(exist_ok=True)
    monkeypatch.setattr(fire, '_registry_dir', lambda cwd=None: registry)
    log = tmp_path / 'fire.log'
    log.write_text('', encoding='utf-8')
    record = {'fire_id': fire_id, 'pid': os.getpid(), 'state': 'running', 'exit_code': None,
              'log_path': str(log), 'log_size_bytes': 0, 'started_at': 1_000_000.0, **fields}
    fire._write_record(fire._record_path(registry, fire_id), record)
    return fire_id


def _own_birth():
    import psutil

    return psutil.Process().create_time()


def _no_descendant(monkeypatch):
    from coordinator_core.warm import owner_liveness

    monkeypatch.setattr(owner_liveness, '_live_descendant', lambda pid: False)


def _stale_log(tmp_path):
    os.utime(tmp_path / 'fire.log', (1_000_000.0, 1_000_000.0))


def _birth_unreadable(monkeypatch):
    from coordinator_core.warm import owner_liveness

    monkeypatch.setattr(owner_liveness, '_pid_birth', lambda pid: None)


def test_matching_birth_stays_live_and_holds_its_slot(tmp_path, monkeypatch):
    fid = _running(tmp_path, monkeypatch, 'a' * 32, pid_birth=_own_birth())
    assert fire.fire_status(fid)['state'] == 'running'
    assert fire.count_live_fires(notify=False) == 1


def test_reused_pid_with_a_different_birth_is_dead_and_frees_its_slot(tmp_path, monkeypatch):
    _no_descendant(monkeypatch)
    fid = _running(tmp_path, monkeypatch, 'b' * 32, pid_birth=_own_birth() - 100.0)
    assert fire.fire_status(fid)['state'] == 'exited'
    assert fire.count_live_fires(notify=False) == 0


@pytest.mark.parametrize('fields', [
    {'pid_birth': None, 'pid_birth_denied': True},
    {'pid_birth': None},
    {'pid_birth': 'not-a-number'},
])
def test_no_readable_birth_and_no_other_signal_is_dead_and_frees_its_slot(tmp_path, monkeypatch, fields):
    fid = _running(tmp_path, monkeypatch, 'c' * 32, **fields)
    _stale_log(tmp_path)
    _birth_unreadable(monkeypatch)
    assert fire.fire_status(fid)['state'] == 'exited'
    assert fire.count_live_fires(notify=False) == 0


def test_no_readable_birth_with_a_fresh_log_heartbeat_stays_running(tmp_path, monkeypatch):
    fid = _running(tmp_path, monkeypatch, 'e' * 32, pid_birth=None)
    _birth_unreadable(monkeypatch)
    assert fire.fire_status(fid)['state'] == 'running'
    assert fire.count_live_fires(notify=False) == 1


def test_recorded_birth_with_unreadable_current_birth_is_unknown_and_holds(tmp_path, monkeypatch):
    fid = _running(tmp_path, monkeypatch, 'd' * 32, pid_birth=1_000_000.0)
    _stale_log(tmp_path)
    _birth_unreadable(monkeypatch)
    assert fire.fire_status(fid)['state'] == 'running'
    assert fire.count_live_fires(notify=False) == 1


@pytest.mark.parametrize('jitter', [2.0, -2.0, 4.9])
def test_birth_jitter_within_tolerance_stays_running(tmp_path, monkeypatch, jitter):
    fid = _running(tmp_path, monkeypatch, 'f' * 32, pid_birth=_own_birth() + jitter)
    _stale_log(tmp_path)
    assert fire.fire_status(fid)['state'] == 'running'
    assert fire.count_live_fires(notify=False) == 1


def test_birth_off_by_more_than_the_tolerance_is_dead_whatever_the_heartbeat(tmp_path, monkeypatch):
    _no_descendant(monkeypatch)
    fid = _running(tmp_path, monkeypatch, '1' * 32, pid_birth=_own_birth() + 5.5)
    assert fire.fire_status(fid)['state'] == 'exited'


def test_dead_pid_flips_to_exited_on_the_first_poll(tmp_path, monkeypatch):
    from coordinator_core.warm import owner_liveness

    fid = _running(tmp_path, monkeypatch, '2' * 32, pid_birth=_own_birth())
    monkeypatch.setattr(owner_liveness, '_pid_state', lambda pid: False)
    _no_descendant(monkeypatch)
    assert fire.fire_status(fid)['state'] == 'exited'


def test_driver_live_delegates_to_owner_alive(monkeypatch):
    from coordinator_core.warm import owner_liveness

    seen = {}

    def fake(**kw):
        seen.update(kw)
        return owner_liveness.OwnerVerdict('live', 'x')

    monkeypatch.setattr(owner_liveness, 'owner_alive', fake)
    assert fire._driver_live({'pid': 7, 'pid_birth': 3.0, 'log_path': 'p'}) is True
    assert seen == {'pid': 7, 'pid_birth': 3.0, 'heartbeat_paths': ('p',)}


def _exited(tmp_path, monkeypatch, fire_id, **fields):
    _running(tmp_path, monkeypatch, fire_id)
    registry = tmp_path / 'registry'
    path = fire._record_path(registry, fire_id)
    record = fire._read_record(path)
    record.update({'state': 'exited', 'exit_code': None, 'outcome': 'failed', **fields})
    fire._write_record(path, record)
    return fire_id


def test_exited_null_exit_stamped_before_owner_birth_is_superseded_as_running(tmp_path, monkeypatch):
    fid = _exited(tmp_path, monkeypatch, '3' * 32, status_checked_at=_own_birth() - 1.0)
    _stale_log(tmp_path)
    status = fire.fire_status(fid)
    assert status['state'] == 'running'
    assert status['superseded_terminal']['basis'] == 'stamped-before-owner-birth'
    assert fire.count_live_fires(notify=False) == 1


def test_exited_null_exit_with_live_pid_and_matching_birth_is_superseded(tmp_path, monkeypatch):
    fid = _exited(tmp_path, monkeypatch, '4' * 32, pid_birth=_own_birth(), status_checked_at=_own_birth() + 60.0)
    _stale_log(tmp_path)
    status = fire.fire_status(fid)
    assert status['state'] == 'running'
    assert status['superseded_terminal']['basis'] == 'pid+birth'
    assert 'outcome_basis' not in status or status['outcome'] != 'failed'


def test_exited_stamped_long_before_a_later_born_pid_stays_exited(tmp_path, monkeypatch):
    fid = _exited(tmp_path, monkeypatch, '5' * 32, status_checked_at=_own_birth() - 100.0)
    _stale_log(tmp_path)
    assert fire.fire_status(fid)['state'] == 'exited'


def test_exited_stamped_after_birth_without_a_birth_match_stays_exited(tmp_path, monkeypatch):
    fid = _exited(tmp_path, monkeypatch, '6' * 32, status_checked_at=_own_birth() + 60.0)
    _stale_log(tmp_path)
    assert fire.fire_status(fid)['state'] == 'exited'


def test_exited_with_a_real_exit_code_is_never_superseded(tmp_path, monkeypatch):
    fid = _exited(tmp_path, monkeypatch, '7' * 32, exit_code=1, pid_birth=_own_birth(), status_checked_at=_own_birth() - 1.0)
    assert fire.fire_status(fid)['state'] == 'exited'


def test_exited_with_a_dead_pid_stays_exited(tmp_path, monkeypatch):
    from coordinator_core.warm import owner_liveness

    fid = _exited(tmp_path, monkeypatch, '8' * 32, pid_birth=_own_birth(), status_checked_at=_own_birth() - 1.0)
    monkeypatch.setattr(owner_liveness, '_pid_state', lambda pid: False)
    monkeypatch.setattr(fire, '_pid_alive', lambda pid: False)
    _no_descendant(monkeypatch)
    assert fire.fire_status(fid)['state'] == 'exited'


@pytest.mark.parametrize('pid', [None, 0, -1, True, '123'])
def test_invalid_pid_is_not_alive(pid):
    assert not fire._pid_alive(pid)
