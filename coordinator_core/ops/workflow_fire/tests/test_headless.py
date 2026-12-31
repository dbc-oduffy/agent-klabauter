import hashlib
import json
from pathlib import Path
import shutil

import pytest

from coordinator_core.ops.workflow_fire import headless

pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node unavailable')


def test_driver_checkpoint_cannot_overwrite_a_newer_owner_binding(tmp_path, monkeypatch):
    import threading

    from coordinator_core.ops.workflow_fire import fire, fire_owner_index

    monkeypatch.setattr(fire_owner_index, "supports_coverage", lambda: False)
    path = tmp_path / "receipt.json"
    live = {"state": "running"}
    checkpoint = headless._driver_checkpoint(path, live)
    before_replace = threading.Event()
    release_replace = threading.Event()
    second_started = threading.Event()
    second_done = threading.Event()
    order = []

    def publish(dest, data):
        snapshot = json.loads(data)
        if "emitted_root" not in snapshot:
            before_replace.set()
            if not release_replace.wait(3):
                return data
        dest.write_bytes(data)
        order.append("new" if "emitted_root" in snapshot else "old")
        return data

    def save_newer():
        second_started.set()
        checkpoint()
        second_done.set()

    monkeypatch.setattr(fire, "_publish_receipt_bytes", publish)
    first = threading.Thread(target=checkpoint)
    second = threading.Thread(target=save_newer)
    first.start()
    try:
        assert before_replace.wait(2)
        live["emitted_root"] = {"run_id": "owned-run"}
        second.start()
        assert second_started.wait(2)
        assert not second_done.wait(0.15)
    finally:
        release_replace.set()
        first.join(3)
        if second.ident is not None:
            second.join(3)
    assert not first.is_alive() and not second.is_alive()
    assert order == ["old", "new"]
    assert json.loads(path.read_bytes())["emitted_root"] == {"run_id": "owned-run"}


def record(tmp_path, script):
    source = tmp_path / 'run.mjs'
    source.write_text(script if script.startswith('export') else 'export const meta={};\n' + script, encoding='utf-8')
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    (artifacts / 'start').touch()
    path = tmp_path / 'record.json'
    path.write_text(json.dumps({'fire_id': 'test', 'script_path': str(source),
        'script_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'repo_root': str(tmp_path), 'artifact_dir': str(artifacts), 'backend': 'codex',
        'journal_path': str(artifacts / 'journal.jsonl'), 'timeout_s': 10}), encoding='utf-8')
    return path


def test_real_runtime_parallel_journal_and_terminal_handoff(tmp_path: Path) -> None:
    path = record(tmp_path, "export const meta={}; await phase('Execute'); const r=await parallel([()=>agent('one',{label:'A'}),()=>agent('two',{label:'B'})]); return {next_action:{op:'dispatch.terminal_commit',params:{run_id:'test'}},r};")
    calls, landings = [], []
    def worker(prompt, options, **kwargs):
        calls.append((prompt, options, kwargs))
        return {'done': prompt}
    def land(value, script, repo):
        landings.append(value)
        return {'committed': True, 'sha': 'abc'}
    result = headless.execute(path, agent_runner=worker, terminal_runner=land)
    assert result['exit_code'] == 0
    assert result['landing']['committed']
    assert len(calls) == 2 and len(landings) == 1
    assert calls[0][2]['artifact_dir'] != calls[1][2]['artifact_dir']
    events = [json.loads(line) for line in Path(result['journal_path']).read_text().splitlines()]
    assert any(e['type'] == 'agent-response' for e in events)
    assert events[-1]['type'] == 'completed'


def test_runtime_child_exit_is_checkpointed_before_the_terminal_action(tmp_path: Path) -> None:
    path = record(tmp_path, "return {next_action:{op:'dispatch.terminal_commit',params:{run_id:'test'}}};")
    seen = []

    def land(value, script, repo):
        seen.append(json.loads(path.read_text(encoding='utf-8')))
        return {'committed': True, 'sha': 'abc'}

    result = headless.execute(path, terminal_runner=land)

    stderr = str(tmp_path / 'artifacts' / 'runtime.stderr')
    assert seen and seen[0].get('runtime_exit_code') == 0 and seen[0].get('runtime_stderr_path') == stderr
    assert result['runtime_exit_code'] == 0 and result['runtime_stderr_path'] == stderr


def test_terminal_assignment_is_delivered_but_not_copied_to_fire_journal(tmp_path):
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import render_params_block

    prompt = render_params_block({'run_id': 'run', 'run_token': 'fixture-secret',
                                  'script_path': 'run.mjs'})
    path = record(tmp_path, 'await agent(' + json.dumps(prompt) + ', {label:"commit"}); return {};')
    delivered = []
    def worker(text, options, **kwargs):
        delivered.append(text)
        return 'done'

    result = headless.execute(path, agent_runner=worker)
    assert result['exit_code'] == 0
    assert delivered == [prompt]
    journal = Path(result['journal_path']).read_text()
    assert 'fixture-secret' not in journal
    events = [json.loads(line) for line in journal.splitlines()]
    assignment, = [row for row in events if row['type'] == 'agent']
    assert assignment['prompt_sha256'] == hashlib.sha256(prompt.encode()).hexdigest()


def test_exited_driver_records_started_child_workflow(tmp_path: Path) -> None:
    child = tmp_path / 'staged-run.workflow.mjs'
    child.write_text("export const meta={}; throw new Error('child halted');", encoding='utf-8')
    path = record(tmp_path, 'return await workflow(' + json.dumps({'scriptPath': str(child)}) + ');')

    result = headless.execute(path)

    assert result['state'] == 'exited'
    assert result['exit_code'] == 1
    assert json.loads(path.read_text(encoding='utf-8'))['child_workflows'] == [str(child)]


def test_a_running_child_workflow_is_on_disk_while_its_agent_runs(tmp_path: Path) -> None:
    child = tmp_path / 'staged-run.workflow.mjs'
    child.write_text("export const meta={}; await agent('look',{}); return {ok:true};", encoding='utf-8')
    path = record(tmp_path, 'return await workflow(' + json.dumps({'scriptPath': str(child)}) + ');')
    seen = []

    def worker(*args, **kwargs):
        seen.append(json.loads(path.read_text(encoding='utf-8')).get('child_workflows'))
        return 'done'

    assert headless.execute(path, agent_runner=worker)['exit_code'] == 0
    assert seen == [[str(child)]]


def test_agent_error_fails_workflow_without_landing(tmp_path: Path) -> None:
    path = record(tmp_path, "await agent('fail',{}); return {ok:true};")
    def worker(*args, **kwargs):
        raise RuntimeError('native worker failed')
    def land(*args) -> None:
        pytest.fail('failed workflow cannot land')
    result = headless.execute(path, agent_runner=worker, terminal_runner=land)
    assert result['exit_code'] == 1
    assert 'native worker failed' in result['error']


def test_script_drift_refused_before_agent(tmp_path: Path) -> None:
    path = record(tmp_path, "return {}; ")
    (tmp_path / 'run.mjs').write_text('return {changed:true};')
    result = headless.execute(path, agent_runner=lambda *a, **k: pytest.fail('drift'))
    assert result['exit_code'] == 1
    assert 'changed after fire' in result['error']


def test_terminal_refusal_is_not_success(tmp_path: Path) -> None:
    path = record(tmp_path, 'return {next_action:{op:"dispatch.terminal_commit",params:{}}};')
    result = headless.execute(path, terminal_runner=lambda *a: {'refused': 'ledger'})
    assert result['exit_code'] == 1
    assert result['landing']['refused'] == 'ledger'


def test_completion_delivery_is_durable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.agent_pipe import bridge
    from types import SimpleNamespace
    path = record(tmp_path, 'return {ok:true};')
    value = json.loads(path.read_text())
    value['notify_to'] = 'codex-parent'
    path.write_text(json.dumps(value))
    delivered = []
    monkeypatch.setattr(bridge, 'route', lambda message: delivered.append(message) or SimpleNamespace(status='queued'))
    result = headless.execute(path)
    assert result['notified_at'] and result['notify_status'] == 'queued'
    assert len(delivered) == 1
    assert json.loads(path.read_text())['notify_status'] == 'queued'


