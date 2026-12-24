"""lint_tree: warm replay, dependency-keyed invalidation, store robustness.

Trees are built under tmp_path with a bare `.git/` directory (the store only
needs the git dir to resolve); history and ref tips are stubbed where a test
reaches them.
"""
from __future__ import annotations

import builtins
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core import dag
from coordinator_core.frontmatter import lint_tree
from coordinator_core.frontmatter import schema_validate as sv
from coordinator_core.git import git_state

pytestmark = pytest.mark.complete

_AGENT_KLABAUTER_ROOT = Path(__file__).resolve().parents[3]
_HANDOFF_FM = "kind: session-handoff\nhandoff_id: {hid}\n{extra}"
_REAL_TIPS_DIGEST = git_state.digest_ref_tips
_CLEAN_DECISION = 'title: d\ncreated: 2026-05-01\nstatus: accepted\ndeciders: [t]\n'
_CLEAN_HANDOFF = (
    'kind: session-handoff\ntitle: k\ncreated: 2026-05-01\nbranch: main\nstatus: open\n'
    'predecessor: none\nhandoff_id: hnd-k-abcdef\n'
)


def _write(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8', newline='\n')
    return p


def _record(fm: str) -> str:
    return f"---\n{fm}---\n\nbody\n"


def _handoff(root: Path, name: str, hid: str, extra: str = '') -> Path:
    return _write(root, f'state/handoffs/{name}', _record(_HANDOFF_FM.format(hid=hid, extra=extra)))


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo-shaped tree whose validator/schema fingerprint inputs are private copies."""
    (tmp_path / 'tree' / '.git').mkdir(parents=True)
    (tmp_path / 'tree' / '.git' / 'HEAD').write_text('ref: refs/heads/main\n', encoding='utf-8')
    root = tmp_path / 'tree'

    core = tmp_path / 'core'
    for name in lint_tree._CODE_FILES:
        dst = core / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(lint_tree._CORE / name, dst)
    schemas = tmp_path / 'schemas'
    shutil.copytree(lint_tree._SCHEMAS_DIR, schemas)
    monkeypatch.setattr(lint_tree, '_CORE', core)
    monkeypatch.setattr(lint_tree, '_SCHEMAS_DIR', schemas)

    monkeypatch.setattr(git_state, 'digest_ref_tips', lambda *read: 'tips-a')
    monkeypatch.setattr(dag, 'build_persisted_git_history_cache', lambda r, timeout_s=15.0: dag.GitHistoryCache(set(), True))
    return root


class _Counters:
    def __init__(self, monkeypatch) -> None:
        self.validated = 0
        self.ref_checks = 0
        real_validate, real_refs = sv.validate_frontmatter_obj, sv._check_handoff_refs

        def validate(*a, **k):
            self.validated += 1
            return real_validate(*a, **k)

        def refs(*a, **k):
            self.ref_checks += 1
            return real_refs(*a, **k)

        monkeypatch.setattr(sv, 'validate_frontmatter_obj', validate)
        monkeypatch.setattr(sv, '_check_handoff_refs', refs)

    def reset(self) -> None:
        self.validated = self.ref_checks = 0


@pytest.fixture
def counts(monkeypatch: pytest.MonkeyPatch) -> _Counters:
    return _Counters(monkeypatch)


def _sweep(root: Path, capsys, strict: bool = False) -> dict:
    capsys.readouterr()
    rc = lint_tree.run(str(root), as_json=True, strict_refs=strict)
    out = json.loads(capsys.readouterr().out)
    assert rc == (0 if out['ok'] else 1)
    return out


def _seed(root: Path) -> None:
    _write(root, 'docs/plans/p1.md', _record('title: "Plan"\nstatus: "bogué中"\n'))
    _write(root, 'docs/plans/p2.md', _record('title: two\n'))
    _write(root, 'docs/decisions/d1.md', _record('title: d\n'))
    _write(root, 'docs/plans/INDEX.md', 'no frontmatter\n')
    _handoff(root, 'a.md', 'id-a', 'predecessor: state/handoffs/missing.md\n')
    _handoff(root, 'b.md', 'id-b')


def _by_file(out: dict) -> dict:
    return {v['file']: v for v in out['violations']}


def test_warm_replay_reads_nothing_and_spawns_nothing(tree, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tree)
    cold = _sweep(tree, capsys)
    assert cold['violations'] and cold['refWarnings']
    store = tree / '.git' / lint_tree._STORE_NAME
    assert store.is_file()

    opened: list[str] = []
    real_open = builtins.open

    def spy_open(file, *a, **k):
        # The git dir holds the store and the ref files the tips digest reads; none is a record.
        if not os.path.abspath(str(file)).startswith(os.path.abspath(str(tree / '.git')) + os.sep):
            opened.append(str(file))
        return real_open(file, *a, **k)

    def no_spawn(*a, **k):
        raise AssertionError('spawned')

    monkeypatch.setattr(builtins, 'open', spy_open)
    monkeypatch.setattr(io, 'open', spy_open)
    monkeypatch.setattr(subprocess, 'Popen', no_spawn)
    warm = _sweep(tree, capsys)
    assert warm == cold
    assert opened == []


def test_file_edit_revalidates_only_that_file(tree, capsys: pytest.CaptureFixture[str], counts) -> None:
    _seed(tree)
    _sweep(tree, capsys)
    counts.reset()
    _write(tree, 'docs/plans/p2.md', _record('title: two\nstatus: also-bogus\n'))
    out = _sweep(tree, capsys)
    assert counts.validated == 1
    assert 'status' in json.dumps(_by_file(out)['docs/plans/p2.md'])


def test_schema_edit_replays_a_clean_record(tree, capsys: pytest.CaptureFixture[str], counts) -> None:
    _seed(tree)
    _write(tree, 'docs/decisions/d1.md', _record(_CLEAN_DECISION))
    _sweep(tree, capsys)
    schema_path = tree.parent / 'schemas' / 'decision.schema.json'
    doc = json.loads(schema_path.read_text(encoding='utf-8'))
    doc['x-test-marker'] = 1
    schema_path.write_text(json.dumps(doc), encoding='utf-8')
    counts.reset()
    _sweep(tree, capsys)
    assert counts.validated == 0  # d1 was clean: its verdict is replayed


def test_schema_touch_without_content_change_keeps_every_verdict(tree, capsys: pytest.CaptureFixture[str], counts) -> None:
    _seed(tree)
    _sweep(tree, capsys)
    schema_path = tree.parent / 'schemas' / 'decision.schema.json'
    schema_path.write_bytes(schema_path.read_bytes())
    os.utime(schema_path, ns=(1, 1))
    counts.reset()
    _sweep(tree, capsys)
    assert counts.validated == 0


def _edit_validator(root: Path, marker: str = 'edited') -> None:
    copy = root.parent / 'core' / 'frontmatter' / 'schema_validate.py'
    copy.write_bytes(copy.read_bytes() + f'\n# {marker}\n'.encode())


def _edit_schema(root: Path, name: str) -> None:
    path = root.parent / 'schemas' / f'{name}.schema.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['x-test-marker'] = 1
    path.write_text(json.dumps(doc), encoding='utf-8')


def _main(root: Path, capsys, *extra: str) -> tuple[dict, str]:
    capsys.readouterr()
    lint_tree.main(['--root', str(root), '--json', *extra])
    captured = capsys.readouterr()
    return json.loads(captured.out), captured.err


def _not_clean_files(out: dict) -> set[str]:
    return {v['file'] for v in out['violations']} | {w['file'] for w in out['refWarnings']}


def _stored(root: Path) -> dict:
    return json.loads((root / '.git' / lint_tree._STORE_NAME).read_text(encoding='utf-8'))


def _seed_with_clean(root: Path) -> None:
    _seed(root)
    _write(root, 'docs/decisions/ok.md', _record(_CLEAN_DECISION))
    _write(root, 'state/handoffs/k.md', _record(_CLEAN_HANDOFF))
    _handoff(root, 'r.md', 'id-r', 'predecessor: state/handoffs/b.md\npredecessor_id: id-a\n')


@pytest.mark.parametrize('edit', [
    _edit_validator,
    lambda root: [_edit_schema(root, n) for n in ('plan', 'session-handoff', 'handoff', 'decision')
                  if (root.parent / 'schemas' / f'{n}.schema.json').is_file()],
], ids=['validator', 'schema'])
def test_an_edit_revalidates_only_changed_and_not_clean_records(tree, capsys, counts, edit) -> None:
    _seed_with_clean(tree)
    first, _ = _main(tree, capsys)
    bad = _not_clean_files(first)
    ref_error = _by_file(first)['state/handoffs/r.md']
    assert any('predecessor_id' in e['field'] for e in ref_error['errors'])
    assert 'state/handoffs/a.md' in bad
    clean = set(_stored(tree)['files']) - bad
    assert {'docs/decisions/ok.md', 'state/handoffs/k.md'} <= clean

    edit(tree)
    _write(tree, 'state/handoffs/k.md', _record(_CLEAN_HANDOFF.replace('title: k', 'title: touched')))
    counts.reset()
    out, err = _main(tree, capsys)
    assert counts.validated == len(bad) + 1  # every finding, plus the edited k.md
    assert _not_clean_files(out) == bad
    older = {f for f, e in _stored(tree)['files'].items() if e.get('o')}
    assert 'docs/decisions/ok.md' in older and older <= clean - {'state/handoffs/k.md'}
    assert f'replayed {len(older)} clean verdict(s) from an older validator' in err
    assert '--full' in err
    assert set(out) == set(first) == {'ok', 'violations', 'refWarnings'}


def test_an_edit_between_two_validator_edits_is_still_seen(tree, capsys, counts) -> None:
    _seed_with_clean(tree)
    _main(tree, capsys)
    _edit_validator(tree, 'one')
    _main(tree, capsys)
    _write(tree, 'docs/plans/ok.md', _record('title: ok\nstatus: nonsense-status\n'))
    _edit_validator(tree, 'two')
    counts.reset()
    out, _ = _main(tree, capsys)
    assert 'status' in json.dumps(_by_file(out)['docs/plans/ok.md'])


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Repo-relative paths the sweep opened to judge, in order."""
    seen: list[str] = []
    real = lint_tree._Sweep._check_file

    def spy(self, rel, *a):
        seen.append(rel)
        return real(self, rel, *a)

    monkeypatch.setattr(lint_tree._Sweep, '_check_file', spy)
    return seen


_UNJUDGED = 'docs/decisions/unjudged.md'


def test_a_validator_edit_rereads_an_unjudged_record_only_once_it_changes(tree, capsys, read) -> None:
    _seed_with_clean(tree)
    _write(tree, _UNJUDGED, _record('kind: not-a-registered-kind\n'))
    _main(tree, capsys)
    assert 'n' not in _stored(tree)['files'][_UNJUDGED]

    _edit_validator(tree, 'one')
    read.clear()
    _main(tree, capsys)
    assert _UNJUDGED not in read and 'docs/plans/p2.md' in read

    _write(tree, _UNJUDGED, _record('kind: not-a-registered-kind\ntitle: touched\n'))
    _edit_validator(tree, 'two')
    read.clear()
    _main(tree, capsys)
    assert _UNJUDGED in read


def test_a_routing_change_rereads_an_unjudged_record(tree, capsys, read) -> None:
    _seed_with_clean(tree)
    _write(tree, _UNJUDGED, _record('kind: not-a-registered-kind\n'))
    _main(tree, capsys)
    path = tree.parent / 'schemas' / 'decision.schema.json'
    doc = json.loads(path.read_text(encoding='utf-8'))
    doc['applies_to'] = 'docs/decisions/**/*.md'
    path.write_text(json.dumps(doc), encoding='utf-8')
    read.clear()
    _main(tree, capsys)
    assert _UNJUDGED in read


def test_the_walk_skips_a_tree_only_yaml_or_json_globs_reach(tree, capsys, monkeypatch) -> None:
    _seed(tree)
    _write(tree, 'state/sizings/2026-05/s.yaml', 'title: s\n')
    walked: list[str] = []
    real = os.scandir

    def spy(path='.'):
        walked.append(str(path).replace('\\', '/'))  # `shutil.rmtree` passes a descriptor
        return real(path)

    monkeypatch.setattr(os, 'scandir', spy)
    _sweep(tree, capsys)
    assert any(p.endswith('docs/plans') for p in walked)
    assert not any('state/sizings' in p for p in walked)


def test_full_revalidates_everything_and_clears_older_verdicts(tree, capsys, counts) -> None:
    _seed_with_clean(tree)
    counts.reset()
    cold, _ = _main(tree, capsys)
    cold_validated = counts.validated
    _edit_validator(tree)
    _main(tree, capsys)
    assert any(e.get('o') for e in _stored(tree)['files'].values())
    counts.reset()
    full, err = _main(tree, capsys, '--full')
    assert counts.validated == cold_validated
    assert full == cold and err == ''
    assert not any(e.get('o') for e in _stored(tree)['files'].values())


def test_full_is_refused_alongside_a_single_file(capsys: pytest.CaptureFixture[str]) -> None:
    assert lint_tree.main(['--file', 'x.md', '--full']) == 2
    assert 'unknown argument: --full' in capsys.readouterr().err


def test_moved_tips_are_read_from_disk_once(tree, capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tree)
    _main(tree, capsys)
    reads: list = []
    real = git_state.read_ref_tips
    sha = '1' * 40

    def read(repo):
        reads.append(repo)
        head, _loose, packed = real(repo)
        return head, {'refs/heads/main': sha}, packed

    monkeypatch.setattr(git_state, 'read_ref_tips', read)
    monkeypatch.setattr(git_state, 'digest_ref_tips', lambda *seen: 'tips-b')
    _main(tree, capsys)
    stored = _stored(tree)
    assert len(reads) == 1
    assert (stored['tips'], stored['refs']) == ('tips-b', [sha])


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'core.hooksPath=none',
         '-c', 'commit.gpgsign=false', *args],
        cwd=root, check=True, capture_output=True,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )


