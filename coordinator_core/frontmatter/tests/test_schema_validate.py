"""
Tests for coordinator_core.frontmatter.schema_validate.

Coverage targets (per task spec):
  - validate_frontmatter: happy path, required-field missing, enum violation
  - cross-field rules: summary >140 chars, deployment_state gates, spinoff-predecessor,
    category/summary required on post-cutoff handoffs, shipped_in, consumed_by,
    cost enum, roadmap_id kind-gate (blocks/blocked_by permitted on any kind),
    roadmap required fields, supersedes/forked_from kind-gate,
    additional_predecessors integrity, deliverable_id prefix, initiative non-empty
  - handoff-archived schema: no cross-field rules applied
  - schema_version fail-loud: raises SchemaVersionError on incompatible version
  - drift check: passes when matching DoE HEAD; raises SchemaDriftError on divergence
  - round-trip: mutation via primitives → yaml parse → validate_frontmatter
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest
import yaml

# Real-git spawn is load-bearing: the drift-check coverage (module docstring
# above) validates against a real DoE HEAD comparison -- a mocked git cannot
# exhibit true divergence/match against actual repo state. Per-test
# isolation for the fixtures that build throwaway repos.
pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
    pytest.mark.usefixtures("widened_foreign_git_timeout"),
]

from coordinator_core.frontmatter.primitives import (
    insert_fm_field,
    read_fm_field,
    rebuild,
    replace_fm_field,
    serialize_yaml_scalar,
    split_frontmatter,
)
# Moved `import datetime` to stdlib group (was after local imports).

from coordinator_core.frontmatter.schema_validate import (
    _cf_carried_items_shape,
    _cf_plan_tasks_disposition_shape,
    _cf_plan_tasks_writes_declared,
    _GLOB_OVERRIDES,
    _lint_is_sidecar_file,
    _plan_tasks_schema_without_pm_approved_required,
    _PLAN_TASKS_SCHEMA,
    _PLAN_TASKS_SCHEMA_DICT,
    _PLAN_TASKS_SCHEMA_GOVERNED_DICT,
    _SCHEMAS_DIR as _AGENT_KLABAUTER_SCHEMAS_DIR,
    _validate_json_schema_node,
    _validate_legacy_field,
    _validate_legacy_yaml_frontmatter,
    load_schemas,
    match_schema,
    SchemaDriftError,
    SchemaProbeUnavailableError,
    SchemaVersionError,
    check_plan_tasks_ordering,
    check_schema_ahead_of_doe,
    check_schema_drift,
    check_schema_drift_batch,
    describe,
    is_unowned,
    parse_frontmatter,
    parse_yaml,
    validate,
    validate_frontmatter,
    validate_frontmatter_obj,
    _cf_queue_disposition_shape,
    _is_agent_klabauter_vendored_schema,
    validate_memo_cross_fields,
    check_schema_drift_advisory,
    _parse_semver_tuple,
    _read_bump_class,
    _read_bump_note,
)
from coordinator_core.git_scope import foreign_repo_unusable_reason, reset_foreign_repo_probe_memo
from coordinator_core.testing.content_root import resolve_content_root
from coordinator_core.win_portability import no_console_creationflags

# The former node-oracle differential/parity suites (schema.js / schema-cli.js
# byte-parity, de-node Gate A straggler conversion) were retired 2026-07-24 (D1 of
# docs/plans/2026-07-24-python-ize-agent-klabauter-bin-oracles-doe-forwards-to.md) alongside
# the oracles themselves — coordinator/bin/lib/schema.js and coordinator/bin/schema-cli.js
# no longer exist anywhere in this repo or coordinator-content-repo, so there is nothing left to diff
# against, frozen golden or otherwise. schema_validate.py's/schema_cli.py's remaining
# standalone coverage (describe/validate behavioral cases, legacy-YAML-dialect field
# validator, cross-field rules, drift checks below) is unaffected — none of it depended
# on the node comparison.

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

_SCHEMAS_DIR = Path(__file__).parent.parent / 'schemas'
_HANDOFF_SCHEMA = _SCHEMAS_DIR / 'handoff.schema.json'
_HANDOFF_ARCHIVED_SCHEMA = _SCHEMAS_DIR / 'handoff-archived.schema.json'
_PLAN_SCHEMA = _SCHEMAS_DIR / 'plan.schema.json'
_SIZING_OBJECT_SCHEMA = _SCHEMAS_DIR / 'sizing-object.schema.json'
_RESEARCH_SYNTHESIS_SCHEMA = _SCHEMAS_DIR / 'research-synthesis.schema.json'
# Resolved via the canonical coordinator_core.testing.content_root pointer-file
# resolver — NOT a relative-sibling-checkout guess. A hardcoded
# parents[N]/'coordinator-content-repo' walk hardcodes both a checkout depth and a literal
# directory name; it resolves on exactly one machine/clone-layout and
# silently fails (or resolves the WRONG tree) on any other. May be None when
# the machine is unregistered — callers guard with
# `_DOE_REPO is None or not _DOE_REPO.exists()`.
_content_root_str = resolve_content_root()
_DOE_REPO = Path(_content_root_str) if _content_root_str else None


# ---------------------------------------------------------------------------
# Helper: minimal valid handoff dict (post-cutoff so cross-field rules fire)
# ---------------------------------------------------------------------------

def _valid_handoff(**overrides) -> dict:
    """Minimal valid handoff dict that passes all validations."""
    base = {
        'title': 'Test handoff',
        'created': '2026-07-05',
        'branch': 'work/test/2026-07-05',
        'status': 'open',
        'predecessor': 'state/handoffs/2026-07-04-prior.md',
        'kind': 'session-handoff',
        'category': 'infra',
        'summary': 'Short valid summary for test handoff',
    }
    base.update(overrides)
    return base


def _valid_archived_handoff(**overrides) -> dict:
    """Minimal valid archived handoff dict."""
    base = {
        'title': 'Archived handoff',
        'created': '2026-07-05',
        'branch': 'work/test/2026-07-05',
        'status': 'claimed',
        'predecessor': 'state/handoffs/2026-07-04-prior.md',
    }
    base.update(overrides)
    return base


def _valid_plan(**overrides) -> dict:
    """Minimal valid plan dict (required: title, created, author, status)."""
    base = {
        'title': 'Test plan',
        'created': '2026-08-06',
        'author': 'test-em',
        'status': 'draft',
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Schema file existence sanity
# ---------------------------------------------------------------------------

class TestSchemaFilesExist:
    def test_handoff_schema_present(self) -> None:
        assert _HANDOFF_SCHEMA.exists(), f'Schema not found: {_HANDOFF_SCHEMA}'

    def test_handoff_archived_schema_present(self) -> None:
        assert _HANDOFF_ARCHIVED_SCHEMA.exists(), f'Schema not found: {_HANDOFF_ARCHIVED_SCHEMA}'

    def test_handoff_schema_is_valid_json(self) -> None:
        data = json.loads(_HANDOFF_SCHEMA.read_text())
        assert data.get('x-schema-name') == 'handoff'

    def test_handoff_archived_schema_is_valid_json(self) -> None:
        data = json.loads(_HANDOFF_ARCHIVED_SCHEMA.read_text())
        assert data.get('x-schema-name') == 'handoff-archived'


# ---------------------------------------------------------------------------
# validate_frontmatter — happy path
# ---------------------------------------------------------------------------

class TestValidateFrontmatterHappyPath:
    def test_minimal_valid_handoff(self) -> None:
        errors = validate_frontmatter(_valid_handoff(), _HANDOFF_SCHEMA)
        assert errors == []

    def test_spinoff_valid(self) -> None:
        """A valid spinoff: predecessor=none, kind=spinoff."""
        fm = _valid_handoff(kind='spinoff', predecessor='none')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_minimal_valid_archived(self) -> None:
        errors = validate_frontmatter(_valid_archived_handoff(), _HANDOFF_ARCHIVED_SCHEMA)
        assert errors == []

    def test_extra_optional_fields_ok(self) -> None:
        fm = _valid_handoff(
            deployment_state='ready_to_fire',
            pickup_ready=True,
            session_goal='Ship the feature',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_pre_cutoff_handoff_no_category_required(self) -> None:
        """Handoffs before 2026-05-29 do not require category/summary."""
        fm = {
            'title': 'Old handoff',
            'created': '2026-05-01',
            'branch': 'main',
            'status': 'open',
            'predecessor': 'none',
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []


class TestHandoffIdIndexAliases:
    def _repo(self, tmp_path, files) -> dict[str, str]:
        from coordinator_core.frontmatter.schema_validate import _build_handoff_id_index

        for rel, text in files.items():
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding='utf-8')
        return _build_handoff_id_index(str(tmp_path))

    def test_alias_maps_to_holder_logical_key(self, tmp_path: Path) -> None:
        index = self._repo(tmp_path, {
            'state/handoffs/a.md': '---\nhandoff_id: hnd-new-bbbbbb\nhandoff_id_aliases:\n  - hnd-old-aaaaaa\n---\nb\n',
            'archive/handoffs/2026-10/z.md': '---\nhandoff_id: hnd-arc-cccccc\nhandoff_id_aliases: [hnd-oldarc-dddddd]\n---\nb\n',
        })
        assert index['hnd-new-bbbbbb'] == 'state/handoffs/a.md'
        assert index['hnd-old-aaaaaa'] == 'state/handoffs/a.md'
        assert index['hnd-oldarc-dddddd'] == 'state/handoffs/z.md'

    def test_live_id_outranks_alias_and_warns_not(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        index = self._repo(tmp_path, {
            'state/handoffs/a.md': '---\nhandoff_id: hnd-new-bbbbbb\nhandoff_id_aliases:\n  - hnd-old-aaaaaa\n---\nb\n',
            'archive/handoffs/2026-10/z.md': '---\nhandoff_id: hnd-old-aaaaaa\n---\nb\n',
        })
        assert index['hnd-old-aaaaaa'] == 'state/handoffs/z.md'
        assert capsys.readouterr().err == ''

    def test_alias_only_record_still_indexed(self, tmp_path: Path) -> None:
        index = self._repo(tmp_path, {'state/handoffs/a.md': '---\nhandoff_id_aliases:\n  - hnd-old-aaaaaa\n---\nb\n'})
        assert index == {'hnd-old-aaaaaa': 'state/handoffs/a.md'}


class TestHandoffIdPlaceholderPatternNarrow:
    """The placeholder-id-minting-guard
    narrow (`handoff.schema.json` MAJOR 4.0.0->5.0.0) had no negative-case
    tripwire: nothing asserted a placeholder-shaped id actually fails, or that
    a normal id still passes, so a future accidental widen of the pattern (or
    a refactor dropping the lookahead) would have no automated signal."""

    def test_placeholder_shaped_handoff_id_rejected(self) -> None:
        fm = _valid_handoff(handoff_id='hnd-placeholder-replace-with-x-abc123')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors != []

    def test_normal_handoff_id_accepted(self) -> None:
        fm = _valid_handoff(handoff_id='hnd-foo-bar-abc123')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []


# ---------------------------------------------------------------------------
# _validate_json_schema_node — `pattern` keyword
#
# Spec backlink: the `pattern` gap this class closes was found and escalated
# by TestHandoffIdPlaceholderPatternNarrow's xfail(strict=True) above (now a
# passing assertion) — every `pattern` in every schema this validator reads
# was previously decorative. Covers each pattern-bearing field CLASS named
# in the census (top-level scalar, array-item, nested gate_evidence[].ref),
# plus the negative-lookahead case named explicitly in the fix's spec.
# ---------------------------------------------------------------------------

class TestPatternKeyword:
    def test_negative_lookahead_placeholder_rejected(self) -> None:
        """hnd-placeholder-replace-with-x-abc123 must be REJECTED (lookahead)."""
        fm = _valid_handoff(handoff_id='hnd-placeholder-replace-with-x-abc123')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors != []

    def test_negative_lookahead_real_title_accepted(self) -> None:
        """hnd-real-title-abc123 must be ACCEPTED (does not trip the lookahead)."""
        fm = _valid_handoff(handoff_id='hnd-real-title-abc123')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_top_level_scalar_execution_authorized_sha_accept(self) -> None:
        fm = _valid_handoff(execution_authorized_sha='a' * 40)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_top_level_scalar_execution_authorized_sha_reject(self) -> None:
        fm = _valid_handoff(execution_authorized_sha='not-a-sha!')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert 'execution_authorized_sha' in fields

    def test_array_item_blocked_by_accept(self) -> None:
        fm = _valid_handoff(blocked_by=['some-token'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_array_item_blocked_by_reject_path_shaped(self) -> None:
        """blocked_by items must not look like a repo-relative .md path."""
        fm = _valid_handoff(blocked_by=['state/handoffs/2026-07-04-prior.md'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert any(f.startswith('blocked_by') for f in fields)

    def test_nested_gate_evidence_ref_accept(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'leg-1',
                'kind': 'commit-sha',
                'repo': 'agent-klabauter',
                'ref': 'a' * 40,
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_nested_gate_evidence_ref_reject(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'leg-1',
                'kind': 'commit-sha',
                'repo': 'agent-klabauter',
                'ref': 'not-hex!',
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert any('gate_evidence' in f for f in fields)

    def test_non_string_value_ignored(self) -> None:
        """A non-string value is not a pattern violation — it is ignored."""
        schema = {'type': ['string', 'null'], 'pattern': r'^[0-9]+$'}
        errors = _validate_json_schema_node(None, schema, schema, 'field')
        assert errors == []

    def test_uncompilable_pattern_fails_loud(self) -> None:
        schema = {'type': 'string', 'pattern': '[unterminated'}
        with pytest.raises(ValueError):
            _validate_json_schema_node('anything', schema, schema, 'field')

    def test_unanchored_partial_match_semantics(self) -> None:
        """pattern is unanchored per spec — a bare substring pattern with no
        ^/$ matches anywhere in the string (mirrors gate_evidence's
        test-node-id `::` pattern, which asserts containment, not shape)."""
        schema = {'type': 'string', 'pattern': '::'}
        assert _validate_json_schema_node('tests/foo.py::TestX::test_y', schema, schema, 'field') == []
        assert _validate_json_schema_node('no-separator-here', schema, schema, 'field') != []


# ---------------------------------------------------------------------------
# _validate_json_schema_node — `minLength`, `minItems`, `minimum`,
# `propertyNames` keywords
#
# Spec backlink: these four were found present-in-schema-but-unimplemented in
# the same code-review pass that surfaced TestPatternKeyword's gap above —
# same silently-decorative failure mode (an empty string / empty array /
# sub-minimum number / forbidden object key all passed validation exactly
# as a garbage `pattern` value used to).
# ---------------------------------------------------------------------------

class TestUniqueItemsKeyword:
    """`uniqueItems` arrived with plan.schema.json 2.5.0 (`review_signals`).
    It was implemented rather than allowlisted because an unimplemented
    keyword in a shipped schema validates as a silent no-op — the same
    decorative-keyword failure this whole section exists to close."""

    def test_duplicate_items_reject(self) -> None:
        schema = {'type': 'array', 'uniqueItems': True}
        errors = _validate_json_schema_node(['a', 'b', 'a'], schema, schema, 'field')
        assert errors != []
        assert any('uniqueItems' in e['error'] for e in errors)

    def test_distinct_items_accept(self) -> None:
        schema = {'type': 'array', 'uniqueItems': True}
        assert _validate_json_schema_node(['a', 'b'], schema, schema, 'field') == []

    def test_unhashable_members_compare_by_value(self) -> None:
        """Dict members must not raise on the set-based duplicate check —
        they compare by canonical JSON form, and key ORDER is not identity."""
        schema = {'type': 'array', 'uniqueItems': True}
        dupes = [{'k': 1, 'j': 2}, {'j': 2, 'k': 1}]
        assert _validate_json_schema_node(dupes, schema, schema, 'field') != []
        assert _validate_json_schema_node([{'k': 1}, {'k': 2}], schema, schema, 'field') == []

    def test_absent_or_false_keyword_is_inert(self) -> None:
        for schema in ({'type': 'array'}, {'type': 'array', 'uniqueItems': False}):
            assert _validate_json_schema_node(['a', 'a'], schema, schema, 'field') == []

    def test_non_array_value_ignored(self) -> None:
        schema = {'type': ['array', 'null'], 'uniqueItems': True}
        assert _validate_json_schema_node(None, schema, schema, 'field') == []


class TestContainsKeyword:
    """`contains` arrived with plan.schema.json 2.10.0, whose
    `gated_exit_criteria` uses four `contains` branches under `allOf` to
    require each fleet brightline be present. Implemented rather than
    allowlisted for the reason this whole section exists: the schema would
    have asserted the brightlines and enforced nothing.

    Both directions are pinned deliberately. `contains` is an EXISTENTIAL
    quantifier, and the easy mistake is to implement it as a universal one --
    an array where only SOME items match must ACCEPT, and a test suite that
    only checks the all-match and none-match cases cannot tell the two
    readings apart."""

    _BRIGHTLINE = {
        'contains': {
            'properties': {'brightline': {'const': 'multi-os-first-class'}},
            'required': ['brightline'],
        }
    }

    def test_one_matching_item_among_others_accepts(self) -> None:
        """The arm that distinguishes existential from universal: the
        non-matching sibling must not make this fail."""
        value = [{'brightline': 'work-vs-question-ratio'}, {'brightline': 'multi-os-first-class'}]
        assert _validate_json_schema_node(value, self._BRIGHTLINE, self._BRIGHTLINE, 'field') == []

    def test_no_matching_item_rejects(self) -> None:
        value = [{'brightline': 'work-vs-question-ratio'}]
        errors = _validate_json_schema_node(value, self._BRIGHTLINE, self._BRIGHTLINE, 'field')
        assert errors != []
        assert any('contains' in e['error'] for e in errors)

    def test_empty_array_rejects(self) -> None:
        """An empty array satisfies no existential claim -- and this is the
        shape a plan that omits every brightline actually authors."""
        errors = _validate_json_schema_node([], self._BRIGHTLINE, self._BRIGHTLINE, 'field')
        assert errors != []

    def test_item_missing_the_required_key_does_not_match(self) -> None:
        value = [{'other': 'multi-os-first-class'}]
        assert _validate_json_schema_node(value, self._BRIGHTLINE, self._BRIGHTLINE, 'field') != []

    def test_absent_keyword_is_inert(self) -> None:
        schema = {'type': 'array'}
        assert _validate_json_schema_node([{'brightline': 'anything'}], schema, schema, 'field') == []

    def test_non_array_value_ignored(self) -> None:
        schema = dict(self._BRIGHTLINE, type=['array', 'null'])
        assert _validate_json_schema_node(None, schema, schema, 'field') == []


class TestMinLengthKeyword:
    def test_top_level_scalar_accept(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{'leg_id': 'leg-1', 'kind': 'human', 'reason': 'not yet resolvable'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any('reason' in e['field'] and 'minLength' in e['error'] for e in errors)

    def test_nested_array_item_reject_empty_string(self) -> None:
        """gate_evidence.legs[].leg_id carries minLength: 1 — an empty string
        must be rejected at the nested array-item path."""
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{'leg_id': '', 'kind': 'human', 'reason': 'not yet resolvable'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert any('leg_id' in f for f in fields)

    def test_non_string_value_ignored(self) -> None:
        """A non-string value is not a minLength violation — it is ignored."""
        schema = {'type': ['string', 'null'], 'minLength': 1}
        errors = _validate_json_schema_node(None, schema, schema, 'field')
        assert errors == []

    def test_direct_accept_and_reject(self) -> None:
        schema = {'type': 'string', 'minLength': 3}
        assert _validate_json_schema_node('abc', schema, schema, 'field') == []
        assert _validate_json_schema_node('ab', schema, schema, 'field') != []


class TestMinItemsKeyword:
    def test_top_level_array_accept(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{'leg_id': 'leg-1', 'kind': 'human', 'reason': 'not yet resolvable'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any('legs' in e['field'] and 'minItems' in e['error'] for e in errors)

    def test_top_level_array_reject_empty(self) -> None:
        """gate_evidence.legs carries minItems: 1 — an empty array must reject."""
        fm = _valid_handoff(gate_evidence={'covers_prose': True, 'legs': []})
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert any('legs' in f for f in fields)

    def test_non_array_value_ignored(self) -> None:
        """A non-array value is not a minItems violation — it is ignored."""
        schema = {'type': ['array', 'null'], 'minItems': 1}
        errors = _validate_json_schema_node(None, schema, schema, 'field')
        assert errors == []

    def test_direct_accept_and_reject(self) -> None:
        schema = {'type': 'array', 'minItems': 2}
        assert _validate_json_schema_node([1, 2], schema, schema, 'field') == []
        assert _validate_json_schema_node([1], schema, schema, 'field') != []

    def test_max_items(self) -> None:
        schema = {'type': 'array', 'maxItems': 2}
        assert _validate_json_schema_node([1, 2], schema, schema, 'field') == []
        errors = _validate_json_schema_node([1, 2, 3], schema, schema, 'field')
        assert [e['error'] for e in errors] == ['array length 3 exceeds maxItems 2']


class TestMinimumKeyword:
    # Exercised against a synthetic schema rather than a live artifact schema:
    # handoff.schema.json's last `minimum` was carried_items[].carry_count,
    # removed with the carry counter (DR-268). The keyword still needs nested
    # array-item coverage regardless of which schema happens to use it.
    _NESTED = {
        'type': 'object',
        'properties': {
            'rows': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {'n': {'type': 'integer', 'minimum': 1}},
                },
            },
        },
    }

    def test_nested_array_item_accept(self) -> None:
        errors = _validate_json_schema_node({'rows': [{'n': 1}]}, self._NESTED, self._NESTED, 'fm')
        assert errors == []

    def test_nested_array_item_reject(self) -> None:
        errors = _validate_json_schema_node({'rows': [{'n': 0}]}, self._NESTED, self._NESTED, 'fm')
        fields = [e['field'] for e in errors]
        assert any('n' in f for f in fields)
        assert any('minimum' in e['error'] for e in errors)

    def test_bool_value_ignored(self) -> None:
        """A bool is not a minimum violation — JSON Schema numbers exclude
        booleans even though Python's bool subclasses int."""
        schema = {'type': ['boolean', 'integer'], 'minimum': 1}
        errors = _validate_json_schema_node(False, schema, schema, 'field')
        assert errors == []

    def test_direct_accept_and_reject(self) -> None:
        schema = {'type': 'integer', 'minimum': 1}
        assert _validate_json_schema_node(1, schema, schema, 'field') == []
        assert _validate_json_schema_node(0, schema, schema, 'field') != []

    # Restores the integration-level leg
    # (validate_frontmatter + a real vendored schema) that the rewrite above
    # lost. research-synthesis.schema.json's `coverage_score` (minimum: 1,
    # maximum: 5) is the vendored `minimum` usage exercised here.
    def test_via_validate_frontmatter_real_schema_reject(self) -> None:
        errors = validate_frontmatter(
            {'coverage_score': 0}, _RESEARCH_SYNTHESIS_SCHEMA,
        )
        fields = [e['field'] for e in errors]
        assert any('coverage_score' in f for f in fields)

    def test_via_validate_frontmatter_real_schema_accept(self) -> None:
        errors = validate_frontmatter(
            {'coverage_score': 3}, _RESEARCH_SYNTHESIS_SCHEMA,
        )
        assert not any('coverage_score' in e['field'] for e in errors)


class TestPropertyNamesKeyword:
    def test_nested_array_item_accept(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{'leg_id': 'leg-1', 'kind': 'human', 'reason': 'not yet resolvable'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any('propertyNames' in e.get('error', '') for e in errors)

    def test_nested_array_item_reject_forbidden_key(self) -> None:
        """gate_evidence.legs[] is propertyNames-blocked from carrying the
        four resolver-only keys (read_ok/observed/error/elapsed) — an author
        writing one directly must be rejected."""
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'leg-1', 'kind': 'human', 'reason': 'not yet resolvable',
                'observed': True,
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert any('observed' in f for f in fields)

    def test_direct_accept_and_reject(self) -> None:
        schema = {'type': 'object', 'propertyNames': {'not': {'enum': ['forbidden']}}}
        assert _validate_json_schema_node({'ok': 1}, schema, schema, 'field') == []
        assert _validate_json_schema_node({'forbidden': 1}, schema, schema, 'field') != []


class TestSiblingSchemaRef:
    """plan.schema's `tasks` and `row_build_gate` $ref plan-tasks.schema by its
    $id URL; it resolves against the vendored sibling, never raises."""

    _REF = 'https://coordinator.local/schemas/plan-tasks.schema.json#/properties/change_kind'

    def test_sibling_ref_enforces_the_target(self) -> None:
        schema = {'type': 'object', 'properties': {'k': {'$ref': self._REF}}}
        assert validate_frontmatter_obj({'k': 'code-edit'}, schema) == {'ok': True}
        bad = validate_frontmatter_obj({'k': 'bogus-kind'}, schema)
        assert [e['field'] for e in bad['errors']] == ['k']
        assert 'invalid enum value' in bad['errors'][0]['error']

    def test_plan_with_row_build_gate_validates(self) -> None:
        def gate(kind):
            return _valid_plan(row_build_gate=[{'when': {'change_kind': kind}, 'command': 'make'}])
        assert validate_frontmatter(gate('hook-edit'), _PLAN_SCHEMA) == []
        fields = [e['field'] for e in validate_frontmatter(gate('bogus-kind'), _PLAN_SCHEMA)]
        assert fields == ['row_build_gate[0].when.change_kind']

    def test_missing_pointer_and_unknown_file_fail_loud(self) -> None:
        for ref in (
            'https://coordinator.local/schemas/plan-tasks.schema.json#/properties/no_such',
            'https://coordinator.local/schemas/no-such.schema.json#/properties/x',
        ):
            schema = {'type': 'object', 'properties': {'k': {'$ref': ref}}}
            result = validate_frontmatter_obj({'k': 'x'}, schema)
            assert result['ok'] is False and result['errors'][0]['field'] == '_internal'


# ---------------------------------------------------------------------------
# validate_frontmatter — required fields
# ---------------------------------------------------------------------------

class TestRequiredFields:
    def test_missing_title(self) -> None:
        fm = _valid_handoff()
        del fm['title']
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert 'title' in fields

    def test_missing_created(self) -> None:
        fm = _valid_handoff()
        del fm['created']
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert 'created' in fields

    def test_missing_branch(self) -> None:
        fm = _valid_handoff()
        del fm['branch']
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert 'branch' in fields

    def test_missing_status(self) -> None:
        fm = _valid_handoff()
        del fm['status']
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert 'status' in fields

    def test_missing_predecessor(self) -> None:
        fm = _valid_handoff()
        del fm['predecessor']
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        fields = [e['field'] for e in errors]
        assert 'predecessor' in fields

    def test_predecessor_null_is_valid(self) -> None:
        """predecessor: null is allowed (nullable per anyOf)."""
        fm = _valid_handoff(kind='spinoff', predecessor=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        # predecessor=null with kind=spinoff is valid
        assert not any(e['field'] == 'predecessor' for e in errors)


# ---------------------------------------------------------------------------
# validate_frontmatter — enum violations
# ---------------------------------------------------------------------------

class TestEnumValidation:
    def test_invalid_status(self) -> None:
        fm = _valid_handoff(status='invalid_status')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'status' for e in errors)

    def test_invalid_kind(self) -> None:
        fm = _valid_handoff(kind='unknown-kind')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'kind' for e in errors)

    def test_invalid_deployment_state(self) -> None:
        fm = _valid_handoff(deployment_state='invalid_state')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'deployment_state' for e in errors)

    def test_invalid_category(self) -> None:
        """Out-of-enum category fails exactly once (the JSON-schema enum node, not a
        duplicate cross-field rule) and its hint names the legal values, so a
        present-but-wrong value (e.g. "feature") is diagnosable from the message alone.

        Spec backlink: cross-repo/inbox/2026-07-23-example-cockpit-repo-em-coordinator-doc-new-category-no-validation.md
        """
        fm = _valid_handoff(category='totally-wrong')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        category_errors = [e for e in errors if e['field'] == 'category']
        assert len(category_errors) == 1, f'Expected exactly one category error, got: {errors}'
        hint = category_errors[0]['hint']
        for legal in ['roadmap', 'infra', 'bug', 'docs', 'research', 'refactor', 'uncategorized', 'queue-derived-baton']:
            assert legal in hint, f'Expected hint to name "{legal}", got: {hint}'

    def test_valid_kind_values(self) -> None:
        """Covers all six D1 canonical kinds (baton-kind-vocabulary-one-axis-per-field C10) —
        session-handoff/spinoff/recovery were already covered pre-migration; roadmap-baton,
        goal-seed, and roadmap-seed are the D1 target names that replaced the retired
        spinoff-roadmap/spinoff-goal/spinoff-roadmap-creator spellings and previously had no
        positive coverage here.

        Spec backlink: coordinator-content-repo:pln-baton-kind-vocabulary-one-axis-d1ce8f § D1
        """
        for kind in ['session-handoff', 'spinoff', 'roadmap-baton', 'goal-seed', 'roadmap-seed', 'recovery']:
            if kind in ('spinoff', 'goal-seed', 'roadmap-seed'):
                fm = _valid_handoff(kind=kind, predecessor='none')
            elif kind == 'roadmap-baton':
                fm = _valid_handoff(
                    kind=kind,
                    roadmap_id='r-001',
                    stub_id='foo-1',
                    wave=1,
                    blocks=[],
                    blocked_by=[],
                )
            else:
                fm = _valid_handoff(kind=kind)
            errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
            kind_errors = [e for e in errors if e['field'] == 'kind']
            assert kind_errors == [], f'kind={kind} got unexpected errors: {kind_errors}'


# ---------------------------------------------------------------------------
# validate_frontmatter — type violations
# ---------------------------------------------------------------------------

class TestTypeValidation:
    def test_pickup_ready_must_be_boolean(self) -> None:
        fm = _valid_handoff(pickup_ready='yes')  # string, not bool
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'pickup_ready' for e in errors)

    def test_scope_must_be_array(self) -> None:
        fm = _valid_handoff(scope='not-a-list')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any('scope' in e['field'] for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — summary length cap (the key post-mutation gate)
# ---------------------------------------------------------------------------

class TestSummaryLengthCap:
    def test_summary_within_140_chars(self) -> None:
        fm = _valid_handoff(summary='x' * 140)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'summary' for e in errors)

    def test_summary_exactly_141_chars_fails(self) -> None:
        """Over-140-char summary is the canonical use case for post-mutation validation."""
        fm = _valid_handoff(summary='x' * 141)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'summary' and '140' in e['error'] for e in errors)

    def test_summary_200_chars_fails_with_count(self) -> None:
        fm = _valid_handoff(summary='a' * 200)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        summary_errors = [e for e in errors if e['field'] == 'summary' and 'exceeds' in e['error']]
        assert summary_errors
        assert '200' in summary_errors[0]['error']

    def test_summary_cap_skipped_pre_cutoff(self) -> None:
        """Pre-cutoff handoffs exempt from summary length rule."""
        fm = {
            'title': 'Old',
            'created': '2026-01-01',
            'branch': 'main',
            'status': 'open',
            'predecessor': 'none',
            'summary': 'x' * 200,  # would fail for post-cutoff
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'summary' and 'exceeds' in e['error'] for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — category/summary required post-cutoff
# ---------------------------------------------------------------------------

class TestPostCutoffRequired:
    def test_category_required_post_cutoff(self) -> None:
        fm = _valid_handoff()
        del fm['category']
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'category' for e in errors)

    def test_summary_required_post_cutoff(self) -> None:
        fm = _valid_handoff()
        del fm['summary']
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'summary' for e in errors)

    def test_category_empty_string_fails(self) -> None:
        fm = _valid_handoff(category='')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'category' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — deployment_state gates
# ---------------------------------------------------------------------------

class TestDeploymentStateGates:
    def test_awaiting_gate_requires_dependency(self) -> None:
        fm = _valid_handoff(deployment_state='awaiting_gate')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_dependency' and 'awaiting_gate' in e['error'] for e in errors)

    def test_awaiting_gate_with_dependency_ok(self) -> None:
        fm = _valid_handoff(deployment_state='awaiting_gate', gate_dependency='pcore-01 landing')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'gate_dependency' for e in errors)

    def test_awaiting_gate_with_blocked_by_ok(self) -> None:
        """C3: an awaiting_gate baton with an empty gate_dependency but a non-empty
        blocked_by list validates -- blocked_by is one of the three gate-naming fields."""
        fm = _valid_handoff(deployment_state='awaiting_gate', blocked_by=['stub-1'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'gate_dependency' for e in errors)

    def test_awaiting_gate_with_blocking_notes_ok(self) -> None:
        """C3: an awaiting_gate baton with an empty gate_dependency but a non-empty
        blocking_notes string validates -- the migration target field."""
        fm = _valid_handoff(deployment_state='awaiting_gate', blocking_notes='waiting on pcore-01')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'gate_dependency' for e in errors)

    def test_awaiting_gate_with_gate_notes_ok(self) -> None:
        """gate_notes is blocking_notes' current name (handoff schema 8.11.0); a baton
        authored with it names its gate and must validate."""
        fm = _valid_handoff(deployment_state='awaiting_gate', gate_notes='waiting on pcore-01')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'gate_dependency' for e in errors)

    def test_awaiting_gate_with_none_of_the_three_fails(self) -> None:
        """C3: an awaiting_gate baton with none of gate_dependency, blocked_by, or
        blocking_notes still fails -- the whole point of the rule surviving relaxation."""
        fm = _valid_handoff(deployment_state='awaiting_gate', blocked_by=[], blocking_notes='')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_dependency' and 'awaiting_gate' in e['error'] for e in errors)

    def test_ready_to_fire_with_dependency_fails(self) -> None:
        fm = _valid_handoff(deployment_state='ready_to_fire', gate_dependency='some-condition')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_dependency' and 'ready_to_fire' in e['error'] for e in errors)

    def test_ready_to_fire_no_dependency_ok(self) -> None:
        fm = _valid_handoff(deployment_state='ready_to_fire')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'gate_dependency' for e in errors)

    def test_ready_to_fire_with_gate_evidence_fails(self) -> None:
        """C7 (AC10): parallels test_ready_to_fire_with_dependency_fails --
        gate_evidence is a gate-naming field exactly like gate_dependency, and
        must not survive onto a ready_to_fire record either."""
        fm = _valid_handoff(
            deployment_state='ready_to_fire',
            gate_evidence={'legs': [{'kind': 'human', 'reason': 'manual check'}]},
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence' and 'ready_to_fire' in e['error'] for e in errors)

    def test_ready_to_fire_no_gate_evidence_ok(self) -> None:
        fm = _valid_handoff(deployment_state='ready_to_fire')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'gate_evidence' for e in errors)

    def test_the_gating_remedy_names_pickup_ready_when_it_would_violate_next(self) -> None:
        """A remedy that implies further co-required changes states the whole
        resulting state. Adding a blocker to a ready_to_fire + pickup_ready baton
        used to cost three edits for one semantic change: the pickup_ready rule was
        not violated until the author took the blocked_by rule's advice
        (example-retrieval-repo, 2026-09-11, on a roadmap-cq-17 baton)."""
        fm = _valid_handoff(
            deployment_state='ready_to_fire', blocked_by=['stb-abc123'], pickup_ready=True
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        hint = next(h for h in (e['hint'] for e in errors if e['field'] == 'blocked_by'))
        assert 'awaiting_gate' in hint
        assert 'pickup_ready=false' in hint

    def test_the_gating_remedy_stays_quiet_about_a_field_that_is_not_at_issue(self) -> None:
        """The co-required half is named only when it would actually fire next —
        a record with no pickup_ready gets the plain two-option remedy, not a
        third field to think about."""
        fm = _valid_handoff(deployment_state='ready_to_fire', blocked_by=['stb-abc123'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        hint = next(h for h in (e['hint'] for e in errors if e['field'] == 'blocked_by'))
        assert 'awaiting_gate' in hint
        assert 'pickup_ready' not in hint

    def test_shipped_without_shipped_in_fails(self) -> None:
        fm = _valid_handoff(deployment_state='shipped')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'shipped_in' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — gate_dependency must not be path-shaped (C2b, dialect D3)
# ---------------------------------------------------------------------------

class TestGateDependencyNotPathShaped:
    def test_gate_dependency_containing_tasks_slash_fails(self) -> None:
        fm = _valid_handoff(deployment_state='awaiting_gate', gate_dependency='tasks/foo/todo.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(
            e['field'] == 'gate_dependency' and 'file path' in e['error']
            for e in errors
        )

    def test_gate_dependency_containing_archive_slash_fails(self) -> None:
        fm = _valid_handoff(
            deployment_state='awaiting_gate',
            gate_dependency='archive/completed/2026-07/some-handoff.md',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(
            e['field'] == 'gate_dependency' and 'file path' in e['error']
            for e in errors
        )

    def test_gate_dependency_ending_in_md_fails(self) -> None:
        fm = _valid_handoff(
            deployment_state='awaiting_gate',
            gate_dependency='state/handoffs/2026-07-27-some-handoff.md',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(
            e['field'] == 'gate_dependency' and 'file path' in e['error']
            for e in errors
        )

    def test_gate_dependency_ordinary_prose_ok(self) -> None:
        """Ordinary advisory prose (no path markers) still validates."""
        fm = _valid_handoff(deployment_state='awaiting_gate', gate_dependency='pcore-01 landing')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'gate_dependency' for e in errors)

    def test_gate_dependency_slug_shaped_ok(self) -> None:
        """A slug-shaped gate_dependency (the blocked_by-style form) still validates."""
        fm = _valid_handoff(deployment_state='awaiting_gate', gate_dependency='pcore-01-landing')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'gate_dependency' for e in errors)

    def test_shipped_with_shipped_in_ok(self) -> None:
        fm = _valid_handoff(deployment_state='shipped', shipped_in='abc1234')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'shipped_in' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — spinoff predecessor rule (A3a-3)
# ---------------------------------------------------------------------------

class TestReadyToFireIfThenSchemaLevel:
    """JSON-Schema-level (if/then) enforcement of ready_to_fire -> gate_dependency-forbidden
    is now LIVE again — this class documents the allOf-nested conditional firing and its
    (now redundant, not sole) relationship to the Python cross-field rule.

    Isolates the schema's own if/then construct from the Python cross-field rule
    (_cf_ready_to_fire_no_dependency in schema_validate.py) by calling
    _validate_json_schema_node directly — the Python cross-field layer is never
    invoked in this test class.

    History: C1's schema-hardening sub-step
    (docs/plans/2026-07-13-agent-klabauter-auto-reconcile-open-handoffs.md § C1) originally added
    this if/then construct as a agent-klabauter-local addition, later dropped and re-added
    upstream by DoE at bfbaac70 as a top-level `if`/`then` pair. DR-084's P4 narrow
    (d652253c) restructured it into one of four conditionals nested under a new
    top-level `allOf` array (alongside closed=>closed_reason, continued=>continued_into,
    claimed+claimed_at=>claimed_by). `_validate_json_schema_node` — a dependency-free
    subset port of coordinator-content-repo's schema.js — did not recurse into `allOf` until the
    schema-validator-keyword-gap fix
    (cross-repo/inbox/2026-07-25-coordinator-content-repo-em-schema-validator-keyword-gap.md), so none
    of the four allOf-nested conditionals fired at the schema-shape layer for a window.
    That gap is now closed: `allOf` is a dispatched keyword, so this construct fires
    again at the shape layer, same as it did before the DR-084 P4 restructuring — this
    is now belt-and-suspenders alongside `_cf_ready_to_fire_no_dependency` (Python
    cross-field rule, exercised via `validate_frontmatter` by TestDeploymentStateGates
    above), not the sole enforcement, but no longer inert either.
    """

    def _schema_shape_errors(self, fm: dict) -> list:
        schema = json.loads(_HANDOFF_SCHEMA.read_text(encoding='utf-8'))
        return _validate_json_schema_node(fm, schema, schema, '')

    def test_if_then_construct_present_and_allof_nested(self) -> None:
        """The schema declares its conditionals nested under `allOf`, not top-level
        `if`/`then` (DR-084 P4 narrow, d652253c) — `_validate_json_schema_node` now
        recurses into `allOf`, so these ARE visible to the shape-only validator."""
        schema = json.loads(_HANDOFF_SCHEMA.read_text(encoding='utf-8'))
        assert 'if' not in schema and 'then' not in schema, (
            'handoff.schema.json declares a top-level if/then again — the P4-narrow '
            'allOf restructuring (d652253c) may have been reverted upstream, revisit'
        )
        assert 'allOf' in schema and isinstance(schema['allOf'], list) and len(schema['allOf']) >= 1, (
            'handoff.schema.json no longer nests its conditionals under allOf — '
            'this test\'s premise (DoE\'s P4 narrow, d652253c) may be stale, revisit'
        )
        assert any('if' in clause and 'then' in clause for clause in schema['allOf']), (
            'no allOf clause carries an if/then pair — the ready_to_fire conditional '
            'construct may have been dropped upstream, revisit'
        )

    def test_gate_dependency_at_ready_to_fire_rejected_at_schema_level(self) -> None:
        """The allOf-nested if/then now fires at the shape layer (see class docstring) —
        redundant with, not a replacement for, `_cf_ready_to_fire_no_dependency` (Python
        cross-field layer), which remains the primary enforcement covered separately."""
        fm = _valid_handoff(deployment_state='ready_to_fire', gate_dependency='some-condition')
        errors = self._schema_shape_errors(fm)
        assert any('must NOT match the negated schema' in e['error'] for e in errors), (
            f'expected the allOf-nested if/then to fire at the shape layer now that allOf '
            f'is dispatched; got {errors!r}'
        )

    def test_if_then_allows_no_gate_dependency_at_ready_to_fire(self) -> None:
        fm = _valid_handoff(deployment_state='ready_to_fire')
        errors = self._schema_shape_errors(fm)
        assert not any('must NOT match the negated schema' in e['error'] for e in errors)

    def test_if_then_does_not_fire_at_other_deployment_states(self) -> None:
        fm = _valid_handoff(deployment_state='awaiting_gate', gate_dependency='some-condition')
        errors = self._schema_shape_errors(fm)
        assert not any('must NOT match the negated schema' in e['error'] for e in errors)

    def test_if_then_does_not_fire_when_deployment_state_absent(self) -> None:
        fm = _valid_handoff(gate_dependency='some-condition')
        fm.pop('deployment_state', None)
        errors = self._schema_shape_errors(fm)
        assert not any('must NOT match the negated schema' in e['error'] for e in errors)


class TestLastGateRecheckSchemaDeclaration:
    """last_gate_recheck IS declared as a schema property again, upstream-owned by
    DoE rather than agent-klabauter-local.

    History: C1's schema-hardening sub-step
    (docs/plans/2026-07-13-agent-klabauter-auto-reconcile-open-handoffs.md § C1) originally added
    a JSON-Schema-level (type: string, format: date) declaration as a agent-klabauter-local
    addition. The DR-084 P0 dual-vocabulary re-vendor (03b8a127, from DoE HEAD
    6082a287) replaced the vendored file wholesale and dropped it — a straight
    re-vendor, not a merge. Agent-klabauter memo'd DoE asking for the property to be re-added
    upstream; DoE landed it at bfbaac70 ("schema: re-add last_gate_recheck property +
    ready_to_fire if/then dropped by DR-084 P0 widen (agent-klabauter memo)"). This re-vendor
    (pulling in bfbaac70) restores the declaration, now as an upstream-owned DoE
    property rather than agent-klabauter-local drift. last_gate_recheck remains a real,
    actively-written field (see coordinator_core/ops/handoff_transition.py,
    coordinator_core/ops/handoff_gate_aging.py) and is once again schema-validated
    for date-format shape. This test guards against a future re-vendor silently
    losing the declaration again.
    """

    def test_last_gate_recheck_valid_date_ok(self) -> None:
        fm = _valid_handoff(deployment_state='awaiting_gate', gate_dependency='x',
                             last_gate_recheck='2026-07-13')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'last_gate_recheck' for e in errors)

    def test_last_gate_recheck_invalid_date_rejected_at_schema_level(self) -> None:
        fm = _valid_handoff(deployment_state='awaiting_gate', gate_dependency='x',
                             last_gate_recheck='not-a-date')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'last_gate_recheck' for e in errors), (
            'expected a schema-level format rejection post-DoE-readd (property '
            'declared with format: date); got no last_gate_recheck error'
        )

    def test_last_gate_recheck_declared_as_schema_property(self) -> None:
        schema = json.loads(_HANDOFF_SCHEMA.read_text(encoding='utf-8'))
        assert 'last_gate_recheck' in schema['properties'], (
            'handoff.schema.json no longer declares last_gate_recheck — this test\'s '
            'premise (DoE re-added the property at bfbaac70) may be stale, revisit'
        )


class TestSpinoffPredecessor:
    def test_spinoff_with_non_none_predecessor_fails(self) -> None:
        fm = _valid_handoff(kind='spinoff', predecessor='state/handoffs/2026-07-04-prior.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'predecessor' and 'none' in e['error'] for e in errors)

    def test_spinoff_with_none_predecessor_ok(self) -> None:
        fm = _valid_handoff(kind='spinoff', predecessor='none')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'predecessor' for e in errors)

    def test_spinoff_with_null_predecessor_ok(self) -> None:
        fm = _valid_handoff(kind='spinoff', predecessor=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'predecessor' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — claimed_by required (DR-084 A3a-1, new vocabulary)
# ---------------------------------------------------------------------------

class TestClaimedByRequired:
    def test_claimed_with_claimed_at_needs_claimed_by(self) -> None:
        fm = _valid_handoff(
            status='claimed',
            claimed_at='2026-07-05T10:00:00Z',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'claimed_by' for e in errors)

    def test_claimed_with_claimed_at_and_claimed_by_ok(self) -> None:
        fm = _valid_handoff(
            status='claimed',
            claimed_at='2026-07-05T10:00:00Z',
            claimed_by='sess-abc123',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'claimed_by' for e in errors)

    def test_claimed_without_claimed_at_no_claimed_by_needed(self) -> None:
        """status=claimed without claimed_at: pre-tool claim, no claimed_by required."""
        fm = _valid_handoff(status='claimed')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'claimed_by' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — closed_reason required (DR-084, bidirectional)
# ---------------------------------------------------------------------------

class TestClosedReasonRequired:
    def test_closed_without_closed_reason_errors(self) -> None:
        fm = _valid_handoff(deployment_state='closed')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'closed_reason' for e in errors)

    def test_closed_with_closed_reason_ok(self) -> None:
        fm = _valid_handoff(deployment_state='closed', closed_reason='cancelled')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'closed_reason' for e in errors)

    def test_closed_reason_without_closed_state_errors(self) -> None:
        """closed_reason set but deployment_state != closed: forbidden (bidirectional)."""
        fm = _valid_handoff(deployment_state='in_flight', closed_reason='stale')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'closed_reason' for e in errors)

    def test_no_closed_reason_no_closed_state_ok(self) -> None:
        fm = _valid_handoff(deployment_state='in_flight')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'closed_reason' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — continued_into required (DR-084)
# ---------------------------------------------------------------------------

class TestContinuedIntoRequired:
    def test_continued_without_continued_into_errors(self) -> None:
        fm = _valid_handoff(deployment_state='continued')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'continued_into' for e in errors)

    def test_continued_with_continued_into_ok(self) -> None:
        fm = _valid_handoff(
            deployment_state='continued',
            continued_into='hnd-successor-abc123',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'continued_into' for e in errors)

    def test_other_deployment_state_no_continued_into_needed(self) -> None:
        fm = _valid_handoff(deployment_state='in_flight')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'continued_into' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — cost enum
# ---------------------------------------------------------------------------

class TestCostEnum:
    def test_valid_cost_values(self) -> None:
        for cost in ['T0', 'T1', 'T2', 'T3']:
            fm = _valid_handoff(cost=cost)
            errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
            assert not any(e['field'] == 'cost' for e in errors), f'cost={cost} should be valid'

    def test_invalid_cost_value(self) -> None:
        fm = _valid_handoff(cost='T4')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'cost' for e in errors)

    def test_absent_cost_ok(self) -> None:
        """cost is optional — absent is valid."""
        fm = _valid_handoff()
        assert 'cost' not in fm
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'cost' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — loe band (M-XL)
# ---------------------------------------------------------------------------

class TestLoeBand:
    def test_valid_loe_values(self) -> None:
        for loe in ['XS', 'S', 'M', 'L', 'XL']:
            fm = _valid_handoff(loe=loe)
            errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
            assert not any(e['field'] == 'loe' for e in errors), f'loe={loe} should be valid'

    def test_invalid_loe_value(self) -> None:
        fm = _valid_handoff(loe='T1')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'loe' for e in errors)

    def test_absent_loe_ok(self) -> None:
        """loe is optional — absent is valid."""
        fm = _valid_handoff()
        assert 'loe' not in fm
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'loe' for e in errors)

    def test_cost_and_loe_both_stay_valid(self) -> None:
        """`cost:` stays valid alongside `loe:` — the rename does not
        retire `_cf_cost_enum` (docs/plans/2026-09-11-roadmap-audits-
        readiness-views-and-recor.md C3 body: 8 handoff records carry
        `cost:`, that file's leniency is contract)."""
        fm = _valid_handoff(cost='T1', loe='M')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] in ('cost', 'loe') for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — graph primitives kind-gate (roadmap-baton only)
# ---------------------------------------------------------------------------

class TestGraphFieldsKindGate:
    def test_blocks_on_non_roadmap_kind_ok(self) -> None:
        """AC1(a): blocks/blocked_by are permitted on any kind, not just roadmap-baton."""
        fm = _valid_handoff(blocks=['stub-1'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'blocks' for e in errors)

    def test_blocked_by_on_non_roadmap_kind_ok(self) -> None:
        """AC1(a): blocks/blocked_by are permitted on any kind, not just roadmap-baton."""
        fm = _valid_handoff(blocked_by=['stub-2'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'blocked_by' for e in errors)

    def test_roadmap_id_is_not_kind_gated(self) -> None:
        """DR-198(b): roadmap_id is REFERENTIAL, not kind-gated. Both rules that
        refused it on a non-baton kind are deleted (see the gravestone above
        `_ROADMAP_GRAPH_OVERRIDE_ENV_VAR`). Measured population: example-retrieval-repo-
        ue-addon's 65 strict-refs failures, all roadmap_id, plus its rqsi-01..08
        batons, which are session-handoff or spinoff with no wave -- the one
        branch the validator left them then hard-refused on `wave: required`."""
        fm = _valid_handoff(roadmap_id='r-001')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any('roadmap_id' in e['field'] for e in errors)

    def test_a_roadmap_baton_still_owes_its_serialization_order(self) -> None:
        """The negative spec for the deletion above: membership stops being
        kind-gated, the baton REQUIREMENT does not move. A record claiming
        `kind: roadmap-baton` still owes wave and its graph edges."""
        fm = _valid_handoff(kind='roadmap-baton', predecessor=None,
                            roadmap_id='r-001', stub_id='s-01')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any('wave' in e['field'] for e in errors)

    def test_roadmap_baton_missing_required_fields_fails(self) -> None:
        fm = _valid_handoff(kind='roadmap-baton', predecessor=None, roadmap_id='r-001')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        # Missing stub_id, wave, blocks, blocked_by
        assert any('stub_id' in e['field'] or 'wave' in e['field'] for e in errors)

    def test_roadmap_baton_legacy_alias_missing_required_fields_fails(self) -> None:
        """Legacy-alias coverage (baton-kind-vocabulary-one-axis-per-field D1): the
        cross-field graph-primitives rule still fires identically for the retired
        `spinoff-roadmap` spelling — dual acceptance is enforced at the cross-field
        layer even though the JSON-schema enum itself now rejects the retired kind
        value outright (see the `kind`-field enum error co-occurring here, which this
        assertion deliberately does not check for)."""
        fm = _valid_handoff(kind='spinoff-roadmap', predecessor=None, roadmap_id='r-001')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        # Missing stub_id, wave, blocks, blocked_by
        assert any('stub_id' in e['field'] or 'wave' in e['field'] for e in errors)

    def test_roadmap_baton_complete_ok(self) -> None:
        fm = _valid_handoff(
            kind='roadmap-baton',
            predecessor=None,
            roadmap_id='r-001',
            stub_id='foo-1',
            wave=1,
            blocks=[],
            blocked_by=[],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        # No graph-field or roadmap-specific errors expected
        assert not any(
            e['field'] in ('roadmap_id', 'stub_id', 'wave') for e in errors
        )

    def test_roadmap_baton_legacy_alias_graph_fields_ok(self) -> None:
        """Legacy-alias coverage: cross-field graph-primitives rule accepts the retired
        `spinoff-roadmap` spelling identically to `roadmap-baton`. Filters on the
        graph-field errors only (not `kind`) because the JSON-schema enum rejects the
        retired spelling — a separate FINDING, not something this test papers over."""
        fm = _valid_handoff(
            kind='spinoff-roadmap',
            predecessor=None,
            roadmap_id='r-001',
            stub_id='foo-1',
            wave=1,
            blocks=[],
            blocked_by=[],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(
            e['field'] in ('roadmap_id', 'stub_id', 'wave') for e in errors
        )


# ---------------------------------------------------------------------------
# Cross-field rules — handoff_phase kind-gate (H-CROSS-EXEC-2)
# ---------------------------------------------------------------------------

class TestHandoffPhaseKindGate:
    """`handoff_phase` is admitted on kind: session-handoff AND canonical
    kind: roadmap-baton (coordinator-content-repo DR-126; schema description `feef6527f`).

    The retired-alias case is the load-bearing one: real roadmap batons on disk
    carry `kind: spinoff-roadmap`, so a gate written against the canonical name
    alone would never fire on one.
    """

    def test_session_handoff_ok(self) -> None:
        fm = _valid_handoff(handoff_phase='continuation')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'handoff_phase' for e in errors)

    def test_roadmap_baton_canonical_ok(self) -> None:
        fm = _valid_handoff(
            kind='roadmap-baton',
            predecessor=None,
            roadmap_id='r-001',
            stub_id='foo-1',
            wave=1,
            blocks=[],
            blocked_by=[],
            handoff_phase='continuation',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'handoff_phase' for e in errors)

    def test_roadmap_baton_retired_alias_ok(self) -> None:
        """Filters on `handoff_phase` only — the JSON-schema `kind` enum rejects the
        retired spelling outright, which this assertion deliberately does not check
        for (same posture as `TestGraphFieldsKindGate`'s alias cases)."""
        fm = _valid_handoff(
            kind='spinoff-roadmap',
            predecessor=None,
            roadmap_id='r-001',
            stub_id='foo-1',
            wave=1,
            blocks=[],
            blocked_by=[],
            handoff_phase='execution',
            execution_authorized_by='PM',
            execution_authorized_at='2026-08-03T00:00:00Z',
            execution_authorized_sha='0' * 40,
            execution_authorized_note='authorized',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'handoff_phase' for e in errors)

    def test_a_spinoff_carries_the_phase(self) -> None:
        """Admitted at schema 10.5.0 (DoE ruling, 2026-09-11) — a plan-blitz mints
        every replan baton as a spinoff, so the S lane could not be expressed on
        any baton it produces. This test asserted the refusal before the widen."""
        fm = _valid_handoff(kind='spinoff', predecessor=None, handoff_phase='continuation')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'handoff_phase' for e in errors)

    def test_unrelated_kind_still_fails(self) -> None:
        """The widen admitted one kind, not the axis."""
        fm = _valid_handoff(kind='goal-seed', predecessor=None, handoff_phase='continuation')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'handoff_phase' for e in errors)

    def test_unset_kind_still_fails(self) -> None:
        fm = _valid_handoff(handoff_phase='continuation')
        fm.pop('kind')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'handoff_phase' for e in errors)


class TestRetiredSuccessorlessKind:
    """`spike-result` was retired outright (DEC-3a) with no D1 successor to
    alias onto — unlike `spinoff-roadmap`/`spinoff-goal`/`spinoff-roadmap-creator`,
    which are retired-but-renamed. A pre-existing on-disk record still carrying
    `kind: spike-result` must pass post-mutation (read-side) validation."""

    def test_spike_result_kind_enum_error_tolerated(self) -> None:
        fm = _valid_handoff(kind='spike-result', predecessor=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(
            e['field'] == 'kind' and 'invalid enum value' in e['error'] for e in errors
        )

    def test_other_unknown_kind_still_rejected(self) -> None:
        """The widen names one retired, successor-less value — not the axis."""
        fm = _valid_handoff(kind='not-a-real-kind', predecessor=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(
            e['field'] == 'kind' and 'invalid enum value' in e['error'] for e in errors
        )


# ---------------------------------------------------------------------------
# Cross-field rules — supersedes / forked_from kind-gate
# ---------------------------------------------------------------------------

class TestKindGatedFields:
    def test_supersedes_on_non_spinoff_fails(self) -> None:
        fm = _valid_handoff(supersedes='some/older/baton.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'supersedes' and 'spinoff' in e['error'] for e in errors)

    def test_supersedes_on_spinoff_ok(self) -> None:
        fm = _valid_handoff(kind='spinoff', predecessor='none', supersedes='state/handoffs/old.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'supersedes' for e in errors)

    def test_forked_from_on_non_spinoff_fails(self) -> None:
        fm = _valid_handoff(forked_from='state/handoffs/fork-point.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'forked_from' for e in errors)

    def test_forked_from_on_spinoff_ok(self) -> None:
        fm = _valid_handoff(kind='spinoff', predecessor='none', forked_from='state/handoffs/fork.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'forked_from' for e in errors)

    def test_forked_from_on_goal_seed_fails(self) -> None:
        """Negative-spec: goal-seed is a fork kind (predecessor:none) but is excluded
        from the forked_from allowlist — PM-directive origin, no baton branch-point."""
        fm = _valid_handoff(kind='goal-seed', predecessor='none', forked_from='state/handoffs/fork.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'forked_from' for e in errors)

    def test_forked_from_on_goal_seed_legacy_alias_fails(self) -> None:
        """Legacy-alias coverage: the retired `spinoff-goal` spelling is excluded from
        forked_from identically to `goal-seed` — cross-field dual acceptance."""
        fm = _valid_handoff(kind='spinoff-goal', predecessor='none', forked_from='state/handoffs/fork.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'forked_from' for e in errors)

    def test_forked_from_on_roadmap_seed_fails(self) -> None:
        """Negative-spec: roadmap-seed likewise excluded from forked_from."""
        fm = _valid_handoff(
            kind='roadmap-seed', predecessor='none', forked_from='state/handoffs/fork.md'
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'forked_from' for e in errors)

    def test_forked_from_on_roadmap_seed_legacy_alias_fails(self) -> None:
        """Legacy-alias coverage: the retired `spinoff-roadmap-creator` spelling is
        excluded from forked_from identically to `roadmap-seed`."""
        fm = _valid_handoff(
            kind='spinoff-roadmap-creator', predecessor='none', forked_from='state/handoffs/fork.md'
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'forked_from' for e in errors)


class TestRecoversSessionGate:
    def test_recovers_session_on_non_recovery_fails(self) -> None:
        fm = _valid_handoff(recovers_session='aa1626ec-221a-4d6c-9c16-e8ac86ff93bb')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'recovers_session' and 'recovery' in e['error'] for e in errors)

    def test_recovers_session_on_recovery_ok(self) -> None:
        fm = _valid_handoff(kind='recovery', recovers_session='aa1626ec-221a-4d6c-9c16-e8ac86ff93bb')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'recovers_session' for e in errors)

    def test_null_recovers_session_on_non_recovery_ok(self) -> None:
        fm = _valid_handoff(recovers_session=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'recovers_session' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — spinoffKinds extension (Rule A3a-3 sister kinds)
# ---------------------------------------------------------------------------

class TestForkKindsPredecessorNoneGate:
    """predecessor:none gate extends to goal-seed and roadmap-seed (D1 canonical
    names for the retired spinoff-goal/spinoff-roadmap-creator spellings, both of
    which remain permanently-accepted aliases at the cross-field layer)."""

    def test_goal_seed_with_non_none_predecessor_fails(self) -> None:
        fm = _valid_handoff(kind='goal-seed', predecessor='state/handoffs/prior.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'predecessor' and 'goal-seed' in e['error'] for e in errors)

    def test_goal_seed_legacy_alias_with_non_none_predecessor_fails(self) -> None:
        fm = _valid_handoff(kind='spinoff-goal', predecessor='state/handoffs/prior.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'predecessor' and 'spinoff-goal' in e['error'] for e in errors)

    def test_goal_seed_with_none_predecessor_ok(self) -> None:
        fm = _valid_handoff(kind='goal-seed', predecessor='none')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'predecessor' for e in errors)

    def test_roadmap_seed_with_non_none_predecessor_fails(self) -> None:
        fm = _valid_handoff(kind='roadmap-seed', predecessor='state/handoffs/prior.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(
            e['field'] == 'predecessor' and 'roadmap-seed' in e['error'] for e in errors
        )

    def test_roadmap_seed_legacy_alias_with_non_none_predecessor_fails(self) -> None:
        fm = _valid_handoff(kind='spinoff-roadmap-creator', predecessor='state/handoffs/prior.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(
            e['field'] == 'predecessor' and 'spinoff-roadmap-creator' in e['error'] for e in errors
        )

    def test_roadmap_seed_with_none_predecessor_ok(self) -> None:
        fm = _valid_handoff(kind='roadmap-seed', predecessor='none')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'predecessor' for e in errors)

    def test_roadmap_seed_with_null_predecessor_ok(self) -> None:
        fm = _valid_handoff(kind='roadmap-seed', predecessor=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'predecessor' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — origin-axis (Rules C2-1 through C2-5)
#
# Port of coordinator-content-repo coordinator/bin/lib/schema.js:1283-1553 origin_* cross-field
# rules; test vectors mirrored from DoE's schema.test.js (commit 70f16d4/0eef1a5).
# ---------------------------------------------------------------------------

def _base_spinoff_with_origin(**overrides) -> dict:
    """Base valid spinoff handoff carrying well-formed origin_* fields."""
    base = {
        'title': 'Spinoff with origin provenance',
        'created': '2026-07-07',
        'branch': 'work/machine-a/2026-07-07',
        'status': 'open',
        'predecessor': 'none',
        'kind': 'spinoff',
        'category': 'roadmap',
        'summary': 'Spinoff baton with well-formed origin_* provenance fields',
        'origin_session': 'a1b2c3d4-e5f6-7890-abcd-ef1234567890',
        'origin_handoff': 'state/handoffs/2026-07-06-parent-baton.md',
        'origin_plan_id': 'pln-structured-originating-session-8b505c',
        'origin_goal_id': ['goal-shipping-velocity'],
    }
    base.update(overrides)
    return base


class TestOriginAxisC21WellFormedness:
    """Rule C2-1: kind-prefixed id well-formedness."""

    def test_well_formed_origin_fields_on_spinoff_pass(self) -> None:
        fm = _base_spinoff_with_origin()
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_origin_fields_absent_are_noop(self) -> None:
        fm = _valid_handoff(kind='session-handoff')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_all_origin_fields_null_pass(self) -> None:
        """backfill=null policy: explicit nulls are valid."""
        fm = _base_spinoff_with_origin(
            origin_session=None, origin_handoff=None, origin_plan_id=None, origin_goal_id=None,
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_origin_plan_id_without_prefix_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_plan_id='plan-some-slug')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_plan_id'), None)
        assert err is not None, f'Errors: {errors}'
        assert 'C2-1' in err['error']

    def test_origin_handoff_not_state_handoffs_path_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_handoff='archive/handoffs/2026-07-06-old.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_handoff'), None)
        assert err is not None, f'Errors: {errors}'
        assert 'C2-1' in err['error']

    def test_origin_session_empty_string_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_session='   ')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_session'), None)
        assert err is not None, f'Errors: {errors}'
        assert 'C2-1' in err['error']

    def test_origin_goal_id_entry_without_goal_prefix_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_goal_id=['gol-legibility', 'goal-shipping-velocity'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_goal_id'), None)
        assert err is not None, f'Errors: {errors}'
        assert 'C2-1' in err['error']

    def test_origin_goal_id_entry_with_old_g_prefix_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_goal_id=['g-legibility'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'origin_goal_id' for e in errors)

    def test_origin_goal_id_multiple_valid_entries_pass(self) -> None:
        fm = _base_spinoff_with_origin(
            origin_goal_id=['goal-shipping-velocity', 'goal-legibility-system'],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'origin_goal_id' for e in errors)

    def test_origin_goal_id_empty_array_passes(self) -> None:
        fm = _base_spinoff_with_origin(origin_goal_id=[])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'origin_goal_id' for e in errors)


class TestOriginAxisC22Cardinality:
    """Rule C2-2: explicit per-kind cardinality."""

    def test_origin_session_array_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_session=['a1b2c3d4-e5f6-7890-abcd-ef1234567890'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_session' and 'C2-2' in e['error']), None)
        assert err is not None, f'Errors: {errors}'
        assert 'scalar string (not an array)' in err['error']

    def test_origin_handoff_array_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_handoff=['state/handoffs/2026-07-06-parent-baton.md'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_handoff' and 'C2-2' in e['error']), None)
        assert err is not None, f'Errors: {errors}'
        assert 'scalar string (not an array)' in err['error']

    def test_origin_plan_id_array_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_plan_id=['pln-structured-originating-session-8b505c'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_plan_id' and 'C2-2' in e['error']), None)
        assert err is not None, f'Errors: {errors}'
        assert 'scalar string (not an array)' in err['error']

    def test_origin_goal_id_bare_scalar_rejected(self) -> None:
        fm = _base_spinoff_with_origin(origin_goal_id='goal-shipping-velocity')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_goal_id' and 'C2-2' in e['error']), None)
        assert err is not None, f'Errors: {errors}'
        assert 'not a bare scalar' in err['error']

    def test_origin_session_as_string_passes(self) -> None:
        fm = _base_spinoff_with_origin(origin_session='a1b2c3d4-e5f6-7890-abcd-ef1234567890')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'origin_session' for e in errors)

    def test_origin_goal_id_as_array_passes(self) -> None:
        fm = _base_spinoff_with_origin(origin_goal_id=['goal-shipping-velocity'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'origin_goal_id' for e in errors)


class TestOriginAxisC23SelfReference:
    """Rule C2-3: direct self-reference rejection (best-effort via _filePath sentinel)."""

    def test_origin_handoff_equals_own_path_rejected(self) -> None:
        own_path = 'state/handoffs/2026-07-07-my-spinoff.md'
        fm = _base_spinoff_with_origin(origin_handoff=own_path, _filePath=own_path)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_handoff'), None)
        assert err is not None, f'Errors: {errors}'
        assert "equals the record's own path" in err['error']
        assert 'C2-3' in err['error']

    def test_origin_handoff_different_from_own_path_passes(self) -> None:
        fm = _base_spinoff_with_origin(
            origin_handoff='state/handoffs/2026-07-06-parent-baton.md',
            _filePath='state/handoffs/2026-07-07-my-spinoff.md',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'origin_handoff' for e in errors)

    def test_origin_handoff_present_no_file_path_sentinel_is_noop(self) -> None:
        """Without _filePath, the self-reference check cannot fire (partial acyclicity)."""
        fm = _base_spinoff_with_origin(origin_handoff='state/handoffs/2026-07-07-same-as-own.md')
        fm.pop('_filePath', None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    # Durability test for the _filePath/additionalProperties
    # interaction. The real handoff.schema.json does NOT set additionalProperties: false,
    # so the C2-3 self-reference sentinel (fm['_filePath']) is never exercised under a
    # schema that COULD reject it as an undeclared key. This test uses an inline minimal
    # schema (mirrors the JS oracle's handoffJsonSchema/minimalSchema fixture pattern) that
    # DOES set additionalProperties: false.
    #
    # Re-verification during integration found the executor's "verified empirically" claim
    # does NOT hold under this condition: '_filePath' is passed straight into
    # _validate_json_schema_node(fm_dict, ...) (schema_validate.py:1231) alongside every
    # other frontmatter key — it is never stripped as a validator-internal sentinel before
    # the shape gate runs. Against a schema that sets additionalProperties: false and does
    # NOT declare '_filePath' in properties, this DOES currently produce a spurious
    # "additional property \"_filePath\" not allowed" error. The claim is safe ONLY because
    # the real handoff.schema.json has no additionalProperties gate at all (true by
    # construction, not by any '_filePath' special-casing) — exactly Finding 3's caveat.
    # This test pins the CURRENT (fragile) behavior as a regression guard: if a future edit
    # adds additionalProperties: false to the real schema without also declaring '_filePath'
    # in properties, every handoff record's C2-3 self-reference check will start failing
    # shape validation, and this test will already be red as an early warning.
    def test_file_path_sentinel_trips_additional_properties_false_schema(self, tmp_path: Path) -> None:
        minimal_schema = {
            '$schema': 'https://json-schema.org/draft/2020-12/schema',
            'x-schema-name': 'handoff',
            'type': 'object',
            'required': ['title'],
            'properties': {
                'title': {'type': 'string'},
                'origin_handoff': {'type': 'string'},
            },
            'additionalProperties': False,
        }
        schema_path = tmp_path / 'minimal-additional-properties-false.schema.json'
        schema_path.write_text(json.dumps(minimal_schema))

        own_path = 'state/handoffs/2026-07-07-my-spinoff.md'
        fm = {
            'title': 'Minimal record for additionalProperties interaction test',
            'origin_handoff': 'state/handoffs/2026-07-06-parent-baton.md',
            '_filePath': own_path,
        }
        errors = validate_frontmatter(fm, schema_path)
        err = next(
            (e for e in errors if e['field'] == '_filePath' and 'additional property' in e['error']),
            None,
        )
        assert err is not None, (
            f'Expected _filePath to trip additionalProperties:false (pinning current '
            f'fragile behavior — see Finding 3). Errors: {errors}'
        )


class TestOriginAxisC24PredecessorNoneInvariant:
    """Rule C2-4: predecessor:none invariant preserved even when origin_* present."""

    def test_spinoff_with_origin_and_predecessor_none_passes(self) -> None:
        fm = _base_spinoff_with_origin(predecessor='none')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_spinoff_with_origin_and_predecessor_null_passes(self) -> None:
        fm = _base_spinoff_with_origin(predecessor=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_spinoff_with_origin_and_non_none_predecessor_rejected(self) -> None:
        fm = _base_spinoff_with_origin(predecessor='state/handoffs/2026-07-06-prior.md')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        c24_err = next(
            (e for e in errors if e['field'] == 'predecessor' and 'C2-4' in e['error']), None
        )
        assert c24_err is not None, f'Errors: {errors}'
        assert 'predecessor:none invariant' in c24_err['error']

    def test_goal_seed_with_origin_and_predecessor_none_passes(self) -> None:
        fm = {
            'title': 'Goal spinoff with origin provenance',
            'created': '2026-07-07',
            'branch': 'work/machine-a/2026-07-07',
            'status': 'open',
            'predecessor': 'none',
            'kind': 'goal-seed',
            'category': 'roadmap',
            'summary': 'Goal-scoped spinoff with origin provenance',
            'origin_session': 'a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            'origin_plan_id': 'pln-structured-originating-session-8b505c',
            'origin_goal_id': ['goal-shipping-velocity'],
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_goal_seed_legacy_alias_with_origin_and_predecessor_none_passes_at_cross_field_layer(self) -> None:
        """The retired `spinoff-goal` spelling is cross-field-clean under the
        origin-axis C2-4 rule — same as goal-seed — and now also validates
        clean at the `kind` enum layer: `_tolerate_handoff_kind_aliases`
        de-aliases a still-live D1 pre-rename spelling via `canonical_kind()`
        before the enum check's error is kept, closing the enum-level gap this
        test previously documented as open (see executor report for
        coordinatorexecutor-5bb50c81 dispatch, and the fix that closed it)."""
        fm = {
            'title': 'Goal spinoff with origin provenance',
            'created': '2026-07-07',
            'branch': 'work/machine-a/2026-07-07',
            'status': 'open',
            'predecessor': 'none',
            'kind': 'spinoff-goal',
            'category': 'roadmap',
            'summary': 'Goal-scoped spinoff with origin provenance',
            'origin_session': 'a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            'origin_plan_id': 'pln-structured-originating-session-8b505c',
            'origin_goal_id': ['goal-shipping-velocity'],
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_roadmap_seed_with_origin_and_predecessor_none_passes(self) -> None:
        fm = {
            'title': 'Roadmap-creator spinoff with origin provenance',
            'created': '2026-07-07',
            'branch': 'work/machine-a/2026-07-07',
            'status': 'open',
            'predecessor': 'none',
            'kind': 'roadmap-seed',
            'category': 'roadmap',
            'summary': 'Roadmap-creator spinoff with origin provenance',
            'origin_session': 'a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            'origin_plan_id': 'pln-structured-originating-session-8b505c',
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_roadmap_seed_legacy_alias_with_origin_and_predecessor_none_passes_at_cross_field_layer(self) -> None:
        """The retired `spinoff-roadmap-creator` spelling is cross-field-clean
        under C2-4 and now also validates clean at the `kind` enum layer — see
        the goal-seed sibling test above for the full explanation."""
        fm = {
            'title': 'Roadmap-creator spinoff with origin provenance',
            'created': '2026-07-07',
            'branch': 'work/machine-a/2026-07-07',
            'status': 'open',
            'predecessor': 'none',
            'kind': 'spinoff-roadmap-creator',
            'category': 'roadmap',
            'summary': 'Roadmap-creator spinoff with origin provenance',
            'origin_session': 'a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            'origin_plan_id': 'pln-structured-originating-session-8b505c',
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_session_handoff_with_origin_fields_does_not_trigger_c24(self) -> None:
        fm = _valid_handoff(
            kind='session-handoff',
            origin_session='a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            origin_plan_id='pln-some-plan-id',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_spinoff_with_no_origin_fields_does_not_trigger_c24(self) -> None:
        fm = {
            'title': 'Ordinary spinoff without origin provenance',
            'created': '2026-07-07',
            'branch': 'work/machine-a/2026-07-07',
            'status': 'open',
            'predecessor': 'none',
            'kind': 'spinoff',
            'category': 'roadmap',
            'summary': 'Spinoff without origin_* fields — backfill=null case',
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'


class TestOriginAxisC25ForkedFromEquality:
    """Rule C2-5: forked_from / origin_handoff never-silently-disagree invariant."""

    def test_forked_from_and_origin_handoff_equal_passes(self) -> None:
        fm = _base_spinoff_with_origin(
            forked_from='state/handoffs/2026-07-06-parent-baton.md',
            origin_handoff='state/handoffs/2026-07-06-parent-baton.md',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_forked_from_backslashes_origin_handoff_forward_slashes_same_file_passes(self) -> None:
        """Normalisation fires: backslash vs forward-slash naming the same file is not divergence."""
        fm = _base_spinoff_with_origin(
            forked_from='state\\handoffs\\2026-07-06-parent-baton.md',
            origin_handoff='state/handoffs/2026-07-06-parent-baton.md',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_forked_from_and_origin_handoff_disagree_rejected(self) -> None:
        fm = _base_spinoff_with_origin(
            forked_from='state/handoffs/2026-07-06-parent-baton.md',
            origin_handoff='state/handoffs/2026-07-05-different-baton.md',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == 'origin_handoff'), None)
        assert err is not None, f'Errors: {errors}'
        assert 'lineage-integrity divergence' in err['error']
        assert 'C2-5' in err['error']

    def test_origin_handoff_set_forked_from_absent_on_goal_seed_passes(self) -> None:
        """No presence-coupling: forked_from is validation-illegal on goal-seed, but
        origin_handoff alone is legal and must not trip C2-5."""
        fm = {
            'title': 'Goal spinoff with origin_handoff but no forked_from',
            'created': '2026-07-07',
            'branch': 'work/machine-a/2026-07-07',
            'status': 'open',
            'predecessor': 'none',
            'kind': 'goal-seed',
            'category': 'roadmap',
            'summary': 'Goal-scoped spinoff — forked_from is validation-illegal on this kind',
            'origin_session': 'a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            'origin_handoff': 'state/handoffs/2026-07-06-parent-baton.md',
            'origin_plan_id': 'pln-structured-originating-session-8b505c',
            'origin_goal_id': ['goal-shipping-velocity'],
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_origin_handoff_set_forked_from_absent_on_goal_seed_legacy_alias_passes_at_cross_field_layer(self) -> None:
        """The retired `spinoff-goal` spelling is cross-field-clean under C2-5
        (no presence-coupling error) and now also validates clean at the
        `kind` enum layer — same de-aliasing as the C2-4 legacy-alias tests
        above."""
        fm = {
            'title': 'Goal spinoff with origin_handoff but no forked_from',
            'created': '2026-07-07',
            'branch': 'work/machine-a/2026-07-07',
            'status': 'open',
            'predecessor': 'none',
            'kind': 'spinoff-goal',
            'category': 'roadmap',
            'summary': 'Goal-scoped spinoff — forked_from is validation-illegal on this kind',
            'origin_session': 'a1b2c3d4-e5f6-7890-abcd-ef1234567890',
            'origin_handoff': 'state/handoffs/2026-07-06-parent-baton.md',
            'origin_plan_id': 'pln-structured-originating-session-8b505c',
            'origin_goal_id': ['goal-shipping-velocity'],
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'

    def test_forked_from_set_origin_handoff_absent_on_spinoff_passes(self) -> None:
        fm = {
            'title': 'Spinoff with forked_from but no origin_handoff',
            'created': '2026-07-07',
            'branch': 'work/machine-a/2026-07-07',
            'status': 'open',
            'predecessor': 'none',
            'kind': 'spinoff',
            'category': 'roadmap',
            'summary': 'Spinoff with forked_from but no origin_handoff',
            'forked_from': 'state/handoffs/2026-07-06-parent-baton.md',
        }
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == [], f'Errors: {errors}'


# ---------------------------------------------------------------------------
# Cross-field rules — owner-axis scalar (mcollab-03/oaxis-03 merge, C2/C4)
# ---------------------------------------------------------------------------

_OWNERSHIP_AXIS_FIELDS = (
    'owner',
    'assignee',
    'claimant',
    'consumed_by_human',
    'to_human',
    'created_by_human',
)


class TestIsUnowned:
    """the Data Science Reviewer F1: is_unowned(v) treats absent/None/whitespace-only as equivalent."""

    def test_none_is_unowned(self) -> None:
        assert is_unowned(None) is True

    def test_empty_string_is_unowned(self) -> None:
        assert is_unowned('') is True

    def test_whitespace_only_string_is_unowned(self) -> None:
        assert is_unowned('   ') is True

    def test_real_slug_is_not_unowned(self) -> None:
        assert is_unowned('em-machine-a') is False


class TestOwnerAxisScalar:
    """Owner-axis cross-field rule: reject empty/whitespace-only ownership strings.

    Three-case pattern (needs / ok / boundary) per axis field, mirroring
    TestClaimedByRequired's shape.
    """

    def test_absent_owner_axes_pass(self) -> None:
        """Boundary: every ownership axis absent (the N=1 solo-inert default) is valid."""
        fm = _valid_handoff()
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] in _OWNERSHIP_AXIS_FIELDS for e in errors)

    def test_explicit_null_owner_axes_pass(self) -> None:
        fm = _valid_handoff(**{field: None for field in _OWNERSHIP_AXIS_FIELDS})
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] in _OWNERSHIP_AXIS_FIELDS for e in errors)

    def test_explicit_owner_slug_passes(self) -> None:
        """ok: a real slug on every axis is valid — the explicit-owner case."""
        fm = _valid_handoff(**{field: 'em-machine-a' for field in _OWNERSHIP_AXIS_FIELDS})
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] in _OWNERSHIP_AXIS_FIELDS for e in errors)

    @pytest.mark.parametrize('field', _OWNERSHIP_AXIS_FIELDS)
    def test_empty_string_owner_axis_rejected(self, field) -> None:
        """needs: an empty-string ownership axis is the malformed in-between the rule exists
        to catch — reject-with-hint, not silent normalization."""
        fm = _valid_handoff(**{field: ''})
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == field), None)
        assert err is not None, f'Errors: {errors}'
        assert 'empty string' in err['error']
        assert 'is_unowned' in err['error']

    @pytest.mark.parametrize('field', _OWNERSHIP_AXIS_FIELDS)
    def test_whitespace_only_owner_axis_rejected(self, field) -> None:
        """needs: whitespace-only is equally malformed under is_unowned's .trim() semantics.

        The message must name the whitespace-only
        case distinctly (not just reuse "empty string" wording), since a
        visually-non-empty value like '   ' being told it's "an empty string"
        is confusing to the operator who wrote it.
        """
        fm = _valid_handoff(**{field: '   '})
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        err = next((e for e in errors if e['field'] == field), None)
        assert err is not None, f'Errors: {errors}'
        assert 'whitespace-only' in err['error']


# ---------------------------------------------------------------------------
# Cross-field rules — additional_predecessors integrity
# ---------------------------------------------------------------------------

class TestAdditionalPredecessors:
    def test_no_duplicate_entries(self) -> None:
        fm = _valid_handoff(
            additional_predecessors=[
                'state/handoffs/a.md',
                'state/handoffs/a.md',
            ]
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'additional_predecessors' and 'duplicate' in e['error'] for e in errors)

    def test_no_entry_duplicating_primary_predecessor(self) -> None:
        fm = _valid_handoff(
            predecessor='state/handoffs/primary.md',
            additional_predecessors=['state/handoffs/primary.md'],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'additional_predecessors' and 'primary' in e['error'] for e in errors)

    def test_valid_additional_predecessors(self) -> None:
        fm = _valid_handoff(
            predecessor='state/handoffs/a.md',
            additional_predecessors=['state/handoffs/b.md', 'state/handoffs/c.md'],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'additional_predecessors' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rules — deliverable_id prefix / initiative non-empty
# ---------------------------------------------------------------------------

class TestDeliverableSpineFields:
    def test_deliverable_id_without_prefix_fails(self) -> None:
        fm = _valid_handoff(deliverable_id='my-deliverable')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'deliverable_id' and 'dlv-' in e['error'] for e in errors)

    def test_deliverable_id_with_prefix_ok(self) -> None:
        fm = _valid_handoff(deliverable_id='dlv-foo-abc123')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'deliverable_id' for e in errors)

    def test_deliverable_id_null_ok(self) -> None:
        fm = _valid_handoff(deliverable_id=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'deliverable_id' for e in errors)

    def test_initiative_empty_string_fails(self) -> None:
        fm = _valid_handoff(initiative='')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'initiative' and 'non-empty' in e['error'] for e in errors)

    def test_initiative_valid_string_ok(self) -> None:
        fm = _valid_handoff(initiative='example-fleet-pro-launch')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'initiative' for e in errors)

    def test_initiative_null_ok(self) -> None:
        fm = _valid_handoff(initiative=None)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'initiative' for e in errors)


# ---------------------------------------------------------------------------
# plan_ids / deliverable_ids / baton_role — the 8.1.0 -> 8.2.0 nested-field-
# additive bump (DoE commit 3fb4a1053, re-vendored via
# bin/agent-klabauter-revendor-handoff-schema.py). plan_ids/deliverable_ids are the
# plural fan-in siblings of origin_plan_id/deliverable_id -- additive,
# singular forms unchanged in meaning and still the single-plan/single-
# deliverable case's field. baton_role is the inheritability axis
# (`work | record`), DoE-ratified in
# cross-repo/inbox/2026-08-19-coordinator-content-repo-em-baton-role-axis-ruling.md.
# Spec backlink: docs/plans/2026-08-19-batons-unify-into-one-successor.md
# AC2/AC3, chunk C3.
# ---------------------------------------------------------------------------

class TestBatonUnificationSchemaBump:
    def test_singular_only_still_validates(self) -> None:
        """The pre-bump shape -- deliverable_id/origin_plan_id, no plural
        siblings -- is the AC2 back-compat proof for the schema itself
        (the on-disk-corpus proof is a separate test below)."""
        fm = _valid_handoff(
            deliverable_id='dlv-foo-abc123',
            origin_plan_id='pln-foo-abc123',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_plural_only_validates(self) -> None:
        fm = _valid_handoff(
            plan_ids=['pln-foo-abc123', 'pln-bar-def456'],
            deliverable_ids=['dlv-foo-abc123', 'dlv-bar-def456'],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_singular_and_plural_both_present_validates(self) -> None:
        """No cross-field allOf coupling is imposed -- a record may carry
        either, both, or neither."""
        fm = _valid_handoff(
            deliverable_id='dlv-foo-abc123',
            origin_plan_id='pln-foo-abc123',
            plan_ids=['pln-foo-abc123', 'pln-bar-def456'],
            deliverable_ids=['dlv-foo-abc123', 'dlv-bar-def456'],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_on_disk_corpus_record_with_singular_fields_still_passes(self) -> None:
        """AC2's back-compat proof: real corpus records carrying only the
        singular deliverable_id/origin_plan_id still validate unchanged
        against the bumped schema."""
        repo_root = Path(__file__).resolve().parents[3]
        archive_dir = repo_root / 'archive' / 'handoffs'
        if not archive_dir.is_dir():
            pytest.skip('archive/handoffs absent (exported tree carries no corpus)')
        # No single record is pinned: archive pruning deletes consumed handoffs.
        # Any archived record carrying the singular pair and no plural sibling
        # is the back-compat witness.
        checked = []
        for path in sorted(archive_dir.glob('*/*.md')):
            fm = parse_frontmatter(path.read_text(encoding='utf-8'))['frontmatter']
            if not fm or not (fm.get('deliverable_id') and fm.get('origin_plan_id')):
                continue
            if 'plan_ids' in fm or 'deliverable_ids' in fm:
                continue
            errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
            # Corpus records carry unrelated defects of their own; the proof is
            # that the singular fields never draw an error, and at least one
            # record validates clean end to end.
            assert not [e for e in errors if e['field'] in ('deliverable_id', 'origin_plan_id')], (
                f'{path.name}: {errors}'
            )
            checked.append((path.name, errors))
        assert checked, f'no singular-field corpus record under {archive_dir}'
        assert any(errors == [] for _name, errors in checked), checked

    def test_baton_role_work_validates(self) -> None:
        fm = _valid_handoff(baton_role='work')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'baton_role' for e in errors)

    def test_baton_role_record_validates(self) -> None:
        fm = _valid_handoff(baton_role='record')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'baton_role' for e in errors)

    def test_baton_role_absent_ok(self) -> None:
        """Absence means unknown, never a defaulted 'work' -- see the field
        description's positive-match rule."""
        errors = validate_frontmatter(_valid_handoff(), _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'baton_role' for e in errors)

    def test_baton_role_invalid_value_rejected(self) -> None:
        """'execution' is handoff_phase's value, not baton_role's -- the two
        axes must not be conflated (field description, D-C)."""
        fm = _valid_handoff(baton_role='execution')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'baton_role' for e in errors)


# ---------------------------------------------------------------------------
# sizing_object — FK to the sizing-object that routed a plan through
# coordinator:sizing. Optional/nullable; string arm constrained to
# state/sizings/<id>.yaml. Spec backlink:
# docs/plans/2026-08-06-plan-sizing-citation-gate.md § C1.
# ---------------------------------------------------------------------------

class TestSizingObjectField:
    def test_absent_ok(self) -> None:
        """The common case pre-convention: no sizing_object key at all."""
        errors = validate_frontmatter(_valid_plan(), _PLAN_SCHEMA)
        assert not any(e['field'] == 'sizing_object' for e in errors)

    def test_null_ok(self) -> None:
        fm = _valid_plan(sizing_object=None)
        errors = validate_frontmatter(fm, _PLAN_SCHEMA)
        assert not any(e['field'] == 'sizing_object' for e in errors)

    def test_valid_path_ok(self) -> None:
        fm = _valid_plan(sizing_object='state/sizings/2026-08-06-example.yaml')
        errors = validate_frontmatter(fm, _PLAN_SCHEMA)
        assert not any(e['field'] == 'sizing_object' for e in errors)

    def test_path_outside_state_sizings_rejected(self) -> None:
        fm = _valid_plan(sizing_object='state/other/2026-08-06-example.yaml')
        errors = validate_frontmatter(fm, _PLAN_SCHEMA)
        assert any(e['field'] == 'sizing_object' for e in errors)

    def test_non_yaml_suffix_rejected(self) -> None:
        fm = _valid_plan(sizing_object='state/sizings/2026-08-06-example.yml')
        errors = validate_frontmatter(fm, _PLAN_SCHEMA)
        assert any(e['field'] == 'sizing_object' for e in errors)

    def test_bare_filename_rejected(self) -> None:
        fm = _valid_plan(sizing_object='2026-08-06-example.yaml')
        errors = validate_frontmatter(fm, _PLAN_SCHEMA)
        assert any(e['field'] == 'sizing_object' for e in errors)


# ---------------------------------------------------------------------------
# Corpus lint: every docs/plans/*.md still validates against the bumped
# plan.schema.json. 315 of 332 on-disk plans predate the sizing_object
# convention and carry no such key at all — this is the AC1 "all 332
# existing plans still validate" assertion. Spec backlink:
# docs/plans/2026-08-06-plan-sizing-citation-gate.md § C1.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# sizing-object — deliverable_id/plan/status:shipped (1.7.0 -> 1.8.0 vendor
# bump, commit 90bd3cbf0). Regression for
# state/bug-backlog/2026-08-10-frontmatter-schema-guard-rejects-deliver-7a9d9e004454.yaml:
# the commit message claimed the vendor added `deliverable_id`, but the
# byte content it actually committed still carried the pre-bump 1.7.0 shape
# with no `deliverable_id`/`plan`/`shipped` — the fix existed only in an
# uncommitted working-tree edit. This asserts the ON-DISK schema (whatever
# is about to be committed) accepts the fields its own bump note claims.
# ---------------------------------------------------------------------------

class TestSizingObjectDeliverableSpineFields:
    """A minimal sizing-object built from required-fields-only, with
    deliverable_id/plan/status:shipped layered on. Fails against the
    pre-bump (1.7.0) schema shape and must pass against the current one.

    Landed parked under `pending_fix` because commit `90bd3cbf0` committed
    1.7.0 bytes under a 1.8.0-vendor message and the schema file was then
    held by a live peer path-touch claim (see
    `state/bug-backlog/2026-08-10-frontmatter-schema-guard-rejects-deliver-7a9d9e004454.yaml`).
    The real 1.8.0 bytes landed in `6d79c48cf`, so the park's own removal
    condition is discharged and this class is a live gate again."""

    @staticmethod
    def _minimal_sizing_object(**overrides):
        fm = {
            'schema': 'sizing-object',
            'intent': 'Example PM ask, verbatim.',
            'estimate': {'tshirt': 'M', 'provisional': True},
            'route': 'plan',
            'detents': [],
            'fork': None,
            'xl_exit': None,
            'status': 'routed',
            'premise': {'provenance': 'unrecorded'},
        }
        fm.update(overrides)
        return fm

    def test_writes_array_of_paths_ok(self) -> None:
        fm = self._minimal_sizing_object(writes=['a.py'])
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'writes' for e in errors), errors

    def test_writes_non_array_rejected(self) -> None:
        fm = self._minimal_sizing_object(writes='a.py')
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert any(e['field'] == 'writes' for e in errors), errors

    def test_writes_non_string_item_rejected(self) -> None:
        fm = self._minimal_sizing_object(writes=[1])
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert any(e['field'].startswith('writes') for e in errors), errors

    def test_deliverable_id_valid_pattern_ok(self) -> None:
        fm = self._minimal_sizing_object(deliverable_id='dlv-example-abc123')
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'deliverable_id' for e in errors), errors

    def test_deliverable_id_null_ok(self) -> None:
        fm = self._minimal_sizing_object(deliverable_id=None)
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'deliverable_id' for e in errors), errors

    def test_deliverable_id_absent_ok(self) -> None:
        fm = self._minimal_sizing_object()
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'deliverable_id' for e in errors), errors

    def test_plan_fk_valid_path_ok(self) -> None:
        fm = self._minimal_sizing_object(plan='docs/plans/2026-08-10-example.md')
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'plan' for e in errors), errors

    def test_status_shipped_ok(self) -> None:
        fm = self._minimal_sizing_object(status='shipped')
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'status' for e in errors), errors

    def test_status_declined_ok(self) -> None:
        """2026-08-10 (docs/plans/2026-08-10-a-terminal-status-for-a-declined-sizing.md
        § C1): `declined` — routed, then the spend was refused — is a valid
        terminal status value alongside `shipped`/`superseded`."""
        fm = self._minimal_sizing_object(status='declined')
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'status' for e in errors), errors

    def test_status_invalid_value_rejected(self) -> None:
        """Regression guard for the AC1 addition: the enum must still reject
        an arbitrary string — declined is a member, not a widening to any string."""
        fm = self._minimal_sizing_object(status='declined-forever')
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert any(e['field'] == 'status' for e in errors), errors

    def test_reported_file_validates_clean(self) -> None:
        """The exact repro from the bug entry: a real on-disk sizing-object
        carrying deliverable_id must validate with zero errors."""
        repo_root = Path(__file__).resolve().parents[3]
        target = repo_root / 'state' / 'sizings' / '2026-08-10-are-two-thirds-of-healthy-repo-sessions.yaml'
        if not target.exists():
            pytest.skip(f'{target} not present on this checkout')
        content = target.read_text(encoding='utf-8')
        fm = yaml.safe_load(content)
        assert fm is not None
        assert fm.get('deliverable_id')
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not errors, errors

    def test_x_schema_version_at_least_1_8_0(self) -> None:
        # DoE's cross-repo
        # parity gate compares shapes ONLY when both sides' x-schema-version
        # are equal; an unequal-version divergence compares nothing and is
        # silent, which is how the deliverable-spine defect went unnoticed.
        # Pin this repo's own floor here since no dedicated version-parity
        # test exists in this repo (test_offerable_schema_vendoring_parity.py
        # checks vendoring presence, not this schema's version floor).
        schema = json.loads(_SIZING_OBJECT_SCHEMA.read_text(encoding='utf-8'))
        version = tuple(int(p) for p in schema['x-schema-version'].split('.'))
        assert version >= (1, 8, 0), schema['x-schema-version']

    def test_name_valid_short_label_ok(self) -> None:
        fm = self._minimal_sizing_object(name='Deliverable spine name check')
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'name' for e in errors), errors

    def test_name_absent_ok(self) -> None:
        """name is NOT in `required` -- absence means no label was written,
        never that the sizing is unnamed-by-policy."""
        fm = self._minimal_sizing_object()
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert not any(e['field'] == 'name' for e in errors), errors

    def test_name_over_60_chars_rejected(self) -> None:
        fm = self._minimal_sizing_object(name='x' * 61)
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert any(e['field'] == 'name' for e in errors), errors

    def test_name_null_rejected(self) -> None:
        """Unlike the required-and-nullable fork/xl_exit, name has no null
        arm -- null is a type violation, not a valid absence encoding."""
        fm = self._minimal_sizing_object(name=None)
        errors = validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)
        assert any(e['field'] == 'name' for e in errors), errors


class TestSizingObjectResearchPermanence:
    """`research.permanence` is declared on the request surface: working and permanent
    validate, anything else and any sibling typo are refused, and the old `output_class`
    spelling is refused."""

    @staticmethod
    def _errors(research):
        fm = TestSizingObjectDeliverableSpineFields._minimal_sizing_object(research=research)
        return validate_frontmatter(fm, _SIZING_OBJECT_SCHEMA)

    @pytest.mark.parametrize('permanence', ['working', 'permanent'])
    def test_declared_values_accepted(self, permanence) -> None:
        errors = self._errors({'value_class': 'corpus', 'permanence': permanence})
        assert not any('permanence' in str(e) for e in errors), errors

    def test_old_output_class_spelling_refused(self) -> None:
        assert self._errors({'value_class': 'corpus', 'output_class': 'permanent'})

    def test_absent_accepted(self) -> None:
        assert self._errors({'value_class': 'corpus'}) == []

    @pytest.mark.parametrize('bad', ['public', 'Permanent', '', None, True])
    def test_other_values_refused(self, bad) -> None:
        errors = self._errors({'value_class': 'corpus', 'permanence': bad})
        assert any('permanence' in str(e) for e in errors), errors

    def test_unknown_sibling_still_refused(self) -> None:
        errors = self._errors({'value_class': 'corpus', 'permanenc': 'permanent'})
        assert errors


class TestPlanCorpusValidatesAgainstBumpedSchema:
    """No-regression differential over the ENTIRE docs/plans/*.md corpus
    (plans and review sidecars alike -- sidecar-detection heuristics are
    documented non-exhaustive and irrelevant to what this test asserts):
    every file that validated against the pre-bump schema (git HEAD) still
    validates against the bumped one, and nothing newly fails. This is the
    precise form of AC1's "All 332 existing plans still validate" -- a raw
    validate-and-count against the bumped schema alone conflates pre-existing,
    out-of-scope corpus defects (sidecars missing required fields, one plan
    with a stale `status: shipped` not in the schema enum) with regressions
    this bump could introduce. Comparing bumped vs. pre-bump isolates exactly
    the latter.
    """

    def test_no_regression_vs_pre_bump_schema(self) -> None:
        repo_root = Path(__file__).resolve().parents[3]
        plans_dir = repo_root / 'docs' / 'plans'
        if not plans_dir.is_dir():
            pytest.skip('docs/plans absent (exported tree carries no corpus)')
        plan_paths = sorted(plans_dir.glob('*.md'))
        assert len(plan_paths) > 0, f'No plans found under {plans_dir}'

        baseline_schema = json.loads(
            subprocess.run(
                ['git', 'show', 'HEAD:coordinator_core/frontmatter/schemas/plan.schema.json'],
                cwd=repo_root, check=True, capture_output=True, text=True, timeout=30,
                stdin=subprocess.DEVNULL,
                **no_console_creationflags(),
            ).stdout
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            baseline_schema_path = Path(tmp_dir) / 'plan.schema.pre-bump.json'
            baseline_schema_path.write_text(json.dumps(baseline_schema), encoding='utf-8')
            regressions: list[str] = []
            validated_bumped = 0
            for path in plan_paths:
                content = path.read_text(encoding='utf-8')
                fm = parse_frontmatter(content)['frontmatter']
                if fm is None:
                    continue
                errors_before = validate_frontmatter(fm, baseline_schema_path)
                errors_after = validate_frontmatter(fm, _PLAN_SCHEMA)
                if errors_after:
                    if not errors_before:
                        regressions.append(f'{path.name}: newly fails: {errors_after}')
                else:
                    validated_bumped += 1

            assert not regressions, (
                f'{len(regressions)} file(s) validated before the sizing_object bump '
                f'and now fail:\n' + '\n'.join(regressions)
            )
            # Sanity: the bump should not have caused everything to silently no-op.
            assert validated_bumped > 0

    def test_sizing_object_bearing_plans_validate(self) -> None:
        """The 17 plans the memo found carrying `sizing_object:` as an
        unvalidated extension key now validate under the declared field."""
        repo_root = Path(__file__).resolve().parents[3]
        plans_dir = repo_root / 'docs' / 'plans'
        if not plans_dir.is_dir():
            pytest.skip('docs/plans absent (exported tree carries no corpus)')
        checked = 0
        for path in sorted(plans_dir.glob('*.md')):
            content = path.read_text(encoding='utf-8')
            fm = parse_frontmatter(content)['frontmatter']
            if fm is None or 'sizing_object' not in fm:
                continue
            checked += 1
            errors = validate_frontmatter(fm, _PLAN_SCHEMA)
            assert not any(e['field'] == 'sizing_object' for e in errors), (
                f'{path.name}: sizing_object failed to validate: {errors}'
            )
        assert checked >= 15, (
            f'Only found {checked} on-disk plans carrying sizing_object -- '
            'expected roughly the 17 the memo surveyed.'
        )


# ---------------------------------------------------------------------------
# Cross-field rule — carried_items shape (the schema half of the disposition
# gate; the ceremony-time counterpart lives in
# coordinator_core.ops.handoff_carry_gate, not here). Carry DEPTH is not
# validated on either side — carries are indefinite (DR-268).
# ---------------------------------------------------------------------------

class TestCarriedItemsShape:
    # handoff.schema.json 7.0.0 (DR-278) dropped `carry_count` from both
    # `carried_items[].required` and `.properties` — it is no longer part of
    # the schema at all. Fixtures below that still carry a `carry_count` key
    # keep it only as inert legacy data (see test_legacy_carry_count_is_inert):
    # `carried_items[]` has no `additionalProperties: false`, so its presence
    # or absence is schema-neutral. No fixture here relies on it being present.
    def test_absent_carried_items_ok(self) -> None:
        errors = validate_frontmatter(_valid_handoff(), _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'carried_items' for e in errors)

    def test_valid_carried_entry_ok(self) -> None:
        fm = _valid_handoff(carried_items=[
            {
                'carry_id': 'cf-windows-validation-3f2a1c', 'description': 'x',
                'carry_count': 1, 'disposition': 'carried',
            },
        ])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'carried_items' for e in errors)

    def test_legacy_carry_count_is_inert(self) -> None:
        """A carry_count left behind in an older handoff is neither required
        nor rejected — the field is gone from the schema, not forbidden."""
        fm = _valid_handoff(carried_items=[
            {'carry_id': 'cf-x-111111', 'description': 'x', 'carry_count': 9, 'disposition': 'carried'},
        ])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'carried_items' for e in errors)

    def test_terminal_disposition_without_detail_fails(self) -> None:
        fm = _valid_handoff(carried_items=[
            {'carry_id': 'cf-x-111111', 'description': 'x', 'carry_count': 1, 'disposition': 'closed'},
        ])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'carried_items' and 'disposition_detail' in e['error'] for e in errors)

    def test_terminal_disposition_with_detail_ok(self) -> None:
        fm = _valid_handoff(carried_items=[
            {
                'carry_id': 'cf-x-111111', 'description': 'x', 'carry_count': 1,
                'disposition': 'blocked', 'disposition_detail': 'needs a reachable Windows host',
            },
        ])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'carried_items' for e in errors)

    def test_carried_items_unaffected_by_plan_tasks_case_against_gate(self) -> None:
        """`case_against` is a plan-tasks-only leg, homed in
        `_cf_plan_tasks_disposition_shape` — NOT in the shared
        `_cf_disposition_shape` both callers reuse. A carried_items entry
        with no `case_against` key at all (the field doesn't exist on this
        schema) must validate clean even for a closed/terminal disposition
        with no PM-approval analogue."""
        fm = _valid_handoff(carried_items=[
            {
                'carry_id': 'cf-x-222222', 'description': 'x', 'carry_count': 1,
                'disposition': 'closed', 'disposition_detail': 'done, no case_against anywhere',
            },
        ])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'carried_items' for e in errors)
        assert not any(e['field'] == 'case_against' for e in errors)

    def test_cf_carried_items_shape_direct_no_carry_count_no_error(self) -> None:
        """Direct unit test of `_cf_carried_items_shape` — the cross-field rule
        itself, called directly rather than through `validate_frontmatter` —
        proving an entry with NO `carry_count` returns no error from this rule.
        This is the behavior DR-268 introduced (carry depth is never
        validated); calling the cross-field rule directly keeps this test
        independent of the base-schema `required` check regardless of what
        the vendored handoff.schema.json currently requires."""
        fm = {'carried_items': [
            {'carry_id': 'cf-x-333333', 'description': 'x', 'disposition': 'carried'},
        ]}
        assert _cf_carried_items_shape(fm) is None

    def test_non_list_carried_items_fails(self) -> None:
        fm = _valid_handoff(carried_items='not-a-list')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'carried_items' for e in errors)


# ---------------------------------------------------------------------------
# Cross-field rule — plan-tasks spine row disposition (C2, D2/D3/D4's
# hard-failing layer). plan-tasks.schema.json's x-schema-name is a PER-ROW
# schema, so validate_frontmatter(row, _PLAN_TASKS_SCHEMA) exercises exactly
# one spine row per call — mirrors TestCarriedItemsShape's case shapes.
# ---------------------------------------------------------------------------

def _valid_plan_task_row(**overrides) -> dict:
    """Minimal valid plan-tasks row (base-schema-required fields only)."""
    base = {
        'id': 'C1',
        'title': 'Test row',
        'change_kind': 'code-edit',
        'surface': 'some/path.py',
    }
    base.update(overrides)
    return base


class TestPlanTasksPerformer:
    def test_performer_em_validates(self) -> None:
        errors = validate_frontmatter(_valid_plan_task_row(performer='em'), _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'performer' for e in errors)

    def test_performer_bogus_rejected(self) -> None:
        errors = validate_frontmatter(_valid_plan_task_row(performer='bogus'), _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'performer' for e in errors)


class TestPlanTasksNotRuleNamesBranch:
    def test_legacy_reads_with_reads_at_head_names_allof_and_quotes_comment(self) -> None:
        row = _valid_plan_task_row(reads=['a.py'], reads_at_head=['b.py'])
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        hits = [e for e in errors if e['error'].startswith('value must NOT match the negated schema')]
        assert hits, errors
        branch = next(
            i for i, b in enumerate(
                json.loads(Path(_PLAN_TASKS_SCHEMA).read_text(encoding='utf-8'))['allOf']
            )
            if 'legacy `reads`' in b.get('$comment', '')
        )
        assert any(f'allOf[{branch}]' in e['error'] for e in hits)
        assert any('Cross-field rule (C1' in e['hint'] for e in hits)

    def test_commentless_not_branch_keeps_generic_hint(self, tmp_path: Path) -> None:
        schema_path = tmp_path / 's.schema.json'
        schema_path.write_text(
            json.dumps({'allOf': [{'not': {'required': ['a']}}]}), encoding='utf-8'
        )
        errors = validate_frontmatter({'a': 1}, schema_path)
        assert [e['error'] for e in errors] == ['value must NOT match the negated schema']
        assert not errors[0]['hint'].startswith('allOf[')

    def test_commentless_not_branch_hint_names_fields_and_index(self, tmp_path: Path) -> None:
        schema_path = tmp_path / 's.schema.json'
        schema_path.write_text(
            json.dumps({'allOf': [{'not': {'required': ['a', 'b']}}]}), encoding='utf-8'
        )
        errors = validate_frontmatter({'a': 1, 'b': 2}, schema_path)
        assert len(errors) == 1
        assert 'a, b' in errors[0]['hint'] and 'allOf[0]' in errors[0]['hint']
        assert not validate_frontmatter({'a': 1}, schema_path)

    def test_handoff_gate_notes_with_blocking_notes_names_both(self) -> None:
        errors = validate_frontmatter(
            {'gate_notes': 'x', 'blocking_notes': 'y'}, _HANDOFF_SCHEMA
        )
        hits = [e for e in errors if e['error'].startswith('value must NOT match')]
        assert any('gate_notes, blocking_notes' in e['hint'] for e in hits), errors

    def test_handoff_ready_to_fire_with_gate_dependency_names_field(self) -> None:
        errors = validate_frontmatter(
            {'deployment_state': 'ready_to_fire', 'gate_dependency': 'g'}, _HANDOFF_SCHEMA
        )
        hits = [e for e in errors if e['error'].startswith('value must NOT match')]
        assert any('gate_dependency' in e['hint'] for e in hits), errors

    def test_clean_row_has_no_not_refusal(self) -> None:
        errors = validate_frontmatter(_valid_plan_task_row(reads=['a.py']), _PLAN_TASKS_SCHEMA)
        assert not any('NOT match' in e['error'] for e in errors)


class TestPlanTasksDispositionShape:
    def test_default_open_row_ok(self) -> None:
        errors = validate_frontmatter(_valid_plan_task_row(), _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] in ('disposition', 'disposition_ref', 'pm_approved') for e in errors)

    def test_coded_with_valid_sha_and_detail_ok(self) -> None:
        row = _valid_plan_task_row(
            disposition='coded',
            disposition_ref='a1b2c3d',
            disposition_detail='shipped in a1b2c3d',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] in ('disposition', 'disposition_ref', 'pm_approved') for e in errors)

    def test_coded_with_no_detail_ok(self) -> None:
        """Regression: `close_out_and_stamp.py`'s `_auto_resolve_committed_open_rows`
        writes `disposition: coded` + `disposition_ref` and NO
        `disposition_detail` — plan-tasks.schema.json's `$comment` on the
        spun_off/backlogged conditional is explicit that `coded` is evidence
        of work done, not a scope decision, and is therefore exempt from the
        detail requirement. This must be schema-valid with no detail at all."""
        row = _valid_plan_task_row(
            disposition='coded',
            disposition_ref='304ecc26',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'disposition' and 'disposition_detail' in e['error'] for e in errors)

    def test_coded_requires_no_pm_approved(self) -> None:
        """D3: coded is evidence of work, not a scope decision — no PM gate."""
        row = _valid_plan_task_row(
            disposition='coded',
            disposition_ref='a1b2c3d',
            disposition_detail='shipped in a1b2c3d',
            pm_approved=False,
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'pm_approved' for e in errors)

    def test_coded_bad_sha_shape_rejected(self) -> None:
        row = _valid_plan_task_row(
            disposition='coded',
            disposition_ref='not-a-sha!,also-a-range..x',
            disposition_detail='bogus ref',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'disposition_ref' and 'hex SHA' in e['error'] for e in errors)

    def test_coded_repo_key_qualified_sha_ok(self) -> None:
        """plan-tasks 3.4.0: `<repo_key>:<sha>` names another repo's commit."""
        row = _valid_plan_task_row(disposition='coded', disposition_ref='agent_klabauter:7730d18f1b')
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'disposition_ref' for e in errors), errors

    @pytest.mark.parametrize('ref', ['c:7730d18f1b', 'Agent-Klabauter:7730d18f1b', 'a:b:7730d18f1b', 'agent_klabauter:'])
    def test_coded_malformed_repo_key_rejected(self, ref) -> None:
        """A one-character key (a drive letter), uppercase, a double prefix, or a bare key all refuse."""
        row = _valid_plan_task_row(disposition='coded', disposition_ref=ref)
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'disposition_ref' and 'hex SHA' in e['error'] for e in errors)

    def test_depends_on_plan_row_ok(self) -> None:
        """plan-tasks 3.4.0's cross-plan predecessor edge validates clean."""
        row = _valid_plan_task_row(depends_on_plan=[
            {'plan': 'docs/plans/2026-09-23-sibling.md', 'chunk': 'C1', 'gate_kind': 'epistemic-premise'},
        ])
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'].startswith('depends_on') for e in errors), errors

    def test_coded_missing_ref_rejected(self) -> None:
        row = _valid_plan_task_row(disposition='coded', disposition_detail='no ref given')
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'disposition' and 'disposition_ref' in e['error'] for e in errors)

    def test_spun_off_no_longer_requires_pm_approved(self) -> None:
        """DoE's 2026-08-05 ruling relaxed spun_off's pm_approved gate: moving
        a row to another plan drops no work, so there is no scope cut for the
        PM to ratify — the EM self-issues it now."""
        row = _valid_plan_task_row(
            disposition='spun_off',
            disposition_ref='docs/plans/2026-07-27-successor.md',
            disposition_detail='forked to successor plan',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'pm_approved' for e in errors)

    def test_spun_off_with_pm_approved_ok(self) -> None:
        row = _valid_plan_task_row(
            disposition='spun_off',
            disposition_ref='docs/plans/2026-07-27-successor.md',
            disposition_detail='forked to successor plan',
            pm_approved=True,
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] in ('disposition', 'disposition_ref', 'pm_approved') for e in errors)

    def test_backlogged_ref_rejects_comma_list(self) -> None:
        row = _valid_plan_task_row(
            disposition='backlogged',
            disposition_ref='state/improvement-queue/a.yaml, state/improvement-queue/b.yaml',
            disposition_detail='deferred to backlog',
            pm_approved=True,
            case_against='not worth the cycles right now',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'disposition_ref' and 'repo-relative path' in e['error'] for e in errors)

    def test_backlogged_ref_rejects_range(self) -> None:
        row = _valid_plan_task_row(
            disposition='backlogged',
            disposition_ref='state/improvement-queue/a..b.yaml',
            disposition_detail='deferred to backlog',
            pm_approved=True,
            case_against='not worth the cycles right now',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'disposition_ref' and 'repo-relative path' in e['error'] for e in errors)

    def test_wont_do_with_detail_and_no_ref_and_pm_approved_ok(self) -> None:
        row = _valid_plan_task_row(
            disposition='wont_do',
            disposition_detail='declined — out of scope',
            pm_approved=True,
            case_against='out of scope for this plan, not worth the churn',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] in ('disposition', 'disposition_ref', 'pm_approved') for e in errors)

    def test_wont_do_requires_pm_approved(self) -> None:
        row = _valid_plan_task_row(
            disposition='wont_do',
            disposition_detail='declined — out of scope',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'pm_approved' for e in errors)

    def test_wont_do_carrying_ref_rejected(self) -> None:
        row = _valid_plan_task_row(
            disposition='wont_do',
            disposition_detail='declined — out of scope',
            disposition_ref='docs/plans/should-not-be-here.md',
            pm_approved=True,
            case_against='out of scope for this plan, not worth the churn',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'disposition' and 'disposition_ref' in e['error'] for e in errors)

    def test_non_open_missing_detail_rejected(self) -> None:
        row = _valid_plan_task_row(
            disposition='spun_off',
            disposition_ref='docs/plans/successor.md',
            pm_approved=True,
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'disposition' and 'disposition_detail' in e['error'] for e in errors)

    def test_legacy_deferred_true_pm_approved_false_rejected(self) -> None:
        """allOf[0] on a LEGACY plan: `deferred: true` + `pm_approved: false`
        is HARD-REJECTED at the schema layer, not merely flagged by DoE's
        plan-coverage-checker (P119-C1's tightening — truthiness, not
        presence)."""
        row = _valid_plan_task_row(deferred=True, pm_approved=False)
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'pm_approved' for e in errors)

    def test_legacy_deferred_true_pm_approved_true_still_validates(self) -> None:
        """The other verdict on the same leg: a properly-ratified legacy
        deferral still passes — the tightening narrows, it does not
        newly reject the correct shape."""
        row = _valid_plan_task_row(deferred=True, pm_approved=True)
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'pm_approved' for e in errors)


class TestPlanTasksWritesDeclared:
    """`_cf_plan_tasks_writes_declared` (sibling to
    `_cf_plan_tasks_disposition_shape`): a non-deferred, open row must
    declare `writes` — `writes: []` counts as declared; an ABSENT key OR a
    present-but-null value (`writes:` with nothing after it, `writes: null`)
    fails, matching `spine_read`'s AC2 UNDECLARED predicate exactly. Called
    directly (not via `validate_frontmatter`) since the retro-safety cutoff
    needs a `plan_created` this function derives from no row on its own —
    `validate_frontmatter`'s public API never forwards it."""

    _POST_CUTOFF = '2026-08-19'
    _PRE_CUTOFF = '2026-07-01'

    def test_absent_writes_on_open_row_fails(self) -> None:
        row = _valid_plan_task_row()
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is not None
        assert error['field'] == 'writes'
        assert 'C1' in error['error']

    def test_empty_writes_list_passes(self) -> None:
        row = _valid_plan_task_row(writes=[])
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is None

    def test_deferred_row_passes_regardless_of_writes(self) -> None:
        row = _valid_plan_task_row(deferred=True)
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is None

    def test_coded_row_passes_regardless_of_writes(self) -> None:
        row = _valid_plan_task_row(
            disposition='coded',
            disposition_ref='a1b2c3d',
        )
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is None

    def test_pre_cutoff_plan_passes(self) -> None:
        row = _valid_plan_task_row()
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._PRE_CUTOFF)
        assert error is None

    def test_unforwarded_plan_created_passes(self) -> None:
        """A caller that does not wire `plan_created` through (both write
        guards' `_plan_tasks_spine_errors` now do; this covers any other
        caller that doesn't) must not reject — see the function's own
        docstring for why unforwarded and genuinely-absent read identically
        here."""
        row = _valid_plan_task_row()
        error = _cf_plan_tasks_writes_declared(row)
        assert error is None

    def test_absent_writes_passes_on_an_epistemic_premise_gated_row(self) -> None:
        """The one sanctioned omission. `spine_read`'s AC2 gives an ABSENT
        key the UNDECLARED sentinel ("unknown, collides with everything"),
        which is what forces wave separation and lets
        `wave_map._compute_held_out` hold the row out of the pass. A row
        whose surface a predecessor names cannot declare `writes` yet, and
        must NOT be pushed toward `writes: []` — that is the positive claim
        "writes nothing", and `pathspec.commit_pathspec` silently drops a
        declared-empty row from a SHARED wave's pathspec, losing its work."""
        row = _valid_plan_task_row(
            depends_on=[{'chunk': 'C0', 'gate_kind': 'epistemic-premise'}],
        )
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is None

    def test_absent_writes_still_fails_on_a_runtime_gated_row(self) -> None:
        """The carve-out is scoped to `epistemic-premise` alone. An
        `output-consumption-runtime` edge means the predecessor's artifact
        must exist at runtime — the surface is knowable, so the omission has
        no alibi."""
        row = _valid_plan_task_row(
            depends_on=[{'chunk': 'C0', 'gate_kind': 'output-consumption-runtime'}],
        )
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is not None
        assert error['field'] == 'writes'

    def test_absent_writes_still_fails_on_a_malformed_bare_id_edge(self) -> None:
        """A bare-chunk-id `depends_on` entry is not a valid edge (the schema
        requires objects with chunk/gate_kind), so it cannot earn the
        carve-out. Belt-and-braces against the shorthand that broke a real
        emit: the malformed edge must not read as an epistemic alibi."""
        row = _valid_plan_task_row(depends_on=['C0'])
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is not None

    def test_null_writes_value_fails_same_as_absent_key(self) -> None:
        """`writes: null` (or a bare `writes:` with nothing after it) parses
        to `None`, exactly like an absent key. `spine_read.read_spine`'s AC2
        collapses BOTH spellings to the UNDECLARED sentinel (see
        `spine_read.py`'s `writes is None` branch) — a guard keyed on mere
        key-presence (`'writes' in row`) would let this spelling through
        wearing a colon while the emitter still reads it as undeclared. Must
        fail identically to the absent-key case."""
        row = _valid_plan_task_row(writes=None)
        assert 'writes' in row  # key present, value null -- the trap case
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is not None
        assert error['field'] == 'writes'

    def test_null_writes_passes_on_an_epistemic_premise_gated_row(self) -> None:
        """The null spelling earns the same epistemic-premise carve-out as
        the absent-key spelling -- both are UNDECLARED to `spine_read`."""
        row = _valid_plan_task_row(
            writes=None,
            depends_on=[{'chunk': 'C0', 'gate_kind': 'epistemic-premise'}],
        )
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is None

    def test_hint_does_not_offer_writes_empty_list_as_the_omission_remedy(self) -> None:
        """Regression pin for the exact prior inversion: the first version of
        this rule told authors to write `writes: []` to fix an omission,
        which is the un-alibi'd-omission bug wearing a colon (see this
        function's own NEGATIVE SPEC docstring section). The hint text is
        unguarded prose an editor could silently re-invert while every other
        test stays green, so pin its content directly: it must name omission
        (via the epistemic-premise gate) as the correct remedy, and must not
        read as instructing `writes: []` as a fix for the omission case."""
        row = _valid_plan_task_row()
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        hint = error['hint']
        assert 'epistemic-premise' in hint
        assert "'writes: []' means it writes nothing" in hint
        assert not hint.startswith("Write 'writes: []'")
        assert "omit 'writes' only on a row gated" in hint.lower()

    def test_epistemic_premise_carve_out_matches_the_schema_enum_member(self) -> None:
        """`_cf_plan_tasks_writes_declared` hardcodes the literal
        `'epistemic-premise'`; `wave_map` independently names it
        `_EPISTEMIC_PREMISE`. Neither derives from
        `plan-tasks.schema.json`'s `depends_on.items.properties.gate_kind`
        enum, so nothing catches the two (three, counting the schema) drifting
        apart. Drive the row's `gate_kind` FROM THE SCHEMA -- not a literal in
        this test -- so a rename on any side is caught here."""
        schema = json.loads(_PLAN_TASKS_SCHEMA.read_text())
        enum = schema['properties']['depends_on']['items']['properties']['gate_kind']['enum']
        assert 'epistemic-premise' in enum
        schema_gate_kind = next(v for v in enum if v == 'epistemic-premise')
        row = _valid_plan_task_row(
            depends_on=[{'chunk': 'C0', 'gate_kind': schema_gate_kind}],
        )
        error = _cf_plan_tasks_writes_declared(row, plan_created=self._POST_CUTOFF)
        assert error is None


class TestPlanTasksCaseAgainstShape:
    """Hard-rejection leg for the cross-repo DoE memo (2026-08-06, leg 1):
    a closed scope-cut row (backlogged/wont_do) needs a non-empty
    case_against. Homed in `_cf_plan_tasks_disposition_shape`, NOT the
    shared `_cf_disposition_shape` — see that function's docstring for why
    the memo's named locus (`_cf_disposition_shape`) is wrong: it is the
    handoff/plan-tasks common subset and `carried_items` has no
    `case_against` field at all.
    """

    def test_backlogged_absent_case_against_rejected(self) -> None:
        row = _valid_plan_task_row(
            disposition='backlogged',
            disposition_detail='deferred to backlog',
            disposition_ref='state/improvement-queue/a.yaml',
            pm_approved=True,
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'case_against' for e in errors)

    def test_backlogged_whitespace_case_against_rejected(self) -> None:
        row = _valid_plan_task_row(
            disposition='backlogged',
            disposition_detail='deferred to backlog',
            disposition_ref='state/improvement-queue/a.yaml',
            pm_approved=True,
            case_against='   \n\t  ',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'case_against' for e in errors)

    def test_wont_do_absent_case_against_rejected(self) -> None:
        row = _valid_plan_task_row(
            disposition='wont_do',
            disposition_detail='declined — out of scope',
            pm_approved=True,
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'case_against' for e in errors)

    def test_wont_do_whitespace_case_against_rejected(self) -> None:
        row = _valid_plan_task_row(
            disposition='wont_do',
            disposition_detail='declined — out of scope',
            pm_approved=True,
            case_against='  ',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert any(e['field'] == 'case_against' for e in errors)

    def test_wont_do_non_blank_case_against_ok(self) -> None:
        row = _valid_plan_task_row(
            disposition='wont_do',
            disposition_detail='declined — out of scope',
            pm_approved=True,
            case_against='out of scope for this plan, not worth the churn',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'case_against' for e in errors)

    def test_spun_off_never_requires_case_against(self) -> None:
        """spun_off is deliberately excluded — nothing leaves the corpus on
        a spinoff, so there is no scope cut to argue against (DoE
        2026-08-05 ruling)."""
        row = _valid_plan_task_row(
            disposition='spun_off',
            disposition_ref='docs/plans/2026-07-27-successor.md',
            disposition_detail='forked to successor plan',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'case_against' for e in errors)

    def test_coded_never_requires_case_against(self) -> None:
        row = _valid_plan_task_row(
            disposition='coded',
            disposition_ref='a1b2c3d',
            disposition_detail='shipped in a1b2c3d',
        )
        errors = validate_frontmatter(row, _PLAN_TASKS_SCHEMA)
        assert not any(e['field'] == 'case_against' for e in errors)

    def test_case_against_gate_survives_governed_suppression(self) -> None:
        """governed=True suppresses the pm_approved leg only — case_against
        argues the scope cut itself, independent of which authorization
        mechanism ratified it, so it must still fire."""
        row = {
            'id': 'C2',
            'disposition': 'backlogged',
            'disposition_detail': 'because',
            'disposition_ref': 'docs/plans/x.md',
        }
        error = _cf_plan_tasks_disposition_shape(row, governed=True)
        assert error is not None
        assert error['field'] == 'case_against'


class TestPlanTasksGovernedSchemaStillStripsAllOf0:
    """Regression census row 2 (P119-C1's strip trap): `allOf[0]`'s `then`
    grew a `pm_approved` `const: true` alongside its `required: [pm_approved]`
    (shape (a) of the two the plan named, the smaller diff). Confirms the
    predicate `_plan_tasks_schema_without_pm_approved_required` strips
    branches on still matches allOf[0] after that edit — if the `required`
    list had been dropped in favour of the `const` alone, allOf[0] would
    silently SURVIVE into the governed schema and begin rejecting governed
    rows that carry no `pm_approved` key at all. This is the only way that
    trap gets caught by a test rather than by a peer."""

    def test_governed_schema_still_lacks_allof0(self) -> None:
        legacy_required_branches = [
            b for b in _PLAN_TASKS_SCHEMA_DICT['allOf']
            if 'pm_approved' in b.get('then', {}).get('required', [])
        ]
        governed_required_branches = [
            b for b in _PLAN_TASKS_SCHEMA_GOVERNED_DICT['allOf']
            if 'pm_approved' in b.get('then', {}).get('required', [])
        ]
        assert legacy_required_branches, (
            "sanity: the legacy schema must still carry pm_approved-required "
            "branches for this test to mean anything"
        )
        assert governed_required_branches == []

    def test_governed_closed_row_with_no_pm_approved_key_still_passes(self) -> None:
        """A governed closed row (backlogged, detailed) with NO `pm_approved`
        key at all must still validate against the governed schema — the
        strip trap's actual failure mode."""
        row = _valid_plan_task_row(
            disposition='backlogged',
            disposition_ref='docs/plans/x.md',
            disposition_detail='because',
        )
        errors = _validate_json_schema_node(
            row, _PLAN_TASKS_SCHEMA_GOVERNED_DICT, _PLAN_TASKS_SCHEMA_GOVERNED_DICT
        )
        assert not any(e['field'] == 'pm_approved' for e in errors)


class TestPlanTasksSchemaWithoutPmApprovedRequiredIsNonMutating:
    """Regression guard for the order-dependent-test-pollution class of bug
    (2026-07-29): `_plan_tasks_schema_without_pm_approved_required` is called
    with a shared, module-level schema dict from three call sites
    (`ops/plan_tasks_mutate.py`'s mutate path and both write guards'
    per-row leg), each of which resolves its OWN schema object once and
    reuses it across many rows/tests in the same process. If this
    derivation ever mutated its input in place (or shallow-copied so the
    `allOf` list — or a branch dict inside it — aliased the source), the
    corruption would be invisible to a test run in isolation and would only
    surface as a spooky failure in a DIFFERENT test file that happens to run
    later in the same process and reads the same shared schema object. This
    was the prime suspect investigated for exactly that failure shape; it
    turned out NOT to be the root cause of that particular bug (see
    `TestPlanTasksSpineDeny::test_governed_closed_row_without_pm_approved_passes_schema_layer`
    in `coordinator_core/write_guards/tests/test_validate_frontmatter_schema_deny.py`
    for the actual defect), but the hazard this derivation would create if
    it ever DID mutate in place is real and worth guarding directly rather
    than only indirectly via the write-guard tests.
    """

    def test_source_schema_is_byte_identical_after_derivation(self) -> None:
        import copy

        source = copy.deepcopy(_PLAN_TASKS_SCHEMA_DICT)
        before = copy.deepcopy(source)
        _plan_tasks_schema_without_pm_approved_required(source)
        assert source == before, (
            "deriving the governed (pm_approved-not-required) variant must not "
            "mutate the source schema dict passed in — a future in-place edit "
            "here would silently corrupt every other reader sharing this object"
        )

    def test_returned_variant_is_a_distinct_object_not_an_alias(self) -> None:
        source = {"allOf": [{"then": {"required": ["pm_approved"]}}]}
        variant = _plan_tasks_schema_without_pm_approved_required(source)
        assert variant is not source
        assert variant["allOf"] is not source["allOf"]
        # The dropped branch must still be present, untouched, on the source.
        assert source["allOf"] == [{"then": {"required": ["pm_approved"]}}]
        assert variant["allOf"] == []

    def test_default_arg_derivation_does_not_mutate_module_level_dict(self) -> None:
        """`_PLAN_TASKS_SCHEMA_GOVERNED_DICT` is derived once at import time
        by calling this function with no `schema` argument (defaulting to
        `_PLAN_TASKS_SCHEMA_DICT`). Calling it again here (as a write guard
        or `ops/plan_tasks_mutate.py` would, resolving their own copy) must
        not retroactively corrupt the ALREADY-derived module-level default,
        since callers across the process hold onto that object for the
        lifetime of the interpreter.
        """
        import copy

        from coordinator_core.frontmatter.schema_validate import (
            _PLAN_TASKS_SCHEMA_GOVERNED_DICT,
        )

        before = copy.deepcopy(_PLAN_TASKS_SCHEMA_GOVERNED_DICT)
        _plan_tasks_schema_without_pm_approved_required()
        assert _PLAN_TASKS_SCHEMA_GOVERNED_DICT == before


# ---------------------------------------------------------------------------
# Ordering lint (C3, D5): closed rows sort to the bottom of the spine.
#
# check_plan_tasks_ordering operates on a plan's WHOLE raw source text (not
# a single row's frontmatter dict, unlike TestPlanTasksDispositionShape
# above) — it locates the ```yaml plan-tasks``` fence itself.
# ---------------------------------------------------------------------------

def _plan_source(tasks_yaml: str, *, heading: str = '## Tasks') -> str:
    """Build a minimal plan document with a `## Tasks` section wrapping a
    ```yaml plan-tasks``` fenced block, matching body_blocks.locate_fenced_block's
    default heading/info-string."""
    return (
        "# A plan\n\n"
        f"{heading}\n\n"
        "```yaml plan-tasks\n"
        f"{tasks_yaml}\n"
        "```\n"
    )


class TestPlanTasksOrdering:
    def test_all_open_ok(self) -> None:
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "- id: C2\n"
            "  title: two\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_all_closed_ok(self) -> None:
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "  disposition: coded\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: wont_do\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_open_rows_before_closed_rows_ok(self) -> None:
        """Valid D5 shape: every open row precedes every closed row."""
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: coded\n"
            "- id: C3\n"
            "  title: three\n"
            "  disposition: wont_do\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_open_row_after_coded_row_ok(self) -> None:
        """Order inside `do` is free (DoE ruling 2026-10-09 retired the 2026-07-29
        open-above-coded sub-order): coding a row must never force it to move."""
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "  disposition: coded\n"
            "- id: C2\n"
            "  title: two\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_coded_row_after_open_row_ok(self) -> None:
        """The correct order within `do`: open before coded."""
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: coded\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_do_row_after_defer_row_rejected(self) -> None:
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "  disposition: backlogged\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: coded\n"
        )
        error = check_plan_tasks_ordering(source)
        assert error is not None
        assert error['field'] == 'plan-tasks'
        assert "'C2'" in error['error']
        assert "'C1'" in error['error']

    def test_defer_row_after_ruled_out_row_rejected(self) -> None:
        """The third group is ordered too — ruled_out sorts below defer."""
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "  disposition: wont_do\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: spun_off\n"
        )
        error = check_plan_tasks_ordering(source)
        assert error is not None
        assert "'C2'" in error['error']

    def test_three_groups_in_order_ok(self) -> None:
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: coded\n"
            "- id: C3\n"
            "  title: three\n"
            "  disposition: spun_off\n"
            "- id: C4\n"
            "  title: four\n"
            "  disposition: backlogged\n"
            "- id: C5\n"
            "  title: five\n"
            "  disposition: wont_do\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_four_way_grouping_order_accepted(self) -> None:
        """C3 (2026-08-05): `_PLAN_TASKS_GROUPING_ORDER` is the four-way
        ('do', 'spun_off', 'defer', 'ruled_out') -- spun_off split out of
        'defer' into its own grouping, sorting between live 'do' work and
        the two PM-gated groupings. Same shape as
        `test_three_groups_in_order_ok` above; named explicitly for the C3
        regression so the four-way order has a test that says so on its
        face, not only one inherited from the three-group era."""
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: coded\n"
            "- id: C3\n"
            "  title: three\n"
            "  disposition: spun_off\n"
            "- id: C4\n"
            "  title: four\n"
            "  disposition: backlogged\n"
            "- id: C5\n"
            "  title: five\n"
            "  disposition: wont_do\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_backlogged_before_spun_off_now_rejected(self) -> None:
        """Old (pre-C3) three-way order treated spun_off and backlogged as
        interchangeable members of the same 'defer' grouping -- their
        relative order was free. Post-C3, spun_off has its own grouping
        strictly between 'do' and 'defer' (D5), so a backlogged row before
        a spun_off row is now a violation where it previously was not."""
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "  disposition: backlogged\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: spun_off\n"
        )
        error = check_plan_tasks_ordering(source)
        assert error is not None
        assert "'C2'" in error['error']

    def test_spun_off_before_backlogged_ok(self) -> None:
        """The correct order under the C3 four-way split: spun_off precedes
        backlogged (both differ from the pre-C3 same-grouping tolerance
        exercised in the sibling rejected case above)."""
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "  disposition: spun_off\n"
            "- id: C2\n"
            "  title: two\n"
            "  disposition: backlogged\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_open_row_interleaved_among_closed_rows_rejected(self) -> None:
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "  disposition: spun_off\n"
            "- id: C2\n"
            "  title: two\n"
            "- id: C3\n"
            "  title: three\n"
            "  disposition: wont_do\n"
        )
        error = check_plan_tasks_ordering(source)
        assert error is not None
        assert "'C2'" in error['error']

    def test_default_open_when_disposition_absent(self) -> None:
        """A row with no disposition key defaults to 'open' (D1) for
        ordering purposes too, not just schema validation."""
        source = _plan_source(
            "- id: C1\n"
            "  title: one\n"
            "  disposition: backlogged\n"
            "- id: C2\n"
            "  title: two\n"
        )
        error = check_plan_tasks_ordering(source)
        assert error is not None
        assert "'C2'" in error['error']

    def test_empty_spine_ok(self) -> None:
        source = _plan_source("[]")
        assert check_plan_tasks_ordering(source) is None

    def test_absent_spine_returns_none(self) -> None:
        """No ```yaml plan-tasks``` fence at all — nothing to check."""
        source = "# A plan\n\nNo tasks here.\n"
        assert check_plan_tasks_ordering(source) is None

    def test_malformed_spine_returns_none(self) -> None:
        """Two fences with the same info-string anywhere in the doc ->
        body_blocks MALFORMED — this lint defers to that surface rather than
        raising its own error."""
        source = (
            "# A plan\n\n"
            "## Tasks\n\n"
            "```yaml plan-tasks\n- id: C1\n  title: one\n```\n\n"
            "## Other\n\n"
            "```yaml plan-tasks\n- id: C2\n  title: two\n```\n"
        )
        assert check_plan_tasks_ordering(source) is None

    def test_unparseable_yaml_returns_none(self) -> None:
        source = _plan_source("not: valid: yaml: [unterminated")
        assert check_plan_tasks_ordering(source) is None

    def test_non_list_body_returns_none(self) -> None:
        source = _plan_source("just_a_string")
        assert check_plan_tasks_ordering(source) is None


# ---------------------------------------------------------------------------
# handoff-archived: no cross-field rules applied
# ---------------------------------------------------------------------------

class TestHandoffArchivedSchema:
    def test_archived_no_cross_field_rules(self) -> None:
        """handoff-archived schema applies no cross-field rules (by design)."""
        # This would fail cross-field rules if applied against the handoff schema
        fm = _valid_archived_handoff(
            deployment_state='awaiting_gate',  # would require gate_dependency on active schema
        )
        errors = validate_frontmatter(fm, _HANDOFF_ARCHIVED_SCHEMA)
        # No cross-field error expected for awaiting_gate without gate_dependency
        assert not any(e['field'] == 'gate_dependency' for e in errors)

    def test_archived_required_fields_enforced(self) -> None:
        """Required fields are still enforced on archived handoffs."""
        fm = _valid_archived_handoff()
        del fm['title']
        errors = validate_frontmatter(fm, _HANDOFF_ARCHIVED_SCHEMA)
        assert any(e['field'] == 'title' for e in errors)

    def test_archived_enum_status_enforced(self) -> None:
        """Status enum is still enforced on archived handoffs."""
        fm = _valid_archived_handoff(status='bad_status')
        errors = validate_frontmatter(fm, _HANDOFF_ARCHIVED_SCHEMA)
        assert any(e['field'] == 'status' for e in errors)

    def test_archived_allows_superseded_status(self) -> None:
        """handoff-archived allows 'superseded' status (legacy tolerance)."""
        fm = _valid_archived_handoff(status='superseded')
        errors = validate_frontmatter(fm, _HANDOFF_ARCHIVED_SCHEMA)
        assert not any(e['field'] == 'status' for e in errors)


# ---------------------------------------------------------------------------
# match_schema archive-path precedence + tree-walk collection glob (F1-F3,
# code-reviewer 2026-07-27 on commit 93c52d84).
# ---------------------------------------------------------------------------

class TestArchivePathPrecedence:
    """match_schema(): a file under archive/handoffs/ resolves to
    handoff-archived (not the live handoff schema), scoped to a kind that
    is itself a handoff-family kind — see match_schema's kind-gate
    negative-spec."""

    def test_archived_path_with_handoff_kind_resolves_to_handoff_archived(self) -> None:
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        fm = {'kind': 'session-handoff'}
        resolved = match_schema('archive/handoffs/2026-07-05-foo.md', fm, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == 'handoff-archived'

    def test_live_path_with_handoff_kind_resolves_to_live_handoff_schema(self) -> None:
        """Same kind, live (non-archive) path — resolves to the CURRENT
        vocabulary schema, not handoff-archived. Pins the archive-path
        check as path-scoped, not a blanket kind-first inversion."""
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        fm = {'kind': 'session-handoff'}
        resolved = match_schema('state/handoffs/2026-07-05-foo.md', fm, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == 'handoff'

    def test_archived_path_with_non_handoff_kind_does_not_force_handoff_archived(self) -> None:
        """Finding 2: a misfiled non-handoff record under archive/handoffs/
        must NOT be force-validated against handoff-archived — its own
        declared kind wins. Uses a synthetic schemas dict (rather than the
        live vendored registry, which today registers `kind:` only for
        handoff) so the gate is exercised against a kind that resolves via
        _byKind to a genuinely different schema, isolating this from
        whatever kinds the real corpus happens to register."""
        schemas = {
            '_byGlob': [],
            '_byKind': {'session-handoff': 'handoff', 'other-record': 'other-schema'},
            'handoff': {'x-schema-name': 'handoff'},
            'handoff-archived': {'x-schema-name': 'handoff-archived'},
            'other-schema': {'x-schema-name': 'other-schema'},
        }
        fm = {'kind': 'other-record'}
        resolved = match_schema('archive/handoffs/2026-07-05-foo.md', fm, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == 'other-schema'

    def test_archived_path_with_no_kind_still_forces_handoff_archived(self) -> None:
        """No declared kind at all — path-only fallback still routes to
        handoff-archived (kind-gate only excludes a kind that resolves
        elsewhere, it does not require a kind to be present)."""
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        resolved = match_schema('archive/handoffs/2026-07-05-foo.md', None, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == 'handoff-archived'

    def test_retired_status_passes_archived_fails_live(self) -> None:
        """Finding 3(c): retired vocabulary tolerated by handoff-archived
        must still fail the live handoff schema, pinning the intended
        precedence behavior end-to-end through match_schema.

        Uses status='superseded', NOT the reviewer's originally-suggested
        'status: consumed' — DR-084 P4 (landed 2026-07-22) retired
        'consumed' from BOTH the handoff and handoff-archived enums, so it
        no longer demonstrates the archived/live divergence (it now fails
        both). 'superseded' is the vocabulary still uniquely tolerated by
        handoff-archived (see handoff-archived.schema.json's status
        description: legacy/archived read-tolerance) while rejected by the
        live handoff schema — this is the actual retired-vocabulary case
        that exercises the divergence today.
        """
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        fm = _valid_archived_handoff(kind='session-handoff', status='superseded')

        archived_resolved = match_schema('archive/handoffs/2026-07-05-foo.md', fm, schemas)
        assert archived_resolved['schemaName'] == 'handoff-archived'
        archived_result = validate_frontmatter_obj(fm, archived_resolved['schema'])
        assert not any(e['field'] == 'status' for e in (archived_result.get('errors') or []))

        live_resolved = match_schema('state/handoffs/2026-07-05-foo.md', fm, schemas)
        assert live_resolved['schemaName'] == 'handoff'
        live_result = validate_frontmatter_obj(fm, live_resolved['schema'])
        assert any(e['field'] == 'status' for e in (live_result.get('errors') or []))


class TestUnregisteredKindSkipsGlobFallback:
    """match_schema(): a declared kind no schema registers gets no schema, not the path glob."""

    _VERDICT_PATH = 'docs/research/spikes/x/verdict.md'

    def test_unregistered_kind_on_verdict_path_resolves_to_none(self) -> None:
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        fm = {'title': 't', 'kind': 'spike-inconclusive'}
        assert match_schema(self._VERDICT_PATH, fm, schemas) is None

    def test_no_kind_on_verdict_path_still_resolves_and_fails_verdict_fields(self) -> None:
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        fm = {'title': 't'}
        resolved = match_schema(self._VERDICT_PATH, fm, schemas)
        assert resolved is not None
        result = validate_frontmatter_obj(fm, resolved['schema'])
        missing = {e['field'] for e in (result.get('errors') or [])}
        assert {'verdict', 'mechanism'} <= missing

    def test_registered_kind_still_resolves_by_kind(self) -> None:
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        resolved = match_schema(self._VERDICT_PATH, {'kind': 'session-handoff'}, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == 'handoff'

    @staticmethod
    def _delivery_shape_schemas():
        return {
            '_byKind': {},
            '_byGlob': [
                {'glob': 'cross-repo/**/*.md', 'schemaName': 'cross-repo-memo'},
                {'glob': 'docs/research/spikes/*/verdict.md', 'schemaName': 'verdict'},
            ],
            'cross-repo-memo': {'x': 'memo'},
            'verdict': {'x': 'verdict'},
        }

    def test_memo_with_unregistered_kind_still_routes_by_glob(self) -> None:
        resolved = match_schema('cross-repo/doe/m.md', {'kind': 'fyi'}, self._delivery_shape_schemas())
        assert resolved is not None
        assert resolved['schemaName'] == 'cross-repo-memo'

    def test_non_memo_glob_still_skipped_for_unregistered_kind(self) -> None:
        schemas = self._delivery_shape_schemas()
        assert match_schema(self._VERDICT_PATH, {'kind': 'fyi'}, schemas) is None


class TestPlansIndexRoutingExclusion:
    """match_schema(): docs/plans/INDEX.md and docs/plans/README.md (the
    plan-collector's own directory-index exclusion set,
    `_PLAN_DIR_INDEX_FILENAMES`) resolve to None — not the `plan` schema's
    glob-fallback — when they carry no declared `kind:`. See match_schema's
    second-amendment docstring."""

    def test_index_md_no_frontmatter_resolves_to_none(self) -> None:
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        resolved = match_schema('docs/plans/INDEX.md', None, schemas)
        assert resolved is None

    def test_readme_md_no_frontmatter_resolves_to_none(self) -> None:
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        resolved = match_schema('docs/plans/README.md', None, schemas)
        assert resolved is None

    def test_real_plan_still_resolves_to_plan_schema(self) -> None:
        """Regression guard: an ordinary plan file is unaffected."""
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        resolved = match_schema('docs/plans/2026-01-01-a-real-plan.md', None, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == 'plan'

    def test_plan_adjacent_evidence_yaml_resolves_to_none(self) -> None:
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        for path in (
            'docs/plans/2026-11/2026-11-05-x-8a0ad1.evidence.yaml',
            'docs/plans/2026-11-05-x.evidence.yaml',
        ):
            assert match_schema(path, None, schemas) is None
            assert match_schema(path, {'title': 'x'}, schemas) is None

    def test_plan_md_beside_evidence_yaml_still_resolves_to_plan(self) -> None:
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        resolved = match_schema('docs/plans/2026-11/2026-11-05-x-8a0ad1.md', None, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == 'plan'

    def test_evidence_yaml_helper_is_the_lint_tree_exclusion(self) -> None:
        from coordinator_core.frontmatter.schema_validate import _is_plan_dir_index_routing_excluded
        assert _is_plan_dir_index_routing_excluded('docs/plans/2026-11/a.evidence.yaml', None)
        assert not _is_plan_dir_index_routing_excluded('docs/plans/2026-11/a.md', None)
        assert not _is_plan_dir_index_routing_excluded(
            'docs/plans/2026-11/a.evidence.yaml', {'kind': 'plan'}
        )

    def test_problems_index_md_no_frontmatter_resolves_to_none(self) -> None:
        """`_RECORD_DIR_INDEX_PREFIXES` also covers `docs/problems/` — an
        INDEX.md there with no declared `kind:` is routing-excluded the same
        way as docs/plans/ and docs/decisions/."""
        schemas = load_schemas(_AGENT_KLABAUTER_SCHEMAS_DIR)
        resolved = match_schema('docs/problems/INDEX.md', None, schemas)
        assert resolved is None

    def test_index_md_with_declared_kind_still_routes_via_kind(self) -> None:
        """Kind-gate: a docs/plans/INDEX.md that DOES declare a `kind:`
        resolving via `_byKind` is not routing-excluded — it still routes
        to that kind's schema, mirroring the archive-path kind-gate."""
        schemas = {
            '_byGlob': [],
            '_byKind': {'session-handoff': 'handoff'},
            'handoff': {'x-schema-name': 'handoff'},
        }
        fm = {'kind': 'session-handoff'}
        resolved = match_schema('docs/plans/INDEX.md', fm, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == 'handoff'


class TestTreeWalkArchiveGlobCollection:
    """lint_tree's collection-glob override (_GLOB_OVERRIDES) reaches
    nested archive/handoffs/<month>/*.md files that the vendored
    single-star applies_to glob cannot."""

    def test_nested_month_dir_reached_by_override_glob(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        from coordinator_core.frontmatter import lint_tree

        nested = tmp_path / 'archive' / 'handoffs' / '2026-07'
        nested.mkdir(parents=True)
        (nested / 'foo.md').write_text('---\ntitle: x\n---\n', encoding='utf-8')

        lint_tree.run(str(tmp_path), as_json=True, strict_refs=False)
        out = json.loads(capsys.readouterr().out)
        assert 'archive/handoffs/2026-07/foo.md' in {v['file'] for v in out['violations']}

    def test_vendored_glob_now_matches_override(self, tmp_path: Path) -> None:
        """Schema 2.1.0 widened the vendored (DoE-owned SSOT) applies_to
        glob for handoff-archived from single-star to
        'archive/handoffs/**/*.md', closing the nested-month-dir gap
        _GLOB_OVERRIDES['handoff-archived'] was originally added to
        compensate for. DoE declined to retire the override (it is also a
        query-records.js parity port, mirrored in
        coordinator_core/ops/records_query.py's _TYPE_TO_GLOB), so it is
        retained deliberately as belt-and-braces rather than an active
        compensation. This test pins that the SSOT and the override now
        AGREE — it fails loud if DoE ever re-narrows applies_to back to
        single-star, which would silently restore the nested-month-dir gap
        the override alone would then be silently compensating for again."""
        vendored = json.loads(_HANDOFF_ARCHIVED_SCHEMA.read_text(encoding='utf-8'))
        assert vendored['applies_to'] == _GLOB_OVERRIDES['handoff-archived']

    def test_override_scoped_to_handoff_archived_only(self) -> None:
        """Finding 1: the override dict must be consulted by literal key,
        never by iterating every loaded schema name — a future schema
        literally named 'cross-repo-memo' must not silently inherit the
        memo-inbox glob here. This asserts the dict itself still carries
        exactly the two documented keys (the scoping discipline lives in
        lint_tree's `if name == 'handoff-archived'` guard, which has
        no independent unit surface — this pins the data half of that
        contract so a future key addition is a deliberate, reviewed edit)."""
        assert set(_GLOB_OVERRIDES.keys()) == {'handoff-archived', 'cross-repo-memo'}


# ---------------------------------------------------------------------------
# Schema version fail-loud
# ---------------------------------------------------------------------------

class TestSchemaVersionGate:
    def test_no_schema_version_in_record_is_ok(self) -> None:
        """Records without schema_version field are not gated (opt-in)."""
        fm = _valid_handoff()
        assert 'schema_version' not in fm
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_compatible_schema_version_ok(self) -> None:
        """Record schema_version major == schema major → ok."""
        fm = _valid_handoff(schema_version='1.0.0')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_compatible_minor_bump_ok(self) -> None:
        """Record schema_version minor > schema minor is OK (minor is back-compat)."""
        fm = _valid_handoff(schema_version='1.9.0')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_newer_major_raises_schema_version_error(self) -> None:
        """Record schema_version major must be one PAST the live schema major, so the
        gate actually fires — derived from the live schema's `x-schema-version` here
        rather than a hardcoded literal.

        History: a literal pin went stale TWICE in one calendar day. First the
        placeholder-id-minting-guard narrow (`handoff.schema.json` 4.0.0 -> 5.0.0,
        narrowing the hnd- id patterns to exclude the scaffolder's placeholder slug)
        made the then-pin 5.0.0 equal the live major. That was "fixed" by bumping the
        literal to 6.0.0 — which a sibling repo's own 5.0.0 -> 6.0.0 bump then
        re-equalized the same day, on re-vendor. Each time the pin goes equal, this
        test stops exercising SchemaVersionError while still passing green — a
        silently-disarmed assertion, exactly the defect class this whole session has
        been chasing, sitting inside the test suite itself.

        Do NOT reintroduce a hardcoded literal here. Read `x-schema-version` off the
        live schema and use major + 1, so a future bump cannot disarm this assertion
        again."""
        live_major = int(
            json.loads(_HANDOFF_SCHEMA.read_text(encoding='utf-8'))['x-schema-version'].split('.')[0]
        )
        fm = _valid_handoff(schema_version=f'{live_major + 1}.0.0')
        with pytest.raises(SchemaVersionError, match='major'):
            validate_frontmatter(fm, _HANDOFF_SCHEMA)

    def test_schema_without_version_and_record_with_version_raises(self, tmp_path: Path) -> None:
        """If schema lacks x-schema-version but record declares schema_version → fail loud."""
        schema_no_version = {
            '$schema': 'https://json-schema.org/draft/2020-12/schema',
            'x-schema-name': 'no-version-schema',
            'type': 'object',
            'required': ['title'],
            'properties': {'title': {'type': 'string'}},
        }
        schema_path = tmp_path / 'no-version.schema.json'
        schema_path.write_text(json.dumps(schema_no_version))
        fm = {'title': 'test', 'schema_version': '1.0.0'}
        with pytest.raises(SchemaVersionError, match='x-schema-version'):
            validate_frontmatter(fm, schema_path)


# ---------------------------------------------------------------------------
# Drift check
# ---------------------------------------------------------------------------

class TestDriftCheck:
    def test_handoff_schema_matches_doe_head_after_dr084_revendor(self) -> None:
        """Vendored handoff.schema.json is byte-parity with DoE HEAD again, and both
        sides carry last_gate_recheck + the if/then construct as upstream-owned DoE
        constructs.

        The `pending_fix` mark this test carried from 2026-08-06 to 2026-08-13 is
        GONE, and the two halves it was gated on both cleared upstream in a single
        DoE commit (`3e6da5ce4e40`), re-vendored here at `8.0.0`:

        1. `properties.additional_predecessors.description` — agent-klabauter's local
           "ENGINE-DERIVED, not PM-directed" correction (roadmap stub sedge-02) is
           adopted VERBATIM upstream, so it is now an upstream-owned construct and a
           direct-copy re-vendor carries it rather than reverting it. The reason it
           had to move upstream and could not stay a local correction: a
           description-level fork is invisible to the obvious re-vendor move, which
           is exactly how the clobber at `1825e7771` came to exist.

        2. `x-schema-version` `7.1.0 -> 8.0.0`, `x-bump-class` `major` — DoE's
           `711ea128f` had removed `hand-authored` from
           `x-producer-typed-command.mapping` (a validation-SHAPE change) under an
           UNMOVED `7.1.0` that agent-klabauter had already vendored, deadlocking both trees:
           `test_vendored_schema_shape_bump_parity` here refuses a shape move at an
           unmoved version, and DoE's `test_vendored_schema_matches_doe_source`
           asserts version equality hard, so neither side could clear it alone. The
           version move was theirs and they made it. Byte-parity, not reachability,
           is what both gates read — deliberately: whether a consumer COULD have held
           the removed member is not a judgment a shape gate makes on a version
           string's behalf.

        Negative-spec for a future re-vendor: do NOT re-add `pending_fix` here to
        park a fresh divergence. This gate is live again; a new red means the
        vendored copy actually drifted from DoE HEAD and wants a re-vendor or a memo,
        not a mark.

        Formerly `test_handoff_schema_diverges_from_doe_head_intentionally`: C1's
        schema-hardening sub-step (docs/plans/2026-07-13-agent-klabauter-auto-reconcile-open-handoffs.md
        § C1) had added last_gate_recheck (property declaration) and a JSON-Schema-level
        if/then belt-and-suspenders mirror of the ready_to_fire->gate_dependency-forbidden
        Python cross-field rule as agent-klabauter-local hardening on top of the vendored file,
        intentionally diverging from DoE HEAD.

        The DR-084 P0 dual-vocabulary re-vendor (03b8a127, status enum += open/claimed,
        deployment_state enum += continued/closed, new nullable claimed_at/claimed_by/
        continued_into/closed_reason fields) replaced the vendored file wholesale from
        DoE HEAD 6082a287, which did not carry the C1 local hardening forward — a
        straight re-vendor, not a merge, so both constructs were dropped. Agent-klabauter
        memo'd DoE asking for them to be re-added upstream; DoE landed the re-add at
        bfbaac70 ("schema: re-add last_gate_recheck property + ready_to_fire if/then
        dropped by DR-084 P0 widen (agent-klabauter memo)"). This re-vendor pulls in bfbaac70,
        so both constructs are back — now as upstream-owned DoE constructs, not
        agent-klabauter-local drift.

        This asserts the current invariant: check_schema_drift must NOT raise for
        handoff.schema.json (matching the sibling handoff-archived assertion below),
        and both sides declare last_gate_recheck and an allOf-nested if/then carrying
        the ready_to_fire construct (DR-084 P4 narrow, d652253c, restructured the
        former top-level if/then into one clause of a 4-entry allOf array) — catching
        a future re-vendor that silently drops either.
        """
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _check_vendored_against_doe('handoff', _HANDOFF_SCHEMA)  # should not raise

        vendored = json.loads(_HANDOFF_SCHEMA.read_text(encoding='utf-8'))
        doe_result = subprocess.run(
            ['git', '-C', str(_DOE_REPO), 'show', 'HEAD:coordinator/schemas/handoff.schema.json'],
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=30,
            **no_console_creationflags(),
        )
        assert doe_result.returncode == 0, (
            f'Cannot read DoE HEAD handoff.schema.json: {doe_result.stderr.strip()}'
        )
        doe_schema = json.loads(doe_result.stdout)

        # The former C1 local hardening is now upstream-owned, present on BOTH sides.
        assert 'last_gate_recheck' in vendored['properties'], (
            'vendored handoff.schema.json no longer declares last_gate_recheck — '
            'this test\'s premise (DoE re-added it at bfbaac70) may be stale, revisit'
        )
        assert 'last_gate_recheck' in doe_schema.get('properties', {}), (
            'DoE HEAD no longer declares last_gate_recheck — re-verify against current '
            'DoE HEAD, this test\'s premise may be stale'
        )

        def _has_if_then_construct(schema: dict) -> bool:
            if 'if' in schema and 'then' in schema:
                return True
            return any(
                isinstance(clause, dict) and 'if' in clause and 'then' in clause
                for clause in schema.get('allOf', []) or []
            )

        assert _has_if_then_construct(vendored), (
            'vendored handoff.schema.json no longer declares an if/then construct '
            '(top-level or allOf-nested) — this test\'s premise (DoE re-added it at '
            'bfbaac70, restructured under allOf at d652253c) may be stale, revisit'
        )
        assert _has_if_then_construct(doe_schema), (
            'DoE HEAD no longer declares an if/then construct (top-level or allOf-nested) — '
            're-verify against current DoE HEAD, this test\'s premise may be stale'
        )

    def test_handoff_archived_schema_matches_doe_head(self) -> None:
        """Vendored handoff-archived.schema.json must match DoE HEAD."""
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        check_schema_drift(_HANDOFF_ARCHIVED_SCHEMA, _DOE_REPO)  # should not raise

    def test_drift_detected_on_modified_schema(self, tmp_path: Path) -> None:
        """SchemaDriftError raised when vendored schema content differs from DoE HEAD."""
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        # Create a modified copy of the schema
        original = _HANDOFF_SCHEMA.read_text()
        modified = original + '\n// extra line that makes it diverge\n'
        modified_path = tmp_path / 'handoff.schema.json'
        modified_path.write_text(modified)
        with pytest.raises(SchemaDriftError, match='diverges'):
            check_schema_drift(modified_path, _DOE_REPO)

    def test_drift_check_invalid_doe_repo_raises(self, tmp_path: Path) -> None:
        """SchemaDriftError raised when doe_repo_path is not a valid git repo."""
        not_a_repo = tmp_path / 'not_a_repo'
        not_a_repo.mkdir()
        with pytest.raises(SchemaDriftError):
            check_schema_drift(_HANDOFF_SCHEMA, not_a_repo)

    def test_plan_tasks_schema_matches_doe_head(self) -> None:
        """Vendored plan-tasks.schema.json is byte-parity with DoE HEAD — no
        divergence, ratified or otherwise.

        SUPERSEDES `test_plan_tasks_schema_matches_doe_head_net_of_ratified_split`,
        which stripped `grouping_approvals` (+ its `$defs` block) before comparing
        because agent-klabauter declared that contract here while DoE declared it on
        plan.schema.json. That divergence is GONE as of the 2026-08-06 re-vendor:
        agent-klabauter now vendors plan.schema.json too (see the sibling test below), and
        plan-tasks.schema.json is a clean copy of DoE HEAD.

        The strip-then-compare shape encoded DoE's **2026-07-29** ruling ("I am not
        asking you to move yours ... assert parity on the `grouping_approvals` shape
        sub-object, not on the declaring filename" —
        cross-repo/archive/2026-07-29-coordinator-content-repo-em-grouping-discriminator-correction.md).
        DoE **superseded** that on 2026-07-31
        (cross-repo/archive/2026-07-31-coordinator-content-repo-em-grouping-approval-vendor-home.md:
        "Add plan.schema.json to your vendored set ... Drop the block from your
        vendored plan-tasks.schema.json and re-vendor that file clean from our
        HEAD"), and re-asked on 2026-08-06 when their parity gate went
        `direction='both'`. The old test's own docstring carried a "this test's
        premise may be stale, revisit" escape hatch on exactly this assertion; this
        is that revisit.

        Note the block was never load-bearing here even while declared:
        plan-tasks.schema.json is a PER-ROW schema (`x-schema-name: plan-tasks`)
        with no `additionalProperties: false`, so a plan-DOCUMENT-level property
        declared in it was never exercised against a plan document. No runtime
        reader resolved it out of this file either — `is_governed_plan` takes a
        frontmatter dict, never a schema file.
        """
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _check_vendored_against_doe('plan-tasks', _PLAN_TASKS_SCHEMA)

        vendored = json.loads(_PLAN_TASKS_SCHEMA.read_text(encoding='utf-8'))
        assert 'grouping_approvals' not in vendored.get('properties', {}), (
            'grouping_approvals is back on plan-tasks.schema.json -- the 2026-07-31 '
            'relocation to plan.schema.json has been undone, most likely by a '
            'hand-edit of a vendored artifact (the exact failure mode DoE raised). '
            'Re-vendor via bin/agent-klabauter-revendor-schema.py plan-tasks.'
        )
        assert 'grouping_approval_block' not in vendored.get('$defs', {}), (
            '$defs.grouping_approval_block is back on plan-tasks.schema.json -- see '
            'the grouping_approvals assertion above; the contract lives on '
            'plan.schema.json.'
        )
        assert 'depends_on' in vendored.get('properties', {}), (
            'plan-tasks.schema.json no longer declares depends_on -- the 1.5.0 '
            'task-spine-dependency-declaration field was dropped by a re-vendor '
            'against an older DoE ref. docs/wiki/writing-plans.md instructs authors '
            'to write it, so dropping it re-opens the schema/wiki contradiction '
            'DoE 1.5.0 closed.'
        )

    def test_plan_schema_matches_doe_head_and_homes_grouping_approvals(self) -> None:
        """Vendored plan.schema.json is byte-parity with DoE HEAD, and is the home
        of the grouping-approval contract.

        REPLACES `test_plan_tasks_schema_grouping_approvals_shape_parity`, which
        compared agent-klabauter's plan-tasks-declared block against DoE's
        plan.schema.json-declared one with prose stripped. That cross-file,
        shape-only comparison existed precisely BECAUSE the two sides declared the
        contract in different files; now that agent-klabauter vendors plan.schema.json
        byte-for-byte, whole-file drift subsumes shape parity entirely and the
        stripped comparison would be a strictly weaker duplicate of this check.

        What still needs asserting is that the contract has a home at all: the
        2026-07-31 memo warned that "dropping the block without taking the
        relocation leaves you with no home for it at all". These two assertions are
        that guard.
        """
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _check_vendored_against_doe('plan', _PLAN_SCHEMA)

        vendored = json.loads(_PLAN_SCHEMA.read_text(encoding='utf-8'))
        assert 'grouping_approvals' in vendored.get('properties', {}), (
            'plan.schema.json no longer declares grouping_approvals -- the '
            'grouping-approval contract now has NO vendored home (it was relocated '
            'off plan-tasks.schema.json on 2026-07-31 precisely so this file could '
            'hold it). check_plan_tasks_grouping_approval enforces a contract '
            'nothing declares.'
        )
        assert 'grouping_approval_block' in vendored.get('$defs', {}), (
            'plan.schema.json no longer declares $defs.grouping_approval_block -- '
            'see the grouping_approvals assertion above.'
        )

    def test_plan_tasks_drift_detected_on_modified_schema(self, tmp_path: Path) -> None:
        """SchemaDriftError raised when vendored plan-tasks schema content differs from DoE HEAD."""
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        original = _PLAN_TASKS_SCHEMA.read_text()
        modified = original + '\n// extra line that makes it diverge\n'
        modified_path = tmp_path / 'plan-tasks.schema.json'
        modified_path.write_text(modified)
        with pytest.raises(SchemaDriftError, match='diverges'):
            check_schema_drift(modified_path, _DOE_REPO)


# ---------------------------------------------------------------------------
# Pinned-SHA tamper-check: the 8 queue schemas, pinned per-schema
# ---------------------------------------------------------------------------

# Pins are per-schema, not a single shared scalar, because DoE advances
# individual queue schemas independently — a shared pin forces an
# all-or-nothing re-vendor of all 8 schemas even when only one has moved.
#
# _C1_LANDING_SHA is the original C1 landing SHA, verified an ancestor of DoE
# origin/main at vendor-time. It still pins the seven schemas that have not
# diverged since C1.
#
# improvement-queue's pin, b1e1643afe8ca0ec1ac379f8a8dbaa170323ada3, is NOT an
# ancestor of DoE origin/main. It currently lives only on DoE's
# work/machine-a/2026-07-21 (pushed to origin/work/machine-a/2026-07-21) — it is
# fetch-reachable but not yet merged. This matches the same-day precedent set
# by the handoff.schema.json re-vendor at 6082a287, which was also cut from
# that unmerged branch. Residual risk is explicit: if DoE rebases or drops
# that branch, this pin becomes unresolvable and the tamper-check fails loud
# — that is the correct, intended failure mode, not a silent pass.
#
# All values below are hardcoded literals, not discovered from a
# memo/commitment parser.
_C1_LANDING_SHA = "758de78b11d70b4914cb5592f96648172037332c"

# review-findings' pin, 3203e9c1b9e7b8549ab419b731151fe30ec2e3ab, re-vendors
# the v2.0.0 frontmatter-required shape (drops match_mode:no-frontmatter,
# required:["status"], mirrors run-report.schema.json) since coordinator-
# doc-new's self-scaffold fallback (agent-klabauter commit b0a336c4, then
# frontmatter-unification follow-up) now emits the same frontmatter shape
# as provision_report.py's provisioned path. Same not-yet-merged-branch
# precedent as improvement-queue's pin above: this SHA currently lives only
# on DoE's work/machine-a/2026-07-21 (fetch-reachable, not yet merged to
# origin/main).
#
# cross-repo-commitment's pin, 472774939940d4372886359778bc0a174c102c26, re-vendors
# v1.1.0 — an optional top-level `declaration` object carrying the DR-097
# sibling-notification-duty fields. Same not-yet-merged-branch precedent as the
# two pins above: this SHA currently lives only on DoE's
# work/machine-b/2026-07-21to26 (fetch-reachable, not yet merged to origin/main).
# Note the class: an optional top-level *object*, so it is NOT the
# top-level-array-additive class agent-klabauter's structural-tolerance ratification
# covers — this pin moved by re-vendor, not by a tolerance carve-out.
_QUEUE_SCHEMA_PINS = {
    # Pin moved 2026-08-14 to 13f3307000d4685243d60220145fc494383a0839 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   C7 (4b8e485c6) rewrote cross-repo citations to repo-qualified ids
    #   across 458 files and swept 16 vendored schemas as collateral, breaking
    #   the byte-identity the vendored contract rests on. Restoring mirror
    #   parity: the id-form convention is DoE-ratified (they committed it at
    #   fa72d1642) but belongs applied upstream in their tree, not patched
    #   into agent-klabauter's mirrors. Also takes DoE's additive predecessor_handoff
    #   nullable widening in plan.schema.json.
    # Pin moved 2026-08-14 to 0f97800e53a0d0b8b5352b384c13974edd24de76 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   C7 (4b8e485c6) swept these vendored mirrors as collateral in a
    #   458-file citation rewrite, breaking byte-identity. Restoring mirror
    #   parity; the id-form is DoE-ratified (fa72d1642) and belongs applied
    #   upstream in their tree. Also closes the pin/bytes split that 8e86e361c
    #   opened by committing the pin moves without these bytes.
    # Pin moved 2026-08-17 to 2d81501bfaed77ed433a2a160e69f4e51684d992 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   DoE landed the stable-id spec-backlink sweep (coordinator-content-repo@3f9df69d9 +
    #   34e6ddef3); re-vendoring the nine held-back schemas plus the rest of
    #   the sweep. Discharges the hold recorded in cross-repo memo
    #   2026-08-17-agent-klabauter-em-adopt-stable-id-spec-backlinks-or-tell-
    #   us-to-stop.md
    # Pin moved 2026-08-27 to 86f2c47f88880b08d383da467e1a193a1da55f42 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   DoE 3b4860e36 adds four optional deferral-grant fields (pm_approved,
    #   deferred_by, deferred_until, why_blocked) so a parked backlog record
    #   carries its own expiry; purely field-additive, no required/enum
    #   change, corpus validation identical before and after (41 pre-existing
    #   failures, 0 introduced)
    # Pin moved 2026-08-27 to d4dff494b6d639a9c6fa6fd9d9a876c91c102d11 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   DoE d4dff494b corrects pm_approved's description: the park is /debt-
    #   triage Step 6b class 4, not Step 5, and no ceremony parks bug rows
    #   today (/bug-blitz has no park step), so a deferred bug row is hand-
    #   authored and the grant is the author's to state. Prose-only --
    #   shape_hash and x-schema-version unmoved, zero validation delta. Taken
    #   because our copy otherwise carries a delegation statement both planes
    #   have now measured to be false.
    # Pin moved 2026-08-29 to 8b5ab1769b2c82b090782e182b54a3bec6ef002b (DoE
    # 8b5ab1769) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   C2: consume DoE's status:deferred grant conditional (plan
    #   2026-08-27-a-queue-deferral-is-a-grant-the-pm-issues)
    # Pin moved 2026-08-30 to 4bf3ddd88d262ce473be21108462aba32a692ada (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   re-vendor prose-only delta: DoE corrected x-bump-class nested-field-
    #   additive -> major with the reviewed rationale (improvement-queue also
    #   gains the case_against deferred-branch sentence). No shape change;
    #   agent-klabauter's copy carried no unique prose (DoE note strictly supersedes
    #   ours, verified).
    # Pin moved 2026-10-02 to ad6d2f178ac499f573cd11f00bc33c10bfc9cb7a (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   re-vendor all drifted schemas to DoE HEAD ad6d2f178 (closes DoE
    #   improvement-queue 2026-09-06-vendored-schemas-drift-from-doe-head-
    #   blocking-releases)
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   after merging keen-mayer: realign pinned schemas to DoE HEAD
    # Pin moved 2026-10-06 to 3cdbd7b52750e004d949cbeb56c3ea0b4fd1e322 (DoE
    # origin/main) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   add 'resolved' to status enum (DoE PR #146, 3cdbd7b52)
    # Pin moved 2026-10-06 to 30608be2ab718471cb6ccb4ba4b856c246078684 (DoE
    # 30608be2ab718471cb6ccb4ba4b856c246078684) by bin/agent-klabauter-revendor-
    # schema.py bug-backlog.
    #   DoE main: bug-backlog 1.2.0 -> 1.3.0 records the status enum gaining
    #   resolved (shape already vendored at 3cdbd7b52)
    # Pin moved 2026-10-23 to 2bd852644dd2aa268052046fcbdd56cb8e40beb2 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py bug-backlog.
    #   DoE HEAD 2bd852644d: workstream/workstream-event bumps
    'bug-backlog': "2bd852644dd2aa268052046fcbdd56cb8e40beb2",
    # Pin moved 2026-08-17 to cd70f651f95503ac2d8979b6900ba905c910a75a (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py cross-repo-commitment.
    #   scheduled re-vendor pass: sync non-major drifted schemas from DoE HEAD
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py cross-repo-commitment.
    #   after merging keen-mayer: realign pinned schemas to DoE HEAD
    'cross-repo-commitment': "fd4a6410358cb567b8af5693a92246a8ef4aecd0",
    # Pin moved 2026-08-14 to 13f3307000d4685243d60220145fc494383a0839 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   C7 (4b8e485c6) rewrote cross-repo citations to repo-qualified ids
    #   across 458 files and swept 16 vendored schemas as collateral, breaking
    #   the byte-identity the vendored contract rests on. Restoring mirror
    #   parity: the id-form convention is DoE-ratified (they committed it at
    #   fa72d1642) but belongs applied upstream in their tree, not patched
    #   into agent-klabauter's mirrors. Also takes DoE's additive predecessor_handoff
    #   nullable widening in plan.schema.json.
    # Pin moved 2026-08-14 to 0f97800e53a0d0b8b5352b384c13974edd24de76 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   C7 (4b8e485c6) swept these vendored mirrors as collateral in a
    #   458-file citation rewrite, breaking byte-identity. Restoring mirror
    #   parity; the id-form is DoE-ratified (fa72d1642) and belongs applied
    #   upstream in their tree. Also closes the pin/bytes split that 8e86e361c
    #   opened by committing the pin moves without these bytes.
    # Pin moved 2026-08-17 to 2d81501bfaed77ed433a2a160e69f4e51684d992 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   DoE landed the stable-id spec-backlink sweep (coordinator-content-repo@3f9df69d9 +
    #   34e6ddef3); re-vendoring the nine held-back schemas plus the rest of
    #   the sweep. Discharges the hold recorded in cross-repo memo
    #   2026-08-17-agent-klabauter-em-adopt-stable-id-spec-backlinks-or-tell-
    #   us-to-stop.md
    # Pin moved 2026-08-27 to 86f2c47f88880b08d383da467e1a193a1da55f42 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   DoE 3b4860e36 adds four optional deferral-grant fields (pm_approved,
    #   deferred_by, deferred_until, why_blocked) so a parked backlog record
    #   carries its own expiry; purely field-additive, no required/enum
    #   change, corpus validation identical before and after (41 pre-existing
    #   failures, 0 introduced)
    # Pin moved 2026-08-27 to d4dff494b6d639a9c6fa6fd9d9a876c91c102d11 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   DoE d4dff494b corrects pm_approved's description: the park is /debt-
    #   triage Step 6b class 4, not Step 5, and no ceremony parks bug rows
    #   today (/bug-blitz has no park step), so a deferred bug row is hand-
    #   authored and the grant is the author's to state. Prose-only --
    #   shape_hash and x-schema-version unmoved, zero validation delta. Taken
    #   because our copy otherwise carries a delegation statement both planes
    #   have now measured to be false.
    # Pin moved 2026-08-29 to 8b5ab1769b2c82b090782e182b54a3bec6ef002b (DoE
    # 8b5ab1769) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   C2: consume DoE's status:deferred grant conditional (plan
    #   2026-08-27-a-queue-deferral-is-a-grant-the-pm-issues)
    # Pin moved 2026-08-30 to 37de8d415a7fb11c9189a330320c8f74a3260a44 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   re-vendor prose-only delta: DoE corrected x-bump-class nested-field-
    #   additive -> major with the reviewed rationale (improvement-queue also
    #   gains the case_against deferred-branch sentence). No shape change;
    #   agent-klabauter's copy carried no unique prose (DoE note strictly supersedes
    #   ours, verified).
    # Pin moved 2026-10-02 to ad6d2f178ac499f573cd11f00bc33c10bfc9cb7a (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   re-vendor all drifted schemas to DoE HEAD ad6d2f178 (closes DoE
    #   improvement-queue 2026-09-06-vendored-schemas-drift-from-doe-head-
    #   blocking-releases)
    # Pin moved 2026-10-02 to 631cf1e34f48c81384e7aa035ebc8b2d8435fa5d (DoE
    # 631cf1e34f48c81384e7aa035ebc8b2d8435fa5d) by bin/agent-klabauter-revendor-
    # schema.py debt-backlog.
    #   DoE 1.3.0: optional apm_recommendation for autonomous debt-triage;
    #   requested and reviewed bilaterally 2026-10-02
    # Pin moved 2026-10-02 to 7524b888db715e7ea5ce40df3d12c48be51ab74f (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   DoE 7524b888db: plan-tasks 3.6.0 status alternative, plan 2.28.0 plan-
    #   level depends_on_plan
    # Pin moved 2026-10-02 to 03e24d12e57e871b5040394774c4a684a7920dc6 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py debt-backlog.
    #   merge origin/main: restore debt-backlog 1.3.0 (acked bilaterally
    #   2026-10-02) and handoff at DoE HEAD
    'debt-backlog': "03e24d12e57e871b5040394774c4a684a7920dc6",
    # Pin moved 2026-07-29 to 9f6ee8540e7b09da9ce6b81509402a4f118aefd8 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   DoE 1239761c1 added the 'verification' member; b142e8dc re-vendored
    #   plan-tasks and admitted it to the harvest routing set but left the
    #   improvement-queue write target rejecting it
    # Pin moved 2026-07-29 to a7723f2c26d855000db36e0c77cbf75ce7b8b01b (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   config-edit was authorable in DoE's enum but absent from agent-klabauter's
    #   vendored copy, so plan.tasks.mutate refused every row on any plan
    #   using it, blocking delivery recording for a fully-executed plan. PM-
    #   authorized 2026-07-29. plan-tasks re-vendored in the same pass to
    #   replace a hand-edit with byte-identical content.
    # Pin moved 2026-08-06 to 8a1f74c52a1c90faa744269bbde300bf1edd36e4 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   DoE 1.0.0 -> 1.1.0 change_kind enum widen (verification, config-edit);
    #   agent-klabauter's copy already carried both members, so this takes the version
    #   string and bump metadata only. Verified version-string-only by diff
    #   before running. DoE held merge-to-main on this confirmation (handoff
    #   2026-08-03-vendored-schema-re-vendor-round item 3).
    # Pin moved 2026-08-06 to 942745f317a5194e2b349166046c5dec1392f37e (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   DoE 3cfaef61e: case_against on the task row (required on
    #   backlogged/wont_do) and optional on the improvement-queue entry —
    #   plan-tasks 1.5.0->1.6.0, improvement-queue 1.1.0->1.2.0, both nested-
    #   field-additive. Asked by coordinator-content-repo-em, cross-
    #   repo/inbox/2026-08-06-coordinator-content-repo-em-deferrals-both-sides-landed-
    #   revendor-and-a-resolve-ergonomics-bug.md
    # Pin moved 2026-08-06 to 9b5a08fd2e0cebe22a8133a630304b1c253deabe (DoE
    # 9b5a08fd2) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   Equal-version (1.2.0) content drift on case_against.description:
    #   agent-klabauter carried the pre-697b7d451 'not yet populated by the harvest
    #   CLI' prose, DoE 9b5a08fd2 carries the post-carry-through reading
    #   (omit-vs-empty-string rationale). Semantics unchanged — optional
    #   either way. Re-vendor per coordinator-content-repo-em memo 2026-08-06-coordinator-content-repo-em-
    #   improvement-queue-revendor-equal-version-drift; neither side's gate
    #   catches equal-version content drift, which is the residual worth
    #   noting.
    # Pin moved 2026-08-14 to 13f3307000d4685243d60220145fc494383a0839 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   C7 (4b8e485c6) rewrote cross-repo citations to repo-qualified ids
    #   across 458 files and swept 16 vendored schemas as collateral, breaking
    #   the byte-identity the vendored contract rests on. Restoring mirror
    #   parity: the id-form convention is DoE-ratified (they committed it at
    #   fa72d1642) but belongs applied upstream in their tree, not patched
    #   into agent-klabauter's mirrors. Also takes DoE's additive predecessor_handoff
    #   nullable widening in plan.schema.json.
    # Pin moved 2026-08-14 to 0f97800e53a0d0b8b5352b384c13974edd24de76 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   C7 (4b8e485c6) swept these vendored mirrors as collateral in a
    #   458-file citation rewrite, breaking byte-identity. Restoring mirror
    #   parity; the id-form is DoE-ratified (fa72d1642) and belongs applied
    #   upstream in their tree. Also closes the pin/bytes split that 8e86e361c
    #   opened by committing the pin moves without these bytes.
    # Pin moved 2026-08-17 to 2d81501bfaed77ed433a2a160e69f4e51684d992 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   DoE landed the stable-id spec-backlink sweep (coordinator-content-repo@3f9df69d9 +
    #   34e6ddef3); re-vendoring the nine held-back schemas plus the rest of
    #   the sweep. Discharges the hold recorded in cross-repo memo
    #   2026-08-17-agent-klabauter-em-adopt-stable-id-spec-backlinks-or-tell-
    #   us-to-stop.md
    # Pin moved 2026-08-27 to 86f2c47f88880b08d383da467e1a193a1da55f42 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   DoE 3b4860e36 adds four optional deferral-grant fields (pm_approved,
    #   deferred_by, deferred_until, why_blocked) so a parked backlog record
    #   carries its own expiry; purely field-additive, no required/enum
    #   change, corpus validation identical before and after (41 pre-existing
    #   failures, 0 introduced)
    # Pin moved 2026-08-27 to d4dff494b6d639a9c6fa6fd9d9a876c91c102d11 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   DoE d4dff494b corrects pm_approved's description: the park is /debt-
    #   triage Step 6b class 4, not Step 5, and no ceremony parks bug rows
    #   today (/bug-blitz has no park step), so a deferred bug row is hand-
    #   authored and the grant is the author's to state. Prose-only --
    #   shape_hash and x-schema-version unmoved, zero validation delta. Taken
    #   because our copy otherwise carries a delegation statement both planes
    #   have now measured to be false.
    # Pin moved 2026-08-29 to 8b5ab1769b2c82b090782e182b54a3bec6ef002b (DoE
    # 8b5ab1769) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   C2: consume DoE's status:deferred grant conditional (plan
    #   2026-08-27-a-queue-deferral-is-a-grant-the-pm-issues)
    # Pin moved 2026-08-30 to 37de8d415a7fb11c9189a330320c8f74a3260a44 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   re-vendor prose-only delta: DoE corrected x-bump-class nested-field-
    #   additive -> major with the reviewed rationale (improvement-queue also
    #   gains the case_against deferred-branch sentence). No shape change;
    #   agent-klabauter's copy carried no unique prose (DoE note strictly supersedes
    #   ours, verified).
    # Pin moved 2026-10-02 to ad6d2f178ac499f573cd11f00bc33c10bfc9cb7a (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   re-vendor all drifted schemas to DoE HEAD ad6d2f178 (closes DoE
    #   improvement-queue 2026-09-06-vendored-schemas-drift-from-doe-head-
    #   blocking-releases)
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py improvement-queue.
    #   after merging keen-mayer: realign pinned schemas to DoE HEAD
    'improvement-queue': "fd4a6410358cb567b8af5693a92246a8ef4aecd0",
    # Pin moved 2026-08-17 to cd70f651f95503ac2d8979b6900ba905c910a75a (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py lesson-entry.
    #   scheduled re-vendor pass: sync non-major drifted schemas from DoE HEAD
    # Pin moved 2026-08-17 to 2d81501bfaed77ed433a2a160e69f4e51684d992 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py lesson-entry.
    #   DoE landed the stable-id spec-backlink sweep (coordinator-content-repo@3f9df69d9 +
    #   34e6ddef3); re-vendoring the nine held-back schemas plus the rest of
    #   the sweep. Discharges the hold recorded in cross-repo memo
    #   2026-08-17-agent-klabauter-em-adopt-stable-id-spec-backlinks-or-tell-
    #   us-to-stop.md
    # Pin moved 2026-10-01 to 78e0fb1a511bdf2b453412656cded0fafbda2128 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py lesson-entry.
    #   DoE 10.9.0: cloud-channel and cloud-spawn producers (coordinator-content-repo-81
    #   release suite)
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py lesson-entry.
    #   after merging keen-mayer: realign pinned schemas to DoE HEAD
    'lesson-entry': "fd4a6410358cb567b8af5693a92246a8ef4aecd0",
    # Pin moved 2026-10-01 to 78e0fb1a511bdf2b453412656cded0fafbda2128 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py lessons-outbox.
    #   DoE 10.9.0: cloud-channel and cloud-spawn producers (coordinator-content-repo-81
    #   release suite)
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py lessons-outbox.
    #   after merging keen-mayer: realign pinned schemas to DoE HEAD
    'lessons-outbox': "fd4a6410358cb567b8af5693a92246a8ef4aecd0",
    # Pin moved 2026-08-13 to a88486a268af18ebc2b751339ec6f56d1ce1cb88 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   re-vendor: DoE bumped x-schema-version and changed shape
    #   (2.0.0->2.1.0, 1.0.0->1.1.0), adding optional reviewed_range array;
    #   confirmed divergence_kind=shape via schema_drift_watch
    # Pin moved 2026-08-14 to fdaf4274ccff291b7223686975a52c8462b06e37 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   DoE 993891f5c widened reviewed_range items to admit ~<N> alongside ^
    #   on the left endpoint, actioning agent-klabauter's 2026-08-14 reviewed-range-
    #   pattern-and-direction-blind-parity-gate memo; and DR-161 adopted
    #   reconcile_disposition / reconcile_disposition_reason upstream into the
    #   handoff pair rather than declaring a fork. Corpus swept against the
    #   widened pattern from the emitted 7.0.0 bundle (0ca980633) BEFORE
    #   vendoring: 22 reviewed_range values, rejections 10 -> 4, and the
    #   residual 4 are genuine symbolic-ref defects (..working-tree, ^..HEAD)
    #   the pattern is built to catch, recorded not rewritten in
    #   state/audits/2026-08-14-reviewed-range-pattern-corpus-sweep.md. Major
    #   acked on that evidence, not on version arithmetic.
    # Pin moved 2026-08-14 to f08e2984e0434eb3a0b79e895541b82a89dd138c (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   DoE 359e41da5 shipped reviewed_targets, the class-2 answer to agent-klabauter's
    #   2026-08-14 reviewed-range-cannot-express-review-of-uncommitted-work
    #   ask: an optional top-level array with a closed prefix set
    #   (uncommitted:/untracked:/working-tree:/diff-artifact:), NOT a union
    #   inside reviewed_range. run-report 2.1.0->2.2.0, review-findings
    #   3.1.0->3.2.0, top-level-array-additive. Vendored AHEAD of any local
    #   reviewer emitting the field, per DoE's bilateral-sequencing ask: the
    #   additive carve-out is non-holding absent a DECLARED consumer
    #   structural tolerance, and none was on record for agent-klabauter.
    #   reviewed_range is byte-unchanged in this bump and independently re-
    #   verified so: the six honest attestations, the ..HEAD hybrid and the --
    #   placeholder all still reject against it.
    # Pin moved 2026-08-17 to cd70f651f95503ac2d8979b6900ba905c910a75a (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   scheduled re-vendor pass: sync non-major drifted schemas from DoE HEAD
    # Pin moved 2026-08-30 to 8c36240dad2b6dc4f1c88b7c54103d3c64f0018c (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   re-vendor to DoE 3.3.0: five optional top-level keys for the
    #   Kira/review-integrator terminal-stamp contract (integrated_from,
    #   rebuild_recommended, rebuild_rationale, rebuild_scope,
    #   findings_count). nested-field-additive, no required change.
    # Pin moved 2026-09-06 to 469897344d1927702184d9cb1b7eff26c9e16ea8 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   workweek close W34-W36: reconcile the nine non-major drifts the
    #   corrected drift gate now reports. The gate was previously reading the
    #   published mirror's transformed copies (31 phantom drifts); fixed at
    #   72e3baac33, so these ten are the first honest reading. handoff is held
    #   back -- major advance, separate act.
    # Pin moved 2026-09-27 to 96bcb8fdeda580ca5657571852bafe01034c8eb4 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   retire-review-integrator plan: sync vendored review-findings schema to
    #   DoE HEAD 96bcb8fde
    # Pin moved 2026-10-01 to 9a2573ca4a089e789f712a555fcd486f6cbb7e63 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   DoE wiki reorg moved cited wiki paths into subdirectories; review-
    #   findings 3.5.1 note reworded upstream (x-bump-class dropped locally,
    #   upward ask filed in report)
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   after merging keen-mayer: realign pinned schemas to DoE HEAD
    # Pin moved 2026-10-02 to 7524b888db715e7ea5ce40df3d12c48be51ab74f (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   DoE 7524b888db: plan-tasks 3.6.0 status alternative, plan 2.28.0 plan-
    #   level depends_on_plan
    # Pin moved 2026-10-24 to f5f013a6788421bd9c7e2fcaf76aa333fc81da78 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   DoE moved review-findings past the recorded pin; vendored copy was
    #   unedited, so re-vendor to restore mirror parity (export-portability
    #   f41934 X1)
    # Pin moved 2026-10-27 to ef75e5f766a9ab02d3487f74788d54ed8f1a5abd (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   routine pin move to DoE HEAD ef75e5f; local bytes already equal HEAD
    #   (C1 verdict GO)
    # Pin moved 2026-11-05 to 56ea0390e26cececdfacbdf89865370f66dc4315 (DoE
    # 56ea0390e26cececdfacbdf89865370f66dc4315) by bin/agent-klabauter-revendor-
    # schema.py review-findings.
    #   add handed-to-em row status + handed_to_em stamp count for ruling-only
    #   reviewers (agent-klabauter run ask-20261105T214502-ba98e0)
    # Pin moved 2026-11-15 to 8a85937400c250b9cfc4df7473b765884ccecba9 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-findings.
    #   DoE 4b420cb7a9 touched review-findings; re-pin
    'review-findings': "8a85937400c250b9cfc4df7473b765884ccecba9",
    # Moved off _C1_LANDING_SHA 2026-07-27: DoE landed the optional
    # `reviewed_paths` property at x-schema-version 1.1.0 (their 89c24b12d), in
    # response to this repo's canonical-first ask. Re-vendored from that commit;
    # this pin is a byte-identity pin on DoE's file, distinct from DoE's own
    # canonical-shape content hash in schema-version-pins.json.
    # Pin moved 2026-08-10 to 840491558109540f7416e6f09c78148f336873ec (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-trail.
    #   DoE vendored agent-klabauter's 1.2.0 scope_kind enum at 6baac04a3; the ahead-
    #   pin's own remedy path says remove it and restore an ordinary byte-pin
    #   at the new shared SHA
    # Pin moved 2026-08-13 to 6466d871410baa349c1836286d5a8a1f1b5b5bcb (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-trail.
    #   DoE 1.3.0 adds optional execution_basis; parity gate red per memo
    #   2026-08-13-coordinator-content-repo-em-bump-class-deliberately-absent.md
    # Pin moved 2026-08-17 to eebef71dc77e7ea6e4e462892625b276a015639c (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-trail.
    #   PM-authorised major re-vendor: sha_range closed to hex-range grammar
    #   (1.3.0 -> 2.0.0), per DoE memo 2026-08-15-coordinator-content-repo-em-review-trail-
    #   schema-2-0-0-revendor.md
    # Pin moved 2026-08-18 to 9e9854fc9af259112bdb2da6412b39eeb86b8633 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-trail.
    #   DoE ruled reviewer_attestation verbatim at 2.1.0 (56cc5fba2); C0 leg
    #   of pln-a-chain-review-records-and-cre-0c3d9e
    # Pin moved 2026-09-06 to 469897344d1927702184d9cb1b7eff26c9e16ea8 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-trail.
    #   workweek close W34-W36: reconcile the nine non-major drifts the
    #   corrected drift gate now reports. The gate was previously reading the
    #   published mirror's transformed copies (31 phantom drifts); fixed at
    #   72e3baac33, so these ten are the first honest reading. handoff is held
    #   back -- major advance, separate act.
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py review-trail.
    #   after merging keen-mayer: realign pinned schemas to DoE HEAD
    'review-trail': "fd4a6410358cb567b8af5693a92246a8ef4aecd0",
    # Vendored 2026-08-06 (initial vendoring, by hand — see
    # bin/agent-klabauter-revendor-schema.py's own docstring for why the FIRST
    # vendoring of a not-yet-tracked name is done by hand, not by the
    # script): priority-ledger.schema.json is the SOLE path-traversal
    # defense on the priority.set write path (target_id -> filename), and
    # the docstrings' own "may not exist yet" premise for the prior
    # live-DoE-tree read expired 2026-07-27 when this schema landed in DoE.
    # Pinned to 577a710c7 (x-schema-version 1.1.0), the ref confirmed clean
    # and present in coordinator-content-repo at vendor-time.
    # docs/plans/2026-08-06-vendor-priority-ledger-and-priority-inte.md § C1
    # Pin moved 2026-10-02 to ad6d2f178ac499f573cd11f00bc33c10bfc9cb7a (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py priority-ledger.
    #   re-vendor all drifted schemas to DoE HEAD ad6d2f178 (closes DoE
    #   improvement-queue 2026-09-06-vendored-schemas-drift-from-doe-head-
    #   blocking-releases)
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py priority-ledger.
    #   after merging keen-mayer: realign pinned schemas to DoE HEAD
    'priority-ledger': "fd4a6410358cb567b8af5693a92246a8ef4aecd0",
    # Vendored 2026-08-06, same wave as priority-ledger above — see that
    # entry's comment. priority-intent.schema.json is the record shape
    # example-cockpit-repo drops into priority-intent-inbox/ for priority.drain
    # to consume; its target_id pattern is priority_drain.py's own
    # non-skippable trust boundary. Pinned to 577a710c7 (x-schema-version
    # 1.1.0), same ref as priority-ledger.
    # docs/plans/2026-08-06-vendor-priority-ledger-and-priority-inte.md § C1
    # Pin moved 2026-10-02 to ad6d2f178ac499f573cd11f00bc33c10bfc9cb7a (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py priority-intent.
    #   re-vendor all drifted schemas to DoE HEAD ad6d2f178 (closes DoE
    #   improvement-queue 2026-09-06-vendored-schemas-drift-from-doe-head-
    #   blocking-releases)
    # Pin moved 2026-10-02 to fd4a6410358cb567b8af5693a92246a8ef4aecd0 (DoE
    # HEAD) by bin/agent-klabauter-revendor-schema.py priority-intent.
    #   after merging keen-mayer: realign to DoE HEAD
    'priority-intent': "fd4a6410358cb567b8af5693a92246a8ef4aecd0",
}

# Ahead-pin registry: entries here declare "agent-klabauter's vendored copy is
# intentionally ahead of DoE's, awaiting DoE's own upward vendor" — the
# check_schema_ahead_of_doe counterpart to _QUEUE_SCHEMA_PINS's byte-identity
# tamper-pin (check_schema_drift). A name present here is checked via
# check_schema_ahead_of_doe instead of check_schema_drift, even though its
# entry also still exists in _QUEUE_SCHEMA_PINS above (kept as the historical
# byte-pin value to restore once DoE catches up — see doe_ref below).
#
# Each entry's VALUE is a dict of check_schema_ahead_of_doe's keyword args:
#   doe_ref (str, required)     — the DoE SHA this ahead-pin was derived against.
#   reason (str, required)      — why agent-klabauter is allowed to lead DoE here.
#   provenance (str, required)  — commit/memo/plan that authorized it.
#   exempt_paths (frozenset, optional) — per-schema leaf-retention exemptions
#     (consumer-specific paths — see _AHEAD_RETENTION_EXEMPT_PATHS's docstring
#     comment in schema_validate.py for why these live per-entry, not module-wide).
#   local_shape_hash (str, optional) — the ahead-state's own local tamper-pin
#     (schema_validate._local_shape_hash(current vendored text)); recompute
#     and update it whenever the vendored copy is legitimately revised while
#     ahead.
#
# WIRED: TestAheadPinRegistryRouting below iterates every key in this dict and
# routes it through check_schema_ahead_of_doe — trivially green while this is
# empty, but it fails the moment an entry is added without the corresponding
# schema file existing / without the check passing, which is exactly the "the
# registry does nothing" rot P1-3 identified. Review: eng-director P1-3.
#
# review-trail: agent-klabauter bumped to 1.2.0 (closing scope_kind from an
# unconstrained string to the enum ["diff","plan","integration"]) to fix a
# live crash — an out-of-set scope_kind value was taking down the whole
# coverage gate with an AssertionError. DoE is still at 1.1.0 and has not
# moved "coordinator/schemas/review-trail.schema.json" since the pinned SHA
# below (git diff <doe_ref> -- that path in coordinator-content-repo is empty). Agent-klabauter's
# 1.2.0 is a structural superset of DoE's 1.1.0 except for scope_kind's
# description, deliberately rewritten because the 1.1.0 prose named "chunk"
# as a valid example, which the 1.2.0 enum excludes.
#
# Once DoE vendors 1.2.0 (or later): delete this entry, and move
# _QUEUE_SCHEMA_PINS['review-trail'] to the new shared SHA so
# test_review_trail_matches_pinned_sha goes back to a plain check_schema_drift
# byte-pin call below — that is the designed exit path, not a place to leave
# this parked indefinitely.
# Schemas where agent-klabauter deliberately leads DoE, awaiting their upward vendor.
# AN ENTRY IS A TEMPORARY DIVERGENCE with a named reason, not a resting place
# (empty is the healthy state), and `check_schema_ahead_of_doe` fails the
# moment DoE moves so the entry cannot quietly outlive its justification.
#
# review-trail occupied this for a few hours on 2026-08-10 and is the worked
# example: agent-klabauter closed `scope_kind` to an enum ahead of DoE to fix a live
# coverage-gate crash (55cbf4ede), the ahead-pin held the gate honest rather
# than muting it, DoE vendored the same change themselves at their 6baac04a3,
# the stale-ahead branch caught that unprompted, and the pair converged back to
# an ordinary byte-pin through bin/agent-klabauter-revendor-schema.py. That is the whole
# intended lifecycle: declare, gate, converge, remove.
#
# sizing-object occupied this until DoE adopted 1.55.0 (`family`) at 3abb06109a;
# the entry is gone and sizing-object is an ordinary HEAD byte-pin again, which
# stays red until bin/agent-klabauter-revendor-schema.py re-vendors DoE's 1.55.0 bytes.
_QUEUE_SCHEMA_AHEAD_PINS: dict = {
    'sizing-object': {
        'doe_ref': '665f47ff5d26900211e3871c8f93ddda73580fa2',
        'reason': (
            '`research.permanence` enum [working, permanent] (renamed from `research.output_class`) '
            'is agent-klabauter-first (research.close promotes a permanent run into permanent_root.<audience>), '
            'awaiting DoE canonical-first landing; every other leaf equals DoE HEAD'
        ),
        'provenance': (
            'docs/plans 2026-12-11-hnd-research-permanence-promote-ou-02f47d C2; '
            'memo to coordinator-content-repo-em (topic sizing-object-permanence)'
        ),
        'local_shape_hash': '942b696ba47348d4f00bbacc7ad2069b74d44315de4ebdb76f95b36256d4384d',
    },
}

# A agent-klabauter-first widening held under a version DoE has RESERVED and not yet
# landed. The schema is byte-pinned to DoE HEAD while that holds; a worktree
# carrying the widening is admitted only with the reserved marker present and a
# version no lower than DoE's. Once DoE's version reaches `reserved_version`
# the check fails: re-vendor, then delete the entry.
_RESERVED_AGENT_KLABAUTER_FIRST_PINS: dict = {}


def _schema_version_tuple(schema: dict) -> tuple:
    parsed = _parse_semver_tuple(schema.get('x-schema-version', ''))
    assert parsed is not None, f'unparseable x-schema-version in {schema.get("x-schema-name")}'
    return parsed


def _check_reserved_pin(name: str, schema_path: Path, entry: dict) -> None:
    doe = subprocess.run(
        ['git', '-C', str(_DOE_REPO), 'show', f'HEAD:coordinator/schemas/{name}.schema.json'],
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=30,
        **no_console_creationflags(),
    )
    assert doe.returncode == 0, f'Cannot read DoE HEAD {name}.schema.json: {doe.stderr.strip()}'
    doe_schema = json.loads(doe.stdout)
    assert _schema_version_tuple(doe_schema) < _parse_semver_tuple(entry['reserved_version']), (
        f'DoE {name} reached the reserved {entry["reserved_version"]}: re-vendor it and '
        f'delete the _RESERVED_AGENT_KLABAUTER_FIRST_PINS entry. Reason: {entry["reason"]}'
    )
    try:
        check_schema_drift(schema_path, _DOE_REPO)
        return
    except SchemaProbeUnavailableError:
        raise
    except SchemaDriftError:
        pass
    local = json.loads(schema_path.read_text(encoding='utf-8'))
    assert _schema_version_tuple(local) >= _schema_version_tuple(doe_schema), (
        f'vendored {name} is below DoE HEAD and not byte-identical to it'
    )
    node = local
    for key in entry['marker_path']:
        node = node[key]
    assert entry['marker'] in node, (
        f'vendored {name} diverges from DoE HEAD without the reserved widening '
        f'({entry["provenance"]}); re-vendor it from DoE'
    )


def _check_vendored_against_doe(name: str, schema_path: Path) -> None:
    """Reserved widenings take the reservation check, ahead-pinned schemas the ahead check; every other one is byte-pinned to DoE HEAD."""
    reserved = _RESERVED_AGENT_KLABAUTER_FIRST_PINS.get(name)
    if reserved is not None:
        _check_reserved_pin(name, schema_path, reserved)
        return
    entry = _QUEUE_SCHEMA_AHEAD_PINS.get(name)
    if entry is None:
        check_schema_drift(schema_path, _DOE_REPO)
        return
    check_schema_ahead_of_doe(
        schema_path,
        _DOE_REPO,
        doe_ref=entry['doe_ref'],
        reason=entry['reason'],
        provenance=entry['provenance'],
        exempt_paths=entry.get('exempt_paths', frozenset()),
        local_shape_hash=entry.get('local_shape_hash'),
    )

_SO_PM = {'source': 'pm', 'pm_quote': 'go', 'on': '2026-10-24', 'ruling_ref': 'state/x.md'}
_SO_GEM = {'source': 'g-em', 'approver': 'group-em-44', 'ruling': 'ok', 'ruling_ref': 'r1', 'on': '2026-10-24'}
_SO_APM = {'source': 'apm', 'apm_ruling': 'ok', 'ruling_ref': 'r2', 'on': '2026-10-24'}


def _signoff_errors(signoff: dict) -> list:
    row = {'id': 'C1', 'title': 't', 'surface': 's', 'change_kind': 'doctrine-edit',
           'writes': ['a.py'], 'authorization': signoff}
    return validate_frontmatter(row, _PLAN_TASKS_SCHEMA)


@pytest.mark.parametrize('current,prior', [
    (_SO_GEM, _SO_GEM), (_SO_GEM, _SO_APM), (_SO_APM, _SO_APM), (_SO_APM, _SO_PM),
])
def test_signoff_history_admitted_on_delegated_records(current, prior) -> None:
    assert _signoff_errors({**current, 'history': [prior]}) == []


def test_signoff_history_admits_pm_record_with_and_without_ruling_ref() -> None:
    bare = {k: v for k, v in _SO_PM.items() if k != 'ruling_ref'}
    assert _signoff_errors({**_SO_GEM, 'history': [_SO_PM, bare]}) == []


def test_signoff_history_still_refuses_what_it_refused() -> None:
    # validate_frontmatter does not enforce `properties: {k: false}` inside allOf/then,
    # so the forbidden-key refusals are pinned through jsonschema on $defs.signoff.
    import jsonschema
    schema = json.loads(_PLAN_TASKS_SCHEMA.read_text(encoding='utf-8'))
    validator = jsonschema.Draft202012Validator(
        {'$defs': schema['$defs'], '$ref': '#/$defs/signoff'}
    )
    assert validator.is_valid({**_SO_GEM, 'history': [_SO_PM]})
    assert not validator.is_valid({**_SO_GEM, 'pm_quote': 'x'})
    assert not validator.is_valid({**_SO_APM, 'approver': 'x'})
    assert not validator.is_valid({**_SO_GEM, 'history': [{**_SO_PM, 'approver': 'x'}]})
    assert not validator.is_valid({**_SO_GEM, 'history': [{'source': 'pm', 'on': '2026-10-24'}]})


_QUEUE_SCHEMA_NAMES = (
    'bug-backlog',
    'cross-repo-commitment',
    'debt-backlog',
    'improvement-queue',
    'lesson-entry',
    'lessons-outbox',
    'review-findings',
    'review-trail',
)


_INHERITED_GIT_VARS = ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR')


def _isolated_git_env(repo: Path) -> dict:
    """Process env for fixture git: inherited repo-selecting vars dropped (they override
    `git -C`), discovery capped at the repo's parent so no enclosing repo is reachable."""
    env = {k: v for k, v in os.environ.items() if k not in _INHERITED_GIT_VARS}
    env['GIT_CEILING_DIRECTORIES'] = os.fspath(Path(repo).parent)
    return env


def _advisory_git(repo: Path, *args: str) -> None:
    subprocess.run(
        ['git', '-C', str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        env=_isolated_git_env(repo),
        **no_console_creationflags(),
    )


class TestAdvisoryLocalDoeVersions:
    """local_version/doe_version on check_schema_drift_advisory — the x-schema-version
    read threaded through for the cross-repo ask (coordinator-content-repo wants both sides'
    version integers, not just a diverged/matched boolean).

    Every fixture here is a throwaway tmp_path git repo, never the real DoE clone —
    same discipline as coordinator_core/frontmatter/tests/test_schema_drift_watch.py.

    Spec backlink: cross-repo/inbox/2026-07-26-coordinator-content-repo-em-schema-drift-watch-seam-and-tolerance-ratification.md
    """

    @pytest.fixture()
    def fake_doe(self, tmp_path: Path) -> Path:
        if not _which_git():
            pytest.skip("git not available")
        repo = tmp_path / "DoE-fake"
        schemas = repo / "coordinator" / "schemas"
        schemas.mkdir(parents=True)
        (schemas / "widget.schema.json").write_text(
            json.dumps({"x-schema-version": "1.0.0", "title": "widget"}, indent=2) + "\n",
            encoding="utf-8",
        )
        _advisory_git(repo, "init", "-q")
        _advisory_git(repo, "config", "user.email", "test@example.invalid")
        _advisory_git(repo, "config", "user.name", "advisory version test")
        _advisory_git(repo, "add", "-A")
        _advisory_git(repo, "commit", "-q", "-m", "seed widget schema")
        return repo

    def test_match_populates_both_versions(self, fake_doe: Path, tmp_path: Path) -> None:
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps({"x-schema-version": "1.0.0", "title": "widget"}, indent=2) + "\n",
            encoding="utf-8",
        )
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is False
        assert result["local_version"] == "1.0.0"
        assert result["doe_version"] == "1.0.0"

    def test_drift_populates_differing_versions(self, fake_doe: Path, tmp_path: Path) -> None:
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps({"x-schema-version": "1.1.0", "title": "widget (local bump)"}, indent=2) + "\n",
            encoding="utf-8",
        )
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is True
        assert result["local_version"] == "1.1.0"
        assert result["doe_version"] == "1.0.0"

    def test_unreadable_doe_side_yields_both_none(self, tmp_path: Path) -> None:
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps({"x-schema-version": "1.0.0"}, indent=2) + "\n", encoding="utf-8"
        )
        not_a_repo = tmp_path / "not-a-repo"
        not_a_repo.mkdir()
        result = check_schema_drift_advisory(vendored, not_a_repo)
        assert result["determinate"] is False
        assert result["local_version"] is None
        assert result["doe_version"] is None

    def test_unreadable_local_side_still_reports_doe_version(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        # Named "widget.schema.json" (matches fake_doe's ref) but never written to
        # disk — the vendored-read must fail while the DoE-side read already
        # succeeded, exercising the "doe_version populated, local_version None"
        # branch specifically.
        missing_vendored = tmp_path / "widget.schema.json"
        assert not missing_vendored.exists()
        result = check_schema_drift_advisory(missing_vendored, fake_doe)
        assert result["determinate"] is False
        assert result["local_version"] is None
        assert result["doe_version"] == "1.0.0"

    def test_missing_key_or_unparseable_yields_none(self, fake_doe: Path, tmp_path: Path) -> None:
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text("not json at all {{{", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["local_version"] is None
        assert result["doe_version"] == "1.0.0"


class TestReadBumpClass:
    """_read_bump_class / _read_bump_note — the x-bump-class/x-bump-note extraction
    seam, same best-effort/None-on-failure contract as _read_schema_version. The
    JSON parse happens exactly once per string via the shared
    _parse_schema_dict/_read_schema_string_key seam (see schema_validate.py).

    Spec backlink: cross-repo/inbox/2026-07-27-coordinator-content-repo-em-bump-class-shipped-and-a-correction.md
    """

    def test_present_string_value(self) -> None:
        content = json.dumps({"x-bump-class": "nested-field-additive"})
        assert _read_bump_class(content) == "nested-field-additive"

    def test_absent_key_yields_none(self) -> None:
        content = json.dumps({"x-schema-version": "1.0.0"})
        assert _read_bump_class(content) is None

    def test_malformed_json_yields_none(self) -> None:
        assert _read_bump_class("not json at all {{{") is None

    def test_non_string_value_yields_none(self) -> None:
        content = json.dumps({"x-bump-class": 3})
        assert _read_bump_class(content) is None

    def test_non_object_top_level_yields_none(self) -> None:
        assert _read_bump_class(json.dumps(["not", "an", "object"])) is None

    def test_bump_note_present_string_value(self) -> None:
        content = json.dumps({"x-bump-note": "renamed a field, no shape change"})
        assert _read_bump_note(content) == "renamed a field, no shape change"

    def test_bump_note_absent_key_yields_none(self) -> None:
        assert _read_bump_note(json.dumps({"x-bump-class": "major"})) is None

    def test_bump_note_malformed_json_yields_none(self) -> None:
        assert _read_bump_note("not json at all {{{") is None

    def test_bump_note_non_string_value_yields_none(self) -> None:
        assert _read_bump_note(json.dumps({"x-bump-note": ["list", "not", "str"]})) is None


class TestAdvisoryBumpClassPassthrough:
    """local_bump_class/doe_bump_class/doe_bump_note on check_schema_drift_advisory —
    additive keys, same populated-whenever-readable contract as local_version/
    doe_version. Upstream adoption of x-bump-class is deliberately partial (DR-097
    memo), so absence is an ordinary None here, never an error.

    Spec backlink: cross-repo/inbox/2026-07-27-coordinator-content-repo-em-bump-class-shipped-and-a-correction.md
    """

    @pytest.fixture()
    def fake_doe(self, tmp_path: Path) -> Path:
        if not _which_git():
            pytest.skip("git not available")
        repo = tmp_path / "DoE-fake"
        schemas = repo / "coordinator" / "schemas"
        schemas.mkdir(parents=True)
        (schemas / "widget.schema.json").write_text(
            json.dumps(
                {
                    "x-schema-version": "1.0.0",
                    "x-bump-class": "nested-field-additive",
                    "x-bump-note": "added an optional field",
                    "title": "widget",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _advisory_git(repo, "init", "-q")
        _advisory_git(repo, "config", "user.email", "test@example.invalid")
        _advisory_git(repo, "config", "user.name", "advisory bump class test")
        _advisory_git(repo, "add", "-A")
        _advisory_git(repo, "commit", "-q", "-m", "seed widget schema")
        return repo

    def test_drift_populates_bump_class_and_note_from_doe_side(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps(
                {"x-schema-version": "1.0.0", "title": "widget (local, no bump-class yet)"},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is True
        assert result["local_bump_class"] is None
        assert result["doe_bump_class"] == "nested-field-additive"
        assert result["doe_bump_note"] == "added an optional field"

    def test_match_populates_bump_class_both_sides(self, fake_doe: Path, tmp_path: Path) -> None:
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps(
                {
                    "x-schema-version": "1.0.0",
                    "x-bump-class": "nested-field-additive",
                    "x-bump-note": "added an optional field",
                    "title": "widget",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is False
        assert result["local_bump_class"] == "nested-field-additive"
        assert result["doe_bump_class"] == "nested-field-additive"

    def test_unreadable_doe_side_yields_bump_fields_none(self, tmp_path: Path) -> None:
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(json.dumps({"x-schema-version": "1.0.0"}), encoding="utf-8")
        not_a_repo = tmp_path / "not-a-repo"
        not_a_repo.mkdir()
        result = check_schema_drift_advisory(vendored, not_a_repo)
        assert result["determinate"] is False
        assert result["local_bump_class"] is None
        assert result["doe_bump_class"] is None
        assert result["doe_bump_note"] is None

    def test_no_bump_class_reaches_same_status_as_before_the_feature(
        self, tmp_path: Path
    ) -> None:
        """Regression: a schema pair with no x-bump-class anywhere still reaches
        the same diverged/determinate verdict as pre-bump-class behavior — the new
        keys are additive-only, never a shape/verdict change."""
        if not _which_git():
            pytest.skip("git not available")
        repo = tmp_path / "DoE-fake-no-bump-class"
        schemas = repo / "coordinator" / "schemas"
        schemas.mkdir(parents=True)
        (schemas / "widget.schema.json").write_text(
            json.dumps({"x-schema-version": "1.0.0", "title": "widget"}, indent=2) + "\n",
            encoding="utf-8",
        )
        _advisory_git(repo, "init", "-q")
        _advisory_git(repo, "config", "user.email", "test@example.invalid")
        _advisory_git(repo, "config", "user.name", "advisory regression test")
        _advisory_git(repo, "add", "-A")
        _advisory_git(repo, "commit", "-q", "-m", "seed widget schema, no bump class")

        # Named "widget.schema.json" so the advisory finds it at DoE HEAD.
        vendored_named = tmp_path / "widget.schema.json"
        vendored_named.write_text(
            json.dumps({"x-schema-version": "1.0.0", "title": "widget"}, indent=2) + "\n",
            encoding="utf-8",
        )

        result = check_schema_drift_advisory(vendored_named, repo)
        assert result["diverged"] is False
        assert result["determinate"] is True
        assert result["local_bump_class"] is None
        assert result["doe_bump_class"] is None
        assert result["doe_bump_note"] is None


def _which_git() -> bool:
    import shutil
    return shutil.which("git") is not None


_CANONICAL_WIDGET: dict = {
    "x-schema-version": "1.0.0",
    "x-bump-class": "nested-field-additive",
    "x-bump-note": "added an optional field",
    "$comment": "original comment",
    "title": "widget",
}


class TestCanonicalDriftAdvisory:
    """check_schema_drift_advisory's canonical-JSON comparison — C2 of
    docs/plans/2026-08-03-vendored-schema-drift-canonical-normalization.md, one
    test per AC in that chunk's body, plus a direct AC4 assertion against the
    gating sibling `check_schema_drift`.

    Every fixture here is a throwaway tmp_path git repo, never the real DoE
    clone — same discipline as TestAdvisoryLocalDoeVersions/
    TestAdvisoryBumpClassPassthrough above and test_schema_drift_watch.py's
    fake-DoE-repo helpers.

    Spec backlink: cross-repo/inbox/2026-08-03-coordinator-content-repo-em-drift-normalize-yes-but-comment-survives-canonicalization.md
    """

    @pytest.fixture()
    def fake_doe(self, tmp_path: Path) -> Path:
        if not _which_git():
            pytest.skip("git not available")
        repo = tmp_path / "DoE-fake"
        schemas = repo / "coordinator" / "schemas"
        schemas.mkdir(parents=True)
        (schemas / "widget.schema.json").write_text(
            json.dumps(_CANONICAL_WIDGET, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _advisory_git(repo, "init", "-q")
        _advisory_git(repo, "config", "user.email", "test@example.invalid")
        _advisory_git(repo, "config", "user.name", "canonical drift advisory test")
        _advisory_git(repo, "add", "-A")
        _advisory_git(repo, "commit", "-q", "-m", "seed widget schema")
        return repo

    def test_ac1_formatting_only_delta_reports_not_diverged(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """AC1: reindented, key-reordered, trailing-newline-added copy of the
        SAME JSON value reports diverged=False, determinate=True, direction=None."""
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps(_CANONICAL_WIDGET, indent=4, sort_keys=False) + "\n\n",
            encoding="utf-8",
        )
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is False
        assert result["determinate"] is True
        assert result["direction"] is None

    def test_ac2a_non_comment_value_edit_still_diverges(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """AC2a: an ordinary (non-$comment) value edit still reports
        diverged=True with an unknown direction (no recorded base) — canonicalization only
        absorbs formatting, never a value change."""
        edited = dict(_CANONICAL_WIDGET)
        edited["title"] = "widget (locally edited)"
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is True
        assert result["direction"] is None  # no base recorded: unknown

    def test_ac2b_comment_prose_only_delta_no_longer_diverges(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """AC2b — D1 RULING (docs/plans/2026-08-03-vendored-schema-drift-
        canonical-normalization.md D1, ratified — CLOSED, not open): a
        `$comment` leaf differing ONLY in prose reports diverged=False. The
        vendored copy exists to mirror schema SEMANTICS, and `$comment` is by
        JSON-Schema definition a non-semantic annotation carrying no
        validation meaning, so a `$comment`-only delta is not drift. This was
        previously pinned as a deliberate residual (still-diverged); D1
        inverted that pin the other way. A reader hitting this test should see
        a decided question, not a flipped assertion with no context."""
        edited = dict(_CANONICAL_WIDGET)
        edited["$comment"] = "reworded comment, same schema semantics"
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is False
        assert result["determinate"] is True
        assert result["direction"] is None

    def test_ac2b_detail_names_comment_cause_not_formatting_only(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """AC5 applies to the AC2b path too: a `$comment`-only match must name
        the annotation-strip cause, not the "formatting-only delta" wording —
        the fixture and the edited vendored copy are both serialized with the
        same `indent=2, sort_keys=True`, so nothing about whitespace/key-order/
        trailing-newline actually differs here; only the `$comment` prose does.
        A message claiming "formatting-only" on this path misattributes the
        cause and defeats AC5's own stated purpose."""
        edited = dict(_CANONICAL_WIDGET)
        edited["$comment"] = "reworded comment, same schema semantics"
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is False
        detail_lower = result["detail"].lower()
        assert "$comment" in result["detail"] or "comment" in detail_lower
        assert "formatting-only delta" not in detail_lower

    def test_comment_key_dropped_but_comment_as_value_untouched(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """D1 negative-spec: `$comment` is dropped ONLY as a dict KEY. A string
        literally reading "$comment" that appears in VALUE position — here, as
        an array element on an unrelated key — is an ordinary leaf value and
        must still report diverged=True on edit, exactly like any other value
        change. This is the obvious way to get a recursive `$comment` strip
        subtly wrong (stripping by string equality instead of by key
        position), so it gets its own test rather than riding along on AC2b."""
        base = dict(_CANONICAL_WIDGET)
        base["tags"] = ["$comment", "widget"]

        doe_repo = tmp_path / "DoE-tagged"
        schemas = doe_repo / "coordinator" / "schemas"
        schemas.mkdir(parents=True)
        (schemas / "widget.schema.json").write_text(
            json.dumps(base, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        _advisory_git(doe_repo, "init", "-q")
        _advisory_git(doe_repo, "config", "user.email", "test@example.invalid")
        _advisory_git(doe_repo, "config", "user.name", "canonical drift advisory test")
        _advisory_git(doe_repo, "add", "-A")
        _advisory_git(doe_repo, "commit", "-q", "-m", "seed widget schema with $comment-as-value")

        edited = dict(base)
        edited["tags"] = ["widget", "other-tag"]
        vendored_dir = tmp_path / "vendored-edited"
        vendored_dir.mkdir()
        vendored_edited = vendored_dir / "widget.schema.json"
        vendored_edited.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        result = check_schema_drift_advisory(vendored_edited, doe_repo)
        assert result["determinate"] is True
        assert result["diverged"] is True

    def test_comment_delta_combined_with_real_value_change_still_diverges(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """D1 negative-spec: dropping `$comment` must not mask a genuine
        divergence sitting next to one. A vendored copy with BOTH a
        `$comment`-only edit AND an ordinary value edit still reports
        diverged=True — the `$comment` strip removes exactly one key, not the
        rest of the comparison."""
        edited = dict(_CANONICAL_WIDGET)
        edited["$comment"] = "reworded comment, same schema semantics"
        edited["title"] = "widget (locally edited)"
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is True
        assert result["direction"] is None  # no base recorded: unknown

    def test_ac3_malformed_vendored_json_falls_back_to_byte_diverged(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """AC3: vendored side fails to parse as JSON while DoE's side parses
        fine -> falls back to the raw byte test and reports diverged=True,
        without raising. A malformed vendored schema must never be normalized
        into looking clean."""
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text("not json at all {{{", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is True
        assert result["determinate"] is True

    def test_ac3_malformed_doe_json_falls_back_to_byte_diverged(
        self, tmp_path: Path
    ) -> None:
        """AC3, symmetric case: DoE HEAD's side fails to parse as JSON while
        the vendored copy parses fine -> falls back to the raw byte test and
        reports diverged=True, without raising. AC3 and the docstring both say
        "either side" — this pins the side the existing vendored-malformed
        test doesn't cover, so a regression that special-cased only one side
        of the symmetric `doe_canonical is not None and local_canonical is not
        None` check would be caught here."""
        if not _which_git():
            pytest.skip("git not available")
        doe_repo = tmp_path / "DoE-malformed"
        schemas = doe_repo / "coordinator" / "schemas"
        schemas.mkdir(parents=True)
        (schemas / "widget.schema.json").write_text("not json at all {{{", encoding="utf-8")
        _advisory_git(doe_repo, "init", "-q")
        _advisory_git(doe_repo, "config", "user.email", "test@example.invalid")
        _advisory_git(doe_repo, "config", "user.name", "canonical drift advisory test")
        _advisory_git(doe_repo, "add", "-A")
        _advisory_git(doe_repo, "commit", "-q", "-m", "seed malformed widget schema")

        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps(_CANONICAL_WIDGET, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        result = check_schema_drift_advisory(vendored, doe_repo)
        assert result["diverged"] is True
        assert result["determinate"] is True

    def test_ac3_both_sides_malformed_falls_back_to_byte_diverged(
        self, tmp_path: Path
    ) -> None:
        """AC3, both-malformed case: neither side parses as JSON -> falls back
        to the raw byte test. Byte-differing malformed texts still report
        diverged=True, determinate=True — the fallback never raises out of a
        double parse failure and never normalizes a malformed pair into
        looking clean."""
        if not _which_git():
            pytest.skip("git not available")
        doe_repo = tmp_path / "DoE-both-malformed"
        schemas = doe_repo / "coordinator" / "schemas"
        schemas.mkdir(parents=True)
        (schemas / "widget.schema.json").write_text("not json at all {{{", encoding="utf-8")
        _advisory_git(doe_repo, "init", "-q")
        _advisory_git(doe_repo, "config", "user.email", "test@example.invalid")
        _advisory_git(doe_repo, "config", "user.name", "canonical drift advisory test")
        _advisory_git(doe_repo, "add", "-A")
        _advisory_git(doe_repo, "commit", "-q", "-m", "seed malformed widget schema")

        vendored = tmp_path / "widget.schema.json"
        vendored.write_text("also not json ]]]", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, doe_repo)
        assert result["diverged"] is True
        assert result["determinate"] is True

    def test_ac5_formatting_only_detail_names_canonical_comparison(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """AC5: the formatting-only-match `detail` string names the canonical
        comparison, so a reader isn't left wondering why a visibly-different
        file reports clean."""
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps(_CANONICAL_WIDGET, indent=4, sort_keys=False) + "\n\n",
            encoding="utf-8",
        )
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is False
        assert "canonical" in result["detail"].lower()

    def test_ac6_formatting_only_delta_leaves_version_and_bump_keys_intact(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """AC6: on the formatting-only match path, local_version/doe_version/
        local_bump_class/doe_bump_class/doe_bump_note still carry the values
        they carried before this change — the canonicalization only touches
        `diverged`/`determinate`/`direction`/`detail`."""
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps(_CANONICAL_WIDGET, indent=4, sort_keys=False) + "\n\n",
            encoding="utf-8",
        )
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["local_version"] == "1.0.0"
        assert result["doe_version"] == "1.0.0"
        assert result["local_bump_class"] == "nested-field-additive"
        assert result["doe_bump_class"] == "nested-field-additive"
        assert result["doe_bump_note"] == "added an optional field"

    def test_ac4_gating_check_still_raises_on_whitespace_only_difference(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """AC4 — Anti-scope guard, not a duplicate of the advisory tests above:
        `check_schema_drift` (the gating tamper-check) stays byte-exact and
        MUST still raise SchemaDriftError on a whitespace-only difference,
        even though `check_schema_drift_advisory` above now reports that same
        class of delta as not-diverged. This test exists to stop a future
        session from "reconciling the inconsistency" between the two
        functions — the asymmetry is the design (see check_schema_drift_advisory's
        own negative-spec docstring and the plan's Anti-scope), not a bug."""
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(
            json.dumps(_CANONICAL_WIDGET, indent=4, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        with pytest.raises(SchemaDriftError, match="diverges"):
            check_schema_drift(vendored, fake_doe)


class TestDivergenceKind:
    """`divergence_kind` on check_schema_drift_advisory — the axis orthogonal to
    `direction` distinguishing a validation-SHAPE delta from a PROSE-only one
    (description/$comment/x-bump-note), via schema_shape.semantic_shape_hash.

    Spec backlink: 2026-08-13 parity-tail exchange (DoE-EM: "'reconcile by hand'
    on a punctuation diff trains people to stop reading it" — 10 of 12
    then-drifted schemas carried DIRECTION_BOTH's reconcile-by-hand prose despite
    byte-identical validation shape).
    """

    @pytest.fixture()
    def fake_doe(self, tmp_path: Path) -> Path:
        if not _which_git():
            pytest.skip("git not available")
        repo = tmp_path / "DoE-fake"
        schemas = repo / "coordinator" / "schemas"
        schemas.mkdir(parents=True)
        (schemas / "widget.schema.json").write_text(
            json.dumps(_CANONICAL_WIDGET, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _advisory_git(repo, "init", "-q")
        _advisory_git(repo, "config", "user.email", "test@example.invalid")
        _advisory_git(repo, "config", "user.name", "divergence kind test")
        _advisory_git(repo, "add", "-A")
        _advisory_git(repo, "commit", "-q", "-m", "seed widget schema")
        return repo

    def test_description_only_delta_reports_prose_only(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """A `description` edit changes nothing schema_shape hashes over ->
        divergence_kind == 'prose-only', even though the byte/canonical
        comparison above still reports diverged=True (description is not
        `$comment`, so D1's canonicalization doesn't absorb it)."""
        edited = dict(_CANONICAL_WIDGET)
        edited["description"] = "a longer, more detailed description of widget"
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is True
        assert result["divergence_kind"] == "prose-only"

    def test_required_field_delta_reports_shape(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """A `required` list edit changes validation behaviour ->
        divergence_kind == 'shape'."""
        edited = dict(_CANONICAL_WIDGET)
        required = list(edited.get("required", []))
        required.append("newly_required_field")
        edited["required"] = required
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is True
        assert result["divergence_kind"] == "shape"

    def test_malformed_vendored_json_reports_divergence_kind_none(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """Malformed vendored JSON falls back to the text-containment path,
        which has no parsed structure to hash -> divergence_kind is None,
        never guessed."""
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text("not json at all {{{", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        assert result["diverged"] is True
        assert result["divergence_kind"] is None

    def test_prose_only_detail_still_warns_about_losing_local_prose(
        self, fake_doe: Path, tmp_path: Path
    ) -> None:
        """The prose-only `detail` string states the kind explicitly, says no
        validation behaviour differs, and STILL warns that a blind re-vendor
        drops agent-klabauter's prose — the risk is real (regressed once, commit
        1825e7771) and the new axis must not read as a downgrade."""
        edited = dict(_CANONICAL_WIDGET)
        edited["description"] = "a longer, more detailed description of widget"
        vendored = tmp_path / "widget.schema.json"
        vendored.write_text(json.dumps(edited, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        result = check_schema_drift_advisory(vendored, fake_doe)
        detail_lower = result["detail"].lower()
        assert "prose-only" in detail_lower
        assert "no validator" in detail_lower or "validation shape is identical" in detail_lower
        assert "prose" in detail_lower
        assert "re-vendor" in detail_lower


def _skip_if_probe_unavailable(fn, *args, **kwargs):
    """Run a drift/ahead check, converting an unanswerable probe into a SKIP.

    A byte-pin test's subject is the vendored bytes. `SchemaProbeUnavailableError`
    says the DoE clone could not be read at all, so no bytes were compared --
    reporting that as pin failure claims a drift nobody observed. A real
    divergence still raises plain `SchemaDriftError` and still fails here.

    The existing `_DOE_REPO.exists()` guard covers only the absent-path cause.
    This covers the rest, including the one actually seen on this box: the
    probe's single `git rev-parse` exceeding `FOREIGN_REPO_GIT_TIMEOUT_SECONDS`
    under fleet load, which made these tests fail non-deterministically (a
    different subset each run) with no schema having changed.
    """
    try:
        return fn(*args, **kwargs)
    except SchemaProbeUnavailableError as exc:
        pytest.skip(f'DoE clone unreadable, comparison never ran: {exc}')


class TestPinnedQueueSchemaDrift:
    """Gating tamper-check: each vendored queue schema must still equal the pin.

    One test method per schema (not parametrized/aggregate) — a single schema's
    drift must not be maskable by the other seven passing.
    """

    def test_bug_backlog_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'bug-backlog.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['bug-backlog'],
        )

    def test_cross_repo_commitment_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'cross-repo-commitment.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['cross-repo-commitment'],
        )

    def test_debt_backlog_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'debt-backlog.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['debt-backlog'],
        )

    def test_improvement_queue_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'improvement-queue.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['improvement-queue'],
        )

    def test_lesson_entry_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'lesson-entry.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['lesson-entry'],
        )

    def test_lessons_outbox_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'lessons-outbox.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['lessons-outbox'],
        )

    def test_review_findings_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'review-findings.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['review-findings'],
        )

    def test_review_trail_matches_pinned_sha(self) -> None:
        # Was an ahead-pin for a few hours on 2026-08-10 while agent-klabauter led DoE
        # on the scope_kind enum close. DoE vendored it themselves at their
        # 6baac04a3 ("review-trail: adopt the scope_kind enum from the
        # vendored side"), which is exactly the condition
        # check_schema_ahead_of_doe's stale-ahead branch exists to detect --
        # and it did detect it, unprompted, within hours of landing. The
        # convergence was then taken through bin/agent-klabauter-revendor-schema.py,
        # so this is an ordinary byte-pin again and the ahead-pin entry is
        # gone. Nothing about that is a special case worth preserving here.
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'review-trail.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['review-trail'],
        )

    def test_priority_ledger_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'priority-ledger.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['priority-ledger'],
        )

    def test_priority_intent_matches_pinned_sha(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift,
            _SCHEMAS_DIR / 'priority-intent.schema.json',
            _DOE_REPO,
            ref=_QUEUE_SCHEMA_PINS['priority-intent'],
        )


class TestHeadTrackedQueueSchemaDrift:
    """Gating tamper-check for the vendored schemas `--list` labels HEAD-tracked
    (absent from `_QUEUE_SCHEMA_PINS`): each must still equal DoE HEAD.

    One test method per schema (not parametrized/aggregate) — a single schema's
    drift must not be maskable by the other six passing, mirroring
    `TestPinnedQueueSchemaDrift`. `check_schema_drift` defaults `ref` to
    `"HEAD"`, matching the governance class `bin/agent-klabauter-revendor-schema.py
    --list` already declares for these schemas -- there is no pin to name.
    """

    def test_initiative_matches_doe_head(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift, _SCHEMAS_DIR / 'initiative.schema.json', _DOE_REPO
        )

    def test_orientation_cache_matches_doe_head(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift, _SCHEMAS_DIR / 'orientation-cache.schema.json', _DOE_REPO
        )

    def test_roadmap_matches_doe_head(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift, _SCHEMAS_DIR / 'roadmap.schema.json', _DOE_REPO
        )

    def test_run_report_matches_doe_head(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift, _SCHEMAS_DIR / 'run-report.schema.json', _DOE_REPO
        )

    def test_sizing_object_matches_doe_head(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            _check_vendored_against_doe,
            'sizing-object',
            _SCHEMAS_DIR / 'sizing-object.schema.json',
        )

    def test_workstream_event_matches_doe_head(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift, _SCHEMAS_DIR / 'workstream-event.schema.json', _DOE_REPO
        )

    def test_workstream_matches_doe_head(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        _skip_if_probe_unavailable(
            check_schema_drift, _SCHEMAS_DIR / 'workstream.schema.json', _DOE_REPO
        )


class TestAheadPinRegistryRouting:
    """The real consumer of `_QUEUE_SCHEMA_AHEAD_PINS` — routes every entry
    through `check_schema_ahead_of_doe` against the live DoE clone. Trivially
    green while the registry is empty (the healthy resting state), but the
    moment an entry is added it is ACTUALLY exercised, closing the gap
    P1-3 identified: the registry used to be read by nothing, so an added
    entry would silently fail to gate.

    """

    def test_every_ahead_pin_entry_is_routed_and_passes(self) -> None:
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        names = [*_QUEUE_SCHEMA_AHEAD_PINS, *_RESERVED_AGENT_KLABAUTER_FIRST_PINS]
        if not names:
            pytest.skip('ahead-pin registry is empty — the healthy resting state')
        for name in names:
            _check_vendored_against_doe(name, _SCHEMAS_DIR / f'{name}.schema.json')

    @pytest.mark.parametrize('with_hash', [False, True])
    def test_sizing_object_pin_refuses_a_divergence_beyond_permanence(
        self, tmp_path: Path, with_hash: bool
    ) -> None:
        entry = _QUEUE_SCHEMA_AHEAD_PINS.get('sizing-object')
        if entry is None:
            pytest.skip('sizing-object ahead pin retired')
        if _DOE_REPO is None or not _DOE_REPO.exists():
            pytest.skip(f'DoE repo not found at {_DOE_REPO}')
        real = json.loads((_SCHEMAS_DIR / 'sizing-object.schema.json').read_text(encoding='utf-8'))
        real['x-schema-name'] = 'sizing-object-tampered'
        tampered = tmp_path / 'sizing-object.schema.json'
        tampered.write_text(json.dumps(real, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        with pytest.raises(SchemaDriftError):
            check_schema_ahead_of_doe(
                tampered,
                _DOE_REPO,
                doe_ref=entry['doe_ref'],
                reason=entry['reason'],
                provenance=entry['provenance'],
                local_shape_hash=entry['local_shape_hash'] if with_hash else None,
            )


def _ahead_git(repo: Path, *args: str, env: dict | None = None) -> None:
    run_env = _isolated_git_env(repo)
    if env:
        run_env.update(env)
    subprocess.run(
        ['git', '-C', str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        env=run_env,
        **no_console_creationflags(),
    )


class TestCheckSchemaAheadOfDoe:
    """Direct unit coverage for check_schema_ahead_of_doe's four checks, over a
    throwaway tmp_path git repo — same fixture discipline as
    TestAdvisoryLocalDoeVersions above. Closes the "~199 lines with zero
    tests" gap: one test per failure branch plus the green path.

    """

    @pytest.fixture()
    def fake_doe(self, tmp_path: Path):
        if not _which_git():
            pytest.skip("git not available")

        def _make(version: str = "1.0.0", extra: dict | None = None) -> Path:
            repo = tmp_path / f"DoE-fake-{version.replace('.', '_')}"
            schemas = repo / "coordinator" / "schemas"
            schemas.mkdir(parents=True)
            body = {"x-schema-version": version, "title": "widget"}
            if extra:
                body.update(extra)
            (schemas / "widget.schema.json").write_text(
                json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            _ahead_git(repo, "init", "-q")
            _ahead_git(repo, "config", "user.email", "test@example.invalid")
            _ahead_git(repo, "config", "user.name", "ahead-pin test")
            _ahead_git(repo, "add", "-A")
            _ahead_git(repo, "commit", "-q", "-m", f"seed widget schema {version}")

            # Precondition, not a check of the subject: every test in this class
            # asserts what check_schema_ahead_of_doe CONCLUDES, which requires
            # the probe to reach this repo at all. Its single `git rev-parse`
            # is bounded by FOREIGN_REPO_GIT_TIMEOUT_SECONDS, and on a loaded
            # box that spawn alone has been measured past the budget -- which
            # surfaced here as a different arbitrary subset of this class going
            # red each run, every failure a timeout string rather than the
            # STALE/leaf-retention message the test names. Skipping on an
            # unreadable fixture keeps that noise out of the verdict without
            # softening a single assertion about a repo we COULD read.
            unusable = foreign_repo_unusable_reason(repo)
            if unusable is not None:
                pytest.skip(f"fixture repo not probe-readable: {unusable}")
            return repo

        return _make

    def _local(self, tmp_path: Path, version: str = "1.1.0", extra: dict | None = None) -> Path:
        body = {"x-schema-version": version, "title": "widget"}
        if extra:
            body.update(extra)
        local = tmp_path / "widget.schema.json"
        local.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return local

    def test_green_path_ahead_version_passes(self, fake_doe, tmp_path: Path) -> None:
        repo = fake_doe("1.0.0")
        local = self._local(tmp_path, "1.1.0")
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        check_schema_ahead_of_doe(
            local, repo, doe_ref=doe_ref, reason="test", provenance="test",
        )

    def test_stale_ahead_raises_when_doe_moved(self, fake_doe, tmp_path: Path) -> None:
        repo = fake_doe("1.0.0")
        stale_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        # DoE moves after the pin was recorded.
        schemas = repo / "coordinator" / "schemas"
        (schemas / "widget.schema.json").write_text(
            json.dumps({"x-schema-version": "1.1.0", "title": "widget"}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _ahead_git(repo, "add", "-A")
        _ahead_git(repo, "commit", "-q", "-m", "DoE moved")
        local = self._local(tmp_path, "1.1.0")
        with pytest.raises(SchemaDriftError, match="STALE"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=stale_ref, reason="test", provenance="test",
            )

    def test_stale_ahead_raises_when_doe_moved_on_a_different_branch(self, fake_doe, tmp_path: Path) -> None:
        """Prior coverage only moved DoE on the
        SAME branch. Check 1 explicitly resolves against `git log --all`
        (any local ref), not `HEAD`; this exercises that a second branch
        moving the schema is caught too, not just more commits on the
        checked-out one."""
        repo = fake_doe("1.0.0")
        stale_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        _ahead_git(repo, "checkout", "-q", "-b", "other-branch")
        schemas = repo / "coordinator" / "schemas"
        (schemas / "widget.schema.json").write_text(
            json.dumps({"x-schema-version": "1.1.0", "title": "widget"}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _ahead_git(repo, "add", "--", "coordinator/schemas/widget.schema.json")
        # Pinned committer date strictly after the seed commit -- `git log
        # --all` orders by commit date, and two commits landing in the same
        # wall-clock second (routine under fast test execution) makes the
        # "most recent" result ref-declaration-order-dependent rather than
        # deterministic, which would make this assertion flaky.
        _ahead_git(
            repo, "commit", "-q", "-m", "DoE moved on another branch",
            env={"GIT_AUTHOR_DATE": "2030-01-02T00:00:00", "GIT_COMMITTER_DATE": "2030-01-02T00:00:00"},
        )
        # Back on the original branch, which never saw this commit.
        _ahead_git(repo, "checkout", "-q", "-")
        local = self._local(tmp_path, "1.1.0")
        with pytest.raises(SchemaDriftError, match="STALE"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=stale_ref, reason="test", provenance="test",
            )

    def test_leaf_not_retained_raises(self, fake_doe, tmp_path: Path) -> None:
        repo = fake_doe("1.0.0", extra={"applies_to": "state/review-trail/*.json"})
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        # Real divergence, not extension: the leaf value CHANGES, not merely
        # gains a trailing char in a description field — must not pass.
        local = self._local(tmp_path, "1.1.0", extra={"applies_to": "state/review-trail/*.jsonl"})
        with pytest.raises(SchemaDriftError, match="leaf-retention"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=doe_ref, reason="test", provenance="test",
            )

    def test_description_append_is_retained(self, fake_doe, tmp_path: Path) -> None:
        repo = fake_doe("1.0.0", extra={"description": "short"})
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        local = self._local(tmp_path, "1.1.0", extra={"description": "short, extended"})
        check_schema_ahead_of_doe(
            local, repo, doe_ref=doe_ref, reason="test", provenance="test",
        )

    def test_bump_note_append_is_retained(self, fake_doe, tmp_path: Path) -> None:
        """x-bump-note is prose-append, same shape
        as `description`. Pins the regression: the predicate used to check
        only `path[-1] == 'description'`, so an ahead-bump's own bump-note
        append (the exact case the module comment calls out) failed the
        gate on the normal case, not an edge case."""
        repo = fake_doe("1.0.0", extra={"x-bump-note": "added an optional field"})
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        local = self._local(
            tmp_path, "1.1.0",
            extra={"x-bump-note": "added an optional field; also widened an enum"},
        )
        check_schema_ahead_of_doe(
            local, repo, doe_ref=doe_ref, reason="test", provenance="test",
        )

    def test_bump_note_narrowing_still_raises(self, fake_doe, tmp_path: Path) -> None:
        """The prose carve-out is append-only, not free-form rewrite tolerance:
        a bump-note whose text is NOT a superstring of DoE's must still fail."""
        repo = fake_doe("1.0.0", extra={"x-bump-note": "added an optional field"})
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        local = self._local(tmp_path, "1.1.0", extra={"x-bump-note": "renamed a field"})
        with pytest.raises(SchemaDriftError, match="leaf-retention"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=doe_ref, reason="test", provenance="test",
            )

    def test_exempt_paths_kwarg_honors_caller_supplied_exemption(self, fake_doe, tmp_path: Path) -> None:
        """`exempt_paths` had no direct-call
        coverage; the registry-routing test never exercises a non-default
        value. Proves a caller-supplied path is actually excluded from the
        retention check, not merely unioned by inspection."""
        repo = fake_doe("1.0.0", extra={"applies_to": "state/review-trail/*.json"})
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        local = self._local(tmp_path, "1.1.0", extra={"applies_to": "state/review-trail/*.jsonl"})
        with pytest.raises(SchemaDriftError, match="leaf-retention"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=doe_ref, reason="test", provenance="test",
            )
        # Same divergent leaf, now exempted per-call -- must pass.
        check_schema_ahead_of_doe(
            local, repo, doe_ref=doe_ref, reason="test", provenance="test",
            exempt_paths=frozenset({("applies_to",)}),
        )

    def test_version_not_strictly_greater_raises(self, fake_doe, tmp_path: Path) -> None:
        repo = fake_doe("1.1.0")
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        local = self._local(tmp_path, "1.1.0")
        with pytest.raises(SchemaDriftError, match="strictly greater"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=doe_ref, reason="test", provenance="test",
            )

    def test_dirty_doe_worktree_refuses_rather_than_passes(self, fake_doe, tmp_path: Path) -> None:
        repo = fake_doe("1.0.0")
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        # Uncommitted edit on the DoE side — must be refused, not read as "unmoved".
        (repo / "coordinator" / "schemas" / "widget.schema.json").write_text(
            json.dumps({"x-schema-version": "1.0.0", "title": "widget (dirty)"}, indent=2) + "\n",
            encoding="utf-8",
        )
        local = self._local(tmp_path, "1.1.0")
        with pytest.raises(SchemaDriftError, match="uncommitted"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=doe_ref, reason="test", provenance="test",
            )

    def test_local_shape_hash_mismatch_raises(self, fake_doe, tmp_path: Path) -> None:
        repo = fake_doe("1.0.0")
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        local = self._local(tmp_path, "1.1.0")
        with pytest.raises(SchemaDriftError, match="tamper-pin"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=doe_ref, reason="test", provenance="test",
                local_shape_hash="0" * 64,
            )

    def test_local_shape_hash_match_passes(self, fake_doe, tmp_path: Path) -> None:
        from coordinator_core.frontmatter.schema_validate import _local_shape_hash

        repo = fake_doe("1.0.0")
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        local = self._local(tmp_path, "1.1.0")
        expected = _local_shape_hash(local.read_text(encoding="utf-8"))
        check_schema_ahead_of_doe(
            local, repo, doe_ref=doe_ref, reason="test", provenance="test",
            local_shape_hash=expected,
        )

    def test_unparseable_semver_fails_closed(self, fake_doe, tmp_path: Path) -> None:
        repo = fake_doe("1.0.0")
        doe_ref = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True, env=_isolated_git_env(repo),
            **no_console_creationflags(),
        ).stdout.strip()
        local = self._local(tmp_path, "not-a-version")
        with pytest.raises(SchemaDriftError, match="could not compare"):
            check_schema_ahead_of_doe(
                local, repo, doe_ref=doe_ref, reason="test", provenance="test",
            )


class TestParseSemverTuple:
    """Direct unit coverage for _parse_semver_tuple, the ahead-pin's version
    comparator. Review: eng-director P1-3 (was untested)."""

    def test_well_formed_triple(self) -> None:
        assert _parse_semver_tuple("1.2.3") == (1, 2, 3)

    def test_garbage_returns_none(self) -> None:
        assert _parse_semver_tuple("not-a-version") is None

    def test_empty_string_returns_none(self) -> None:
        assert _parse_semver_tuple("") is None


# ---------------------------------------------------------------------------
# Round-trip: primitives mutation → YAML parse → validate_frontmatter
#
# These tests exercise the post-mutation validation path that handoff.transition
# uses. They build realistic handoff documents, mutate them via primitives, then
# re-parse to a dict and validate with validate_frontmatter.
# ---------------------------------------------------------------------------

def _parse_fm_text_to_dict(fm_text: str) -> dict:
    """Parse frontmatter YAML text into a dict using PyYAML safe_load."""
    return yaml.safe_load(fm_text) or {}


class TestRoundTripValidation:
    def _make_handoff_doc(self, **fields) -> str:
        """Build a minimal handoff document string."""
        fm_lines = []
        for key, value in fields.items():
            if isinstance(value, bool):
                fm_lines.append(f'{key}: {str(value).lower()}')
            elif value is None:
                fm_lines.append(f'{key}: null')
            elif isinstance(value, list):
                if not value:
                    fm_lines.append(f'{key}: []')
                else:
                    fm_lines.append(f'{key}:')
                    for item in value:
                        # Quote items via serialize_yaml_scalar so
                        # structural chars (:, #, {, etc.) don't produce malformed YAML.
                        fm_lines.append(f'  - {serialize_yaml_scalar(str(item))}')
            else:
                fm_lines.append(f'{key}: {value}')
        fm_text = '\n'.join(fm_lines) + '\n'
        return f'---\n{fm_text}---\n# Body\n'

    def test_valid_handoff_after_claim_transition(self) -> None:
        """Simulate the claim transition: status→claimed, insert claimed_at + claimed_by."""
        doc = self._make_handoff_doc(
            title='Test handoff',
            created='2026-07-05',
            branch='work/test/2026-07-05',
            status='open',
            predecessor='state/handoffs/2026-07-04.md',
            kind='session-handoff',
            category='infra',
            summary='A short valid summary for this test handoff',
            deployment_state='ready_to_fire',
            pickup_ready=True,
        )
        split = split_frontmatter(doc)
        assert split is not None

        fm = split.fm_text
        fm = replace_fm_field(fm, 'status', 'claimed')
        fm = replace_fm_field(fm, 'deployment_state', 'in_flight')
        fm = insert_fm_field(fm, 'claimed_at', '2026-07-05', after_key='deployment_state')
        fm = insert_fm_field(fm, 'claimed_by', 'sess-abc123', after_key='claimed_at')

        rebuilt = rebuild(split, fm)
        out = split_frontmatter(rebuilt)
        assert out is not None

        fm_dict = _parse_fm_text_to_dict(out.fm_text)
        errors = validate_frontmatter(fm_dict, _HANDOFF_SCHEMA)
        assert errors == [], f'Unexpected errors after claim transition: {errors}'

    def test_over_140_char_summary_fails_post_mutation(self) -> None:
        """The canonical post-mutation gate: summary exceeds 140 chars → rejected."""
        long_summary = 'A' * 141  # 141 chars — just over the limit
        doc = self._make_handoff_doc(
            title='Test',
            created='2026-07-05',
            branch='work/test/2026-07-05',
            status='open',
            predecessor='state/handoffs/prev.md',
            kind='session-handoff',
            category='infra',
            summary=long_summary,
        )
        split = split_frontmatter(doc)
        assert split is not None
        fm_dict = _parse_fm_text_to_dict(split.fm_text)
        errors = validate_frontmatter(fm_dict, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'summary' and '141' in e['error'] for e in errors)

    def test_exactly_140_char_summary_passes_post_mutation(self) -> None:
        """Summary of exactly 140 chars is the boundary — must pass."""
        exact_summary = 'B' * 140
        doc = self._make_handoff_doc(
            title='Test',
            created='2026-07-05',
            branch='work/test/2026-07-05',
            status='open',
            predecessor='state/handoffs/prev.md',
            kind='session-handoff',
            category='infra',
            summary=exact_summary,
        )
        split = split_frontmatter(doc)
        assert split is not None
        fm_dict = _parse_fm_text_to_dict(split.fm_text)
        errors = validate_frontmatter(fm_dict, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'summary' for e in errors)

    def test_insert_category_then_validate(self) -> None:
        """Simulate the normalize flow: insert category field, then validate."""
        doc = self._make_handoff_doc(
            title='Test handoff',
            created='2026-07-05',
            branch='work/test/2026-07-05',
            status='open',
            predecessor='state/handoffs/prev.md',
            kind='session-handoff',
            summary='Short summary',
        )
        split = split_frontmatter(doc)
        assert split is not None

        fm = split.fm_text
        # Simulate normalize inserting category
        if read_fm_field(fm, 'category') is None:
            fm = insert_fm_field(fm, 'category', 'infra')

        rebuilt = rebuild(split, fm)
        out = split_frontmatter(rebuilt)
        fm_dict = _parse_fm_text_to_dict(out.fm_text)

        errors = validate_frontmatter(fm_dict, _HANDOFF_SCHEMA)
        assert errors == [], f'Unexpected errors after normalize insert: {errors}'

    def test_missing_category_after_mutation_caught(self) -> None:
        """If category is never inserted (missing on post-cutoff doc), validator catches it."""
        doc = self._make_handoff_doc(
            title='Test',
            created='2026-07-05',
            branch='work/test/2026-07-05',
            status='open',
            predecessor='state/handoffs/prev.md',
            kind='session-handoff',
            summary='Short summary',
            # category intentionally absent
        )
        split = split_frontmatter(doc)
        fm_dict = _parse_fm_text_to_dict(split.fm_text)
        errors = validate_frontmatter(fm_dict, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'category' for e in errors)

    def test_archived_handoff_round_trip_no_cross_field_errors(self) -> None:
        """Archived handoff with deployment_state=awaiting_gate: no cross-field errors."""
        doc = self._make_handoff_doc(
            title='Archived',
            created='2026-07-05',
            branch='work/test/2026-07-05',
            status='claimed',
            predecessor='state/handoffs/prev.md',
            deployment_state='awaiting_gate',  # no gate_dependency — would fail active schema
        )
        split = split_frontmatter(doc)
        fm_dict = _parse_fm_text_to_dict(split.fm_text)
        errors = validate_frontmatter(fm_dict, _HANDOFF_ARCHIVED_SCHEMA)
        assert not any(e['field'] == 'gate_dependency' for e in errors)


# ---------------------------------------------------------------------------
# Memo cross-field rules — validate_memo_cross_fields
#
# Port of CROSS_FIELD_RULES['cross-repo-memo'] from coordinator-content-repo coordinator/bin/lib/schema.js:1332-1522.
# ---------------------------------------------------------------------------


def _valid_memo(**overrides) -> dict:
    """Minimal valid post-cutoff memo dict (all cross-field rules fire)."""
    base = {
        'title': 'Test memo',
        'created': '2026-06-01',
        'status': 'open',
        'from': 'test-em',
    }
    base.update(overrides)
    return base


class TestMemoValidatorHappyPath:
    def test_minimal_open_memo_valid(self) -> None:
        errors = validate_memo_cross_fields(_valid_memo())
        assert errors == []

    def test_in_progress_with_picked_up_by_valid(self) -> None:
        fm = _valid_memo(status='in_progress', picked_up_by='sess-abc123')
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_actioned_decision_accepted_with_path_realized_by_valid(self) -> None:
        fm = _valid_memo(status='actioned', decision='accepted', realized_by='docs/plans/2026-06-01-foo.md')
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_actioned_decision_accepted_with_inline_realized_by_valid(self) -> None:
        fm = _valid_memo(status='actioned', decision='accepted', realized_by='inline')
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_actioned_decision_accepted_with_sha_realized_by_valid(self) -> None:
        fm = _valid_memo(status='actioned', decision='accepted', realized_by='abc1234')
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_actioned_decision_declined_no_realized_by_valid(self) -> None:
        """decision=declined is exempt from realized_by requirement."""
        fm = _valid_memo(status='actioned', decision='declined')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'realized_by' for e in errors)

    def test_kind_absent_valid(self) -> None:
        fm = _valid_memo()
        assert 'kind' not in fm
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_kind_null_valid(self) -> None:
        fm = _valid_memo(kind=None)
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'kind' for e in errors)

    def test_kind_fyi_valid(self) -> None:
        fm = _valid_memo(kind='fyi')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'kind' for e in errors)

    def test_summary_at_cap_valid(self) -> None:
        fm = _valid_memo(summary='x' * 120)
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'summary' for e in errors)

    def test_central_only_with_to_valid(self) -> None:
        fm = _valid_memo(delivery_mode='central-only', to='doe-em')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'to' for e in errors)


class TestMemoGrandfatherSkip:
    """Pre-cutoff memos (created < 2026-05-22) skip ALL cross-field checks."""

    def test_pre_cutoff_skip_returns_no_errors(self) -> None:
        """A memo with created < 2026-05-22 passes validation regardless of fields."""
        fm = {
            'created': '2026-05-01',
            'status': 'in_progress',
            # No picked_up_by — would fail for post-cutoff in_progress
        }
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_pre_cutoff_exact_boundary_skips(self) -> None:
        """created = 2026-05-21 (one day before cutoff) is still grandfathered."""
        fm = {
            'created': '2026-05-21',
            'status': 'actioned',
            'decision': 'accepted',
            # No realized_by — would fail for post-cutoff
        }
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_post_cutoff_exact_boundary_does_not_skip(self) -> None:
        """created = 2026-05-22 is NOT grandfathered — rules apply."""
        fm = {
            'created': '2026-05-22',
            'status': 'in_progress',
            # No picked_up_by — must fail
        }
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'picked_up_by' for e in errors)

    def test_no_created_field_does_not_skip(self) -> None:
        """Absent created field: grandfather rule returns None (no skip), rules apply."""
        fm = {
            'status': 'in_progress',
            # No created, no picked_up_by
        }
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'picked_up_by' for e in errors)


class TestMemoBareDateCoercion:
    """PyYAML safe_load coerces bare 'created: 2026-05-22' to datetime.date.

    The validator must coerce before comparing strings — a date < str raises TypeError.
    """

    def test_bare_date_created_coerced_post_cutoff(self) -> None:
        """datetime.date created value is coerced to ISO string before comparison."""
        fm = {
            'created': datetime.date(2026, 6, 1),  # PyYAML would yield this from bare date
            'status': 'in_progress',
            # No picked_up_by — should fail (post-cutoff, rules apply after coercion)
        }
        # Must not raise TypeError — coercion handles datetime.date < str comparison
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'picked_up_by' for e in errors)

    def test_bare_date_created_coerced_pre_cutoff_skips(self) -> None:
        """datetime.date pre-cutoff value is coerced then grandfather fires → skip."""
        fm = {
            'created': datetime.date(2026, 5, 1),  # pre-cutoff as datetime.date
            'status': 'in_progress',
        }
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_datetime_created_coerced(self) -> None:
        """datetime.datetime created value is coerced to ISO string (handles TZ-naive)."""
        fm = {
            'created': datetime.datetime(2026, 6, 1, 12, 0, 0),
            'status': 'open',
        }
        errors = validate_memo_cross_fields(fm)
        assert errors == []


class TestMemoRuleInProgressNeedsPickedUpBy:
    def test_in_progress_without_picked_up_by_fails(self) -> None:
        fm = _valid_memo(status='in_progress')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'picked_up_by' and 'in_progress' in e['error'] for e in errors)

    def test_in_progress_with_empty_picked_up_by_fails(self) -> None:
        fm = _valid_memo(status='in_progress', picked_up_by='   ')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'picked_up_by' for e in errors)

    def test_open_status_no_picked_up_by_ok(self) -> None:
        fm = _valid_memo(status='open')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'picked_up_by' for e in errors)


class TestMemoRuleActionedRequiresRealizedBy:
    def test_actioned_accepted_missing_realized_by_fails(self) -> None:
        fm = _valid_memo(status='actioned', decision='accepted')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'realized_by' and 'required' in e['error'] for e in errors)

    def test_actioned_partial_missing_realized_by_fails(self) -> None:
        fm = _valid_memo(status='actioned', decision='partial')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'realized_by' and 'required' in e['error'] for e in errors)

    def test_actioned_accepted_malformed_realized_by_fails(self) -> None:
        fm = _valid_memo(status='actioned', decision='accepted', realized_by='bareword')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'realized_by' and 'malformed' in e['error'] for e in errors)

    def test_actioned_accepted_sha_realized_by_valid(self) -> None:
        """7-char hex SHA is well-formed."""
        fm = _valid_memo(status='actioned', decision='accepted', realized_by='abc1234')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'realized_by' for e in errors)

    def test_actioned_accepted_long_sha_valid(self) -> None:
        """40-char hex SHA (full git SHA) is well-formed."""
        fm = _valid_memo(status='actioned', decision='accepted', realized_by='a' * 40)
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'realized_by' for e in errors)

    def test_actioned_accepted_uppercase_hex_sha_valid(self) -> None:
        """Uppercase hex SHA is well-formed (case-insensitive per oracle F1 review note)."""
        fm = _valid_memo(status='actioned', decision='accepted', realized_by='ABC1234')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'realized_by' for e in errors)

    def test_actioned_fyi_no_decision_no_realized_by_ok(self) -> None:
        """decision=fyi (absent from accepted/partial) — realized_by not required."""
        fm = _valid_memo(status='actioned', decision='fyi')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'realized_by' for e in errors)


class TestMemoRuleActionTakenRequiresCompanions:
    def test_action_taken_missing_both_fails(self) -> None:
        # Assert both missing companion field names are named
        # in the error field, so a regression that flags only one of them still fails.
        fm = _valid_memo(status='action_taken')
        errors = validate_memo_cross_fields(fm)
        assert any('action_taken_at' in e['field'] for e in errors)
        assert any('decision' in e['field'] for e in errors)

    def test_action_taken_missing_action_taken_at_fails(self) -> None:
        fm = _valid_memo(status='action_taken', decision='accepted')
        errors = validate_memo_cross_fields(fm)
        assert any('action_taken_at' in e['field'] for e in errors)

    def test_action_taken_missing_decision_fails(self) -> None:
        fm = _valid_memo(status='action_taken', action_taken_at='2026-06-01T10:00:00Z')
        errors = validate_memo_cross_fields(fm)
        assert any('decision' in e['field'] for e in errors)

    def test_action_taken_complete_ok(self) -> None:
        fm = _valid_memo(
            status='action_taken',
            action_taken_at='2026-06-01T10:00:00Z',
            decision='accepted',
        )
        errors = validate_memo_cross_fields(fm)
        assert not any('action_taken_at' in e['field'] or 'decision' in e['field'] for e in errors)


class TestMemoRuleClosedRequiresCompanions:
    def test_closed_missing_all_fails(self) -> None:
        # Assert all three missing companion field names are
        # named in the errors, so a regression flagging only one or the wrong field fails.
        fm = _valid_memo(status='closed')
        errors = validate_memo_cross_fields(fm)
        assert any('closed_at' in e['field'] for e in errors)
        assert any('action_taken_at' in e['field'] for e in errors)
        assert any('decision' in e['field'] for e in errors)

    def test_closed_complete_ok(self) -> None:
        fm = _valid_memo(
            status='closed',
            closed_at='2026-06-02T10:00:00Z',
            action_taken_at='2026-06-01T10:00:00Z',
            decision='accepted',
        )
        errors = validate_memo_cross_fields(fm)
        assert not any('closed_at' in e['field'] or 'action_taken_at' in e['field'] for e in errors)


class TestMemoRuleSupersededRequiresSupersededBy:
    def test_superseded_without_superseded_by_fails(self) -> None:
        fm = _valid_memo(status='superseded')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'superseded_by' for e in errors)

    def test_superseded_with_superseded_by_ok(self) -> None:
        fm = _valid_memo(status='superseded', superseded_by='cross-repo/inbox/2026-06-01-new.md')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'superseded_by' for e in errors)


class TestMemoRuleCentralOnlyRequiresTo:
    def test_central_only_without_to_fails(self) -> None:
        fm = _valid_memo(delivery_mode='central-only')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'to' and 'central-only' in e['error'] for e in errors)

    def test_central_only_with_empty_to_fails(self) -> None:
        fm = _valid_memo(delivery_mode='central-only', to='')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'to' for e in errors)

    def test_other_delivery_mode_no_to_ok(self) -> None:
        fm = _valid_memo(delivery_mode='routed')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'to' for e in errors)

    def test_absent_delivery_mode_no_to_ok(self) -> None:
        fm = _valid_memo()
        assert 'delivery_mode' not in fm
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'to' for e in errors)


class TestMemoRuleSummaryLengthCap:
    def test_summary_at_240_chars_valid(self) -> None:
        fm = _valid_memo(summary='x' * 240)
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'summary' for e in errors)

    def test_summary_at_241_chars_fails(self) -> None:
        fm = _valid_memo(summary='x' * 241)
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'summary' and '240' in e['error'] for e in errors)

    def test_summary_absent_ok(self) -> None:
        fm = _valid_memo()
        assert 'summary' not in fm
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'summary' for e in errors)


class TestMemoRuleKindEnum:
    def test_valid_kind_ask(self) -> None:
        fm = _valid_memo(kind='ask')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'kind' for e in errors)

    def test_valid_kind_consult(self) -> None:
        fm = _valid_memo(kind='consult')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'kind' for e in errors)

    def test_valid_kind_fyi(self) -> None:
        fm = _valid_memo(kind='fyi')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'kind' for e in errors)

    def test_valid_kind_proposal(self) -> None:
        fm = _valid_memo(kind='proposal')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'kind' for e in errors)

    def test_valid_kind_bug(self) -> None:
        # 'bug' was added to _memo_compose
        # and _outbox_frontmatter_rules but not here; a memo drafted with
        # --kind bug passed the sender and was then rejected by this validator.
        fm = _valid_memo(kind='bug')
        errors = validate_memo_cross_fields(fm)
        assert not any(e['field'] == 'kind' for e in errors)

    def test_invalid_kind_ack_fails(self) -> None:
        """'ack' is NOT a valid kind — acknowledgement is receipt-state."""
        fm = _valid_memo(kind='ack')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'kind' and 'ack' in e['error'] for e in errors)

    def test_invalid_kind_arbitrary_fails(self) -> None:
        fm = _valid_memo(kind='unknown-kind')
        errors = validate_memo_cross_fields(fm)
        assert any(e['field'] == 'kind' for e in errors)


class TestMemoRuleDispositionSupersededRequiresCompanions:
    """disposition_superseded=true requires superseding_note/superseding_realized_by/
    superseded_at + status already actioned/superseded — the append-only
    supersede-disposition mechanism's presence-triggered completeness gate."""

    def test_absent_disposition_superseded_ok(self) -> None:
        fm = _valid_memo(status='actioned', decision='accepted', realized_by='inline')
        errors = validate_memo_cross_fields(fm)
        assert not any('superseding' in e['field'] or 'superseded_at' in e['field'] for e in errors)

    def test_disposition_superseded_missing_all_companions_fails(self) -> None:
        fm = _valid_memo(
            status='actioned', decision='accepted', realized_by='inline',
            disposition_superseded=True,
        )
        errors = validate_memo_cross_fields(fm)
        assert any('superseding_note' in e['field'] for e in errors)
        assert any('superseding_realized_by' in e['field'] for e in errors)
        assert any('superseded_at' in e['field'] for e in errors)

    def test_disposition_superseded_complete_ok(self) -> None:
        fm = _valid_memo(
            status='actioned', decision='accepted', realized_by='inline',
            disposition_superseded=True,
            superseding_note='deny removed rather than re-messaged',
            superseding_realized_by='5fcece54e172',
            superseded_at='2026-08-12T16:00:00Z',
        )
        errors = validate_memo_cross_fields(fm)
        assert errors == []

    def test_disposition_superseded_true_but_status_open_fails(self) -> None:
        """Can't supersede a disposition that was never made."""
        fm = _valid_memo(
            status='open',
            disposition_superseded=True,
            superseding_note='n',
            superseding_realized_by='r',
            superseded_at='2026-08-12T16:00:00Z',
        )
        errors = validate_memo_cross_fields(fm)
        assert any('status' in e['field'] for e in errors)

    def test_disposition_superseded_falsy_ok_even_without_companions(self) -> None:
        fm = _valid_memo(status='open', disposition_superseded=False)
        errors = validate_memo_cross_fields(fm)
        assert not any('superseding' in e['field'] for e in errors)


# parse_yaml() (the legacy-dialect
# YAML *parser*, distinct from _validate_legacy_field/_validate_legacy_yaml_frontmatter
# below which exercise the field *validator* against hand-built dicts) lost its ONLY
# standalone coverage when TestLegacyYamlDataLayerGoldenDifferential's node-oracle
# comparison was deleted in D1. Per the plan guardrail ("if a parity test is the
# port's ONLY standalone coverage, rewrite as pure-Python rather than delete"), this
# rewrites the two fixture cases as direct pure-Python assertions against a committed
# expected dict (seeded one-time from the retired node-oracle golden,
# schema_validate_node_oracle/parse_yaml_fixture_*.json at 480ad8f8^), dropping only
# the node comparison — coverage of parse_yaml() itself is preserved.
class TestParseYamlLegacyDialect:
    """Pure-Python coverage of parse_yaml() over the two committed legacy-YAML
    fixtures (nested mapping + inline `[a, b]` list; `>` block scalar interleaved
    with comments) — the two highest-complexity constructs the retired node-oracle
    differential used to exercise."""

    _LEGACY_YAML_FIXTURES_DIR = Path(__file__).parent / 'fixtures' / 'legacy_yaml_schemas'

    def test_parse_yaml_bug_backlog_nested_mapping_and_inline_list(self) -> None:
        text = (self._LEGACY_YAML_FIXTURES_DIR / 'bug-backlog.yaml').read_text(encoding='utf-8')
        expected = {
            'schema': 'bug-backlog',
            'applies_to': 'state/bug-backlog/*.yaml',
            'match_mode': 'whole-document-yaml',
            'required': {
                'created': 'iso-date',
                'title': 'string',
                'body': 'string',
                'status': {'type': 'enum', 'values': ['open', 'closed', 'deferred', 'wontfix']},
                'surface': 'string',
                'severity': {'type': 'enum', 'values': ['P0', 'P1', 'P2', 'P3']},
            },
            'optional': {
                'from_repo': 'string',
                'proposed_action': 'string',
                'closed_at': 'iso-date',
                'closed_by': 'string',
                'tags': 'list-of-string',
                'evidence': 'string',
                'repro_steps': 'string',
                'environment': 'string',
                'why_blocked': 'string',
                'initiative': {'type': 'string-or-null'},
                'system': {
                    'created_by_session': 'string',
                    'created_by_agent': 'string',
                    'linked_sessions': 'list-of-string',
                    'linked_commits': 'list-of-string',
                    'provenance_completeness': {'type': 'enum', 'values': ['complete', 'unknown']},
                },
            },
        }
        assert parse_yaml(text) == expected

    def test_parse_yaml_review_findings_block_scalar_with_comments(self) -> None:
        text = (self._LEGACY_YAML_FIXTURES_DIR / 'review-findings.yaml').read_text(encoding='utf-8')
        expected = {
            'schema': 'review-findings',
            'applies_to': 'state/review-trail/findings/*.md',
            'match_mode': 'no-frontmatter',
            'description': (
                'Pre-scaffolded code-reviewer self-persist findings sidecar. Each file is scoped to one\n'
                'code-reviewer dispatch (one review slice). The reviewer scaffolds its own sidecar here,\n'
                'replaces the FINDINGS sentinel with its full findings body via a single Edit, then returns\n'
                'a path pointer to the EM. The EM never absorbs the findings body into its own context.\n'
                'Kept in a dedicated findings/ subdir to preserve the json-only state/review-trail/ root.\n'
                'Spec backlink: cross-repo/inbox/2026-07-01-reviewer-selfpersist-confinement-redirect.md'
            ),
        }
        assert parse_yaml(text) == expected

    # Spec backlink: cross-repo/inbox/2026-08-06-coordinator-content-repo-em-sizing-advisory-latch-
    # all-three-taken.md — coordinator-content-repo-em reported the advisory inventing property names
    # off a sizing-object that parses clean under yaml.safe_load. A block scalar opened
    # ON a list item's dash line had its body parsed as a sibling mapping, so any colon
    # in the body minted a key. Negative-spec: the body is a scalar, never a mapping —
    # a colon inside it is content, not a key separator.
    def test_block_scalar_on_dash_line_keeps_its_body_and_invents_no_keys(self) -> None:
        text = (
            'probes:\n'
            '  - rationale: >-\n'
            '      The ask reverses a prior\n'
            '      decision in three places (plan/SKILL.md, hook): each re-derives it.\n'
            '    route: plan\n'
        )
        parsed = parse_yaml(text)
        item = parsed['probes'][0]
        assert list(item.keys()) == ['rationale', 'route']
        assert item['route'] == 'plan'
        assert 'each re-derives it.' in item['rationale']

    def test_literal_block_on_dash_line_preserves_blank_line_paragraphs(self) -> None:
        text = (
            'probes:\n'
            '  - body: |\n'
            '      para one\n'
            '\n'
            '      para two: here\n'
            '    route: plan\n'
        )
        item = parse_yaml(text)['probes'][0]
        assert list(item.keys()) == ['body', 'route']
        assert item['body'] == 'para one\n\npara two: here'

    # Regression: a top-level (unindented) block sequence of mappings — e.g.
    # `carried_items:` in coordinator/schemas/handoff.schema.json — was returned
    # as the bare list itself, discarding every scalar key already parsed
    # (including ones AFTER the sequence). parse_frontmatter then saw a list,
    # not a dict, and reported every required field as missing on a valid file.
    def test_unindented_block_sequence_of_mappings_as_last_key(self) -> None:
        text = 'title: x\ncarried_items:\n- carry_id: a\n  disposition: carried\n'
        assert parse_yaml(text) == {
            'title': 'x',
            'carried_items': [{'carry_id': 'a', 'disposition': 'carried'}],
        }

    def test_unindented_block_sequence_of_mappings_as_middle_key(self) -> None:
        text = 'title: x\ncarried_items:\n- carry_id: a\n  disposition: carried\nsummary: y\n'
        assert parse_yaml(text) == {
            'title': 'x',
            'carried_items': [{'carry_id': 'a', 'disposition': 'carried'}],
            'summary': 'y',
        }

    def test_unindented_block_sequence_of_scalars(self) -> None:
        text = 'scope:\n- a\n- b\ntitle: y\n'
        assert parse_yaml(text) == {'scope': ['a', 'b'], 'title': 'y'}

    def test_indented_block_sequence_of_scalars_still_works(self) -> None:
        text = 'scope:\n  - a\n  - b\ntitle: y\n'
        assert parse_yaml(text) == {'scope': ['a', 'b'], 'title': 'y'}

    def test_flow_mapping_value_reads_as_the_mapping_pyyaml_reads(self) -> None:
        text = 'divergence: {"diverged": false}\nroutes: { CLOSE: 3, ESCALATE: 13 }\ntitle: y\n'
        assert parse_yaml(text) == yaml.safe_load(text)

    def test_flow_mapping_pyyaml_rejects_stays_the_scalar_string(self) -> None:
        text = 'verdicts: {a: b: c}\ntitle: y\n'
        assert parse_yaml(text) == {'verdicts': '{a: b: c}', 'title': 'y'}

    def test_flow_mapping_nested_date_keeps_string_leniency(self) -> None:
        assert parse_yaml('when: {at: 2026-08-14}\n') == {'when': {'at': '2026-08-14'}}

    def test_run_report_flow_mapping_divergence_is_not_a_type_error(self) -> None:
        schema = {
            'type': 'object',
            'properties': {
                'divergence': {
                    'type': 'object',
                    'properties': {'diverged': {'type': 'boolean'}},
                },
            },
        }
        fm = parse_frontmatter('---\ndivergence: {"diverged": false}\n---\n\nbody\n')['frontmatter']
        assert fm == {'divergence': {'diverged': False}}
        assert _validate_json_schema_node(fm, schema, schema) == []

    def test_nested_mapping_with_unindented_sequence_value(self) -> None:
        text = 'outer:\n  inner_seq:\n  - a\n  - b\ntitle: y\n'
        assert parse_yaml(text) == {'outer': {'inner_seq': ['a', 'b']}, 'title': 'y'}

    def test_real_handoff_carried_items_round_trips_with_scalar_keys_intact(self) -> None:
        fixture = Path(__file__).parent / 'fixtures' / 'legacy-dialect-carried-items-handoff.md'
        fm = parse_frontmatter(fixture.read_text(encoding='utf-8'))['frontmatter']
        assert isinstance(fm, dict)
        assert fm['title']
        assert fm['status']
        assert isinstance(fm['carried_items'], list)
        assert fm['carried_items'][0]['carry_id'] == 'cf-all-families-residual-invariant-3a91c4'


class TestDescribeBehavioralCases:
    """Two behavioral cases pinned by DoE's own consult, independent of the node
    oracle: an empty optional list must be [] (not a missing key), and a schema
    with no applies_to must yield None (not a KeyError, not an absent key)."""

    def test_zero_optional_fields_is_empty_list_not_missing_key(self) -> None:
        # review-findings.schema.json v2.1.0 added the optional `reviewed_range`
        # array (2026-08-13 re-vendor), and v3.2.0 added `reviewed_targets`
        # (2026-08-14 re-vendor, DoE 359e41da5 — the non-committed review-target
        # attestation, a SIBLING field deliberately rather than a union inside
        # `reviewed_range`, so the pattern that must keep rejecting `..HEAD` and
        # the one that must accept `uncommitted:` are not one edit apart). Every
        # other declared property is still `required`. v3.3.0 added the five-key
        # Kira/review-integrator terminal-stamp set (`integrated_from`,
        # `rebuild_recommended`, `rebuild_rationale`, `rebuild_scope`,
        # `findings_count`) on the 2026-08-30 re-vendor.
        #
        # This list is asserted by equality on purpose: it is the behavioural pin
        # DoE's consult asked for — an empty optional list must be [], not a
        # missing key — so it has to notice a NEW optional field arriving, not
        # just an emptied one. Extend it on a deliberate re-vendor; never relax
        # it to a subset check, which would stop it noticing anything.
        result = describe('review-findings')
        assert 'optional' in result
        assert result['optional'] == [
            'reviewed_range',
            'reviewed_targets',
            'integrated_from',
            'findings_ledger',
            'rebuild_recommended',
            'rebuild_rationale',
            'rebuild_scope',
            'findings_count',
        ]

    def test_no_applies_to_returns_none_not_missing_key(self) -> None:
        # percolate-store.schema.json declares no applies_to glob.
        result = describe('percolate-store')
        assert 'applies_to' in result
        assert result['applies_to'] is None

    def test_unknown_schema_name_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match='unknown schema'):
            describe('does-not-exist')


# =============================================================================
# validate() — T4d-g1b native replacement for `node schema-cli.js --validate`.
# =============================================================================


def _valid_bug_backlog_fields(**overrides) -> dict:
    base = {
        'created': '2026-07-05',
        'title': 'Test bug',
        'body': 'A description of the bug.',
        'status': 'open',
        'surface': 'coordinator_core',
        'severity': 'P2',
    }
    base.update(overrides)
    return base


def _valid_improvement_queue_fields(**overrides) -> dict:
    base = {
        'created': '2026-07-05',
        'title': 'Test improvement',
        'body': 'A description of the improvement.',
        'status': 'open',
        'surface': 'coordinator_core',
        'proposed_action': 'Do the thing.',
        'from_repo': 'agent-klabauter',
        'change_kind': 'doc-edit',
    }
    base.update(overrides)
    return base


class TestValidateJsonSchemaBackedDispatch:
    """validate() against a JSON-Schema-backed vendored queue schema (all 8 queue
    schemas + handoff/percolate-store are this kind)."""

    def test_valid_fields_ok(self) -> None:
        result = validate('bug-backlog', _valid_bug_backlog_fields())
        assert result == {'ok': True}

    def test_missing_required_field_rejected(self) -> None:
        fields = _valid_bug_backlog_fields()
        del fields['severity']
        result = validate('bug-backlog', fields)
        assert result['ok'] is False
        assert any(
            e['field'] == 'severity' and e['error'] == 'required field missing'
            for e in result['errors']
        )

    def test_invalid_enum_value_rejected(self) -> None:
        result = validate('bug-backlog', _valid_bug_backlog_fields(severity='P9'))
        assert result['ok'] is False
        assert any(e['field'] == 'severity' for e in result['errors'])

    def test_unknown_schema_name_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match='unknown schema'):
            validate('does-not-exist', {})

    def test_valid_improvement_queue_fields_ok(self) -> None:
        result = validate('improvement-queue', _valid_improvement_queue_fields())
        assert result == {'ok': True}

    def test_improvement_queue_invalid_change_kind_rejected(self) -> None:
        result = validate(
            'improvement-queue', _valid_improvement_queue_fields(change_kind='not-a-kind')
        )
        assert result['ok'] is False
        assert any(e['field'] == 'change_kind' for e in result['errors'])


class TestValidateEnumErrorShapeParity:
    """Named per task spec: a field value VALID per JSON-Schema `type` but that FAILS
    an `enum` constraint must produce the full {field, error, hint} error dict shape,
    not merely a boolean reject — DoE's queue ops consume the shape, so shape drift
    is silent breakage."""

    def test_type_valid_enum_invalid_produces_full_error_dict_shape(self) -> None:
        # 'not-a-real-status' is a well-typed string (passes `type: string`) but is
        # not a member of status's enum — isolates the enum branch from the type branch.
        result = validate('bug-backlog', _valid_bug_backlog_fields(status='not-a-real-status'))
        assert result['ok'] is False
        status_errors = [e for e in result['errors'] if e['field'] == 'status']
        assert len(status_errors) == 1, f'expected exactly one status error, got {result["errors"]!r}'
        err = status_errors[0]
        assert set(err.keys()) == {'field', 'error', 'hint'}
        assert err['field'] == 'status'
        assert 'invalid enum value' in err['error']
        assert 'not-a-real-status' in err['error']
        assert isinstance(err['hint'], str) and err['hint'] != ''


class TestJsonSchemaNodeEnumHintParity:
    """cross-repo/archive/2026-07-23-claude-central-em-validate-frontmatter-obj-enum-hint-parity.md:
    the JSON-Schema-node enum branch (_validate_json_schema_node) omitted the trailing
    period and the _suggest_near_miss suffix its legacy-YAML twin (_validate_legacy_field,
    covered above) already emits — the two enum sites must be byte-identical in hint shape
    per schema.js:1155 / schema.js:3184 parity. Calls _validate_json_schema_node directly
    with a minimal enum-only schema, same pattern as TestSchemaShapeAllOfConditionalInert
    above."""

    def test_enum_violation_hint_has_trailing_period(self) -> None:
        schema = {'enum': ['open', 'closed']}
        errors = _validate_json_schema_node('pending', schema, schema, 'status')
        assert len(errors) == 1
        assert errors[0]['hint'] == 'Allowed values: open, closed.'

    def test_enum_near_miss_ratified_suggests_accepted(self) -> None:
        schema = {'enum': ['accepted', 'declined', 'partial']}
        errors = _validate_json_schema_node('ratified', schema, schema, 'decision')
        assert len(errors) == 1
        assert errors[0]['hint'] == "Allowed values: accepted, declined, partial. Did you mean 'accepted'?"

    def test_enum_near_miss_suppressed_when_canonical_not_in_allowed(self) -> None:
        schema = {'enum': ['open', 'closed']}
        errors = _validate_json_schema_node('ratified', schema, schema, 'status')
        assert len(errors) == 1
        assert errors[0]['hint'] == 'Allowed values: open, closed.'
        assert 'Did you mean' not in errors[0]['hint']


# =============================================================================
# allOf / oneOf / unevaluatedProperties (schema-validator-keyword-gap):
#
# cross-repo/inbox/2026-07-25-coordinator-content-repo-em-schema-validator-keyword-gap.md — the
# retired JS oracle walked allOf/oneOf/unevaluatedProperties generically; the Python
# port's _validate_json_schema_node did not, so schemas relying on those keywords were
# SILENTLY UNDER-VALIDATED (a malformed fixture the schema author intended to reject
# passed instead). Direct unit coverage against _validate_json_schema_node, same
# minimal-schema-dict pattern as TestJsonSchemaNodeEnumHintParity above.
# =============================================================================


class TestAllOfKeyword:
    def test_all_subschemas_pass_ok(self) -> None:
        schema = {'allOf': [{'type': 'object'}, {'required': ['a']}]}
        errors = _validate_json_schema_node({'a': 1}, schema, schema, '')
        assert errors == []

    def test_one_subschema_fails_rejected(self) -> None:
        schema = {'allOf': [{'required': ['a']}, {'required': ['b']}]}
        errors = _validate_json_schema_node({'a': 1}, schema, schema, '')
        assert len(errors) == 1
        assert errors[0]['field'] == 'b'
        assert errors[0]['error'] == 'required field missing'

    def test_multiple_failing_subschemas_collect_all_errors(self) -> None:
        # Conjunction, not short-circuit: every failing allOf branch's errors surface,
        # not just the first — a schema author needs to see everything wrong at once.
        schema = {'allOf': [{'required': ['a']}, {'required': ['b']}]}
        errors = _validate_json_schema_node({}, schema, schema, '')
        fields = {e['field'] for e in errors}
        assert fields == {'a', 'b'}

    def test_previously_silently_passing_document_now_rejected(self) -> None:
        # Mirrors the DoE memo's motivating case (strategic-self-description's
        # coordinator-root-path-omitted.json): a constraint expressed ONLY inside an
        # allOf branch, with no top-level `required`. Before this fix, allOf was not a
        # dispatched keyword at all — _validate_json_schema_node returned [] for ANY
        # schema whose only enforcement lived under allOf, however malformed the
        # document. This proves the gap is closed, not merely narrowed.
        schema = {
            'type': 'object',
            'allOf': [{'required': ['coordinator_root_path']}],
        }
        errors = _validate_json_schema_node({'other_field': 'x'}, schema, schema, '')
        assert len(errors) == 1
        assert errors[0]['field'] == 'coordinator_root_path'
        assert errors[0]['error'] == 'required field missing'


class TestAnyOfKeyword:
    def test_matching_branch_passes(self) -> None:
        schema = {'anyOf': [{'type': 'string'}, {'type': 'null'}]}
        assert _validate_json_schema_node('x', schema, schema, 'field') == []
        assert _validate_json_schema_node(None, schema, schema, 'field') == []

    def test_genuine_type_mismatch_names_every_branch_type(self) -> None:
        # No branch's own `type` matches — the real "wrong shape entirely"
        # case, where the generic "expected X or Y (got Z)" message is
        # correct and must be kept.
        schema = {'anyOf': [{'type': 'string'}, {'type': 'null'}]}
        errors = _validate_json_schema_node(5, schema, schema, 'predecessor_id')
        assert len(errors) == 1
        assert errors[0]['error'] == (
            'value does not match any allowed schema; expected string or null (got int)'
        )

    def test_type_matched_but_pattern_failed_names_the_pattern_not_the_type(self) -> None:
        # DoE memo's motivating case: predecessor_id's `anyOf: [{type: string,
        # pattern: ...}, {type: null}]` on a wrong-shaped-but-still-a-string
        # value. Before this fix this reported "expected string or null (got
        # str)" — a message that reads as a validator bug, since the value's
        # type was never in question; only the pattern branch failed. The
        # fix must name the pattern failure instead of the generic
        # type-mismatch text, and must NOT reuse the "does not match any
        # allowed schema" phrasing that belongs to the genuine-type-mismatch
        # case above.
        schema = {
            'anyOf': [
                {'type': 'string', 'pattern': r'^\d{4}-\d{2}-\d{2}_\d{6}_[a-z0-9-]+$'},
                {'type': 'null'},
            ],
        }
        errors = _validate_json_schema_node('not-a-handoff-id', schema, schema, 'predecessor_id')
        assert len(errors) == 1
        assert 'does not match any allowed schema' not in errors[0]['error']
        assert 'does not match pattern' in errors[0]['error']
        assert 'not-a-handoff-id' in errors[0]['error']

    def test_type_matched_but_enum_failed_names_the_enum_not_the_type(self) -> None:
        # Same discriminator, different narrower constraint — proves the fix
        # is general (any sibling keyword the type-matched branch fails on),
        # not special-cased to `pattern`.
        schema = {'anyOf': [{'type': 'string', 'enum': ['a', 'b']}, {'type': 'null'}]}
        errors = _validate_json_schema_node('z', schema, schema, 'field')
        assert len(errors) == 1
        assert 'does not match any allowed schema' not in errors[0]['error']
        assert 'invalid enum value' in errors[0]['error']

    def test_sibling_keywords_still_checked_after_a_successful_anyof_match(self) -> None:
        # Fall-through discipline (mirrors the analogous oneOf test below):
        # a satisfied anyOf must not short-circuit the node's own sibling
        # keywords.
        schema = {
            'type': 'object',
            'anyOf': [{'required': ['a']}, {'required': ['zzz']}],
            'required': ['b'],
        }
        errors = _validate_json_schema_node({'a': 1}, schema, schema, '')
        assert [e['field'] for e in errors] == ['b']
        assert errors[0]['error'] == 'required field missing'


class TestOneOfKeyword:
    def test_exactly_one_match_ok(self) -> None:
        schema = {'oneOf': [{'type': 'string'}, {'type': 'number'}]}
        errors = _validate_json_schema_node('x', schema, schema, '')
        assert errors == []

    def test_zero_matches_rejected_with_distinguishing_message(self) -> None:
        schema = {'oneOf': [{'type': 'string'}, {'type': 'number'}]}
        errors = _validate_json_schema_node(True, schema, schema, '')
        assert len(errors) == 1
        assert 'does not match any allowed schema' in errors[0]['error']
        assert 'oneOf requires exactly one match' in errors[0]['error']

    def test_multiple_matches_rejected_with_distinguishing_message(self) -> None:
        # 'abc' satisfies BOTH {'type': 'string'} and {'enum': ['abc']} — overlapping
        # branches, the case a bare "oneOf failed" message cannot distinguish from
        # zero-matched.
        schema = {'oneOf': [{'type': 'string'}, {'enum': ['abc']}]}
        errors = _validate_json_schema_node('abc', schema, schema, '')
        assert len(errors) == 1
        assert 'matches 2 schemas' in errors[0]['error']
        assert 'requires exactly one match' in errors[0]['error']
        assert 'does not match any allowed schema' not in errors[0]['error']

    def test_zero_vs_multiple_error_text_is_distinct(self) -> None:
        zero_schema = {'oneOf': [{'type': 'string'}, {'type': 'number'}]}
        multi_schema = {'oneOf': [{'type': 'string'}, {'enum': ['abc']}]}
        zero_errors = _validate_json_schema_node(True, zero_schema, zero_schema, '')
        multi_errors = _validate_json_schema_node('abc', multi_schema, multi_schema, '')
        assert zero_errors[0]['error'] != multi_errors[0]['error']

    def test_sibling_keywords_still_checked_after_a_successful_match(self) -> None:
        # Fall-through discipline: a satisfied oneOf must not short-circuit the
        # node's own sibling keywords. Reinstated from the retired JS unit
        # (plugin-ecosystem/schema.test.js) whose subject `bin/lib/schema.js` was
        # deleted by the de-node port — the assertion outlives its oracle.
        schema = {
            'type': 'object',
            'oneOf': [{'required': ['a']}, {'required': ['zzz']}],
            'required': ['b'],
        }
        errors = _validate_json_schema_node({'a': 1}, schema, schema, '')
        assert [e['field'] for e in errors] == ['b']
        assert errors[0]['error'] == 'required field missing'


class TestConstKeyword:
    def test_exact_match_ok(self) -> None:
        schema = {'const': 'ready_to_fire'}
        assert _validate_json_schema_node('ready_to_fire', schema, schema, 'status') == []

    def test_mismatch_rejected(self) -> None:
        schema = {'const': 'ready_to_fire'}
        errors = _validate_json_schema_node('open', schema, schema, 'status')
        assert len(errors) == 1
        assert errors[0]['field'] == 'status'
        assert 'does not match const "ready_to_fire"' in errors[0]['error']

    def test_type_mismatched_but_string_equal_value_is_rejected(self) -> None:
        # The JS oracle needed an explicit type-mismatch note here because `==`
        # would coerce `false` and `"false"` together; Python's `!=` rejects on
        # its own. Pinned so a future rewrite toward looser comparison (or a
        # str()-based one) cannot reintroduce the coercion hole silently.
        schema = {'const': False}
        errors = _validate_json_schema_node('false', schema, schema, 'flag')
        assert len(errors) == 1
        assert errors[0]['field'] == 'flag'


class TestSchemaValuedAdditionalPropertiesKeyword:
    """Coverage for a schema-valued (non-boolean) `additionalProperties` — see
    schema_validate.py's `_validate_json_schema_node` object branch. Distinct
    from `TestUnevaluatedPropertiesKeyword`'s
    `test_fails_loud_on_schema_valued_additional_properties`, which pins that
    a schema-valued additionalProperties still fails loud when COMBINED with
    `unevaluatedProperties` — that composition is a separate, harder question
    left unsupported.
    """

    def test_conforming_undeclared_value_ok(self) -> None:
        schema = {'type': 'object', 'additionalProperties': {'type': 'string'}}
        errors = _validate_json_schema_node({'answers': 'yes'}, schema, schema, 'pm_resolution')
        assert errors == []

    def test_nested_object_in_string_slot_rejected(self) -> None:
        schema = {'type': 'object', 'additionalProperties': {'type': 'string'}}
        errors = _validate_json_schema_node(
            {'answers': {'q1': 'yes'}}, schema, schema, 'pm_resolution'
        )
        assert len(errors) == 1
        assert errors[0]['field'] == 'pm_resolution.answers'

    def test_int_value_rejected(self) -> None:
        schema = {'type': 'object', 'additionalProperties': {'type': 'string'}}
        errors = _validate_json_schema_node({'answers': 7}, schema, schema, 'pm_resolution')
        assert len(errors) == 1
        assert errors[0]['field'] == 'pm_resolution.answers'
        assert 'expected string, got int' in errors[0]['error']

    def test_list_value_rejected(self) -> None:
        schema = {'type': 'object', 'additionalProperties': {'type': 'string'}}
        errors = _validate_json_schema_node({'answers': ['a', 'b']}, schema, schema, 'pm_resolution')
        assert len(errors) == 1
        assert errors[0]['field'] == 'pm_resolution.answers'

    def test_declared_properties_still_validated_by_properties_not_additional(self) -> None:
        # A declared key is checked against `properties`, never re-checked
        # against `additionalProperties` — only undeclared keys go through
        # the additionalProperties subschema.
        schema = {
            'type': 'object',
            'properties': {'kind': {'type': 'integer'}},
            'additionalProperties': {'type': 'string'},
        }
        errors = _validate_json_schema_node({'kind': 5, 'extra': 'ok'}, schema, schema, '')
        assert errors == []

    def test_boolean_false_still_rejects_undeclared_keys_unchanged(self) -> None:
        schema = {'type': 'object', 'properties': {'a': {'type': 'string'}}, 'additionalProperties': False}
        errors = _validate_json_schema_node({'a': 'x', 'b': 'y'}, schema, schema, '')
        assert len(errors) == 1
        assert errors[0]['field'] == 'b'
        assert 'not allowed' in errors[0]['error']


class TestUnevaluatedPropertiesKeyword:
    def test_true_is_a_no_op(self) -> None:
        schema = {'type': 'object', 'unevaluatedProperties': True}
        errors = _validate_json_schema_node({'anything': 1}, schema, schema, '')
        assert errors == []

    def test_false_rejects_undeclared_key(self) -> None:
        schema = {
            'type': 'object',
            'properties': {'a': {'type': 'string'}},
            'unevaluatedProperties': False,
        }
        errors = _validate_json_schema_node({'a': 'x', 'b': 'y'}, schema, schema, '')
        assert len(errors) == 1
        assert errors[0]['field'] == 'b'
        assert errors[0]['error'] == 'unevaluated property "b" not allowed'

    def test_false_allows_key_evaluated_via_allof_branch(self) -> None:
        schema = {
            'type': 'object',
            'properties': {'a': {'type': 'string'}},
            'allOf': [{'properties': {'b': {'type': 'string'}}}],
            'unevaluatedProperties': False,
        }
        errors = _validate_json_schema_node({'a': 'x', 'b': 'y'}, schema, schema, '')
        assert errors == []

    def test_false_still_rejects_key_outside_allof_branch(self) -> None:
        schema = {
            'type': 'object',
            'properties': {'a': {'type': 'string'}},
            'allOf': [{'properties': {'b': {'type': 'string'}}}],
            'unevaluatedProperties': False,
        }
        errors = _validate_json_schema_node({'a': 'x', 'b': 'y', 'c': 'z'}, schema, schema, '')
        assert len(errors) == 1
        assert errors[0]['field'] == 'c'

    def test_false_allows_key_evaluated_via_matched_if_then_branch(self) -> None:
        schema = {
            'type': 'object',
            'properties': {'kind': {'type': 'string'}},
            'if': {'required': ['kind']},
            'then': {'properties': {'detail': {'type': 'string'}}},
            'unevaluatedProperties': False,
        }
        errors = _validate_json_schema_node({'kind': 'x', 'detail': 'y'}, schema, schema, '')
        assert errors == []

    def test_true_additional_properties_evaluates_everything(self) -> None:
        schema = {
            'type': 'object',
            'properties': {'a': {'type': 'string'}},
            'additionalProperties': True,
            'unevaluatedProperties': False,
        }
        errors = _validate_json_schema_node({'a': 'x', 'b': 'y'}, schema, schema, '')
        assert errors == []

    def test_non_boolean_value_fails_loud(self) -> None:
        schema = {'type': 'object', 'unevaluatedProperties': {'type': 'string'}}
        with pytest.raises(ValueError, match='only boolean'):
            _validate_json_schema_node({'a': 1}, schema, schema, '')

    def test_fails_loud_when_combined_with_pattern_properties(self) -> None:
        schema = {
            'type': 'object',
            'patternProperties': {'^x': {'type': 'string'}},
            'unevaluatedProperties': False,
        }
        with pytest.raises(ValueError, match='patternProperties'):
            _validate_json_schema_node({'a': 1}, schema, schema, '')

    def test_fails_loud_when_combined_with_one_of_at_same_node(self) -> None:
        schema = {
            'type': 'object',
            'oneOf': [{'required': ['a']}, {'required': ['z']}],
            'unevaluatedProperties': False,
        }
        with pytest.raises(ValueError, match='oneOf/anyOf'):
            _validate_json_schema_node({'a': 1}, schema, schema, '')

    def test_fails_loud_on_schema_valued_additional_properties(self) -> None:
        schema = {
            'type': 'object',
            'additionalProperties': {'type': 'string'},
            'unevaluatedProperties': False,
        }
        with pytest.raises(ValueError, match='schema-valued'):
            _validate_json_schema_node({'a': 1}, schema, schema, '')

    def test_fails_loud_on_nested_composition_inside_allof_branch(self) -> None:
        schema = {
            'type': 'object',
            'allOf': [{'oneOf': [{'required': ['a']}]}],
            'unevaluatedProperties': False,
        }
        with pytest.raises(ValueError, match='only one level of composition'):
            _validate_json_schema_node({'a': 1}, schema, schema, '')


# =============================================================================
# Legacy-YAML-dialect field validator (T4d-g1b) — direct unit coverage.
#
# No .yaml-dialect schema is currently vendored under
# coordinator_core/frontmatter/schemas/ (all 12 are .schema.json), so validate()'s
# legacy-dialect branch is not
# reachable through the public vendored-schema surface today. These tests
# exercise _validate_legacy_field / _validate_legacy_yaml_frontmatter directly
# against hand-built YAML-dialect schema dicts, mirroring schema.js's own
# spec shapes (schema.js:1004-1018).
# =============================================================================


class TestValidateLegacyField:
    def test_bare_string_type_string_ok(self) -> None:
        assert _validate_legacy_field('title', 'hello', 'string') == []

    def test_bare_string_type_string_wrong_type_rejected(self) -> None:
        errors = _validate_legacy_field('title', 42, 'string')
        assert len(errors) == 1
        assert errors[0] == {
            'field': 'title',
            'error': 'expected string, got number',
            'hint': 'Provide a string value for "title"',
        }

    def test_iso_date_ok(self) -> None:
        assert _validate_legacy_field('created', '2026-07-05', 'iso-date') == []

    def test_iso_date_malformed_rejected(self) -> None:
        errors = _validate_legacy_field('created', 'not-a-date', 'iso-date')
        assert len(errors) == 1
        assert errors[0]['field'] == 'created'
        assert 'expected ISO date' in errors[0]['error']

    def test_boolean_wrong_type_rejected(self) -> None:
        errors = _validate_legacy_field('pickup_ready', 'yes', 'boolean')
        assert len(errors) == 1
        assert errors[0]['error'] == 'expected boolean, got string'

    def test_number_wrong_type_rejected(self) -> None:
        errors = _validate_legacy_field('wave', 'one', 'number')
        assert len(errors) == 1
        assert errors[0]['error'] == 'expected number, got string'

    def test_number_bool_is_not_a_number(self) -> None:
        """JS typeof true === 'boolean', not 'number' — bool must not pass a number spec."""
        errors = _validate_legacy_field('wave', True, 'number')
        assert len(errors) == 1

    def test_enum_valid_value_ok(self) -> None:
        spec = {'type': 'enum', 'values': ['open', 'closed']}
        assert _validate_legacy_field('status', 'open', spec) == []

    def test_enum_invalid_value_rejected_with_full_shape(self) -> None:
        spec = {'type': 'enum', 'values': ['open', 'closed']}
        errors = _validate_legacy_field('status', 'pending', spec)
        assert len(errors) == 1
        assert set(errors[0].keys()) == {'field', 'error', 'hint'}
        assert errors[0]['field'] == 'status'
        assert errors[0]['error'] == 'invalid enum value "pending"'
        assert errors[0]['hint'] == 'Allowed values: open, closed.'

    def test_enum_near_miss_ratified_suggests_accepted(self) -> None:
        """Port of schema.js NEAR_MISS_CANONICAL: 'ratified' -> 'accepted' when
        'accepted' is itself a legal enum member."""
        spec = {'type': 'enum', 'values': ['accepted', 'declined', 'partial']}
        errors = _validate_legacy_field('decision', 'ratified', spec)
        assert len(errors) == 1
        assert "Did you mean 'accepted'?" in errors[0]['hint']

    def test_enum_near_miss_suppressed_when_canonical_not_in_allowed(self) -> None:
        """The near-miss suggestion only fires when the canonical replacement is
        itself a legal member of THIS field's enum — must stay silent otherwise."""
        spec = {'type': 'enum', 'values': ['open', 'closed']}
        errors = _validate_legacy_field('status', 'ratified', spec)
        assert len(errors) == 1
        assert 'Did you mean' not in errors[0]['hint']

    def test_string_or_null_accepts_null(self) -> None:
        assert _validate_legacy_field('workstream', None, {'type': 'string-or-null'}) == []

    def test_string_or_null_bare_string_form_accepts_null(self) -> None:
        assert _validate_legacy_field('workstream', None, 'string-or-null') == []

    def test_string_or_null_rejects_non_string_non_null(self) -> None:
        errors = _validate_legacy_field('workstream', 42, {'type': 'string-or-null'})
        assert len(errors) == 1
        assert errors[0]['error'] == 'expected string or null, got number'

    def test_number_or_null_accepts_null(self) -> None:
        assert _validate_legacy_field('wave', None, {'type': 'number-or-null'}) == []

    def test_number_or_null_rejects_non_number_non_null(self) -> None:
        errors = _validate_legacy_field('wave', 'one', {'type': 'number-or-null'})
        assert len(errors) == 1
        assert errors[0]['error'] == 'expected number or null, got string'

    def test_list_of_string_ok(self) -> None:
        assert _validate_legacy_field('tags', ['a', 'b'], {'type': 'list-of-string'}) == []

    def test_list_of_string_rejects_non_list(self) -> None:
        errors = _validate_legacy_field('tags', 'not-a-list', {'type': 'list-of-string'})
        assert len(errors) == 1
        assert errors[0]['error'] == 'expected a list'

    def test_list_of_string_rejects_non_string_items(self) -> None:
        errors = _validate_legacy_field('tags', ['a', 42], {'type': 'list-of-string'})
        assert len(errors) == 1
        assert errors[0]['error'] == 'list contains non-string items'

    def test_object_type_ok_no_subfields_spec(self) -> None:
        assert _validate_legacy_field('system', {'created_by_session': 'sess-1'}, {'type': 'object'}) == []

    def test_object_type_rejects_non_object(self) -> None:
        errors = _validate_legacy_field('system', 'not-an-object', {'type': 'object'})
        assert len(errors) == 1
        assert errors[0]['error'] == 'expected object, got string'

    def test_object_type_rejects_array_as_array_not_object(self) -> None:
        errors = _validate_legacy_field('system', ['a'], {'type': 'object'})
        assert len(errors) == 1
        assert errors[0]['error'] == 'expected object, got array'

    def test_object_type_recurses_into_declared_subfields(self) -> None:
        spec = {'type': 'object', 'fields': {'tshirt': {'type': 'enum', 'values': ['S', 'M', 'L']}}}
        errors = _validate_legacy_field('loe', {'tshirt': 'XL'}, spec)
        assert len(errors) == 1
        assert errors[0]['field'] == 'loe.tshirt'

    def test_object_type_subfield_null_is_tolerated(self) -> None:
        spec = {'type': 'object', 'fields': {'tshirt': {'type': 'enum', 'values': ['S', 'M', 'L']}}}
        assert _validate_legacy_field('loe', {'tshirt': None}, spec) == []

    def test_object_type_subfield_missing_is_tolerated(self) -> None:
        spec = {'type': 'object', 'fields': {'tshirt': {'type': 'enum', 'values': ['S', 'M', 'L']}}}
        assert _validate_legacy_field('loe', {}, spec) == []

    def test_unknown_type_tag_falls_through_to_check_type_silently_passes(self) -> None:
        assert _validate_legacy_field('mystery', 'anything', {'type': 'totally-unknown'}) == []


_LEGACY_BUG_SCHEMA = {
    'schema': 'legacy-bug-fixture',
    'required': {
        'title': 'string',
        'created': 'iso-date',
        'status': {'type': 'enum', 'values': ['open', 'closed']},
    },
    'optional': {
        'severity': {'type': 'enum', 'values': ['P0', 'P1', 'P2']},
        'workstream': {'type': 'string-or-null'},
    },
}


class TestValidateLegacyYamlFrontmatter:
    def test_no_required_block_is_unconditionally_valid(self) -> None:
        assert _validate_legacy_yaml_frontmatter({'anything': 'goes'}, {}) == {'ok': True}
        assert _validate_legacy_yaml_frontmatter(None, {'applies_to': 'state/x/*.yaml'}) == {'ok': True}

    def test_missing_frontmatter_entirely_rejected(self) -> None:
        result = _validate_legacy_yaml_frontmatter(None, _LEGACY_BUG_SCHEMA)
        assert result['ok'] is False
        assert result['errors'][0]['field'] == '(frontmatter)'

    def test_valid_frontmatter_ok(self) -> None:
        fm = {'title': 'A bug', 'created': '2026-07-05', 'status': 'open'}
        assert _validate_legacy_yaml_frontmatter(fm, _LEGACY_BUG_SCHEMA) == {'ok': True}

    def test_missing_required_field_rejected(self) -> None:
        fm = {'title': 'A bug', 'status': 'open'}
        result = _validate_legacy_yaml_frontmatter(fm, _LEGACY_BUG_SCHEMA)
        assert result['ok'] is False
        assert any(e['field'] == 'created' and e['error'] == 'required field missing' for e in result['errors'])

    def test_required_field_present_but_invalid_shape_rejected(self) -> None:
        fm = {'title': 'A bug', 'created': '2026-07-05', 'status': 'not-a-status'}
        result = _validate_legacy_yaml_frontmatter(fm, _LEGACY_BUG_SCHEMA)
        assert result['ok'] is False
        assert any(e['field'] == 'status' for e in result['errors'])

    def test_optional_field_absent_ok(self) -> None:
        fm = {'title': 'A bug', 'created': '2026-07-05', 'status': 'open'}
        assert 'severity' not in fm
        assert _validate_legacy_yaml_frontmatter(fm, _LEGACY_BUG_SCHEMA) == {'ok': True}

    def test_optional_field_present_invalid_rejected(self) -> None:
        fm = {'title': 'A bug', 'created': '2026-07-05', 'status': 'open', 'severity': 'P9'}
        result = _validate_legacy_yaml_frontmatter(fm, _LEGACY_BUG_SCHEMA)
        assert result['ok'] is False
        assert any(e['field'] == 'severity' for e in result['errors'])

    def test_optional_field_present_null_ok(self) -> None:
        fm = {'title': 'A bug', 'created': '2026-07-05', 'status': 'open', 'workstream': None}
        assert _validate_legacy_yaml_frontmatter(fm, _LEGACY_BUG_SCHEMA) == {'ok': True}

    def test_no_cross_field_rules_registered_for_legacy_schema_own_name(self) -> None:
        """The schema's own 'schema' name is not in _CROSS_FIELD_RULES_BY_SCHEMA
        (that registry only has handoff/handoff-archived/cross-repo-memo) — no
        cross-field errors should ever surface for this fixture, matching
        schema.js's own CROSS_FIELD_RULES having no entry for it either."""
        fm = {'title': 'A bug', 'created': '2026-07-05', 'status': 'open'}
        result = _validate_legacy_yaml_frontmatter(fm, _LEGACY_BUG_SCHEMA)
        assert result == {'ok': True}


# ---------------------------------------------------------------------------
# Cross-field rule — gate_evidence.legs[] shape (C1,
# docs/plans/2026-07-26-structured-sibling-evidence-gates.md § C1). Mirrors
# TestCarriedItemsShape's case shapes — valid/invalid leg shapes, missing
# `repo:` rejected, plus the leg_id-uniqueness check that has no schema-level
# equivalent in this repo's dependency-free JSON Schema subset.
# ---------------------------------------------------------------------------

class TestGateEvidenceLegsShape:
    def test_absent_gate_evidence_ok(self) -> None:
        errors = validate_frontmatter(_valid_handoff(), _HANDOFF_SCHEMA)
        assert not any(e['field'].startswith('gate_evidence') for e in errors)

    def test_valid_human_leg_ok(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{'leg_id': 'l1', 'kind': 'human', 'reason': 'no machine-checkable predicate exists'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'].startswith('gate_evidence') for e in errors)

    def test_valid_file_exists_leg_ok(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'l1', 'kind': 'file-exists', 'repo': 'content_root',
                'ref': 'docs/decisions/DR-100.md', 'expected': True,
                'note': 'proves the decision record landed',
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'].startswith('gate_evidence') for e in errors)

    def test_valid_frontmatter_field_leg_ok(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'l1', 'kind': 'frontmatter-field', 'repo': 'agent_klabauter',
                'ref': 'cross-repo/archive/memo.md#status', 'expected': 'actioned',
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'].startswith('gate_evidence') for e in errors)

    def test_valid_commit_ancestor_leg_ok(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'l1', 'kind': 'commit-ancestor', 'repo': 'content_root',
                'ref': 'abc1234@refs/heads/main',
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'].startswith('gate_evidence') for e in errors)

    def test_valid_probe_command_leg_ok(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': False,
            'legs': [{
                'leg_id': 'l1', 'kind': 'probe-command', 'repo': 'project_rag',
                'ref': 'scratch/balance.py --json', 'note': 'prints the RunPod balance in dollars',
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'].startswith('gate_evidence') for e in errors)

    @pytest.mark.parametrize('ref', ['/abs/probe.py', 'C:/probe.py', '../probe.py', 'a/../probe.py'])
    def test_probe_command_leg_rejects_non_repo_relative_ref(self, ref) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': False,
            'legs': [{'leg_id': 'l1', 'kind': 'probe-command', 'repo': 'project_rag', 'ref': ref, 'note': 'n'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'].startswith('gate_evidence') for e in errors)

    def test_probe_command_leg_requires_note(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': False,
            'legs': [{'leg_id': 'l1', 'kind': 'probe-command', 'repo': 'project_rag', 'ref': 'p.py'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'].startswith('gate_evidence') for e in errors)

    def test_valid_deadline_leg_ok(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': False,
            'legs': [{'leg_id': 'l1', 'kind': 'deadline', 'ref': '2026-08-01'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'].startswith('gate_evidence') for e in errors)

    def test_valid_test_node_id_leg_ok(self) -> None:
        """The four kinds carried verbatim from cutover.schema.json reuse the
        SAME _verified_by_ref_shape_error dispatch as _cutover_cf_verified_by_kind_and_ref_shape."""
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'l1', 'kind': 'test-node-id', 'repo': 'agent_klabauter',
                'ref': 'coordinator_core/tests/test_x.py::test_y',
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'].startswith('gate_evidence') for e in errors)

    def test_missing_repo_rejected(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{'leg_id': 'l1', 'kind': 'commit-ancestor', 'ref': 'abc1234@refs/heads/main'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(
            e['field'] == 'gate_evidence.legs[0].repo' and e['error'] == 'required field missing'
            for e in errors
        )

    def test_human_leg_missing_reason_rejected(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{'leg_id': 'l1', 'kind': 'human'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence.legs[0].reason' for e in errors)

    def test_deadline_leg_with_repo_rejected(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': False,
            'legs': [{'leg_id': 'l1', 'kind': 'deadline', 'ref': '2026-08-01', 'repo': 'content_root'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(
            e['field'] == 'gate_evidence.legs[0].repo' and 'not permitted' in e['error']
            for e in errors
        )

    def test_deadline_leg_relative_ref_rejected(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': False,
            'legs': [{'leg_id': 'l1', 'kind': 'deadline', 'ref': 'in 2 weeks'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence.legs[0].ref' for e in errors)

    def test_file_exists_leg_missing_note_rejected(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'l1', 'kind': 'file-exists', 'repo': 'content_root',
                'ref': 'docs/decisions/DR-100.md', 'expected': True,
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence.legs[0].note' for e in errors)

    def test_frontmatter_field_leg_null_expected_rejected(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'l1', 'kind': 'frontmatter-field', 'repo': 'agent_klabauter',
                'ref': 'cross-repo/archive/memo.md#status', 'expected': None,
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence.legs[0].expected' for e in errors)

    def test_commit_ancestor_bare_sha_rejected(self) -> None:
        """A bare SHA with no '@' re-opens the silent-wrong-tree failure the
        mandatory repo: rule exists to prevent — ref must name both ends."""
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{'leg_id': 'l1', 'kind': 'commit-ancestor', 'repo': 'content_root', 'ref': 'abc1234'}],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence.legs[0].ref' for e in errors)

    def test_invalid_kind_enum_rejected(self) -> None:
        """Snake_case is not the ratified authoring form -- kebab is (Finding 4)."""
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [{
                'leg_id': 'l1', 'kind': 'file_exists', 'repo': 'content_root',
                'ref': 'docs/decisions/DR-100.md', 'expected': True, 'note': 'n',
            }],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence.legs[0].kind' and 'invalid enum value' in e['error'] for e in errors)

    def test_duplicate_leg_id_rejected(self) -> None:
        fm = _valid_handoff(gate_evidence={
            'covers_prose': True,
            'legs': [
                {'leg_id': 'l1', 'kind': 'human', 'reason': 'first'},
                {'leg_id': 'l1', 'kind': 'human', 'reason': 'second'},
            ],
        })
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence.legs[1].leg_id' and 'duplicate' in e['error'] for e in errors)

    def test_non_list_legs_ok_shape_only(self) -> None:
        """Base shape validation (not this cross-field rule) rejects a
        non-list legs -- this rule guards against a crash on the malformed
        input, not a duplicate error."""
        fm = _valid_handoff(gate_evidence={'covers_prose': True, 'legs': 'not-a-list'})
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'gate_evidence.legs' for e in errors)


class TestLintSidecarRePlanReviewCheck:
    """`.plan-review-check.md` (the `coordinator:plan-reviewer` lens suffix,
    CONTRACT.md's plan-derivable lens table) must be an intentional member of
    `_LINT_SIDECAR_RE`'s exemption set, not an accidental substring match via
    the generic `[^./]*-review` alternative. Locks the explicit
    `plan-review-check` alternative added alongside the other three named
    plan-derivable lenses.
    """

    def test_plan_review_check_sidecar_is_exempt(self) -> None:
        assert _lint_is_sidecar_file('state/plan-sidecars/foo.plan-review-check.md') is True


class TestLintSidecarReExecutionRecord:
    """A plan's `<plan>.execution-record.md` is a run-verification record
    beside the plan, not a plan: routing it to `plan` reports every required
    plan field missing, and the only way to clear that would be plan
    frontmatter falsely declaring it one.
    """

    def test_execution_record_is_exempt(self) -> None:
        assert _lint_is_sidecar_file('docs/plans/2026-09-10-foo.execution-record.md') is True

    def test_plain_plan_is_not_exempt(self) -> None:
        assert _lint_is_sidecar_file('docs/plans/2026-09-10-execution-record-cleanup.md') is False


class TestCfAwaitingGateNotPickupReady:
    """A ``deployment_state: awaiting_gate`` baton must not also carry
    ``pickup_ready: true`` -- a gated baton advertising pickup-readiness is a
    self-contradiction (readiness answer, not authorial-intent record).

    Spec backlink:
    cross-repo/inbox/2026-08-06-example-market-data-repo-em-pickup-ready-true-under-unmet-gate.md
    """

    def test_awaiting_gate_pickup_ready_true_rejected(self) -> None:
        fm = _valid_handoff(
            deployment_state='awaiting_gate',
            blocking_notes='waiting on upstream dependency',
            pickup_ready=True,
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'pickup_ready' for e in errors)

    def test_awaiting_gate_pickup_ready_absent_ok(self) -> None:
        fm = _valid_handoff(
            deployment_state='awaiting_gate',
            blocking_notes='waiting on upstream dependency',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'pickup_ready' for e in errors)

    def test_awaiting_gate_pickup_ready_false_ok(self) -> None:
        fm = _valid_handoff(
            deployment_state='awaiting_gate',
            blocking_notes='waiting on upstream dependency',
            pickup_ready=False,
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'pickup_ready' for e in errors)

    def test_ready_to_fire_pickup_ready_true_still_ok(self) -> None:
        """The three coherent arms (session-handoff, recovery, spinoff) pair
        pickup_ready: true with ready_to_fire -- this rule must not fire there."""
        fm = _valid_handoff(deployment_state='ready_to_fire', pickup_ready=True)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'pickup_ready' for e in errors)


class TestCfReadyToFireNoUnresolvedBlockedBy:
    """A ``deployment_state: ready_to_fire`` baton must not carry an
    unresolved ``blocked_by`` entry -- the syntactic-contradiction backstop
    for AC6 (docs/plans/2026-08-19-gate-notes-are-advisory-blocked-by-
    derives-readiness.md § Problem).
    """

    def test_ready_to_fire_with_unresolved_blocked_by_rejected(self) -> None:
        fm = _valid_handoff(deployment_state='ready_to_fire', blocked_by=['stub-1'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'blocked_by' for e in errors)

    def test_ready_to_fire_no_blocked_by_ok(self) -> None:
        fm = _valid_handoff(deployment_state='ready_to_fire')
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'blocked_by' for e in errors)

    def test_ready_to_fire_blocked_by_cleared_via_no_longer_blocked_by_ok(self) -> None:
        fm = _valid_handoff(
            deployment_state='ready_to_fire',
            blocked_by=['stub-1'],
            no_longer_blocked_by=['stub-1'],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'blocked_by' for e in errors)

    def test_ready_to_fire_blocked_by_cleared_via_gate_cleared_by_ok(self) -> None:
        fm = _valid_handoff(
            deployment_state='ready_to_fire',
            blocked_by=['stub-1'],
            gate_cleared_by=['stub-1'],
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'blocked_by' for e in errors)

    @pytest.mark.parametrize('item', [
        'abcdef1',
        'pm-turn:4d47f5c4-9b93-49c0-bbbf-a67e580e5bc0#12',
    ])
    def test_gate_cleared_by_item_form_accepted(self, item) -> None:
        fm = _valid_handoff(gate_cleared_by=[item])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any('gate_cleared_by' in e['field'] for e in errors)

    @pytest.mark.parametrize('item', [
        'pm-turn:sess#',
        'pm-turn:#3',
        'pm-turn:sess#x',
        'pm-turn:sess 1#3',
        'pm-turn:sess#3 ',
        'stub-1',
    ])
    def test_gate_cleared_by_item_form_rejected(self, item) -> None:
        fm = _valid_handoff(gate_cleared_by=[item])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any('gate_cleared_by' in e['field'] for e in errors)

    def test_awaiting_gate_with_blocked_by_still_ok(self) -> None:
        """This rule only guards ready_to_fire -- awaiting_gate keeps
        blocked_by as its own valid gate-naming field (C3)."""
        fm = _valid_handoff(deployment_state='awaiting_gate', blocked_by=['stub-1'])
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'blocked_by' for e in errors)


class TestCfAwaitingGateNotPickupReadyBackstop:
    """AC5 (docs/plans/2026-08-19-gate-notes-are-advisory-blocked-by-derives-
    readiness.md): the pre-existing ``_cf_awaiting_gate_not_pickup_ready``
    backstop must still FIRE when fed an inconsistent state directly.

    NEGATIVE-SPEC: do not delete this rule as "now unreachable" because
    `derive_readiness` makes ordinary authoring paths produce consistent
    records. It backstops direct frontmatter writes and any authoring path
    not yet routed through the derivation, which is precisely why the plan's
    § Anti-scope names deleting it as a forbidden move. Before this class the
    requirement was documented but unverified -- no test anywhere pinned the
    rule firing, so a deletion would have gone green.
    """

    def test_awaiting_gate_with_pickup_ready_true_is_refused(self) -> None:
        fm = _valid_handoff(deployment_state='awaiting_gate', pickup_ready=True)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert any(e['field'] == 'pickup_ready' for e in errors), (
            'the awaiting_gate/pickup_ready backstop did not fire on a direct '
            'inconsistent write -- AC5 regression'
        )

    def test_awaiting_gate_with_pickup_ready_false_is_accepted(self) -> None:
        fm = _valid_handoff(deployment_state='awaiting_gate', pickup_ready=False)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'pickup_ready' for e in errors)

    def test_ready_to_fire_with_pickup_ready_true_is_accepted(self) -> None:
        fm = _valid_handoff(deployment_state='ready_to_fire', pickup_ready=True)
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert not any(e['field'] == 'pickup_ready' for e in errors)


class TestReconcileDispositionFields:
    """`reconcile_disposition` / `reconcile_disposition_reason` are read by
    coordinator_core/ops/handoff_reconcile.py's `_check_conservation` (D1
    'severed-observer' assertion) via `_DISPOSITION_FIELD` /
    `_DISPOSITION_REASON_FIELD` -- declared here as optional string
    properties on both the live and archived handoff schemas so a
    dispositioned handoff, or one carrying neither field, validates cleanly.
    """

    def test_both_fields_present_valid_on_live_handoff(self) -> None:
        fm = _valid_handoff(
            reconcile_disposition='surfaced-and-actioned',
            reconcile_disposition_reason='Reconciled manually against the successor baton.',
        )
        errors = validate_frontmatter(fm, _HANDOFF_SCHEMA)
        assert errors == []

    def test_both_fields_absent_valid_on_live_handoff(self) -> None:
        errors = validate_frontmatter(_valid_handoff(), _HANDOFF_SCHEMA)
        assert errors == []

    def test_both_fields_present_valid_on_archived_handoff(self) -> None:
        fm = _valid_archived_handoff(
            reconcile_disposition='surfaced-and-actioned',
            reconcile_disposition_reason='Reconciled manually against the successor baton.',
        )
        errors = validate_frontmatter(fm, _HANDOFF_ARCHIVED_SCHEMA)
        assert errors == []

    def test_both_fields_absent_valid_on_archived_handoff(self) -> None:
        errors = validate_frontmatter(_valid_archived_handoff(), _HANDOFF_ARCHIVED_SCHEMA)
        assert errors == []


class TestQueueDeferralGrantConditional:
    """The `status: deferred` -> grant-field-set conditional on all three queue schemas.

    Vendored from DoE at 8b5ab1769 ("schemas: the author records a PM grant, never
    issues one") and consumed here by C2 of
    docs/plans/2026-08-27-a-queue-deferral-is-a-grant-the-pm-issues.md. The branch is
    `if status == deferred` / `then required: [pm_approved, deferred_by,
    deferred_until, case_against, why_blocked]`.

    THIS LAYER IS PRESENCE-ONLY AND NON-HARD-FAILING, by the `$comment` DoE shipped on
    both the branch and its `then` — the same house style every conditional in
    plan-tasks.schema.json carries. It asserts the five fields are THERE, never that
    they say anything. `pm_approved: false` and a blank `case_against` both satisfy it.
    Truthiness is C3's cross-field rule; refusal at the write is C4's deny guard.
    A test here asserting hollow-grant rejection would be testing the wrong layer and
    would go green for the wrong reason once C3 lands.

    VENDOR CONSTRAINT, stated by DoE and deliberately NOT "corrected" during the
    re-vendor: `case_against` stays OPTIONAL at the top level while the deferred branch
    requires it. An omitted field says nothing was carried; an empty string asserts
    there was no argument; a hand-authored row that was never a plan deferral has
    nothing to carry. If a parity check ever wants the two to agree, they agree on
    optional-plus-conditional, never on required — hence
    `test_case_against_stays_optional_at_top_level` below, which exists to fail loudly
    if someone tightens it.
    """

    _GRANT_FIELDS = ('pm_approved', 'deferred_by', 'deferred_until', 'case_against', 'why_blocked')
    _FAMILIES = ('improvement-queue', 'debt-backlog', 'bug-backlog')

    def _schema_path(self, family: str) -> Path:
        return _SCHEMAS_DIR / f'{family}.schema.json'

    def _schema(self, family: str) -> dict:
        return json.loads(self._schema_path(family).read_text(encoding='utf-8'))

    def _deferred_branch(self, family: str) -> dict:
        branches = self._schema(family).get('allOf') or []
        matches = [
            c for c in branches
            if c.get('if', {}).get('properties', {}).get('status', {}).get('const') == 'deferred'
        ]
        assert len(matches) == 1, (
            f'{family}: expected exactly one status:deferred branch, got {len(matches)}'
        )
        return matches[0]

    #: Each family's OWN top-level required fields, which have nothing to do with the
    #: deferral grant but must be present or the record fails for an unrelated reason
    #: and the assertions below stop measuring the branch they are aimed at.
    _FAMILY_REQUIRED = {
        'improvement-queue': {
            'surface': 'coordinator_core/frontmatter/',
            'proposed_action': 'Do the thing the entry describes.',
            'from_repo': 'agent-klabauter-em',
            'change_kind': 'script-edit',
        },
        'debt-backlog': {
            'source': 'A review finding.',
            'risk': 'The stated boundary is not the real one.',
            'proposed_action': 'Do the thing the entry describes.',
        },
        'bug-backlog': {
            'surface': 'coordinator_core/frontmatter/',
            'severity': 'P2',
        },
    }

    def _granted_record(self, family: str, **over) -> dict:
        fm = {
            'created': '2026-08-29',
            'title': 'a parked entry carrying the grant that parked it',
            'body': 'Body text.',
            'status': 'deferred',
            'pm_approved': True,
            'deferred_by': 'PM (ruling recorded in session)',
            'deferred_until': '2026-12-31',
            'case_against': 'Acting now costs more than the defect does.',
            'why_blocked': 'Parked pending a third consumer.',
        }
        fm.update(self._FAMILY_REQUIRED[family])
        fm.update(over)
        return fm

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_conditional_branch_is_declared(self, family) -> None:
        """The vendored schema carries the deferred branch at all — a re-vendor that
        silently dropped it would otherwise leave every test below passing vacuously,
        since a record with all five fields present validates fine against no branch."""
        branch = self._deferred_branch(family)
        assert set(branch['then']['required']) == set(self._GRANT_FIELDS), (
            f'{family}: deferred branch requires {branch["then"]["required"]!r}, '
            f'expected {list(self._GRANT_FIELDS)!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_branch_carries_the_presence_only_comment(self, family) -> None:
        """A conditional without the house-style `$comment` reads as an enforcement
        point it is not — the reason C2 required the prose to land in DoE's same commit."""
        blob = json.dumps(self._deferred_branch(family))
        assert '$comment' in blob, f'{family}: deferred branch carries no $comment'

    @pytest.mark.parametrize('family', _FAMILIES)
    @pytest.mark.parametrize('missing', _GRANT_FIELDS)
    def test_deferred_without_each_grant_field_is_rejected(self, family, missing) -> None:
        fm = self._granted_record(family)
        fm.pop(missing)
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert any(e.get('field') == missing for e in errors), (
            f'{family}: dropping {missing} from a status:deferred record raised no error on '
            f'that field; got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_fully_granted_deferred_record_passes(self, family) -> None:
        errors = validate_frontmatter(self._granted_record(family), self._schema_path(family))
        assert errors == [], f'{family}: a fully-granted deferral should validate; got {errors!r}'

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_conditional_does_not_fire_on_a_non_deferred_record(self, family) -> None:
        """An `open` record owes none of the five fields — the branch must key on
        status, not apply the requirement corpus-wide."""
        fm = {
            k: v for k, v in self._granted_record(family, status='open').items()
            if k not in self._GRANT_FIELDS
        }
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert not any(e.get('field') in self._GRANT_FIELDS for e in errors), (
            f'{family}: the deferred branch fired on a status:open record; got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_case_against_stays_optional_at_top_level(self, family) -> None:
        """DoE's vendor constraint, asserted so a future parity pass cannot quietly
        promote it to top-level required. See the class docstring for why the two
        deliberately disagree."""
        schema = self._schema(family)
        assert 'case_against' in schema.get('properties', {}), (
            f'{family}: case_against is not declared at all'
        )
        assert 'case_against' not in (schema.get('required') or []), (
            f'{family}: case_against was promoted to top-level required — DoE states it stays '
            f'optional-plus-conditional; an omitted field says nothing was carried, an empty '
            f'string asserts there was no argument'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_presence_only_a_hollow_grant_still_passes_this_layer(self, family) -> None:
        """Negative spec, pinning the layer boundary: `pm_approved: false` with a blank
        `case_against` is a hollow grant and the SCHEMA (presence-only) layer ACCEPTS
        it — isolated here via `_validate_json_schema_node` directly rather than
        `validate_frontmatter`, which since C3 also runs the cross-field rule that DOES
        reject this same record (see `TestQueueDeferralHollowGrantRejection` below). If
        this test ever starts failing, the rejection arrived at the schema layer
        rather than in C3's cross-field rule, and the plan's layering has been
        violated — do not "fix" this test by inverting it."""
        fm = self._granted_record(family, pm_approved=False, case_against='   ')
        schema = self._schema(family)
        errors = _validate_json_schema_node(fm, schema, schema, '')
        assert errors == [], (
            f'{family}: the schema layer rejected a hollow grant; that belongs to C3 '
            f'(_cf cross-field rule), not here. Got {errors!r}'
        )


class TestQueueDeferralHollowGrantRejection:
    """C3: the cross-field rule (`_cf_queue_disposition_shape`) rejects a queue-family
    `status: deferred` record whose grant is present but HOLLOW — the half C2's
    presence-only schema branch cannot stop (`pm_approved: false` and a blank
    `case_against` both satisfy presence).

    Built over the shared `_cf_disposition_shape` primitive via field aliasing
    (`status` -> `disposition`, `why_blocked` -> `disposition_detail`, `deferred_by`
    -> `disposition_ref`) rather than a fresh copy — see `_cf_queue_disposition_shape`'s
    own docstring. NOT in this test surface: who granted the deferral (the self-grant
    discriminator is C4's, and so is its test).
    """

    _FAMILIES = TestQueueDeferralGrantConditional._FAMILIES
    _FAMILY_REQUIRED = TestQueueDeferralGrantConditional._FAMILY_REQUIRED

    def _schema_path(self, family: str) -> Path:
        return _SCHEMAS_DIR / f'{family}.schema.json'

    def _granted_record(self, family: str, **over) -> dict:
        fm = {
            'created': '2026-08-29',
            'title': 'a parked entry carrying the grant that parked it',
            'body': 'Body text.',
            'status': 'deferred',
            'pm_approved': True,
            'deferred_by': 'PM (ruling recorded in session)',
            'deferred_until': '2026-12-31',
            'case_against': 'Acting now costs more than the defect does.',
            'why_blocked': 'Parked pending a third consumer.',
        }
        fm.update(self._FAMILY_REQUIRED[family])
        fm.update(over)
        return fm

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_pm_approved_false_is_rejected(self, family) -> None:
        fm = self._granted_record(family, pm_approved=False)
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert any(e.get('field') == 'pm_approved' for e in errors), (
            f'{family}: pm_approved: false on a deferred record raised no error; got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_pm_approved_absent_is_rejected(self, family) -> None:
        fm = self._granted_record(family)
        fm.pop('pm_approved')
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert any(e.get('field') == 'pm_approved' for e in errors), (
            f'{family}: an absent pm_approved on a deferred record raised no error; got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_whitespace_only_case_against_is_rejected(self, family) -> None:
        fm = self._granted_record(family, case_against='   ')
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert any(e.get('field') == 'case_against' for e in errors), (
            f'{family}: a whitespace-only case_against on a deferred record raised no error; '
            f'got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_whitespace_only_why_blocked_is_rejected(self, family) -> None:
        fm = self._granted_record(family, why_blocked='   ')
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert any(e.get('field') == 'why_blocked' for e in errors), (
            f'{family}: a whitespace-only why_blocked on a deferred record raised no error; '
            f'got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_a_condition_form_deferred_until_is_accepted(self, family) -> None:
        """The ISO-date-only refusal was WITHDRAWN 2026-08-29.

        It refused the one record on disk that was doing the right thing: a real
        PM ruling parks an entry "until a THIRD consumer appears", and the record
        says in its own `deferred_until` that it records the condition verbatim
        "rather than a fabricated date". A rule satisfied by an invented date and
        refused by an honest one is pointed the wrong way.

        The requirement was never "a date" — it is that a park comes back. The
        backstop in `expired_grant_signal` covers the condition form; refusing the
        write never made anyone revisit a park, it only stopped the record being
        edited.
        """
        fm = self._granted_record(
            family,
            deferred_until=(
                "no fixed calendar date -- revisit when a third consumer appears"
            ),
        )
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert not any(e.get('field') == 'deferred_until' for e in errors), (
            f'{family}: a condition-form deferred_until was refused; got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_blank_deferred_until_is_still_rejected(self, family) -> None:
        """Widening to accept a condition must not accept nothing at all."""
        fm = self._granted_record(family, deferred_until='   ')
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert any(e.get('field') == 'deferred_until' for e in errors), (
            f'{family}: a blank deferred_until raised no error; got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_empty_deferred_by_is_rejected(self, family) -> None:
        fm = self._granted_record(family, deferred_by='')
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert any(e.get('field') == 'deferred_by' for e in errors), (
            f'{family}: an empty deferred_by on a deferred record raised no error; got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_fully_granted_deferred_record_passes_this_layer(self, family) -> None:
        fm = self._granted_record(family)
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert errors == [], (
            f'{family}: a fully-granted deferral should pass the hollow-grant layer; '
            f'got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_rule_does_not_fire_on_a_non_deferred_record(self, family) -> None:
        fm = {
            k: v for k, v in self._granted_record(family, status='open').items()
            if k not in TestQueueDeferralGrantConditional._GRANT_FIELDS
        }
        errors = validate_frontmatter(fm, self._schema_path(family))
        assert errors == [], (
            f'{family}: the hollow-grant rule fired on a status:open record; got {errors!r}'
        )

    @pytest.mark.parametrize('family', _FAMILIES)
    def test_error_message_shape_comes_from_shared_primitive(self, family) -> None:
        """Pins the reuse: dropping why_blocked (routed through
        `_cf_disposition_shape`'s non-open-needs-detail leg) produces the SAME error
        shape the primitive emits for plan-tasks' disposition_detail leg — 'has
        disposition ... but no non-empty' — rather than a locally-authored string,
        which is what stops the third-copy drift the primitive was extracted to
        prevent."""
        fm = self._granted_record(family, why_blocked='   ')
        errors = validate_frontmatter(fm, self._schema_path(family))
        matches = [e for e in errors if e.get('field') == 'why_blocked']
        assert matches, f'{family}: expected a why_blocked error; got {errors!r}'
        assert 'has disposition' in matches[0]['error'] and 'no non-empty' in matches[0]['error'], (
            f'{family}: why_blocked error does not carry the shared primitive\'s error shape: '
            f'{matches[0]!r}'
        )


class TestQueueRuleIsAgentKlabauterScoped:
    """`_cf_queue_disposition_shape` must not change enforcement in DoE's tree.

    coordinator-content-repo imports THIS MODULE by file path — `Path(agent_klabauter_root) /
    "coordinator_core" / "frontmatter" / "schema_validate.py"`, in live tests
    including `coordinator/tests/test_artifact_corpus_validates_against_schema.py`
    — with no re-vendor and no version gate between our edit and their next
    validation run. A cross-field rule keyed on schema NAME alone therefore
    reaches their corpus the instant it lands on our disk.

    This is not hypothetical: the first draft of C3 was measured rejecting a real
    `/debt-triage` Step 6b class 4 park (DoE `19f6b1551` stamps `pm_approved`,
    `deferred_by: /debt-triage <session-id>`, `deferred_until` and `why_blocked`,
    and NOT `case_against`) through DoE's own `validate_frontmatter_obj` seam.
    That is Queue Terminus outcome class 4 breaking in a sibling repo.

    DoE asked for the rule to stay agent-klabauter-scoped and opt in on their own schedule
    (`cross-repo/inbox/2026-08-28-coordinator-content-repo-em-doe-schema-branch-already-landed-
    and-scoping-answers.md`), and this plan adopted that as C6's decision. These
    tests are that decision's mechanical half — delete them and the seam silently
    re-opens.
    """

    _CEREMONY_PARK = {
        'created': '2026-08-29',
        'title': 'a ceremony-parked debt row',
        'body': 'Body text.',
        'status': 'deferred',
        'source': 'A triage ceremony.',
        'risk': 'r',
        'proposed_action': 'p',
        'pm_approved': True,
        'deferred_by': '/debt-triage 23eee8e4',
        'deferred_until': '2026-12-31',
        'why_blocked': 'Parked at triage.',
        # deliberately no case_against — DoE's ceremony does not stamp it
    }

    def test_rule_is_inert_without_the_opt_in(self) -> None:
        """Default false is the fail-safe direction — a caller that does not
        declare it is treated as a foreign corpus, never as agent-klabauter's."""
        assert _cf_queue_disposition_shape(dict(self._CEREMONY_PARK)) is None

    def test_rule_fires_when_opted_in(self) -> None:
        violation = _cf_queue_disposition_shape(
            dict(self._CEREMONY_PARK), local_queue_corpus=True
        )
        assert violation is not None and violation['field'] == 'case_against'

    def test_foreign_schema_object_seam_does_not_get_our_rule(self) -> None:
        """`validate_frontmatter_obj` is the seam DoE's port was given. Whatever
        their own schema says is theirs to enforce; OUR cross-field rule must
        contribute nothing through it."""
        schema = json.loads(
            (_SCHEMAS_DIR / 'debt-backlog.schema.json').read_text(encoding='utf-8')
        )
        result = validate_frontmatter_obj(dict(self._CEREMONY_PARK), schema)
        ours = [
            e for e in (result.get('errors') or [])
            if 'requires a non-empty' in str(e.get('error', ''))
            or 'requires pm_approved' in str(e.get('error', ''))
        ]
        assert ours == [], (
            f'the queue cross-field rule fired through the foreign-schema seam: {ours!r}'
        )

    def test_agent_klabauter_vendored_path_still_enforces(self) -> None:
        """The other half of the scoping: narrowing it must not have made the
        rule inert on agent-klabauter's own corpus, which is the whole point of C3."""
        hollow = dict(self._CEREMONY_PARK, case_against='   ')
        errors = validate_frontmatter(hollow, _SCHEMAS_DIR / 'debt-backlog.schema.json')
        assert any('case_against' == e.get('field') for e in errors), (
            f'a hollow grant passed agent-klabauter\'s own validation path; got {errors!r}'
        )

    def test_provenance_predicate_rejects_a_foreign_path(self) -> None:
        assert _is_agent_klabauter_vendored_schema(_SCHEMAS_DIR / 'debt-backlog.schema.json') is True
        assert _is_agent_klabauter_vendored_schema('/nowhere/debt-backlog.schema.json') is False


@pytest.mark.skipif(
    _DOE_REPO is None or not (_DOE_REPO / 'coordinator' / 'schemas').is_dir(),
    reason='the memo schemas are vendored from DoE; no DoE checkout is registered here',
)
class TestMemoCorpusRoots:
    """A memo resolves to its schema under either corpus root: state/cross-repo/ or legacy
    cross-repo/."""

    @pytest.mark.parametrize('path, expected', [
        ('cross-repo/inbox/2026-09-11-a-memo.md', 'cross-repo-memo'),
        ('state/cross-repo/inbox/2026-09-11-a-memo.md', 'cross-repo-memo'),
        ('cross-repo/archive/2026-09-11-a-memo.md', 'archived-memo'),
        ('state/cross-repo/archive/2026-09-11-a-memo.md', 'archived-memo'),
    ])
    def test_memo_path_resolves_under_either_root(self, path, expected) -> None:
        schemas = load_schemas(str(_DOE_REPO / 'coordinator' / 'schemas'))
        resolved = match_schema(path, None, schemas)
        assert resolved is not None
        assert resolved['schemaName'] == expected


class TestMultiLineQuotedScalars:
    """A quoted scalar spanning lines is one value, not a value plus phantom keys.

    coordinator-content-repo-em memo (example-retrieval-repo-ue-addon F15): a PreToolUse advisory reported
    `prime_exit_criterion.Review` and `census[3].Review` as additional properties on
    a plan whose frontmatter PyYAML accepts. Both lines sit inside a double-quoted
    scalar. The advisory is only the visible half — the parsed VALUE was truncated
    at the first newline with its opening quote still attached, which every reader
    of that field got.
    """

    @pytest.mark.parametrize('quote', ['"', "'"])
    def test_a_continuation_line_is_not_read_as_a_key(self, quote) -> None:
        doc = (
            '---\n'
            'title: t\n'
            f'statement: {quote}The falsifier goes red first.\n'
            f'  Review: the reviewer confirms it.{quote}\n'
            'tail: 3\n'
            '---\n\nbody\n'
        )
        fm = parse_frontmatter(doc)['frontmatter']

        assert 'Review' not in fm
        assert fm['statement'] == (
            'The falsifier goes red first. Review: the reviewer confirms it.'
        )
        assert fm['tail'] == 3, 'folding must stop at the closing quote'

    def test_the_fold_agrees_with_pyyaml(self) -> None:
        """DoE's mise-prep-gate reads these records through PyYAML. A parser that
        disagrees with the one enforcing the schema produces findings nobody can act
        on — the memo's actual complaint."""
        block = (
            'title: t\n'
            'statement: "one\n'
            '  two\n'
            '\n'
            '  three"\n'
            'n: 1\n'
        )
        parsed = parse_frontmatter(f'---\n{block}---\n\nbody\n')['frontmatter']

        assert parsed == yaml.safe_load(block)

    def test_an_unterminated_scalar_is_left_alone(self) -> None:
        """A record whose quote never closes is malformed, not a licence to swallow
        the document: the fold declines and the line parses as it always did."""
        doc = '---\ntitle: t\nstatement: "never closed\nn: 1\n---\n\nbody\n'

        fm = parse_frontmatter(doc)['frontmatter']

        assert fm['statement'] == '"never closed'
        assert fm['n'] == 1


def test_prose_carve_out_is_scoped_by_position() -> None:
    from coordinator_core.frontmatter.schema_validate import _is_prose_annotation_path

    assert _is_prose_annotation_path(("description",))
    assert _is_prose_annotation_path(("properties", "description", "description"))
    assert _is_prose_annotation_path(("items", "x-bump-note"))
    # A domain property named `description`, or instance data, is validation-bearing.
    assert not _is_prose_annotation_path(("properties", "description"))
    assert not _is_prose_annotation_path(("$defs", "description"))
    assert not _is_prose_annotation_path(("properties", "x", "const", "description"))
    assert not _is_prose_annotation_path(("properties", "x", "enum", 0, "description"))
    assert not _is_prose_annotation_path(("properties", "description", "pattern"))


class TestAnyOfConstDiscriminatorPicksBranchErrors:
    _SCHEMA = {
        'type': 'object',
        'properties': {'accepted': {'anyOf': [
            {
                'type': 'object',
                'required': ['source', 'pm_quote'],
                'properties': {'source': {'const': 'pm'}, 'pm_quote': {'type': 'string'}},
            },
            {
                'type': 'object',
                'required': ['source', 'ruling_ref'],
                'properties': {'source': {'const': 'apm'}, 'ruling_ref': {'type': 'string'}},
            },
        ]}},
    }

    def test_apm_arm_missing_ruling_ref_reports_ruling_ref(self) -> None:
        result = validate_frontmatter_obj({'accepted': {'source': 'apm'}}, self._SCHEMA)
        assert result['ok'] is False
        text = ' '.join(e['hint'] for e in result['errors'])
        assert 'ruling_ref' in text and 'pm_quote' not in text

    def test_undiscriminated_instance_keeps_first_branch_error_and_still_rejects(self) -> None:
        result = validate_frontmatter_obj({'accepted': {'source': 'other'}}, self._SCHEMA)
        assert result['ok'] is False
        assert 'pm_quote' in ' '.join(e['hint'] for e in result['errors'])


class TestCheckSchemaDriftBatch:
    """`check_schema_drift_batch` — the gating tamper-check over N schemas.

    Two properties: the process count is a constant of the call (one repo probe plus
    one `git cat-file --batch`), and per-entry verdicts survive the batching with
    "the comparison never ran" kept distinct from "the schema drifted"."""

    @staticmethod
    def _git(repo, *args) -> None:
        subprocess.run(
            ['git', '-C', str(repo), *args],
            check=True, capture_output=True, text=True, timeout=30,
            stdin=subprocess.DEVNULL, env=_isolated_git_env(Path(repo)),
            **no_console_creationflags(),
        )

    @pytest.fixture()
    def fake_doe(self, tmp_path: Path) -> Path:
        repo = tmp_path / 'DoE-fake'
        schemas = repo / 'coordinator' / 'schemas'
        schemas.mkdir(parents=True)
        for name in ('a.schema.json', 'b.schema.json', 'c.schema.json'):
            (schemas / name).write_bytes(f'{{"title": "{name}"}}\n'.encode())
        # A CRLF blob in git: the vendored LF copy of it must read as clean.
        (schemas / 'crlf.schema.json').write_bytes(b'{\r\n  "title": "crlf"\r\n}\r\n')
        self._git(repo, 'init', '-q')
        self._git(repo, 'config', 'user.email', 'test@example.invalid')
        self._git(repo, 'config', 'user.name', 'batch drift test')
        self._git(repo, 'config', 'core.autocrlf', 'false')
        self._git(repo, 'add', '-A')
        self._git(repo, 'commit', '-q', '-m', 'seed')
        return repo

    @pytest.fixture()
    def vendored(self, tmp_path: Path) -> Path:
        directory = tmp_path / 'vendored'
        directory.mkdir()
        for name in ('a.schema.json', 'b.schema.json', 'c.schema.json'):
            (directory / name).write_text(f'{{"title": "{name}"}}\n', encoding='utf-8')
        (directory / 'crlf.schema.json').write_bytes(b'{\n  "title": "crlf"\n}\n')
        return directory

    def test_spawn_count_is_two_whatever_the_set_size(
        self, fake_doe, vendored, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reset_foreign_repo_probe_memo()
        spawns = []
        real_run = subprocess.run

        def counting_run(argv, *args, **kwargs):
            spawns.append(list(argv))
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(subprocess, 'run', counting_run)

        one = check_schema_drift_batch([(vendored / 'a.schema.json', 'HEAD')], fake_doe)
        assert one == [None]
        assert len(spawns) == 2, f'one schema: {spawns}'

        spawns.clear()
        reset_foreign_repo_probe_memo()
        three = check_schema_drift_batch(
            [(vendored / n, 'HEAD') for n in
             ('a.schema.json', 'b.schema.json', 'c.schema.json')],
            fake_doe,
        )
        assert three == [None, None, None]
        assert len(spawns) == 2, f'three schemas: {spawns}'
        assert spawns[1][-2:] == ['cat-file', '--batch']

    def test_empty_set_spawns_nothing(self, fake_doe, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(*_a, **_k):
            raise AssertionError('an empty batch must not spawn')

        monkeypatch.setattr(subprocess, 'run', refuse)
        assert check_schema_drift_batch([], fake_doe) == []

    def test_crlf_blob_is_not_drift(self, fake_doe, vendored) -> None:
        reset_foreign_repo_probe_memo()
        assert check_schema_drift_batch(
            [(vendored / 'crlf.schema.json', 'HEAD')], fake_doe
        ) == [None]

    def test_verdicts_align_with_inputs_and_one_drift_does_not_hide_the_rest(
        self, fake_doe, vendored
    ) -> None:
        reset_foreign_repo_probe_memo()
        (vendored / 'b.schema.json').write_text('{"title": "tampered"}\n', encoding='utf-8')
        results = check_schema_drift_batch(
            [(vendored / 'a.schema.json', 'HEAD'),
             (vendored / 'b.schema.json', 'HEAD'),
             (vendored / 'c.schema.json', 'HEAD')],
            fake_doe,
        )
        assert results[0] is None and results[2] is None
        assert isinstance(results[1], SchemaDriftError)
        assert not isinstance(results[1], SchemaProbeUnavailableError)
        assert 'diverges' in str(results[1])

    def test_missing_object_is_that_entrys_drift_error(self, fake_doe, vendored) -> None:
        reset_foreign_repo_probe_memo()
        absent = vendored / 'not-in-doe.schema.json'
        absent.write_text('{}\n', encoding='utf-8')
        results = check_schema_drift_batch(
            [(vendored / 'a.schema.json', 'HEAD'), (absent, 'HEAD')], fake_doe
        )
        assert results[0] is None
        assert isinstance(results[1], SchemaDriftError)
        assert not isinstance(results[1], SchemaProbeUnavailableError)
        assert 'no such object' in str(results[1])

    def test_unreadable_clone_raises_probe_unavailable(self, tmp_path: Path, vendored) -> None:
        reset_foreign_repo_probe_memo()
        not_a_repo = tmp_path / 'not_a_repo'
        not_a_repo.mkdir()
        with pytest.raises(SchemaProbeUnavailableError):
            check_schema_drift_batch([(vendored / 'a.schema.json', 'HEAD')], not_a_repo)

    def test_incomplete_batch_raises_probe_unavailable(
        self, fake_doe, vendored, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reset_foreign_repo_probe_memo()
        monkeypatch.setattr(
            'coordinator_core.frontmatter.schema_validate.scoped_cat_file_batch',
            lambda *_a, **_k: None,
        )
        with pytest.raises(SchemaProbeUnavailableError, match='NOT a drift finding'):
            check_schema_drift_batch([(vendored / 'a.schema.json', 'HEAD')], fake_doe)

    def test_check_schema_drift_is_the_one_element_call(self, fake_doe, vendored) -> None:
        reset_foreign_repo_probe_memo()
        check_schema_drift(vendored / 'a.schema.json', fake_doe)
        (vendored / 'a.schema.json').write_text('{}\n', encoding='utf-8')
        with pytest.raises(SchemaDriftError, match='diverges'):
            check_schema_drift(vendored / 'a.schema.json', fake_doe)


class TestTreeWalkResultCache:
    def _walk(self, root, capsys):
        from coordinator_core.frontmatter.schema_validate import main as lint_main

        lint_main(['--root', str(root), '--json'])
        return json.loads(capsys.readouterr().out)

    def test_cached_verdict_is_replayed_and_invalidated_by_an_edit(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        (tmp_path / '.git').mkdir()
        plan = tmp_path / 'docs' / 'plans' / '2026-10-12-x.md'
        plan.parent.mkdir(parents=True)
        plan.write_text('---\nstatus: bogus\n---\nbody\n', encoding='utf-8')

        first = self._walk(tmp_path, capsys)
        from coordinator_core.frontmatter import lint_tree

        cache = tmp_path / '.git' / lint_tree._STORE_NAME
        assert cache.is_file()
        assert [v['file'] for v in first['violations']] == ['docs/plans/2026-10-12-x.md']
        assert self._walk(tmp_path, capsys) == first

        plan.write_text('---\nstatus: bogus\n---\nbody that changes the size\n', encoding='utf-8')
        os.utime(plan, ns=(1, 1))
        assert self._walk(tmp_path, capsys)['violations'][0]['file'] == 'docs/plans/2026-10-12-x.md'

        plan.write_text('no frontmatter at all\n', encoding='utf-8')
        assert self._walk(tmp_path, capsys)['violations'] != first['violations']


class TestArchiveSizingsGlobAlias:
    """archive/sizings/YYYY-MM/<id>.yaml routes to the same schema as state/sizings/<id>.yaml."""

    _ARCHIVED = 'archive/sizings/2026-08/2026-08-06-example.yaml'
    _HOT = 'state/sizings/2026-08-06-example.yaml'

    def test_json_schema_loader_path_selects_sizing_object(self) -> None:
        schemas = load_schemas(_SCHEMAS_DIR)
        for path in (self._ARCHIVED, self._HOT):
            matched = match_schema(path, None, schemas)
            assert matched is not None and matched['schemaName'] == 'sizing-object', path

    def test_yaml_loader_path_selects_schema(self, tmp_path: Path) -> None:
        (tmp_path / 'sizing-object.yaml').write_text(
            'schema: sizing-object\napplies_to: state/sizings/**/*.yaml\nrequired: []\n', encoding='utf-8')
        schemas = load_schemas(tmp_path)
        globs = [(e['glob'], e['schemaName']) for e in schemas['_byGlob']]
        assert ('state/sizings/**/*.yaml', 'sizing-object') in globs
        assert ('archive/sizings/*/*.yaml', 'sizing-object') in globs
        matched = match_schema(self._ARCHIVED, None, schemas)
        assert matched is not None and matched['schemaName'] == 'sizing-object'

    def test_unrelated_archive_path_unmatched(self) -> None:
        schemas = load_schemas(_SCHEMAS_DIR)
        matched = match_schema('archive/sizings/2026-08/sub/x.yaml', None, schemas)
        assert matched is None or matched['schemaName'] != 'sizing-object'

    def test_list_applies_to_still_fails_loud(self, tmp_path: Path) -> None:
        (tmp_path / 'bad.yaml').write_text(
            'schema: bad\napplies_to:\n  - state/sizings/*.yaml\n', encoding='utf-8')
        with pytest.raises(ValueError, match='applies_to must be a string'):
            load_schemas(tmp_path)

    def test_type_to_glob_keeps_primary_glob(self) -> None:
        from coordinator_core.frontmatter.schema_validate import build_type_to_glob
        assert build_type_to_glob(_SCHEMAS_DIR)['sizing-object'] == 'state/sizings/**/*.yaml'
