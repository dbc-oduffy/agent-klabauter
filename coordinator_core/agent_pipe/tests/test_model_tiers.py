"""Routing choices do not fabricate higher tiers or Terra quality classification."""
from coordinator_core.agent_pipe import model_tiers
from coordinator_core.agent_pipe.model_tiers import model_tier

_NUMBER = {"haiku": 1, "sonnet": 2, "opus": 3, "fable": 4, "mythos": 5}


def model_for_tier(family, name):
    """The family's table cell at a tier, None when the cell is unpopulated."""
    return model_tiers._TABLE["tiers"][str(_NUMBER[name])][family]


def test_catalogued_codex_roles_and_unknown_terra():
    assert model_for_tier("codex", "opus") == "gpt-6.2-sol"
    assert model_for_tier("codex", "sonnet") == "gpt-6.2-sol"
    assert model_for_tier("codex", "haiku") == "gpt-6-luna"
    assert model_tier("codex", "gpt-6.2-astra") == "frontier"
    assert model_tier("codex", "gpt-6-astra") == "frontier"
    assert model_tier("codex", "gpt-6.2-sol") == "frontier"
    assert model_tier("codex", "gpt-6.1-sol") == "standard"
    assert model_tier("codex", "gpt-6.1-terra") == "unknown"


def test_unverified_equivalence_remains_unassigned():
    for provider in ("codex", "agy", "grok", "mistral", "deepseek"):
        assert model_for_tier(provider, "fable") is None
        assert model_for_tier(provider, "mythos") is None
    assert model_tier("codex", "invented-frontier") == "unknown"


def test_documented_alias_and_deepseek_operational_roles():
    assert model_for_tier("grok", "haiku") == "grok-4.5"
    assert model_for_tier("grok", "sonnet") == "grok-4.7-build-fast"
    assert model_for_tier("grok", "opus") == "grok-4.7"
    assert model_tier("grok", "grok-4.7") == "frontier"
    assert model_tier("grok", "grok-4.7-build-fast") == "standard"
    assert model_tier("grok", "grok-4.5") == "standard"
    assert model_tier("grok", "grok-4.6") == "standard"
    assert model_tier("grok", "grok-build") == "unknown"
    assert model_for_tier("deepseek", "haiku") == "deepseek-flash"
    assert model_for_tier("deepseek", "opus") == "deepseek-v4-pro"


