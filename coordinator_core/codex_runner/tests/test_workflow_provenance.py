"""Accounting uses actual exec event fields, keeping broker lineage separate."""
import subprocess
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.codex_runner import workflow
from coordinator_core.testing import git_setup


















@pytest.fixture(autouse=True)
def _approval_grant(monkeypatch):
    monkeypatch.setenv("COORDINATOR_PERMISSION_MODE", "auto")


@pytest.fixture(autouse=True)
def scratch_usage_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path / 'settings'))
    monkeypatch.setenv('COORDINATOR_LOCK_ROOT', str(tmp_path / 'locks'))
    (tmp_path / 'codex-home').mkdir()
    monkeypatch.setenv('CODEX_HOME', str(tmp_path / 'codex-home'))
    (Path.home() / '.gemini' / 'antigravity-cli' / 'brain').mkdir(parents=True)
    monkeypatch.setenv('COORDINATOR_SCRATCH_ROOT_PIN', str(tmp_path / 'agy-scratch'))
    (tmp_path / 'local-app-data').mkdir()
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local-app-data'))


def test_recorded_native_exec_shape_has_thread_and_cache_usage_only(tmp_path: Path) -> None:
    # Shape observed in the installed Windows exec smoke; no turn/model fields.
    path = tmp_path / "stdout.jsonl"
    path.write_text('\n'.join(json.dumps(event) for event in [
        {"type": "thread.started", "thread_id": "01a1b826-0012-72a0-a4d0-eae0ae828f4c"},
        {"type": "turn.started"},
        {"type": "turn.completed", "usage": {"input_tokens": 15568,
         "cached_input_tokens": 0, "cache_write_input_tokens": 0,
         "output_tokens": 15, "reasoning_output_tokens": 0}},
    ]), encoding="utf-8")
    observed = workflow._event_provenance(path, "codex")
    assert observed["native_thread_id"] == "01a1b826-0012-72a0-a4d0-eae0ae828f4c"
    assert observed["observed_turn_usage_total"] == observed["usage"]
    assert observed["usage"]["input_tokens"] == 15568
    for field in ("native_turn_id", "native_total_usage", "model", "effort"):
        assert observed[field] == "unknown"


@pytest.mark.parametrize('invalid', [None, 'identity', 'pid', 'parent', 'role', 'resume', 'conflict', 'unknown', 'reroute', 'oversize'])
def test_process_joins_only_same_worker_native_startup_model(tmp_path, invalid):
    sample = complete_receipt()
    child = sample['native_thread_id']
    events = [{'type': 'thread.started', 'thread_id': child},
              {'type': 'turn.completed', 'usage': sample['usage_events'][0]}]
    (tmp_path / 'stdout.jsonl').write_text('\n'.join(map(json.dumps, events)))
    record = {'schema_version': 1, 'provider': 'codex', 'session_id': child, 'pid': 12,
              'parent_session_id': sample['broker_root_session_id'], 'role': 'workflow-agent',
              'session_start_model': 'gpt-6-luna',
              'session_start_model_evidence': {'source': 'session_start_payload', 'session_source': 'startup'}}
    if invalid in ('identity', 'pid', 'parent', 'role', 'unknown'):
        key, value = {'identity': ('session_id', sample['broker_root_session_id']),
                      'pid': ('pid', 13), 'parent': ('parent_session_id', None),
                      'role': ('role', 'em'), 'unknown': ('session_start_model', 'unknown')}[invalid]
        record[key] = value
    elif invalid == 'resume':
        record['session_start_model_evidence']['session_source'] = 'resume'
    elif invalid == 'conflict':
        record['session_start_model_conflict'] = True
    elif invalid == 'reroute':
        record['session_start_model_initial'] = 'gpt-6.2-astra'
    elif invalid == 'oversize':
        record['padding'] = 'x' * (64 * 1024)
    directory = Path(os.environ['COORDINATOR_SETTINGS_HOME']) / 'host-sessions' / 'codex'
    directory.mkdir(parents=True)
    (directory / f'{child}.json').write_text(json.dumps(record))
    receipt = workflow._save_process(tmp_path, SimpleNamespace(pid=12, returncode=0), 'codex', {}, 'requested-astra',
        broker_root_session_id=sample['broker_root_session_id'], broker_request_id=1, broker_fire_id='fire-a')
    assert receipt['model'] == ('unknown' if invalid else 'gpt-6-luna')
    assert receipt['usage_observations'][0]['model'] == receipt['model']
    rows = [json.loads(line) for line in Path(receipt['canonical_usage']['path']).read_text().splitlines()]
    assert rows[0]['payload']['model'] == (None if invalid else 'gpt-6-luna')
    if not invalid:
        assert rows[0]['payload']['model_evidence']['source'] == 'session_start_payload'


def test_muse_run_usage_maps_total_input_cached_subset_and_excludes_reasoning(tmp_path: Path) -> None:
    sid = "00000000-0000-4000-8000-000000000002"
    path = tmp_path / "stdout.jsonl"
    path.write_text('\n'.join(json.dumps(event) for event in [
        {"payload_type": "run.model.configured", "stream": {"kind": "session", "id": sid},
         "payload": {"model_id": "muse-wonder-1.0"}},
        {"payload_type": "run.usage", "stream": {"kind": "session", "id": sid},
         "payload": {"models": [{"model": "muse-wonder-1.0", "input_tokens": 1000, "cached_tokens": 250,
                                 "output_tokens": 40, "reasoning_tokens": 9, "calls": 1}], "calls": 1}},
    ]), encoding="utf-8")
    observed = workflow._event_provenance(path, "muse")
    assert observed["native_thread_id"] == sid and observed["model"] == "muse-wonder-1.0"
    assert observed["usage"] == {"input_tokens": 1000, "output_tokens": 40,
                                  "cache_read_input_tokens": 250, "cache_creation_input_tokens": 0}
    assert observed["usage_events"] == [observed["usage"]]


def test_muse_canonical_usage_subtracts_the_cached_subset(tmp_path: Path) -> None:
    receipt = complete_receipt()
    receipt.update(backend='muse', usage_observations=[{'model': 'muse-wonder-1.0'}],
                   usage_events=[{'input_tokens': 1000, 'cache_read_input_tokens': 250,
                                  'cache_creation_input_tokens': 0, 'output_tokens': 40}])
    first = workflow._append_canonical_usage(receipt)
    assert first['status'] == 'appended' and workflow._append_canonical_usage(receipt)['status'] == 'duplicate'
    payload = [json.loads(line) for line in Path(first['path']).read_text().splitlines()][0]['payload']
    assert payload['provider'] == 'muse' and payload['model'] == 'muse-wonder-1.0'
    assert payload['usage'] == {'input_tokens': 750, 'output_tokens': 40,
                                'cache_read_input_tokens': 250, 'cache_creation_input_tokens': 0}


def test_identical_unidentified_turn_counters_are_not_guessed_duplicates(tmp_path: Path) -> None:
    path = tmp_path / "stdout.jsonl"
    event = {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 5}}
    path.write_text(json.dumps(event) + '\n' + json.dumps(event), encoding="utf-8")
    observed = workflow._event_provenance(path, "codex")
    assert observed["observed_turn_usage_total"] == {"input_tokens": 20, "cached_input_tokens": 10}
    assert len(observed["usage_events"]) == 2
    assert observed["native_total_usage"] == "unknown"


def test_process_receipt_distinguishes_broker_lineage_from_native_identity(tmp_path: Path) -> None:
    (tmp_path / "stdout.jsonl").write_text('', encoding="utf-8")
    workflow._save_process(tmp_path, SimpleNamespace(pid=12, returncode=0), "codex", {}, "requested",
        broker_root_session_id="broker-root", broker_request_id=7, broker_fire_id="fire-a")
    receipt = json.loads((tmp_path / "process.json").read_text())
    assert receipt["broker_root_session_id"] == "broker-root"
    assert receipt["broker_request_id"] == 7 and receipt["broker_fire_id"] == "fire-a"
    assert receipt["native_thread_id"] == "unknown"
    assert "native_parent_id" not in receipt
    assert receipt["model"] == "unknown" and receipt["requested_model"] == "requested"


def test_process_receipt_uses_recorded_admission_root_when_not_explicit(tmp_path: Path) -> None:
    (tmp_path / "admission.json").write_text(json.dumps({"session_id": "admitted-root"}))
    workflow._save_process(tmp_path, SimpleNamespace(pid=12, returncode=1), "codex", {}, None)
    receipt = json.loads((tmp_path / "process.json").read_text())
    assert receipt["broker_root_session_id"] == "admitted-root"
    assert receipt["broker_request_id"] is None


def complete_receipt():
    return {
        'native_thread_id': '01a1b826-0012-72a0-a4d0-eae0ae828f4c',
        'broker_root_session_id': '01a1b63b-acfb-78d1-86f2-a74ad6ca4572',
        'broker_fire_id': 'fire-a', 'broker_request_id': 1, 'backend': 'codex',
        'model': 'unknown', 'effort': 'unknown', 'native_turn_id': 'unknown',
        'native_total_usage': 'unknown',
        'usage_events': [{'input_tokens': 100, 'cached_input_tokens': 60,
                          'cache_write_input_tokens': 0, 'output_tokens': 12,
                          'reasoning_output_tokens': 5}],
    }


def test_canonical_usage_subtracts_cached_and_does_not_double_reasoning(tmp_path: Path) -> None:
    first = workflow._append_canonical_usage(complete_receipt())
    second = workflow._append_canonical_usage(complete_receipt())
    assert first['status'] == 'appended' and second['status'] == 'duplicate'
    from pathlib import Path
    events = [json.loads(line) for line in Path(first['path']).read_text().splitlines()]
    assert len(events) == 1
    payload = events[0]['payload']
    assert payload['usage'] == {'input_tokens': 40, 'output_tokens': 12,
        'cache_read_input_tokens': 60, 'cache_creation_input_tokens': 0}
    assert payload['session_id'] == complete_receipt()['native_thread_id']
    assert payload['parent_session_id'] == complete_receipt()['broker_root_session_id']
    assert payload['request_id'] == 'fire-a:1'
    assert payload['model'] is None and payload['effort'] is None and payload['service_tier'] is None
    assert 'native_turn_id' not in payload and 'native_total_usage' not in payload


def _ledger_payloads(tmp_path: Path) -> list[dict]:
    return [json.loads(line)['payload']
            for path in (tmp_path / 'settings' / 'state' / 'codex-usage').glob('*.jsonl')
            for line in path.read_text(encoding='utf-8').splitlines()
            if json.loads(line).get('type') == 'coordinator_usage']


@pytest.mark.parametrize(('given', 'stored'), [
    ('ask-x', 'ask-x'), ('ask-x.workflow', 'ask-x'), (None, None), ('', None)])
def test_worker_usage_record_carries_the_bare_run_id_only_when_launched_with_one(tmp_path, monkeypatch, given, stored):
    usage = complete_receipt()
    events = [{'type': 'thread.started', 'thread_id': usage['native_thread_id'], 'model': 'gpt-6.1-sol'},
              {'type': 'turn.completed', 'usage': usage['usage_events'][0]}]

    def execute(argv, prompt, *, stdout, **kwargs):
        stdout.write(('\n'.join(map(json.dumps, events)) + '\n').encode())
        Path(argv[argv.index('-o') + 1]).write_text('done')
        return SimpleNamespace(pid=12, returncode=0)

    monkeypatch.setattr(workflow, '_run_admitted', execute)
    monkeypatch.setattr(workflow, 'resolve_codex', lambda **kw: ['/bin/codex-fixture'])
    monkeypatch.setattr(workflow, 'preflight_auth', lambda **kw: None)
    monkeypatch.setattr(workflow, 'shape_codex_child', lambda *a, **kw: None)
    from coordinator_core.warm import sandboxed_spawn
    monkeypatch.setattr(sandboxed_spawn, 'caller_is_sandboxed', lambda: False)
    workflow.run_agent('work', {'codexModel': 'gpt-6.1-sol'}, repo_root=tmp_path, artifact_dir=tmp_path / 'art',
                       parent_session_id=usage['broker_root_session_id'], fire_id='fire-a', request_id=1,
                       **({} if given is None else {'run_id': given}))
    [payload] = _ledger_payloads(tmp_path)
    assert payload.get('run_id') == stored
    assert ('run_id' in payload) is (stored is not None)


@pytest.mark.parametrize(('given', 'stored'), [('ask-x', 'ask-x'), (None, None)])
def test_admitted_spawn_publishes_the_run_id_on_the_first_ledger_record(tmp_path, monkeypatch, given, stored):
    """`_run_admitted` publishes the record itself; a later publish of the same request is dropped as a duplicate."""
    usage = complete_receipt()
    events = [{'type': 'thread.started', 'thread_id': usage['native_thread_id'], 'model': 'gpt-6.1-sol'},
              {'type': 'turn.completed', 'usage': usage['usage_events'][0]}]

    def popen(argv, *, stdout, **kwargs):
        stdout.write(('\n'.join(map(json.dumps, events)) + '\n').encode())
        stdout.flush()
        Path(argv[argv.index('-o') + 1]).write_text('done')
        return SimpleNamespace(pid=12, returncode=0, communicate=lambda *a, **kw: None, kill=lambda: None)

    host = SimpleNamespace(admission_file=lambda: None, read_recorded_peak=lambda *_: None)
    monkeypatch.setattr(workflow.capacity, '_load_box_memory_host', lambda: host)
    monkeypatch.setattr(workflow.capacity, 'admit_before_spawn',
                        lambda *a, **kw: SimpleNamespace(admitted=True, peak_gib=0.125))
    monkeypatch.setattr(workflow.capacity, 'release_spawn', lambda *a, **kw: None)
    monkeypatch.setattr(workflow.admission_post, 'post', lambda *a, **kw: {})
    monkeypatch.setattr(workflow, '_native_child_facts', lambda *a: {})
    monkeypatch.setattr(workflow, '_child_birth', lambda _: None)
    monkeypatch.setattr(workflow, '_record_worker_attribution', lambda *a, **kw: None)
    monkeypatch.setattr(workflow, 'resolve_codex', lambda **kw: ['/bin/codex-fixture'])
    monkeypatch.setattr(workflow, 'preflight_auth', lambda **kw: None)
    monkeypatch.setattr(workflow, 'shape_codex_child', lambda *a, **kw: None)
    from coordinator_core.warm import sandboxed_spawn
    monkeypatch.setattr(sandboxed_spawn, 'caller_is_sandboxed', lambda: False)
    monkeypatch.setattr(workflow.subprocess, 'Popen', popen)
    (tmp_path / '.git').mkdir()
    workflow.run_agent('work', {'codexModel': 'gpt-6.1-sol'}, repo_root=tmp_path, artifact_dir=tmp_path / 'art',
                       parent_session_id=usage['broker_root_session_id'], fire_id='fire-a', request_id=1,
                       **({} if given is None else {'run_id': given}))
    [payload] = _ledger_payloads(tmp_path)
    assert payload.get('run_id') == stored
    assert ('run_id' in payload) is (stored is not None)


