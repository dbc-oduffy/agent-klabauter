"""
coordinator_core.distill.tests.test_manifest_schema

Tests for the distill-ceremony scope/disposal/curation manifest schema module
(schema_version 1).

Coverage:
  (a) schema_version_shape   — SCHEMA_VERSION is an int, first key on every make_* output
  (b) scope_roundtrip        — make_scope_manifest -> json dump/load -> validate clean
  (c) disposal_roundtrip     — make_disposal_manifest -> json dump/load -> validate clean
  (d) curation_roundtrip     — make_curation_status -> json dump/load -> validate clean
  (e) disposal_ac3_receipts  — eligible row with empty guards_run is a validation error
  (f) disposal_ac3_reason    — retained (eligible=False) row without retention_reason errors
  (g) disposal_verdict_enum  — an out-of-enum verdict is a validation error
  (h) stamp_sha_stability    — sha is IDENTICAL before/after a stamp-field-only edit (F3)
  (i) stamp_sha_drift        — sha CHANGES when a body field changes
  (j) stamp_all_or_none      — partial stamp (some but not all fields) is a validation error
  (k) stamp_helpers          — stamp_complete/stamp_absent/stamp_partial classify correctly
  (l) canonical_bytes_stable — canonical_manifest_bytes is stable under dict key-order shuffle
  (m) version_forward_fail   — check_schema_version raises on a newer-than-known version
  (n) version_match_silent   — check_schema_version is a silent no-op on a matching version
  (o) version_missing_fail   — check_schema_version raises when schema_version is absent
  (p) missing_field_errors   — each validate_* catches a missing top-level required field
  (q) admission_contract     — admission constants, not_admitted/deferred validation, fate-list disjointness

Spec backlink:
  coordinator_core/distill/manifest_schema.py
  docs/plans/2026-07-23-agent-klabauter-driven-ceremony-redesign.md § C9
"""

from __future__ import annotations

import json

import pytest

from coordinator_core.distill.manifest_schema import (
    SCHEMA_VERSION,
    STAMP_FIELDS,
    ManifestSchemaError,
    apply_stamp,
    canonical_manifest_bytes,
    check_schema_version,
    compute_manifest_sha,
    make_curation_status,
    make_disposal_manifest,
    make_disposal_row,
    make_guard_receipt,
    make_scan_stats,
    make_scope_manifest,
    stamp_absent,
    stamp_complete,
    stamp_partial,
    validate_curation_status,
    validate_disposal_manifest,
    validate_scope_manifest,
)


def _sample_scope_manifest() -> dict:
    return make_scope_manifest(
        run_id="2026-07-23-10h00",
        batches=[["docs/plans/a.md", "docs/plans/b.md"], ["docs/plans/c.md"]],
        wiki_dirs=["docs/wiki"],
        wiki_slugs=["docs/wiki/some-guide.md"],
        cohorts={"harvest": ["docs/plans/a.md"], "sidecars": ["docs/plans/a-check.md"]},
    )


def _sample_disposal_manifest() -> dict:
    eligible_row = make_disposal_row(
        path="docs/plans/old-plan.md",
        artifact_class="plan",
        guards_run=[
            make_guard_receipt("active_reference", "pass", "no refs in docs/ tasks/ archive/"),
            make_guard_receipt("commitment_closure", "pass", "no open commitments"),
        ],
        eligible=True,
        log_row="- docs/plans/old-plan.md -> DISTILLED, wiki (run: 2026-07-23-10h00)",
    )
    retained_row = make_disposal_row(
        path="docs/plans/live-plan.md",
        artifact_class="plan",
        guards_run=[make_guard_receipt("active_reference", "block", "referenced by state/handoffs/x.md")],
        eligible=False,
        retention_reason="active-reference guard blocked",
        log_row="",
    )
    scan_stats = make_scan_stats(total_scanned=2, eligible_count=1, retained_count=1)
    return make_disposal_manifest(
        run_id="2026-07-23-10h00",
        rows=[eligible_row, retained_row],
        scan_stats=scan_stats,
        mass_throttle=False,
    )


