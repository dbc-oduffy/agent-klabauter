"""A headless owner records why it exits: worker.log line plus process.json exit_reason."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from coordinator_core.ops.workflow_fire import fire, headless

REPO = Path(__file__).resolve().parents[4]

_DRIVER = """
import sys, time
from pathlib import Path
from coordinator_core.ops.workflow_fire import headless
mode = sys.argv[2]
def fake_execute(path):
    print('ready', file=sys.stderr, flush=True)
    if mode == 'raise':
        raise RuntimeError('boom')
    time.sleep(60)
headless.execute = fake_execute
if mode == 'parent':
    headless._watch_parent = lambda *a, **k: None
sys.exit(headless._run_owner(Path(sys.argv[1])))
"""


def _record(tmp_path) -> tuple[Path, Path]:
    record_path = tmp_path / 'fire1.json'
    receipt = tmp_path / 'headless' / 'fire1' / 'process.json'
    receipt.parent.mkdir(parents=True)
    fire._write_record(record_path, {'fire_id': 'fire1', 'state': 'running', 'driver_receipt_path': str(receipt)})
    return record_path, receipt


def _launch(tmp_path, record_path, mode):
    log = tmp_path / 'worker.log'
    kwargs = {}
    if os.name == 'nt':
        kwargs['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    env = {**os.environ, 'PYTHONPATH': str(REPO) + os.pathsep + os.environ.get('PYTHONPATH', '')}
    with log.open('wb') as out:
        proc = subprocess.Popen([sys.executable, '-P', '-c', _DRIVER, str(record_path), mode],
                                stderr=out, stdout=out, cwd=REPO, env=env, **kwargs)
    return proc, log


def _wait_ready(log: Path) -> None:
    deadline = time.time() + 30
    while time.time() < deadline:
        if log.exists() and 'ready' in log.read_text(errors='replace'):
            return
        time.sleep(0.05)
    raise AssertionError('driver never became ready')


def test_exception_records_reason_in_log_and_receipt(tmp_path):
    record_path, receipt = _record(tmp_path)
    proc, log = _launch(tmp_path, record_path, 'raise')
    assert proc.wait(timeout=60) != 0
    assert '[headless] owner exit: exception' in log.read_text(errors='replace')
    reason = json.loads(receipt.read_text())['exit_reason']
    assert reason['kind'] == 'exception' and 'RuntimeError: boom' in reason['detail'] and reason['at'] > 0


def test_terminating_signal_records_reason_and_exits_128_plus_sig(tmp_path):
    import signal

    record_path, receipt = _record(tmp_path)
    proc, log = _launch(tmp_path, record_path, 'sleep')
    _wait_ready(log)
    time.sleep(0.5)
    sig = signal.CTRL_BREAK_EVENT if os.name == 'nt' else signal.SIGTERM
    proc.send_signal(sig)
    code = proc.wait(timeout=60)
    assert '[headless] owner exit: signal' in log.read_text(errors='replace')
    data = json.loads(receipt.read_text())
    assert data['exit_reason']['kind'] == 'signal'
    assert data['exit_code'] == code and code > 128


def test_parent_loss_is_noted_and_rides_the_eventual_exit_reason(tmp_path, monkeypatch, capsys):
    record_path, receipt = _record(tmp_path)
    monkeypatch.setattr(headless, '_PARENT_LOST', {})
    monkeypatch.setattr(headless, '_OWNER_EXIT_RECORDED', type(headless._OWNER_EXIT_RECORDED)())
    gone = SimpleNamespace(pid=999999, create_time=lambda: 1.0, is_running=lambda: False)
    assert headless._watch_parent(poll_s=0, parent=gone) is True
    assert headless._PARENT_LOST['pid'] == 999999
    headless._record_owner_exit(record_path, headless._exit_reason('signal', 'SIGHUP'), 129)
    err = capsys.readouterr().err
    assert 'parent pid 999999 lost' in err and '[headless] owner exit: signal SIGHUP; parent lost at' in err
    assert 'parent lost' in json.loads(receipt.read_text())['exit_reason']['detail']


def test_first_recorded_reason_wins(tmp_path, monkeypatch):
    record_path, receipt = _record(tmp_path)
    monkeypatch.setattr(headless, '_PARENT_LOST', {})
    monkeypatch.setattr(headless, '_OWNER_EXIT_RECORDED', type(headless._OWNER_EXIT_RECORDED)())
    headless._record_owner_exit(record_path, headless._exit_reason('signal', 'SIGTERM'), 143)
    headless._record_owner_exit(record_path, headless._exit_reason('exception', 'late'), 1)
    assert json.loads(receipt.read_text())['exit_reason']['kind'] == 'signal'


def test_launcher_poll_stamps_external_kill_only_when_owner_left_no_reason(tmp_path):
    record_path, receipt = _record(tmp_path)
    record = {**fire._read_record(record_path), 'state': 'exited', 'pid': 4242}
    headless._write_driver_receipt(record_path, record, 4242, 137,
                                   headless._read_receipt_reason(record) or headless._exit_reason('external-kill', '137'))
    first = json.loads(receipt.read_text())
    assert first['exit_reason']['kind'] == 'external-kill' and first['exit_reason']['detail'] == '137'
    own = headless._exit_reason('signal', 'SIGTERM')
    receipt.write_text(json.dumps({'pid': 4242, 'exit_code': 143, 'exit_reason': own}))
    record['driver_receipt_path'] = str(receipt)
    assert headless._read_receipt_reason(record) == own


def test_receipt_without_reason_keeps_the_legacy_shape(tmp_path):
    record_path, receipt = _record(tmp_path)
    record = {**fire._read_record(record_path), 'state': 'exited', 'pid': 4242}
    headless._write_driver_receipt(record_path, record, 4242, 0)
    assert json.loads(receipt.read_text()) == {'pid': 4242, 'exit_code': 0}


def test_warm_reply_writes_in_flight_breadcrumb_before_the_call(tmp_path, monkeypatch):
    from coordinator_core.warm import client, skew

    seen = {}

    def dispatch(message, read_deadline_secs=None):
        seen.update(json.loads((tmp_path / 'warm_route.json').read_text()))
        return None

    monkeypatch.setattr(client, 'is_warm_enabled', lambda: True)
    monkeypatch.setattr(skew, 'compute_client_token', lambda root: 'tok')
    monkeypatch.setattr(client, 'try_warm_dispatch_no_spawn', dispatch)
    monkeypatch.setattr(client, 'spawn_wanted', lambda: False)
    headless._warm_reply('some.op', {}, str(tmp_path), tmp_path)
    assert seen['route'] == 'in-flight' and seen['op'] == 'some.op' and seen['started_at'] > 0
    assert json.loads((tmp_path / 'warm_route.json').read_text())['route'] == 'cold'
