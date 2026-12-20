"""Host terminal authority tests; all Git/process/registry observations are fakes."""
import hashlib
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from coordinator_core.ops.workflow_fire import finalizer as F

SID = '11111111-2222-4333-8444-555555555555'
PARENT = '22222222-2222-4333-8444-555555555555'


@pytest.fixture
def host(tmp_path, monkeypatch):
    from coordinator_core.warm.workflow_peer import PRIVATE_ROSTER_ENV
    (tmp_path / '.git').mkdir()
    (tmp_path / 'a.py').write_text('reviewed\n')
    monkeypatch.setenv(PRIVATE_ROSTER_ENV, 'protected-fixture')
    actor = NS(session_id=SID, fire_id='a'*32, request_id='commit-1', pid=22)
    monkeypatch.setattr(F, '_actor', lambda repo: actor)
    position = {'branch': 'refs/heads/work', 'head': 'a'*40}
    monkeypatch.setattr(F, '_position', lambda repo: dict(position))
    contract = {'declared_paths': ['a.py'], 'declared_prefixes': [],
                'manifest_declared_paths': [], 'has_request': True, 'files': {'work.js': 'c'*64}}
    monkeypatch.setattr(F, 'verify_contract', lambda repo, value: None)
    state = {'actor': actor, 'repo': tmp_path, 'position': dict(position), 'commits': [],
             'assignment': {'terminal_contract': contract, 'plan_owner_session_id': PARENT}}
    token = F._ACTIVE.set(state)
    yield NS(repo=tmp_path, actor=actor, state=state, position=position, contract=contract)
    F._ACTIVE.reset(token)


def digest(host, path='a.py'):
    return hashlib.sha256((host.repo/path).read_bytes()).hexdigest()


def operation(monkeypatch, host, actual='a.py', trailer=SID):
    calls = []
    monkeypatch.setattr(F, '_git', lambda repo, args: actual if args[0] == 'diff-tree'
                        else 'Scoped product\n\nSession-Id: '+trailer)

    @F.guarded_commit
    def commit(repo, paths, message, *, deleted_paths=(), untracked_paths=(), expected_content_sha256=None):
        calls.append((repo, paths, message))
        return NS(sha='b'*40)
    return commit, calls


def approve(host, **kwargs):
    F.authorize_product(host.repo, ['a.py'], [], {'a.py': digest(host)}, **kwargs)


def test_host_commit_keeps_live_codex_author_not_host_ancestry(host, monkeypatch):
    monkeypatch.setenv('CLAUDE_SESSION_ID', 'ambient-host-not-author')
    commit, calls = operation(monkeypatch, host)
    approve(host)
    commit(host.repo, ['a.py'], 'Scoped product')
    assert len(calls) == 1
    assert calls[0][2].splitlines().count('Session-Id: ' + SID) == 1
    assert host.state['commits'][0]['session_id'] == SID
    assert host.state['commits'][0]['vendor'] == 'codex'
    assert F.review_owner(SID) == PARENT


def test_dead_worker_never_reaches_writer(host, monkeypatch):
    commit, calls = operation(monkeypatch, host)
    approve(host)
    def dead(repo):
        raise F.FinalizerRefused('worker is dead')
    monkeypatch.setattr(F, '_actor', dead)
    with pytest.raises(F.FinalizerRefused, match='dead'):
        commit(host.repo, ['a.py'], 'x')
    assert not calls


@pytest.mark.parametrize('field', ['branch', 'head'])
def test_branch_head_drift_before_write(host, monkeypatch, field):
    commit, calls = operation(monkeypatch, host)
    approve(host)
    host.position[field] = 'moved'
    with pytest.raises(F.FinalizerRefused, match='branch/HEAD'):
        commit(host.repo, ['a.py'], 'x')
    assert not calls


def test_reviewed_diff_drift_before_write(host, monkeypatch):
    commit, calls = operation(monkeypatch, host)
    approve(host)
    (host.repo/'a.py').write_text('unreviewed')
    with pytest.raises(F.FinalizerRefused, match='bytes drifted'):
        commit(host.repo, ['a.py'], 'x')
    assert not calls


def test_exact_trusted_scope_not_commit_argument_authority(host, monkeypatch):
    commit, calls = operation(monkeypatch, host)
    approve(host)
    with pytest.raises(F.FinalizerRefused, match='exact producer-authorized'):
        commit(host.repo, ['foreign.py'], 'x')
    assert not calls


@pytest.mark.parametrize('reviewed', [{}, {'foreign.py': 'a'*64}])
def test_empty_or_incomplete_product_hashes_refuse(host, reviewed):
    with pytest.raises(F.FinalizerRefused):
        F.authorize_product(host.repo, ['a.py'], [], reviewed)