def _sample_curation_status() -> dict:
    return make_curation_status(
        run_id="2026-07-23-10h00",
        generated_at="2026-07-23T10:00:00Z",
        artifacts={
            "docs/plans/a.md": {
                "harvested": True,
                "ripe": False,
                "prunable": True,
                "blocked_by": [],
                "last_touched": "2026-07-20T00:00:00Z",
            },
        },
        unharvested_ripe_count=3,
        last_run_id="2026-07-22-23h38",
        last_run_age_seconds=3600.0,
        prunable=[{"path": "docs/plans/a.md", "reasons": ["harvested", "actioned"]}],
    )


def test_schema_version_is_int_and_first_key():
    assert isinstance(SCHEMA_VERSION, int)
    for manifest in (_sample_scope_manifest(), _sample_disposal_manifest(), _sample_curation_status()):
        keys = list(manifest.keys())
        assert keys[0] == "schema_version"
        assert manifest["schema_version"] == SCHEMA_VERSION


def test_scope_manifest_roundtrip():
    manifest = _sample_scope_manifest()
    reloaded = json.loads(json.dumps(manifest))
    assert validate_scope_manifest(reloaded) == []


def test_scope_manifest_mechanical_key_only_when_supplied():
    assert "mechanical" not in _sample_scope_manifest()
    row = {"path": "cross-repo/archive/x.md", "cohort": "memos", "mechanical_fate": "ephemeral"}
    manifest = make_scope_manifest("r", [], [], [], mechanical=[row])
    assert manifest["mechanical"] == [row]
    assert validate_scope_manifest(json.loads(json.dumps(manifest))) == []


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-list",
        ["not-a-dict"],
        [{"path": "", "mechanical_fate": "ephemeral"}],
        [{"path": "a.md", "mechanical_fate": "delete-it"}],
        [{"path": "a.md"}],
    ],
)
def test_scope_manifest_rejects_malformed_mechanical(bad):
    manifest = _sample_scope_manifest()
    manifest["mechanical"] = bad
    assert any("mechanical" in e for e in validate_scope_manifest(manifest))


_PROGRESS = {"remaining": 4, "unscanned": 0, "scan_complete": True, "decided_by_op": {"logged": 2, "sidecars": 1}}


def test_scope_manifest_progress_key_only_when_supplied():
    assert "progress" not in _sample_scope_manifest()
    manifest = make_scope_manifest("r", [], [], [], progress=_PROGRESS)
    assert manifest["progress"] == _PROGRESS
    assert validate_scope_manifest(json.loads(json.dumps(manifest))) == []


@pytest.mark.parametrize(
    "bad",
    [
        "not-a-dict",
        {**_PROGRESS, "remaining": -1},
        {**_PROGRESS, "remaining": True},
        {**_PROGRESS, "unscanned": "3"},
        {**_PROGRESS, "scan_complete": "yes"},
        {**_PROGRESS, "decided_by_op": {"logged": "2"}},
        {"remaining": 0, "unscanned": 0, "scan_complete": True},
    ],
)
def test_scope_manifest_rejects_malformed_progress(bad):
    manifest = _sample_scope_manifest()
    manifest["progress"] = bad
    assert any("progress" in e for e in validate_scope_manifest(manifest))


def test_disposal_manifest_roundtrip():
    manifest = _sample_disposal_manifest()
    reloaded = json.loads(json.dumps(manifest))
    assert validate_disposal_manifest(reloaded) == []


def test_curation_status_roundtrip():
    manifest = _sample_curation_status()
    reloaded = json.loads(json.dumps(manifest))
    assert validate_curation_status(reloaded) == []


def test_disposal_eligible_row_requires_nonempty_guards_run():
    manifest = _sample_disposal_manifest()
    manifest["rows"][0]["guards_run"] = []
    errors = validate_disposal_manifest(manifest)
    assert any("guards_run" in e and "non-empty" in e for e in errors)


def test_disposal_retained_row_requires_retention_reason():
    manifest = _sample_disposal_manifest()
    del manifest["rows"][1]["retention_reason"]
    errors = validate_disposal_manifest(manifest)
    assert any("retention_reason" in e for e in errors)


def test_disposal_guard_receipt_verdict_enum():
    manifest = _sample_disposal_manifest()
    manifest["rows"][0]["guards_run"][0]["verdict"] = "maybe"
    errors = validate_disposal_manifest(manifest)
    assert any("verdict" in e for e in errors)


