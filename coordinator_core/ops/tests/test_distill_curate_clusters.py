"""
coordinator_core.ops.tests.test_distill_curate_clusters

Tests for the distill.curate_clusters COMPUTE_ONLY op (deterministic
keep/normalize/merge/drop gate over a {system_tag: count} map).

Fixtures are drawn from the live-run evidence cited in the dispatch brief:
  - three naming conventions (kebab-slug, dotted namespace, Title-Case prose)
  - the performance-* (9 tags) and git-* (8 tags) fragmentation families
  - the N/A placeholder
  - bare-abstraction catch-alls (meta, coordination, governance, ...)
  - a synonym-denylist-trap case: "stewardship", a bare catch-all NOT present
    in any hardcoded word list, which must still be caught structurally.

Spec backlink: coordinator_core/ops/distill_curate_clusters.py
"""

from __future__ import annotations

import asyncio

import pytest

import coordinator_core.ops  # noqa: F401 -- import for side effect: registers every op, incl. distill.curate_clusters (see _EAGER_OP_MODULES)
from coordinator_core import ipc
from coordinator_core.ops.distill_curate_clusters import (
    _BARE_ABSTRACTION_VOCAB,
    _handler,
    curate_clusters,
)


def test_kebab_slug_already_canonical_keeps() -> None:
    result = curate_clusters({"git-safety": 5})
    v = result["verdicts"][0]
    assert v["verdict"] == "keep"
    assert v["canonical_slug"] == "git-safety"
    assert result["degraded"] is False


def test_dotted_namespace_normalizes() -> None:
    result = curate_clusters({"agent-klabauter.ops.fleet-archival": 4})
    v = result["verdicts"][0]
    assert v["verdict"] == "normalize"
    assert v["canonical_slug"] == "agent-klabauter-ops-fleet-archival"


def test_title_case_prose_normalizes() -> None:
    result = curate_clusters({"Hook contract model": 3})
    v = result["verdicts"][0]
    assert v["verdict"] == "normalize"
    assert v["canonical_slug"] == "hook-contract-model"


def test_performance_fragmentation_family_merges_into_largest() -> None:
    tags = {
        "performance-characteristics": 3,
        "performance-optimization": 6,
        "performance-analysis": 2,
        "performance-budgets": 1,
        "performance-regression": 1,
        "performance-latency": 1,
        "performance-profiling": 1,
        "performance-diagnostic": 1,
    }
    result = curate_clusters(tags)
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["performance-optimization"]["verdict"] == "keep"
    for tag in tags:
        if tag == "performance-optimization":
            continue
        assert by_tag[tag]["verdict"] == "merge"
        assert by_tag[tag]["merge_target"] == "performance-optimization"


def test_git_fragmentation_family_merges() -> None:
    tags = {
        "git-safety": 4,
        "git-guards": 3,
        "git-mechanics": 2,
        "git-safety-audit": 1,
        "git-commit-hazards": 1,
        "git-index-guard": 1,
        "git-index-management": 1,
        "git-optimization": 1,
    }
    result = curate_clusters(tags)
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["git-safety"]["verdict"] == "keep"
    assert by_tag["git-mechanics"]["verdict"] == "merge"
    assert by_tag["git-mechanics"]["merge_target"] == "git-safety"


def test_na_placeholder_drops() -> None:
    result = curate_clusters({"N/A": 2})
    v = result["verdicts"][0]
    assert v["verdict"] == "drop"
    assert v["canonical_slug"] is None
    assert "placeholder" in v["reason"]


def test_empty_and_tbd_placeholders_drop() -> None:
    result = curate_clusters({"": 1, "tbd": 1, "unknown": 1})
    for v in result["verdicts"]:
        assert v["verdict"] == "drop"


def test_bare_abstraction_catchalls_are_kept_never_dropped_for_no_sibling() -> None:
    tags = {"meta": 5, "coordination": 3, "governance": 2, "ordering": 1}
    result = curate_clusters(tags)
    for v in result["verdicts"]:
        assert v["verdict"] == "keep", v
        assert v["drop_cause"] is None
        assert "no compound domain-qualifier sibling" in v["reason"]
    assert result["counts"]["drop"] == 0


def test_synonym_denylist_trap_is_closed() -> None:
    assert "stewardship" not in _BARE_ABSTRACTION_VOCAB
    result = curate_clusters({"stewardship": 40})
    v = result["verdicts"][0]
    assert v["verdict"] == "keep"
    assert "no compound domain-qualifier sibling" in v["reason"]


