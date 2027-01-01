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


def _point_at_definitions(monkeypatch, tmp_path, definitions):
    """Agents dir holding `definitions` ({name: text}); the per-process cache keys on the dir."""
    from coordinator_core.hooks import block_workflow_unmodeled_agent as bwua
    agents = tmp_path / "agents"
    agents.mkdir()
    for name, text in definitions.items():
        (agents / f"{name}.md").write_text(text, encoding="utf-8")
    monkeypatch.setattr(bwua, "_agents_dir", lambda: agents)
    return agents


def test_agent_tier_is_the_installed_definitions_declared_tier(monkeypatch, tmp_path):
    _point_at_definitions(monkeypatch, tmp_path, {
        "code-reviewer": "---\nmodel: sonnet\n---\n",
        "executor": "---\nmodel: sonnet\n---\n",
        "plan-author": "---\nmodel: opus\n---\n",
        "staff-eng": "---\nmodel: opus\n---\n",
        "scout": "---\ntier: 1\n---\n",
    })
    assert model_tiers.AGENT_TIERS == {
        "code-reviewer": 2,
        "executor": 2,
        "plan-author": 3,
        "scout": 1,
        "staff-eng": 3,
    }
    assert model_tiers.model_for_agent("grok", "coordinator:code-reviewer") == "grok-4.7-build-fast"
    assert model_tiers.model_for_agent("codex", "coordinator:staff-eng") == "gpt-6.2-sol"
    assert model_tiers.model_for_agent("agy", "coordinator:executor") == "gemini-helium"
    assert model_tiers.model_for_agent("agy", "coordinator:plan-author") == "gemini-4-carbon"
    assert model_tiers.model_for_agent("agy", "coordinator:staff-eng") == "gemini-4-carbon"
    assert model_tiers.model_for_agent("grok", "coordinator:scout") == "grok-4.5"
    assert model_tiers.model_for_agent("grok", "coordinator:code-reviewer", "---\ntier: 1\n---\n") == "grok-4.5"


def test_agent_tiers_is_built_once_and_reads_no_file_afterwards(monkeypatch, tmp_path):
    agents = _point_at_definitions(monkeypatch, tmp_path, {"worker": "---\nmodel: opus\n---\n"})
    first = model_tiers.agent_tiers()
    (agents / "worker.md").write_text("---\nmodel: haiku\n---\n", encoding="utf-8")
    (agents / "late.md").write_text("---\nmodel: opus\n---\n", encoding="utf-8")
    assert model_tiers.agent_tiers() is first
    assert model_tiers.AGENT_TIERS == {"worker": 3}
    assert model_tiers.model_for_agent("claude", "coordinator:late") == "sonnet"


def test_no_agent_klabauter_side_agent_tier_copy_in_the_json():
    assert "agent_tiers" not in model_tiers._TABLE


def test_every_installed_definition_resolves_in_every_family():
    import pytest
    from coordinator_core.hooks.block_workflow_unmodeled_agent import _agents_dir
    agents = _agents_dir()
    if agents is None or not any(agents.glob("*.md")):
        pytest.skip("no installed agent definitions")
    tiers = model_tiers.agent_tiers()
    assert set(tiers) == {p.stem for p in agents.glob("*.md")}
    for name, declared in tiers.items():
        assert declared in model_tiers.TIER_NUMBERS, name
        for family in FAMILIES:
            tier_used, model = model_tiers.resolve(family, declared)
            assert model, (name, family)
            assert model_tiers.model_for_agent(family, f"coordinator:{name}") == model, (name, family)
            assert tier_used <= declared


def test_untyped_call_is_tier_two_in_every_family(monkeypatch, tmp_path):
    _point_at_definitions(monkeypatch, tmp_path, {"staff-eng": "---\nmodel: opus\n---\n"})
    for family in FAMILIES:
        worker = model_tiers.resolve(family, model_tiers.FALLBACK_TIER)
        assert worker[0] == 2
        for untyped in ("", "coordinator:", "no-such-agent", "coordinator:no-such-agent"):
            assert model_tiers.model_for_agent(family, untyped) == worker[1], (family, untyped)
        assert model_tiers.model_for_agent(family, "x", "") == worker[1]
    assert model_tiers.model_for_agent("codex", "") == "gpt-6.2-sol"