def test_source_operation_retains_unstamped_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "unstamped-engine"
    source.mkdir()
    monkeypatch.setattr(headless, "_executor_root", lambda: source)
    with pytest.raises(RuntimeError, match='not a published engine'):
        headless._invoke_source('dispatch.emit', {'ask': 'unused'}, str(tmp_path), tmp_path / 'operation', 15)


def test_params_file_must_stay_inside_target_repo(tmp_path: Path) -> None:
    outside = tmp_path / 'outside.json'
    outside.write_text('{}')
    repo = tmp_path / 'repo'
    repo.mkdir()
    with pytest.raises(ValueError):
        headless._invoke_source('dispatch.emit', {'paramsFile': str(outside)}, str(repo), repo / 'operation', 15)


@pytest.mark.parametrize('launcher_child', [False, True])
def test_headless_emit_recovers_runner_context_for_legacy_launcher_child(tmp_path, monkeypatch, launcher_child):
    from coordinator_core import ipc
    from coordinator_core.warm import skew

    params = {'ask': True, 'sizing_path': 'sizing.yaml', 'launcher_child': launcher_child}
    packet = tmp_path / 'defer-params.json'
    packet.write_text(json.dumps(params))

    async def observe(message):
        assert message['method'] == 'dispatch.emit'
        expected = {**params, 'headless_runner': True} if launcher_child else params
        assert message['params'] == expected
        return {'result': {'fire_args': {'runToken': 'private', 'repoRoot': str(tmp_path)}}}

    monkeypatch.setattr(skew, 'compute_client_token', lambda root: 'fixture')
    monkeypatch.setattr(ipc, 'dispatch_message', observe)
    reply = headless._invoke_source('dispatch.emit', {'paramsFile': str(packet)}, str(tmp_path), tmp_path / 'op', 15)
    assert reply == {'fire_args': {'repoRoot': str(tmp_path)}}
    assert json.loads(packet.read_text()) == params


@pytest.mark.parametrize('value', [
    {'run_id': 'ask-native-proof', 'halted_by': {'halted': 'refusal', 'reason': 'sizing-assemble failed'},
     'review': {'receipt': 'review: 0 verdicts'}, 'commit': None,
     'next_action': {'kind': 'revise_and_refire', 'op': 'workflow.revise'}},
    {'run_id': 'ask-native-proof', 'next_action': {'kind': 'revise_and_refire', 'op': 'workflow.revise'}},
    {'status': 'emit_refused', 'error': 'POSIX command rejected Windows'},
    {'error': 'engine emit failed'},
    {'halted': 'ledger-check'},
    {'status': 'minted', 'run_id': 'unfinished'},
    {'stage_pending': {'handle': 'unresolved'}},
    {'schema': 'wake-digest', 'outcome': 'incomplete', 'completed': False},
    {'parent_id': 'fan', 'runs': [{'run_id': 'child', 'status': 'ok', 'result': {'halted': 'ledger'}}]},
    {'parent_id': 'fan', 'runs': [{'run_id': 'c1', 'status': 'ok', 'result': {}},
                                  {'run_id': 'c2', 'status': 'not_started', 'reason': 'emit leg threw'}]},
])
def test_returned_engine_failure_is_not_clean_exit(tmp_path: Path, value) -> None:
    path = record(tmp_path, 'return ' + json.dumps(value) + ';')
    result = headless.execute(path)
    assert result['exit_code'] == 1
    assert result['outcome'] == 'failed'
    assert result['result'] == value
    assert result['error']


@pytest.mark.parametrize('value', [
    {'ok': True, 'data': {'status': 'failed', 'error': 'a test fixture value'}},
    {'ok': True, 'error': 'descriptive schema property'},
    {'ok': True, 'run_id': 'task-data', 'error': 'descriptive schema property'},
    {'status': 'open', 'item': 'ordinary task data'},
    {'committed': False, 'nothing_to_commit': True},
    {'committed': False, 'already_landed': True, 'sha': 'abc'},
])
def test_normal_schema_and_successful_noop_are_preserved(tmp_path: Path, value) -> None:
    path = record(tmp_path, 'return ' + json.dumps(value) + ';')
    result = headless.execute(path, terminal_runner=lambda *a: value if 'committed' in value else None)
    assert result['exit_code'] == 0, result


@pytest.mark.parametrize('landing', [
    {'committed': False},
    {'committed': True, 'plan_status': 'not-stamped', 'plan_status_reason': 'criterion not met'},
    {'committed': True, 'criterion_status': 'indeterminate'},
])
def test_noncomplete_landing_cannot_report_success(tmp_path: Path, landing) -> None:
    path = record(tmp_path, 'return {next_action:{op:"dispatch.terminal_commit",params:{}}};')
    result = headless.execute(path, terminal_runner=lambda *a: landing)
    assert result['exit_code'] == 1
    assert result['landing'] == landing


@pytest.mark.parametrize('value, reason', [
    ({'halted': 'tests_not_run'}, 'tests_not_run'),
    ({'halted': {'halted': 'tests_not_run'}}, 'tests_not_run'),
    ({'criterion_status': 'indeterminate'}, 'criterion_status indeterminate'),
    ({'criterion_status': 'not_run'}, 'criterion_status not_run'),
    ({'halted': 'other', 'manifest': {'no_test_target': {'reason': 'none declared'}}}, 'no_test_target'),
])
def test_landed_run_with_verify_indeterminate_has_its_own_outcome_and_exit(tmp_path: Path, value, reason) -> None:
    path = record(tmp_path, 'return ' + json.dumps(value) + ';')
    result = headless.execute(path, terminal_runner=lambda *a: {'committed': True, 'sha': 'abc'})
    assert result['outcome'] == 'landed-verify-indeterminate'
    assert result['exit_code'] == headless.LANDED_VERIFY_INDETERMINATE_EXIT
    assert headless.LANDED_VERIFY_INDETERMINATE_EXIT not in (0, 1)
    assert reason in result['outcome_basis'] and 'error' not in result


@pytest.mark.parametrize('landing', [
    None,
    {'committed': False},
    {'committed': True},
    {'refused': 'ledger'},
])
def test_unlanded_verify_indeterminate_keeps_exit_one(tmp_path: Path, landing) -> None:
    path = record(tmp_path, 'return {halted:"tests_not_run"};')
    result = headless.execute(path, terminal_runner=lambda *a: landing)
    assert (result['exit_code'], result['outcome']) == (1, 'failed')


def test_landed_run_with_a_non_verify_halt_keeps_exit_one(tmp_path: Path) -> None:
    path = record(tmp_path, 'return {halted:"ledger-check"};')
    result = headless.execute(path, terminal_runner=lambda *a: {'committed': True, 'sha': 'abc'})
    assert (result['exit_code'], result['outcome']) == (1, 'failed')


DIGEST = {'schema': 'wake-digest', 'outcome': 'completed', 'completed': True, 'incomplete': []}