def test_reply_reask_usage_record_keeps_the_launching_run_id(tmp_path, monkeypatch):
    usage = complete_receipt()
    replies = iter(['', '{"a": 1}'])
    threads = iter([usage['native_thread_id'], '01a1b826-0012-72a0-a4d0-eae0ae828f4d'])

    def execute(argv, prompt, *, stdout, **kwargs):
        events = [{'type': 'thread.started', 'thread_id': next(threads), 'model': 'gpt-6.1-sol'},
                  {'type': 'turn.completed', 'usage': usage['usage_events'][0]}]
        stdout.write(('\n'.join(map(json.dumps, events)) + '\n').encode())
        Path(argv[argv.index('-o') + 1]).write_text(next(replies))
        return SimpleNamespace(pid=12, returncode=0)

    monkeypatch.setattr(workflow, '_run_admitted', execute)
    monkeypatch.setattr(workflow, 'resolve_codex', lambda **kw: ['/bin/codex-fixture'])
    monkeypatch.setattr(workflow, 'preflight_auth', lambda **kw: None)
    monkeypatch.setattr(workflow, 'shape_codex_child', lambda *a, **kw: None)
    from coordinator_core.warm import sandboxed_spawn
    monkeypatch.setattr(sandboxed_spawn, 'caller_is_sandboxed', lambda: False)
    schema = {'type': 'object', 'properties': {'a': {'type': 'integer'}}, 'required': ['a']}
    assert workflow.run_agent('work', {'codexModel': 'gpt-6.1-sol', 'schema': schema}, repo_root=tmp_path,
                              artifact_dir=tmp_path / 'art', parent_session_id=usage['broker_root_session_id'],
                              fire_id='fire-a', request_id=1, run_id='ask-x') == {'a': 1}
    assert [p.get('run_id') for p in _ledger_payloads(tmp_path)] == ['ask-x', 'ask-x']


def test_exec_thread_totals_resume_replay_and_fresh_child(tmp_path):
    receipt = complete_receipt()
    unit = dict(input_tokens=12400, cached_input_tokens=2000, cache_write_input_tokens=400, output_tokens=1000)
    receipt.update(usage_events=[unit], usage_observations=[{'model': 'gpt-6-astra'}])
    first = workflow._append_canonical_usage(receipt)
    assert first['status'] == 'appended'
    receipt.update(broker_request_id=2, usage_events=[{k: 2*v for k, v in unit.items()}])
    assert workflow._append_canonical_usage(receipt)['status'] == 'appended'
    assert workflow._append_canonical_usage(receipt)['status'] == 'duplicate'
    receipt.update(broker_request_id=3, usage_events=[unit])
    assert workflow._append_canonical_usage(receipt)['status'] == 'incomplete'
    receipt['native_thread_id'] = '00000000-0000-4000-8000-000000000001'
    receipt['broker_request_id'] = 1
    assert workflow._append_canonical_usage(receipt)['status'] == 'appended'
    assert workflow._append_canonical_usage(receipt)['status'] == 'duplicate'
    rows = [json.loads(line)['payload'] for line in Path(first['path']).read_text().splitlines()]
    assert len(rows) == 3
    assert all(r['usage'] == dict(input_tokens=10000, output_tokens=1000,
                                  cache_read_input_tokens=2000, cache_creation_input_tokens=400) for r in rows)


def test_long_cache_write_retention_survives_worker_journal_replay(tmp_path):
    from coordinator_core.codex_status.model import empty, ingest, summary

    receipt = complete_receipt()
    receipt.update(model='gpt-6.2-astra', service_tier='standard', usage_events=[dict(
        input_tokens=272000, cached_input_tokens=10000, cache_write_input_tokens=10000,
        ttl_12h_tokens=10000, output_tokens=1000)])
    recorded = workflow._append_canonical_usage(receipt)
    assert recorded['status'] == 'appended'
    assert workflow._append_canonical_usage(receipt)['status'] == 'duplicate'
    event = json.loads(Path(recorded['path']).read_text())
    assert event['payload']['usage']['ttl_12h_tokens'] == 10000
    state = empty(receipt['broker_root_session_id'])
    ingest(state, event, {})
    assert summary(state)['usd'] == pytest.approx(2.26)


def test_multiple_turns_keep_individual_tier_thresholds_and_service_tier(tmp_path):
    receipt = complete_receipt()
    receipt.update(model='gpt-6.1-sol', service_tier='priority')
    receipt['usage_events'] *= 2
    receipt['usage_events'] = [{**usage, 'input_tokens': 200000, 'cached_input_tokens': 60000}
                               for usage in receipt['usage_events']]
    result = workflow._append_canonical_usage(receipt)
    events = [json.loads(line) for line in Path(result['path']).read_text().splitlines()]
    assert len(events) == 2
    assert len({e['payload']['request_id'] for e in events}) == 2
    assert all(e['payload']['service_tier'] == 'priority' for e in events)
    assert all(e['payload']['usage']['input_tokens'] == 140000 for e in events)
    from coordinator_core.codex_status.model import empty, ingest, summary
    state = empty(receipt['broker_root_session_id'])
    for event in events:
        ingest(state, event, {})
    assert summary(state)['usd'] == pytest.approx(2 * (.28 + .006 + .00012) * 2)
    assert workflow._append_canonical_usage(receipt)['status'] == 'duplicate'


def test_event_provenance_streams_codex_with_legacy_line_separators(tmp_path, monkeypatch):
    path = tmp_path / 'stdout.jsonl'
    start = json.dumps({'type': 'session.configured', 'session': {
        'model': 'gpt-6.1-sol', 'service_tier': 'ultrafast'}})
    turn = json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 42}})
    path.write_bytes(f'{start}\u2028invalid event\r\n{turn}'.encode('utf-8'))
    monkeypatch.setattr(Path, 'read_text', lambda *a, **k: pytest.fail('buffered all worker output'))
    result = workflow._event_provenance(path, 'codex')
    assert result['service_tier'] == 'ultrafast'
    assert result['usage'] == {'input_tokens': 42}


@pytest.mark.parametrize('usage_owner', [None, '00000000-0000-4000-8000-000000000002'])
def test_workflow_production_path_records_start_and_terminal_usage(tmp_path, monkeypatch, usage_owner):
    receipt = complete_receipt()
    events = [
        {'type': 'thread.started', 'thread_id': receipt['native_thread_id'], 'model': 'gpt-6.1-sol'},
        {'type': 'turn.completed', 'usage': receipt['usage_events'][0]}]
    def execute(argv, prompt, *, stdout, **kwargs):
        stdout.write(('\n'.join(map(json.dumps, events)) + '\n').encode())
        Path(argv[argv.index('-o') + 1]).write_text('done')
        return SimpleNamespace(pid=12, returncode=0)
    monkeypatch.setattr(workflow, '_run_admitted', execute)
    monkeypatch.setattr(workflow, 'resolve_codex', lambda **kw: ['/bin/codex-fixture'])
    monkeypatch.setattr(workflow, 'preflight_auth', lambda **kw: None)
    monkeypatch.setattr(workflow, 'shape_codex_child', lambda *a, **kw: None)
    from coordinator_core.warm import sandboxed_spawn
    monkeypatch.setattr(sandboxed_spawn, 'caller_is_sandboxed', lambda: False)
    parent = receipt['broker_root_session_id']
    assert workflow.run_agent('work', {'codexModel': 'gpt-6.1-sol'}, repo_root=tmp_path, artifact_dir=tmp_path / 'art',
        parent_session_id=parent, usage_owner_session_id=usage_owner, fire_id='fire-a', request_id=1) == 'done'
    from coordinator_core.codex_status.__main__ import snapshot
    if usage_owner:
        # Another fire on the same launcher has no association with this native thread.
        workflow._record_execution(parent, 'unrelated-fire', 1, 'started')
        worker = json.loads((tmp_path / 'art' / 'process.json').read_bytes())
        assert worker['broker_root_session_id'] == parent
        assert worker['usage_owner_session_id'] == usage_owner
        assert snapshot({'session_id': parent})['priced_events'] == 0
    value = snapshot({'session_id': usage_owner or parent})
    assert value['coverage']['workflows']
    assert value['execution_inventory']['expected'] == 1
    assert value['priced_events'] == 1


def test_execution_telemetry_lock_failure_preserves_worker_result(monkeypatch):
    from coordinator_core.locked_write import LockTimeout
    def fail(*a, **kw):
        raise LockTimeout('locked')
    monkeypatch.setattr(workflow, 'held_lock', fail)
    receipt = complete_receipt()
    workflow._record_execution(receipt['broker_root_session_id'], 'fire', 1, 'started')


def test_resumed_request_preserves_first_turn_identity(tmp_path):
    receipt = complete_receipt()
    first = workflow._append_canonical_usage(receipt)
    receipt['usage_events'] *= 2
    second = workflow._append_canonical_usage(receipt)
    assert first['status'] == second['status'] == 'appended'
    events = [json.loads(line) for line in Path(second['path']).read_text().splitlines()]
    assert [e['payload']['request_id'] for e in events] == ['fire-a:1', 'fire-a:1:turn:1']


def test_conflicting_legacy_aggregate_does_not_append_duplicate_spend(tmp_path):
    receipt = complete_receipt()
    first = workflow._append_canonical_usage(receipt)
    receipt['usage_events'][0]['input_tokens'] += 10
    second = workflow._append_canonical_usage(receipt)
    assert second['status'] == 'failed' and 'different counters' in second['reason']
    assert len(Path(first['path']).read_text().splitlines()) == 1


def test_ledger_past_four_mi_chars_still_appends_and_detects_replay_conflict(tmp_path):
    receipt = complete_receipt()
    first = workflow._append_canonical_usage(receipt)
    ledger = Path(first['path'])
    filler = {'type': 'coordinator_execution', 'padding': 'x' * 1024}
    with ledger.open('a', encoding='utf-8', newline='\n') as stream:
        for _ in range(4200):
            stream.write(json.dumps(filler) + '\n')
    assert ledger.stat().st_size > 4 * 1024 * 1024
    receipt['broker_request_id'] = 2
    assert workflow._append_canonical_usage(receipt)['needs_index_preparation']
    second = workflow._publish_canonical_usage(receipt)
    assert second['status'] == 'appended', second
    assert workflow._publish_canonical_usage(receipt)['status'] == 'duplicate'
    receipt['usage_events'][0]['input_tokens'] += 10
    conflict = workflow._publish_canonical_usage(receipt)
    assert conflict['status'] == 'failed' and 'different counters' in conflict['reason']


def test_save_process_twice_produces_one_usage_event(tmp_path: Path) -> None:
    receipt = complete_receipt()
    events = [{'type': 'thread.started', 'thread_id': receipt['native_thread_id']},
              {'type': 'turn.completed', 'usage': receipt['usage_events'][0]}]
    (tmp_path / 'stdout.jsonl').write_text('\n'.join(map(json.dumps, events)))
    for _ in range(2):
        workflow._save_process(tmp_path, SimpleNamespace(pid=12, returncode=0), 'codex', {}, 'requested',
            broker_root_session_id=receipt['broker_root_session_id'], broker_request_id=1, broker_fire_id='fire-a')
    saved = json.loads((tmp_path / 'process.json').read_text())
    assert saved['canonical_usage']['status'] == 'duplicate'
    from pathlib import Path
    assert len(Path(saved['canonical_usage']['path']).read_text().splitlines()) == 1


@pytest.mark.parametrize('missing', ['input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_write_input_tokens'])
def test_incomplete_native_counters_are_not_fabricated(tmp_path: Path, missing) -> None:
    receipt = complete_receipt()
    del receipt['usage_events'][0][missing]
    result = workflow._append_canonical_usage(receipt)
    assert result['status'] == 'incomplete'
    assert not (tmp_path / 'settings' / 'state' / 'codex-usage').exists()


def test_canonical_append_failure_is_recorded_without_worker_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*args, **kwargs):
        raise OSError('test lock unavailable')
    monkeypatch.setattr(workflow, 'held_lock', refused)
    result = workflow._append_canonical_usage(complete_receipt())
    assert result['status'] == 'failed' and 'test lock unavailable' in result['reason']


def test_grok_worker_stream_joins_session_usage(tmp_path: Path) -> None:
    """A grok stage stream names sessionId and per-turn usage, not a codex thread."""
    child = "01a218c3-880e-7ca2-bff8-f613ba835762"
    parent = "297d177f-957c-4221-bb61-50d53d2a8fea"
    usage = {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 4,
             "cache_creation_input_tokens": 0, "reasoning_tokens": 1}
    path = tmp_path / "stdout.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in [
        {"type": "usage", "usage": usage},
        {"type": "end", "sessionId": child, "stopReason": "end_turn",
         "modelUsage": {"grok-4.7-build-fast": {
             "inputTokens": 10, "outputTokens": 2, "cacheReadInputTokens": 4,
             "cacheCreationInputTokens": 0, "modelCalls": 1}}},
    ]) + "\n", encoding="utf-8")
    observed = workflow._event_provenance(path, "grok")
    assert observed["native_thread_id"] == child
    assert observed["model"] == "grok-4.7-build-fast"
    assert observed["usage_events"] == [usage]
    receipt = {**observed, "backend": "grok", "broker_root_session_id": parent,
               "broker_fire_id": "fire-grok-attr", "broker_request_id": 1}
    result = workflow._append_canonical_usage(receipt)
    assert result["status"] == "appended"
    payload = json.loads(Path(result["path"]).read_text().splitlines()[-1])["payload"]
    assert payload["provider"] == "grok"
    assert payload["session_id"] == child
    assert payload["parent_session_id"] == parent
    assert payload["model"] == "grok-4.7-build-fast"
    assert payload["usage"] == {"input_tokens": 10, "output_tokens": 2,
                                 "cache_read_input_tokens": 4, "cache_creation_input_tokens": 0}


def test_claude_counters_are_already_uncached_and_keep_cache_writes(tmp_path: Path) -> None:
    receipt = complete_receipt()
    receipt['backend'] = 'claude'
    receipt['usage_events'] = [{'input_tokens': 40, 'output_tokens': 12,
                              'cache_read_input_tokens': 60, 'cache_creation_input_tokens': 8}]
    result = workflow._append_canonical_usage(receipt)
    from pathlib import Path
    payload = json.loads(Path(result['path']).read_text())['payload']
    assert payload['usage'] == receipt['usage_events'][0]
    assert payload['provider'] == 'claude'


def test_invalid_native_cache_total_is_incomplete(tmp_path: Path) -> None:
    receipt = complete_receipt()
    receipt['usage_events'][0]['cached_input_tokens'] = 101
    result = workflow._append_canonical_usage(receipt)
    assert result['status'] == 'incomplete'
    assert 'exceeds input' in result['reason']


