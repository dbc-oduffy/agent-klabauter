"""The headless driver stamps each run step on run-stage.json from its own event loop."""

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract
from coordinator_core.ops.workflow_fire import headless

pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node unavailable')

OLD = '2020-01-01T00:00:00Z'
FULL_RUN = (
    "phase('Execute'); await agent('w',{label:'work:C1'}); phase('Verify');"
    " await engineOp('verify.host_test_leg',{}); await agent('v',{label:'verify'});"
    " await agent('c',{label:'commit'}); return {};"
)


def _run_dir(tmp_path: Path) -> Path:
    directory = tmp_path / 'state' / 'warp' / 'r1'
    directory.mkdir(parents=True)
    ask_contract.write_run_stage_at(directory, 'staged', now=OLD)
    return directory


def _fire(tmp_path: Path, script: str) -> Path:
    source = tmp_path / 'run.mjs'
    source.write_text('export const meta={};\n' + script, encoding='utf-8')
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    (artifacts / 'start').touch()
    path = tmp_path / 'record.json'
    path.write_text(json.dumps({
        'fire_id': 'test', 'run_id': 'r1', 'script_path': str(source),
        'script_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'repo_root': str(tmp_path), 'artifact_dir': str(artifacts), 'backend': 'claude',
        'journal_path': str(artifacts / 'journal.jsonl'), 'timeout_s': 30}), encoding='utf-8')
    return path


def _stage(directory: Path) -> dict:
    return json.loads((directory / 'run-stage.json').read_text(encoding='utf-8'))


def _worker(prompt, options, **kwargs):
    return {'done': prompt}


@pytest.fixture
def test_leg(monkeypatch):
    monkeypatch.setattr(headless, '_verify_test_leg', lambda *a, **k: {'ok': True})


def test_full_run_records_each_step_in_order(tmp_path, monkeypatch, test_leg):
    directory = _run_dir(tmp_path)
    path = _fire(tmp_path, FULL_RUN)
    seen = []
    real = ask_contract.stamp_agent_dispatch_at

    def spy(record_path, phase=''):
        wrote = real(record_path, phase)
        current = _stage(Path(record_path)).get('phase')
        if not seen or seen[-1] != current:
            seen.append(current)
        return wrote

    monkeypatch.setattr(ask_contract, 'stamp_agent_dispatch_at', spy)
    spawned = []
    real_popen = subprocess.Popen

    class CountingPopen(real_popen):
        def __init__(self, *args, **kwargs):
            spawned.append(args[0])
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(subprocess, 'Popen', CountingPopen)

    result = headless.execute(path, agent_runner=_worker)

    assert result['exit_code'] == 0, result.get('error')
    assert seen == ['executing', 'verifying', 'testing', 'verifying', 'committing']
    assert _stage(directory)['stage'] == 'staged'
    assert _stage(directory)['last_activity_at'] > OLD
    assert len(spawned) == 1 and 'runtime.mjs' in spawned[0][1]


@pytest.mark.parametrize('operation', ['dispatch.land_run', 'dispatch.terminal_commit'])
def test_terminal_action_records_committing_before_it_is_invoked(tmp_path, monkeypatch, operation):
    directory = _run_dir(tmp_path)
    path = _fire(tmp_path, f"return {{next_action:{{op:'{operation}',params:{{run_id:'r1'}}}}}};")
    seen = []

    def invoke(op, params, repo, artifacts, timeout, **kwargs):
        seen.append((op, _stage(directory).get('phase')))
        return {'committed': True, 'sha': 'abc'}

    monkeypatch.setattr(headless, '_invoke_source', invoke)

    result = headless.execute(path)

    assert result['exit_code'] == 0, result.get('error')
    assert seen == [(operation, 'committing')]