def test_retired_role_symbols_are_gone():
    for name in ("ROLE_TIERS", "BASIS_FAMILY", "model_for_role", "model_for_tier"):
        assert not hasattr(model_tiers, name), name


def test_agy_executor_is_the_verified_helium_slot() -> None:
    assert model_tiers.model_for_agent("agy", "coordinator:executor", "---\nmodel: sonnet\n---\n") == "gemini-helium"
    assert "gemini-4-hydrogen" in model_tiers.MODEL_SOURCES["agy"]
    assert "gemini-4-neon" in model_tiers.MODEL_SOURCES["agy"]
    assert "antigravity.google/docs/cli/headless" in model_tiers.MODEL_SOURCES["agy"]


def test_agy_em_default_effort_is_medium():
    assert model_tiers.AGY_EM_EFFORT == "medium"
    assert model_tiers.AGY_EM_EFFORT in model_tiers.AGY_EFFORTS
    assert model_tiers.effort_for_role("agy", "em") == "medium"


def test_current_mistral_routing_avoids_deprecated_medium():
    from coordinator_core.agent_pipe.model_tiers import DEPRECATED_MODELS
    assert model_for_tier("mistral", "haiku") == "mistral-5-0-nano"
    for name in ("sonnet", "opus"):
        assert model_for_tier("mistral", name) == "mistral-5-0-flash"
    for name in ("fable", "mythos"):
        assert model_for_tier("mistral", name) is None
    assert DEPRECATED_MODELS["mistral-medium-3-5"]["replacement"] == "mistral-large-4"
    assert model_tier("mistral", "mistral-large-4") == "unknown"  # no longer a routed slot
    assert model_tier("mistral", "zai-glm-5-3") == "unknown"
    assert model_tier("mistral", "mistral-5-0-flash") == "frontier"
    assert model_tier("mistral", "mistral-5-0-nano") == "standard"
    sonnet = model_tiers.model_for_agent("mistral", "coordinator:executor", "---\nmodel: sonnet\n---\n")
    assert sonnet == "mistral-5-0-flash"


def test_zai_glm_resolution_never_picks_a_flash_variant():
    from coordinator_core.agent_pipe.model_tiers import latest_zai_glm, resolve_mistral_model
    from pathlib import Path

    assert latest_zai_glm(["zai-glm-5-3", "zai-glm-5-3-flash", "zai-glm-5-2", "mistral-large-4"]) == "zai-glm-5-3"
    assert latest_zai_glm(["zai-glm-5-3", "zai-glm-6", "zai-glm-6-flash"]) == "zai-glm-6"
    assert latest_zai_glm(["zai-glm-latest", "mistral-large-4"]) == "zai-glm-5-3"  # pin fallback
    assert resolve_mistral_model(catalog_path=Path("/nonexistent")) == "zai-glm-5-3"


def test_mistral_role_effort_mapping():
    from coordinator_core.agent_pipe.model_tiers import effort_for_role

    assert effort_for_role("mistral", "scout") == "low"
    assert effort_for_role("mistral", "executor") == "high"  # no medium on zai-glm
    assert effort_for_role("mistral", "em") == "high"
    assert effort_for_role("mistral", "planner") == "max"
    assert effort_for_role("mistral", "reviewer") == "max"


def test_mistral_efforts_stay_on_catalogued_zai_glm_levels():
    from coordinator_core.agent_pipe.model_tiers import MISTRAL_ROLE_EFFORTS, ZAI_GLM_REASONING_LEVELS

    assert set(MISTRAL_ROLE_EFFORTS.values()) <= set(ZAI_GLM_REASONING_LEVELS)
    assert "medium" not in ZAI_GLM_REASONING_LEVELS