def test_stamp_field_only_edit_preserves_sha():
    manifest = _sample_disposal_manifest()
    sha_before = compute_manifest_sha(manifest)
    stamped = apply_stamp(manifest, by="dónal", at="2026-07-23T10:05:00Z", sha=sha_before, note="approved")
    sha_after = compute_manifest_sha(stamped)
    assert sha_before == sha_after
    assert stamped["disposal_authorized_sha"] == sha_before


def test_body_field_edit_changes_sha():
    manifest = _sample_disposal_manifest()
    sha_before = compute_manifest_sha(manifest)
    mutated = dict(manifest)
    mutated["mass_throttle"] = True
    sha_after = compute_manifest_sha(mutated)
    assert sha_before != sha_after


def test_partial_stamp_is_validation_error():
    manifest = _sample_disposal_manifest()
    manifest["disposal_authorized_by"] = "dónal"
    errors = validate_disposal_manifest(manifest)
    assert any("all-four-or-none" in e for e in errors)


def test_stamp_classification_helpers():
    manifest = _sample_disposal_manifest()
    assert stamp_absent(manifest)
    assert not stamp_complete(manifest)
    assert not stamp_partial(manifest)

    manifest["disposal_authorized_by"] = "dónal"
    assert stamp_partial(manifest)
    assert not stamp_absent(manifest)
    assert not stamp_complete(manifest)

    full = apply_stamp(
        _sample_disposal_manifest(), by="dónal", at="2026-07-23T10:05:00Z", sha="abc123", note="approved"
    )
    assert stamp_complete(full)
    assert not stamp_absent(full)
    assert not stamp_partial(full)


def test_canonical_bytes_stable_under_key_order():
    manifest = _sample_disposal_manifest()
    shuffled = {k: manifest[k] for k in reversed(list(manifest.keys()))}
    assert canonical_manifest_bytes(manifest) == canonical_manifest_bytes(shuffled)


def test_check_schema_version_raises_on_forward_version():
    manifest = _sample_disposal_manifest()
    manifest["schema_version"] = SCHEMA_VERSION + 1
    with pytest.raises(ManifestSchemaError):
        check_schema_version(manifest)


def test_check_schema_version_silent_on_match():
    manifest = _sample_disposal_manifest()
    assert check_schema_version(manifest) is None


def test_check_schema_version_raises_on_missing():
    manifest = _sample_disposal_manifest()
    del manifest["schema_version"]
    with pytest.raises(ManifestSchemaError):
        check_schema_version(manifest)


@pytest.mark.parametrize(
    "builder,validator,field_to_drop",
    [
        (_sample_scope_manifest, validate_scope_manifest, "wiki_slugs"),
        (_sample_disposal_manifest, validate_disposal_manifest, "scan_stats"),
        (_sample_curation_status, validate_curation_status, "unharvested_ripe_count"),
    ],
)
def test_missing_required_field_is_caught(builder, validator, field_to_drop):
    manifest = builder()
    del manifest[field_to_drop]
    errors = validator(manifest)
    assert any(field_to_drop in e for e in errors)


