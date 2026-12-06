"""Tests for coordinator_core.ops.dispatch_emit.spine_read (C1)."""

from __future__ import annotations

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit.spine_read import (
    KNOWN_DISPOSITIONS,
    NON_DISPATCHABLE_DISPOSITIONS,
    UNDECLARED,
    DanglingDependencyError,
    InvalidFieldTypeError,
    InvalidRowIdError,
    MalformedDependencyEdgeError,
    SpineReadError,
    UnknownDispositionError,
    read_spine,
)

_HEADER = "# fixture plan\n\n## Tasks\n\n"


def _write_plan(tmp_path, body: str):
    path = tmp_path / "plan.md"
    path.write_text(_HEADER + "```yaml plan-tasks\n" + body + "\n```\n", encoding="utf-8")
    return path


def _plan_in(tmp_path, body: str):
    plans = tmp_path / "docs" / "plans"
    plans.mkdir(parents=True)
    path = plans / "2026-10-14-own.md"
    path.write_text(_HEADER + "```yaml plan-tasks\n" + body + "\n```\n", encoding="utf-8")
    return path


def _writes_of(tmp_path, writes: list):
    listed = "".join(f"    - {w}\n" for w in writes)
    body = f"- id: C1\n  title: t\n  surface: s\n  writes:\n{listed}"
    return read_spine(_plan_in(tmp_path, body))[0].writes


def test_own_plan_body_write_on_a_mixed_row_routes_to_the_evidence_sidecar(tmp_path: Path) -> None:
    writes = _writes_of(tmp_path, ["docs/plans/2026-10-14-own.md", "some/code.py"])
    assert writes == ["docs/plans/2026-10-14-own.evidence.yaml", "some/code.py"]


def test_a_row_writing_only_its_own_plan_body_is_left_alone(tmp_path: Path) -> None:
    writes = _writes_of(tmp_path, ["docs/plans/2026-10-14-own.md"])
    assert writes == ["docs/plans/2026-10-14-own.md"]


def test_another_plans_body_on_a_mixed_row_is_left_alone(tmp_path: Path) -> None:
    writes = _writes_of(tmp_path, ["docs/plans/2026-10-14-other.md", "some/code.py"])
    assert writes == ["docs/plans/2026-10-14-other.md", "some/code.py"]


