import json
import os
import sqlite3

import pytest

from coordinator_core.codex_runner import usage_index, workflow
from coordinator_core.codex_runner.tests.test_workflow_provenance_spawns import complete_receipt


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path))
    monkeypatch.setenv('COORDINATOR_LOCK_ROOT', str(tmp_path / 'locks'))
    receipt = complete_receipt()
    path = tmp_path / 'state' / 'codex-usage' / (receipt['broker_root_session_id'] + '.jsonl')
    return path, receipt


def _publish(receipt, request=1):
    return workflow._append_canonical_usage(dict(receipt, broker_request_id=request))


def _checkpoint(path):
    with sqlite3.connect(path.with_suffix('.usage-index.sqlite3')) as db:
        fingerprint, pending = db.execute('SELECT fingerprint, pending FROM checkpoint').fetchone()
        return json.loads(fingerprint)[2], pending, db.execute('SELECT COUNT(*) FROM usage').fetchone()[0]


def test_cutoff_prepares_at_execution_start_then_replays_and_appends(ledger, monkeypatch):
    path, receipt = ledger
    assert _publish(receipt)['status'] == 'appended'
    prefix = b'{"type":"coordinator_execution","payload":{"pad":"'
    suffix = b'"}}\n'
    padding = 4_196_590 - path.stat().st_size - len(prefix) - len(suffix)
    with path.open('ab') as stream:
        stream.write(prefix + b'x' * padding + suffix)
    assert path.stat().st_size == 4_196_590
    assert _publish(receipt)['needs_index_preparation']
    workflow._record_execution(receipt['broker_root_session_id'], 'fire-b', 1, 'started')
    original = usage_index.UsageIndex._index_from
    offsets = []

    def record_offset(index, offset):
        offsets.append(offset)
        return original(index, offset)

    monkeypatch.setattr(usage_index.UsageIndex, '_index_from', record_offset)
    before = path.stat().st_size
    assert before > 4_196_590
    assert _publish(receipt)['status'] == 'duplicate'
    assert _publish(receipt, 2)['status'] == 'appended'
    assert offsets == [before]
    assert _checkpoint(path) == (path.stat().st_size, None, 2)


def test_recovers_fsynced_rows_after_checkpoint_failure(ledger, monkeypatch):
    path, receipt = ledger
    assert _publish(receipt)['status'] == 'appended'
    old_offset = path.stat().st_size
    offsets = []
    original = usage_index.UsageIndex._index_from

    def record_offset(index, offset):
        offsets.append(offset)
        if len(offsets) == 1:
            raise OSError('interrupted after source fsync')
        return original(index, offset)

    monkeypatch.setattr(usage_index.UsageIndex, '_index_from', record_offset)
    assert _publish(receipt, 2)['status'] == 'failed'
    assert path.stat().st_size > old_offset
    offset, pending, count = _checkpoint(path)
    assert (offset, count) == (old_offset, 1)
    assert path.read_bytes()[offset:] == pending
    assert _publish(receipt, 2)['status'] == 'duplicate'
    assert offsets == [old_offset, 0]
    assert _checkpoint(path) == (path.stat().st_size, None, 2)


@pytest.mark.parametrize('large', [False, True])
def test_interrupted_append_rebuilds_edited_prefix_even_with_expected_suffix(ledger, monkeypatch, large):
    path, receipt = ledger
    assert _publish(receipt)['status'] == 'appended'
    if large:
        with path.open('ab') as stream:
            stream.write(b'{"type":"coordinator_execution","padding":"' + b'x' * (64 * 1024) + b'"}\n')
        workflow._record_execution(receipt['broker_root_session_id'], 'prime', 1, 'started')
    before = path.stat().st_size

    def interrupt(index, offset):
        raise OSError('interrupted after source fsync')

    with monkeypatch.context() as patch:
        patch.setattr(usage_index.UsageIndex, '_index_from', interrupt)
        assert _publish(receipt, 2)['status'] == 'failed'
    offset, pending, rows = _checkpoint(path)
    assert (offset, rows) == (before, 1)
    assert path.read_bytes()[before:] == pending
    with path.open('r+b') as stream:
        prefix = stream.readline()
        edited = prefix.replace(b'"output_tokens": 12', b'"output_tokens": 13')
        assert len(edited) == len(prefix) and edited != prefix
        stream.seek(0)
        stream.write(edited)
    assert path.read_bytes()[before:] == pending
    if large:
        assert _publish(receipt)['needs_index_preparation']
        assert _checkpoint(path) == (before, pending, 1)
    conflict = workflow._publish_canonical_usage(receipt)
    assert conflict['status'] == 'failed' and 'different counters' in conflict['reason']
    assert _publish(receipt, 2)['status'] == 'duplicate'
    assert _checkpoint(path) == (path.stat().st_size, None, 2)


