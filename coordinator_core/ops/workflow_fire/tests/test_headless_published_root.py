"""A headless fire's worker runs from the published stamped engine root, never the caller checkout."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core.install.engine_root_for_install import InstallEngineRoot
from coordinator_core.ops.workflow_fire import headless


def _isolate(tmp_path, monkeypatch, resolved):
    monkeypatch.delenv('COORDINATOR_DOOR_ENGINE_ROOT', raising=False)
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
    monkeypatch.setattr(headless.backend_preflight, 'preflight', lambda backend: {'status': 'ok'})
    monkeypatch.setattr(headless.shutil, 'which', lambda name: '/usr/bin/node')
    monkeypatch.setattr('coordinator_core.install.engine_root_for_install.resolve_engine_root_for_install',
                        lambda: resolved)
    return source, registry


def test_explicit_worker_pin_uses_running_stamped_root(tmp_path, monkeypatch):
    from coordinator_core.warm import engine_root

    pin = tmp_path / "pinned"
    monkeypatch.setenv("COORDINATOR_DOOR_ENGINE_ROOT", str(pin))
    monkeypatch.setattr(engine_root, "current_engine_clone", lambda: pin)
    stamp = pin / "coordinator_core" / "_engine_stamp"
    stamp.parent.mkdir(parents=True)
    with pytest.raises(headless.HeadlessEngineRootUnavailable, match="running stamped"):
        headless._worker_engine_root()
    stamp.write_text("published", encoding="utf-8")
    assert headless._worker_engine_root() == pin.resolve()
    monkeypatch.setattr(engine_root, "current_engine_clone", lambda: tmp_path / "registered")
    with pytest.raises(headless.HeadlessEngineRootUnavailable, match="running stamped"):
        headless._worker_engine_root()


@pytest.mark.parametrize("explicit_pin", [False, True])
def test_worker_spawns_from_the_published_root(tmp_path, monkeypatch, explicit_pin):
    root = tmp_path / 'published'
    source, registry = _isolate(tmp_path, monkeypatch, InstallEngineRoot('published', root, None))
    if explicit_pin:
        from coordinator_core.warm import engine_root

        root = tmp_path / "pinned"
        stamp = root / "coordinator_core" / "_engine_stamp"
        stamp.parent.mkdir(parents=True)
        stamp.write_text("published", encoding="utf-8")
        monkeypatch.setenv("COORDINATOR_DOOR_ENGINE_ROOT", str(root))
        monkeypatch.setattr(engine_root, "current_engine_clone", lambda: root)
    spawned = {}

    def popen(command, **kwargs):
        spawned.update(command=command, env=kwargs['env'])
        return SimpleNamespace(pid=123, poll=lambda: None, kill=lambda: None, wait=lambda: 0)

    monkeypatch.setattr(headless.subprocess, 'Popen', popen)
    record = headless.start(str(source))
    assert spawned['env']['PYTHONPATH'].split(headless.os.pathsep)[0] == str(root)
    assert record['engine_root'] == str(root)
    command = spawned['command']
    assert '-P' in command and command.index('-P') < command.index('-m')
    assert record['command'] == command
    assert json.loads(next(registry.glob('*.json')).read_text())['engine_root'] == str(root)


def test_no_published_root_is_a_typed_refusal_before_any_reservation(tmp_path, monkeypatch):
    source, registry = _isolate(tmp_path, monkeypatch, InstallEngineRoot('none', None, 'machine-local set repos.agent_klabauter X'))

    def popen(*a, **k):
        raise AssertionError('worker must not spawn')

    monkeypatch.setattr(headless.subprocess, 'Popen', popen)
    with pytest.raises(headless.HeadlessEngineRootUnavailable, match=r'repos\.agent_klabauter') as caught:
        headless.start(str(source))
    assert isinstance(caught.value, RuntimeError)
    assert not registry.exists() or not list(registry.glob('*.json'))


def test_private_engine_worker_keeps_the_source_tree_root(tmp_path, monkeypatch):
    def forbidden():
        raise AssertionError('private engine must not resolve the published root')

    source, registry = _isolate(tmp_path, monkeypatch, None)
    monkeypatch.setattr('coordinator_core.install.engine_root_for_install.resolve_engine_root_for_install', forbidden)
    spec = {'door_image': 'd', 'door_provenance': 'p', 'shared_engine_root': 's'}
    monkeypatch.setattr(headless, 'validate_private_engine_config', lambda *a, **k: spec)
    monkeypatch.setattr(headless, '_private_source_sha', lambda: 'a' * 40)
    monkeypatch.setattr('coordinator_core.ops.workflow_fire.finalizer.snapshot_contract', lambda *a: {})
    spawned = {}

    def popen(command, **kwargs):
        spawned.update(command=command, env=kwargs['env'])
        return SimpleNamespace(pid=123, poll=lambda: None, kill=lambda: None, wait=lambda: 0)

    monkeypatch.setattr(headless.subprocess, 'Popen', popen)
    tree = Path(headless.__file__).resolve().parents[3]
    record = headless.start(str(source), private_engine={'x': 1})
    assert record['engine_root'] == str(tree)
    assert spawned['env']['PYTHONPATH'].split(headless.os.pathsep)[0] == str(tree)


def _warm_context(tmp_path, monkeypatch, *, caller_pin, executing, registry_root):
    """Warm server: os.environ carries no pin; the pin rides the request's caller env."""
    from coordinator_core.session.caller_env import bind_caller_env
    from coordinator_core.warm import engine_root

    monkeypatch.delenv('COORDINATOR_DOOR_ENGINE_ROOT', raising=False)
    monkeypatch.setattr(engine_root, 'current_engine_clone', lambda: executing)
    monkeypatch.setattr('coordinator_core.install.engine_root_for_install.resolve_engine_root_for_install',
                        lambda: InstallEngineRoot('published', registry_root, None))
    env = {'COORDINATOR_DOOR_ENGINE_ROOT': str(caller_pin)} if caller_pin else {}
    return bind_caller_env(env)