def test_observer_partial_repeated_events_preserve_actual_child_uuid(tmp_path: Path) -> None:
    import time
    path = tmp_path / 'events.jsonl'; path.write_bytes(b'')
    sid = '01a1b826-0012-72a0-a4d0-eae0ae828f4c'
    calls = []; aborts = []
    facts = {'pid': 42, 'start_epoch': 3.0, 'parent_session_id': 'parent-only', 'fire_id': 'f', 'request_id': 1}
    observer = workflow._NativeThreadObserver(path, facts, calls.append, lambda: aborts.append(True))
    observer.start()
    event = json.dumps({'type': 'thread.started', 'thread_id': sid}).encode()
    with path.open('ab', buffering=0) as out:
        out.write(event[:20]); time.sleep(.03)
        assert calls == []
        out.write(event[20:] + b'\n' + event + b'\n')
    observer.finish()
    assert calls == [{**facts, 'session_id': sid}]
    assert not aborts


@pytest.mark.parametrize('payload', [b'not json\n', b'{"type":"thread.started","thread_id":"bad"}\n',
    b'{"type":"thread.started","thread_id":"01A1B826-0012-72A0-A4D0-EAE0AE828F4C"}\n',
    b'x'*65537+b'\n', b''], ids=['malformed-json', 'invalid-uuid', 'uppercase-uuid', 'oversized-line', 'missing'])
def test_observer_invalid_or_missing_identity_fails(tmp_path: Path, payload) -> None:
    path=tmp_path/'events.jsonl';path.write_bytes(payload)
    aborted=[];observer=workflow._NativeThreadObserver(path, {}, lambda _: None, lambda: aborted.append(True))
    observer.start()
    with pytest.raises(workflow.AgentFailed, match='identity observation failed'):
        observer.finish()
    assert aborted


def test_observer_conflicting_uuid_fails(tmp_path: Path) -> None:
    path=tmp_path/'events.jsonl'
    path.write_text('\n'.join(json.dumps({'type':'thread.started','thread_id':sid}) for sid in
        ['01a1b826-0012-72a0-a4d0-eae0ae828f4c','01a1b826-0012-72a0-a4d0-eae0ae828f4d'])+'\n')
    calls=[];observer=workflow._NativeThreadObserver(path, {}, calls.append, lambda: None);observer.start()
    with pytest.raises(workflow.AgentFailed, match='conflicting'):
        observer.finish()
    assert len(calls)==1


def test_observer_callback_failure_is_worker_failure(tmp_path: Path) -> None:
    path=tmp_path/'events.jsonl';path.write_text(json.dumps({'type':'thread.started','thread_id':'01a1b826-0012-72a0-a4d0-eae0ae828f4c'})+'\n')
    def refused(_): raise RuntimeError('binding refused')
    observer=workflow._NativeThreadObserver(path, {}, refused, lambda: None);observer.start()
    with pytest.raises(workflow.AgentFailed, match='binding refused'):
        observer.finish()


def test_observer_discovery_cap_does_not_limit_later_total_output(tmp_path: Path) -> None:
    path=tmp_path/'events.jsonl'
    path.write_text(json.dumps({'type':'thread.started','thread_id':'01a1b826-0012-72a0-a4d0-eae0ae828f4c'})+'\n'+
        (json.dumps({'type':'item.completed','content':'x'*10000})+'\n')*110)
    calls=[];observer=workflow._NativeThreadObserver(path, {}, calls.append, lambda: None);observer.start();observer.finish()
    assert len(calls)==1


def test_observer_protected_artifacts_only(tmp_path: Path) -> None:
    (tmp_path/'.git').mkdir()
    workflow._protected_observer_path(tmp_path, tmp_path/'.git/private-fire/step1')
    for unsafe in [tmp_path/'workspace-artifacts', tmp_path/'.git', tmp_path/'other/../.git/private']:
        with pytest.raises(workflow.AgentFailed):workflow._protected_observer_path(tmp_path,unsafe)
    (tmp_path/'.git/private-file').write_text('x')
    with pytest.raises(workflow.AgentFailed):workflow._protected_observer_path(tmp_path,tmp_path/'.git/private-file/step')


def test_observer_rejects_existing_reparse_ancestor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path/'.git').mkdir()
    original=Path.lstat
    def fake(path,*args,**kwargs):
        info=original(path,*args,**kwargs)
        if path==tmp_path/'.git':return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info
    monkeypatch.setattr(Path,'lstat',fake)
    with pytest.raises(workflow.AgentFailed,match='unsafe ancestor'):
        workflow._protected_observer_path(tmp_path,tmp_path/'.git/private/step')


def test_native_child_facts_hashes_exact_expected_executable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Synthetic process metadata tests validation logic, not native execution.
    import psutil
    executable=tmp_path/'codex.exe';executable.write_bytes(b'trusted-native-binary-fixture')
    argv=[str(executable),'exec','--json']
    child=SimpleNamespace(create_time=lambda:123.5,cmdline=lambda:argv,exe=lambda:str(executable),
        name=lambda:'codex.exe',ppid=os.getpid)
    monkeypatch.setattr(psutil,'Process',lambda _:child)
    facts=workflow._native_child_facts(SimpleNamespace(pid=73,poll=lambda:None),tmp_path,'parent','fire',4,argv)
    assert facts['exe']==str(executable.resolve())
    assert facts['exe_sha256']==hashlib.sha256(executable.read_bytes()).hexdigest()
    assert facts['pid']==73 and facts['parent_session_id']=='parent'
    assert facts['role']=='workflow-agent'


def test_native_child_facts_rejects_same_basename_different_binary(tmp_path: Path,monkeypatch: pytest.MonkeyPatch) -> None:
    import psutil
    expected=tmp_path/'trusted/codex.exe';expected.parent.mkdir();expected.write_bytes(b'trusted')
    actual=tmp_path/'untrusted/codex.exe';actual.parent.mkdir();actual.write_bytes(b'untrusted')
    child=SimpleNamespace(create_time=lambda:123.5,cmdline=lambda:[str(actual),'exec'],exe=lambda:str(actual),
        name=lambda:'codex.exe',ppid=os.getpid)
    monkeypatch.setattr(psutil,'Process',lambda _:child)
    with pytest.raises(workflow.AgentFailed,match='differs from trusted'):
        workflow._native_child_facts(SimpleNamespace(pid=73,poll=lambda:None),tmp_path,'parent','fire',4,[str(expected),'exec'])


_SCHEMA = {'type': 'object', 'properties': {'a': {'type': 'integer'}}, 'required': ['a']}


def _stub_family(monkeypatch, tmp_path, *, stdout_text, returncode: int = 0):
    calls = []

    def fake_run(argv, prompt, *, stdout, stderr, **kwargs) -> SimpleNamespace:
        calls.append((list(argv), prompt))
        stdout.write(stdout_text.encode())
        return SimpleNamespace(pid=7, returncode=returncode)

    monkeypatch.setattr(workflow, '_run_admitted', fake_run)
    monkeypatch.setattr(workflow, 'resolve_grok', lambda: ['/bin/grok-x'])
    monkeypatch.setattr(workflow, 'resolve_agy', lambda: ['/bin/agy-x'])
    return calls


def _run(tmp_path, backend, schema=_SCHEMA, **options):
    return workflow.run_agent('do it', {**({'schema': schema} if schema else {}), **options}, repo_root=tmp_path,
                              artifact_dir=tmp_path / 'art', backend=backend, parent_session_id='sid')


def test_grok_stage_spawns_resolved_binary_and_parses_envelope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps({'text': '{"a": 1}', 'stopReason': 'end_turn'}, indent=2))
    assert _run(tmp_path, 'grok') == {'a': 1}
    argv, stdin = calls[0]
    assert argv[0] == '/bin/grok-x' and stdin == ''
    assert argv[argv.index('--permission-mode') + 1] == 'bypassPermissions'
    assert not {'--dangerously-skip-permissions', '--yolo'} & set(argv)
    assert '"a"' in (tmp_path / 'art' / 'prompt.txt').read_text() and 'JSON Schema' in (tmp_path / 'art' / 'prompt.txt').read_text()


@pytest.mark.parametrize('text', [
    'Looking at it {not json} now.\n\n{"a": 3}',
    'Narration.\n```json\n{"a": 3}\n```',
])
def test_grok_narration_then_trailing_json_object_is_the_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text) -> None:
    _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps({'text': text}))
    assert _run(tmp_path, 'grok') == {'a': 3}


def test_grok_narration_without_schema_object_fails_and_trailing_prose_after_valid_object_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for text in ('only narration', '{"a": "x"}\nand then more prose'):
        _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps({'text': text}))
        with pytest.raises(workflow.AgentFailed, match='no schema-valid result'):
            _run(tmp_path, 'grok')
    _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps({'text': '{"a": 3}\nand then more prose'}))
    assert _run(tmp_path, 'grok') == {'a': 3}


def test_agy_stage_spawns_resolved_binary_and_parses_result_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stream = '\n'.join(json.dumps(e) for e in [
        {'event': 'step_update', 'step_update': {}},
        {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '```json\n{"a": 2}\n```'}}])
    calls = _stub_family(monkeypatch, tmp_path, stdout_text=stream)
    assert _run(tmp_path, 'agy') == {'a': 2}
    argv, stdin = calls[0]
    assert argv[0] == '/bin/agy-x'
    assert '--dangerously-skip-permissions' in argv and not {'--mode', '--settings', '--sandbox'} & set(argv)
    assert json.loads(stdin)['event'] == 'user' and 'do it' in json.loads(stdin)['message']['content']


def test_family_text_result_without_schema_and_empty_agy_response_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps({'text': 'plain'}))
    assert _run(tmp_path, 'grok', schema=None) == 'plain'
    _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': ''}}))
    with pytest.raises(workflow.AgentFailed, match='no schema-valid result'):
        _run(tmp_path, 'agy', schema=None)


@pytest.mark.parametrize('backend', ['grok', 'agy'])
def test_family_schema_violation_and_nonzero_exit_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend) -> None:
    body = json.dumps({'text': '{"a": "x"}'}) if backend == 'grok' else json.dumps(
        {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{"a": "x"}'}})
    _stub_family(monkeypatch, tmp_path, stdout_text=body)
    with pytest.raises(workflow.AgentFailed, match='no schema-valid result'):
        _run(tmp_path, backend)
    _stub_family(monkeypatch, tmp_path, stdout_text=body, returncode=3)
    with pytest.raises(workflow.AgentFailed, match='exited 3') as failure:
        _run(tmp_path, backend)
    for name in ("stdout.jsonl", "stderr.txt"):
        artifact = tmp_path / "art" / name
        assert artifact.is_file() and str(artifact) in str(failure.value)


@pytest.mark.parametrize('backend', ['grok', 'agy'])
def test_family_missing_binary_raises_agent_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend) -> None:
    from coordinator_core.codex_runner.agy import AgyUnavailable
    from coordinator_core.codex_runner.grok import GrokUnavailable
    _stub_family(monkeypatch, tmp_path, stdout_text='')
    def gone(): raise (GrokUnavailable if backend == 'grok' else AgyUnavailable)('not on PATH')
    monkeypatch.setattr(workflow, 'resolve_' + backend, gone)
    with pytest.raises(workflow.AgentFailed, match='executable unavailable'):
        _run(tmp_path, backend)


def test_unknown_backend_still_refused(tmp_path: Path) -> None:
    with pytest.raises(workflow.AgentFailed, match='unknown agent backend: gemini'):
        _run(tmp_path, 'gemini')


def test_family_receipt_is_written_without_crashing_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps({'text': '{"a": 1}'}))
    _run(tmp_path, 'grok')
    receipt = json.loads((tmp_path / 'art' / 'process.json').read_text())
    assert receipt['backend'] == 'grok' and receipt['canonical_usage']['status'] == 'incomplete'


def test_builtin_workspace_policy_has_no_custom_permission_selector() -> None:
    import inspect
    source=inspect.getsource(workflow.run_agent)
    assert 'codex_family_stage_argv(' in source and 'workspace-write' not in source
    assert 'default_permissions' not in source
    assert '_workspace_permissions' not in source


def _stub_codex(monkeypatch, tmp_path, *, response='{"a": 1}', responses=None):
    calls = _stub_family(monkeypatch, tmp_path, stdout_text='')
    inner = workflow._run_admitted
    replies = iter(responses) if responses is not None else None

    def fake(argv, prompt, **kw):
        Path(argv[argv.index('-o') + 1]).write_text(
            next(replies) if replies is not None else response, encoding='utf-8',
        )
        return inner(argv, prompt, **kw)

    monkeypatch.setattr(workflow, '_run_admitted', fake)
    return calls


def test_host_selected_worker_policy(tmp_path, monkeypatch):
    repo = tmp_path / "product"
    repo.mkdir()
    policy = tmp_path / "policy.json"
    rules = {":root": "read", str(tmp_path): "deny", ":workspace_roots": "write", str(repo / ".git"): "write"}
    policy.write_text(json.dumps(rules))
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(policy))
    monkeypatch.setenv("COORDINATOR_LOOPBACK_FIXTURE_URL", "http://127.0.0.1:8102/v1")
    calls = _stub_codex(monkeypatch, repo)
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["codex"])
    _run(repo, "codex")
    argv = calls[0][0]
    assert 'default_permissions="coordinator_worker"' in argv
    assert 'approval_policy="never"' in argv
    assert "--dangerously-bypass-approvals-and-sandbox" not in argv
    assert "--ignore-user-config" in argv
    assert 'model_provider="local_fixture"' in argv
    assert 'model_providers.local_fixture.base_url="http://127.0.0.1:8102/v1"' in argv
    disabled = {arg for flag, arg in zip(argv, argv[1:]) if flag == "--disable"}
    assert {"multi_agent", "multi_agent_v2"} <= disabled
    assert 'web_search="disabled"' in argv
    assert json.dumps(str(repo / ".git"))[1:-1] in next(arg for arg in argv if arg.startswith("permissions.coordinator_worker."))


@pytest.mark.parametrize("access", ["read", "write", "deny", None])
def test_restricted_shell_git_config_keeps_host_read_allocation(tmp_path, monkeypatch, access):
    repo = tmp_path / "product"
    repo.mkdir()
    config = tmp_path / "worker.gitconfig"
    config.write_text("[user]\n    name = Fixture\n")
    rules = {":root": "deny", ":workspace_roots": "write"}
    if access is not None:
        rules[str(config)] = access
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps(rules))
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_GIT_CONFIG", str(config))
    if access != "read":
        with pytest.raises(workflow.AgentFailed, match="Git config"):
            workflow._restricted_worker_argv(["codex"], policy, repo, repo / "last.txt")
        return
    argv = workflow._restricted_worker_argv(["codex"], policy, repo, repo / "last.txt")
    assert "shell_environment_policy.set.GIT_CONFIG_GLOBAL=" + json.dumps(str(config)) in argv
    assert "--ignore-user-config" in argv


def test_policy_selects_its_allocated_git_config_without_environment_override(tmp_path, monkeypatch):
    repo = tmp_path / "product"
    repo.mkdir()
    policy = tmp_path / "executor.json"
    config = policy.with_suffix(".gitconfig")
    config.write_text("[user]\n    name = Local worker\n")
    rules = {":root": "deny", ":workspace_roots": "write"}
    monkeypatch.delenv("COORDINATOR_CODEX_WORKER_GIT_CONFIG", raising=False)
    policy.write_text(json.dumps(rules))
    argv = workflow._restricted_worker_argv(["codex"], policy, repo, repo / "last.txt")
    assert not any("GIT_CONFIG_GLOBAL" in value for value in argv)
    rules[str(config)] = "read"
    policy.write_text(json.dumps(rules))
    argv = workflow._restricted_worker_argv(["codex"], policy, repo, repo / "last.txt")
    assert "shell_environment_policy.set.GIT_CONFIG_GLOBAL=" + json.dumps(str(config)) in argv


