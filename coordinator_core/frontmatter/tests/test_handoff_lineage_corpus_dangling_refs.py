"""
Corpus lint: agent-klabauter's own state/handoffs/ + archive/handoffs/ must contain zero
dangling handoff lineage references.

Rationale: emit.cadence resolves every handoff's lineage fields (predecessor,
forked_from, origin_handoff, additional_predecessors[], and their ID companions
predecessor_id/origin_handoff_id) on EVERY run. A reference that can never
resolve — not on disk, not archived, not even in git history — costs a
tier-3 git-history subprocess probe on every single run forever, for no
payoff: nobody acts on it, because nothing surfaces it as a fact to fix. This
test is that surfacing: it runs once, at test time, and fails loud with the
offending file and the exact unresolvable value, so the rot gets fixed instead
of re-discovered at runtime cost on every cadence tick.

Reuses the corpus's own referential-integrity machinery rather than
reimplementing resolution:
  - coordinator_core.dag.check_lineage_reachability — PATH-field reachability
    (predecessor / forked_from / additional_predecessors[] / origin_handoff)
    via live-disk ∪ archive-on-disk ∪ git-history resolution. A target that
    was legitimately archived, or even later pruned from disk entirely but
    was once git-tracked, resolves via the archive-on-disk or git-history
    tier and is NOT a violation — only "provably never-existed" is.
  - coordinator_core.frontmatter.schema_validate._check_referential_integrity_id_refs
    — ID-field existence (predecessor_id / origin_handoff_id) against a local
    handoff_id index, plus the never-silently-disagree invariant.

Negative-spec: does NOT flag a reference to an archived handoff, nor a
path-field reference to a handoff since pruned from disk that was once
git-tracked (resolves via the git-history sentinel) — both are legitimate
history, not rot. Only flags a reference that is unresolvable in ALL
tiers (path fields) or absent from the on-disk handoff_id index (ID fields).
"""
from __future__ import annotations

import os
import posixpath
import subprocess
from pathlib import Path

from coordinator_core.dag import (
    GitHistoryCache,
    _git_history_is_complete,
    check_lineage_reachability,
    check_successor_edge,
    _LazyHandoffIdIndex,
)
from coordinator_core.testing import git_setup
from coordinator_core.frontmatter.schema_validate import (
    _build_handoff_id_index,
    _check_referential_integrity_id_refs,
    parse_frontmatter,
)

import pytest

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _iter_handoff_md_files() -> list[str]:
    """Every *.md under state/handoffs/ (flat) and archive/handoffs/ (recursive,
    flat AND month-foldered) — the same two shelves _build_handoff_id_index scans."""
    paths: list[str] = []
    for base in ('state/handoffs', 'archive/handoffs'):
        base_dir = _REPO_ROOT / base
        if not base_dir.is_dir():
            continue
        for root, _dirs, files in os.walk(base_dir):
            for name in sorted(files):
                if name.endswith('.md'):
                    paths.append(os.path.join(root, name))
    return sorted(paths)


@pytest.fixture(scope='module')
def parsed_corpus() -> list[tuple[str, str, dict]]:
    """[(abs_path, repo_rel, frontmatter)] for every handoff record, parsed once per module."""
    repo_root = str(_REPO_ROOT)
    records = []
    for abs_path in _iter_handoff_md_files():
        repo_rel = os.path.relpath(abs_path, repo_root).replace('\\', '/')
        content = Path(abs_path).read_text(encoding='utf-8')
        records.append((abs_path, repo_rel, parse_frontmatter(content)['frontmatter']))
    return records


_LINEAGE_PATH_FIELDS = ('predecessor', 'forked_from', 'origin_handoff', 'continued_into')


def _history_pathspecs(records: list[tuple[str, str, dict]], repo_root: str) -> list[str] | None:
    """trap: None (walk all history) when a reference climbs out via `..` or is absolute
    outside the repo, because tier 3's lookup keys are then unbounded."""
    specs = {'state/handoffs', 'archive/handoffs'}
    root = repo_root.replace('\\', '/').rstrip('/')
    for _abs, _rel, frontmatter in records:
        if not frontmatter:
            continue
        values = [frontmatter.get(f) for f in _LINEAGE_PATH_FIELDS]
        additional = frontmatter.get('additional_predecessors')
        if isinstance(additional, list):
            values.extend(additional)
        for raw in values:
            value = str(raw).strip().replace('\\', '/') if raw is not None else ''
            if not value or value in ('none', 'null'):
                continue
            if value.startswith(root + '/'):
                value = value[len(root) + 1:]
            norm = posixpath.normpath(value)
            if norm.startswith('..') or posixpath.isabs(norm) or norm == '.':
                return None
            if not norm.startswith(('state/handoffs/', 'archive/handoffs/')):
                specs.add(norm)
    return sorted(specs)