@pytest.mark.parametrize('status', ['not_met', 'indeterminate', 'not_run', 'unstructured'])
def test_a_landing_that_reports_an_open_criterion_is_landed_and_leaves_no_halt(tmp_path: Path, monkeypatch, status) -> None:
    """The landing reply carries the verdict too; read as a failed landing, it put a halt over landed work."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    monkeypatch.setattr(failed_fire_halt, 'halt_failed_fire', lambda *a, **k: pytest.fail('a landed run was halted'))
    path = record(tmp_path, 'return ' + json.dumps(DIGEST) + ';')
    result = headless.execute(path, terminal_runner=lambda *a: {'committed': True, 'sha': 'abc', 'criterion_status': status})
    assert (result['outcome'], result['exit_code']) == ('landed-verify-indeterminate', headless.LANDED_VERIFY_INDETERMINATE_EXIT)
    assert status in result['outcome_basis']


@pytest.mark.parametrize('digest, landing', [
    ({'incomplete': ['C2']}, {}),
    ({'blocked': ['C2']}, {}),
    ({}, {'withheld': {'a.py': 'changed'}}),
])
def test_a_partial_landing_with_an_open_criterion_still_halts(tmp_path: Path, monkeypatch, digest, landing) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    halts = []
    monkeypatch.setattr(failed_fire_halt, 'halt_failed_fire', lambda repo, ids, *a, **k: halts.append(ids) or ids)
    path = record(tmp_path, 'return ' + json.dumps({**DIGEST, **digest}) + ';')
    result = headless.execute(
        path, terminal_runner=lambda *a: {'committed': True, 'sha': 'abc', 'criterion_status': 'not_met', **landing})
    assert result['outcome'] == 'failed' and len(halts) == 1


def test_a_failure_after_a_whole_landing_leaves_no_halt(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    monkeypatch.setattr(failed_fire_halt, 'halt_failed_fire', lambda *a, **k: pytest.fail('a landed run was halted'))
    rec = {'repo_root': str(tmp_path), 'run_id': 'r', 'landing': {'committed': True, 'sha': 'abc'}}
    headless._halt_failed_fire(rec, DIGEST, 'TimeoutError: workflow deadline expired')
    assert 'abc' in rec['halt_skipped'] and 'halted_runs' not in rec


def test_not_started_fan_child_is_a_failure_naming_its_leg_reason() -> None:
    reason = 'start leg: no run dir'
    failed = headless._result_failure(
        {'parent_id': 'p', 'runs': [{'run_id': 'c', 'status': 'not_started', 'reason': reason}]})
    assert failed and reason in failed
    mixed = {'parent_id': 'p', 'runs': [{'run_id': 'a', 'status': 'ok', 'result': {}},
                                        {'run_id': 'c', 'status': 'not_started', 'reason': reason}]}
    assert reason in (headless._result_failure(mixed) or '')
    ok_only = {'parent_id': 'p', 'runs': [{'run_id': 'c', 'status': 'ok', 'result': {}}]}
    assert headless._result_failure(ok_only) is None


def test_fan_child_unrelayed_terminal_action_is_not_clean(tmp_path: Path) -> None:
    value = {'parent_id': 'parent', 'runs': [{'run_id': 'child', 'status': 'ok', 'result': {
        'schema': 'wake-digest', 'outcome': 'completed', 'completed': True,
        'next_action': {'op': 'dispatch.land_run', 'params': {'run_id': 'child'}},
    }}]}
    path = record(tmp_path, 'return ' + json.dumps(value) + ';')
    result = headless.execute(path)
    assert result['exit_code'] == 1
    assert 'fan child terminal action has not been relayed' in result['error']
    assert result['result'] == value


def test_deadline_never_dispatches_queued_agents_after_runtime_dies(tmp_path: Path) -> None:
    import time
    path = record(tmp_path, "return await parallel(Array.from({length: 20}, (_, i) => () => agent(String(i))));")
    settings = json.loads(path.read_text())
    settings['timeout_s'] = .3
    path.write_text(json.dumps(settings))
    calls = []
    def worker(prompt, options, **kwargs):
        calls.append((prompt, kwargs['timeout_s']))
        time.sleep(.4)
        return {'done': prompt}
    before = time.monotonic()
    result = headless.execute(path, agent_runner=worker)
    assert result['exit_code'] == 1
    # The bound is the invariant: no agent past the deadline. Zero dispatched is legitimate
    # when interpreter start under load already spends the 0.3s runtime.
    assert len(calls) <= 8
    assert all(0 < timeout <= .3 for _, timeout in calls)
    assert time.monotonic() - before < 2


def test_record_without_timeout_s_uses_the_shared_default_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = record(tmp_path, "return await agent('one');")
    settings = json.loads(path.read_text())
    del settings['timeout_s']
    path.write_text(json.dumps(settings))
    monkeypatch.setattr(headless, 'DEFAULT_TIMEOUT_S', 3)
    seen = []
    def worker(prompt, options, **kwargs):
        seen.append(kwargs['timeout_s'])
        return {'done': prompt}
    headless.execute(path, agent_runner=worker)
    assert seen and 0 < seen[0] <= 3
    assert seen[0] < 10


def test_cancelled_run_marker_stops_the_driver_before_the_next_agent(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    (tmp_path / '.git').mkdir()
    run = 'warp-2026-11-15-aaaaaa-1-foo-20261115T000000-bbbbbb'
    run_dir = tmp_path / RECORD_DIR_ROOT / run
    path = record(tmp_path, "const a = await agent('first'); const b = await agent('second'); return {a, b};")
    settings = json.loads(path.read_text())
    settings['run_id'] = run
    path.write_text(json.dumps(settings))
    calls = []
    def worker(prompt, options, **kwargs):
        calls.append(prompt)
        halted_run.write_halt_marker(run_dir, halted='cancelled', sizing_rel='state/sizings/x.yaml')
        return {'done': prompt}
    result = headless.execute(path, agent_runner=worker)
    assert calls == ['first']
    assert result['exit_code'] == 1 and 'cancelled by workflow.cancel' in result['error']
    assert 'halted_runs' not in result
    assert halted_run.read_strict(run_dir)['halted'] == 'cancelled'


def test_unreleased_start_gate_persists_failed_record_and_notifies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = record(tmp_path, 'return {};')
    value = json.loads(path.read_text())
    value.update(timeout_s=.01, notify_to='parent')
    path.write_text(json.dumps(value))
    (tmp_path / 'artifacts' / 'start').unlink()
    deliveries = []
    from coordinator_core.agent_pipe import bridge
    from types import SimpleNamespace
    monkeypatch.setattr(bridge, 'route', lambda message: deliveries.append(message) or SimpleNamespace(status='queued'))
    result = headless.execute(path, agent_runner=lambda *a, **k: pytest.fail('gate must prevent work'))
    assert result['exit_code'] == 1 and result['state'] == 'exited'
    assert 'start gate' in result['error']
    assert json.loads(path.read_text())['notified_at']
    assert len(deliveries) == 1


@pytest.fixture
def local_worker_root(tmp_path, monkeypatch):
    from coordinator_core.warm import sandboxed_spawn

    monkeypatch.setattr(headless, '_worker_engine_root', lambda: tmp_path)
    monkeypatch.setattr(sandboxed_spawn, 'caller_is_sandboxed', lambda: False)
    from coordinator_core.ops.workflow_fire import backend_preflight

    monkeypatch.setattr(backend_preflight, 'preflight', lambda backend: {'status': 'ok'})


@pytest.mark.parametrize('pin_kind', ['matching', 'foreign', 'relative', 'unstamped'])
def test_worker_root_requires_matching_stamped_absolute_pin(tmp_path, monkeypatch, pin_kind):
    from coordinator_core.session import caller_env
    from coordinator_core.warm import engine_root

    running = tmp_path / 'running'
    running.mkdir()
    foreign = tmp_path / 'foreign'
    foreign.mkdir()
    pin = str(foreign) if pin_kind == 'foreign' else ('running' if pin_kind == 'relative' else str(running))
    monkeypatch.setattr(caller_env, 'effective_caller_env', lambda: {'COORDINATOR_DOOR_ENGINE_ROOT': pin})
    monkeypatch.setattr(engine_root, 'current_engine_clone', lambda: running)
    monkeypatch.setattr(engine_root, 'is_engine_root', lambda path: pin_kind != 'unstamped')
    if pin_kind == 'matching':
        assert headless._worker_engine_root() == running.resolve()
    else:
        with pytest.raises(headless.HeadlessEngineRootUnavailable, match='must match'):
            headless._worker_engine_root()


def test_start_receipt_failure_releases_reserved_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_worker_root) -> None:
    source = tmp_path / 'workflow.mjs'
    source.write_text('export const meta={}; return {};')
    registry = tmp_path / 'registry'
    monkeypatch.setattr(headless.fire, '_resolve_target_repo', lambda *a: str(tmp_path))
    monkeypatch.setattr(headless.fire, '_assert_script_under_repo_root', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_registry_dir', lambda *a: registry)
    monkeypatch.setattr(headless.fire, '_acquire_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_release_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, 'count_live_fires', lambda *a, **k: 0)
    def fail(*a):
        raise OSError('receipt refused')
    monkeypatch.setattr(headless, 'stamp_fire_ownership', fail)
    with pytest.raises(OSError, match='receipt refused'):
        headless.start(str(source))
    records = list(registry.glob('*.json'))
    assert len(records) == 1
    value = json.loads(records[0].read_text())
    assert value['state'] == 'exited' and value['exit_code'] == 1
    assert value['outcome'] == 'failed' and 'receipt refused' in value['error']


@pytest.mark.parametrize('backend', ['codex', 'claude', 'grok', 'agy'])
def test_start_records_the_requested_backend_family(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend, local_worker_root) -> None:
    source = tmp_path / 'workflow.mjs'
    source.write_text('export const meta={}; return {};')
    registry = tmp_path / 'registry'
    monkeypatch.setattr(headless.fire, '_resolve_target_repo', lambda *a: str(tmp_path))
    monkeypatch.setattr(headless.fire, '_assert_script_under_repo_root', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_registry_dir', lambda *a: registry)
    monkeypatch.setattr(headless.fire, '_acquire_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_release_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, 'count_live_fires', lambda *a, **k: 0)
    def stop(*a):
        raise OSError('stop after record')
    monkeypatch.setattr(headless, 'stamp_fire_ownership', stop)
    monkeypatch.setattr(headless.backend_preflight, 'preflight', lambda backend: {'status': 'ok'})
    with pytest.raises(OSError, match='stop after record'):
        headless.start(str(source), backend=backend)
    assert json.loads(next(registry.glob('*.json')).read_text())['backend'] == backend


def _start_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    source = tmp_path / 'workflow.mjs'
    source.write_text('export const meta={}; return {};')
    registry = tmp_path / 'registry'
    monkeypatch.setattr(headless.fire, '_resolve_target_repo', lambda *a: str(tmp_path))
    monkeypatch.setattr(headless.fire, '_assert_script_under_repo_root', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_registry_dir', lambda *a: registry)
    monkeypatch.setattr(headless.fire, '_acquire_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_release_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, 'count_live_fires', lambda *a, **k: 0)
    def stop(*a):
        raise OSError('stop after record')
    monkeypatch.setattr(headless, 'stamp_fire_ownership', stop)
    return source, registry


def test_start_refuses_a_logged_out_codex_before_reserving(tmp_path, monkeypatch, local_worker_root) -> None:
    source, registry = _start_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(headless.backend_preflight, 'preflight', lambda backend: {
        'refused': 'auth_expired', 'backend': backend, 'detail': 'logged out'})
    result = headless.start(str(source), backend='codex')
    assert result == {'refused': 'auth_expired', 'backend': 'codex', 'backend_family': 'codex',
                      'detail': 'logged out'}
    assert not registry.exists() or not list(registry.glob('*.json'))


def test_start_records_backend_family_and_preflight_status_on_pass(tmp_path, monkeypatch, local_worker_root) -> None:
    source, registry = _start_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(headless.backend_preflight, 'preflight', lambda backend: {'status': 'unprobed'})
    with pytest.raises(OSError, match='stop after record'):
        headless.start(str(source), backend='grok')
    value = json.loads(next(registry.glob('*.json')).read_text())
    assert value['backend_family'] == 'grok' and value['preflight'] == 'unprobed'


def test_start_refuses_an_unknown_backend_naming_the_set(tmp_path: Path) -> None:
    source = tmp_path / 'workflow.mjs'
    source.write_text('export const meta={}; return {};')
    with pytest.raises(ValueError, match=r'codex\|claude\|grok\|agy'):
        headless.start(str(source), backend='gemini')


def test_failed_gate_release_reaps_only_its_own_spawned_driver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_worker_root) -> None:
    from types import SimpleNamespace
    source = tmp_path / 'workflow.mjs'
    source.write_text('export const meta={}; return {};')
    registry = tmp_path / 'registry'
    monkeypatch.setattr(headless.fire, '_resolve_target_repo', lambda *a: str(tmp_path))
    monkeypatch.setattr(headless.fire, '_assert_script_under_repo_root', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_registry_dir', lambda *a: registry)
    monkeypatch.setattr(headless.fire, '_acquire_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_release_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, 'count_live_fires', lambda *a, **k: 0)
    monkeypatch.setattr(headless.fire, 'build_fire_env', lambda: {})
    monkeypatch.setattr(headless, 'stamp_fire_ownership', lambda *a: None)
    reaped = []
    child = SimpleNamespace(pid=123, poll=lambda: None, kill=lambda: reaped.append('kill'), wait=lambda: reaped.append('wait'))
    monkeypatch.setattr(headless.subprocess, 'Popen', lambda *a, **k: child)
    touch = Path.touch
    def fail_gate(self, *args, **kwargs):
        if self.name == 'start':
            raise OSError('gate denied')
        return touch(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'touch', fail_gate)
    with pytest.raises(OSError, match='gate denied'):
        headless.start(str(source))
    assert reaped == ['kill', 'wait']
    value = json.loads(next(registry.glob('*.json')).read_text())
    assert value['state'] == 'exited' and value['exit_code'] == 1
    assert 'gate denied' in value['error']

def test_worker_spawn_breaks_away_from_the_callers_job_on_windows() -> None:
    calls = []
    def popen(cmd, **kw):
        calls.append(kw['creationflags'])
        return 'child'
    assert headless._spawn_worker(['x'], cwd='.', env={}, stdout=None, popen=popen, windows=True) == 'child'
    assert calls == [0x08000000 | 0x00000200 | 0x01000000]


def test_worker_spawn_retries_once_without_breakaway_on_oserror() -> None:
    calls = []
    def popen(cmd, **kw):
        calls.append(kw['creationflags'])
        if len(calls) == 1:
            raise OSError('job forbids breakaway')
        return 'child'
    assert headless._spawn_worker(['x'], cwd='.', env={}, stdout=None, popen=popen, windows=True) == 'child'
    assert calls == [0x08000000 | 0x00000200 | 0x01000000, 0x08000000 | 0x00000200]


def test_worker_spawn_second_oserror_and_posix_oserror_propagate() -> None:
    def boom(cmd, **kw):
        raise OSError('no')
    with pytest.raises(OSError):
        headless._spawn_worker(['x'], cwd='.', env={}, stdout=None, popen=boom, windows=True)
    seen = []
    def posix(cmd, **kw):
        seen.append(kw)
        raise OSError('no')
    with pytest.raises(OSError):
        headless._spawn_worker(['x'], cwd='.', env={}, stdout=None, popen=posix, windows=False)
    assert len(seen) == 1 and seen[0]['start_new_session'] is True and 'creationflags' not in seen[0]


@pytest.mark.parametrize("worker_failed", [False, True])
def test_headless_gate_journals_tool_output_and_separates_diagnostics(
    tmp_path: Path, worker_failed: bool,
) -> None:
    path = record(tmp_path, "return await agent('relay gate',{label:'gate',phase:'gate'});")
    output = '{"jsonrpc":"2.0","id":1,"result":{"arm":"m_plus","halt":null}}\n'
    output += "outside-landing walk exceeded 0.300s; open rows dispatch uncredited\n"
    seen = []

    def worker(prompt, options, *, artifact_dir, **kwargs):
        seen.append(prompt)
        artifact_dir.mkdir(parents=True)
        (artifact_dir / "stdout.jsonl").write_text(json.dumps({
            "type": "item.completed",
            "item": {
                "type": "command_execution", "id": "item_0", "exit_code": 0,
                "command": "coordinator-invoke dispatch.ask_gate '{}'",
                "aggregated_output": output,
            },
        }) + "\n", encoding="utf-8")
        if worker_failed:
            raise RuntimeError("gate worker reply invalid")
        return {"arm": "m_plus", "halt": None}

    result = headless.execute(path, agent_runner=worker)
    events = [json.loads(line) for line in Path(result["journal_path"]).read_text().splitlines()]
    gate = next(event for event in events if event["type"] == "gate-command-output")
    assert gate["id"] and gate["tool_item_id"] == "item_0"
    assert gate["exit_code"] == 0 and gate["combined_output"] == output
    assert gate["verified"] is False
    assert "stderr diagnostics do not turn" in seen[0]
    assert result["exit_code"] == int(worker_failed)
    if worker_failed:
        assert "gate worker reply invalid" in result["error"]


SESSION = '11111111-2222-4333-8444-555555555555'
RUN = 'warp-fixture-run'


@pytest.fixture
def owned_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_worker_root):
    """A reserved headless start that stops after the record, with a minted stage and a spying status store."""
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.tui_status import session_status

    source = tmp_path / 'workflow.mjs'
    source.write_text('export const meta={}; return {};')
    registry = tmp_path / 'registry'
    monkeypatch.setattr(headless.fire, '_resolve_target_repo', lambda *a: str(tmp_path))
    monkeypatch.setattr(headless.fire, '_assert_script_under_repo_root', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_registry_dir', lambda *a: registry)
    monkeypatch.setattr(headless.fire, '_acquire_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, '_release_cap_lock', lambda *a: None)
    monkeypatch.setattr(headless.fire, 'count_live_fires', lambda *a, **k: 0)

    def stop(*a):
        raise OSError('stop after record')

    monkeypatch.setattr(headless, 'stamp_fire_ownership', stop)
    ask_contract.write_run_stage_at(ask_contract.record_dir(tmp_path, RUN), 'minted', session_id=SESSION)
    owner = session_status.SessionOwner(SESSION, 'gen-1', None, tmp_path)
    binds: list = []
    real_bind = session_status.SessionStatusStore.bind_run
    monkeypatch.setattr(session_status, 'settings_home', lambda: tmp_path / 'home')

    def spy(self, o, root, run_id, *, fire_id=None):
        binds.append((o, Path(root), run_id, fire_id))
        real_bind(self, o, root, run_id, fire_id=fire_id)

    monkeypatch.setattr(session_status.SessionStatusStore, 'bind_run', spy)

    class Fixture:
        pass

    fx = Fixture()
    fx.tmp, fx.source, fx.registry, fx.owner, fx.binds = tmp_path, source, registry, owner, binds
    fx.stage = lambda: ask_contract.read_run_stage(tmp_path, RUN)
    fx.register = lambda value: monkeypatch.setattr(session_status, 'registered_session_owner', lambda sid: value)
    return fx


def _start(fx, **kw):
    with pytest.raises(OSError, match='stop after record'):
        headless.start(str(fx.source), run_id=RUN, **kw)
    return json.loads(next(fx.registry.glob('*.json')).read_text())


def test_registered_caller_stamps_stage_and_fire_record_and_binds_once(owned_start) -> None:
    fx = owned_start
    fx.register(fx.owner)
    record = _start(fx, caller_session_id=SESSION)
    stage = fx.stage()
    assert record['registration_generation'] == 'gen-1'
    assert (stage['fire_id'], stage['registration_generation']) == (record['fire_id'], 'gen-1')
    assert fx.binds == [(fx.owner, fx.tmp, RUN, record["fire_id"])]


def test_headless_start_keeps_admission_on_failed_reserved_fire(owned_start, monkeypatch):
    from coordinator_core.ops.dispatch_emit import requirements_ledger
    from coordinator_core.tui_status import session_status
    from coordinator_core.warm import breadcrumb

    fx = owned_start
    fx.register(fx.owner)
    monkeypatch.setattr(breadcrumb, 'handover_pending_remaining_secs', lambda: 0)
    monkeypatch.setattr(session_status, 'current_pm_turn', lambda *_: 'turn-1')
    store = session_status.SessionStatusStore()
    generation = store.admit_request(fx.owner, fx.tmp)
    route = {'version': 1, 'session_id': SESSION, 'provider': 'codex'}
    requirements_ledger.start(fx.tmp, RUN, verified_em_route=route, request_generation=generation)
    record = _start(fx, caller_session_id=SESSION)
    assert record['request_generation'] == generation
    assert record['outcome'] == 'failed'
    bound = store.request_binding(SESSION, fx.tmp)
    assert bound['fire_id'] == record['fire_id'] and bound['run_id'] == RUN


def test_preflight_failure_after_reservation_shows_as_that_attempts_terminal_outcome(owned_start) -> None:
    from coordinator_core.tui_status.session_status import SessionStatusStore

    fx = owned_start
    fx.register(fx.owner)
    record = _start(fx, caller_session_id=SESSION)
    assert record['state'] == 'exited' and record['outcome'] == 'failed'
    seen = SessionStatusStore(fx.tmp / 'home' / 'session-status', resolve_owner=lambda sid: fx.owner).read(SESSION).run
    assert (seen.run_id, seen.stage, seen.terminal_outcome, seen.fire_id) == (RUN, 'exited', 'failed', record['fire_id'])


@pytest.mark.parametrize('caller', ['unregistered', 'absent'])
def test_unregistered_or_absent_caller_binds_nothing_but_still_stamps_the_fire(owned_start, caller) -> None:
    fx = owned_start
    fx.register(None)
    record = _start(fx, caller_session_id=SESSION if caller == 'unregistered' else None)
    stage = fx.stage()
    assert 'registration_generation' not in record and 'registration_generation' not in stage
    assert stage['fire_id'] == record['fire_id']
    assert fx.binds == []


def test_status_write_failure_never_fails_the_fire(owned_start, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.tui_status import session_status

    fx = owned_start
    fx.register(fx.owner)

    def boom(*a, **k):
        raise OSError('status store unwritable')

    monkeypatch.setattr(ask_contract, 'stamp_run_fire', boom)
    monkeypatch.setattr(session_status.SessionStatusStore, 'bind_run', boom)
    record = _start(fx, caller_session_id=SESSION)
    assert 'status store unwritable' not in record['error'] and 'stop after record' in record['error']


def test_already_fired_return_never_restamps_or_rebinds(owned_start, monkeypatch: pytest.MonkeyPatch) -> None:
    fx = owned_start
    fx.register(fx.owner)
    before = fx.stage()
    path = fx.registry / 'old.json'
    monkeypatch.setattr(headless.fire, 'reserve_fire',
                        lambda *a, **k: (fx.registry, 'old', path, {'fire_id': 'old', 'already_fired': True}))
    assert headless.start(str(fx.source), run_id=RUN, caller_session_id=SESSION)['already_fired'] is True
    assert fx.stage() == before and fx.binds == []


def test_two_simultaneous_owners_each_read_only_their_own_current_fire(owned_start, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.ops.workflow_fire.session_runs import session_run_status
    from coordinator_core.tui_status import session_status

    fx = owned_start
    other, other_run = '99999999-2222-4333-8444-555555555555', 'warp-other-run'
    owners = {SESSION: fx.owner, other: session_status.SessionOwner(other, 'gen-2', None, fx.tmp)}
    ask_contract.write_run_stage_at(ask_contract.record_dir(fx.tmp, other_run), 'minted', session_id=other)
    monkeypatch.setattr(session_status, 'registered_session_owner', lambda sid: owners.get(sid))
    for sid, run_id in ((SESSION, RUN), (other, other_run)):
        with pytest.raises(OSError, match='stop after record'):
            headless.start(str(fx.source), run_id=run_id, caller_session_id=sid)
    store = session_status.SessionStatusStore(fx.tmp / 'home' / 'session-status', resolve_owner=owners.get)
    seen = {sid: store.read(sid).run for sid in owners}
    assert (seen[SESSION].run_id, seen[other].run_id) == (RUN, other_run)
    assert seen[SESSION].fire_id != seen[other].fire_id
    assert session_run_status(fx.tmp, SESSION, other_run, generation='gen-1') is None
    assert session_run_status(fx.tmp, other, RUN, generation='gen-2') is None


def test_forwarded_start_leaves_stamping_to_the_host(owned_start, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.warm import sandboxed_spawn

    fx = owned_start
    fx.register(fx.owner)
    sent = []
    monkeypatch.setattr(sandboxed_spawn, 'caller_is_sandboxed', lambda: True)
    monkeypatch.setattr(sandboxed_spawn, 'forward_spawn_to_warm', lambda op, params, repo: sent.append(params) or {'forwarded': True})
    before = fx.stage()
    assert headless.start(str(fx.source), cwd=str(fx.tmp), run_id=RUN, caller_session_id=SESSION) == {'forwarded': True}
    assert sent[0]['caller_session_id'] == SESSION and sent[0]['run_id'] == RUN
    assert fx.stage() == before and fx.binds == []


def test_headless_fire_status_reports_exit_one_without_harness_task_or_session_journal(owned_start) -> None:
    fx = owned_start
    fx.register(fx.owner)
    record = _start(fx, caller_session_id=SESSION)
    assert not (fx.tmp / 'coordinator-sessions.jsonl').exists()
    assert 'harness_task_id' not in record
    seen = headless.fire.fire_status(record['fire_id'], str(fx.tmp))
    assert (seen['state'], seen['outcome'], seen['exit_code']) == ('exited', 'failed', 1)


def test_headless_fire_status_stamps_live_reads_without_rewriting_the_record(owned_start, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import notify, op

    root = owned_start.tmp
    path = headless.fire._record_path(headless.fire._registry_dir(str(root)), 'a' * 32)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {'fire_id': path.stem, 'executor': 'headless', 'state': 'running', 'reserved_at': 10.0}
    headless._save(path, record)
    saved = path.read_bytes()
    monkeypatch.setattr(notify, '_headless_owner_live', lambda current: current['state'] == 'running')
    from coordinator_core import locked_write

    def busy_notifier(*args, **kwargs):
        raise locked_write.LockTimeout('notification lock held')

    with monkeypatch.context() as context:
        context.setattr(locked_write, 'held_lock', busy_notifier)
        for observed in (50.0, 70.0):
            context.setattr(headless.fire.time, 'time', lambda: observed)
            reply = op._workflow_fire_status({'fire_id': path.stem}, root)
            assert reply['status_checked_at'] == observed
            assert reply['status_checked_at_iso'] == headless.fire._iso(observed)
            assert path.read_bytes() == saved

    terminal = {**record, 'state': 'exited', 'exit_code': 0, 'outcome': 'clean', 'status_checked_at': 60.0}
    headless._save(path, terminal)
    reply = op._workflow_fire_status({'fire_id': path.stem}, root)
    assert (reply['status_checked_at'], reply['exit_code'], reply['outcome']) == (60.0, 0, 'clean')
    assert headless.fire._read_record(path)['status_checked_at'] == 60.0


def test_known_usage_survives_two_submissions_of_the_same_owner(owned_start, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.tui_status import session_status

    fx = owned_start
    fx.register(fx.owner)
    usage = (session_status.ModelUsage('provider', 'model-a', 7, 3),)
    store = session_status.SessionStatusStore(fx.tmp / 'home' / 'session-status', resolve_owner=lambda sid: fx.owner)
    store.publish(fx.owner, usage=usage)
    second = 'warp-second-run'
    ask_contract.write_run_stage_at(ask_contract.record_dir(fx.tmp, second), 'minted', session_id=SESSION)
    with pytest.raises(OSError, match='stop after record'):
        headless.start(str(fx.source), run_id=RUN, caller_session_id=SESSION)
    assert store.read(SESSION).usage == usage
    with pytest.raises(OSError, match='stop after record'):
        headless.start(str(fx.source), run_id=second, caller_session_id=SESSION)
    final = store.read(SESSION)
    assert final.usage == usage and final.run.run_id == second


def test_headless_terminal_records_persist_the_iso_twin_with_the_epoch(owned_start) -> None:
    fx = owned_start
    fx.register(fx.owner)
    record = _start(fx, caller_session_id=SESSION)
    assert record['state'] == 'exited'
    assert record['status_checked_at_iso'] == headless.fire._iso(record['status_checked_at'])

    path = headless.fire._record_path(fx.registry, 'b' * 32)
    headless._save(path, {'fire_id': path.stem, 'executor': 'headless', 'state': 'exited', 'reserved_at': 10.0,
                          'status_checked_at': 1796334387.247, 'status_checked_at_iso': '2026-12-03T21:28:59+00:00'})
    saved = json.loads(path.read_text())
    assert saved['status_checked_at_iso'] == '2026-12-03T21:46:27+00:00'


def test_fire_status_derives_the_iso_twin_from_the_epoch_for_an_already_persisted_record(owned_start, monkeypatch) -> None:
    root = owned_start.tmp
    monkeypatch.chdir(root)
    path = headless.fire._record_path(headless.fire._registry_dir(str(root)), 'c' * 32)
    path.parent.mkdir(parents=True, exist_ok=True)
    stale = {'fire_id': path.stem, 'executor': 'headless', 'state': 'exited', 'exit_code': 0, 'outcome': 'clean',
             'reserved_at': 1796333339.0, 'ended_at': 1796334387.247, 'status_checked_at': 1796334387.247,
             'status_checked_at_iso': '2026-12-03T21:28:59+00:00', '_annotation_version': headless.fire._ANNOTATION_VERSION}
    path.write_text(json.dumps(stale), encoding='utf-8')
    seen = headless.fire.fire_status(path.stem, str(root))
    assert seen['status_checked_at_iso'] == '2026-12-03T21:46:27+00:00'
    assert seen['status_checked_at_iso'] == headless.fire._iso(seen['status_checked_at'])


def test_workflow_phase_and_terminal_wake_the_bound_codex_owner_without_a_proxy(tmp_path, monkeypatch):
    from threading import Event
    from types import SimpleNamespace
    from coordinator_core.host_hooks import codex_lifecycle
    from coordinator_core.session import host_session_registry
    from coordinator_core.tui_status import session_status

    path = record(tmp_path, "return {};")
    sid = "00000000-0000-4000-8000-000000000002"
    owner = session_status.SessionOwner(sid, "gen", repo_root=tmp_path)
    data = json.loads(path.read_text())
    data.update(state="running", caller_session_id=sid, run_id="run-a", registration_generation=owner.generation)
    path.write_text(json.dumps(data), encoding="utf-8")
    trace = tmp_path / "rollout.jsonl"
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: {"provider":"codex", "transcript_path":str(trace)})
    store = session_status.SessionStatusStore(tmp_path / "status", resolve_owner=lambda sid: owner)
    store.bind_run(owner, tmp_path, "run-a", fire_id="test")
    monkeypatch.setattr(session_status, "SessionStatusStore", lambda: store)
    seen = []
    journal_path = Path(data["journal_path"])
    journal_writers = []
    original_open = type(journal_path).open

    def observe_open(path, mode="r", *args, **kwargs):
        stream = original_open(path, mode, *args, **kwargs)
        if path == journal_path and mode == "a":
            journal_writers.append(stream)
        return stream

    monkeypatch.setattr(type(journal_path), "open", observe_open)
    started, observed, release, followup = Event(), Event(), Event(), Event()

    def refresh(payload, event):
        state = json.loads(path.read_bytes())["state"]
        journal = [json.loads(line) for line in journal_path.read_text().splitlines()]
        latest = headless.journal_phase_event(journal[-1]) or journal[-1]["type"]
        seen.append((payload, event, state, latest))
        if latest == "started":
            started.set()
        elif latest == "review":
            observed.set()
            assert release.wait(2)
        else:
            followup.set()
        return True

    def stdout():
        assert started.wait(1), "title did not refresh before the first phase"
        event = {"type":"event", "event":"phase", "phase":"Review"}
        yield json.dumps(event)
        assert observed.wait(1)
        yield json.dumps({**event, "phase":"Execution"})
        yield json.dumps({"type":"event", "event":"agent-start", "phase":"plan", "label":"research-leg:game-dev/G1"})
        release.set()
        assert followup.wait(2)
        yield json.dumps({"type":"result", "result":{}})

    monkeypatch.setattr(codex_lifecycle, "refresh_status_warm", refresh)
    monkeypatch.setattr(codex_lifecycle, "refresh_status_detached", lambda *a: pytest.fail("spawned a status proxy"))
    monkeypatch.setattr(headless.subprocess, "Popen",
                        lambda *a, **k: SimpleNamespace(pid=10, stdout=stdout(), wait=lambda:0, poll=lambda:0))
    assert headless.execute(path, terminal_runner=lambda *args: None)["outcome"] == "clean"
    payload = {"session_id":sid,"cwd":str(tmp_path),"transcript_path":str(trace)}
    assert seen == [(payload,"WorkflowProgress","running","started"),
                    (payload,"WorkflowProgress","running","review"),
                    (payload,"WorkflowProgress","running","research-leg"),
                    (payload,"WorkflowProgress","exited","completed")]
    assert len(journal_writers) == 1 and journal_writers[0].closed
    store.bind_run(owner, tmp_path, "run-a", fire_id="another-fire")
    headless._refresh_owner_workflow(data)
    assert len(seen) == 4


def test_workflow_phase_refreshes_while_every_agent_slot_is_busy(tmp_path, monkeypatch):
    from io import StringIO
    from threading import Barrier, Event
    from types import SimpleNamespace

    path = record(tmp_path, "return {};")
    entered, release, refreshed = Barrier(9), Event(), Event()
    seen = []

    def worker(*args, **kwargs):
        entered.wait(timeout=3)
        assert release.wait(3)
        return {}

    def refresh(current, remaining_s=None):
        if current.get("state") != "exited":
            seen.append(not release.is_set())
            refreshed.set()

    def stdout():
        for i in range(8):
            yield json.dumps({"type": "agent", "id": i, "prompt": "fixture", "options": {}})
        entered.wait(timeout=3)
        try:
            yield json.dumps({"type": "event", "event": "phase", "phase": "Review"})
            assert refreshed.wait(1), "title refresh waited for an agent slot"
        finally:
            release.set()
        yield json.dumps({"type": "result", "result": {}})

    monkeypatch.setattr(headless, "_refresh_owner_workflow", refresh)
    monkeypatch.setattr(headless.subprocess, "Popen", lambda *a, **k: SimpleNamespace(
        pid=10, stdin=StringIO(), stdout=stdout(), wait=lambda: 0,
        poll=lambda: 0 if release.is_set() else None, kill=release.set,
    ))
    outcome = headless.execute(path, agent_runner=worker, terminal_runner=lambda *args: None)
    assert outcome["outcome"] == "clean", outcome.get("error")
    assert seen == [True]


def _owned_record(**extra) -> dict:
    return {'fire_id': 'f1', 'executor': 'headless', 'caller_session_id': 'sess-1',
            'registration_generation': 'gen-1', 'run_id': 'run-1', 'state': 'running', 'started_at': 1.0, **extra}


def test_save_record_indexes_the_owner_entry(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import fire_owner_index

    monkeypatch.setattr(fire_owner_index, 'supports_coverage', lambda: True)
    registry = tmp_path / 'registry'
    registry.mkdir()
    headless._save_record(registry / 'f1.json', _owned_record())
    assert json.loads((registry / 'f1.json').read_text(encoding='utf-8'))['fire_id'] == 'f1'
    assert fire_owner_index.list_owner_fires(registry, 'sess-1', 'gen-1') == ['f1']


def test_save_record_without_coverage_writes_the_receipt_only(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.ops.workflow_fire import fire_owner_index

    monkeypatch.setattr(fire_owner_index, 'supports_coverage', lambda: False)
    registry = tmp_path / 'registry'
    registry.mkdir()
    headless._save_record(registry / 'f1.json', _owned_record())
    assert json.loads((registry / 'f1.json').read_text(encoding='utf-8'))['fire_id'] == 'f1'
    assert fire_owner_index.list_owner_fires(registry, 'sess-1', 'gen-1') == []


def test_save_of_an_artifact_creates_no_owners_entry(tmp_path: Path) -> None:
    headless._save(tmp_path / 'consumed.json', _owned_record())
    assert (tmp_path / 'consumed.json').is_file()
    assert not (tmp_path / 'owners').is_dir()


def _bound_owner(tmp_path, monkeypatch, run_status=None):
    from types import SimpleNamespace
    from coordinator_core.host_hooks import codex_lifecycle
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun
    from coordinator_core.session import host_session_registry
    from coordinator_core.tui_status import session_status

    path = record(tmp_path, "return {};")
    data = json.loads(path.read_text())
    data.update(state="running", caller_session_id="00000000-0000-4000-8000-000000000003", run_id="run-a",
                registration_generation="gen")
    path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setattr(host_session_registry, "lookup", lambda sid: {"provider": "codex"})
    run = run_status or SessionRun("run-a", "running", fire_id="test")
    monkeypatch.setattr(session_status.SessionStatusStore, "read", lambda self, s: SimpleNamespace(
        owner=SimpleNamespace(generation="gen"), run=run))
    monkeypatch.setattr(codex_lifecycle, "refresh_status_detached", lambda *a: pytest.fail("spawned a status proxy"))
    monkeypatch.setattr(headless.subprocess, "Popen", lambda *a, **k: pytest.fail("spawned a process"))
    monkeypatch.setattr(headless, "OWNER_REDIAL_WAIT_S", 0.0)
    return path, data


def _marker(data):
    return Path(data["journal_path"]).parent / headless.OWNER_REFRESH_FILE


def test_refused_owner_refresh_is_a_distinct_visible_state_with_evidence(tmp_path, monkeypatch):
    from coordinator_core.host_hooks import codex_lifecycle
    from coordinator_core.ops.workflow_fire import session_runs

    path, data = _bound_owner(tmp_path, monkeypatch)
    monkeypatch.setattr(codex_lifecycle, "refresh_status_warm", lambda payload, event: False)
    evidence = headless._refresh_owner_workflow(data)
    assert evidence["state"] == headless.OWNER_REFRESH_FAILED and evidence["event"] == "WorkflowProgress"
    assert json.loads(_marker(data).read_text())["state"] == "refresh_failed"
    registry = tmp_path / "registry"
    fire_dir = registry / "headless" / "test"
    fire_dir.mkdir(parents=True)
    (fire_dir / headless.OWNER_REFRESH_FILE).write_bytes(_marker(data).read_bytes())
    projected = session_runs._project_fire(registry, {**data, "fire_id": "test"}, {})
    assert projected.stage == "refresh_failed"
    assert session_runs._project_fire(registry, {**data, "state": "exited", "outcome": "clean", "exit_code": 0}, {}).stage == "exited"


def test_timed_out_owner_refresh_is_recorded_like_a_refusal(tmp_path, monkeypatch):
    import time
    from coordinator_core.host_hooks import codex_lifecycle
    from coordinator_core.warm import client

    path, data = _bound_owner(tmp_path, monkeypatch)
    monkeypatch.setattr(codex_lifecycle, "WARM_DIAL_BUDGET_SECS", 0.05)
    monkeypatch.setattr(client, "try_warm_dispatch_no_spawn", lambda *a, **k: time.sleep(0.5))
    evidence = headless._refresh_owner_workflow(data)
    assert evidence["state"] == headless.OWNER_REFRESH_FAILED
    assert _marker(data).exists()


def test_acknowledged_refresh_clears_a_prior_failed_marker(tmp_path, monkeypatch):
    from coordinator_core.host_hooks import codex_lifecycle

    path, data = _bound_owner(tmp_path, monkeypatch)
    _marker(data).write_text(json.dumps({"state": "refresh_failed"}), encoding="utf-8")
    seen = []
    monkeypatch.setattr(codex_lifecycle, "refresh_status_warm",
                        lambda payload, event: seen.append(_marker(data).exists()) or True)
    assert headless._refresh_owner_workflow(data) == {"state": "ok"}
    assert seen == [False] and not _marker(data).exists()


def test_owner_refresh_redials_once_after_the_server_vanished_and_clears_the_marker(tmp_path, monkeypatch):
    from coordinator_core.host_hooks import codex_lifecycle

    path, data = _bound_owner(tmp_path, monkeypatch)
    monkeypatch.setattr(headless, "OWNER_REDIAL_WAIT_S", 0.01)
    _marker(data).write_text(json.dumps({"state": "refresh_failed"}), encoding="utf-8")
    answers = iter([False, True])
    calls = []
    monkeypatch.setattr(codex_lifecycle, "refresh_status_warm", lambda payload, event: calls.append(1) or next(answers))
    assert headless._refresh_owner_workflow(data) == {"state": "ok"}
    assert len(calls) == 2 and not _marker(data).exists()
    assert json.loads(path.read_text())["state"] == "running"


def test_owner_refresh_redial_is_bounded_to_one_and_skipped_without_fire_time(tmp_path, monkeypatch):
    from coordinator_core.host_hooks import codex_lifecycle

    path, data = _bound_owner(tmp_path, monkeypatch)
    monkeypatch.setattr(headless, "OWNER_REDIAL_WAIT_S", 0.01)
    calls = []
    monkeypatch.setattr(codex_lifecycle, "refresh_status_warm", lambda payload, event: calls.append(1) or False)
    assert headless._refresh_owner_workflow(data)["state"] == headless.OWNER_REFRESH_FAILED
    assert len(calls) == 2 and _marker(data).exists()
    calls.clear()
    assert headless._refresh_owner_workflow(data, 0.0)["state"] == headless.OWNER_REFRESH_FAILED
    assert len(calls) == 1


def test_stale_binding_skip_is_not_a_failed_refresh(tmp_path, monkeypatch):
    from coordinator_core.host_hooks import codex_lifecycle
    from coordinator_core.ops.workflow_fire.session_runs import SessionRun

    path, data = _bound_owner(tmp_path, monkeypatch, SessionRun("run-b", "running", fire_id="test"))
    monkeypatch.setattr(codex_lifecycle, "refresh_status_warm", lambda *a: pytest.fail("woke a stale binding"))
    assert headless._refresh_owner_workflow(data) is None
    assert not _marker(data).exists()


def test_terminal_refresh_failure_lands_on_the_fire_record(tmp_path, monkeypatch):
    from coordinator_core.host_hooks import codex_lifecycle

    path, data = _bound_owner(tmp_path, monkeypatch)
    monkeypatch.setattr(codex_lifecycle, "refresh_status_warm", lambda payload, event: False)
    headless._refresh_owner_terminal(path, data)
    saved = json.loads(path.read_text())
    assert saved["owner_refresh"]["state"] == "refresh_failed" and saved["owner_refresh"]["reason"]


@pytest.mark.xfail(strict=True, reason="mechanism (a) budget-too-tight: a warm engine that answers after "
                   "WARM_DIAL_BUDGET_SECS reads as refresh_failed on the headless path; C2 owns the fix")
def test_codex_owner_refresh_survives_a_warm_engine_slower_than_the_hook_budget(tmp_path, monkeypatch):
    import time
    from coordinator_core.warm import client

    path, data = _bound_owner(tmp_path, monkeypatch)

    def slow_answer(*args, **kwargs):
        time.sleep(0.4)
        return {"jsonrpc": "2.0", "id": 1, "result": {"accepted": True}}

    monkeypatch.setattr(client, "try_warm_dispatch_no_spawn", slow_answer)
    assert headless._refresh_owner_workflow(data) == {"state": "ok"}
    assert not _marker(data).exists()


@pytest.mark.xfail(strict=True, reason="mechanism (a) warm-engine-absent: no warm server answers (the client "
                   "returns None) and the headless path marks refresh_failed with no other route; C2 owns the fix")
def test_codex_owner_refresh_with_no_warm_engine_does_not_mark_the_fire_failed(tmp_path, monkeypatch):
    from coordinator_core.warm import client

    path, data = _bound_owner(tmp_path, monkeypatch)
    monkeypatch.setattr(client, "try_warm_dispatch_no_spawn", lambda *a, **k: None)
    assert headless._refresh_owner_workflow(data) == {"state": "ok"}
    assert not _marker(data).exists()


def test_codex_owner_refresh_inside_the_budget_is_ok_with_the_real_warm_wrapper(tmp_path, monkeypatch):
    from coordinator_core.warm import client

    path, data = _bound_owner(tmp_path, monkeypatch)
    monkeypatch.setattr(client, "try_warm_dispatch_no_spawn",
                        lambda *a, **k: {"jsonrpc": "2.0", "id": 1, "result": {"accepted": True}})
    assert headless._refresh_owner_workflow(data) == {"state": "ok"}
    assert not _marker(data).exists()


def _warm_route_stubs(monkeypatch, replies, missed):
    from coordinator_core.warm import client, skew

    calls = []
    monkeypatch.setattr(client, 'is_warm_enabled', lambda: True)
    monkeypatch.setattr(skew, 'compute_client_token', lambda root: 'tok')
    monkeypatch.setattr(client, 'try_warm_dispatch_no_spawn',
                        lambda msg, read_deadline_secs=None: calls.append(1) or next(replies))
    monkeypatch.setattr(client, 'spawn_wanted', lambda: missed)
    monkeypatch.setattr(headless, 'OWNER_REDIAL_WAIT_S', 0.01)
    return calls


def test_warm_reply_redials_once_after_the_server_vanished(tmp_path, monkeypatch):
    calls = _warm_route_stubs(monkeypatch, iter([None, {'result': 1}]), True)
    assert headless._warm_reply('x.op', {}, str(tmp_path), tmp_path, 5.0) == {'result': 1}
    assert len(calls) == 2
    assert json.loads((tmp_path / 'warm_route.json').read_text())['route'] == 'warm'


def test_warm_reply_redial_is_one_and_only_for_a_missing_server(tmp_path, monkeypatch):
    calls = _warm_route_stubs(monkeypatch, iter([None, None, None]), True)
    assert headless._warm_reply('x.op', {}, str(tmp_path), tmp_path, 5.0) is None
    assert len(calls) == 2
    calls = _warm_route_stubs(monkeypatch, iter([None, None]), False)
    assert headless._warm_reply('x.op', {}, str(tmp_path), tmp_path, 5.0) is None
    assert len(calls) == 1
    calls = _warm_route_stubs(monkeypatch, iter([None, None]), True)
    assert headless._warm_reply('x.op', {}, str(tmp_path), tmp_path, 0.0) is None
    assert len(calls) == 1


def test_named_start_fire_records_the_minted_run_id(owned_start, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    script = owned_start.tmp / f'{RUN}.workflow.mjs'
    script.write_text('export const meta={}; return {};')
    seen: list = []
    monkeypatch.setattr(run_token, 'admits', lambda repo, run, token, path: seen.append((run, token)) or True)
    with pytest.raises(OSError, match='stop after record'):
        headless.start(str(script), args={'repoRoot': str(owned_start.tmp), 'runToken': 'a' * 32})
    record = json.loads(next(owned_start.registry.glob('*.json')).read_text())
    assert record['run_id'] == RUN and seen == [(RUN, 'a' * 32)]


def test_named_start_fire_without_an_admitted_token_stays_unbound(owned_start, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    script = owned_start.tmp / f'{RUN}.workflow.mjs'
    script.write_text('export const meta={}; return {};')
    monkeypatch.setattr(run_token, 'admits', lambda *a: False)
    with pytest.raises(OSError, match='stop after record'):
        headless.start(str(script), args={'runToken': 'a' * 32})
    assert json.loads(next(owned_start.registry.glob('*.json')).read_text()).get('run_id') is None


def _gate_record(tmp_path: Path, run_id=None) -> dict:
    return {'run_id': run_id, 'fire_id': 'f1', 'script_path': 's', 'script_sha256': 'h',
            'backend': 'claude', 'repo_root': str(tmp_path)}


class _Reached(Exception):
    pass


def test_host_gate_binds_an_unbound_record_to_a_live_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    monkeypatch.setattr(run_token, 'is_live', lambda repo, run: run == RUN)
    monkeypatch.setattr(headless, '_invoke_source', lambda *a, **k: (_ for _ in ()).throw(_Reached()))
    record = _gate_record(tmp_path)
    with pytest.raises(_Reached):
        headless._host_gate({'run_id': RUN, 'require_live_token': True}, record, tmp_path, 5)
    assert record['run_id'] == RUN


def test_host_gate_still_refuses_non_live_mismatched_or_untokened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import run_token

    monkeypatch.setattr(run_token, 'is_live', lambda repo, run: False)
    monkeypatch.setattr(headless, '_invoke_source', lambda *a, **k: (_ for _ in ()).throw(_Reached()))
    with pytest.raises(ValueError, match='current live run'):
        headless._host_gate({'run_id': RUN, 'require_live_token': True}, _gate_record(tmp_path), tmp_path, 5)
    monkeypatch.setattr(run_token, 'is_live', lambda repo, run: True)
    with pytest.raises(ValueError, match='current live run'):
        headless._host_gate({'run_id': 'other', 'require_live_token': True}, _gate_record(tmp_path, RUN), tmp_path, 5)
    with pytest.raises(ValueError, match='current live run'):
        headless._host_gate({'run_id': RUN}, _gate_record(tmp_path), tmp_path, 5)