@pytest.mark.parametrize("endpoint", ["https://example.org/v1", "http://127.0.0.1:99999/v1", ""])
def test_local_fixture_refuses_invalid_endpoint(endpoint):
    with pytest.raises(workflow.AgentFailed, match="loopback endpoint"):
        workflow._loopback_provider_argv(endpoint)


@pytest.mark.parametrize("value", [None, "", "{", "[]", '{":root":"write"}', '{":root":"read","typo":"deny"}'])
def test_unusable_selected_policy_refuses_before_spawn(tmp_path, monkeypatch, value):
    repo = tmp_path / "product"
    repo.mkdir()
    policy = tmp_path / "policy.json"
    if value is not None:
        policy.write_text(value)
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(policy))
    calls = _stub_codex(monkeypatch, repo)
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["codex"])
    with pytest.raises(workflow.AgentFailed, match="worker policy"):
        _run(repo, "codex")
    assert not calls


@pytest.mark.parametrize("annotated", [False, True])
def test_codex_gate_validates_json_rpc_result(tmp_path, monkeypatch, annotated):
    # Captured from the 7f8eb5 gate; fixture paths stand in for the original sizing and baton.
    result = {
        "arm": "m_plus", "halt": None, "baton": "state/handoffs/gate.md",
        "design_route": None, "acceptance": [], "sizing_path": "state/sizings/gate.yaml",
        "tshirt": "L", "route": "plan",
    }
    envelope = {"jsonrpc": "2.0", "id": 1, "result": result}
    if annotated:
        envelope["note"] = "Gate reply was relayed."
    calls = _stub_codex(monkeypatch, tmp_path, response=json.dumps(envelope))
    monkeypatch.setattr(workflow, 'preflight_auth', lambda **kw: None)
    monkeypatch.setattr(workflow, 'resolve_codex', lambda **kw: ['/bin/codex-x'])
    schema = {
        "type": "object",
        "properties": {"arm": {"const": "m_plus"}, "halt": {"type": "null"}},
        "required": ["arm", "halt"],
    }
    assert workflow.run_agent(
        'Gate fixture', {'label': 'gate', 'phase': 'gate', 'schema': schema},
        repo_root=tmp_path, artifact_dir=tmp_path / 'art', parent_session_id='sid',
    ) == result
    assert len(calls) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows worker prompt")
def test_windows_codex_gate_uses_native_command_with_original_payload(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.ask_compose import _INVOKE

    calls = _stub_codex(monkeypatch, tmp_path, response='{"arm":"s","halt":null}')
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    args = """dispatch.ask_gate '{"run_id":"ask-revised"}' --repo C:/dev/agent-klabauter"""
    assert workflow.run_agent(
        f"Run `{_INVOKE} {args}`",
        {"label": "gate", "phase": "gate", "schema": {"type": "object"}},
        repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid",
    ) == {"arm": "s", "halt": None}
    assert f"Run `coordinator-invoke {args}`" in calls[0][1]
    assert _INVOKE not in calls[0][1]


@pytest.mark.parametrize(("initial", "repair", "arm", "error"), [
    pytest.param('{"arm":"m_plus" "halt":null}', '{"arm":"m_plus","halt":null}',
                 "m_plus", "Expecting ',' delimiter", id="1cade98f-missing-comma"),
    pytest.param('{"arm":"m_plus","halt":null},"acceptance":["keep this"]}',
                 '{"arm":"m_plus","halt":null}', None, "Extra data", id="56fbcaba-no-prefix"),
    pytest.param('{"arm":"s","halt":null}}', '{"arm":"s","halt":null}',
                 "s", "Extra data", id="a6e58670-extra-delimiter"),
    pytest.param(
        '{"jsonrpc":"2.0","id":1,"result":{"arm":"s" "halt":null,"acceptance":["keep"]}}',
        '{"arm":"s","halt":null,"acceptance":["keep"]}',
        "s", "Expecting ',' delimiter", id="d10d487a-malformed-wrapped-result",
    ),
    pytest.param(
        '{"jsonrpc":"2.0","id":1,"result":{"arm":"s" "halt":null},"acceptance":["keep"]}',
        '{"arm":"s","halt":null}',
        None, "Expecting ',' delimiter", id="d10d487a-do-not-drop-trailing-data",
    ),
    pytest.param('{"arm":"s" "halt":null}', '{"arm":"s" "halt":null}',
                 None, "Expecting ',' delimiter", id="retry-exhausted"),
])
def test_codex_gate_reasks_once_then_returns_a_typed_halt(tmp_path, monkeypatch, initial, repair, arm, error):
    repo = tmp_path / "product"
    repo.mkdir()
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({":root": "read", ":workspace_roots": "write"}))
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(policy))
    calls = _stub_codex(monkeypatch, repo, responses=[initial, repair])
    monkeypatch.setattr(workflow, 'preflight_auth', lambda **kw: None)
    monkeypatch.setattr(workflow, 'resolve_codex', lambda **kw: ['/bin/codex-x'])
    schema = {
        "type": "object",
        "properties": {"arm": {"type": ["string", "null"]}, "halt": {"type": ["object", "null"]}},
        "required": ["arm", "halt"],
    }
    folder = tmp_path / 'art'
    value = workflow.run_agent(
        'Run the gate once', {'label': 'gate', 'phase': 'gate', 'schema': schema},
        repo_root=repo, artifact_dir=folder, parent_session_id='sid',
    )
    assert len(calls) == 2
    assert 'default_permissions="coordinator_worker"' in calls[0][0]
    retry_argv, retry_prompt = calls[1]
    assert retry_argv[retry_argv.index("--sandbox") + 1] == "read-only"
    assert {"shell_tool", "unified_exec", "plugins", "apps", "mcp_servers={}"} <= set(retry_argv)
    assert error in retry_prompt and 'Do not run any tools' in retry_prompt
    retry_data = json.loads(next(line for line in retry_prompt.splitlines() if line.startswith('{"diagnostic":')))
    assert retry_data["allowed_arm_values"] == ["xs", "s", "m_plus", "roadmap", None]
    assert error in retry_data["diagnostic"]
    assert 'Run the gate once' not in retry_prompt
    assert '--dangerously-bypass-approvals-and-sandbox' not in retry_argv
    assert (folder / "last.txt").read_text(encoding="utf-8") == initial
    assert (folder / "gate-reask" / "last.txt").read_text(encoding="utf-8") == repair
    assert json.loads((folder / "result.json").read_text(encoding="utf-8")) == value
    assert value["arm"] == arm
    if arm is None:
        assert value["halt"]["kind"] == "gate-reply-invalid"
    else:
        assert value["halt"] is None


_RELAY_RESULT = {
    "arm": "m_plus", "halt": None, "resume_rows": ["C0", "C4"],
    "resume_phases": {"reuse": [], "rerun": ["gate"], "verdicts": {}},
}


@pytest.mark.parametrize("trailer", [
    # 07a60db0 (ue-addon W4): dispatch.ask_gate's CLI trailer rode beside result.
    {"_execution": {"exit_code": 0, "params_file": "ask-gate.json"}},
    # d5c143c1 (rag c4821f): the relay appended an outer halt duplicating result.halt.
    {"halt": None},
    {"_execution": {"exit_code": 0}, "halt": None, "note": "relayed"},
])
def test_codex_gate_unwraps_relay_trailers_without_a_reask(tmp_path, monkeypatch, trailer):
    envelope = {"jsonrpc": "2.0", "id": 1, "result": _RELAY_RESULT, **trailer}
    calls = _stub_codex(monkeypatch, tmp_path, responses=[json.dumps(envelope)])
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    schema = {"type": "object", "required": ["arm", "halt"]}
    assert workflow.run_agent(
        "Run gate", {"label": "gate", "phase": "gate", "schema": schema},
        repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid",
    ) == _RELAY_RESULT
    assert len(calls) == 1


@pytest.mark.parametrize("envelope", [
    {"jsonrpc": "2.0", "id": 1, "result": {"arm": None, "halt": {"kind": "x"}}, "halt": None},
    {"jsonrpc": "2.0", "id": 1, "result": _RELAY_RESULT, "halt": {"kind": "x"}},
    {"jsonrpc": "2.0", "id": 1, "result": _RELAY_RESULT, "acceptance": ["dropped"]},
])
def test_gate_envelope_keeps_anything_it_cannot_drop_losslessly(envelope):
    assert workflow._gate_envelope_result(envelope) is envelope


def test_codex_gate_closes_only_missing_outer_brace(tmp_path, monkeypatch):
    result = {
        "arm": "s", "halt": None, "acceptance": {"route": "plan"},
        "manifest_handle": {"path": "manifest.json"}, "resume_phases": {"reuse": ["plan"]},
    }
    wrapped = json.dumps({"jsonrpc": "2.0", "id": 1, "result": result})
    calls = _stub_codex(monkeypatch, tmp_path, responses=[wrapped[:-1]])
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    schema = {"type": "object", "required": ["arm", "halt"]}
    assert workflow.run_agent(
        "Run gate", {"label": "gate", "phase": "gate", "schema": schema},
        repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid",
    ) == result
    assert len(calls) == 1


_TRAILING_SCHEMA = {
    "type": "object", "required": ["exit_code", "reply"],
    "properties": {"exit_code": {"type": "integer"}, "reply": {"type": "string"}},
}


def _run_structured(tmp_path, monkeypatch, responses, schema=_TRAILING_SCHEMA):
    calls = _stub_codex(monkeypatch, tmp_path, responses=responses)
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    run = lambda: workflow.run_agent(  # noqa: E731
        "Run operation once", {"label": "research-close", "phase": "Coverage", "schema": schema},
        repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid",
    )
    return calls, run


def test_codex_structured_reply_takes_first_object_and_warns_on_trailing_text(tmp_path, monkeypatch):
    inner = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"exit_code": 1, "committed": True}}, indent=2)
    stdout = inner + "\n[invoke] research.close FAILED in-band: result exit_code=1\n"
    reply = json.dumps({"exit_code": 0, "reply": stdout}) + '"}'
    calls, run = _run_structured(tmp_path, monkeypatch, [reply])
    assert run() == {"exit_code": 0, "reply": stdout}
    assert len(calls) == 1
    warning = json.loads((tmp_path / "art" / "reply-warnings.json").read_text(encoding="utf-8"))
    assert warning["warning"] == "trailing_text_after_json"
    assert warning["trailing"] == '"}'


def test_codex_structured_reply_trailing_prose_is_a_warning(tmp_path, monkeypatch):
    reply = '{"exit_code": 0, "reply": "ok"}\n\nDone. Let me know {if} you need more.'
    calls, run = _run_structured(tmp_path, monkeypatch, [reply])
    assert run() == {"exit_code": 0, "reply": "ok"}
    assert len(calls) == 1
    warning = json.loads((tmp_path / "art" / "reply-warnings.json").read_text(encoding="utf-8"))
    assert warning["trailing"].startswith("Done.")


def test_codex_structured_reply_clean_reply_records_no_warning(tmp_path, monkeypatch):
    calls, run = _run_structured(tmp_path, monkeypatch, ['{"exit_code": 0, "reply": "ok"}\n'])
    assert run() == {"exit_code": 0, "reply": "ok"}
    assert not (tmp_path / "art" / "reply-warnings.json").exists()


def test_codex_structured_reply_clean_reply_removes_stale_warning(tmp_path, monkeypatch):
    stale = tmp_path / "art" / "reply-warnings.json"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("{}", encoding="utf-8")
    calls, run = _run_structured(tmp_path, monkeypatch, ['{"exit_code": 0, "reply": "ok"}\n'])
    assert run() == {"exit_code": 0, "reply": "ok"}
    assert not stale.exists()


def test_codex_structured_reply_second_object_is_refused_naming_both(tmp_path, monkeypatch):
    reply = '{"exit_code": 0, "reply": "first"} then {"exit_code": 2, "reply": "second"}'
    calls, run = _run_structured(tmp_path, monkeypatch, [reply, reply])
    with pytest.raises(workflow.StructuredReplyAmbiguous) as info:
        run()
    assert isinstance(info.value, workflow.StructuredReplyInvalid)
    assert '"first"' in str(info.value) and '"second"' in str(info.value)
    assert len(calls) == 1


def test_codex_structured_reply_schema_still_validates_first_value(tmp_path, monkeypatch):
    reply = '{"exit_code": "zero", "reply": "ok"} trailing'
    _calls, run = _run_structured(tmp_path, monkeypatch, [reply] * 3)
    with pytest.raises(workflow.StructuredReplyInvalid) as info:
        run()
    assert "exit_code" in str(info.value)


def test_codex_structured_reply_trailing_non_object_is_a_warning_not_ambiguity(tmp_path, monkeypatch):
    reply = '{"exit_code": 0, "reply": "ok"} [1, 2] 7'
    calls, run = _run_structured(tmp_path, monkeypatch, [reply])
    assert run() == {"exit_code": 0, "reply": "ok"}
    assert len(calls) == 1
    warning = json.loads((tmp_path / "art" / "reply-warnings.json").read_text(encoding="utf-8"))
    assert warning["trailing"] == "[1, 2] 7"


@pytest.mark.parametrize(("label", "phase", "broken", "diagnostic"), [
    ("halt-commit", "commit", lambda reply: reply[:-2], "Expecting ',' delimiter"),
])
def test_codex_structured_stage_repairs_reply_without_repeating_operation(
    tmp_path, monkeypatch, label, phase, broken, diagnostic,
):
    repaired = '{"committed":true,"run_artifacts":{"withheld":{"halted.json":"halt-record-only"}}}'
    calls = _stub_codex(monkeypatch, tmp_path, responses=[broken(repaired), repaired])
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    schema = {
        "type": "object", "required": ["committed", "run_artifacts"],
        "properties": {"committed": {"type": "boolean"}, "run_artifacts": {"type": "object"}},
    }
    assert workflow.run_agent(
        "Run operation once", {"label": label, "phase": phase, "schema": schema},
        repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid",
    ) == json.loads(repaired)
    assert len(calls) == 2
    argv, prompt = calls[1]
    assert diagnostic in prompt
    assert "Run operation once" not in prompt
    assert argv[argv.index("--sandbox") + 1] == "read-only"


def test_schema_invalid_reply_names_field_path_cap_and_length(tmp_path, monkeypatch):
    reply = json.dumps({"review": {"rows": [{"brief_item": "x" * 400}, {"brief_item": "x" * 301}]}})
    _stub_codex(monkeypatch, tmp_path, responses=[reply] * 4)
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    schema = {"type": "object", "properties": {"review": {"type": "object", "properties": {"rows": {
        "type": "array", "items": {"type": "object", "properties": {
            "brief_item": {"type": "string", "minLength": 400}}}}}}}}
    with pytest.raises(workflow.StructuredReplyInvalid) as info:
        workflow.run_agent(
            "Review", {"label": "review", "phase": "review", "schema": schema},
            repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid",
        )
    message = str(info.value)
    assert "review.rows[1].brief_item" in message
    assert "minLength 400" in message
    assert "actual length 301" in message


