"""The next-action digest carries the review re-verify verdict into inline_review, and only then."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import emit, wake_digest
from coordinator_core.ops.dispatch_emit.landing_targeted_tests import REVERIFY_KEY

_BASE = {
    "prep": "_reviewPrep",
    "wave": "_reviewWave",
    "delivery": "_deliveryVerdict",
    "bookkeeping_stem": "'stem'",
    "plan_id_literal": "null",
}


def _params(review_vars):
    return wake_digest.next_action_parts(
        has_commit_request=True, review_vars=review_vars, test_var=None, falsifier_var=None,
        verification_var="_verifications", test_absent_status="not_run",
    )[2]


def test_reverify_binding_emits_the_key_with_only_the_fields_the_gate_reads():
    params = _params({**_BASE, "reverify": "_reviewReverify"})
    assert f"{REVERIFY_KEY}: (_reviewReverify ? {{ status_before:" in params
    assert "status_after: _reviewReverify.status_after ?? null" in params
    assert "failing: _reviewReverify.failing ?? []" in params
    assert "tests: v.tests ?? []" in params
    assert "sidecar" not in params.split(f"{REVERIFY_KEY}:", 1)[1].split("held:", 1)[0]


def test_without_the_binding_the_key_is_absent():
    assert REVERIFY_KEY + ":" not in _params(dict(_BASE))


def test_brief_items_unmet_yields_to_the_criterion_judge_only_when_one_is_bound():
    review_vars = {**_BASE, "integration": "_i"}
    kw = dict(
        chunks=["C1"], width={"rows": 1, "max_concurrent_rows": 1, "critical_path_rows": 1, "runtime_cap_on_emitting_host": 2},
        plan_path=None, deliverable_id=None, run_base_sha=None, test_var=None, test_absent_status="not_run",
        test_absent_note=None, verification_var="_verifications", skipped_rows=[], review_vars=review_vars,
        has_commit_request=True,
    )
    judged = wake_digest.completion_return_js(falsifier_var="_f", **kw)
    unjudged = wake_digest.completion_return_js(falsifier_var=None, **kw)
    assert "_f.register_rows.some(r => r && r.id === u && r.status === 'met')" in judged
    assert "register_rows.some(r => r && r.id === u" not in unjudged
    assert "'brief items unmet'" in judged and "'brief items unmet'" in unjudged


def test_brief_items_unmet_uses_the_read_only_verifier_when_a_bookkeeping_session_is_bound():
    review_vars = {**_BASE, "integration": "_i"}
    kw = dict(
        chunks=["C1"], width={"rows": 1, "max_concurrent_rows": 1, "critical_path_rows": 1, "runtime_cap_on_emitting_host": 2},
        plan_path=None, deliverable_id=None, run_base_sha=None, test_var=None, test_absent_status="not_run",
        test_absent_note=None, verification_var="_verifications", skipped_rows=[], review_vars=review_vars,
        has_commit_request=True,
    )
    judged = wake_digest.completion_return_js(falsifier_var="_f", session_id="fixture", **kw)
    unjudged = wake_digest.completion_return_js(falsifier_var=None, **kw)
    assert "await engineOp('dispatch.review_conformance'" in judged
    assert "_proof?.verified === true" in judged
    assert "dispatch.review_conformance" not in unjudged
    assert "'brief items unmet'" in judged and "'brief items unmet'" in unjudged


def test_review_stage_vars_binds_reverify_on_the_plan_route():
    class _Review:
        integration = None

    out = emit.review_stage_vars(_Review(), bookkeeping_stem_literal="'s'", plan_id_literal="null")
    assert out["reverify"] == "_reviewReverify"