def test_recovers_intent_that_never_reached_source(ledger, monkeypatch):
    path, receipt = ledger
    assert _publish(receipt)['status'] == 'appended'
    old_offset = path.stat().st_size
    with monkeypatch.context() as patch:
        original = usage_index.UsageIndex._checkpoint

        def interrupt(index, fingerprint, pending=None):
            original(index, fingerprint, pending)
            if pending is not None:
                index.db.commit()
                raise OSError('interrupted after intent commit')

        patch.setattr(usage_index.UsageIndex, '_checkpoint', interrupt)
        assert _publish(receipt, 2)['status'] == 'failed'
    assert path.stat().st_size == old_offset
    assert _publish(receipt, 2)['status'] == 'appended'
    assert _checkpoint(path) == (path.stat().st_size, None, 2)


def test_torn_tail_refuses_and_rolls_back_index_and_execution(ledger):
    path, receipt = ledger
    assert _publish(receipt)['status'] == 'appended'
    before = _checkpoint(path)
    valid = path.read_bytes().replace(b'"fire-a:1"', b'"fire-a:2"')
    torn = valid + b'{"type":'
    with path.open('ab') as stream:
        stream.write(torn)
    assert _publish(receipt, 2)['status'] == 'failed'
    workflow._record_execution(receipt['broker_root_session_id'], 'fire-b', 1, 'started')
    assert _checkpoint(path) == before
    assert path.read_bytes()[before[0]:] == torn


def test_complete_prefix_of_interrupted_batch_is_indexed_once(ledger, monkeypatch):
    path, receipt = ledger
    assert _publish(receipt)['status'] == 'appended'
    checkpoint = usage_index.UsageIndex._checkpoint
    with monkeypatch.context() as patch:
        def interrupt(index, fingerprint, pending=None):
            checkpoint(index, fingerprint, pending)
            if pending is not None:
                index.db.commit()
                index.stream.write(pending.splitlines(keepends=True)[0])
                index.stream.flush()
                raise OSError('interrupted between complete source rows')

        patch.setattr(usage_index.UsageIndex, '_checkpoint', interrupt)
        batched = dict(receipt, broker_request_id=2, usage_events=receipt['usage_events'] * 2)
        assert workflow._append_canonical_usage(batched)['status'] == 'failed'
    assert workflow._append_canonical_usage(batched)['status'] == 'appended'
    assert workflow._append_canonical_usage(batched)['status'] == 'duplicate'
    assert _checkpoint(path) == (path.stat().st_size, None, 3)


@pytest.mark.parametrize('replacement', [False, True])
def test_same_size_edit_rebuilds_even_with_restored_mtime(ledger, replacement):
    path, receipt = ledger
    assert _publish(receipt)['status'] == 'appended'
    old = path.stat()
    changed = path.read_bytes().replace(b'"output_tokens": 12', b'"output_tokens": 13')
    assert len(changed) == old.st_size
    destination = path.with_suffix('.replacement') if replacement else path
    destination.write_bytes(changed)
    os.utime(destination, ns=(old.st_atime_ns, old.st_mtime_ns))
    if replacement:
        destination.replace(path)
    conflict = _publish(receipt)
    assert conflict['status'] == 'failed'
    assert 'different counters' in conflict['reason']
    assert path.read_bytes() == changed


def test_execution_advances_offset_without_inserting_usage(ledger):
    path, receipt = ledger
    parent = receipt['broker_root_session_id']
    child = receipt['native_thread_id']
    assert _publish(receipt)['status'] == 'appended'
    for phase in ('started', 'completed'):
        workflow._record_execution(parent, 'fire-a', 1, phase)
    assert _checkpoint(path) == (path.stat().st_size, None, 1)
    with workflow.held_lock(path.resolve(), timeout=0.05), usage_index.open_usage_index(path) as index:
        assert index.latest(child) == index.request(child, 'fire-a:1')


def test_append_refuses_a_tail_that_differs_from_the_appended_rows(ledger, monkeypatch):
    path, receipt = ledger
    assert _publish(receipt)['status'] == 'appended'
    size = path.stat().st_size
    fsync = os.fsync
    tampered = []

    def tamper(fd):
        fsync(fd)
        if tampered:
            return
        tampered.append(True)
        with path.open('r+b') as stream:
            stream.seek(size)
            tail = stream.read()
            edited = tail.replace(b'"output_tokens": 12', b'"output_tokens": 13')
            assert len(edited) == len(tail) and edited != tail
            stream.seek(size)
            stream.write(edited)

    monkeypatch.setattr(os, 'fsync', tamper)
    assert _publish(receipt, 2)['status'] == 'failed'