def test_bare_token_with_compound_sibling_merges_not_drops() -> None:
    """A bare tag sharing a leading token with a COMPOUND sibling has a real
    structural home — discovered by shared prefix, not by name lookup."""
    tags = {"coordination": 3, "coordination-ledger": 5}
    result = curate_clusters(tags)
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["coordination-ledger"]["verdict"] == "keep"
    assert by_tag["coordination"]["verdict"] == "merge"
    assert by_tag["coordination"]["merge_target"] == "coordination-ledger"


def test_singleton_no_merge_target_drops() -> None:
    result = curate_clusters({"distillation-log-schema": 1}, keep_threshold=2)
    v = result["verdicts"][0]
    assert v["verdict"] == "drop"
    assert "no merge target" in v["reason"]


def test_singleton_above_threshold_keeps() -> None:
    result = curate_clusters({"distillation-log-schema": 2}, keep_threshold=2)
    v = result["verdicts"][0]
    assert v["verdict"] == "keep"


def test_shape_drift_variants_of_same_slug_fold_together() -> None:
    """Two raw tags that normalize to the IDENTICAL slug (pure shape drift,
    no distinct sibling) both resolve "normalize"/"keep" against that one
    slug; a raw tag whose normalized slug DIFFERS (a genuine sibling in the
    same leading-token family, e.g. "...-scope" vs "...-trail") is a MERGE,
    not a normalize — shape-drift and family-merge are orthogonal axes."""
    tags = {"review-trail": 2, "Review-Trail": 1, "review_trail_safety": 1}
    result = curate_clusters(tags, keep_threshold=2)
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["review-trail"]["verdict"] == "keep"
    assert by_tag["Review-Trail"]["verdict"] == "normalize"
    assert by_tag["Review-Trail"]["canonical_slug"] == "review-trail"
    assert by_tag["review_trail_safety"]["verdict"] == "merge"
    assert by_tag["review_trail_safety"]["merge_target"] == "review-trail"


def test_determinism_same_input_twice_identical_output() -> None:
    tags = {
        "git-safety": 4,
        "git-guards": 3,
        "performance-optimization": 6,
        "performance-analysis": 2,
        "N/A": 2,
        "meta": 1,
        "agent-klabauter.ops.fleet-archival": 4,
        "Hook contract model": 3,
        "distillation-log-schema": 1,
    }
    r1 = curate_clusters(tags)
    r2 = curate_clusters(tags)
    assert r1 == r2


def test_empty_input_is_loudly_degraded_not_a_clean_zero() -> None:
    result = curate_clusters({})
    assert result["degraded"] is True
    assert result["verdicts"] == []
    assert result["counts"]["total"] == 0


def test_non_dict_input_is_degraded() -> None:
    result = curate_clusters(None)  # type: ignore[arg-type]
    assert result["degraded"] is True
    result2 = curate_clusters("not-a-dict")  # type: ignore[arg-type]
    assert result2["degraded"] is True


def test_removing_bare_abstraction_vocab_changes_no_verdict() -> None:
    """Asserts the closed word list is SECONDARY/annotation-only, per the
    module docstring's discriminator section — it must never be the gating
    mechanism. Simulated by comparing against a tag not in the list
    (test_synonym_denylist_trap_is_closed) producing an identical verdict
    shape (same verdict, same reason-substring) to one that IS in the list."""
    in_list = curate_clusters({"meta": 5})["verdicts"][0]
    not_in_list = curate_clusters({"stewardship": 5})["verdicts"][0]
    assert in_list["verdict"] == not_in_list["verdict"] == "keep"
    core_reason = "bare token, no compound domain-qualifier sibling in the corpus (kept; homes downstream)"
    assert core_reason in in_list["reason"]
    assert core_reason in not_in_list["reason"]


def test_misc_and_other_reach_the_bare_token_path_not_the_placeholder_drop() -> None:
    """"misc"/"other" are not in `_PLACEHOLDER_VALUES`: they reach the structural
    bare-token path (verdict "keep", no drop_cause), with the closed vocab list
    only annotating the reason string."""
    result = curate_clusters({"misc": 5, "other": 3})
    verdicts = {v["tag"]: v for v in result["verdicts"]}
    for tag in ("misc", "other"):
        assert verdicts[tag]["verdict"] == "keep"
        assert verdicts[tag]["drop_cause"] is None
        assert "bare token, no compound domain-qualifier sibling" in verdicts[tag]["reason"]
        assert "also matches the closed bare-abstraction word list" in verdicts[tag]["reason"]