def test_muse_row_routes_every_role_to_the_one_run_verified_id():
    from coordinator_core.agent_pipe.model_tiers import (
        MODEL_SOURCES, MUSE_EFFORTS, MUSE_EM_EFFORT, MUSE_EXECUTE_EFFORT, model_tier,
    )
    assert MUSE_EFFORTS == {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
    assert (MUSE_EM_EFFORT, MUSE_EXECUTE_EFFORT) == ("high", "medium")
    for tier in (1, 2, 3):
        assert model_tiers.resolve("muse", tier) == (tier, "muse-wonder-1.0")
    for tier in ("haiku", "sonnet", "opus"):
        assert model_for_tier("muse", tier) == "muse-wonder-1.0"
    for tier in ("fable", "mythos"):
        assert model_for_tier("muse", tier) is None
    assert "muse-wonder-1.0" in MODEL_SOURCES["muse"] and "muse-spark-1.3" in MODEL_SOURCES["muse"]
    assert model_tier("muse", "muse-wonder-1.0") == "standard"
    assert model_tier("muse", "muse-spark-1.3") == "unknown"


def test_default_tier_is_the_sonnet_equivalent_for_every_family():
    for family in ("claude", "codex", "grok", "agy", "mistral", "muse", "deepseek"):
        assert model_tiers.model_for_agent(family, "x", "") == model_tiers.resolve(family, 2)[1]
    assert model_tiers.model_for_agent("codex", "x", "") == "gpt-6.2-sol"
    assert model_tiers.model_for_agent("claude", "x", "") == "sonnet"


def test_scout_and_planner_definitions_follow_tiers_one_and_three():
    for family in ("codex", "grok", "agy"):
        assert model_tiers.model_for_agent(family, "x", "---\ntier: 3\n---\n") == model_for_tier(family, "opus")
        assert model_tiers.model_for_agent(family, "x", "---\ntier: 1\n---\n") == model_for_tier(family, "haiku")
    assert model_tiers.model_for_agent("grok", "x", "---\ntier: 1\n---\n") == "grok-4.5"


def test_em_launch_and_codex_tier_three_resolve_to_sol_and_attribute_frontier():
    for family, model in (("grok", "grok-4.7"), ("codex", "gpt-6.2-sol"), ("claude", "opus")):
        assert model_tiers.model_for_agent(family, "em") == model
    model = model_tiers.resolve("codex", 3)[1]
    assert model == "gpt-6.2-sol"
    assert model_tier("codex", model) == "frontier"
    assert model_tiers.resolve("codex", 1)[1] == "gpt-6-luna"
    assert model_tier("codex", "gpt-6.1-sol") == "standard"
    assert "gpt-6.2-astra" in model_tiers.MODEL_SOURCES["codex"] and "explicit name only" in model_tiers.MODEL_SOURCES["codex"]


def test_reviewer_tier_is_the_same_with_or_without_a_readable_definition(monkeypatch):
    sonnet_def = "---\nmodel: sonnet\n---\n"
    for definition in (None, "", sonnet_def):
        monkeypatch.setattr(model_tiers, "_read_definition", lambda agent_type, d=definition: d)
        assert model_tiers.model_for_agent("grok", "coordinator:code-reviewer") == "grok-4.7"
        assert model_tiers.model_for_agent("codex", "coordinator:code-reviewer") == "gpt-6.2-sol"
        assert model_tiers.model_for_agent("agy", "coordinator:code-reviewer") == "gemini-4-carbon"
        assert model_tiers.model_for_agent("grok", "coordinator:executor") == "grok-4.7-build-fast"
    assert model_tiers.model_for_agent("grok", "coordinator:code-reviewer", "---\ntier: 1\n---\n") == "grok-4.5"


def test_retired_role_symbols_are_gone():
    for name in ("ROLE_TIERS", "BASIS_FAMILY", "model_for_role", "model_for_tier"):
        assert not hasattr(model_tiers, name), name


def test_agy_executor_is_the_verified_neon_slot():
    assert model_tiers.model_for_agent("agy", "coordinator:executor", "---\nmodel: sonnet\n---\n") == "gemini-4-neon"
    assert "gemini-4-neon" in model_tiers.MODEL_SOURCES["agy"]
    assert "antigravity.google/docs/cli/headless" in model_tiers.MODEL_SOURCES["agy"]


def test_current_mistral_routing_avoids_deprecated_medium():
    from coordinator_core.agent_pipe.model_tiers import DEPRECATED_MODELS
    assert model_for_tier("mistral", "haiku") == "deepseek-v4-1-flash-1017"
    assert model_for_tier("mistral", "sonnet") == "mistral-large-4"
    assert model_for_tier("mistral", "opus") == "mistral-large-4"
    assert DEPRECATED_MODELS["mistral-medium-3-5"]["replacement"] == "mistral-large-4"
    assert model_tier("mistral", "mistral-large-4") == "frontier"


def test_catalogued_agy_gemini4_roles_and_legacy_attribution():
    assert model_for_tier("agy", "opus") == "gemini-4-carbon"
    assert model_for_tier("agy", "sonnet") == "gemini-4-neon"
    assert model_for_tier("agy", "haiku") == "gemini-4-hydrogen"
    assert model_tier("agy", "gemini-4-carbon") == "frontier"
    assert model_tier("agy", "gemini-4-neon") == "standard"
    assert model_tier("agy", "gemini-4-hydrogen") == "standard"
    assert model_tier("agy", "gemini-4-argon") == "frontier"
    assert model_tier("agy", "gemini-3.8-flash") == "standard"


FAMILIES = ("claude", "codex", "grok", "agy", "mistral", "muse", "deepseek")


def test_table_has_every_family_column_on_every_tier():
    import json
    from pathlib import Path
    from coordinator_core.agent_pipe import model_tiers
    table = json.loads((Path(model_tiers.__file__).with_name("model-tiers.json")).read_text(encoding="utf-8"))
    assert sorted(table["tiers"]) == ["1", "2", "3", "4", "5"]
    assert (table["fallback_tier"], table["launch_tiers"], table["agent_tiers"]) == (2, {"em": 3}, {"code-reviewer": 3})
    for row in table["tiers"].values():
        assert sorted(row) == sorted(FAMILIES)
    assert [table["tiers"][str(n)]["claude"] for n in range(1, 6)] == ["haiku", "sonnet", "opus", "fable", "mythos"]
    assert set(table["sources"]) == set(FAMILIES)


def test_resolve_exact_cells_and_never_astra():
    from coordinator_core.agent_pipe.model_tiers import resolve
    assert resolve("codex", 3) == (3, "gpt-6.2-sol")
    assert resolve("codex", 1) == (1, "gpt-6-luna")
    assert resolve("claude", 5) == (5, "mythos")
    for family in FAMILIES:
        for n in range(1, 6):
            cell = model_tiers._TABLE["tiers"][str(n)][family]
            assert not (cell and "astra" in cell), (family, n)


def test_compat_view_symbols_are_gone():
    for name in ("PROVIDER_TIER_MODELS", "_live_cells", "_BASIS_FAMILY"):
        assert not hasattr(model_tiers, name), name


def test_unknown_family_is_refused_from_the_table_columns():
    import pytest
    with pytest.raises(ValueError):
        model_tiers.resolve("nonesuch", 2)
    assert model_tier("claude", "sonnet") == "unknown"
    assert model_tier("nonesuch", "x") == "unknown"


def test_null_cell_walks_down_and_stamps_tier_used():
    from coordinator_core.agent_pipe.model_tiers import resolve
    assert resolve("grok", 5) == (3, "grok-4.7")
    assert resolve("codex", 4) == (3, "gpt-6.2-sol")
    assert resolve("claude", 4) == (4, "fable")


def test_absent_or_unknown_tier_uses_fallback_for_every_family():
    from coordinator_core.agent_pipe.model_tiers import resolve
    for family in FAMILIES:
        expected = resolve(family, 2)
        assert expected[0] == 2
        for bad in (None, 0, 9, -1, "x", True, 2.5, ""):
            assert resolve(family, bad) == expected, (family, bad)
    assert resolve("codex", "3") == (3, "gpt-6.2-sol")


def test_resolve_blocks_when_no_cell_at_or_below_tier(monkeypatch):
    import pytest
    from coordinator_core.agent_pipe import model_tiers
    monkeypatch.setitem(model_tiers._TABLE["tiers"]["1"], "agy", None)
    monkeypatch.setitem(model_tiers._TABLE["tiers"]["2"], "agy", None)
    with pytest.raises(model_tiers.ModelSlotBlocked) as exc:
        model_tiers.resolve("agy", 2)
    assert (exc.value.family, exc.value.tier) == ("agy", 2)
    assert model_tiers.resolve("agy", 3) == (3, "gemini-4-carbon")


def test_resolve_unknown_family_is_a_value_error():
    import pytest
    from coordinator_core.agent_pipe.model_tiers import resolve
    with pytest.raises(ValueError):
        resolve("nope", 2)


def test_tier_of_definition_precedence_and_malformed_inputs():
    from coordinator_core.agent_pipe.model_tiers import tier_of_definition
    assert tier_of_definition("---\nname: x\ntier: 4\nmodel: haiku\n---\nbody\n") == 4
    assert tier_of_definition("---\nname: x\ntier: '3'  # note\n---\n") == 3
    assert tier_of_definition("---\nmodel: opus\n---\n") == 3
    assert tier_of_definition("---\nmodel: Haiku\n---\n") == 1
    assert tier_of_definition("---\nmodel: fable\n---\n") == 4
    for text in ("---\ntier: 9\n---\n", "---\ntier: x\n---\n", "---\ntier: 9\nmodel: opus\n---\n",
                 "---\nname: x\n---\n", "---\nmodel: gpt-6\n---\n", "no frontmatter\ntier: 5\n", "", "---\ntier: 5\n"):
        assert tier_of_definition(text) == 2, text
    assert tier_of_definition(None) == 2


def test_model_for_agent_uses_definition_launch_tier_and_fallback():
    from coordinator_core.agent_pipe.model_tiers import model_for_agent
    opus_def = "---\nmodel: opus\n---\n"
    assert model_for_agent("codex", "x", opus_def) == "gpt-6.2-sol"
    assert model_for_agent("grok", "x", "---\ntier: 1\n---\n") == "grok-4.5"
    assert model_for_agent("grok", "x", "---\ntier: 5\n---\n") == "grok-4.7"
    assert model_for_agent("grok", "em") == "grok-4.7"
    assert model_for_agent("claude", "em") == "opus"
    assert model_for_agent("claude", "x", "") == "sonnet"


def test_model_for_agent_reads_the_real_definition_or_falls_back(monkeypatch):
    from coordinator_core.agent_pipe import model_tiers
    monkeypatch.setattr(model_tiers, "_read_definition", lambda agent_type: "---\nmodel: haiku\n---\n")
    assert model_tiers.model_for_agent("claude", "coordinator:scout") == "haiku"
    monkeypatch.setattr(model_tiers, "_read_definition", lambda agent_type: None)
    assert model_tiers.model_for_agent("claude", "coordinator:missing") == "sonnet"


def test_model_tier_and_agent_follow_the_one_table(monkeypatch):
    from coordinator_core.agent_pipe import model_tiers
    monkeypatch.setitem(model_tiers._TABLE["tiers"]["3"], "agy", "gemini-test-opus")
    assert model_tiers.model_for_agent("agy", "x", "---\ntier: 3\n---\n") == "gemini-test-opus"
    assert model_tiers.model_tier("agy", "gemini-test-opus") == "frontier"
