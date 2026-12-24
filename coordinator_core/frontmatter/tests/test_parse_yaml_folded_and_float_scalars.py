"""The restricted parser reads folded plain scalars and decimals as PyYAML does."""

from __future__ import annotations

import copy

import pytest
import yaml

from coordinator_core.frontmatter import schema_validate as sv


@pytest.mark.parametrize('text', [
    'result: see the\n  foo/bar.py:2 for detail\n',
    'result: see the\n  foo/bar.py:2 for detail\nnext: 1\n',
    'result: one\n  two\n\n  three\n',
    'result: one\n    two # a comment\nnext: x\n',
    'items:\n  - see the\n    foo/bar.py:2 x\n  - second\n',
    'items:\n  - name: see the\n      foo/bar.py:2 x\n    other: y\n  - name: z\n',
    'outer:\n  key: see\n    a.py:3 - and\n    - this\n  after: 1\n',
    'question:\n  see the\n  foo/bar.py:2 for detail\n',
    'question:\n  see the\n  foo/bar.py:2 for detail\nnext: 1\n',
    'question:\n  foo/bar.py:2\nnext: 1\n',
    'question:\n\n  # note\n  see the\n\n    foo/bar.py:2 x # tail\nnext: 1\n',
    'question: # note\n    see the\n  a.py:2 - and\n  - this\n',
    'outer:\n  question:\n    see the\n    a.py:2 x\n  after: 1\n',
    'items:\n  - question:\n      see the\n      a.py:2 x\n    other: y\n',
])
def test_plain_continuation_matches_pyyaml(text: str) -> None:
    assert sv.parse_yaml(text) == yaml.safe_load(text)


@pytest.mark.parametrize('text', [
    'key: one\n  two: three\n',
    'key: one\n  a.py:2\n  two: three\n',
    'key: one\n  trailing:\n',
])
def test_indented_mapping_under_a_plain_scalar_is_not_folded(text: str) -> None:
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(text)
    assert sv.parse_yaml(text)['key'] == 'one'
    assert len(sv.parse_yaml(text)) > 1


@pytest.mark.parametrize('text', [
    'key:\n  one\n  two: three\n',
    'key:\n  one # c\n  two\n',
])
def test_scalar_on_the_next_line_followed_by_invalid_lines_is_not_folded(text: str) -> None:
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(text)
    assert sv.parse_yaml(text)['key'] != 'one'


def test_duplicate_key_after_a_folded_scalar_is_still_reported() -> None:
    dups: list[str] = []
    sv.parse_yaml('a: see\n  b.py:2 x\na: again\n', dup_keys=dups)
    assert dups == ['a']


def test_decimal_is_a_number_and_quoted_decimal_is_a_string() -> None:
    parsed = sv.parse_yaml("a: 1.0\nb: '1.0'\nc: 1.10\nd: [2.0]\ne: 1.0.0\n")
    assert parsed == {'a': 1.0, 'b': '1.0', 'c': 1.1, 'd': [2.0], 'e': '1.0.0'}
    assert isinstance(parsed['a'], float) and isinstance(parsed['d'][0], float)
    assert str(parsed['c']) == '1.10'
    assert str(copy.deepcopy(parsed)['c']) == '1.10'
    assert yaml.safe_dump({'c': parsed['c']}) == 'c: 1.10\n'


def _errors(text: str, properties: dict) -> list:
    schema = {'type': 'object', 'properties': properties}
    result = sv.validate_frontmatter_obj(sv.parse_yaml(text), schema)
    return result.get('errors', [])


@pytest.mark.parametrize('spec', [
    {'type': 'number', 'minimum': 1, 'maximum': 5},
    {'type': 'string', 'pattern': r'^\d+\.\d+$'},
    {'type': ['string', 'null']},
    {'anyOf': [{'type': 'string', 'maxLength': 4}, {'type': 'null'}]},
    {'enum': ['1.10']},
    {'const': '1.10'},
])
def test_written_decimal_satisfies_what_the_schema_declares(spec: dict) -> None:
    assert _errors('v: 1.10\n', {'v': spec}) == []


def test_string_items_accept_decimals_and_integer_still_refuses() -> None:
    assert _errors('v: [1.0]\n', {'v': {'type': 'array', 'items': {'type': 'string'}}}) == []
    assert _errors('v: 1.0\n', {'v': {'type': 'integer'}})


def test_quoted_decimal_still_fails_a_number_field() -> None:
    assert _errors("v: '1.0'\n", {'v': {'type': 'number'}})


@pytest.mark.parametrize('spec, ok', [('string', True), ('number', True), ('boolean', False)])
def test_legacy_dialect_reads_decimals_by_spec(spec: str, ok: bool) -> None:
    result = sv.validate_frontmatter_obj(sv.parse_yaml('v: 1.0\n'), {'required': {'v': spec}})
    assert result['ok'] is ok


def test_coverage_score_passes_the_research_schema_and_dates_stay_strings() -> None:
    schema = sv.load_schemas(sv._SCHEMAS_DIR)['research-synthesis']
    record = sv.parse_yaml('coverage_score: 1.0\ncreated: 2026-12-22\n')
    result = sv.validate_frontmatter_obj(record, schema)
    fields = {e['field'] for e in result.get('errors', [])}
    assert not fields & {'coverage_score', 'created'}


@pytest.mark.parametrize('rel, skipped', [
    ('state/handoffs/OPEN-BATONS.md', True),
    ('docs/plans/2026-12/p-a1.verification.md', True),
    ('docs/plans/2026-12/p-verification.md', False),
    ('docs/plans/2026-12/verification-of-p.md', False),
    ('docs/plans/2026-12/p.verification-notes.md', False),
])
def test_non_record_skip_list(rel: str, skipped: bool) -> None:
    assert sv._lint_is_sidecar_file(rel) is skipped
