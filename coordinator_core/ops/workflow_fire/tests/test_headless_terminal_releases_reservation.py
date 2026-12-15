"""A terminal fire record frees the box-memory admission reservation taken for its worker."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.bash_guards import _heavy_command_class as hcc
from coordinator_core.ops.workflow_fire import headless

KEY = 'headless-workflow-worker'


@pytest.fixture
def admission(tmp_path, monkeypatch):
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path / 'settings'))
    host = hcc._load_box_memory_host()
    path = host.admission_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    return host, path


def _held(host, path) -> int:
    return host.reserved_bytes(path)


def _reserve(admission, record):
    host, path = admission
    headless._reserve_admission(record, SimpleNamespace(key=KEY, peak_gib=0.5), os.getpid())
    assert record['admission_key'] == KEY and record['admission_pid'] == os.getpid()
    assert _held(host, path) > 0


@pytest.mark.parametrize('outcome', ['clean', 'failed', 'halted', 'parked'])
def test_release_frees_the_row_for_each_terminal_outcome(admission, outcome):
    host, path = admission
    record = {'state': 'exited', 'outcome': outcome}
    _reserve(admission, record)
    headless._release_admission(record)
    assert _held(host, path) == 0
    headless._release_admission(record)  # idempotent
    assert _held(host, path) == 0


def test_release_without_a_recorded_reservation_is_a_noop(admission):
    headless._release_admission({'state': 'exited'})
    headless._release_admission({'admission_key': KEY, 'admission_pid': 'x'})


def test_release_failure_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('host gone')

    monkeypatch.setattr(hcc, 'release_spawn', boom)
    headless._release_admission({'admission_key': KEY, 'admission_pid': 1})


def test_reserve_failure_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('host gone')

    monkeypatch.setattr(hcc, 'register_spawn', boom)
    record: dict = {}
    headless._reserve_admission(record, SimpleNamespace(key=KEY, peak_gib=0.5), 1)
    assert 'admission_key' not in record


def test_reserve_skips_an_admission_without_a_key():
    record: dict = {}
    headless._reserve_admission(record, SimpleNamespace(admitted=True), 1)
    assert record == {}


@pytest.mark.parametrize('fails', [False, True])
def test_execute_terminal_write_releases_and_survives_release_failure(tmp_path, monkeypatch, admission, fails):
    from coordinator_core.ops.workflow_fire.tests.test_headless import record

    host, adm_path = admission
    registry = tmp_path / 'registry'
    artifacts = registry / 'headless' / 'test'
    artifacts.mkdir(parents=True)
    row = json.loads(record(tmp_path, 'return {};').read_bytes())
    row.update(artifact_dir=str(artifacts), journal_path=str(artifacts / 'journal.jsonl'),
               driver_receipt_path=str(artifacts / 'process.json'), state='running', pid=os.getpid())
    _reserve(admission, row)
    fire_path = registry / 'test.json'
    fire_path.write_text(json.dumps(row), encoding='utf-8')
    (artifacts / 'start').touch()
    monkeypatch.setattr(headless.subprocess, 'Popen', lambda *a, **k: SimpleNamespace(
        pid=10, stdout=[json.dumps({'type': 'result', 'result': {}})], poll=lambda: 0, wait=lambda: 0))
    if fails:
        def boom(*a, **k):
            raise RuntimeError('host gone')

        monkeypatch.setattr(hcc, 'release_spawn', boom)

    finished = headless.execute(fire_path, terminal_runner=lambda *args: None)

    assert finished['state'] == 'exited' and finished['outcome'] == 'clean'
    assert json.loads(Path(fire_path).read_bytes())['state'] == 'exited'
    assert (_held(host, adm_path) > 0) is fails


def test_issued_deadline_reconcile_of_a_running_record_releases_the_reservation(tmp_path, admission):
    from coordinator_core.ops.workflow_fire import issued_deadline

    host, path = admission
    record = {'state': 'running', 'fire_id': 'f' * 32}
    _reserve(admission, record)
    record_path = tmp_path / 'record.json'
    record_path.write_text(json.dumps(record), encoding='utf-8')
    witness = SimpleNamespace(
        fire=SimpleNamespace(), outcome='verified-gone', evidence='x')
    from dataclasses import dataclass

    @dataclass
    class _Fire:
        pass

    witness.fire = _Fire()
    issued_deadline._stamp_reconciled_record(record_path, witness)
    assert _held(host, path) == 0
    assert json.loads(record_path.read_text(encoding='utf-8'))['state'] == 'exited'