@pytest.fixture(scope='module')
def git_history_cache(parsed_corpus):
    """trap: not `build_git_history_cache`; its 2s budget returns None on this repo's history."""
    repo_root = str(_REPO_ROOT)
    specs = _history_pathspecs(parsed_corpus, repo_root)
    argv = ['git', '--no-optional-locks', '--literal-pathspecs', 'log', '--all', '--name-only',
            '--no-renames', '--pretty=format:']
    if specs is not None:
        argv += ['--', *specs]
    out = subprocess.run(
        argv,
        cwd=repo_root, capture_output=True, text=True, encoding='utf-8', errors='replace', check=True,
        timeout=300,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    ).stdout
    paths = {line.strip() for line in out.split('\n') if line.strip()}
    return GitHistoryCache(paths, _git_history_is_complete(repo_root))


def test_no_dangling_handoff_lineage_references_in_corpus(parsed_corpus, git_history_cache):
    """Every predecessor / forked_from / origin_handoff / additional_predecessors[]
    reference in agent-klabauter's own handoff corpus must resolve to a real artifact —
    live, archived, or (for path fields) provably once-git-tracked."""
    repo_root = str(_REPO_ROOT)

    failures: list[str] = []
    for abs_path, repo_rel, frontmatter in parsed_corpus:
        if not frontmatter:
            continue
        violations = check_lineage_reachability(
            frontmatter,
            repo_root,
            handoff_dir=os.path.dirname(abs_path),
            record_repo_rel_path=repo_rel,
            git_history_cache=git_history_cache,
        )
        for v in violations:
            failures.append(
                f'{repo_rel}: field "{v["field"]}" = "{v["value"]}" — {v["reason"]}'
            )

    assert not failures, (
        f'{len(failures)} dangling handoff lineage reference(s) found in agent-klabauter\'s '
        'own corpus (state/handoffs/ + archive/handoffs/). Point the field at an '
        'existing handoff, or clear it if the target was never authored:\n  '
        + '\n  '.join(failures)
    )


@pytest.fixture(scope='module')
def id_index() -> _LazyHandoffIdIndex:
    """Corpus handoff_id index for the resolver, built once on first lookup."""
    return _LazyHandoffIdIndex(str(_REPO_ROOT))


@pytest.fixture(scope='module')
def handoff_id_index() -> dict[str, str]:
    """handoff_id -> logical path index for the ID-field checks, built once per module."""
    return _build_handoff_id_index(str(_REPO_ROOT))


def test_no_dangling_successor_edges_in_corpus(parsed_corpus, git_history_cache, id_index):
    """No continued/superseded handoff may point at a successor that is absent
    or still a raw scaffold; a failure names each predecessor and its reversal."""
    repo_root = str(_REPO_ROOT)

    failures: list[str] = []
    for abs_path, repo_rel, frontmatter in parsed_corpus:
        if not frontmatter:
            continue
        for v in check_successor_edge(
            frontmatter,
            repo_root,
            repo_rel,
            handoff_dir=os.path.dirname(abs_path),
            git_history_cache=git_history_cache,
            id_index=id_index,
        ):
            failures.append(
                f'{v["predecessor"]}: continued_into "{v["value"]}" is {v["shape"]} -- {v["reversal"]}'
            )

    assert not failures, (
        f'{len(failures)} dangling successor edge(s) in the handoff corpus:\n  '
        + '\n  '.join(failures)
    )


_FILLED = (
    '---\nhandoff_id: hnd-s-000001\ntitle: A real title\nsummary: A real summary\n---\n\n'
    'Real body text.\n'
)
_SCAFFOLD = (
    '---\nhandoff_id: hnd-s-000002\ntitle: "PLACEHOLDER title"\nsummary: "PLACEHOLDER summary"\n---\n\n'
    '<!-- Replace with the real content -->\n'
)


def _pred(successor: str, extra: str = '') -> str:
    return (
        '---\nhandoff_id: hnd-p-000001\ndeployment_state: superseded\n'
        f'continued_into: {successor}\n{extra}---\n\nbody\n'
    )


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    _git(tmp_path, 'init', '-q')
    (tmp_path / 'state' / 'handoffs').mkdir(parents=True)
    return tmp_path