@pytest.mark.parametrize('operation', [
    'dispatch.emit', 'gate.host_run', 'dispatch.ask_stage', 'dispatch.host_land_run', 'dispatch.land_run',
    'dispatch.terminal_commit',
])
def test_every_stage_writer_op_holds_off_stamps(operation):
    assert headless._writes_run_stage({'type': 'invoke', 'op': operation})


def test_no_step_is_stamped_while_a_stage_writer_is_in_flight(tmp_path, monkeypatch):
    _run_dir(tmp_path)
    path = _fire(tmp_path, "await Promise.all([agent('c',{label:'commit'}), agent('w',{label:'work:C1'})]); return {};")
    stamped = []
    monkeypatch.setattr(headless, '_stamp_run_step', lambda record, event: stamped.append(headless._event_step(event)))

    def worker(prompt, options, **kwargs):
        if prompt == 'c':
            time.sleep(0.5)  # hold the commit agent while the driver reads the work event
        return {}

    result = headless.execute(path, agent_runner=worker)

    assert result['exit_code'] == 0, result.get('error')
    assert stamped == ['committing']


@pytest.mark.parametrize('script', [
    "await agent('w',{label:'work:C1'}); return {};",
    "await agent('c',{label:'commit'}); return {};",
    "await Promise.all([agent('c',{label:'commit'}), agent('w',{label:'work:C1'})]); return {};",
])
def test_reply_touch_waits_for_stage_writers(tmp_path, monkeypatch, script):
    _run_dir(tmp_path)
    path = _fire(tmp_path, script)
    in_flight = []
    during_commit = []
    real = headless._touch_run_step

    def touch(record):
        during_commit.append(bool(in_flight))
        real(record)

    def worker(prompt, options, **kwargs):
        if prompt != 'c':
            return {}
        in_flight.append(prompt)
        if 'work:C1' in script:
            time.sleep(0.5)  # hold the commit agent while the work agent replies
        in_flight.pop()
        return {}

    monkeypatch.setattr(headless, '_touch_run_step', touch)

    result = headless.execute(path, agent_runner=worker)

    assert result['exit_code'] == 0, result.get('error')
    assert during_commit == [False]


@pytest.mark.parametrize('broken', ['absent', 'unwritable'])
def test_stage_record_trouble_never_fails_the_run(tmp_path, monkeypatch, test_leg, broken):
    if broken == 'unwritable':
        _run_dir(tmp_path)

        def refuse(*args, **kwargs):
            raise OSError('read-only')

        monkeypatch.setattr(ask_contract, 'atomic_write_bytes', refuse)
    path = _fire(tmp_path, FULL_RUN)

    result = headless.execute(path, agent_runner=_worker)

    assert result['exit_code'] == 0, result.get('error')


def test_the_emitted_root_run_is_stamped_over_the_fires_own_run(tmp_path):
    record = {'repo_root': str(tmp_path), 'run_id': 'own', 'emitted_root': {'run_id': 'r1'}}

    assert headless._run_record_dir(record) == ask_contract.record_dir(tmp_path, 'r1')


def test_host_root_start_binds_the_emitted_run_to_the_fire(tmp_path, monkeypatch):
    directory = _run_dir(tmp_path)
    script = tmp_path / 'root.mjs'
    script.write_text('export const meta={};\n', encoding='utf-8')
    sha = hashlib.sha256(script.read_bytes()).hexdigest()
    root = {'script_path': str(script), 'run_id': 'r1', 'script_sha256': sha}
    monkeypatch.setattr(headless, '_emitted_host_root', lambda result, record: root)
    monkeypatch.setattr(headless, 'publish_host_fire', lambda *a: None)
    monkeypatch.setattr(headless, 'read_host_fire', lambda *a: {'fire_id': 'test', 'script_sha256': sha})

    headless._start_host_root({'fire_id': 'test', 'repo_root': str(tmp_path), 'registration_generation': 'g1'},
                              root, str(script), lambda **k: None)

    stage = _stage(directory)
    assert (stage['fire_id'], stage['registration_generation']) == ('test', 'g1')
