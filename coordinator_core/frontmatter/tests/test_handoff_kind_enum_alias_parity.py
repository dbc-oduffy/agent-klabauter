"""Read-time handoff kind aliases agree in schema validation and lint."""
from __future__ import annotations

import pytest

from coordinator_core.frontmatter.baton_class import _PRE_RENAME_ALIASES
from coordinator_core.frontmatter.schema_validate import (
    _SCHEMAS_DIR,
    _run_single_file_check,
    _tolerate_handoff_kind_aliases,
    _tolerate_handoff_kind_aliases_in_result,
    _validate_json_schema_node,
    validate_frontmatter,
    validate_frontmatter_obj,
)
from pathlib import Path

_CANONICAL_KIND_VALUES = [
    'session-handoff',
    'spinoff',
    'roadmap-baton',
    'goal-seed',
    'roadmap-seed',
    'recovery',
]

_GARBAGE_KIND_VALUES = [
    'spinoff-roadmap-typo',
    'not-a-kind',
    '',
]

_HANDOFF_KIND_SCHEMA = {
    'x-schema-name': 'handoff',
    'type': 'object',
    'properties': {
        'kind': {'enum': _CANONICAL_KIND_VALUES},
    },
}


def _schema_validate_accepts(raw_kind: str) -> bool:
    frontmatter = {'kind': raw_kind}
    shape_errors = _validate_json_schema_node(frontmatter, _HANDOFF_KIND_SCHEMA, _HANDOFF_KIND_SCHEMA, '')
    shape_errors = _tolerate_handoff_kind_aliases(
        shape_errors, 'handoff', _HANDOFF_KIND_SCHEMA, frontmatter
    )
    return not any(e['field'] == 'kind' for e in shape_errors)


def _lint_obj_path_accepts(raw_kind: str) -> bool:
    frontmatter = {'kind': raw_kind}
    result = _tolerate_handoff_kind_aliases_in_result(
        validate_frontmatter_obj(frontmatter, _HANDOFF_KIND_SCHEMA),
        'handoff', _HANDOFF_KIND_SCHEMA, frontmatter,
    )
    if result.get('ok'):
        return True
    return not any(e['field'] == 'kind' for e in (result.get('errors') or []))


_ALL_KIND_VALUES = _CANONICAL_KIND_VALUES + list(_PRE_RENAME_ALIASES.keys()) + _GARBAGE_KIND_VALUES


class TestHandoffKindEnumAliasParity:
    def test_canonical_values_accepted_by_schema(self) -> None:
        for raw_kind in _CANONICAL_KIND_VALUES:
            assert _schema_validate_accepts(raw_kind)

    def test_pre_rename_aliases_accepted_by_schema(self) -> None:
        for raw_kind in _PRE_RENAME_ALIASES:
            assert _schema_validate_accepts(raw_kind)

    def test_garbage_values_rejected_by_schema(self) -> None:
        for raw_kind in _GARBAGE_KIND_VALUES:
            assert not _schema_validate_accepts(raw_kind)