def test_downstream_consumer_contract_drop_and_merge_fields() -> None:
    """Enforces the module docstring's Downstream-consumer contract, ratified
    2026-08-06 with coordinator-content-repo-em: their /distill C3 leg logs each dropped
    nugget as EPHEMERAL-with-reason, and their clustering resolves a merged tag
    to its destination — so drop-set enumerability, drop `reason` presence, and
    `merge_target` presence are a stability commitment to a named sibling
    consumer, not incidental output. Exercises both drop paths and the merge path."""
    tag_counts = {
        "N/A": 1,
        "stewardship": 4,
        "audit-trail": 1,
        "git-safety": 5,
        "git-mechanics": 2,
    }
    result = curate_clusters(tag_counts, keep_threshold=2)
    assert result["degraded"] is False

    assert len(result["verdicts"]) == len(tag_counts)
    assert {v["tag"] for v in result["verdicts"]} == set(tag_counts)

    dropped = [v for v in result["verdicts"] if v["verdict"] == "drop"]
    assert {v["tag"] for v in dropped} == {"N/A", "audit-trail"}
    for v in dropped:
        assert isinstance(v["reason"], str) and v["reason"].strip()

    merged = [v for v in result["verdicts"] if v["verdict"] == "merge"]
    assert merged, "fixture must exercise the merge path"
    for v in merged:
        assert v["merge_target"], "a merge verdict must name its destination"
        assert v["canonical_slug"] != v["merge_target"]
    assert merged[0]["merge_target"] == "git-safety"


def test_keep_verdict_weights_nugget_volume_via_keep_threshold() -> None:
    two_nuggets = {"audit-trail": 2}
    assert curate_clusters(two_nuggets)["verdicts"][0]["verdict"] == "keep"
    assert curate_clusters(two_nuggets, keep_threshold=3)["verdicts"][0]["verdict"] == "drop"

    family = curate_clusters({"audit-trail": 2, "audit-scope": 1})
    assert {v["verdict"] for v in family["verdicts"]} == {"keep", "merge"}


@pytest.mark.parametrize(
    "tags",
    [
        {"claim_store": 1, "claim-resolve-head-leak": 1},
        {"cross_repo_memo": 1, "cross-corpus-entity-resolution": 1},
    ],
)
def test_single_shared_token_tie_keeps_both(tags) -> None:
    result = curate_clusters(tags, keep_threshold=1)
    assert {v["verdict"] for v in result["verdicts"]} <= {"keep", "normalize"}
    assert all(v["merge_target"] is None for v in result["verdicts"])


def test_strictly_larger_target_still_merges_and_reason_states_counts() -> None:
    result = curate_clusters({"claim-store": 1, "claim-resolve-head-leak": 3}, keep_threshold=1)
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["claim-store"]["verdict"] == "merge"
    assert by_tag["claim-store"]["merge_target"] == "claim-resolve-head-leak"
    assert "larger sibling" in by_tag["claim-store"]["reason"]


def test_two_token_prefix_tie_still_merges_without_claiming_larger() -> None:
    result = curate_clusters({"review-trail-safety": 1, "review-trail-scope": 1}, keep_threshold=1)
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["review-trail-safety"]["verdict"] == "keep"
    scope = by_tag["review-trail-scope"]
    assert scope["verdict"] == "merge"
    assert scope["merge_target"] == "review-trail-safety"
    assert "larger" not in scope["reason"]
    assert "multi-token prefix" in scope["reason"]


def test_bare_token_tied_with_compound_sibling_is_kept_not_merged() -> None:
    result = curate_clusters({"coordination": 3, "coordination-ledger": 3}, keep_threshold=1)
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["coordination-ledger"]["verdict"] == "keep"
    assert by_tag["coordination"]["verdict"] == "keep"
    assert by_tag["coordination"]["merge_target"] is None
    assert by_tag["coordination"]["drop_cause"] is None


def test_handler_wire_contract() -> None:
    result = _handler(
            {"tag_counts": {"git-safety": 5, "N/A": 1}},
            repo_root=None,
        )
    
    assert result["degraded"] is False
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["git-safety"]["verdict"] == "keep"
    assert by_tag["N/A"]["verdict"] == "drop"


def test_handler_missing_tag_counts_is_degraded() -> None:
    result = _handler({}, repo_root=None)
    assert result["degraded"] is True