def _stamped(path):
    stamp = path / 'coordinator_core' / '_engine_stamp'
    stamp.parent.mkdir(parents=True)
    stamp.write_text('sha:x\n', encoding='utf-8')
    return path


def test_warm_caller_pin_equal_to_executing_engine_is_used(tmp_path, monkeypatch):
    pinned, registry = _stamped(tmp_path / 'pinned'), tmp_path / 'registry'
    with _warm_context(tmp_path, monkeypatch, caller_pin=pinned, executing=pinned, registry_root=registry):
        assert headless._worker_engine_root() == pinned.resolve()


def test_warm_caller_pin_not_executing_engine_fails_loud(tmp_path, monkeypatch):
    pinned, other = _stamped(tmp_path / 'pinned'), _stamped(tmp_path / 'installed')
    with _warm_context(tmp_path, monkeypatch, caller_pin=pinned, executing=other, registry_root=other):
        with pytest.raises(headless.HeadlessEngineRootUnavailable, match='running stamped'):
            headless._worker_engine_root()


def test_warm_no_pin_anywhere_uses_registry(tmp_path, monkeypatch):
    registry = tmp_path / 'registry'
    with _warm_context(tmp_path, monkeypatch, caller_pin=None, executing=tmp_path / 'x', registry_root=registry):
        assert headless._worker_engine_root() == registry


@pytest.fixture(params=['defer', 'verified-route'])
def direct_start(tmp_path, monkeypatch, request):
    from coordinator_core.hooks.submit_engine_ask import write_direct_start_script
    from coordinator_core.ops.dispatch_emit import run_token

    run_id = 'ask-20261214T114235-123456'
    caller = 'test-em'
    rel = f'scratch/warp/{run_id}.workflow.mjs'
    script = tmp_path / rel
    script.parent.mkdir(parents=True)
    script.write_bytes(b'export const meta = {}; return {resumed: true};')
    sha = hashlib.sha256(script.read_bytes()).hexdigest()
    receipt = script.with_name(script.name + '.emitted.json')
    receipt.write_text(json.dumps({'session_id': caller, 'sha256': sha}), encoding='utf-8')
    monkeypatch.setattr(run_token, 'escrowed', lambda repo, run: 'fixture-token')
    monkeypatch.setattr(run_token, 'admits', lambda repo, run, token, path: (
        repo == tmp_path.resolve() and run == run_id and token == 'fixture-token'
        and Path(path) == script.resolve()))
    if request.param == 'verified-route':
        from coordinator_core.ops.dispatch_emit import requirements_ledger as ledger

        run_file = ledger.run_dir(tmp_path, run_id) / ledger.RUN_FILE
        run_file.parent.mkdir(parents=True)
        run_file.write_text(json.dumps({'run_id': run_id, ledger.VERIFIED_EM_ROUTE: {
            'version': 1, 'session_id': caller, 'provider': 'codex'}}), encoding='utf-8')
    launcher = write_direct_start_script(tmp_path, run_id, rel,
                                         {'repoRoot': tmp_path.as_posix(), 'runToken': 'fixture-token'})
    assert launcher.name.startswith(f'{run_id}.start-' if request.param == 'verified-route' else 'defer-')
    record = {'fire_id': 'fire', 'repo_root': str(tmp_path), 'run_id': run_id, 'caller_session_id': caller,
              'script_path': str(launcher), 'script_sha256': hashlib.sha256(launcher.read_bytes()).hexdigest()}
    return record, script, receipt, sha