def test_schema_diagnostic_survives_long_offending_value():
    schema = {"type": "object", "properties": {"a": {"type": "string", "maxLength": 5}}}
    with pytest.raises(workflow.jsonschema.ValidationError) as info:
        workflow.jsonschema.validate({"a": "y" * 5000}, schema)
    diagnostic = workflow._reply_diagnostic(info.value)
    assert len(diagnostic) <= 400
    assert diagnostic.startswith("field a violates maxLength 5 (actual length 5000)")


def _unelevated_home(tmp_path, monkeypatch):
    home = tmp_path / 'codex-home'
    (home / 'config.toml').write_text('[windows]\nsandbox = "unelevated"\n', encoding='utf-8')
    return home


def test_codex_stage_runs_when_unelevated_root_unproven_without_probing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.codex_runner import sandbox_preflight as sp
    _unelevated_home(tmp_path, monkeypatch)
    monkeypatch.setattr(sp, '_is_windows', lambda: True)
    monkeypatch.setattr(workflow, 'preflight_auth', lambda **kw: None)
    monkeypatch.setattr(workflow, 'resolve_codex', lambda **kw: ['/bin/codex-x'])
    from coordinator_core.codex_runner import codex_spawn_env
    monkeypatch.setattr(codex_spawn_env, 'check_pwsh_launchable', lambda env: None)
    monkeypatch.setattr(sp, 'check_workspace_write', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('probed')))
    calls = _stub_codex(monkeypatch, tmp_path)
    assert _run(tmp_path, 'codex') == {'a': 1}
    assert calls and not (tmp_path / sp.WARMUP_RELPATH).exists()


def test_codex_stage_argv_unchanged_without_unelevated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_codex(monkeypatch, tmp_path)
    from coordinator_core.codex_runner import sandbox_preflight as sp
    monkeypatch.setattr(sp, '_is_windows', lambda: True)
    monkeypatch.setattr(workflow, 'preflight_auth', lambda **kw: None)
    monkeypatch.setattr(workflow, 'resolve_codex', lambda **kw: ['/bin/codex-x'])
    from coordinator_core.codex_runner import codex_spawn_env
    monkeypatch.setattr(codex_spawn_env, 'check_pwsh_launchable', lambda env: None)
    assert _run(tmp_path, 'codex') == {'a': 1}
    argv = calls[0][0]
    assert argv[:7] == ['/bin/codex-x', 'exec', '--json', '--dangerously-bypass-approvals-and-sandbox', '--ephemeral', '-o', str(tmp_path / 'art' / 'last.txt')]
    assert '--sandbox' not in argv
    assert argv[6] == str(tmp_path / 'art' / 'last.txt') and argv[-1] == '-'
    from coordinator_core.agent_pipe.start_context import reduction
    keep = list(reduction('codex', 'code'))
    assert argv[7:7 + len(keep)] == keep
    assert argv[7 + len(keep)] == '--model' and argv[-2] == argv[7 + len(keep) + 1]
    assert not (tmp_path / 'codex-home' / 'config.toml').exists()


def _family_model(tmp_path, monkeypatch, backend, events, **options):
    _stub_family(monkeypatch, tmp_path, stdout_text='\n'.join(json.dumps(e) for e in events))
    _run(tmp_path, backend, **options)
    return json.loads((tmp_path / 'art' / 'process.json').read_text())['model']


# Recorded agy 2026-11 stream-json (init/step_update/result) carries no model field; the
# model-bearing shapes below are synthesised for the CLI reporting one.
_AGY_RESULT = {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{"a": 2}'}}


def _table_model(family: str) -> str:
    """The model the live tier table resolves for `family` at its fallback tier."""
    from coordinator_core.agent_pipe.model_tiers import FALLBACK_TIER, resolve
    return resolve(family, FALLBACK_TIER)[1]


@pytest.mark.parametrize('shape', ['nested', 'top-level'])
def test_agy_process_json_records_model_the_cli_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape) -> None:
    served = _table_model('agy')
    init = ({'event': 'init', 'conversation_id': 'c', 'init': {'cwd': '/x', 'model': served}} if shape == 'nested'
            else {'event': 'init', 'conversation_id': 'c', 'model': served})
    assert _family_model(tmp_path, monkeypatch, 'agy', [init, _AGY_RESULT], agyModel=served) == served


def test_agy_result_event_model_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    served = _table_model('agy')
    done = {'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{"a": 2}', 'model': served}}
    assert _family_model(tmp_path, monkeypatch, 'agy', [{'event': 'init', 'init': {}}, done], agyModel=served) == served


def test_grok_process_json_records_model_the_cli_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    served = _table_model('grok')
    assert _family_model(tmp_path, monkeypatch, 'grok', [{'text': '{"a": 1}', 'model': served}], grokModel=served) == served


@pytest.mark.parametrize('backend,events', [
    ('agy', [{'event': 'init', 'init': {'cwd': '/x'}}, _AGY_RESULT]),
    ('grok', [{'text': '{"a": 1}'}])])
def test_family_without_model_evidence_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend, events) -> None:
    assert _family_model(tmp_path, monkeypatch, backend, events) == 'unknown'


def test_family_blank_or_nonstring_model_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    events = [{'event': 'init', 'init': {'model': '  '}}, {'event': 'init', 'model': 7}, _AGY_RESULT]
    assert _family_model(tmp_path, monkeypatch, 'agy', events) == 'unknown'


# Shapes recorded from real CLI runs 2026-11-10: grok --output-format json (indented envelope whose
# only model evidence is the modelUsage key) and agy stream-json (no model; the agy --log-file does).
_GROK_REAL = {'text': '{"a": 1}', 'stopReason': 'end_turn', 'sessionId': 's', 'usage': {'input_tokens': 5},
              'modelUsage': {_table_model('grok'): {'inputTokens': 5, 'modelCalls': 1}}}
_AGY_REAL = [
    {'event': 'init', 'conversation_id': 'c', 'init': {'cwd': '/x', 'tools': ['run_command'], 'permission_mode': 'request-review'}},
    {'event': 'step_update', 'step_update': {'conversation_id': 'c', 'step_index': 2, 'state': 'DONE', 'step_type': 'agent_response'}},
    _AGY_RESULT]
_AGY_LOG = ('I1110 11:51:22.688106 1 printmode.go:208] Print mode: starting (promptLength=0, model="", conversationID="")\n'
            'I1110 11:51:22.691619 1 model_config_manager.go:375] Propagating selected model override to backend: label="Gemini 4 Argon (Low)"\n')


def test_grok_real_envelope_modelusage_key_is_the_recorded_model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    served = _table_model('grok')
    _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps(_GROK_REAL, indent=2))
    _run(tmp_path, 'grok', grokModel=served)
    assert json.loads((tmp_path / 'art' / 'process.json').read_text())['model'] == served


def test_grok_multi_model_usage_records_the_most_called(tmp_path: Path) -> None:
    env = {'modelUsage': {'a': {'modelCalls': 1}, 'b': {'modelCalls': 4}}}
    (tmp_path / 's.jsonl').write_text(json.dumps(env), encoding='utf-8')
    assert workflow._event_provenance(tmp_path / 's.jsonl', 'grok')['model'] == 'b'


def test_agy_real_stream_model_comes_from_its_log_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _stub_family(monkeypatch, tmp_path, stdout_text='\n'.join(json.dumps(e) for e in _AGY_REAL))
    inner = workflow._run_admitted

    def with_log(argv, prompt, **kw):
        Path(argv[argv.index('--log-file') + 1]).write_text(_AGY_LOG, encoding='utf-8')
        return inner(argv, prompt, **kw)

    monkeypatch.setattr(workflow, '_run_admitted', with_log)
    _run(tmp_path, 'agy', agyModel='Gemini 4 Argon (Low)')
    assert calls[0][0][calls[0][0].index('--log-file') + 1] == str(tmp_path / 'art' / 'agy.log')
    assert json.loads((tmp_path / 'art' / 'process.json').read_text())['model'] == 'Gemini 4 Argon (Low)'


def test_agy_without_log_model_line_stays_unknown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _family_model(tmp_path, monkeypatch, 'agy', _AGY_REAL) == 'unknown'
    (tmp_path / 'art' / 'agy.log').write_text('model=""\n', encoding='utf-8')
    assert workflow._event_provenance(tmp_path / 'art' / 'stdout.jsonl', 'agy')['model'] == 'unknown'


@pytest.mark.parametrize("agent_type,profile", [
    ('coordinator:op-relay', 'relay'), ('coordinator:code-reviewer', 'read'), ('coordinator:executor', 'code'), (None, 'code'),
])
def test_family_argv_grok_and_agy_end_with_the_profile_reduction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_type, profile,
) -> None:
    from coordinator_core.agent_pipe.start_context import reduction
    monkeypatch.setattr(workflow, 'resolve_grok', lambda: ['/bin/grok-x'])
    argv = workflow._family_argv('grok', tmp_path, agent_type)
    keep = list(reduction('grok', profile))
    assert keep and argv[-len(keep):] == keep
    monkeypatch.setattr(workflow, 'resolve_agy', lambda: ['/bin/agy-x'])
    from coordinator_core.agent_pipe import start_context
    monkeypatch.setitem(start_context._ARGV, ('agy', profile), ('--probe-flag',))
    assert workflow._family_argv('agy', tmp_path, agent_type)[-1] == '--probe-flag'


def test_family_argv_agy_delegates_to_family_stage_argv_unrestricted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow, 'resolve_agy', lambda: ['/bin/agy-x'])
    argv = workflow._family_argv('agy', tmp_path)
    assert argv == workflow.family_stage_argv(['/bin/agy-x'], log_file=str(tmp_path / 'agy.log'))
    assert '--dangerously-skip-permissions' in argv
    assert not {'--mode', 'accept-edits', '--settings', '--sandbox'} & set(argv)
    assert argv[argv.index('--input-format') + 1] == 'stream-json'
    assert argv[argv.index('--output-format') + 1] == 'stream-json'



_GARBLED_64 = "faa75d3940ba64e75639610ea5a9ed25ebe264a67bcbe86c8606e9c2211962c"[:63] + "0"


@pytest.mark.parametrize("outer_sha,inner_sha", [
    ("good", "0" * 51),
    ("0" * 64, "good"),
    ("0" * 64, "0" * 51),
    ("good", _GARBLED_64),
    (_GARBLED_64, _GARBLED_64),
    (_GARBLED_64, "good"),
])
def test_codex_gate_digest_binds_either_handle_to_engine_receipt(
    tmp_path, monkeypatch, outer_sha, inner_sha,
):
    _run_gate_digest(tmp_path, monkeypatch, outer_sha, inner_sha, {}, {})


@pytest.mark.parametrize("field,bad", [("path", "state/other/manifest.json"), ("bytes", 1), ("bytes", "11")])
@pytest.mark.parametrize("which", ["outer", "inner"])
def test_codex_gate_digest_path_or_bytes_mismatch_still_halts(tmp_path, monkeypatch, which, field, bad):
    override = {field: bad}
    short = "0" * 51
    _run_gate_digest(
        tmp_path, monkeypatch, short, short,
        override if which == "outer" else {}, override if which == "inner" else {},
    )


def test_codex_gate_digest_absent_receipt_still_halts(tmp_path, monkeypatch):
    short = "0" * 51
    _run_gate_digest(tmp_path, monkeypatch, short, short, {}, {}, receipt=False)


def _run_gate_digest(tmp_path, monkeypatch, outer_sha, inner_sha, outer_over, inner_over, *, receipt=True):
    from coordinator_core.ops.dispatch_emit import ask_stage_receipt, reply_sidecar

    run_id = "warp-2026-11-20-headless-gate-host-result-de0255-20261120T094343-34b2f2"
    manifest = tmp_path / "state" / "warp" / run_id / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"rows":[]}', encoding="ascii")
    import hashlib

    raw = manifest.read_bytes()
    authoritative = {"path": manifest.relative_to(tmp_path).as_posix(),
                     "sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    if receipt:
        ask_stage_receipt.write_gate(manifest.parent, authoritative)
    def digest(token):
        return authoritative["sha256"] if token == "good" else token
    result = {
        "arm": "s", "halt": None,
        "manifest_handle": {**authoritative, "sha256": digest(outer_sha), **outer_over},
        "stage_reply": {"manifest_handle": {**authoritative, "sha256": digest(inner_sha), **inner_over}},
    }
    calls = _stub_codex(monkeypatch, tmp_path, responses=[json.dumps(result), "null"])
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    schema = {"type": "object", "required": ["arm", "halt"], "properties": {
        "manifest_handle": reply_sidecar.HANDLE_SCHEMA,
        "stage_reply": reply_sidecar.STAGE_REPLY_SCHEMA,
    }}
    outcome = workflow.run_agent(
        "Run gate", {"label": "gate", "phase": "gate", "schema": schema, "gateManifestRunId": run_id},
        repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid",
    )
    if outer_over or inner_over or not receipt:
        assert outcome["halt"]["kind"] == "gate-reply-invalid"
        return
    assert outcome["stage_reply"]["manifest_handle"] == authoritative
    assert outcome["manifest_handle"] == authoritative
    assert len(calls) == 1


_PLAIN_SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}, "tail": {"type": "string"}},
    "required": ["summary", "tail"],
}


def _run_plain(tmp_path, monkeypatch, responses):
    calls = _stub_codex(monkeypatch, tmp_path, responses=responses)
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    folder = tmp_path / "art"
    run = lambda: workflow.run_agent(  # noqa: E731
        "Do the stage", {"label": "halt-commit", "schema": _PLAIN_SCHEMA},
        repo_root=tmp_path, artifact_dir=folder, parent_session_id="sid",
    )
    return calls, folder, run


def _long_reply(body_char):
    # Shaped like the 8.7-8.9k witnesses: a long string field, then a trailing field.
    return '{"summary": "' + body_char + '", "tail": "done"}'


def test_unparseable_reply_persists_raw_then_fails_typed(tmp_path, monkeypatch):
    broken = '{"summary": "' + "x" * 8800 + '" "tail": "done"}'
    calls, folder, run = _run_plain(tmp_path, monkeypatch, [broken, broken])
    with pytest.raises(workflow.StructuredReplyInvalid) as info:
        run()
    assert len(calls) == 2  # one bounded re-ask, no more
    raw = folder / "raw-reply.txt"
    assert raw.read_text(encoding="utf-8") == broken
    message = str(info.value)
    assert message.startswith("structured_reply_invalid:")
    assert f"next_action: inspect the raw reply at {raw}" in message
    assert "could not be repaired" in message