def test_op_reachable_via_registry_and_jsonrpc_dispatch() -> None:
    """End-to-end seam check: registry -> ipc.dispatch_message -> structured JSON
    verdict, not just a direct call into _handler. This is the seam a Phase-0
    caller (a fresh process invoking `python -m coordinator_core.invoke
    distill.curate_clusters '<params>'`) actually goes through — a handler-level
    test alone would miss a registration or JSON-RPC-envelope regression."""
    assert "distill.curate_clusters" in ipc._REGISTRY
    reply = asyncio.run(
        ipc.dispatch_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "distill.curate_clusters",
                "params": {"tag_counts": {"git-safety": 5, "N/A": 1, "meta": 2}},
            }
        )
    )
    assert reply["jsonrpc"] == "2.0"
    assert reply["id"] == 1
    assert "error" not in reply
    result = reply["result"]
    assert result["degraded"] is False
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["git-safety"]["verdict"] == "keep"
    assert by_tag["N/A"]["verdict"] == "drop"
    assert by_tag["meta"]["verdict"] == "keep"
    assert result["counts"] == {
        "total": 3,
        "keep": 2,
        "normalize": 0,
        "merge": 0,
        "drop": 1,
        "drop_by_cause": {"placeholder": 1, "below-threshold": 0},
    }


def test_handler_invalid_keep_threshold_falls_back_to_auto() -> None:
    result = _handler(
            {"tag_counts": {"distillation-log-schema": 1}, "keep_threshold": -3},
            repo_root=None,
        )
    
    v = result["verdicts"][0]
    assert v["verdict"] == "keep"
    assert result["threshold_applied"] == 1
    assert result["threshold_auto"] is True


def test_explicit_keep_threshold_2_on_cold_start_corpus_still_drops() -> None:
    """Regression guard for the sibling repo's 1-vs-2 measurement: an
    EXPLICIT keep_threshold must be used verbatim, never auto-adjusted, even
    on a corpus shaped exactly like the cold-start case that would otherwise
    trigger the auto fallback."""
    tags = {f"tag{i}-subject": 1 for i in range(20)}
    result = curate_clusters(tags, keep_threshold=2)
    assert result["threshold_applied"] == 2
    assert result["threshold_auto"] is False
    assert all(v["verdict"] == "drop" for v in result["verdicts"])
    assert all(v["drop_cause"] == "below-threshold" for v in result["verdicts"])


def test_cold_start_corpus_no_threshold_supplied_auto_derives_to_1() -> None:
    tags = {f"tag{i}-subject": 1 for i in range(20)}
    result = curate_clusters(tags)
    assert result["threshold_applied"] == 1
    assert result["threshold_auto"] is True
    assert all(v["verdict"] == "keep" for v in result["verdicts"])


def test_mature_corpus_no_threshold_supplied_stays_at_2() -> None:
    tags = {}
    for i in range(20):
        tags[f"tag{i}-primary"] = 5
        tags[f"tag{i}-secondary"] = 5
    result = curate_clusters(tags)
    assert result["threshold_applied"] == 2
    assert result["threshold_auto"] is True
    assert result["nugget_drop_share"] == 0.0


def test_drop_cause_correctness_across_both_causes() -> None:
    tags = {
        "N/A": 2,
        "meta": 3,
        "distillation-log-schema": 1,
    }
    result = curate_clusters(tags, keep_threshold=2)
    by_tag = {v["tag"]: v for v in result["verdicts"]}
    assert by_tag["N/A"]["drop_cause"] == "placeholder"
    assert by_tag["meta"]["verdict"] == "keep"
    assert by_tag["meta"]["drop_cause"] is None
    assert by_tag["distillation-log-schema"]["drop_cause"] == "below-threshold"
    assert result["counts"]["drop_by_cause"] == {"placeholder": 1, "below-threshold": 1}


def test_drop_cause_none_for_non_drop_verdicts() -> None:
    result = curate_clusters({"git-safety": 5}, keep_threshold=2)
    v = result["verdicts"][0]
    assert v["verdict"] == "keep"
    assert v["drop_cause"] is None


def test_nugget_drop_share_arithmetic() -> None:
    tags = {"git-safety": 3, "distillation-log-schema": 1}
    result = curate_clusters(tags, keep_threshold=2)
    assert result["nugget_drop_share"] == 0.25