def test_admission_constants_price_a_batch_and_synthesis_against_the_run_budget():
    from coordinator_core.contract import run_budget
    from coordinator_core.distill import manifest_schema as s
    from coordinator_core.ops.distill_scope import SCAN_BATCH_BYTE_BUDGET

    assert s.PLAN_ADMISSION_MIN_BYTES == 12_000 and s.GUIDE_BYTE_BUDGET == 48_000
    assert s.VALID_ADMISSION_REASONS == {"below_admission", "not_log_cited", "already_captured"}
    assert not hasattr(s, "DISTILL_MAX_DISPATCHES") and not hasattr(s, "DISTILL_MAX_TOKENS")
    assert not hasattr(s, "ADMISSION_MAX_SCAN_BATCHES")
    # a scan batch: one agent over byte budget + guide budget, bytes/4
    assert s.SCAN_BATCH_AGENTS == 1
    assert s.SCAN_BATCH_TOKENS == (SCAN_BATCH_BYTE_BUDGET + s.GUIDE_BYTE_BUDGET) // 4
    assert not [n for n in dir(s) if n.startswith("LOAD_RELAY")]
    assert not [n for n in dir(s) if n.startswith("SYNTHESIS_PER_FILE")]
    # measured by run wf_5a4c799e-a90 (DoE 676f68b457): synth 93_713 over 26 topics; the judgment-corpus
    # writer is off the default path (DoE 016d51a57e), so the default slice carries no fixed synth term
    assert s.SYNTHESIS_FIXED_TOKENS == 0 and s.SYNTHESIS_FIXED_AGENTS == 0
    assert s.SYNTHESIS_PER_TOPIC_TOKENS == 93_713 // 26 == 3_604
    assert s.SYNTHESIS_TOPICS_PER_AGENT == 13
    assert (s.SYNTHESIS_CORPUS_FILES, s.SYNTHESIS_CORPUS_TOPICS) == (30, 26)
    assert not hasattr(s, "SYNTHESIS_PER_TOPIC_AGENTS") and not hasattr(s, "SYNTHESIS_PER_TOPIC_MINUTES")
    cap = run_budget.load("distill")
    fixed = run_budget.UnitCost(
        s.SYNTHESIS_FIXED_AGENTS,
        s.SYNTHESIS_FIXED_TOKENS,
        s.SYNTHESIS_FIXED_MINUTES,
    )
    one = run_budget.UnitCost(s.SCAN_BATCH_AGENTS, s.SCAN_BATCH_TOKENS, s.SCAN_BATCH_MINUTES)
    topic = run_budget.UnitCost(0, s.SYNTHESIS_PER_TOPIC_TOKENS, 0)
    # the fixed term, one scan agent and a full synth call fit every cap
    assert fixed.tokens <= cap.tokens
    assert fixed.agents + one.agents + 1 <= cap.agents
    assert fixed.minutes + s.SYNTHESIS_PER_CALL_MINUTES <= cap.minutes
    by_tokens = (cap.tokens - fixed.tokens) // topic.tokens
    assert by_tokens >= s.SYNTHESIS_TOPICS_PER_AGENT
    assert run_budget.fit_units(cap, fixed, topic, 1000) == by_tokens
    assert run_budget.fit_units(cap, fixed, one, 100) >= 1


def test_scope_manifest_admission_keys_only_when_supplied_and_valid():
    assert "not_admitted" not in _sample_scope_manifest() and "deferred" not in _sample_scope_manifest()
    manifest = make_scope_manifest(
        "r", [["a.md"]], [], [],
        not_admitted=[{"path": "b.md", "cohort": "plans", "reason": "below_admission"}],
        deferred=[{"path": "c.md", "cohort": "plans"}],
    )
    assert manifest["not_admitted"][0]["reason"] == "below_admission"
    assert manifest["deferred"] == [{"path": "c.md", "cohort": "plans"}]
    assert validate_scope_manifest(manifest) == []


@pytest.mark.parametrize(
    "key,bad",
    [
        ("not_admitted", [{"path": "b.md", "cohort": "plans", "reason": "because"}]),
        ("not_admitted", [{"path": "b.md", "cohort": "plans"}]),
        ("not_admitted", [{"path": "", "cohort": "plans", "reason": "below_admission"}]),
        ("deferred", [{"path": "", "cohort": "plans"}]),
        ("deferred", "c.md"),
    ],
)
def test_scope_manifest_rejects_malformed_admission_rows(key, bad):
    manifest = _sample_scope_manifest()
    manifest[key] = bad
    assert any(key in e for e in validate_scope_manifest(manifest))


@pytest.mark.parametrize("other", ["mechanical", "not_admitted", "deferred"])
def test_scope_manifest_refuses_a_path_in_two_fate_lists(other):
    row = {"path": "docs/plans/a.md", "cohort": "plans", "reason": "not_log_cited", "mechanical_fate": "ephemeral"}
    manifest = _sample_scope_manifest()
    manifest[other] = [row]
    assert any("docs/plans/a.md" in e and "both" in e for e in validate_scope_manifest(manifest))


def test_scope_manifest_disjoint_lists_validate_clean():
    manifest = make_scope_manifest(
        "r", [["a.md"]], [], [],
        mechanical=[{"path": "m.md", "mechanical_fate": "ephemeral"}],
        not_admitted=[{"path": "n.md", "cohort": "p", "reason": "already_captured"}],
        deferred=[{"path": "d.md", "cohort": "p"}],
    )
    assert validate_scope_manifest(manifest) == []