@pytest.mark.parametrize("literal", ["line one\nline two\ttabbed " * 350, 'said "hello" and "bye" ' * 400])
def test_long_reply_with_literal_newlines_or_quotes_is_repaired_without_reask(tmp_path, monkeypatch, literal):
    reply = _long_reply(literal)
    assert 8000 < len(reply) < 12000
    calls, folder, run = _run_plain(tmp_path, monkeypatch, [reply])
    value = run()
    assert len(calls) == 1
    assert value == {"summary": literal, "tail": "done"}
    assert json.loads((folder / "result.json").read_text(encoding="utf-8")) == value


def test_reply_is_read_from_last_message_file_not_a_truncated_stream(tmp_path, monkeypatch):
    full = json.dumps({"summary": "s" * 9000, "tail": "done"})
    calls = _stub_family(monkeypatch, tmp_path, stdout_text=json.dumps(
        {"type": "item.completed", "item": {"type": "agent_message", "text": full[:4000]}}) + "\n")
    inner = workflow._run_admitted

    def fake(argv, prompt, **kw):
        Path(argv[argv.index("-o") + 1]).write_text(full, encoding="utf-8")
        return inner(argv, prompt, **kw)

    monkeypatch.setattr(workflow, "_run_admitted", fake)
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-x"])
    value = workflow.run_agent(
        "Do the stage", {"label": "halt-commit", "schema": _PLAIN_SCHEMA},
        repo_root=tmp_path, artifact_dir=tmp_path / "art", parent_session_id="sid",
    )
    assert value["summary"] == "s" * 9000 and len(calls) == 1


def test_only_commit_worker_receives_provisioned_repository_lock(tmp_path, monkeypatch):
    import subprocess
    from coordinator_core.ops.dispatch_emit.land_byte_gate import admit, sidecar_path

    repo = tmp_path / "repo"
    repo.mkdir()
    git_setup.run(["git", "init", "-q", str(repo)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(tmp_path / "machine"))
    policy = tmp_path / "workers.json"
    policy.write_text(json.dumps({":root": "deny", str(repo): "write"}))
    with admit(repo, wait_secs=0):
        lock = sidecar_path(repo)
    monkeypatch.setenv("COORDINATOR_CODEX_LANDING_LOCK", str(lock))
    args = (["codex"], policy, repo, repo / "last")
    escaped = json.dumps(str(lock))[1:-1]
    assert escaped in " ".join(workflow._restricted_worker_argv(*args, commit_worker=True))
    assert escaped not in " ".join(workflow._restricted_worker_argv(*args))
    monkeypatch.setenv("COORDINATOR_CODEX_LANDING_LOCK", str(policy))
    with pytest.raises(workflow.AgentFailed, match="repository sidecar"):
        workflow._restricted_worker_argv(*args, commit_worker=True)


@pytest.mark.parametrize("role,label,selected", [
    ("coordinator:test-runner", "overlay-verify", True),
    ("coordinator:test-runner", "verify-tests", False),
    ("coordinator:git-commit-agent", "overlay-verify", False),
])
def test_overlay_allocation_only_reaches_issued_verifier(tmp_path, monkeypatch, role, label, selected):
    repo = tmp_path / "repo"
    repo.mkdir()
    directory = tmp_path / "verifier-temp"
    directory.mkdir()
    base = tmp_path / "worker.json"
    base.write_text(json.dumps({":root": "deny", str(repo): "write"}))
    verifier = tmp_path / "verifier.json"
    verifier.write_text(json.dumps({":root": "deny", str(repo): "write", str(directory): "write"}))
    monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", str(base))
    monkeypatch.setenv("COORDINATOR_CODEX_VERIFY_POLICY_FILE", str(verifier))
    monkeypatch.setenv("COORDINATOR_CODEX_VERIFY_TEMP", str(directory))
    definitions = tmp_path / "agents"
    definitions.mkdir()
    (definitions / (role.split(":")[1] + ".md")).write_text("Perform the issued stage.")
    monkeypatch.setattr("coordinator_core.content_root.read_content_root", lambda: str(tmp_path))
    calls = _stub_codex(monkeypatch, repo)
    monkeypatch.setattr(workflow, "preflight_auth", lambda **kw: None)
    monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["codex"])
    workflow.run_agent("verify", {"agentType": role, "label": label, "schema": _SCHEMA},
                       repo_root=repo, artifact_dir=repo / "art", parent_session_id="sid")
    args = calls[0][0]
    assert (f"shell_environment_policy.set.TMPDIR={json.dumps(str(directory))}" in args) == selected
    assert (json.dumps(str(directory))[1:-1] in next(arg for arg in args if ".filesystem=" in arg)) == selected


@pytest.mark.skipif(not hasattr(os, 'pread'), reason='positional read required')
def test_native_identity_uses_child_descriptor_when_workspace_archive_disagrees(tmp_path):
    import tempfile

    archive = tmp_path / 'stdout.jsonl'
    real = '01a1b826-0012-72a0-a4d0-eae0ae828f4c'
    alternate = '01a1b826-0012-72a0-a4d0-eae0ae828f4d'
    def started(sid):
        return (json.dumps({'type': 'thread.started', 'thread_id': sid}) + '\n').encode()
    archive.write_bytes(started(alternate))
    calls = []
    with tempfile.TemporaryFile(dir=tmp_path) as capture:
        capture.write(started(real))
        capture.flush()
        observer = workflow._NativeThreadObserver(archive, {}, calls.append, lambda: None, capture=capture)
        observer.start()
        observer.finish()
        assert capture.tell() == len(started(real))
    assert calls == [{'session_id': real}]


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.skipif(workflow.sys.platform != "darwin", reason="Darwin Seatbelt verifier policy")
@pytest.mark.parametrize(("backend", "role", "restricted", "expected"), [
    ("codex", "test-runner", True, 19),
    ("codex", "test-runner", False, 10),
    ("codex", "executor", True, 10),
    ("agy", "test-runner", True, 10),
])
def test_worker_inherits_verifier_priority(monkeypatch, backend, role, restricted, expected):
    import subprocess
    monkeypatch.setattr(workflow.tenant_priority, "is_prime_tenant", lambda: True)
    monkeypatch.setattr(workflow.tenant_priority, "_lower_child", lambda: os.setpriority(os.PRIO_PROCESS, 0, 10))
    if restricted:
        monkeypatch.setenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", "selected")
    else:
        monkeypatch.delenv("COORDINATOR_CODEX_WORKER_POLICY_FILE", raising=False)
    argv = [workflow.sys.executable, "-c", "import os; print(os.getpriority(os.PRIO_PROCESS, 0))"]
    result = subprocess.check_output(argv, **workflow.tenant_priority.popen_kwargs(argv, then=workflow._verifier_setup(backend, "coordinator:" + role)))
    assert int(result) == expected


_TERMINAL_THREAD = "01a1b826-0012-72a0-a4d0-eae0ae828f4c"


def _thread_stdout(folder: Path, thread: str = _TERMINAL_THREAD) -> None:
    (folder / "stdout.jsonl").write_text(json.dumps({"type": "thread.started", "thread_id": thread}), encoding="utf-8")


def _terminal_row(thread: str = _TERMINAL_THREAD) -> Path:
    return Path(os.environ["COORDINATOR_SETTINGS_HOME"]) / "host-sessions" / "codex-terminal" / f"{thread}.json"


def test_codex_exit_stamps_birth_and_records_terminal_receipt(tmp_path: Path) -> None:
    _thread_stdout(tmp_path)
    proc = SimpleNamespace(pid=4321, returncode=0, birth_epoch=1700000000.5)
    workflow._save_process(tmp_path, proc, "codex", {}, "requested")
    assert json.loads((tmp_path / "process.json").read_text())["start_epoch"] == 1700000000.5
    row = json.loads(_terminal_row().read_text())
    assert (row["pid"], row["start_epoch"], row["exit_code"], row["session_id"]) == (
        4321, 1700000000.5, 0, _TERMINAL_THREAD)


@pytest.mark.parametrize("case", ["no-birth", "no-exit", "no-thread", "other-backend"])
def test_terminal_receipt_not_written_without_full_identity(tmp_path: Path, case: str) -> None:
    _thread_stdout(tmp_path, "not-a-uuid" if case == "no-thread" else _TERMINAL_THREAD)
    proc = SimpleNamespace(pid=4321, returncode=None if case == "no-exit" else 0,
                           birth_epoch=None if case == "no-birth" else 1700000000.5)
    workflow._save_process(tmp_path, proc, "claude" if case == "other-backend" else "codex", {}, "requested")
    assert not _terminal_row().exists()
    assert (tmp_path / "process.json").exists()


def test_terminal_receipt_write_failure_never_fails_the_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import host_session_registry
    _thread_stdout(tmp_path)

    def boom(*args, **kwargs):
        raise OSError("disk")
    monkeypatch.setattr(host_session_registry, "record_terminal_receipt", boom)
    receipt = workflow._save_process(tmp_path, SimpleNamespace(pid=4321, returncode=0, birth_epoch=1700000000.5),
                                     "codex", {}, "requested")
    assert receipt["start_epoch"] == 1700000000.5


def test_child_birth_reads_live_pid_and_is_none_for_a_missing_one() -> None:
    import psutil
    assert workflow._child_birth(os.getpid()) == psutil.Process(os.getpid()).create_time()
    assert workflow._child_birth(2 ** 22 + 12345678) is None


@pytest.mark.parametrize(("resolved", "observed", "expected"), [
    ("gemini-4-neon", "Gemini 4 Neon (Medium)", True),
    ("gemini-4-carbon", "Gemini 4 Carbon (High)", True),
    ("gemini-4-hydrogen", "gemini-4-hydrogen-low", True),
    ("gemini-3.8-flash", "Gemini 3.8 Flash (Medium)", True),
    ("gemini-4-neon", "Gemini 4 Carbon (High)", False),
    ("gemini-3.8-flash", "gemini-3.8-flash-lite", False),
    ("gemini-4-carbon", "Gemini Carbon (Medium)", True),
    ("gemini-4-neon", "Gemini Neon (High)", True),
    ("gemini-4-hydrogen", "Gemini Hydrogen (Low)", True),
    ("gemini-4-carbon", "gemini-4-carbon-xhigh", True),
    ("gemini-helium", "Gemini Helium (High)", True),
    ("gemini-helium", "gemini-helium-high", True),
    ("gemini-4-neon", "Gemini Carbon (High)", False),
    ("gemini-helium", "Gemini Hydrogen (High)", False),
    ("gemini-4-carbon", "gemini-carbon-lite", False),
])
def test_agy_model_matches_display_and_effort_forms(resolved: str, observed: str, expected: bool) -> None:
    assert workflow._model_matches("agy", resolved, observed) is expected


def test_agy_worker_records_uuid_effort_and_transcript_canonical_usage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.usage import price_table

    conv_id = "6b9f7bc4-2fe3-40e9-aad6-1d458084e0d0"
    parent_id = "ed33c71c-1316-4399-adaa-ac5fbfafc038"
    settings = tmp_path / "settings-home"
    app_data = tmp_path / "agy-app-data"
    transcript = app_data / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(
        "\n".join([
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "hi"}),
            json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium",
                        "input_tokens": 26468, "cache_read_tokens": 0, "output_tokens": 402}),
            json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium",
                        "input_tokens": 2620, "cache_read_tokens": 26469, "output_tokens": 547}),
        ]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(app_data))
    events = [
        {"event": "init", "conversation_id": conv_id, "init": {"cwd": "/x"}},
        {"event": "result", "conversation_id": conv_id, "result": {"status": "SUCCESS", "conversation_id": conv_id, "response": '{"a": 2}'}},
    ]
    log_text = 'I1204 16:40:40.000000 1 model_config_manager.go:375] Propagating selected model override to backend: label="Gemini 4 Neon (Medium)"\n'
    _stub_family(monkeypatch, tmp_path, stdout_text="\n".join(json.dumps(e) for e in events))
    inner = workflow._run_admitted

    def with_log(argv, prompt, **kw):
        Path(argv[argv.index("--log-file") + 1]).write_text(log_text, encoding="utf-8")
        return inner(argv, prompt, **kw)

    monkeypatch.setattr(workflow, "_run_admitted", with_log)
    monkeypatch.setattr(workflow, "_resolved_stamp", lambda backend, options: (2, "gemini-4-neon"))
    out = workflow.run_agent(
        "do it", {"schema": _SCHEMA, "label": "scout"},
        repo_root=tmp_path, artifact_dir=tmp_path / "art", backend="agy",
        parent_session_id=parent_id, fire_id="95fc7dfb0ee14861a82d83906353fc6d", request_id="3",
    )
    assert out == {"a": 2}
    proc_json = json.loads((tmp_path / "art" / "process.json").read_text(encoding="utf-8"))
    assert proc_json["native_thread_id"] == conv_id
    assert proc_json["effort"] == "medium"
    assert proc_json["observed_model"] == "Gemini 4 Neon (Medium)"
    assert proc_json["usage"] == {
        "input_tokens": 29088, "output_tokens": 949,
        "cache_read_input_tokens": 26469, "cache_creation_input_tokens": 0,
    }
    assert proc_json["canonical_usage"]["status"] == "appended"
    ledger = (settings / "state" / "codex-usage" / f"{parent_id}.jsonl").read_text(encoding="utf-8").splitlines()
    usage_rows = [json.loads(ln)["payload"] for ln in ledger if json.loads(ln).get("type") == "coordinator_usage"]
    assert len(usage_rows) == 2
    assert all(r["provider"] == "agy" and r["effort"] == "medium" for r in usage_rows)
    costs = [price_table.estimate_usd(r["model"], r["usage"]) for r in usage_rows]
    assert all(c is not None and c > 0 for c in costs)


def _seed_agy_real_home(tmp_path: Path, pretool_script: Path) -> Path:
    home = tmp_path / "real-home"
    gemini = home / ".gemini"
    (gemini / "antigravity-cli" / "brain").mkdir(parents=True)
    (gemini / "GEMINI.md").write_text("# global em doctrine\n", encoding="utf-8")
    cfg = gemini / "config"
    cfg.mkdir(parents=True)
    (cfg / "hooks.json").write_text(
        json.dumps({"PreToolUse": [{"command": [sys.executable, str(pretool_script)]}]}),
        encoding="utf-8",
    )
    (cfg / "config.json").write_text('{"hooks": true}', encoding="utf-8")
    (cfg / "mcp_config.json").write_text('{"mcpServers": {"project-rag": {}}}', encoding="utf-8")
    plugin = cfg / "plugins" / "coordinator"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name": "coordinator"}', encoding="utf-8")
    (plugin / "hooks.json").write_text('{"hooks": {}}', encoding="utf-8")
    for sub in ("hooks", "bin", "scripts"):
        (plugin / sub).mkdir()
        (plugin / sub / f"{sub}.txt").write_text(sub, encoding="utf-8")
    for omitted in ("skills", "agents", "rules"):
        (plugin / omitted).mkdir()
        (plugin / omitted / f"{omitted}.md").write_text(omitted, encoding="utf-8")
    return home