def _commit(root: Path, rel: str, message: str) -> None:
    _git(root, 'add', '--', rel)
    _git(root, 'commit', '-q', '-m', message)


@pytest.fixture
def git_tree(tree: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> Path:
    """`tree` as a swept real repo holding one dangling handoff, with real ref tips."""
    monkeypatch.setattr(git_state, 'digest_ref_tips', _REAL_TIPS_DIGEST)
    shutil.rmtree(tree / '.git')
    _git(tree, 'init', '-q')
    _write(tree, 'other.txt', 'x\n')
    _commit(tree, 'other.txt', 'first')
    _handoff(tree, 'a.md', 'id-a', 'predecessor: state/handoffs/missing.md\n')
    _main(tree, capsys)
    return tree


def _forbid_history_walks(monkeypatch: pytest.MonkeyPatch) -> list:
    from coordinator_core.git import run as git_run

    calls: list = []
    real = git_run.run_git

    def spy(args, **kwargs):
        calls.append(list(args))
        assert 'log' not in args or '--stdin' in args, f'whole-history walk: {args}'
        return real(args, **kwargs)

    def walk(*a, **k):
        raise AssertionError('whole-history walk')

    monkeypatch.setattr(git_run, 'run_git', spy)
    monkeypatch.setattr(dag, 'build_persisted_git_history_cache', walk)
    return calls


def _dangling(out: dict) -> bool:
    return any('missing.md' in w['warning']['error'] for w in out['refWarnings'])


@pytest.mark.spawns_process
def test_moved_tips_keep_then_flip_a_dangling_ref_without_a_walk(git_tree, capsys, counts, monkeypatch) -> None:
    calls = _forbid_history_walks(monkeypatch)
    _write(git_tree, 'other.txt', 'y\n')
    _commit(git_tree, 'other.txt', 'unrelated')
    counts.reset()
    out, _ = _main(git_tree, capsys)
    assert _dangling(out) and counts.ref_checks == 0
    assert len(calls) == 1

    _write(git_tree, 'state/handoffs/missing.md', 'gone soon\n')
    _commit(git_tree, 'state/handoffs/missing.md', 'add')
    (git_tree / 'state/handoffs/missing.md').unlink()
    counts.reset()
    out, _ = _main(git_tree, capsys)
    assert not _dangling(out) and counts.ref_checks == 1


@pytest.mark.spawns_process
def test_a_validator_edit_rechecks_a_dangling_ref_without_a_walk(git_tree, capsys, counts, monkeypatch) -> None:
    calls = _forbid_history_walks(monkeypatch)
    _edit_validator(git_tree)
    counts.reset()
    out, _ = _main(git_tree, capsys)
    assert _dangling(out) and counts.ref_checks == 1
    assert calls == []


def test_a_history_lookup_git_cannot_answer_is_never_stored(tree, capsys, monkeypatch) -> None:
    from coordinator_core.git import run as git_run

    _seed(tree)
    _write(tree, '.git/refs/heads/main', 'a' * 40 + '\n')  # a repo with history to ask about
    monkeypatch.setattr(dag, 'build_persisted_git_history_cache', lambda r, timeout_s=15.0: None)
    monkeypatch.setattr(git_run, 'run_git', lambda args, **k: git_run.GitResult(-1, '', '', True))
    out, _ = _main(tree, capsys)
    assert 'state/handoffs/a.md' in _not_clean_files(out)
    assert 'state/handoffs/a.md' not in _stored(tree)['files']
    assert _stored(tree)['seen'] == {}

    monkeypatch.setattr(git_run, 'run_git', lambda args, **k: git_run.GitResult(0, '', '', False))
    _main(tree, capsys)
    assert _stored(tree)['files']['state/handoffs/a.md']['h']


def test_roadmap_override_env_change_revalidates_everything(tree, capsys: pytest.CaptureFixture[str], counts, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tree)
    _sweep(tree, capsys)
    counts.reset()
    monkeypatch.setenv(lint_tree._ROADMAP_ENV, '1')
    _sweep(tree, capsys)
    assert counts.validated >= 5


def test_handoff_ref_target_created_then_deleted(tree, capsys: pytest.CaptureFixture[str], counts) -> None:
    _seed(tree)
    first = _sweep(tree, capsys)
    assert any('missing.md' in w['warning']['error'] for w in first['refWarnings'])

    counts.reset()
    _handoff(tree, 'missing.md', 'id-m')
    second = _sweep(tree, capsys)
    assert not any('missing.md' in w['warning']['error'] for w in second['refWarnings'])
    assert counts.ref_checks >= 2  # a.md (dependency changed) and the new file itself

    counts.reset()
    (tree / 'state/handoffs/missing.md').unlink()
    third = _sweep(tree, capsys)
    assert any('missing.md' in w['warning']['error'] for w in third['refWarnings'])
    assert third['refWarnings'] == first['refWarnings']


def test_strict_refs_promotes_stored_warnings_without_revalidating(tree, capsys: pytest.CaptureFixture[str], counts) -> None:
    _seed(tree)
    loose = _sweep(tree, capsys)
    counts.reset()
    strict = _sweep(tree, capsys, strict=True)
    assert counts.validated == 0 and counts.ref_checks == 0
    assert strict['refWarnings'] == []
    a = _by_file(strict)['state/handoffs/a.md']
    assert any('missing.md' in e['error'] for e in a['errors'])
    assert loose['refWarnings'][0]['warning'] in a['errors']


def test_handoff_id_change_elsewhere_revalidates_id_dependents(tree, capsys: pytest.CaptureFixture[str], counts) -> None:
    _seed(tree)
    _handoff(tree, 'c.md', 'id-c', 'predecessor_id: id-b\npredecessor: state/handoffs/b.md\n')
    first = _sweep(tree, capsys)
    assert not any('id-b' in w['warning']['error'] for w in first['refWarnings'])

    counts.reset()
    _handoff(tree, 'b.md', 'id-b-renamed')
    second = _sweep(tree, capsys)
    assert any('predecessor_id "id-b"' in w['warning']['error'] for w in second['refWarnings'])
    assert counts.ref_checks >= 2  # b.md (edited) and c.md (id-index digest moved)


def test_unrelated_handoff_id_change_leaves_id_free_entries_alone(tree, capsys: pytest.CaptureFixture[str], counts) -> None:
    _seed(tree)
    _handoff(tree, 'c.md', 'id-c', 'predecessor_id: id-b\npredecessor: state/handoffs/b.md\n')
    _sweep(tree, capsys)
    counts.reset()
    _handoff(tree, 'b.md', 'id-b-renamed')
    _sweep(tree, capsys)
    assert counts.ref_checks == 2  # b.md (edited) and c.md (id ref); a.md carries no id ref


def test_ref_tips_change_rechecks_history_negative_entries_only(tree, capsys: pytest.CaptureFixture[str], counts, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tree)
    tips = {'v': 'tips-a'}
    monkeypatch.setattr(git_state, 'digest_ref_tips', lambda *read: tips['v'])
    _sweep(tree, capsys)
    counts.reset()
    _sweep(tree, capsys)
    assert counts.ref_checks == 0  # tips unchanged

    tips['v'] = 'tips-b'
    _sweep(tree, capsys)
    assert counts.ref_checks == 1  # a.md only; b.md rests on no negative history answer

    counts.reset()
    _sweep(tree, capsys)
    assert counts.ref_checks == 0


def test_unreadable_ref_tips_always_recheck_history_negative_entries(tree, capsys: pytest.CaptureFixture[str], counts, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tree)
    monkeypatch.setattr(git_state, 'digest_ref_tips', lambda *read: None)
    _sweep(tree, capsys)
    counts.reset()
    _sweep(tree, capsys)
    assert counts.ref_checks == 1


def test_non_ascii_and_nested_hints_round_trip_through_the_store(tree, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(tree)
    cold = _sweep(tree, capsys)
    stored = json.loads((tree / '.git' / lint_tree._STORE_NAME).read_text(encoding='utf-8'))
    assert 'docs/plans/p1.md' in stored['files']
    assert 'é' in json.dumps(cold, ensure_ascii=False)
    assert _sweep(tree, capsys) == cold
    for violation in cold['violations']:
        for err in violation['errors']:
            assert set(err) >= {'field', 'error'}


def test_outcome_that_does_not_round_trip_is_never_stored(tree, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(tree)
    real = sv.validate_frontmatter_obj

    def odd(fm, schema):
        result = real(fm, schema)
        if fm.get('title') == 'two':
            return {'ok': False, 'errors': [{'field': 'f', 'error': 'e', 'hint': ('a', 'b')}]}
        return result

    monkeypatch.setattr(sv, 'validate_frontmatter_obj', odd)
    cold = _sweep(tree, capsys)
    stored = json.loads((tree / '.git' / lint_tree._STORE_NAME).read_text(encoding='utf-8'))
    assert 'docs/plans/p2.md' not in stored['files']
    assert _sweep(tree, capsys) == cold


@pytest.mark.parametrize('garbage', [
    'not json at all',
    '[]',
    '{"v": 99}',
    '{"v": 1, "env": 1, "code": {}, "sfiles": {}, "files": {}, "hids": {}}',
    '{"v": 1, "env": "0", "code": {}, "sfiles": {}, "files": {"docs/plans/p1.md": 7}, "hids": {}}',
])
def test_corrupt_or_foreign_store_rebuilds_silently(tree, capsys: pytest.CaptureFixture[str], garbage) -> None:
    _seed(tree)
    cold = _sweep(tree, capsys)
    (tree / '.git' / lint_tree._STORE_NAME).write_text(garbage, encoding='utf-8')
    rebuilt = _sweep(tree, capsys)
    assert rebuilt == cold
    assert capsys.readouterr().err == ''
    json.loads((tree / '.git' / lint_tree._STORE_NAME).read_text(encoding='utf-8'))


def test_foreign_code_fingerprint_rebuilds(tree, capsys: pytest.CaptureFixture[str], counts) -> None:
    _seed(tree)
    cold = _sweep(tree, capsys)
    store = tree / '.git' / lint_tree._STORE_NAME
    data = json.loads(store.read_text(encoding='utf-8'))
    first = next(iter(data['code']))
    data['code'][first] = [1, 1, 'foreign']
    store.write_text(json.dumps(data), encoding='utf-8')
    counts.reset()
    assert _sweep(tree, capsys) == cold
    assert counts.validated == len(_not_clean_files(cold))


def test_inert_without_a_git_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / 'nogit'
    _seed(root)
    out = _sweep(root, capsys)
    assert out['violations']
    assert list(root.glob('**/agent-klabauter-lint-tree.json')) == []


def test_roadmap_env_name_matches_the_validator_constant() -> None:
    assert lint_tree._ROADMAP_ENV == sv._ROADMAP_GRAPH_OVERRIDE_ENV_VAR


def test_first_claim_wins_when_two_globs_match(tree, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(tree)
    out = _sweep(tree, capsys)
    files = [v['file'] for v in out['violations']]
    assert len(files) == len(set(files))


def test_sidecars_yaml_and_directory_index_are_skipped(tree, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tree, 'docs/plans/p1.prior-art-check.md', _record('x: 1\n'))
    _write(tree, 'docs/plans/data.yaml', 'a: 1\n')
    _write(tree, 'docs/plans/INDEX.md', 'no frontmatter\n')
    out = _sweep(tree, capsys)
    assert out['ok'] and out['violations'] == []


def test_redirects_index_is_skipped_by_the_tree_sweep(tree, capsys: pytest.CaptureFixture[str]) -> None:
    # DoE 2026-11-15: --file skipped REDIRECTS.md but the --json tree walk still swept it.
    _write(tree, 'docs/plans/REDIRECTS.md', '# redirect index\n')
    _write(tree, 'state/handoffs/REDIRECTS.md', '# redirect index\n')
    out = _sweep(tree, capsys)
    assert not any(v['file'].endswith('REDIRECTS.md') for v in out['violations'])


def test_generated_and_verification_notes_are_skipped_by_the_sweep_and_file(tree, capsys: pytest.CaptureFixture[str]) -> None:
    skipped = ['state/handoffs/OPEN-BATONS.md', 'docs/plans/2026-11/p1-8a0ad1.verification.md']
    for rel in skipped:
        _write(tree, rel, '# not a record\n')
    _write(tree, 'docs/plans/2026-11/p2-verification.md', '# no frontmatter\n')
    out = _sweep(tree, capsys)
    assert {v['file'] for v in out['violations']} == {'docs/plans/2026-11/p2-verification.md'}
    for rel in skipped:
        capsys.readouterr()
        assert lint_tree.main(['--root', str(tree), '--file', str(tree / rel), '--json']) == 0, rel


def test_plan_adjacent_evidence_yaml_is_not_swept_but_plan_md_is(tree, capsys: pytest.CaptureFixture[str]) -> None:
    _write(tree, 'docs/plans/2026-11/p1-8a0ad1.evidence.yaml', 'title: x\nstatus: bogus\n')
    _write(tree, 'docs/plans/2026-11/p1-8a0ad1.md', _record('title: "Plan"\nstatus: "bogué中"\n'))
    out = _sweep(tree, capsys)
    files = {v['file'] for v in out['violations']}
    assert 'docs/plans/2026-11/p1-8a0ad1.md' in files
    assert not any(f.endswith('.evidence.yaml') for f in files)


def test_human_output_and_exit_code(tree, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(tree)
    capsys.readouterr()
    rc = lint_tree.run(str(tree), as_json=False, strict_refs=False)
    text = capsys.readouterr().out
    assert rc == 1
    assert text.startswith('lint-frontmatter: ') and 'violation(s) (root: ' in text
    assert 'dangling handoff-DAG ref warning(s)' in text


def test_main_routes_non_tree_argv_to_schema_validate(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = {}
    monkeypatch.setattr(sv, 'main', lambda argv: seen.setdefault('argv', argv) and 7)
    assert lint_tree.main(['--file', 'x.md']) == 7
    assert seen['argv'] == ['--file', 'x.md']
    assert lint_tree.main(['--root']) == 7


def test_main_rejects_a_root_that_is_not_a_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert lint_tree.main(['--root', str(tmp_path / 'absent'), '--json']) == 2
    assert 'does not resolve to a directory' in capsys.readouterr().err


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_warm_run_in_a_fresh_interpreter_never_imports_the_validator(tree, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(tree)
    cold = _sweep(tree, capsys)
    probe = (
        "import sys, json\n"
        "from coordinator_core.frontmatter import lint_tree\n"
        "rc = lint_tree.main(['--root', sys.argv[1], '--json'])\n"
        "sys.stderr.write(json.dumps({'sv': 'coordinator_core.frontmatter.schema_validate' in sys.modules,"
        " 'dag': 'coordinator_core.dag' in sys.modules, 'rc': rc}))\n"
    )
    yaml_spec = importlib.util.find_spec('yaml')
    if yaml_spec is None or not yaml_spec.submodule_search_locations:
        pytest.skip('PyYAML is not importable by the test interpreter')
    # The child must resolve yaml from the parent's location (user site or inherited path).
    yaml_root = os.path.dirname(list(yaml_spec.submodule_search_locations)[0])
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(_AGENT_KLABAUTER_ROOT), yaml_root]))
    # The fixture fingerprints private copies; the child fingerprints the real files. Content is
    # identical, so the first child run only restamps the store and the second replays warm.
    for _ in range(2):
        proc = subprocess.run(
            [sys.executable, '-c', probe, str(tree)], capture_output=True, text=True, env=env,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    flags = json.loads(proc.stderr.strip().splitlines()[-1])
    assert flags == {'sv': False, 'dag': False, 'rc': 1}
    assert json.loads(proc.stdout) == cold