def test_resolve_mistral_model_reads_the_vibe_home_catalog(tmp_path, monkeypatch):
    import json

    from coordinator_core.agent_pipe.model_tiers import resolve_mistral_model

    home = tmp_path / "vibe-home"
    home.mkdir()
    monkeypatch.setenv("VIBE_HOME", str(home))
    assert resolve_mistral_model() == "zai-glm-5-3"  # no catalog yet: pin fallback
    (home / "model_catalog_cache.json").write_text(json.dumps(
        {"k": {"payload": {"models": [
            {"id": "zai-glm-5-3-flash"}, {"id": "zai-glm-6"}, {"id": "mistral-large-4-0"},
        ]}}}
    ), encoding="utf-8")
    assert resolve_mistral_model() == "zai-glm-6"  # newest non-flash wins, never -flash


def test_catalogued_agy_roles_and_explicit_attribution():
    assert model_for_tier("agy", "opus") == "gemini-4-carbon"
    assert model_for_tier("agy", "sonnet") == "gemini-helium"
    assert model_for_tier("agy", "haiku") == "gemini-helium"
    assert model_tiers.resolve("agy", 2) == (2, "gemini-helium")
    assert model_tiers.resolve("agy", 3) == (3, "gemini-4-carbon")
    assert all(row["agy"] not in ("gemini-4-neon", "gemini-4-hydrogen") for row in model_tiers._TABLE["tiers"].values())
    assert ("agy", "gemini-4-neon") in model_tiers._EXPLICIT_STANDARD
    assert ("agy", "gemini-4-hydrogen") in model_tiers._EXPLICIT_STANDARD
    assert model_tier("agy", "gemini-helium") == "standard"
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
    assert (table["fallback_tier"], table["launch_tiers"]) == (2, {"em": 3})
    assert "agent_tiers" not in table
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


def test_model_for_agent_reads_the_installed_definition_or_falls_back(monkeypatch, tmp_path):
    _point_at_definitions(monkeypatch, tmp_path, {"scout": "---\nmodel: haiku\n---\n"})
    assert model_tiers.model_for_agent("claude", "coordinator:scout") == "haiku"
    assert model_tiers.model_for_agent("claude", "coordinator:missing") == "sonnet"


def test_compaction_flags_cap_a_1m_window_at_400k_and_go_late_on_a_small_window(monkeypatch):
    from coordinator_core.agent_pipe import model_tiers

    monkeypatch.setitem(model_tiers.MUSE_CONTEXT_WINDOWS, "synthetic-1m", 1_000_000)
    assert model_tiers.compaction_flags("synthetic-1m") == [
        "--context-compaction-soft-threshold", "0.4", "--context-compaction-hard-threshold", "1.0"]
    monkeypatch.setitem(model_tiers.MUSE_CONTEXT_WINDOWS, "synthetic-200k", 200_000)
    flags = model_tiers.compaction_flags("synthetic-200k")
    assert float(flags[1]) == (200_000 - model_tiers.RESERVE_TOKENS) / 200_000 >= 0.80
    monkeypatch.setattr(model_tiers, "RESERVE_TOKENS", 10_000)
    assert float(model_tiers.compaction_flags("synthetic-200k")[1]) == 0.95
    assert model_tiers.compaction_flags("unknown-model") == []
    assert model_tiers.compaction_flags(None) == []


def test_compaction_flags_use_the_recorded_provider_windows():
    from coordinator_core.agent_pipe import model_tiers

    assert model_tiers.MUSE_CONTEXT_WINDOWS["muse-wonder-1.0"] == 1_007_997
    assert model_tiers.compaction_flags("muse-wonder-1.0")[1] == "0.396827"


def test_model_tier_and_agent_follow_the_one_table(monkeypatch):
    from coordinator_core.agent_pipe import model_tiers
    monkeypatch.setitem(model_tiers._TABLE["tiers"]["3"], "agy", "gemini-test-opus")
    assert model_tiers.model_for_agent("agy", "x", "---\ntier: 3\n---\n") == "gemini-test-opus"
    assert model_tiers.model_tier("agy", "gemini-test-opus") == "frontier"