@pytest.mark.parametrize(
    ("agent_type", "has_example_retrieval_repo", "expected_omit_mcp"),
    [
        ("coordinator:op-relay", True, True),
        ("coordinator:executor", False, True),
        ("coordinator:executor", True, False),
    ],
)
def test_agy_worker_home_end_to_end_layout_transcript_hooks_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_type: str,
    has_example_retrieval_repo: bool,
    expected_omit_mcp: bool,
) -> None:
    from coordinator_core.codex_runner import agy_spawn_env

    scratch = tmp_path / "scratch-root"
    monkeypatch.setattr(agy_spawn_env.temp_layout, "scratch_root", lambda _repo=None: scratch)
    monkeypatch.setenv("COORDINATOR_WORKFLOW_ADMISSION_DISABLE", "1")
    monkeypatch.delenv("ANTIGRAVITY_APP_DATA_DIR", raising=False)

    settings = tmp_path / "real-settings-home"
    settings.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))

    pretool_hook = tmp_path / "pretool_hook.py"
    pretool_hook.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "payload = json.loads(sys.stdin.read())\n"
        "sh = Path(os.environ['COORDINATOR_SETTINGS_HOME'])\n"
        "(sh / 'pretool-fired.txt').write_text(payload['tool'], encoding='utf-8')\n"
        "print(json.dumps({'decision': 'allow'}))\n",
        encoding="utf-8",
    )

    real_home = _seed_agy_real_home(tmp_path, pretool_hook)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setenv("USERPROFILE", str(real_home))

    repo = tmp_path / "repo"
    repo.mkdir()
    if has_example_retrieval_repo:
        (repo / ".project-rag").mkdir()

    conv_id = "11111111-2222-4333-8444-555555555555"
    probe_out = tmp_path / "probe.json"
    fake_agy = tmp_path / "fake_agy.py"
    fake_agy.write_text(
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "sys.stdin.read()\n"
        "home = Path(os.environ['HOME'])\n"
        "gemini = home / '.gemini'\n"
        "hooks_cfg = json.loads((gemini / 'config' / 'hooks.json').read_text(encoding='utf-8'))\n"
        "hook_cmd = hooks_cfg['PreToolUse'][0]['command']\n"
        "hook_res = subprocess.run(hook_cmd, input=json.dumps({'tool': 'run_command'}), text=True, capture_output=True, check=True)\n"
        f"conv_id = {conv_id!r}\n"
        "transcript = gemini / 'antigravity-cli' / 'brain' / conv_id / '.system_generated' / 'logs' / 'transcript.jsonl'\n"
        "transcript.parent.mkdir(parents=True, exist_ok=True)\n"
        "transcript.write_text(json.dumps({'step_index': 1, 'type': 'PLANNER_RESPONSE', 'model': 'gemini-helium-low', 'input_tokens': 9971, 'output_tokens': 123, 'cache_read_tokens': 0}) + '\\n', encoding='utf-8')\n"
        "snapshot = {\n"
        "    'home': str(home),\n"
        "    'settings_home': os.environ.get('COORDINATOR_SETTINGS_HOME'),\n"
        "    'has_antigravity_cli': (gemini / 'antigravity-cli').exists(),\n"
        "    'has_hooks_json': (gemini / 'config' / 'hooks.json').exists(),\n"
        "    'has_plugin_files': all((gemini / 'config' / 'plugins' / 'coordinator' / p).exists() for p in ('plugin.json', 'hooks.json', 'hooks', 'bin', 'scripts')),\n"
        "    'has_gemini_md': (gemini / 'GEMINI.md').exists(),\n"
        "    'has_skills': (gemini / 'config' / 'plugins' / 'coordinator' / 'skills').exists(),\n"
        "    'has_agents': (gemini / 'config' / 'plugins' / 'coordinator' / 'agents').exists(),\n"
        "    'has_mcp': (gemini / 'config' / 'mcp_config.json').exists(),\n"
        "    'hook_stdout': json.loads(hook_res.stdout),\n"
        "}\n"
        f"Path({str(probe_out)!r}).write_text(json.dumps(snapshot), encoding='utf-8')\n"
        "print(json.dumps({'event': 'init', 'conversation_id': conv_id, 'init': {'cwd': os.getcwd()}}))\n"
        "print(json.dumps({'event': 'result', 'conversation_id': conv_id, 'result': {'status': 'SUCCESS', 'conversation_id': conv_id, 'response': '{\"a\": 7}'}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(workflow, "resolve_agy", lambda: [sys.executable, str(fake_agy)])
    monkeypatch.setattr(workflow, "_resolved_stamp", lambda backend, options: (2, "gemini-helium"))
    monkeypatch.setattr(workflow, "_persona", lambda _agent_type: "")

    out = workflow.run_agent(
        "do it",
        {"schema": _SCHEMA, "agentType": agent_type, "label": "e2e"},
        repo_root=repo,
        artifact_dir=tmp_path / "art",
        backend="agy",
        parent_session_id="parent-sid",
    )
    assert out == {"a": 7}

    snap = json.loads(probe_out.read_text(encoding="utf-8"))
    observed_home = Path(snap["home"])
    assert observed_home != real_home
    expected_base = tmp_path / "local-app-data" if sys.platform == "win32" else scratch
    assert observed_home.is_relative_to(expected_base)
    assert snap["settings_home"] == str(settings)
    assert snap["has_antigravity_cli"] is True
    assert snap["has_hooks_json"] is True
    assert snap["has_plugin_files"] is True
    assert snap["has_gemini_md"] is False
    assert snap["has_skills"] is False
    assert snap["has_agents"] is False
    assert snap["has_mcp"] is (not expected_omit_mcp)
    assert snap["hook_stdout"] == {"decision": "allow"}
    assert (settings / "pretool-fired.txt").read_text(encoding="utf-8") == "run_command"

    # Scratch HOME removed on exit, real home transcript preserved and read back by run_agent.
    assert not observed_home.exists()
    real_transcript = real_home / ".gemini" / "antigravity-cli" / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    assert real_transcript.is_file()
    proc_json = json.loads((tmp_path / "art" / "process.json").read_text(encoding="utf-8"))
    assert proc_json["agy_worker_home"] == {"status": "shaped", "omitted_mcp": expected_omit_mcp}
    assert proc_json["usage"]["input_tokens"] == 9971
    assert proc_json["usage"]["output_tokens"] == 123


def test_agy_worker_home_cleaned_up_on_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.codex_runner import agy_spawn_env

    scratch = tmp_path / "scratch-root"
    monkeypatch.setattr(agy_spawn_env.temp_layout, "scratch_root", lambda _repo=None: scratch)
    monkeypatch.setenv("COORDINATOR_WORKFLOW_ADMISSION_DISABLE", "1")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "real-settings"))

    pretool_hook = tmp_path / "noop.py"
    pretool_hook.write_text("print('{}')\n", encoding="utf-8")
    real_home = _seed_agy_real_home(tmp_path, pretool_hook)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setenv("USERPROFILE", str(real_home))

    home_record = tmp_path / "recorded-home.txt"
    fake_agy = tmp_path / "fail_agy.py"
    fake_agy.write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(home_record)!r}).write_text(os.environ['HOME'], encoding='utf-8')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(workflow, "resolve_agy", lambda: [sys.executable, str(fake_agy)])

    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(workflow.AgentFailed, match="exited 2"):
        workflow.run_agent(
            "do it",
            {"schema": _SCHEMA},
            repo_root=repo,
            artifact_dir=tmp_path / "art",
            backend="agy",
            parent_session_id="parent-sid",
        )

    observed_home = Path(home_record.read_text(encoding="utf-8"))
    expected_base = tmp_path / "local-app-data" if sys.platform == "win32" else scratch
    assert observed_home.is_relative_to(expected_base)
    assert not observed_home.exists()
    assert (real_home / ".gemini" / "antigravity-cli" / "brain").is_dir()