@pytest.mark.parametrize('mode', ['resume', 'emit'])
@pytest.mark.parametrize('issue', [None, 'missing', 'caller', 'changed', 'path', 'repeat'])
def test_host_root_receipt(direct_start, monkeypatch, mode, issue):
    record, script, receipt, sha = direct_start
    root = headless._emitted_host_root({'path': str(script), 'run_id': record['run_id'], 'sha256': sha}, record) if mode == 'emit' else None
    if issue == 'missing':
        receipt.unlink()
    elif issue == 'caller':
        record['caller_session_id'] = 'different-em'
    elif issue == 'changed':
        script.write_bytes(b'changed')
    elif issue == 'repeat':
        record['emitted_root'] = {'run_id': record['run_id']}
    path = record['script_path'] if issue == 'path' else str(script)
    monkeypatch.setattr('coordinator_core.ops.dispatch_emit.run_token.minted_at', lambda *a: 42)
    committed = []

    def checkpoint(*, emitted_root):
        committed.append(emitted_root)
        record['emitted_root'] = emitted_root

    if issue:
        with pytest.raises((ValueError, FileNotFoundError)):
            headless._start_host_root(record, root, path, checkpoint)
        assert not committed
    else:
        reply = headless._start_host_root(record, root, path, checkpoint)
        assert reply['script_sha256'] == sha
        assert reply['source'] == script.read_text(encoding='utf-8')
        assert len(committed) == 1
        from coordinator_core.ops.workflow_fire.receipt import read_host_fire
        assert read_host_fire(Path(record['repo_root']), script)['fire_id'] == record['fire_id']


def test_a_launcher_named_for_another_run_is_refused(direct_start):
    record, script, _, _ = direct_start
    launcher = Path(record['script_path'])
    other = launcher.with_name('ask-20261214T114235-999999.start-0123456789ab.workflow.mjs')
    other.write_bytes(launcher.read_bytes())
    record['script_path'] = str(other)
    with pytest.raises(ValueError, match='no unstarted'):
        headless._start_host_root(record, None, str(script), lambda **k: pytest.fail('checkpointed'))


def test_direct_start_launcher_runs_the_root_once(direct_start, tmp_path, monkeypatch):
    if not headless.shutil.which('node'):
        pytest.skip('native workflow runtime requires Node')
    record, _, _, sha = direct_start
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    (artifacts / 'start').touch()
    journal_path = artifacts / 'journal.jsonl'
    record.update(artifact_dir=str(artifacts), journal_path=str(journal_path), backend='codex', timeout_s=5)
    record_path = tmp_path / 'record.json'
    record_path.write_text(json.dumps(record), encoding='utf-8')
    monkeypatch.setattr('coordinator_core.ops.dispatch_emit.run_token.minted_at', lambda *a: 42)

    def unexpected_op(*args, **kwargs):
        pytest.fail('the direct-start launcher has no emit leg')

    monkeypatch.setattr(headless, '_invoke_source', unexpected_op)
    finished = headless.execute(record_path)
    assert finished['exit_code'] == 0, finished.get('error')
    assert finished['result'] == {'resumed': True}
    assert finished['emitted_root']['script_sha256'] == sha
    events = [json.loads(line) for line in journal_path.read_text(encoding='utf-8').splitlines()]
    assert [event['op'] for event in events if event['type'] == 'invoke'] == ['workflow.host_start']


def test_interrupted_host_publication_does_not_release_source(direct_start, monkeypatch):
    from coordinator_core.ops.workflow_fire.receipt import read_host_fire

    record, script, _, sha = direct_start
    root = headless._emitted_host_root({'path': str(script), 'run_id': record['run_id'], 'sha256': sha}, record)
    repo = Path(record['repo_root'])
    monkeypatch.setattr('coordinator_core.ops.dispatch_emit.run_token.minted_at', lambda *a: 42)
    headless.publish_host_fire(repo, root, 'prior-fire')
    monkeypatch.setattr(headless, 'publish_host_fire', lambda *a: None)

    def checkpoint(*, emitted_root):
        assert read_host_fire(repo, script)['fire_id'] == 'prior-fire'
        record['emitted_root'] = emitted_root

    with pytest.raises(OSError, match='could not publish'):
        headless._start_host_root(record, root, str(script), checkpoint)
    assert read_host_fire(repo, script)['fire_id'] == 'prior-fire'
    with pytest.raises(ValueError, match='no unstarted'):
        headless._start_host_root(record, root, str(script), checkpoint)