class TestLintReadPathParity:

    @pytest.mark.parametrize('raw_kind', _ALL_KIND_VALUES)
    def test_lint_read_path_matches_main_read_path(self, raw_kind) -> None:
        main_verdict = _schema_validate_accepts(raw_kind)
        lint_verdict = _lint_obj_path_accepts(raw_kind)
        assert lint_verdict == main_verdict, (
            f'kind={raw_kind!r}: validate_frontmatter accepts={main_verdict}, '
            f'lint --file/tree-walk accepts={lint_verdict} — the two READ paths '
            'have diverged on the handoff kind vocabulary.'
        )

    def test_every_alias_the_main_path_tolerates_is_tolerated_by_lint(self) -> None:
        for raw_kind in _PRE_RENAME_ALIASES:
            assert _schema_validate_accepts(raw_kind)
            assert _lint_obj_path_accepts(raw_kind), (
                f'{raw_kind!r} is tolerated by validate_frontmatter but rejected '
                'by the lint read path'
            )

    def test_garbage_rejected_by_both_read_paths(self) -> None:
        for raw_kind in _GARBAGE_KIND_VALUES:
            assert not _schema_validate_accepts(raw_kind)
            assert not _lint_obj_path_accepts(raw_kind)

    def test_lint_adapter_leaves_non_kind_errors_untouched(self) -> None:
        frontmatter = {'kind': 'spinoff-roadmap', 'title': 123}
        schema = {
            'x-schema-name': 'handoff',
            'type': 'object',
            'properties': {
                'kind': {'enum': _CANONICAL_KIND_VALUES},
                'title': {'type': 'string'},
            },
        }
        result = _tolerate_handoff_kind_aliases_in_result(
            validate_frontmatter_obj(frontmatter, schema), 'handoff', schema, frontmatter,
        )
        assert result['ok'] is False
        error_fields = [e['field'] for e in result['errors']]
        assert 'kind' not in error_fields
        assert 'title' in error_fields


def _write_handoff(repo_root, raw_kind: str, extra_frontmatter: str = ''):
    handoff_dir = repo_root / 'state' / 'handoffs'
    handoff_dir.mkdir(parents=True, exist_ok=True)
    path = handoff_dir / '2026-07-10-legacy-baton.md'
    path.write_text(
        '---\n'
        'title: "legacy baton"\n'
        'created: 2026-07-10\n'
        'branch: "work/test"\n'
        'status: open\n'
        'predecessor: null\n'
        f'kind: {raw_kind}\n'
        'category: roadmap\n'
        'summary: "legacy baton carrying a pre-D1 kind spelling"\n'
        'roadmap_id: "legacy-2026-07-10"\n'
        'stub_id: "legacy-01"\n'
        'wave: 1\n'
        'blocks: []\n'
        'blocked_by: []\n'
        f'{extra_frontmatter}'
        '---\n\n'
        '# legacy baton\n',
        encoding='utf-8',
    )
    return path


class TestLintFileEndToEnd:

    def test_file_mode_accepts_legacy_spinoff_roadmap(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        path = _write_handoff(tmp_path, 'spinoff-roadmap')
        exit_code = _run_single_file_check(str(tmp_path), str(path), False)
        captured = capsys.readouterr()
        assert exit_code == 0, (
            f'lint-frontmatter --file rejected a legacy spinoff-roadmap baton:\n'
            f'{captured.out}{captured.err}'
        )

    def test_file_mode_still_rejects_a_genuinely_invalid_kind(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        # A declared kind no schema registers opts out of path-glob routing
        # (match_schema), so `type: handoff` routes the record to the handoff
        # schema, where the kind enum is what rejects the garbage value.
        path = _write_handoff(tmp_path, 'definitely-not-a-kind', 'type: handoff\n')
        exit_code = _run_single_file_check(str(tmp_path), str(path), False)
        captured = capsys.readouterr()
        assert exit_code == 1, (
            'lint-frontmatter --file accepted a garbage kind — tolerance widened '
            f'past the alias table:\n{captured.out}{captured.err}'
        )
        assert 'kind' in captured.err


class TestSpinoffRoadmapRegression:

    def test_spinoff_roadmap_validates_clean_against_real_schema(self) -> None:
        schema_path = _SCHEMAS_DIR / 'handoff.schema.json'
        fm_dict = {
            'title': 'test handoff',
            'created': '2026-07-31',
            'branch': 'work/test',
            'status': 'active',
            'predecessor': None,
            'kind': 'spinoff-roadmap',
        }
        errors = validate_frontmatter(fm_dict, schema_path)
        kind_errors = [e for e in errors if e['field'] == 'kind']
        assert kind_errors == [], f'spinoff-roadmap should validate clean, got: {kind_errors}'
