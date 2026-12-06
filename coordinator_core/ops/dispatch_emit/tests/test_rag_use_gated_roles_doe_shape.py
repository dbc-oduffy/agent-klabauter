"""load_gated_roles reads DoE's gated_roles / gated_role_suffixes / providers[] shape in both layouts."""

import json

import pytest

from coordinator_core.ops.dispatch_emit import plugin_review_overlay, rag_use

DOE_PAYLOAD = {
    "gated_roles": [
        "sizing-scout", "prior-art-checker", "premise-checker", "plan-author", "enricher",
        "repo-specialist", "research-specialist", "code-reviewer", "staff-eng", "coverage-auditor",
        "research-scout", "research-synthesizer", "structured-synthesizer",
    ],
    "gated_role_suffixes": ["-reviewer"],
    "providers": [
        {"tier": "ue", "ue_cadence": {"window_tool_calls": 20, "min_rag_calls": 2}},
    ],
}
GATED = (*("coordinator:" + role for role in DOE_PAYLOAD["gated_roles"]), "other:design-reviewer")
NOT_GATED = ("coordinator:research-brief-author", "coordinator:notebooklm-research-scout",
             "coordinator:repo-scout", "coordinator:executor")


def _root(tmp_path, layout, payload=DOE_PAYLOAD):
    d = tmp_path / "plug" / layout
    d.mkdir(parents=True)
    (d / "project-rag-gated-roles.json").write_text(json.dumps(payload), encoding="utf-8")
    return tmp_path / "plug"


@pytest.mark.parametrize("layout", ["contract", "coordinator/contract"])
def test_doe_file_is_read_from_either_layout(tmp_path, layout):
    roles = rag_use.load_gated_roles(_root(tmp_path, layout))
    assert roles["source"] == "file" and "reason" not in roles
    for t in GATED:
        assert rag_use.is_gated(t, roles), t
    for t in NOT_GATED:
        assert not rag_use.is_gated(t, roles), t
    assert roles["ue_cadence"] == {"window_tool_calls": 20, "min_rag_calls": 2}


def test_doe_file_is_found_through_installed_roots(tmp_path, monkeypatch):
    root = _root(tmp_path, "contract")
    monkeypatch.setattr(plugin_review_overlay, "installed_plugin_roots",
                        lambda: [tmp_path / "empty", root])
    roles = rag_use.load_gated_roles()
    assert roles["source"] == "file"
    assert roles == rag_use.load_gated_roles(root)


def test_installed_layout_wins_over_repo_layout(tmp_path):
    root = _root(tmp_path, "contract")
    d = root / "coordinator" / "contract"
    d.mkdir(parents=True)
    (d / "project-rag-gated-roles.json").write_text(json.dumps({"gated": ["only-this"]}), encoding="utf-8")
    assert rag_use.is_gated("coordinator:research-specialist", rag_use.load_gated_roles(root))


def test_exempt_falls_back_when_the_file_has_none(tmp_path):
    d = tmp_path / "plug" / "contract"
    d.mkdir(parents=True)
    (d / "project-rag-gated-roles.json").write_text(json.dumps({"gated_roles": ["plan-author"]}), encoding="utf-8")
    roles = rag_use.load_gated_roles(tmp_path / "plug")
    assert roles["source"] == "file" and roles["exempt"] == list(rag_use._EXEMPT_FALLBACK)
    assert roles["ue_cadence"] == rag_use._UE_CADENCE_FALLBACK


def test_explicit_empty_legacy_exemptions_and_legacy_gated_patterns_are_preserved(tmp_path):
    payload = {**DOE_PAYLOAD, "gated": ["*-executor"], "exempt": []}
    roles = rag_use.load_gated_roles(_root(tmp_path, "contract", payload))
    assert roles["exempt"] == []
    assert rag_use.is_gated("coordinator:review-executor", roles)
    assert rag_use.is_gated("coordinator:research-specialist", roles)
    assert not rag_use.is_gated("coordinator:repo-scout", roles)


def test_cadence_prefers_top_level_then_the_first_valid_ue_provider(tmp_path):
    providers = [
        {"tier": "rag", "ue_cadence": {"window_tool_calls": 3, "min_rag_calls": 1}},
        {"tier": "ue", "ue_cadence": {"window_tool_calls": 0, "min_rag_calls": 1}},
        *DOE_PAYLOAD["providers"],
        {"tier": "ue", "ue_cadence": {"window_tool_calls": 30, "min_rag_calls": 3}},
    ]
    root = _root(tmp_path, "contract", {**DOE_PAYLOAD, "providers": providers})
    assert rag_use.load_gated_roles(root)["ue_cadence"] == {"window_tool_calls": 20, "min_rag_calls": 2}

    top_level = {"window_tool_calls": 5, "min_rag_calls": 1}
    root = _root(tmp_path / "override", "contract",
                 {**DOE_PAYLOAD, "providers": providers, "ue_cadence": top_level})
    assert rag_use.load_gated_roles(root)["ue_cadence"] == top_level


def test_no_file_fallback_matches_the_claim_role_truth_table(tmp_path):
    roles = rag_use.load_gated_roles(tmp_path / "empty")
    assert roles["source"] == "fallback" and roles["reason"] == "gated-roles file not found"
    for t in GATED:
        assert rag_use.is_gated(t, roles), t
    for t in NOT_GATED:
        assert not rag_use.is_gated(t, roles), t