def test_auto_derivation_boundary_at_exactly_25_percent_stays_at_2() -> None:
    tags = {"git-safety": 3, "distillation-log-schema": 1}
    result = curate_clusters(tags)
    assert result["threshold_applied"] == 2
    assert result["threshold_auto"] is True
    assert result["nugget_drop_share"] == 0.25


def test_auto_derivation_zero_sum_tag_counts_falls_back_to_cold_start() -> None:
    result = curate_clusters({"tag-a": 0})
    assert result["degraded"] is False
    assert result["threshold_applied"] == 1
    assert result["threshold_auto"] is True


def test_determinism_of_auto_threshold_same_input_twice() -> None:
    tags = {f"tag{i}-subject": 1 for i in range(20)}
    r1 = curate_clusters(tags)
    r2 = curate_clusters(tags)
    assert r1 == r2


def test_degraded_path_retains_shape_with_new_fields() -> None:
    result = curate_clusters({})
    assert result["degraded"] is True
    assert result["verdicts"] == []
    assert result["counts"]["total"] == 0
    assert result["counts"]["drop_by_cause"] == {"placeholder": 0, "below-threshold": 0}
    assert result["threshold_applied"] == 0
    assert result["threshold_auto"] is False
    assert result["nugget_drop_share"] == 0.0


def test_contradiction_clusters_group_canonical_slugs_by_leading_token() -> None:
    result = curate_clusters(
        {"git-safety": 3, "git-hooks": 2, "review-trail-scope": 4, "review-trail-ids": 1, "solo-thing": 5}
    )
    assert result["contradictionClusters"] == [
        {"clusterTag": "git", "topicKeys": ["git-hooks", "git-safety"]},
        {"clusterTag": "review", "topicKeys": ["review-trail-ids", "review-trail-scope"]},
    ]


def test_contradiction_clusters_capped_at_five_largest_and_degraded_empty() -> None:
    counts = {f"fam{i}-a": 2 for i in range(7)} | {f"fam{i}-b": 2 for i in range(7)}
    counts["fam6-c"] = 2
    clusters = curate_clusters(counts)["contradictionClusters"]
    assert len(clusters) == 5
    assert clusters[0]["clusterTag"] == "fam6"
    assert curate_clusters({})["contradictionClusters"] == []


def _by_tag(reply: dict) -> dict:
    return {v["tag"]: v for v in reply["verdicts"]}


def test_bare_tag_with_wiki_home_is_kept_and_names_the_home() -> None:
    v = _by_tag(curate_clusters({"installer": 2}, keep_threshold=2, wiki_names=["installation"]))["installer"]
    assert v["verdict"] == "keep" and v["drop_cause"] is None
    assert "installation" in v["reason"]


def test_bare_tag_without_wiki_home_is_kept() -> None:
    v = _by_tag(curate_clusters({"installer": 2}, keep_threshold=2, wiki_names=["testing", "meta"]))["installer"]
    assert (v["verdict"], v["drop_cause"]) == ("keep", None)


def test_wiki_names_absent_or_empty_changes_no_verdict() -> None:
    counts = {"installer": 2, "git-safety": 3, "meta": 1}
    base = curate_clusters(counts, keep_threshold=2)
    assert curate_clusters(counts, keep_threshold=2, wiki_names=[]) == base
    assert curate_clusters(counts, keep_threshold=2, wiki_names=()) == base


def test_short_shared_prefix_is_not_a_stem_match() -> None:
    v = _by_tag(curate_clusters({"meta": 2}, keep_threshold=2, wiki_names=["metadata"]))["meta"]
    assert (v["verdict"], v["drop_cause"]) == ("keep", None)
    assert "wiki home" not in v["reason"]


def test_wiki_home_does_not_override_keep_threshold() -> None:
    v = _by_tag(curate_clusters({"installer": 1}, keep_threshold=2, wiki_names=["installation"]))["installer"]
    assert (v["verdict"], v["drop_cause"]) == ("drop", "below-threshold")


def test_bare_tag_tied_with_compound_sibling_kept_by_wiki_home() -> None:
    reply = curate_clusters({"install": 2, "install-steps": 2}, keep_threshold=2, wiki_names=["installation"])
    assert _by_tag(reply)["install"]["verdict"] == "keep"


def test_handler_accepts_wiki_names_wire_param() -> None:
    reply = _handler({"tag_counts": {"installer": 2}, "keep_threshold": 2, "wiki_names": ["installation"]})
    assert reply["verdicts"][0]["verdict"] == "keep"