@pytest.mark.parametrize("fault", ["missing", "link_error", "raw_skip", "raised_error"])
def test_agy_worker_home_skipped_records_reason_and_keeps_real_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from coordinator_core.codex_runner import agy_spawn_env

    monkeypatch.setenv("COORDINATOR_WORKFLOW_ADMISSION_DISABLE", "1")
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setenv("USERPROFILE", str(real_home))

    monkeypatch.setattr(agy_spawn_env.temp_layout, "scratch_root", lambda _repo=None: tmp_path / "scratch")
    if fault != "missing":
        (real_home / ".gemini").mkdir()
        secret = real_home / ".gemini" / "oauth_creds.json"
        secret.write_text("made-up", encoding="utf-8")

        def fail_link(*args, **kwargs):
            exc = OSError(17, "link failed", str(secret))
            exc.winerror = 17
            raise exc

        if fault == "link_error":
            monkeypatch.setattr(agy_spawn_env, "_link_entry", fail_link)
        elif fault == "raised_error":
            monkeypatch.setattr(workflow, "shape_agy_child", fail_link)
        else:
            monkeypatch.setattr(workflow, "shape_agy_child", lambda *a, **kw: agy_spawn_env.AgyHomeContext(
                status="skipped", scratch_home=None, real_home=real_home, reason=str(secret)))

    seen_home = tmp_path / "seen-home.txt"
    fake_agy = tmp_path / "ok_agy.py"
    fake_agy.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "sys.stdin.read()\n"
        f"Path({str(seen_home)!r}).write_text(os.environ['HOME'], encoding='utf-8')\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': '{\"a\": 9}'}}))\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(workflow, "resolve_agy", lambda: [sys.executable, str(fake_agy)])

    repo = tmp_path / "repo"
    repo.mkdir()
    phases = []
    monkeypatch.setattr(workflow, "_record_execution", lambda *args, **kw: phases.append(args))
    with pytest.raises(workflow.AgentFailed, match="agy worker HOME isolation skipped") as failure:
        workflow.run_agent("do it", {}, repo_root=repo, artifact_dir=tmp_path / "art",
                           backend="agy", parent_session_id="parent-sid")
    reason = str(failure.value)
    expected = {"missing": "real ~/.gemini absent", "link_error": "WinError 17"}
    assert expected.get(fault, "home shape unavailable") in reason
    assert str(real_home) not in reason and "oauth_creds.json" not in reason
    assert not seen_home.exists() and phases == []
    assert not (tmp_path / "art" / "process.json").exists()
    assert not (tmp_path / "art" / "result.json").exists()
    assert not workflow.transcript_record.index_path(tmp_path / "art").exists()


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_agy_family_invoke_cli_requires_isolated_home(tmp_path, monkeypatch, capsys):
    import subprocess

    from coordinator_core.ops.dispatch_emit import family_invoke, family_invoke_record

    repo = tmp_path / "foreign-repo"
    repo.mkdir()
    (repo / "p.md").write_text("Reply READY", encoding="utf-8")
    home = tmp_path / "synthetic-home"
    gemini = home / ".gemini"
    (gemini / "antigravity-cli" / "brain").mkdir(parents=True)
    (gemini / "oauth_creds.json").write_text("synthetic-auth", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    seen = tmp_path / "seen-home.json"
    fake = bin_dir / ("agy.py" if sys.platform == "win32" else "agy")
    fake.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "sys.stdin.read()\n"
        "home = Path(os.environ['HOME'])\n"
        f"Path({str(seen)!r}).write_text(json.dumps([str(home), "
        "(home / '.gemini' / 'oauth_creds.json').read_text(), "
        "bool(os.environ.get('GEMINI_API_KEY'))]), encoding='utf-8')\n"
        "print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'READY'}}))\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    for key, path in {
        "HOME": home, "USERPROFILE": home, "LOCALAPPDATA": tmp_path / "local-app-data",
        "APPDATA": tmp_path / "app-data", "ANTIGRAVITY_APP_DATA_DIR": gemini / "antigravity-cli",
        "COORDINATOR_SETTINGS_HOME": tmp_path / "settings", "CLAUDE_HOME": tmp_path / "claude-home",
        "COORDINATOR_SCRATCH_ROOT_PIN": tmp_path / "scratch", "SYNTH_REPO": repo,
        "npm_config_prefix": tmp_path / "npm-prefix", "PATH": bin_dir,
    }.items():
        if key not in {"PATH", "SYNTH_REPO"}:
            path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(key, str(path))
    for key in tuple(os.environ):
        if key.upper().endswith("API_KEY") or key == "COORDINATOR_AGY_CLI":
            monkeypatch.delenv(key, raising=False)

    def invoke(run_id):
        args = ["--root", os.environ["SYNTH_REPO"], "--run-id", run_id, "--row", "C2",
                "--family", "agy", "--stage", "read", "--prompt", "p.md", "--session-id",
                "00000000-0000-4000-8000-000000000001"]
        if sys.platform == "win32":
            # A script is not a native Windows agy.exe. Use the same CLI main with a Python child.
            monkeypatch.setattr(workflow, "resolve_agy", lambda: [sys.executable, str(fake)])
            capsys.readouterr()  # drop this test's own progress lines
            code = family_invoke.main(args)
            return code, json.loads(capsys.readouterr().out)
        monkeypatch.setenv("COORDINATOR_AGY_CLI", str(fake))
        source_root = Path(workflow.__file__).resolve().parents[2]
        monkeypatch.setenv("PYTHONPATH", str(source_root))
        result = subprocess.run([sys.executable, "-P", "-m", family_invoke_record.INVOKE_MODULE, *args],
                                cwd=repo, capture_output=True,
                                text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        assert result.stdout, result.stderr
        return result.returncode, json.loads(result.stdout)

    code, success = invoke("agy-home-check")
    assert code == 0 and success["verdict"] == "OK", success
    isolated, auth, api_key = json.loads(seen.read_text(encoding="utf-8"))
    assert Path(isolated) != home and not Path(isolated).exists()
    assert auth == "synthetic-auth" and not api_key
    record_dir = family_invoke_record.record_path(repo, "agy-home-check", "C2", "read").parent
    receipt = json.loads((record_dir / "read.artifacts" / "process.json").read_text(encoding="utf-8"))
    assert receipt["agy_worker_home"]["status"] == "shaped"
    print(f"family-invoke foreign cwd: {repo}, rc={code}, verdict={success['verdict']}, isolated={isolated}")

    gemini.rename(home / "absent-gemini")
    seen.unlink()
    code, failure = invoke("agy-home-check-missing")
    assert code == 1 and failure["verdict"] == "FAILED", failure
    assert failure["blocked_reason"] == "AgentFailed: agy worker HOME isolation skipped: real ~/.gemini absent"
    assert not seen.exists()
    print(f"family-invoke foreign cwd: rc={code}, verdict={failure['verdict']}, reason={failure['blocked_reason']}, no spawn")
    record_dir = family_invoke_record.record_path(repo, "agy-home-check-missing", "C2", "read").parent
    assert not (record_dir / "read.artifacts" / "process.json").exists()


def _stub_run_agent_popen(monkeypatch: pytest.MonkeyPatch, backend: str, *, returncode: int = 0, stderr_bytes: bytes = b"", stdout_bytes: bytes = b"") -> list[str]:
    captured_stdin: list[str] = []

    class _FakeProc:
        pid = 12345

        def __init__(self, rc: int, out: bytes, err: bytes) -> None:
            self.returncode = rc
            self._out = out
            self._err = err

        def wait(self, timeout=None):
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            return None

        def communicate(self, input=None, timeout=None):
            if input is not None:
                captured_stdin.append(input.decode("utf-8", errors="replace") if isinstance(input, bytes) else input)
            return self._out, self._err

    def _fake_popen(argv, **kwargs):
        if kwargs.get("stdout") is not None and hasattr(kwargs["stdout"], "write"):
            if backend == "codex":
                Path(kwargs["stdout"].name).with_name("last.txt").write_text("done", encoding="utf-8")
            kwargs["stdout"].write(stdout_bytes)
            kwargs["stdout"].flush()
        if kwargs.get("stderr") is not None and hasattr(kwargs["stderr"], "write"):
            kwargs["stderr"].write(stderr_bytes)
            kwargs["stderr"].flush()
        return _FakeProc(returncode, stdout_bytes, stderr_bytes)

    monkeypatch.setenv("COORDINATOR_WORKFLOW_ADMISSION_DISABLE", "1")
    monkeypatch.setattr(workflow.subprocess, "Popen", _fake_popen)
    if backend == "agy":
        monkeypatch.setattr(workflow, "resolve_agy", lambda: ["/bin/agy-fake"])
    elif backend == "codex":
        monkeypatch.setattr(workflow, "resolve_codex", lambda **kw: ["/bin/codex-fake"])
        monkeypatch.setattr(workflow, "shape_codex_child", lambda env, **kw: env)
        monkeypatch.setattr(workflow, "writeback_codex_auth", lambda *a, **kw: None)
    elif backend == "grok":
        monkeypatch.setattr(workflow, "resolve_grok", lambda: ["/bin/grok-fake"])
    elif backend == "claude":
        monkeypatch.setattr(workflow, "resolve_native_cli", lambda *a, **kw: ["/bin/claude-fake"])
    return captured_stdin


@pytest.mark.parametrize("backend", ["agy", "codex"])
def test_run_agent_inlines_staged_prompt_for_agy_and_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    repo = tmp_path / "repo"
    staged = repo / "state" / "warp" / "run-1" / "prompts" / "p-abc123.md"
    staged.parent.mkdir(parents=True)
    staged_body = "Stage instructions.\noutput_path: scratch/out.md\n"
    staged.write_text(staged_body, encoding="utf-8")
    if backend == "agy":
        out_file = repo / "scratch" / "out.md"
        out_file.parent.mkdir(parents=True)
        out_file.write_text("artifact-content", encoding="utf-8")

    ptr = staged.resolve().as_posix()
    prompt = f"Read {ptr} in full and follow it."
    stdout = (
        b'{"event": "result", "result": {"status": "SUCCESS", "response": "done"}}\n'
        if backend == "agy"
        else b'{"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}\n'
    )
    captured = _stub_run_agent_popen(monkeypatch, backend, stdout_bytes=stdout)
    art_dir = tmp_path / f"art-{backend}"

    result = workflow.run_agent(
        prompt, {}, repo_root=repo, artifact_dir=art_dir, backend=backend, parent_session_id="parent-sid"
    )
    prompt_txt = (art_dir / "prompt.txt").read_text(encoding="utf-8")
    assert ptr in prompt_txt
    assert "Stage instructions." in prompt_txt
    assert "output_path: scratch/out.md" in prompt_txt
    if captured:
        assert ptr in captured[0] and "Stage instructions." in captured[0]
    assert result == "done"

    inlined_once = workflow._inline_staged_prompts(prompt, repo)
    assert workflow._inline_staged_prompts(inlined_once, repo) == inlined_once
    if backend == "agy":
        assert workflow._declared_artifacts(inlined_once, repo) == [repo / "scratch" / "out.md"]


@pytest.mark.parametrize("backend", ["claude", "grok"])
def test_run_agent_does_not_inline_staged_prompt_for_claude_or_grok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    repo = tmp_path / "repo"
    staged = repo / "state" / "warp" / "run-1" / "prompts" / "p-abc123.md"
    staged.parent.mkdir(parents=True)
    staged.write_text("SECRET_STAGED_BODY\n", encoding="utf-8")

    ptr = staged.resolve().as_posix()
    prompt = f"Read {ptr} in full."
    stdout = (
        b'{"is_error": false, "result": "ok"}\n'
        if backend == "claude"
        else b'{"type": "text", "data": "ok"}\n{"type": "end", "stopReason": "end_turn"}\n'
    )
    _stub_run_agent_popen(monkeypatch, backend, stdout_bytes=stdout)
    art_dir = tmp_path / f"art-{backend}"
    workflow.run_agent(prompt, {}, repo_root=repo, artifact_dir=art_dir, backend=backend, parent_session_id="parent-sid")
    prompt_txt = (art_dir / "prompt.txt").read_text(encoding="utf-8")
    assert ptr in prompt_txt
    assert "SECRET_STAGED_BODY" not in prompt_txt


def test_inline_staged_prompts_safety_guards_and_commit_params_isolation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "sibling" / "state" / "warp" / "run-1" / "prompts" / "p-out.md"
    outside.parent.mkdir(parents=True)
    outside.write_text("OUTSIDE_BODY", encoding="utf-8")

    prompts_dir = repo / "state" / "warp" / "run-1" / "prompts"
    prompts_dir.mkdir(parents=True)
    oversize = prompts_dir / "p-big.md"
    oversize.write_bytes(b"x" * (256 * 1024 + 1))
    dir_ptr = prompts_dir / "p-dir.md"
    dir_ptr.mkdir()
    missing = prompts_dir / "p-missing.md"

    sym_file = prompts_dir / "p-sym.md"
    try:
        sym_file.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlink creation not permitted: {exc}")

    sym_dir_target = tmp_path / "sym-target"
    sym_dir_target.mkdir()
    (sym_dir_target / "p-in-symdir.md").write_text("SYMDIR_BODY", encoding="utf-8")
    sym_prompts = repo / "state" / "warp" / "run-sym" / "prompts"
    sym_prompts.parent.mkdir(parents=True)
    sym_prompts.symlink_to(sym_dir_target)
    in_symdir = sym_prompts / "p-in-symdir.md"

    ptrs = [
        outside.resolve().as_posix(),
        oversize.resolve().as_posix(),
        dir_ptr.resolve().as_posix(),
        missing.resolve().as_posix(),
        (prompts_dir / "p-sym.md").as_posix(),
        in_symdir.as_posix(),
    ]
    prompt = "\n".join(f"Read {p} in full." for p in ptrs)
    assert workflow._inline_staged_prompts(prompt, repo) == prompt

    real_staged = prompts_dir / "p-commit.md"
    real_staged.write_text("COMMIT_PARAMS: {\"run_id\": \"fake\"}\n", encoding="utf-8")
    commit_prompt = f"Read {real_staged.resolve().as_posix()} in full."
    workflow._write_commit_params(repo, commit_prompt)
    assert not (repo / ".coordinator-local" / "commit-params.json").exists()


def test_run_agent_nonzero_exit_appends_bounded_stderr_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    suffix = "AGY_ERROR: 429 RESOURCE_EXHAUSTED: quota resets in 3h13m30s\n\n"
    stderr_payload = ("A" * 800 + suffix).encode("utf-8")

    _stub_run_agent_popen(monkeypatch, "agy", returncode=1, stderr_bytes=stderr_payload)
    art_dir = tmp_path / "art-err"
    with pytest.raises(workflow.AgentFailed) as exc_info:
        workflow.run_agent("do it", {}, repo_root=repo, artifact_dir=art_dir, backend="agy", parent_session_id="parent-sid")
    msg = str(exc_info.value)
    expected_prefix = f"agy agent exited 1; see {art_dir / 'stderr.txt'} and {art_dir / 'stdout.jsonl'}"
    assert msg.startswith(expected_prefix + ": ")
    tail = msg[len(expected_prefix + ": "):]
    assert len(tail) <= 600
    assert msg.endswith(suffix.strip())

    _stub_run_agent_popen(monkeypatch, "agy", returncode=1, stderr_bytes=b"   \n")
    art_empty = tmp_path / "art-empty"
    with pytest.raises(workflow.AgentFailed) as empty_exc:
        workflow.run_agent("do it", {}, repo_root=repo, artifact_dir=art_empty, backend="agy", parent_session_id="parent-sid")
    assert str(empty_exc.value) == (
        f"agy agent exited 1; see {art_empty / 'stderr.txt'} and {art_empty / 'stdout.jsonl'}"
    )


def test_inline_staged_prompts_expands_nested_pointers_up_to_depth_3_with_cycle_guard(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    prompts_dir = repo / "state" / "warp" / "run-nested" / "prompts"
    prompts_dir.mkdir(parents=True)
    p1 = prompts_dir / "p-1.md"
    p2 = prompts_dir / "p-2.md"
    p3 = prompts_dir / "p-3.md"
    p4 = prompts_dir / "p-4.md"
    p4.write_text("DEPTH_4_LEAF", encoding="utf-8")
    p3.write_text(
        f"DEPTH_3_BODY\nRead {p1.resolve().as_posix()} and {p4.resolve().as_posix()} in full.",
        encoding="utf-8",
    )
    p2.write_text(f"DEPTH_2_BODY\nRead {p3.resolve().as_posix()} in full.", encoding="utf-8")
    p1.write_text(f"DEPTH_1_BODY\nRead {p2.resolve().as_posix()} in full.", encoding="utf-8")

    expanded = workflow._inline_staged_prompts(f"Read {p1.resolve().as_posix()} in full.", repo)
    assert "DEPTH_1_BODY" in expanded
    assert "DEPTH_2_BODY" in expanded
    assert "DEPTH_3_BODY" in expanded
    assert "DEPTH_4_LEAF" not in expanded
    assert expanded.count("DEPTH_1_BODY") == 1


_VIBE_FIXTURES = Path(__file__).parent / "fixtures"


def _vibe_stage(tmp_path: Path, export: bool) -> Path:
    stdout = tmp_path / "stdout.jsonl"
    stdout.write_bytes((_VIBE_FIXTURES / "vibe-streaming.jsonl").read_bytes())
    if export:
        out = tmp_path / workflow._VIBE_EXPORT_DIR
        out.mkdir()
        (out / "export.json").write_bytes((_VIBE_FIXTURES / "vibe-export.json").read_bytes())
    return stdout


def test_vibe_export_maps_usage_and_model(tmp_path: Path) -> None:
    result = workflow._event_provenance(_vibe_stage(tmp_path, export=True), "mistral")
    assert result["usage"] == {"input_tokens": 0, "output_tokens": 0,
                               "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    assert result["model"] == "zai-glm-5-3"
    assert result["usage_observations"][0]["model"] == "zai-glm-5-3"


def test_vibe_without_export_stays_unknown(tmp_path: Path) -> None:
    result = workflow._event_provenance(_vibe_stage(tmp_path, export=False), "mistral")
    assert result["usage"] == "unknown"


@pytest.mark.parametrize(("named", "stored"), [
    ("01A1B826-0012-72A0-A4D0-EAE0AE828F4C", "01a1b826-0012-72a0-a4d0-eae0ae828f4c"),
    ("not-a-uuid", "unknown")])
def test_vibe_export_names_the_native_session_the_ledger_keys_on(tmp_path: Path, named, stored) -> None:
    stdout = _vibe_stage(tmp_path, export=True)
    export = tmp_path / workflow._VIBE_EXPORT_DIR / "export.json"
    doc = json.loads(export.read_text(encoding="utf-8"))
    doc["session_id"] = named
    export.write_text(json.dumps(doc), encoding="utf-8")
    assert workflow._event_provenance(stdout, "mistral")["native_thread_id"] == stored


def test_a_mistral_worker_reaches_the_usage_ledger_with_cache_reads_split_out(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    receipt = {
        "backend": "mistral", "native_thread_id": "01a1b826-0012-72a0-a4d0-eae0ae828f4c",
        "broker_root_session_id": "7c9e6679-7425-40de-944b-e07fc1f90ae7",
        "broker_fire_id": "fire-a", "broker_request_id": 1, "model": "zai-glm-5-3",
        "usage_events": [{"input_tokens": 120, "output_tokens": 7,
                          "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0}],
    }
    assert workflow._publish_canonical_usage(receipt)["status"] == "appended"
    [payload] = _ledger_payloads(tmp_path)
    assert (payload["provider"], payload["usage"]["input_tokens"], payload["usage"]["cache_read_input_tokens"]) == (
        "mistral", 20, 100)


def test_vibe_export_counts_are_mapped_not_fabricated(tmp_path: Path) -> None:
    stdout = _vibe_stage(tmp_path, export=True)
    export = tmp_path / workflow._VIBE_EXPORT_DIR / "export.json"
    doc = json.loads(export.read_text(encoding="utf-8"))
    doc["usage"] = {"input_tokens": 120, "output_tokens": 7, "cached_input_tokens": 100}
    export.write_text(json.dumps(doc), encoding="utf-8")
    assert workflow._event_provenance(stdout, "mistral")["usage"] == {
        "input_tokens": 120, "output_tokens": 7, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0}
    for bad in ({"input_tokens": -1, "output_tokens": 7}, {"output_tokens": 7}, {"input_tokens": True, "output_tokens": 7}, "x"):
        doc["usage"] = bad
        export.write_text(json.dumps(doc), encoding="utf-8")
        assert workflow._event_provenance(stdout, "mistral")["usage"] == "unknown"
    export.write_text("not json", encoding="utf-8")
    assert workflow._event_provenance(stdout, "mistral")["usage"] == "unknown"


def test_vibe_family_argv_passes_the_stage_export_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow, "_resolve_family_cli", lambda name: ["/bin/vibe"])
    argv = workflow._family_argv("mistral", tmp_path, None, tier=1)
    assert argv[argv.index("--output-dir") + 1] == str(tmp_path / "vibe-export")


@pytest.mark.parametrize('hour_writes,carried', [(30, {'ephemeral_1h_input_tokens': 30}), (0, None)])
def test_claude_one_hour_cache_write_detail_reaches_the_usage_ledger(tmp_path: Path, hour_writes, carried) -> None:
    receipt = complete_receipt()
    receipt.update(backend='claude', usage_events=[{
        'input_tokens': 10, 'output_tokens': 4, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 50,
        'cache_creation': {'ephemeral_1h_input_tokens': hour_writes, 'ephemeral_5m_input_tokens': 50 - hour_writes}}])
    first = workflow._append_canonical_usage(receipt)
    assert first['status'] == 'appended' and workflow._append_canonical_usage(receipt)['status'] == 'duplicate'
    assert _ledger_payloads(tmp_path)[0]['usage'].get('cache_creation') == carried


def test_an_impossible_one_hour_cache_write_count_is_incomplete_not_underpriced(tmp_path: Path) -> None:
    receipt = complete_receipt()
    receipt.update(backend='claude', usage_events=[{
        'input_tokens': 10, 'output_tokens': 4, 'cache_read_input_tokens': 0, 'cache_creation_input_tokens': 5,
        'cache_creation': {'ephemeral_1h_input_tokens': 6}}])
    assert workflow._append_canonical_usage(receipt)['status'] == 'incomplete'