def test_writes_declared_vs_undeclared(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: has writes
  surface: some/surface
  writes:
    - some/file.py
- id: C2
  title: no writes key at all
  surface: some/surface
- id: C3
  title: declared empty writes
  surface: some/surface
  writes: []
"""
    plan_path = _write_plan(tmp_path, body)
    rows = {row.id: row for row in read_spine(plan_path)}

    assert rows["C1"].writes == ["some/file.py"]
    assert rows["C2"].writes is UNDECLARED
    assert rows["C3"].writes == []
    # UNDECLARED is never None and never confusable with [] by identity.
    assert rows["C2"].writes is not None
    assert rows["C2"].writes != []


def test_writes_present_but_empty_value_collapses_to_undeclared(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: writes key present with no value
  surface: some/surface
  writes:
- id: C2
  title: writes key present with explicit null
  surface: some/surface
  writes: null
"""
    plan_path = _write_plan(tmp_path, body)
    rows = {row.id: row for row in read_spine(plan_path)}

    # A present-but-empty writes: value is a third state AC2 forbids — it
    # must collapse to the same UNDECLARED sentinel as an absent key, never
    # leak through as None.
    assert rows["C1"].writes is UNDECLARED
    assert rows["C2"].writes is UNDECLARED


def test_scalar_writes_raises_invalid_field_type_error(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: writes declared as a bare scalar, not a list
  surface: some/surface
  writes: some/file.py
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(InvalidFieldTypeError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "C1" in message
    assert "some/file.py" in message


def test_scalar_reads_raises_invalid_field_type_error(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: reads declared as a bare scalar, not a list
  surface: some/surface
  reads: some/file.py
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(InvalidFieldTypeError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "C1" in message
    assert "some/file.py" in message


def test_dangling_depends_on_raises(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: depends on a chunk that does not exist
  surface: some/surface
  depends_on:
    - chunk: C99
      gate_kind: epistemic-premise
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(DanglingDependencyError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "C1" in message
    assert "C99" in message


def test_dangling_depends_on_error_is_a_spine_read_error(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: depends on a chunk that does not exist
  surface: some/surface
  depends_on:
    - chunk: C99
      gate_kind: epistemic-premise
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(SpineReadError):
        read_spine(plan_path)


def test_truthy_non_list_depends_on_raises_a_spine_read_error(tmp_path: Path) -> None:
    # Review-B MAJOR (the actual regression): commit ab7df1af0's schema-shape
    # preflight fires on a TRUTHY non-list depends_on (e.g. a dict where a
    # list belongs) before spine_read's own `elif not isinstance(depends_on,
    # list)` check ever runs, raising MalformedDependencyEdgeError instead of
    # InvalidFieldTypeError -- but only once the row otherwise satisfies the
    # base schema's required fields (here: `change_kind`, matching
    # `test_schema_shape_preflight_raises_with_validator_message` above);
    # without it, the preflight's first hit is the unrelated missing-field
    # error and this module's own InvalidFieldTypeError check fires instead
    # (also a SpineReadError, but not the regression this test targets).
    # Either way is fine PROVIDED MalformedDependencyEdgeError is itself a
    # SpineReadError -- composition_graph.py's `except SpineReadError:
    # return undetermined(...)` sites must still catch it. Assert the
    # subclass relationship, not the concrete class: that is the actual
    # contract this test protects, and pinning only the concrete class would
    # let a future edit re-detach it from SpineReadError unnoticed.
    body = """\
- id: C1
  title: depends_on declared as a dict instead of a list
  change_kind: code-edit
  surface: some/surface
  depends_on:
    chunk: C1
    gate_kind: epistemic-premise
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(SpineReadError) as excinfo:
        read_spine(plan_path)
    assert isinstance(excinfo.value, MalformedDependencyEdgeError)


def test_resolvable_depends_on_succeeds(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: predecessor
  surface: some/surface
  writes:
    - some/file.py
- id: C2
  title: successor
  surface: some/surface
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
"""
    plan_path = _write_plan(tmp_path, body)
    rows = {row.id: row for row in read_spine(plan_path)}

    assert rows["C2"].depends_on == [{"chunk": "C1", "gate_kind": "output-consumption-runtime"}]


def test_absent_spine_block_raises_spine_read_error(tmp_path: Path) -> None:
    plan_path = tmp_path / "plan.md"
    plan_path.write_text("# fixture plan\n\nno tasks block here.\n", encoding="utf-8")

    with pytest.raises(SpineReadError):
        read_spine(plan_path)


def test_reads_and_depends_on_default_to_empty_list(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: minimal row
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)
    rows = read_spine(plan_path)

    assert rows[0].reads == []
    assert rows[0].depends_on == []


def test_duplicate_id_raises_invalid_row_id_error(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: first
  surface: some/surface
- id: C1
  title: duplicate of the first
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(InvalidRowIdError) as excinfo:
        read_spine(plan_path)

    assert "C1" in str(excinfo.value)


def test_missing_id_raises_invalid_row_id_error(tmp_path: Path) -> None:
    body = """\
- title: no id key at all
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(InvalidRowIdError):
        read_spine(plan_path)


def test_non_string_id_raises_invalid_row_id_error(tmp_path: Path) -> None:
    body = """\
- id: 123
  title: numeric id
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(InvalidRowIdError):
        read_spine(plan_path)


def test_falsy_scalar_reads_raises_instead_of_silently_coercing(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: reads declared as a falsy scalar
  surface: some/surface
  reads: 0
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(InvalidFieldTypeError) as excinfo:
        read_spine(plan_path)

    assert "C1" in str(excinfo.value)


def test_falsy_scalar_depends_on_raises_instead_of_silently_coercing(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: depends_on declared as a falsy scalar
  surface: some/surface
  depends_on: 0
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(InvalidFieldTypeError) as excinfo:
        read_spine(plan_path)

    assert "C1" in str(excinfo.value)


@pytest.mark.parametrize("disposition", sorted(NON_DISPATCHABLE_DISPOSITIONS))
def test_closed_disposition_rows_are_excluded(tmp_path: Path, disposition) -> None:
    body = f"""\
- id: C1
  title: closed row
  surface: some/surface
  disposition: {disposition}
- id: C2
  title: live row
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == {"C2"}


def test_open_and_absent_disposition_rows_are_kept(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: explicitly open
  surface: some/surface
  disposition: open
- id: C2
  title: absent disposition defaults to open
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == {"C1", "C2"}


def test_deferred_row_is_excluded_independent_of_disposition(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: deferred but otherwise open
  surface: some/surface
  deferred: true
- id: C2
  title: live row
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == {"C2"}


def test_em_performed_open_row_is_excluded_with_reason(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: EM sends the memos
  surface: some/surface
  performer: em
- id: C2
  title: live row
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)
    exclusions: list = []
    ids = {row.id for row in read_spine(plan_path, exclusions=exclusions)}

    assert ids == {"C2"}
    assert len(exclusions) == 1
    assert exclusions[0]["id"] == "C1" and exclusions[0]["reason"] == "em-performed"
    assert "em-discharge" in exclusions[0]["detail"]


def test_open_em_row_holds_its_dependents_until_resolved(tmp_path: Path) -> None:
    """An EM premise probe left open once let its dependents run before it:
    the rows it could void were built first."""
    body = """\
- id: C1
  title: EM probes the premise
  surface: some/surface
  performer: em
- id: C2
  title: build on the premise
  surface: some/surface
  depends_on:
    - chunk: C1
      gate_kind: epistemic-premise
"""
    plan_path = _write_plan(tmp_path, body)
    assert {row.id for row in read_spine(plan_path)} == set()

    resolved = body.replace("  performer: em\n", "  performer: em\n  disposition: coded\n")
    assert {row.id for row in read_spine(_write_plan(tmp_path, resolved))} == {"C2"}


def test_live_row_depends_on_filtered_row_does_not_raise_and_edge_is_stripped(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: shipped predecessor
  surface: some/surface
  disposition: coded
  writes:
    - some/file.py
- id: C2
  title: live successor depending on the shipped row
  surface: some/surface
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
"""
    plan_path = _write_plan(tmp_path, body)
    rows = {row.id: row for row in read_spine(plan_path)}

    assert set(rows) == {"C2"}
    assert rows["C2"].depends_on == []


def test_genuinely_dangling_referent_still_raises_after_filtering(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: shipped row, unrelated
  surface: some/surface
  disposition: coded
- id: C2
  title: depends on a chunk that never existed
  surface: some/surface
  depends_on:
    - chunk: C99
      gate_kind: epistemic-premise
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(DanglingDependencyError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "C2" in message


def test_external_gate_absent_blocks_key_and_no_evidence_excludes_row(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: blocked on another repo, no blocks key
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship first
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def test_external_gate_explicit_blocks_execution_excludes_row(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: blocked on another repo, explicit blocks
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship first
      blocks: execution
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def test_external_gate_blocks_ac_closure_does_not_exclude_row(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: only an acceptance criterion is gated
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship before the AC can close
      blocks: ac-closure
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == {"C1"}


def test_external_gate_with_closure_evidence_now_excludes_row(tmp_path: Path) -> None:
    # INVERTED by the joint gate-reader bump (2026-08-20). `closure_evidence`
    # is authored when the evidence has NOT arrived, so its natural content
    # describes what is being awaited -- and under the retired rule that
    # description cleared its own gate. Only `cleared: true` clears now.
    body = """\
- id: C1
  title: gate cleared
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship first
      blocks: execution
      closure_evidence: abc1234
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set(), (
        "a closure_evidence must no longer clear its own gate"
    )


def test_cleared_false_overrides_closure_evidence_and_excludes_row(tmp_path: Path) -> None:
    body = """- id: C1
  title: gate documented but NOT discharged
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their DR must be RATIFIED first
      blocks: execution
      cleared: false
      closure_evidence: >-
        Status only - the DR was authored but is still proposed.
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def test_cleared_absent_means_uncleared_whatever_evidence_is_named(tmp_path: Path) -> None:
    # The 1.9.0 bump was the additive half only and left `closure_evidence`
    # clearing on its own. The joint two-repo bump its x-bump-note deferred
    # has now landed, so absence of `cleared` means UNCLEARED -- which is what
    # the schema always said the field meant.
    body = """- id: C1
  title: gate cleared by evidence, no cleared key
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship first
      blocks: execution
      closure_evidence: abc1234
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set(), (
        "with no `cleared` key the gate is uncleared, whatever evidence it names"
    )


def test_cleared_non_true_value_does_not_clear(tmp_path: Path) -> None:
    # The fail-closed posture SURVIVES the bump and gets stronger. Before, a
    # malformed `cleared` fell through to closure_evidence and the row was
    # admitted; now only the literal True clears, so a malformed value cannot
    # clear a gate at all -- matching this module's posture for `blocks`.
    body = """- id: C1
  title: malformed cleared value
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship first
      blocks: execution
      cleared: "no"
      closure_evidence: abc1234
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set(), (
        "only the literal True clears; a malformed value cannot"
    )


def test_live_row_depends_on_gated_row_is_also_excluded(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: blocked predecessor
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship first
- id: C2
  title: live successor depending on the gated row
  surface: some/surface
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def test_transitive_dependent_of_gated_row_is_excluded_two_hops_out(tmp_path: Path) -> None:
    body = """\
- id: C1b
  title: gated predecessor
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship first
- id: C3
  title: depends directly on the gated row
  surface: some/surface
  depends_on:
    - chunk: C1b
      gate_kind: output-consumption-runtime
- id: C7
  title: depends on C3, two hops from the gate
  surface: some/surface
  depends_on:
    - chunk: C3
      gate_kind: output-consumption-runtime
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def test_transitively_gated_rows_are_reported_in_exclusions(tmp_path: Path) -> None:
    """DoE parity (emit-dispatch-workflow.py `_transitive_gate_closure`,
    commit aee52a6a5): a row excluded only because it `depends_on`, directly
    or through a chain, a gated row gets its own `exclusions` entry too --
    not only the row that carries the gate itself. Without this, a
    transitively-blocked row is correctly absent from the dispatched output
    AND absent from the exclusions ledger, indistinguishable from a row that
    never existed."""
    body = """\
- id: C1b
  title: gated predecessor
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship first
- id: C3
  title: depends directly on the gated row
  surface: some/surface
  depends_on:
    - chunk: C1b
      gate_kind: output-consumption-runtime
- id: C7
  title: depends on C3, two hops from the gate
  surface: some/surface
  depends_on:
    - chunk: C3
      gate_kind: output-consumption-runtime
"""
    plan_path = _write_plan(tmp_path, body)
    exclusions: list = []
    rows = read_spine(plan_path, exclusions=exclusions)

    assert rows == []
    by_id = {entry["id"]: entry for entry in exclusions}
    assert by_id["C1b"]["reason"] == "external_gate"
    assert by_id["C3"]["reason"] == "transitive_gate_closure"
    assert "C1b" in by_id["C3"]["detail"]
    assert by_id["C7"]["reason"] == "transitive_gate_closure"
    assert "C3" in by_id["C7"]["detail"] and "C1b" in by_id["C7"]["detail"]


def _closure_detail(tmp_path, root_fields: str) -> dict:
    body = f"""\
- id: C1
  title: root
  surface: some/surface
{root_fields}- id: C2
  title: dependent
  surface: some/surface
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
"""
    exclusions: list = []
    read_spine(_write_plan(tmp_path, body), exclusions=exclusions)
    return {e["id"]: e for e in exclusions}["C2"]


def test_closure_detail_names_external_gate_root(tmp_path: Path) -> None:
    entry = _closure_detail(
        tmp_path,
        "  external_gate:\n    - owner_repo: r\n      condition: c\n",
    )
    assert entry["reason"] == "transitive_gate_closure"
    assert (entry["root"], entry["root_reason"]) == ("C1", "external_gate")
    assert entry["detail"].startswith("transitively gated via depends_on -> C1")
    assert entry["detail"].endswith("; root C1 carries an uncleared external_gate")


def test_closure_detail_names_operator_root(tmp_path: Path) -> None:
    entry = _closure_detail(tmp_path, "  execution_mode: operator\n")
    assert entry["reason"] == "withheld_by_owed_dependency"
    assert (entry["root"], entry["root_reason"]) == ("C1", "operator")
    assert entry["detail"].endswith("; root C1 is execution_mode: operator")


def test_closure_detail_names_em_owed_root_not_gated(tmp_path: Path) -> None:
    entry = _closure_detail(tmp_path, "  performer: em\n")
    assert entry["reason"] == "withheld_by_owed_dependency"
    assert (entry["root"], entry["root_reason"]) == ("C1", "em-performed")
    assert "; root C1 is owed by the EM (" in entry["detail"]
    assert "em-discharge" in entry["detail"]
    assert entry["detail"].endswith("), not gated")


def test_closure_detail_names_memo_send_root_not_gated(tmp_path: Path) -> None:
    entry = _closure_detail(tmp_path, "  kind: memo-send\n  performer: em\n  memo_to: coordinator-content-repo\n  receipt: .coordinator-local/memo-outbox/sent/slug-x.md\n")
    assert entry["reason"] == "withheld_by_owed_dependency"
    assert (entry["root"], entry["root_reason"]) == ("C1", "memo-send")
    assert "; root C1 is owed by the EM (" in entry["detail"]
    assert entry["detail"].endswith("), not gated")
    assert "uncleared gate/operator mode" not in entry["detail"]


def test_coded_rows_dependent_is_still_promoted_with_edge_stripped(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: shipped predecessor
  surface: some/surface
  disposition: coded
- id: C2
  title: live successor depending on the shipped row
  surface: some/surface
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
"""
    plan_path = _write_plan(tmp_path, body)
    rows = {row.id: row for row in read_spine(plan_path)}

    assert set(rows) == {"C2"}
    assert rows["C2"].depends_on == []


def test_row_both_coded_and_gated_resolves_as_satisfied_not_blocked(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: shipped but with a stale uncleared gate
  surface: some/surface
  disposition: coded
  external_gate:
    - owner_repo: some-other-repo
      condition: stale, never cleared
- id: C2
  title: live successor
  surface: some/surface
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
"""
    plan_path = _write_plan(tmp_path, body)
    rows = {row.id: row for row in read_spine(plan_path)}

    assert set(rows) == {"C2"}
    assert rows["C2"].depends_on == []


def test_row_gated_with_blocks_ac_closure_is_still_scheduled(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: only an acceptance criterion is gated
  surface: some/surface
  external_gate:
    - owner_repo: some-other-repo
      condition: their thing must ship before the AC can close
      blocks: ac-closure
- id: C2
  title: live successor depending on the ac-closure-gated row
  surface: some/surface
  depends_on:
    - chunk: C1
      gate_kind: output-consumption-runtime
"""
    plan_path = _write_plan(tmp_path, body)
    rows = {row.id: row for row in read_spine(plan_path)}

    assert set(rows) == {"C1", "C2"}
    assert rows["C2"].depends_on == [{"chunk": "C1", "gate_kind": "output-consumption-runtime"}]


def test_external_gate_two_entries_one_cleared_one_uncleared_excludes_row(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: two gates, one cleared one not
  surface: some/surface
  external_gate:
    - owner_repo: repo-a
      condition: cleared already
      closure_evidence: def5678
    - owner_repo: repo-b
      condition: still open
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def test_malformed_external_gate_scalar_gates_without_raising(tmp_path: Path) -> None:
    """klabauter#43: a present-but-unparseable `external_gate` GATES the row.

    This shape -- the field declared as a bare scalar instead of a list --
    used to read as "no gate" and dispatch a row the plan had gated, which is
    fail-open on a gate. It still must not raise (a malformed plan is not a
    crash), so the no-raise half of this case is unchanged; what changed is
    that the row no longer comes back dispatchable.
    """
    body = """\
- id: C1
  title: external_gate declared as a bare string
  surface: some/surface
  external_gate: repo-a is blocking
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def test_malformed_external_gate_entry_bare_string_gates_without_raising(tmp_path: Path) -> None:
    """klabauter#43, second shape: a non-mapping list ENTRY gates the row too.

    Same fail-open class as the bare-scalar case above, and the same
    resolution: no raise, but the row is not dispatchable.
    """
    body = """\
- id: C1
  title: external_gate entry is a bare string, not a mapping
  surface: some/surface
  external_gate:
    - repo-a is blocking
"""
    plan_path = _write_plan(tmp_path, body)
    ids = {row.id for row in read_spine(plan_path)}

    assert ids == set()


def test_bare_string_depends_on_entry_raises_malformed_dependency_edge_error(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: depends_on entry is a bare string, not a mapping
  surface: some/surface
  depends_on:
    - C2
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(MalformedDependencyEdgeError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "C1" in message
    assert "C2" in message
    assert "None" not in message


def test_depends_on_entry_missing_chunk_key_raises_malformed_dependency_edge_error(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: depends_on entry has no chunk key
  surface: some/surface
  depends_on:
    - gate_kind: epistemic-premise
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(MalformedDependencyEdgeError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "C1" in message
    assert "None" not in message


def test_scalar_depends_on_entry_raises_malformed_dependency_edge_error(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: depends_on entry is a bare scalar
  surface: some/surface
  depends_on:
    - 3
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(MalformedDependencyEdgeError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "C1" in message
    assert "3" in message
    assert "None" not in message


def test_schema_shape_preflight_raises_with_validator_message(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: depends_on entry is a bare string, not a mapping
  change_kind: code-edit
  surface: some/surface
  depends_on:
    - C2
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(MalformedDependencyEdgeError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "depends_on[0]" in message
    assert "expected object, got str" in message


def test_schema_shape_preflight_catches_out_of_enum_gate_kind_for_free(tmp_path: Path) -> None:
    body = """\
- id: C0
  title: predecessor
  change_kind: code-edit
  surface: some/surface
- id: C1
  title: successor with an invalid gate_kind
  change_kind: code-edit
  surface: some/surface
  depends_on:
    - chunk: C0
      gate_kind: banana
"""
    plan_path = _write_plan(tmp_path, body)

    with pytest.raises(MalformedDependencyEdgeError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    assert "gate_kind" in message
    assert "banana" in message


def test_out_of_enum_gate_kind_passes_silently_when_other_required_fields_absent(tmp_path: Path) -> None:
    body = """\
- id: C0
  title: predecessor
  surface: some/surface
- id: C1
  title: successor with an invalid gate_kind
  surface: some/surface
  depends_on:
    - chunk: C0
      gate_kind: banana
"""
    plan_path = _write_plan(tmp_path, body)
    rows = {row.id: row for row in read_spine(plan_path)}

    assert rows["C1"].depends_on == [{"chunk": "C0", "gate_kind": "banana"}]


def test_unrecognized_blocks_value_still_excludes(tmp_path: Path) -> None:
    """A `blocks` value outside the schema enum resolves to execution.

    Fail-closed: only the literal ``ac-closure`` spares a row, so an author's
    typo cannot silently disarm the gate and re-admit the row to a wave.
    """
    body = """- id: C1
  title: gate whose blocks value is misspelled
  surface: some/surface
  external_gate:
    - owner_repo: coordinator-content-repo
      condition: their reader lands
      blocks: exection
"""
    plan_path = _write_plan(tmp_path, body)

    assert read_spine(plan_path) == []


def test_an_unknown_disposition_refuses_rather_than_dispatching(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: reconciled with a plausible but invalid word
  surface: some/surface
  disposition: shipped
- id: C2
  title: live row
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)
    with pytest.raises(UnknownDispositionError) as excinfo:
        read_spine(plan_path)
    message = str(excinfo.value)
    assert "'C1'" in message
    assert "'shipped'" in message
    assert "coded" in message


def test_unknown_disposition_error_is_a_spine_read_error(tmp_path: Path) -> None:
    body = """\
- id: C1
  title: bad value
  surface: some/surface
  disposition: complete
"""
    plan_path = _write_plan(tmp_path, body)
    with pytest.raises(SpineReadError):
        read_spine(plan_path)


@pytest.mark.parametrize("disposition", sorted(KNOWN_DISPOSITIONS))
def test_every_schema_disposition_is_accepted(tmp_path: Path, disposition) -> None:
    body = f"""\
- id: C1
  title: schema-legal row
  surface: some/surface
  disposition: {disposition}
- id: C2
  title: live row
  surface: some/surface
"""
    plan_path = _write_plan(tmp_path, body)
    read_spine(plan_path)


def test_operator_row_is_not_dispatched() -> None:
    from coordinator_core.ops.dispatch_emit.spine_read import _is_operator_row

    assert _is_operator_row({"execution_mode": "operator"}) is True


def test_exclusion_is_opt_in_so_no_existing_plan_changes_behaviour() -> None:
    """Absent, `agent`, null, and any unrecognised value all still dispatch.

    A typo must fail toward the OLD default. A row that vanishes from a wave
    map is far harder to notice than one dispatched to an agent that reports
    it cannot proceed, so `"Operator"` and `"human"` dispatch rather than
    silently pulling the row out of the run.
    """
    from coordinator_core.ops.dispatch_emit.spine_read import _is_operator_row

    for raw in ({}, {"execution_mode": "agent"}, {"execution_mode": None},
                {"execution_mode": "Operator"}, {"execution_mode": "human"}):
        assert _is_operator_row(raw) is False, raw


def test_operator_blocks_like_a_gate_not_like_a_deferral() -> None:
    """An operator row's work has NOT run at emit time, so a dependent
    dispatched now would run against work that does not exist. It must join
    `blocked_ids` (transitive) rather than `satisfied_ids` (edge-stripped)."""
    import inspect

    from coordinator_core.ops.dispatch_emit import spine_read

    src = inspect.getsource(spine_read.read_spine)
    import re

    assert re.search(r"_has_uncleared_execution_gate\(\s*raw\b[^;]*?\)\s*or _is_operator_row\(raw\)\s*or box_withhold", src)


def test_an_excluded_row_is_reported_not_silently_dropped() -> None:
    """Exclusion without surfacing is a silent skip, and for an operator row
    that is worse than the mis-dispatch the field exists to prevent."""
    from coordinator_core.ops.dispatch_emit.emit import _excluded_rows_narration

    out = _excluded_rows_narration([
        {"id": "C7", "reason": "operator", "detail": "execution_mode: operator — a human must run this row"},
    ])
    assert "C7" in out
    assert "DOES NOT RUN" in out
    assert "OWED WORK, not skipped work" in out
    assert "physically do" in out and "waiting on a human" not in out


def test_operator_rows_are_called_out_separately_from_other_exclusions() -> None:
    """A deferred row's work is done or dropped; an operator row's is owed."""
    from coordinator_core.ops.dispatch_emit.emit import _excluded_rows_narration

    out = _excluded_rows_narration([
        {"id": "C3", "reason": "deferred", "detail": "deferred: true"},
    ])
    assert "C3" in out
    assert "OWED WORK" not in out


def test_dependent_of_a_deferred_row_is_withheld_and_reported(tmp_path: Path) -> None:
    body = """\
- id: C9
  title: deferred predecessor
  surface: some/surface
  deferred: true
- id: C9f
  title: depends on the deferred row
  surface: some/surface
  depends_on:
    - chunk: C9
- id: C9h
  title: two hops from the deferred row
  surface: some/surface
  depends_on:
    - chunk: C9f
- id: C1
  title: independent
  surface: some/surface
"""
    exclusions: list = []
    rows = read_spine(_write_plan(tmp_path, body), exclusions=exclusions)

    assert [r.id for r in rows] == ["C1"]
    by_id = {e["id"]: e for e in exclusions}
    assert by_id["C9"]["reason"] == "deferred"
    assert by_id["C9f"]["reason"] == "withheld_by_deferred_dependency"
    assert by_id["C9h"]["reason"] == "withheld_by_deferred_dependency"
    assert "C9" in by_id["C9h"]["detail"]


def test_deferred_until_row_is_withheld_like_deferred_true(tmp_path: Path) -> None:
    body = """\
- id: C9
  title: held row
  surface: some/surface
  deferred_until:
    reason: waits on X
    revisit_trigger: X lands
- id: C9f
  title: depends on the held row
  surface: some/surface
  depends_on:
    - chunk: C9
- id: C1
  title: independent
  surface: some/surface
"""
    exclusions: list = []
    rows = read_spine(_write_plan(tmp_path, body), exclusions=exclusions)

    assert [r.id for r in rows] == ["C1"]
    by_id = {e["id"]: e for e in exclusions}
    assert by_id["C9"]["reason"] == "deferred"
    assert by_id["C9f"]["reason"] == "withheld_by_deferred_dependency"


def test_memo_close_route_names_every_delivered_elsewhere_field() -> None:
    from coordinator_core.ops.dispatch_emit.spine_read import memo_close_route

    for slug in ("topic", None):
        route = memo_close_route("C6", slug)
        for field in ("disposition delivered_elsewhere", "delivered_via memo", "disposition_ref", "disposition_detail"):
            assert field in route


def _kind_rows(kinds: dict) -> str:
    return "\n".join(
        f"- id: {rid}\n  title: row {rid}\n  change_kind: {kind}\n  surface: some/surface"
        for rid, kind in kinds.items()
    )


def test_every_invalid_change_kind_row_is_named_in_one_error(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.spine_read import InvalidChangeKindError

    plan_path = _write_plan(
        tmp_path, _kind_rows({"E1": "bogus-a", "E2": "bogus-b", "E3": "code-edit", "T1": "bogus-c"})
    )

    with pytest.raises(InvalidChangeKindError) as excinfo:
        read_spine(plan_path)

    message = str(excinfo.value)
    for rid in ("E1", "E2", "T1"):
        assert repr(rid) in message
    assert "'E3'" not in message


def test_a_single_invalid_change_kind_row_is_still_named(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit.spine_read import InvalidChangeKindError

    plan_path = _write_plan(tmp_path, _kind_rows({"E1": "code-edit", "E2": "bogus-b"}))

    with pytest.raises(InvalidChangeKindError, match="E2.*bogus-b"):
        read_spine(plan_path)