def test_product_cannot_be_relabelled_host_metadata(host):
    with pytest.raises(F.FinalizerRefused):
        F.authorize_product(host.repo, ['a.py'], [], {}, host_metadata={'receipt': ['a.py']})


def test_actual_changed_paths_checked_against_authorized_set(host, monkeypatch):
    commit, calls = operation(monkeypatch, host, actual='a.py\nforeign.py')
    approve(host)
    with pytest.raises(F.FinalizerRefused, match='actual host commit paths'):
        commit(host.repo, ['a.py'], 'x')
    assert len(calls) == 1 and not host.state['commits']


def test_wrong_stage_and_wrong_session_override(host, monkeypatch):
    commit, calls = operation(monkeypatch, host)
    with pytest.raises(F.FinalizerRefused):
        F.require_session({'session_id': PARENT})
    token = F._ACTIVE.set(None)
    try:
        with pytest.raises(F.FinalizerRefused, match='outside'):
            commit(host.repo, ['a.py'], 'x')
    finally:
        F._ACTIVE.reset(token)
    assert not calls


def test_postcommit_wrong_session_trailer_cannot_qualify(host, monkeypatch):
    commit, calls = operation(monkeypatch, host, trailer=PARENT)
    approve(host)
    with pytest.raises(F.FinalizerRefused, match='Session-Id'):
        commit(host.repo, ['a.py'], 'x')
    assert len(calls) == 1 and not host.state['commits']


@pytest.mark.parametrize('kwargs', [{'merging': True}, {'supplied_blobs': {'a.py': 'blob'}}])
def test_partial_blob_and_merge_refused_before_git(host, kwargs):
    with pytest.raises(F.FinalizerRefused, match='merge/settled/partial'):
        approve(host, **kwargs)


def test_generated_metadata_has_separate_authorization_and_actual_hash(host, monkeypatch):
    (host.repo/'receipt.json').write_text('{}')
    commit, calls = operation(monkeypatch, host, actual='a.py\nreceipt.json')
    F.authorize_product(host.repo, ['a.py', 'receipt.json'], [], {'a.py': digest(host)},
                        host_metadata={'terminal-receipts': ['receipt.json']})
    commit(host.repo, ['a.py', 'receipt.json'], 'x')
    assert len(calls) == 1
    assert host.state['commits'][0]['reviewed_content_sha256']['receipt.json'] == digest(host, 'receipt.json')


def test_prepare_normalizes_only_exact_protected_parent(host, monkeypatch):
    import threading
    private = NS(repo_root=host.repo, parent_session_id=PARENT, artifact_dir=host.repo/'.git',
                 roster={'terminal_contract': host.contract}, _lock=threading.RLock(), _write_roster=lambda: None)
    action = {'next_action': {'op': 'dispatch.land_run', 'params': {'session_id': PARENT}}}
    path = F.prepare(private, action, host.repo/'work.js', 'commit-1')
    assert 'session_id' not in __import__('json').loads(path.read_text())
    assert private.roster['terminal_finalizer']['original_engine_action']['params']['session_id'] == PARENT
    private.roster.pop('terminal_finalizer')
    action['next_action']['params']['session_id'] = SID
    with pytest.raises(F.FinalizerRefused, match='protected parent'):
        F.prepare(private, action, host.repo/'work.js', 'commit-1')


def test_script_and_pointer_graph_is_bound_before_worker(tmp_path):
    from coordinator_core.ops.dispatch_emit.commit_request import CommitRequest, ChunkCommit, render_marker
    script = tmp_path/'work.js'
    script.write_text(render_marker(CommitRequest(chunks=(ChunkCommit('one', 'one', paths=('a.py',)),))))
    contract = F.snapshot_contract(tmp_path, script)
    F.verify_contract(tmp_path, contract)
    script.write_text(script.read_text()+'\n// worker change')
    with pytest.raises(F.FinalizerRefused, match='changed after fire'):
        F.verify_contract(tmp_path, contract)


def test_actual_manifest_pointer_pins_request_and_manifest_bytes(tmp_path):
    import json
    from coordinator_core.ops.dispatch_emit.commit_request import CommitRequest, ChunkCommit, render_marker
    from coordinator_core.ops.dispatch_emit.ask_contract import StageManifest, ASK_MANIFEST_MARKER
    folder = tmp_path/'state'/'warp'/'one'
    folder.mkdir(parents=True)
    marker = folder/'request.txt'
    marker.write_text(render_marker(CommitRequest(chunks=(ChunkCommit('one', 'one', paths=('a.py',)),))))
    manifest = StageManifest(run_dir='state/warp/one', rows=(), review_declared_paths=('a.py',),
                             marker_path='state/warp/one/request.txt')
    path = folder/'a.json'
    path.write_text(json.dumps(manifest.to_json()))
    script = tmp_path/'z.workflow.mjs'
    script.write_text(ASK_MANIFEST_MARKER+'state/warp/one/a.json')
    contract = F.snapshot_contract(tmp_path, script)
    # Roster serialization sorts keys: the script must not be selected by object order.
    contract = json.loads(json.dumps(contract, sort_keys=True))
    assert next(iter(contract['files'])) != 'z.workflow.mjs'
    F.verify_contract(tmp_path, contract)
    assert set(contract['files']) == {'z.workflow.mjs', 'state/warp/one/a.json', 'state/warp/one/request.txt'}
    assert contract['manifest_declared_paths'] == ['a.py']
    marker.write_text(marker.read_text().replace('a.py', 'foreign.py'))
    with pytest.raises(F.FinalizerRefused):
        F.verify_contract(tmp_path, contract)


