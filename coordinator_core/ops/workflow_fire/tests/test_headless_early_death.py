"""A headless worker that dies inside the liveness window is reported exited in the submit reply."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.install.engine_root_for_install import InstallEngineRoot
from coordinator_core.ops.workflow_fire import headless
from coordinator_core.ops.workflow_fire.tests.test_headless_published_root import _isolate


def _start(tmp_path, monkeypatch, code):
    source, registry = _isolate(tmp_path, monkeypatch, InstallEngineRoot('published', tmp_path / 'published', None))
    real_popen = headless.subprocess.Popen
    monkeypatch.setattr(headless, '_pid_birth', lambda pid: None)
    monkeypatch.setattr(headless.fire, '_LIVENESS_POLL_INTERVAL_S', 0.02)
    monkeypatch.setattr(headless.fire, '_LIVENESS_POLL_ATTEMPTS', 150)

    def popen(command, **kwargs):
        return real_popen([sys.executable, '-c', code], **kwargs)

    monkeypatch.setattr(headless.subprocess, 'Popen', popen)
    return headless.start(str(source)), registry


def test_worker_that_exits_at_once_is_reported_exited(tmp_path, monkeypatch):
    record, registry = _start(tmp_path, monkeypatch, 'print("boom: unstamped_root"); raise SystemExit(1)')
    assert record['state'] == 'exited'
    assert record['exit_code'] == 1
    assert 'boom: unstamped_root' in record['startup_log_tail']
    on_disk = json.loads(next(registry.glob('*.json')).read_text())
    assert on_disk['state'] == 'exited' and on_disk['exit_code'] == 1


def test_worker_that_outlives_the_window_stays_running(tmp_path, monkeypatch):
    source, registry = _isolate(tmp_path, monkeypatch, InstallEngineRoot('published', tmp_path / 'published', None))
    monkeypatch.setattr(headless, '_pid_birth', lambda pid: None)
    monkeypatch.setattr(headless.fire, '_LIVENESS_POLL_INTERVAL_S', 0.01)
    monkeypatch.setattr(headless.fire, '_LIVENESS_POLL_ATTEMPTS', 3)
    real_popen = headless.subprocess.Popen
    children = []

    def popen(command, **kwargs):
        children.append(real_popen([sys.executable, '-c', 'import time; time.sleep(30)'], **kwargs))
        return children[-1]

    monkeypatch.setattr(headless.subprocess, 'Popen', popen)
    try:
        record = headless.start(str(source))
        assert record['state'] == 'running'
        assert 'exit_code' not in record and 'startup_log_tail' not in record
    finally:
        for child in children:
            child.kill()
            child.wait()


@pytest.mark.parametrize(('exit_code', 'outcome'), [(17, 'failed'), (0, 'unknown')])
def test_parent_observed_fast_exit_records_driver_pid_and_actual_code(tmp_path, monkeypatch, exit_code, outcome):
    from coordinator_core.ops.workflow_fire import completion

    source, registry = _isolate(tmp_path, monkeypatch, InstallEngineRoot('published', tmp_path / 'published', None))
    monkeypatch.setattr(headless, '_pid_birth', lambda _: None)
    monkeypatch.setattr(headless, '_spawn_worker', lambda *a, **k: SimpleNamespace(pid=12345, poll=lambda: exit_code))
    monkeypatch.setattr('coordinator_core.bash_guards._heavy_command_class.admit_before_spawn_in_process',
                        lambda *a: SimpleNamespace(admitted=True))
    refreshed = []

    def refresh(record):
        checkpoint = registry / f"{record['fire_id']}.json"
        assert json.loads(checkpoint.read_bytes())['outcome'] == outcome
        assert json.loads(Path(record['driver_receipt_path']).read_bytes())['exit_code'] == exit_code
        refreshed.append(record['fire_id'])

    monkeypatch.setattr(headless, '_refresh_owner_workflow', refresh)
    monkeypatch.setattr(completion, 'recipient_ended', lambda _: False)
    result = headless.start(str(source), notify_to='owner')

    receipt = registry / 'headless' / result['fire_id'] / 'process.json'
    saved = json.loads((registry / f"{result['fire_id']}.json").read_bytes())
    assert saved['driver_receipt_path'] == str(receipt)
    assert saved['state'] == 'exited' and saved['execution_started'] is None
    assert saved['outcome'] == outcome and saved['ended_at'] == saved['status_checked_at']
    assert saved['notify_owner_released'] and completion._pending(saved)
    written = json.loads(receipt.read_bytes())
    assert {k: written[k] for k in ('pid', 'exit_code')} == {'pid': 12345, 'exit_code': exit_code}
    assert written['exit_reason']['kind'] == 'external-kill'
    assert refreshed == [result['fire_id']]


def test_parent_does_not_replace_or_refresh_the_completed_drivers_record(tmp_path, monkeypatch):
    source, registry = _isolate(tmp_path, monkeypatch, InstallEngineRoot('published', tmp_path / 'published', None))
    monkeypatch.setattr(headless, '_pid_birth', lambda _: None)
    monkeypatch.setattr('coordinator_core.bash_guards._heavy_command_class.admit_before_spawn_in_process',
                        lambda *a: SimpleNamespace(admitted=True))

    def completed_child():
        checkpoint = next(registry.glob('*.json'))
        record = headless.fire._read_record(checkpoint)
        record.update(state='exited', outcome='clean', exit_code=0, result={'author': 'driver'})
        headless._save_record(checkpoint, record)
        return 0

    monkeypatch.setattr(headless, '_spawn_worker', lambda *a, **k: SimpleNamespace(pid=12345, poll=completed_child))
    monkeypatch.setattr(headless, '_refresh_owner_workflow', lambda *_: pytest.fail('parent duplicated terminal refresh'))
    finished = headless.start(str(source))

    assert finished['state'] == 'exited' and finished['outcome'] == 'clean'
    assert finished['result'] == {'author': 'driver'}
    assert 'startup_log_tail' not in finished


@pytest.mark.parametrize('owned', [True, False])
def test_driver_terminal_receipt_is_written_only_for_its_own_pid_after_checkpoint(tmp_path, monkeypatch, owned):
    from coordinator_core.ops.workflow_fire.tests.test_headless import record

    registry = tmp_path / 'registry'
    artifacts = registry / 'headless' / 'test'
    artifacts.mkdir(parents=True)
    bootstrap = record(tmp_path, 'return {};')
    fire_path = registry / 'test.json'
    receipt = artifacts / 'process.json'
    row = json.loads(bootstrap.read_bytes())
    row.update(artifact_dir=str(artifacts), journal_path=str(artifacts / 'journal.jsonl'),
               driver_receipt_path=str(receipt), state='running', pid=os.getpid() + (not owned))
    fire_path.write_text(json.dumps(row), encoding='utf-8')
    (artifacts / 'start').touch()
    assert not receipt.exists()
    monkeypatch.setattr(headless.subprocess, 'Popen', lambda *a, **k: SimpleNamespace(
        pid=10, stdout=[json.dumps({'type': 'result', 'result': {}})], poll=lambda: 0, wait=lambda: 0))
    real_publish = headless.fire._publish_receipt_bytes

    def publish(path, data):
        if path == receipt:
            assert json.loads(fire_path.read_bytes())['state'] == 'exited'
        return real_publish(path, data)

    monkeypatch.setattr(headless.fire, '_publish_receipt_bytes', publish)

    finished = headless.execute(fire_path, terminal_runner=lambda *args: None)

    assert finished['outcome'] == 'clean'
    if owned:
        assert json.loads(receipt.read_bytes()) == {'pid': os.getpid(), 'exit_code': 0}
    else:
        assert not receipt.exists()