def _check(repo: Path, rel: str) -> list:
    fm = parse_frontmatter((repo / rel).read_text(encoding='utf-8'))['frontmatter']
    return check_successor_edge(fm, str(repo), rel, handoff_dir=str(repo / 'state' / 'handoffs'))


def test_successor_edge_absent_successor_names_predecessor_and_reversal(tmp_path):
    repo = _repo(tmp_path)
    rel = 'state/handoffs/2026-12-01-pred.md'
    (repo / rel).write_text(_pred('2026-12-01-missing.md'), encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'edge')
    [v] = _check(repo, rel)
    assert v['shape'] == 'absent' and v['predecessor'] == rel
    assert rel in v['reversal'] and 'one scoped commit' in v['reversal']
    assert _git(repo, 'rev-parse', 'HEAD') in v['reversal']


def test_successor_edge_unfilled_successor_is_a_violation(tmp_path):
    repo = _repo(tmp_path)
    rel = 'state/handoffs/2026-12-01-pred.md'
    (repo / rel).write_text(_pred('2026-12-01-succ.md'), encoding='utf-8')
    (repo / 'state/handoffs/2026-12-01-succ.md').write_text(_SCAFFOLD, encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'edge')
    [v] = _check(repo, rel)
    assert v['shape'] == 'unfilled'
    assert rel in v['reversal'] and 'one scoped commit' in v['reversal']


def test_successor_edge_filled_successor_is_no_violation(tmp_path):
    repo = _repo(tmp_path)
    rel = 'state/handoffs/2026-12-01-pred.md'
    (repo / rel).write_text(_pred('2026-12-01-succ.md'), encoding='utf-8')
    (repo / 'state/handoffs/2026-12-01-succ.md').write_text(_FILLED, encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'edge')
    assert _check(repo, rel) == []


def test_successor_edge_fails_open_only_on_a_resolver_oserror(tmp_path, monkeypatch):
    import coordinator_core.dag as dag

    repo = _repo(tmp_path)
    rel = 'state/handoffs/2026-12-01-pred.md'
    (repo / rel).write_text(_pred('2026-12-01-missing.md'), encoding='utf-8')

    def _oserror(*a, **k):
        raise OSError('resolver down')

    monkeypatch.setattr(dag, 'resolve_target', _oserror)
    assert _check(repo, rel) == []

    def _bug(*a, **k):
        raise RuntimeError('real bug')

    monkeypatch.setattr(dag, 'resolve_target', _bug)
    with pytest.raises(RuntimeError):
        _check(repo, rel)


def test_successor_edge_reversal_quotes_paths_with_spaces(tmp_path):
    repo = _repo(tmp_path)
    rel = 'state/handoffs/2026-12-01-my pred.md'
    (repo / rel).write_text(_pred('2026-12-01-missing.md'), encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'edge')
    [v] = _check(repo, rel)
    assert "'state/handoffs/2026-12-01-my pred.md'" in v['reversal']


def test_successor_edge_ignores_a_record_that_is_not_continued(tmp_path):
    fm = {'deployment_state': 'active', 'continued_into': 'x.md'}
    assert check_successor_edge(fm, str(tmp_path), 'state/handoffs/a.md') == []


def test_successor_edge_sha_is_the_edge_commit_after_a_later_edit(tmp_path):
    repo = _repo(tmp_path)
    rel = 'state/handoffs/2026-12-01-pred.md'
    (repo / rel).write_text(_pred('2026-12-01-missing.md'), encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'edge')
    edge = _git(repo, 'rev-parse', 'HEAD')
    (repo / rel).write_text(_pred('2026-12-01-missing.md') + 'unrelated edit\n', encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'later')
    assert _git(repo, 'rev-parse', 'HEAD') != edge
    [v] = _check(repo, rel)
    assert f'--source={edge}^' in v['reversal']


def test_successor_edge_archived_predecessor_reversal_restores_the_live_path(tmp_path):
    repo = _repo(tmp_path)
    live = 'state/handoffs/2026-12-01-pred.md'
    (repo / live).write_text(_pred('2026-12-01-missing.md').replace(
        'deployment_state: superseded', 'deployment_state: active').replace(
        'continued_into: 2026-12-01-missing.md\n', ''), encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'base')
    arch = 'archive/handoffs/2026-12/2026-12-01-pred.md'
    (repo / 'archive/handoffs/2026-12').mkdir(parents=True)
    _git(repo, 'mv', live, arch)
    (repo / arch).write_text(_pred('2026-12-01-missing.md'), encoding='utf-8')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'edge')
    [v] = _check(repo, arch)
    assert f'-- {live} &&' in v['reversal']
    assert f'git rm -q -- {arch}' in v['reversal']
    assert f'-- {live} {arch}' in v['reversal']


