"""research_belts.resolve: declaration validation, provider ordering, model, missing, any_size, size gate; halt constants."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract, halt_remedy_class as hrc, research_belts as rb

UE = {"kind": "ue-territory"}


class _Defs:
    def __init__(self, table: dict[str, dict]) -> None:
        self._table = table

    def get(self, agent_type: str):
        return self._table.get(agent_type)


def _pre(plugin: str, agent: str, **over) -> dict:
    doc = {
        "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": f"{plugin}:{agent}",
        "min_sizing": "M", "write_triggers": [UE],
    }
    doc.update(over)
    return doc


def _end(plugin: str, agent: str, **over) -> dict:
    doc = {
        "schema": "plugin-end-of-run-research-check", "schema_version": 1, "selects": f"{plugin}:{agent}",
        "min_sizing": "L", "aligns_against": "research-found-material", "write_triggers": [UE],
    }
    doc.update(over)
    return doc


def _plugin(tmp_path: Path, name: str, decls: dict[str, dict | str], dirname: str | None = None) -> Path:
    root = tmp_path / (dirname or name)
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    for fname, doc in decls.items():
        (root / fname).write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
    return root


def _repo(tmp_path: Path, declared_ue: bool = False, uproject: bool = False) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    if declared_ue:
        (repo / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")
    if uproject:
        (repo / "Game.uproject").write_text("{}", encoding="utf-8")
    return repo


def _resolve(slot, repo, roots, defs=None, writes=()):
    return rb.resolve(slot, repo, writes=list(writes), roots=roots, defs=defs or _Defs({}))


def test_two_plugins_both_run_ordered_by_plugin_name(tmp_path: Path) -> None:
    zeta = _plugin(tmp_path, "zeta", {"pre-planning-stage.json": _pre("zeta", "belt")})
    alpha = _plugin(tmp_path, "alpha", {"pre-planning-stage.json": _pre("alpha", "checker")})
    defs = _Defs({"zeta:belt": {"model": "sonnet"}, "alpha:checker": {"model": "opus"}})
    out = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, uproject=True), [zeta, alpha], defs)
    assert [p["agent_type"] for p in out["providers"]] == ["alpha:checker", "zeta:belt"]
    assert out["issues"] == []


def test_every_declaring_plugin_runs_in_each_slot_and_none_replaces_another(tmp_path: Path) -> None:
    addon = _plugin(tmp_path, "example-retrieval-repo-ue-addon", {
        "pre-planning-stage.json": _pre("example-retrieval-repo-ue-addon", "ue-research-belt"),
        "end-of-run-research-check.json": _end("example-retrieval-repo-ue-addon", "ue-research-aligner"),
    })
    gamedev = _plugin(tmp_path, "game-dev", {"end-of-run-research-check.json": _end("game-dev", "ue-corpus-checker")})
    defs = _Defs({
        "example-retrieval-repo-ue-addon:ue-research-belt": {"model": "opus"},
        "example-retrieval-repo-ue-addon:ue-research-aligner": {"model": "sonnet"},
        "game-dev:ue-corpus-checker": {"model": "sonnet"},
    })
    repo = _repo(tmp_path, uproject=True)
    pre = _resolve(rb.SLOT_PRE_PLANNING, repo, [addon, gamedev], defs)
    assert [p["agent_type"] for p in pre["providers"]] == ["example-retrieval-repo-ue-addon:ue-research-belt"]
    end = _resolve(rb.SLOT_END_OF_RUN, repo, [addon, gamedev], defs)
    assert [p["agent_type"] for p in end["providers"]] == [
        "game-dev:ue-corpus-checker", "example-retrieval-repo-ue-addon:ue-research-aligner",
    ]
    assert pre["issues"] == [] and end["issues"] == []


def test_a_declared_output_contract_rides_the_provider_and_an_absent_one_does_not(tmp_path: Path) -> None:
    only = _plugin(tmp_path, "only", {"pre-planning-stage.json": _pre("only", "a", output_contract="json-only")})
    plain = _plugin(tmp_path, "plain", {"pre-planning-stage.json": _pre("plain", "a")})
    defs = _Defs({"only:a": {"model": "opus"}, "plain:a": {"model": "opus"}})
    out = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, uproject=True), [only, plain], defs)
    by = {p["plugin"]: p for p in out["providers"]}
    assert by["only"]["output_contract"] == "json-only" and not rb.owes_basis(by["only"])
    assert "output_contract" not in by["plain"] and rb.owes_basis(by["plain"])
    assert rb.owes_basis({"output_contract": "json-and-basis"})


def test_root_pair_naming_one_plugin_is_one_provider(tmp_path: Path) -> None:
    a = _plugin(tmp_path, "holo", {"pre-planning-stage.json": _pre("holo", "checker")}, dirname="cache")
    b = _plugin(tmp_path, "holo", {"pre-planning-stage.json": _pre("holo", "checker")}, dirname="market")
    out = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, uproject=True), [a, b], _Defs({"holo:checker": {"model": "opus"}}))
    assert [p["plugin"] for p in out["providers"]] == ["holo"]


def test_no_declaration_or_no_matching_trigger_is_empty(tmp_path: Path) -> None:
    bare = _plugin(tmp_path, "bare", {})
    seg = _plugin(tmp_path, "seg", {"pre-planning-stage.json": _pre("seg", "a", write_triggers=[{"kind": "path-segment", "value": "Source"}])})
    out = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path), [bare, seg], writes=["docs/readme.md"])
    assert out == {"providers": [], "issues": []}
    hit = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path), [seg], writes=["Game/source/x.cpp"])
    assert [p["plugin"] for p in hit["providers"]] == ["seg"]


@pytest.mark.parametrize(
    "decl",
    [
        _pre("other", "agent"),
        _pre("p", "agent", min_sizing="XXXL"),
        _pre("p", "agent", extra=1),
        _pre("p", "agent", write_triggers=[]),
        _pre("p", "agent", write_triggers=[{"kind": "ue-territory", "value": "x"}]),
        _pre("p", "agent", write_triggers=[{"kind": "path-suffix"}]),
        _pre("p", "agent", schema_version=2),
        _pre("p", "agent", research_items_any_size="yes"),
        _pre("p", "agent", output_contract="json-and-gap-report"),
        _pre("p", "agent", model=""),
        _pre("p", "Agent"),
        "{not json",
        "[]",
    ],
)
def test_invalid_pre_planning_declaration_is_skipped_into_issues(tmp_path: Path, decl) -> None:
    good = _plugin(tmp_path, "good", {"pre-planning-stage.json": _pre("good", "a")})
    bad = _plugin(tmp_path, "p", {"pre-planning-stage.json": decl})
    out = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, uproject=True), [bad, good], _Defs({"good:a": {"model": "opus"}}))
    assert [p["plugin"] for p in out["providers"]] == ["good"]
    assert len(out["issues"]) == 1 and out["issues"][0].startswith("p:")


@pytest.mark.parametrize("floor", ["XL", "XXL"])
def test_end_of_run_floor_above_l_is_invalid(tmp_path: Path, floor: str) -> None:
    p = _plugin(tmp_path, "p", {"end-of-run-research-check.json": _end("p", "a", min_sizing=floor)})
    out = _resolve(rb.SLOT_END_OF_RUN, _repo(tmp_path, uproject=True), [p])
    assert out["providers"] == [] and "min_sizing" in out["issues"][0]


def test_end_of_run_rejects_pre_planning_only_and_bad_aligns(tmp_path: Path) -> None:
    a = _plugin(tmp_path, "a", {"end-of-run-research-check.json": _end("a", "x", research_items_any_size=True)})
    b = _plugin(tmp_path, "b", {"end-of-run-research-check.json": _end("b", "x", aligns_against="other")})
    out = _resolve(rb.SLOT_END_OF_RUN, _repo(tmp_path, uproject=True), [a, b])
    assert out["providers"] == [] and len(out["issues"]) == 2


def test_slot_reads_only_its_own_file(tmp_path: Path) -> None:
    p = _plugin(tmp_path, "p", {"end-of-run-research-check.json": _end("p", "a")})
    repo = _repo(tmp_path, uproject=True)
    assert _resolve(rb.SLOT_PRE_PLANNING, repo, [p], _Defs({"p:a": {"model": "sonnet"}}))["providers"] == []
    assert len(_resolve(rb.SLOT_END_OF_RUN, repo, [p], _Defs({"p:a": {"model": "sonnet"}}))["providers"]) == 1


def test_unknown_slot_never_raises(tmp_path: Path) -> None:
    out = rb.resolve("nope", tmp_path, writes=[], roots=[])
    assert out["providers"] == [] and out["issues"]


def test_missing_agent_is_kept_with_missing_true(tmp_path: Path) -> None:
    p = _plugin(tmp_path, "p", {"pre-planning-stage.json": _pre("p", "ghost", model="haiku")})
    out = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, uproject=True), [p])
    (prov,) = out["providers"]
    assert prov["missing"] is True and prov["agent_type"] == "p:ghost" and prov["model"] == "haiku"


def test_agent_file_under_declaring_root_counts_as_installed_and_gives_its_pin(tmp_path: Path) -> None:
    p = _plugin(tmp_path, "p", {"pre-planning-stage.json": _pre("p", "belt", model="haiku")})
    (p / "agents").mkdir()
    (p / "agents" / "belt.md").write_text("---\nname: belt\nmodel: sonnet\n---\nbody\n", encoding="utf-8")
    out = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, uproject=True), [p])
    (prov,) = out["providers"]
    assert prov["missing"] is False and prov["model"] == "sonnet"


def test_model_order_pin_beats_declaration_and_defaults_by_slot(tmp_path: Path) -> None:
    repo = _repo(tmp_path, uproject=True)
    pinned = _plugin(tmp_path, "pin", {"pre-planning-stage.json": _pre("pin", "a", model="haiku")})
    out = _resolve(rb.SLOT_PRE_PLANNING, repo, [pinned], _Defs({"pin:a": {"model": "opus"}}))
    assert out["providers"][0]["model"] == "opus"
    unpinned = _plugin(tmp_path, "np", {"pre-planning-stage.json": _pre("np", "a"), "end-of-run-research-check.json": _end("np", "b")})
    defs = _Defs({"np:a": {"name": "a"}, "np:b": {"name": "b"}})
    assert _resolve(rb.SLOT_PRE_PLANNING, repo, [unpinned], defs)["providers"][0]["model"] == "opus"
    assert _resolve(rb.SLOT_END_OF_RUN, repo, [unpinned], defs)["providers"][0]["model"] == "sonnet"


def test_engine_model_table_beats_installed_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import emit

    monkeypatch.setitem(emit._AGENT_MODELS, "p:a", "haiku")
    p = _plugin(tmp_path, "p", {"pre-planning-stage.json": _pre("p", "a", model="opus")})
    out = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, uproject=True), [p], _Defs({"p:a": {"model": "opus"}}))
    assert out["providers"][0]["model"] == "haiku"


def test_any_size_only_for_declared_ue_repo(tmp_path: Path) -> None:
    p = _plugin(tmp_path, "p", {"pre-planning-stage.json": _pre("p", "a", min_sizing="M")})
    defs = _Defs({"p:a": {"model": "opus"}})
    declared = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, declared_ue=True), [p], defs)["providers"][0]
    assert declared["any_size"] is True and rb.size_allows(declared, "XS") is True
    other = tmp_path / "other"
    other.mkdir()
    (other / "Game.uproject").write_text("{}", encoding="utf-8")
    detected = _resolve(rb.SLOT_PRE_PLANNING, other, [p], defs)["providers"][0]
    assert detected["any_size"] is False
    assert rb.size_allows(detected, "XS") is False
    assert rb.size_allows(detected, "M") is True and rb.size_allows(detected, "XXL") is True


def test_any_size_needs_a_ue_territory_trigger(tmp_path: Path) -> None:
    repo = _repo(tmp_path, declared_ue=True)
    p = _plugin(tmp_path, "p", {"pre-planning-stage.json": _pre("p", "a", write_triggers=[{"kind": "path-suffix", "value": ".cpp"}])})
    (prov,) = _resolve(rb.SLOT_PRE_PLANNING, repo, [p], _Defs({"p:a": {"model": "opus"}}), writes=["Source/x.cpp"])["providers"]
    assert prov["any_size"] is False and rb.size_allows(prov, "XS") is False


def test_research_item_any_size_flag(tmp_path: Path) -> None:
    p = _plugin(tmp_path, "p", {"pre-planning-stage.json": _pre("p", "a", min_sizing="L", research_items_any_size=True)})
    prov = _resolve(rb.SLOT_PRE_PLANNING, _repo(tmp_path, uproject=True), [p], _Defs({"p:a": {"model": "opus"}}))["providers"][0]
    assert prov["research_items_any_size"] is True
    assert rb.size_allows(prov, "XS", research_item=True) is True
    assert rb.size_allows(prov, "XS") is False


@pytest.mark.parametrize(
    "trigger,writes,expected",
    [
        ({"kind": "path-segment", "value": "Plugins"}, ["a/plugins/b.txt"], True),
        ({"kind": "path-segment", "value": "Plugins"}, ["a/b.txt"], False),
        ({"kind": "path-suffix", "value": ".CPP"}, ["x/y.cpp"], True),
        ({"kind": "path-suffix", "value": ".h"}, ["x/y.cpp"], False),
        ({"kind": "repo-holds", "value": "*.marker"}, [], True),
        ({"kind": "ancestor-holds", "value": "*.uplugin"}, ["sub/dir/f.cpp"], True),
        ({"kind": "ue-territory"}, ["Content/Plugins/x.txt"], True),
        ({"kind": "ue-territory"}, ["Thing.uproject"], True),
        ({"kind": "ue-territory"}, ["docs/a.md"], False),
    ],
)
def test_trigger_kinds(tmp_path: Path, trigger: dict, writes: list[str], expected: bool) -> None:
    repo = tmp_path / "r"
    (repo / "sub").mkdir(parents=True)
    (repo / "x.marker").write_text("", encoding="utf-8")
    (repo / "sub" / "p.uplugin").write_text("{}", encoding="utf-8")
    if trigger["kind"] in ("ue-territory",) and not expected:
        (repo / "x.marker").unlink()
    assert rb.trigger_fires(trigger, writes, repo) is expected


def test_ue_territory_accepts_is_ue_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "plain"
    repo.mkdir()
    assert rb.trigger_fires(UE, [], repo) is False
    monkeypatch.setattr(rb.ue_route_source, "is_ue_repo", lambda root: True)
    assert rb.trigger_fires(UE, [], repo) is True


def test_end_of_run_in_a_ue_repo_is_selected_by_the_diff_surface_not_the_repo(tmp_path: Path) -> None:
    repo = _repo(tmp_path, declared_ue=True, uproject=True)
    p = _plugin(tmp_path, "p", {"end-of-run-research-check.json": _end("p", "a")})
    defs = _Defs({"p:a": {"model": "sonnet"}})
    end = rb.SLOT_END_OF_RUN
    assert _resolve(end, repo, [p], defs, writes=["scripts/lib/install.py"])["providers"] == []
    for ue_write in ("Source/Game/Foo.cpp", "Plugins/X/Readme.md", "Game.uproject"):
        (prov,) = _resolve(end, repo, [p], defs, writes=[ue_write])["providers"]
        assert prov["plugin"] == "p"
    assert _resolve(end, repo, [p], defs, writes=[])["providers"][0]["plugin"] == "p"


def test_pre_planning_in_a_ue_repo_is_selected_by_the_write_surface_and_empty_writes_let_the_repo_decide(tmp_path: Path) -> None:
    repo = _repo(tmp_path, declared_ue=True, uproject=True)
    p = _plugin(tmp_path, "p", {"pre-planning-stage.json": _pre("p", "a")})
    defs = _Defs({"p:a": {"model": "opus"}})
    pre = rb.SLOT_PRE_PLANNING
    assert _resolve(pre, repo, [p], defs, writes=["Tools/foo.py"])["providers"] == []
    for ue_write in ("Source/X/Y.cpp", "Plugins/X/Readme.md", "Game.uproject"):
        (prov,) = _resolve(pre, repo, [p], defs, writes=[ue_write])["providers"]
        assert prov["plugin"] == "p"
    assert [x["plugin"] for x in _resolve(pre, repo, [p], defs, writes=[])["providers"]] == ["p"]


def test_repo_wide_false_ue_territory_needs_a_ue_write(tmp_path: Path) -> None:
    repo = _repo(tmp_path, uproject=True)
    assert rb.trigger_fires(UE, ["scripts/lib/a.py"], repo) is True
    assert rb.trigger_fires(UE, ["scripts/lib/a.py"], repo, repo_wide=False) is False
    assert rb.trigger_fires(UE, ["Source/a.cpp"], repo, repo_wide=False) is True
    assert rb.trigger_fires(UE, ["Plugins/P/a.txt"], repo, repo_wide=False) is True


def test_halt_kind_and_causes_are_classified() -> None:
    assert ask_contract.HALT_RESEARCH_BELT == "research_belt"
    assert ask_contract.BELT_CAUSES == (
        "agent_missing", "agent_failed", "output_missing", "output_malformed", "knowledge_gap", "declaration_missing",
        "alignment_finding", "ue_bands_unsearched",
    )
    assert hrc.HALT_REMEDY["research_belt"] == (hrc.DECISION, None)
    assert hrc.is_irreversible("research_belt") and hrc.IRREVERSIBLE_KINDS["research_belt"].strip()
    assert not hrc.is_mechanical("research_belt")


def test_ue_territory_counts_source_extensions_only_in_a_ue_repo(tmp_path):
    trig = {"kind": "ue-territory"}
    assert not rb.trigger_fires(trig, ["src/x.h"], tmp_path, repo_wide=True)
    assert not rb.trigger_fires(trig, ["src/x.h"], tmp_path, repo_wide=False)
    assert rb.trigger_fires(trig, ["Game.uproject"], tmp_path, repo_wide=False)
    assert rb.trigger_fires(trig, ["Plugins/P/a.txt"], tmp_path, repo_wide=False)
    ue = tmp_path / "ue"
    ue.mkdir()
    (ue / "Game.uproject").write_text("{}", encoding="utf-8")
    assert rb.trigger_fires(trig, ["src/x.h"], ue, repo_wide=False)
    assert rb.trigger_fires(trig, ["Game.uproject"], tmp_path, repo_wide=True)