def test_oversized_script_drift_refused_before_read(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.commit_request import CommitRequest, ChunkCommit, render_marker
    script = tmp_path/'work.js'
    script.write_text(render_marker(CommitRequest(chunks=(ChunkCommit('one', 'one', paths=('a.py',)),))))
    contract = F.snapshot_contract(tmp_path, script)
    script.write_bytes(b'x' * (2 * 1024 * 1024 + 1))
    original_open = Path.open
    def forbidden_open(path, *args, **kwargs):
        if path == script:
            raise AssertionError('oversized source must not be opened')
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', forbidden_open)
    with pytest.raises(F.FinalizerRefused, match='bounded regular'):
        F.verify_contract(tmp_path, contract)


def test_reparse_script_drift_refused_before_read(tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit.commit_request import CommitRequest, ChunkCommit, render_marker
    script = tmp_path/'work.js'
    script.write_text(render_marker(CommitRequest(chunks=(ChunkCommit('one', 'one', paths=('a.py',)),))))
    contract = F.snapshot_contract(tmp_path, script)
    original = Path.lstat
    monkeypatch.setattr(Path, 'lstat', lambda path: NS(st_mode=original(path).st_mode, st_file_attributes=0x400)
                        if path == script else original(path))
    original_open = Path.open
    def forbidden_open(path, *args, **kwargs):
        if path == script:
            raise AssertionError('reparse source must not be opened')
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', forbidden_open)
    with pytest.raises(F.FinalizerRefused, match='reparse'):
        F.verify_contract(tmp_path, contract)


@pytest.mark.parametrize('path', ['C:/outside.py', 'C:relative.py', ':(glob)outside.py'])
def test_windows_drive_and_gitmagic_paths_refused_before_hash_or_writer(host, monkeypatch, path):
    commit, calls = operation(monkeypatch, host)
    original_read = Path.read_bytes
    def forbidden_read(file, *args, **kwargs):
        if str(file).replace('\\', '/') in (path, str(host.repo / path).replace('\\', '/')):
            raise AssertionError('invalid path must not be read')
        return original_read(file, *args, **kwargs)
    monkeypatch.setattr(Path, 'read_bytes', forbidden_read)
    with pytest.raises(F.FinalizerRefused, match='normalized'):
        F.authorize_product(host.repo, [path], [], {path: 'a'*64})
    with pytest.raises(F.FinalizerRefused, match='normalized'):
        commit(host.repo, [path], 'x')
    assert not calls


def test_existing_commit_stage_uses_protected_host_params_not_workspace_file(host):
    import json
    import threading
    from coordinator_core.ops.workflow_fire import headless
    from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import render_params_block
    private = NS(repo_root=host.repo, parent_session_id=PARENT, artifact_dir=host.repo/'.git',
                 roster={'terminal_contract': host.contract}, _lock=threading.RLock(),
                 _write_roster=lambda: None, allowed_cli=['coordinator-invoke'],
                 private_bin=host.repo/'.git'/'private-bin')
    event = {'id': 'commit-1', 'options': {'phase': 'commit', 'label': 'commit',
             'agentType': 'coordinator:git-commit-agent'},
             'prompt': render_params_block({'run_id': 'one', 'run_token': 'token',
                       'script_path': str(host.repo/'work.js'), 'session_id': PARENT})}
    prompt = headless._prepare_private_commit(private, event, host.repo/'work.js', {'repo_root': str(host.repo)})
    protected = host.repo/'.git'/'terminal-action.json'
    assert str(protected) in prompt and 'dispatch.land_run' in prompt
    assert 'session_id' not in json.loads(protected.read_text())
    assert private.roster['terminal_finalizer']['request_id'] == 'commit-1'
    # A second invocation does not silently create a second terminal assignment.
    with pytest.raises(F.FinalizerRefused, match='single use'):
        headless._prepare_private_commit(private, event, host.repo/'work.js', {'repo_root': str(host.repo)})


def test_host_receipt_must_bind_actual_finalizer_not_model_reply(host):
    import json
    from coordinator_core.ops.workflow_fire import headless
    private = NS(artifact_dir=host.repo/'.git', _worker=lambda request: {'native_uuid': SID})
    path = private.artifact_dir/'terminal-finalizer-receipt.json'
    receipt = {'state': 'completed', 'fire_id': host.actor.fire_id, 'request_id': 'commit-1',
               'native_uuid': PARENT, 'vendor': 'codex', 'commits': [{'sha': 'a'*40}],
               'result': {'committed': True, 'sha': 'a'*40}}
    path.write_text(json.dumps(receipt))
    record = {'fire_id': host.actor.fire_id}
    with pytest.raises(F.FinalizerRefused, match='mismatched'):
        headless._private_commit_receipt(private, 'commit-1', record)
    receipt['native_uuid'] = SID
    path.write_text(json.dumps(receipt))
    assert headless._private_commit_receipt(private, 'commit-1', record) == receipt['result']
    assert record['terminal_finalizer']['native_uuid'] == SID


def test_existing_host_entrypoint_route_performs_constructor_writes_in_host(tmp_path, monkeypatch):
    """The real shared entrypoint loader owns cwd/state; the child need not write .git.

    This constructor fixture tests the route, not sizing's domain algorithm. Authenticated
    native binding is covered separately in warm/test_workflow_peer, not fabricated here.
    """
    import os
    import json
    from coordinator_core.ops import invoke_from_argv as invoke
    root = tmp_path/'repo'
    root.mkdir()
    script = tmp_path/'sizing-assemble.py'
    script.write_text(
        'import os, json\nfrom pathlib import Path\n'
        'def main(argv):\n'
        '    from coordinator_core.session_hub_path import hub_for_common\n'
        '    for p in (Path.cwd()/".git"/"coordinator-locks", hub_for_common(Path.cwd()/".git")):\n'
        '        p.mkdir(parents=True,exist_ok=True)\n'
        '        (p/"constructor-evidence").write_text(str(os.getpid()))\n'
        '    print(json.dumps({"pid":os.getpid(),"argv":argv}))\n'
        '    return 0\n'
        'if __name__ == "__main__":\n'
        '    import sys\n    sys.exit(main(sys.argv[1:]))\n')
    monkeypatch.setattr(invoke, '_resolve_entrypoint_script', lambda name: script)
    reply = invoke._run_entrypoint('sizing-assemble', ['--fixture'], str(root))
    assert reply['exit_code'] == 0, reply
    assert json.loads(reply['stdout']) == {'pid': os.getpid(), 'argv': ['--fixture']}
    from coordinator_core.session_hub_path import hub_for_common
    for p in (root/'.git'/'coordinator-locks', hub_for_common(root/'.git')):
        assert (p/'constructor-evidence').read_text() == str(os.getpid())


def test_atomic_writer_receives_all_protected_hashes_including_host_metadata(host, monkeypatch):
    metadata = host.repo / 'receipt.json'
    metadata.write_text('host generated receipt\n')
    expected = {'a.py': digest(host), 'receipt.json': digest(host, 'receipt.json')}
    F.authorize_product(host.repo, list(expected), [], {'a.py': expected['a.py']},
                        host_metadata={'terminal-receipts': ['receipt.json']})
    seen = []

    @F.guarded_commit
    def writer(repo, paths, message, *, deleted_paths=(), untracked_paths=(), expected_content_sha256=None):
        seen.append(dict(expected_content_sha256))
        assert expected_content_sha256 == expected
        (repo / 'a.py').write_text('changed after wrapper precheck\n')
        if hashlib.sha256((repo / 'a.py').read_bytes()).hexdigest() != expected_content_sha256['a.py']:
            raise F.FinalizerRefused('atomic writer refused drift')
        pytest.fail('drift must not qualify as a host commit')

    with pytest.raises(F.FinalizerRefused, match='atomic writer refused drift'):
        writer(host.repo, list(expected), 'Scoped product')
    assert seen == [expected] and host.state['commits'] == []


def test_matching_caller_expectations_are_preserved_and_completed(host, monkeypatch):
    from types import MappingProxyType
    metadata = host.repo / 'receipt.json'
    metadata.write_text('host generated receipt\n')
    expected = {'a.py': digest(host), 'receipt.json': digest(host, 'receipt.json')}
    F.authorize_product(host.repo, list(expected), [], {'a.py': expected['a.py']},
                        host_metadata={'terminal-receipts': ['receipt.json']})
    monkeypatch.setattr(F, '_git', lambda repo, args: 'a.py\nreceipt.json' if args[0] == 'diff-tree'
                        else 'Scoped product\nSession-Id: ' + SID)
    seen = []

    @F.guarded_commit
    def writer(repo, paths, message, *, deleted_paths=(), untracked_paths=(), expected_content_sha256=None):
        seen.append(expected_content_sha256)
        return NS(sha='b'*40)

    writer(host.repo, list(expected), 'Scoped product',
           expected_content_sha256=MappingProxyType({'a.py': expected['a.py']}))
    assert seen == [expected]


@pytest.mark.parametrize('absolute', [False, True])
def test_conflicting_caller_hash_refuses_before_underlying_writer(host, monkeypatch, absolute):
    commit, calls = operation(monkeypatch, host)
    approve(host)
    key = str(host.repo / 'a.py') if absolute else 'a.py'
    with pytest.raises(F.FinalizerRefused, match='expectations conflict'):
        commit(host.repo, ['a.py'], 'Scoped product', expected_content_sha256={key: '0'*64})
    assert calls == []


def test_legacy_writer_without_private_roster_keeps_original_expectations(host, monkeypatch):
    from coordinator_core.warm.workflow_peer import PRIVATE_ROSTER_ENV
    monkeypatch.delenv(PRIVATE_ROSTER_ENV)
    original = {'a.py': '0'*64}
    seen = []

    @F.guarded_commit
    def writer(repo, paths, message, *, expected_content_sha256=None):
        seen.append(expected_content_sha256)
        return 'legacy result'

    assert writer(host.repo, ['a.py'], 'Legacy', expected_content_sha256=original) == 'legacy result'
    assert seen[0] is original


def test_approved_deletions_remain_absence_guards_not_content_hash_entries(host, monkeypatch):
    (host.repo / 'a.py').unlink()
    metadata = host.repo / 'receipt.json'
    metadata.write_text('host receipt\n')
    F.authorize_product(host.repo, ['receipt.json'], ['a.py'], {'a.py': None},
                        host_metadata={'terminal-receipts': ['receipt.json']})
    monkeypatch.setattr(F, '_git', lambda repo, args: 'a.py\nreceipt.json' if args[0] == 'diff-tree'
                        else 'Scoped product\nSession-Id: ' + SID)
    seen = []

    @F.guarded_commit
    def writer(repo, paths, message, *, deleted_paths=(), untracked_paths=(), expected_content_sha256=None):
        seen.append((deleted_paths, expected_content_sha256))
        return NS(sha='b'*40)

    writer(host.repo, ['receipt.json'], 'Scoped product', deleted_paths=['a.py'])
    assert seen == [(['a.py'], {'receipt.json': digest(host, 'receipt.json')})]


def test_an_untracked_only_landing_is_authorized_with_the_file_kept_on_disk(host, monkeypatch):
    before = (host.repo / 'a.py').read_bytes()
    F.authorize_product(host.repo, [], [], {}, untracked=['a.py'])
    monkeypatch.setattr(F, '_git', lambda repo, args: 'a.py' if args[0] == 'diff-tree'
                        else 'Scoped product\nSession-Id: ' + SID)
    seen = []

    @F.guarded_commit
    def writer(repo, paths, message, *, deleted_paths=(), untracked_paths=(), expected_content_sha256=None):
        seen.append((list(paths), list(untracked_paths), expected_content_sha256))
        return NS(sha='b'*40)

    writer(host.repo, [], 'Scoped product', untracked_paths=['a.py'])
    assert seen == [([], ['a.py'], None)]
    assert (host.repo / 'a.py').read_bytes() == before


def test_an_untracked_path_also_named_deleted_is_refused(host):
    with pytest.raises(F.FinalizerRefused, match='also named deleted'):
        F.authorize_product(host.repo, [], ['a.py'], {'a.py': None}, untracked=['a.py'])


def test_an_untracked_path_also_written_is_refused(host):
    with pytest.raises(F.FinalizerRefused, match='also named deleted, written'):
        F.authorize_product(host.repo, ['a.py'], [], {'a.py': digest(host, 'a.py')}, untracked=['a.py'])


def test_an_untracked_path_absent_from_disk_is_refused(host):
    (host.repo / 'a.py').unlink()
    with pytest.raises(F.FinalizerRefused, match='not a file on disk'):
        F.authorize_product(host.repo, [], [], {}, untracked=['a.py'])


def test_an_untracked_path_outside_the_protected_scope_is_refused(host):
    (host.repo / 'other.py').write_text('x\n')
    with pytest.raises(F.FinalizerRefused):
        F.authorize_product(host.repo, [], [], {}, untracked=['other.py'])


def test_an_untracked_path_is_not_authorized_without_the_untracked_argument(host, monkeypatch):
    F.authorize_product(host.repo, ['a.py'], [], {'a.py': digest(host)})
    monkeypatch.setattr(F, '_git', lambda repo, args: 'a.py')

    @F.guarded_commit
    def writer(repo, paths, message, *, deleted_paths=(), untracked_paths=(), expected_content_sha256=None):
        return NS(sha='b'*40)

    with pytest.raises(F.FinalizerRefused):
        writer(host.repo, [], 'Scoped product', untracked_paths=['a.py'])


def test_observed_landing_uses_only_bound_command_actor_and_assignment(host, monkeypatch):
    from coordinator_core.ops.dispatch_emit import land_run
    from coordinator_core.session import native_actor
    import json
    import shlex

    action = F.ObservedLanding.__new__(F.ObservedLanding)
    action.repo, action.position, action.contract = host.repo, host.position.copy(), host.contract
    action.parent = PARENT
    action.request_id = host.actor.request_id
    action.fire_id = host.actor.fire_id
    action.params = {'run_id': 'fixture', 'session_id': PARENT}
    action.sizing_session = 'observed-scout'
    action.command = 'python3 /installed/wait.py /host/issued'
    action.consumed, action.result = False, None
    actor = native_actor.VerifiedCodexExecActor(SID, str(host.repo), 22, 1.0, 'codex', '0'*64,
                                                 PARENT, action.fire_id, action.request_id)
    calls = []

    def handler(params, repo):
        assert native_actor.current_verified_native_actor() == actor
        assert F.require_session(params) == SID
        assert F.review_owner(SID) == PARENT
        assert 'observed-scout' in land_run._firing_sessions(repo, 'fixture', SID)
        assert 'foreign-worker' not in land_run._firing_sessions(repo, 'fixture', SID)
        assert 'observed-scout' not in land_run._firing_sessions(repo, 'other', SID)
        calls.append(params)
        F._ACTIVE.get()['commits'].append({'sha': 'c'*40})
        return {'committed': True, 'sha': 'c'*40}

    monkeypatch.setattr(land_run, '_handler', handler)
    command = shlex.join(['/bin/bash', '-c', action.command])
    action.acknowledge(actor, command + ' extra')
    assert not calls
    from dataclasses import replace
    with pytest.raises(F.FinalizerRefused, match='does not own'):
        action.acknowledge(replace(actor, fire_id='other'), command)
    with (host.repo/'reply.json').open('w+b') as stream:
        action.reply_stream = stream
        action.acknowledge(actor, command)
        stream.seek(0)
        assert json.load(stream) == action.result
    with pytest.raises(F.FinalizerRefused, match='already consumed'):
        action.acknowledge(actor, command)
    assert calls == [{'run_id': 'fixture', 'session_id': SID}]


def test_durable_scope_survives_twin_retirement_and_rejects_changed_root(tmp_path):
    root = tmp_path / 'root.mjs'
    twin = tmp_path / 'twin.mjs'
    root.write_text('original\n')
    twin.write_text('staged\n')
    staged = F.snapshot_contract(tmp_path, twin)
    issued = {'script_path': str(root), 'script_sha256': hashlib.sha256(root.read_bytes()).hexdigest()}
    durable = F.durable_landing_contract(tmp_path, staged, issued)
    twin.unlink()
    F.verify_contract(tmp_path, durable)
    assert F.verify_durable_scope(tmp_path, staged, issued) == durable
    with pytest.raises(FileNotFoundError):
        F.durable_landing_contract(tmp_path, staged, issued)
    root.write_text('changed\n')
    with pytest.raises(F.FinalizerRefused, match='changed after fire'):
        F.verify_contract(tmp_path, durable)
    with pytest.raises(F.RootPinRefused):
        F.verify_durable_scope(tmp_path, staged, issued)


@pytest.mark.parametrize('damage', ['leaf', 'parent', 'link', 'reparse', 'backing'])
def test_only_missing_staged_leaf_is_retirement_candidate(tmp_path, monkeypatch, damage):
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, StageManifest
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

    staged_dir = tmp_path / 'scratch'
    staged_dir.mkdir()
    twin = staged_dir / 'staged.mjs'
    marker = tmp_path / 'request.txt'
    marker.write_text(render_marker(CommitRequest(chunks=(ChunkCommit('C1', 'row', paths=('a.py',)),))),
                      encoding='utf-8')
    manifest = StageManifest(run_dir='state/warp/one', rows=(), review_declared_paths=('a.py',),
                             marker_path=marker.name)
    (tmp_path / 'manifest.json').write_text(F._json(manifest.to_json()), encoding='utf-8')
    twin.write_text(ASK_MANIFEST_MARKER + 'manifest.json\n', encoding='utf-8')
    staged = F.snapshot_contract(tmp_path, twin)
    F.verify_contract(tmp_path, staged, allow_retired=True)

    if damage == 'backing':
        marker.unlink()
    elif damage == 'reparse':
        lstat = Path.lstat

        def reparse(path):
            if path == staged_dir:
                return NS(st_mode=lstat(path).st_mode, st_file_attributes=0x400)
            return lstat(path)

        monkeypatch.setattr(Path, 'lstat', reparse)
    else:
        twin.unlink()
        if damage == 'parent':
            staged_dir.rmdir()
        elif damage == 'link':
            try:
                twin.symlink_to(tmp_path / 'does-not-exist')
            except OSError:
                pytest.skip('symlink creation unavailable')

    if damage == 'leaf':
        with pytest.raises(F.StagedLeafMissing):
            F.verify_contract(tmp_path, staged, allow_retired=True)
    else:
        with pytest.raises((F.FinalizerRefused, FileNotFoundError)) as error:
            F.verify_contract(tmp_path, staged, allow_retired=True)
        assert not isinstance(error.value, F.StagedLeafMissing)


def test_retired_twin_keeps_original_backing_digest(tmp_path):
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, StageManifest

    root, twin = tmp_path / 'root.mjs', tmp_path / 'twin.mjs'
    marker = tmp_path / 'request.txt'
    marker.write_text(render_marker(CommitRequest(chunks=(ChunkCommit('C1', 'row', paths=('a.py',)),))),
                      encoding='utf-8')
    manifest = StageManifest(run_dir='state/warp/one', rows=(), review_declared_paths=('a.py',),
                             marker_path=marker.name)
    (tmp_path / 'manifest.json').write_text(F._json(manifest.to_json()), encoding='utf-8')
    root.write_text(ASK_MANIFEST_MARKER + 'manifest.json\n', encoding='utf-8')
    twin.write_bytes(root.read_bytes())
    staged = F.snapshot_contract(tmp_path, twin)
    issued = {'script_path': str(root), 'script_sha256': hashlib.sha256(root.read_bytes()).hexdigest()}
    twin.unlink()
    F.verify_durable_scope(tmp_path, staged, issued)
    with marker.open('a', encoding='utf-8') as stream:
        stream.write('\n')
    with pytest.raises(F.FinalizerRefused, match='landing scope'):
        F.verify_durable_scope(tmp_path, staged, issued)


def test_only_unchanged_issued_sizing_can_accompany_reviewed_product(host):
    sizing = 'state/sizings/2026-11/original.yaml'
    file = host.repo / sizing
    file.parent.mkdir(parents=True)
    file.write_text('original')
    contract = host.state['assignment']['terminal_contract']
    contract['declared_paths'].append(sizing)
    contract.update(issued_sizing=sizing, files={sizing: digest(host, sizing)})
    host.state['observed_landing'] = True
    F.authorize_product(host.repo, ['a.py', sizing], [], {'a.py': digest(host)})
    assert host.state['approved_commit']['host_metadata']['gate-issued-sizing'] == [sizing]
    file.write_text('rewritten')
    with pytest.raises(F.FinalizerRefused, match='issued sizing bytes changed'):
        F.authorize_product(host.repo, ['a.py', sizing], [], {'a.py': digest(host)})
    contract['manifest_declared_paths'] = [sizing]
    with pytest.raises(F.FinalizerRefused, match='missing reviewed product'):
        F.authorize_product(host.repo, ['a.py', sizing], [], {'a.py': digest(host)})

def test_foreign_trailer_refuses_before_git_write(host, monkeypatch):
    commit, calls = operation(monkeypatch, host)
    approve(host)
    with pytest.raises(F.FinalizerRefused, match='conflicts'):
        commit(host.repo, ['a.py'], 'Product\n\nSession-Id: ' + PARENT)
    assert calls == []


def _replanned_run(tmp_path, *, replan_chunks, replan_review):
    """A staged twin, then the run's in-run replan rewrites the shared marker and manifest."""
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER, StageManifest
    from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker

    marker = tmp_path / 'request.txt'
    marker.write_text(render_marker(CommitRequest(chunks=(ChunkCommit('C1', 'row', paths=('a.py',)),))),
                      encoding='utf-8')

    def write_manifest(review):
        manifest = StageManifest(run_dir='state/warp/run-1', rows=(), review_declared_paths=review,
                                 marker_path=marker.name)
        (tmp_path / 'manifest.json').write_text(F._json(manifest.to_json()), encoding='utf-8')

    write_manifest(('a.py',))
    root, twin = tmp_path / 'root.mjs', tmp_path / 'twin.mjs'
    root.write_text(ASK_MANIFEST_MARKER + 'manifest.json\n', encoding='utf-8')
    twin.write_bytes(root.read_bytes())
    staged = F.snapshot_contract(tmp_path, twin)
    issued = {'script_path': str(root), 'script_sha256': hashlib.sha256(root.read_bytes()).hexdigest(),
              'run_id': 'run-1'}
    chunks = (ChunkCommit('C1', 'row', paths=('a.py',)),) + tuple(
        ChunkCommit(cid, 'row', paths=paths) for cid, paths in replan_chunks)
    marker.write_text(render_marker(CommitRequest(chunks=chunks)), encoding='utf-8')
    write_manifest(replan_review)
    return staged, issued


def test_staged_scope_plus_exactly_the_runs_own_replan_rows_is_no_drift(tmp_path):
    staged, issued = _replanned_run(tmp_path, replan_chunks=[('C8', ('b.py',))], replan_review=('a.py', 'b.py'))
    with pytest.raises(F.FinalizerRefused, match=r'landing scope: files:manifest\.json'):
        F.verify_durable_scope(tmp_path, staged, issued)
    own = F.own_replan_additions(tmp_path, 'run-1', ['C8'])
    assert own == {'rows': ['C8'], 'paths': []}
    assert F.verify_own_replan_scope(tmp_path, staged, issued, own) is True


def test_scope_beyond_the_runs_own_replan_additions_stays_drift(tmp_path):
    staged, issued = _replanned_run(
        tmp_path, replan_chunks=[('C8', ('b.py',)), ('C9', ('foreign.py',))],
        replan_review=('a.py', 'b.py', 'foreign.py'))
    own = F.own_replan_additions(tmp_path, 'run-1', ['C8'])
    assert F.verify_own_replan_scope(tmp_path, staged, issued, own) is False
    assert F.verify_own_replan_scope(tmp_path, staged, issued, F.own_replan_additions(tmp_path, 'run-1', [])) is False


def test_manifest_only_path_not_recorded_by_the_run_stays_drift(tmp_path):
    staged, issued = _replanned_run(tmp_path, replan_chunks=[('C8', ('b.py',))],
                                    replan_review=('a.py', 'b.py', 'foreign.py'))
    assert F.verify_own_replan_scope(tmp_path, staged, issued,
                                     F.own_replan_additions(tmp_path, 'run-1', ['C8'])) is False


def test_recorded_widen_row_and_add_writes_paths_count_as_own_additions(tmp_path):
    from coordinator_core.ops.dispatch_emit import run_add_writes
    from coordinator_core.session.record_homes import home_dir

    staged, issued = _replanned_run(tmp_path, replan_chunks=[('C8', ('b.py', 'w.py', 'x.py'))],
                                    replan_review=('a.py', 'b.py', 'w.py', 'x.py'))
    run_dir = Path(home_dir(str(tmp_path), 'warp')) / 'run-1'
    run_add_writes.record_widen_row(run_dir, [{'chunk': 'C8', 'path': 'w.py', 'reason': 'r'}], 'sid')
    run_add_writes.record(run_dir, [{'chunk': 'C8', 'path': 'x.py', 'reason': 'r'}], 'sid')
    own = F.own_replan_additions(tmp_path, 'run-1', [])
    assert own['rows'] == [] and set(own['paths']) == {'w.py', 'x.py'}
    # Recorded paths alone do not bless the extra row's b.py: b.py was never recorded.
    assert F.verify_own_replan_scope(tmp_path, staged, issued, own) is False
    run_add_writes.record_widen_row(run_dir, [{'chunk': 'C8', 'path': 'b.py', 'reason': 'r'}], 'sid')
    assert F.verify_own_replan_scope(tmp_path, staged, issued, F.own_replan_additions(tmp_path, 'run-1', [])) is True


def test_a_moved_widened_path_counts_as_an_own_addition(tmp_path):
    from coordinator_core.ops.dispatch_emit import in_run_widen
    from coordinator_core.session.record_homes import home_dir

    run_dir = Path(home_dir(str(tmp_path), 'warp')) / 'run-1'
    in_run_widen.record_move(run_dir, 'pkg/m.py', 'W1', 'C2', reason='r', witness='w')
    own = F.own_replan_additions(tmp_path, 'run-1', [])
    assert own['paths'] == ['pkg/m.py']


def test_halt_contract_has_no_drift_for_own_replan_and_flags_foreign_scope(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import headless

    binding = {'depth': 1}
    monkeypatch.setattr(headless, '_is_staged_commit_binding', lambda *args: True)
    staged, issued = _replanned_run(tmp_path, replan_chunks=[('C8', ('b.py',))], replan_review=('a.py', 'b.py'))
    # The twin still exists, so verify_contract sees the rewritten marker/manifest too.
    with pytest.raises(F.FinalizerRefused):
        F.verify_contract(tmp_path, staged, allow_retired=True)
    args = ({'binding': binding}, tmp_path, issued, binding, staged, None, binding)
    assert headless.verify_halt_contract(*args, own_added_rows=['C8']) == (None, None)
    refused, drift = headless.verify_halt_contract(*args)
    assert refused is None and drift['check'] == 'verify_contract'
    assert drift['cause'].startswith('FinalizerRefused: ')
    refused, drift = headless.verify_halt_contract(*args, own_added_rows=['C7'])
    assert refused is None and drift['check'] == 'verify_contract'