_ID_TO_PATH_COMPANION = {'predecessor_id': 'predecessor', 'origin_handoff_id': 'origin_handoff'}


def _id_warnings_without_path_companion(frontmatter: dict, warnings: list[dict]) -> list[dict]:
    """Dangling-ID warnings the record's own path companion does not cover.

    Corpus pruning deletes consumed handoffs, so an ID whose target was pruned
    no longer resolves in the on-disk index. The path field beside it still
    names the target, and test_no_dangling_handoff_lineage_references_in_corpus
    proves that path resolves (live, archived, or git history). An ID with no
    path companion has nothing else carrying its lineage and stays a finding.
    """
    kept = []
    for w in warnings:
        companion = _ID_TO_PATH_COMPANION.get(w['field'])
        value = frontmatter.get(companion) if companion else None
        if value is None or str(value).strip() in ('', 'none'):
            kept.append(w)
    return kept


def test_id_warning_filter_keeps_an_id_with_no_path_companion():
    warnings = [{'field': 'predecessor_id', 'error': 'x'}]
    assert _id_warnings_without_path_companion({'predecessor_id': 'hnd-x-000000'}, warnings) == warnings
    assert _id_warnings_without_path_companion(
        {'predecessor_id': 'hnd-x-000000', 'predecessor': 'none'}, warnings
    ) == warnings


def test_id_warning_filter_drops_an_id_whose_path_companion_is_set():
    warnings = [{'field': 'predecessor_id', 'error': 'x'}]
    fm = {'predecessor_id': 'hnd-x-000000', 'predecessor': '2026-08-01-x.md'}
    assert _id_warnings_without_path_companion(fm, warnings) == []


def test_no_dangling_handoff_id_references_in_corpus(parsed_corpus, handoff_id_index):
    """Every predecessor_id / origin_handoff_id reference must resolve to a
    known handoff_id in the local corpus, and must agree with its path-field
    companion when both are set (never-silently-disagree)."""
    dangling: list[str] = []
    disagreeing: list[str] = []
    for abs_path, repo_rel, frontmatter in parsed_corpus:
        if not frontmatter:
            continue
        errors, warnings = _check_referential_integrity_id_refs(frontmatter, handoff_id_index)
        for w in _id_warnings_without_path_companion(frontmatter, warnings):
            dangling.append(f'{repo_rel}: field "{w["field"]}" — {w["error"]}')
        for e in errors:
            disagreeing.append(f'{repo_rel}: field "{e["field"]}" — {e["error"]}')

    assert not dangling, (
        f'{len(dangling)} dangling handoff_id reference(s) found in agent-klabauter\'s own '
        'corpus. The target is absent from the local handoff_id index — either it '
        'was never authored (repoint or clear the *_id field) or it was pruned '
        'from disk (null the *_id field; the path-field companion still carries '
        'the git-history-resolvable lineage):\n  ' + '\n  '.join(dangling)
    )
    assert not disagreeing, (
        f'{len(disagreeing)} predecessor/predecessor_id (or origin_handoff/'
        'origin_handoff_id) disagreement(s) found — the ID companion resolves to '
        'a DIFFERENT artifact than its path-field companion names:\n  '
        + '\n  '.join(disagreeing)
    )


_BASE_SPECS = ['archive/handoffs', 'state/handoffs']


def _rec(**frontmatter) -> list[tuple[str, str, dict]]:
    return [('/abs/x.md', 'state/handoffs/x.md', frontmatter)]


def test_history_pathspecs_baseline_is_the_two_handoff_shelves():
    assert _history_pathspecs(_rec(predecessor='state/handoffs/a.md'), '/repo') == _BASE_SPECS
    assert _history_pathspecs(_rec(predecessor='none', forked_from=None), '/repo') == _BASE_SPECS


def test_history_pathspecs_adds_non_handoff_path_and_strips_repo_root_prefix():
    got = _history_pathspecs(
        _rec(predecessor='docs/other/a.md', additional_predecessors=['/repo/plans/b.md']), '/repo'
    )
    assert got == sorted(_BASE_SPECS + ['docs/other/a.md', 'plans/b.md'])


@pytest.mark.parametrize('ref', ['../outside/a.md', '/elsewhere/a.md', 'state/../../a.md', '.'])
def test_history_pathspecs_unbounded_reference_walks_all_history(ref):
    assert _history_pathspecs(_rec(predecessor=ref), '/repo') is None
    assert _history_pathspecs(_rec(additional_predecessors=[ref]), '/repo') is None
