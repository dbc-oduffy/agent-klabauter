"""ue_research_route: addon provider selection, the routing clause, the band-proof refusal and the web guard."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit import ue_research_route as urr


ADDON = "example-retrieval-repo-ue-addon"


class _Defs:
    def get(self, _agent_type: str):
        return None


def _core(route: dict) -> dict:
    return {k: route[k] for k in ("agent_type", "source")}


def _plugin(base: Path, name: str, agent: str, *, installed: bool = True) -> Path:
    root = base / name
    (root / "agents").mkdir(parents=True)
    (root / "pre-planning-stage.json").write_text(json.dumps({
        "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": f"{name}:{agent}",
        "min_sizing": "XS", "write_triggers": [{"kind": "ue-territory"}]}))
    if installed:
        (root / "agents" / f"{agent}.md").write_text("---\nname: x\nmodel: sonnet\n---\nb\n")
    return root


@pytest.fixture
def ue_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "game"
    repo.mkdir()
    (repo / "Game.uproject").write_text("{}")
    return repo


def test_non_ue_repo_has_no_route(tmp_path: Path) -> None:
    repo = tmp_path / "plain"
    repo.mkdir()
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, ADDON, "ue-research-belt")]
    assert urr.route_for(repo, roots=roots, defs=_Defs()) is None


def test_route_picks_the_addon_not_the_first_provider(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [
        _plugin(base, ADDON, "ue-research-belt"),
        _plugin(base, "game-dev", "ue-corpus-checker"),
    ]
    for order in (roots, list(reversed(roots))):
        route = urr.route_for(ue_repo, roots=order, defs=_Defs())
        assert _core(route) == {"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"}


def test_installed_layout_resolves_the_real_namespace_from_the_declaration(ue_repo: Path, tmp_path: Path) -> None:
    installed = tmp_path / "plugin"
    installed.mkdir()
    roots = [_plugin(installed, "game-dev", "ue-corpus-checker"), _plugin(installed, ADDON, "ue-research-belt")]
    assert _core(urr.route_for(ue_repo, roots=roots, defs=_Defs())) == {"agent_type": f"{ADDON}:ue-research-belt", "source": "unreal"}


def test_route_follows_a_renamed_provider_without_code_knowing_the_name(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, "renamed-ue-addon", "ue-research-belt"), _plugin(base, "game-dev", "ue-corpus-checker")]
    assert _core(urr.route_for(ue_repo, roots=roots, defs=_Defs())) == {"agent_type": "renamed-ue-addon:ue-research-belt", "source": "unreal"}


def test_absent_addon_is_a_refusal_not_a_web_fallback(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, "game-dev", "ue-corpus-checker")]
    refusal = urr.route_for(ue_repo, roots=roots, defs=_Defs())
    assert isinstance(refusal, str) and "never fall back to the web" in refusal


def test_missing_declaration_is_a_refusal_not_a_web_fallback(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    root = _plugin(base, ADDON, "ue-research-belt")
    (root / "pre-planning-stage.json").unlink()
    refusal = urr.route_for(ue_repo, roots=[root], defs=_Defs())
    assert isinstance(refusal, str) and "never fall back to the web" in refusal


def test_addon_with_agent_not_installed_is_a_refusal(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, ADDON, "ue-research-belt", installed=False)]
    refusal = urr.route_for(ue_repo, roots=roots, defs=_Defs())
    assert isinstance(refusal, str) and "ue-research-belt" in refusal and ADDON in refusal


def test_two_plugins_holding_the_researcher_role_is_a_typed_refusal_naming_both(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [
        _plugin(base, ADDON, "ue-research-belt"),
        _plugin(base, "rival-ue-addon", "ue-research-agent"),
        _plugin(base, "game-dev", "ue-corpus-checker"),
    ]
    refusal = urr.route_for(ue_repo, roots=roots, defs=_Defs())
    assert isinstance(refusal, str) and ADDON in refusal and "rival-ue-addon" in refusal and "game-dev" not in refusal


def test_researcher_helpers_ignore_non_researcher_and_malformed_providers() -> None:
    rows = [
        {"plugin": "game-dev", "agent_type": "game-dev:ue-corpus-checker"},
        {"plugin": ADDON, "agent_type": f"{ADDON}:ue-research-belt"},
        {"plugin": "x"},
        "junk",
    ]
    assert urr.addon_plugins(rows) == {ADDON}
    assert [p["plugin"] for p in urr.researcher_providers(rows)] == [ADDON]


def test_a_non_ue_research_agent_declaring_ue_territory_is_not_the_researcher(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, ADDON, "ue-research-belt"), _plugin(base, "web-tools", "web-research-agent")]
    assert _core(urr.route_for(ue_repo, roots=roots, defs=_Defs())) == {"agent_type": f"{ADDON}:ue-research-belt", "source": "unreal"}
    assert urr.addon_plugins([{"plugin": "web-tools", "agent_type": "web-tools:web-research-agent"}]) == set()


def test_routing_clause_names_agent_and_source() -> None:
    clause = urr.ROUTING_CLAUSE({"agent_type": "example-retrieval-repo-ue-addon:ue-research-belt", "source": "unreal"})
    assert "example-retrieval-repo-ue-addon:ue-research-belt" in clause
    assert "source=unreal" in clause and "no WebSearch or WebFetch" in clause
    assert "\n" not in clause


_GOOD = {"source": "unreal", "bands": ["engine_source"], "queries": 3}


def test_band_proof_accepts_a_complete_block() -> None:
    assert urr.band_search_refusal({urr.BAND_PROOF_KEY: _GOOD}) is None


@pytest.mark.parametrize("doc", [
    {},
    None,
    {urr.BAND_PROOF_KEY: "yes"},
    {urr.BAND_PROOF_KEY: {**_GOOD, "source": "web"}},
    {urr.BAND_PROOF_KEY: {**_GOOD, "bands": []}},
    {urr.BAND_PROOF_KEY: {**_GOOD, "bands": ["a", 3]}},
    {urr.BAND_PROOF_KEY: {**_GOOD, "bands": "engine_source"}},
    {urr.BAND_PROOF_KEY: {**_GOOD, "queries": 0}},
    {urr.BAND_PROOF_KEY: {**_GOOD, "queries": True}},
    {urr.BAND_PROOF_KEY: {**_GOOD, "queries": "3"}},
])
def test_band_proof_refuses_each_malformed_block(doc) -> None:
    assert isinstance(urr.band_search_refusal(doc), str)


@pytest.mark.parametrize("text,expect", [
    ("Research how AActor ticking works using WebSearch.", True),
    ("Look up the Niagara emitter API at https://dev.epicgames.com/documentation using WebFetch.", True),
    ("Seed: Niagara emitter docs at https://dev.epicgames.com/documentation, read from the corpus.", True),
    ("Search the web for Unreal Engine 5 Lumen settings.", True),
    ("Unreal research: use project_semantic_search source=unreal; no WebSearch or WebFetch for an Unreal fact.", False),
    ("Never use the web for Blueprint facts.", False),
    ("Research the python packaging flow using WebSearch.", False),
    ("Unreal Blueprint nodes, answered from the corpus.", False),
    ("", False),
    (None, False),
])
def test_brief_sends_ue_to_web(text, expect) -> None:
    assert urr.brief_sends_ue_to_web(text) is expect


def test_ue_bands_unsearched_is_a_belt_cause() -> None:
    assert ac.BELT_CAUSE_UE_BANDS_UNSEARCHED == "ue_bands_unsearched"
    assert ac.BELT_CAUSE_UE_BANDS_UNSEARCHED in ac.BELT_CAUSES


def test_route_carries_the_provenance_of_the_installed_root_it_bound(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, "game-dev", "ue-corpus-checker"), _plugin(base, ADDON, "ue-research-belt")]
    route = urr.route_for(ue_repo, roots=roots, defs=_Defs())
    assert route["plugin"] == ADDON
    assert route["root"] == roots[1].as_posix()
    assert route["declaration"] == (roots[1] / "pre-planning-stage.json").as_posix()


def test_registration_check_reports_the_resolved_provider_and_every_candidate(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, "game-dev", "ue-corpus-checker"), _plugin(base, ADDON, "ue-research-belt")]
    before = sorted(p.as_posix() for p in base.rglob("*"))
    report = urr.registration_check(ue_repo, roots=roots, defs=_Defs())
    assert report["ue_repo"] is True and report["refusal"] is None
    assert report["route"]["agent_type"] == f"{ADDON}:ue-research-belt"
    by_plugin = {p["plugin"]: p for p in report["providers"]}
    assert by_plugin[ADDON]["researcher"] is True and by_plugin[ADDON]["root"] == roots[1].as_posix()
    assert by_plugin["game-dev"]["researcher"] is False
    assert sorted(p.as_posix() for p in base.rglob("*")) == before


def test_registration_check_refuses_without_a_researcher_and_for_a_non_ue_repo(ue_repo: Path, tmp_path: Path) -> None:
    base = tmp_path / "plugins"
    base.mkdir()
    only_game_dev = [_plugin(base, "game-dev", "ue-corpus-checker")]
    report = urr.registration_check(ue_repo, roots=only_game_dev, defs=_Defs())
    assert report["route"] is None and "no installed plugin declares" in report["refusal"]
    assert [p["plugin"] for p in report["providers"]] == ["game-dev"]
    plain = tmp_path / "plain"
    plain.mkdir()
    assert urr.registration_check(plain, roots=only_game_dev, defs=_Defs()) == {"ue_repo": False, "route": None, "refusal": None, "providers": [], "engine": urr.engine_identity()}


def test_compose_path_binds_the_real_namespace_in_either_install_order(ue_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import research_belts

    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, "game-dev", "ue-corpus-checker"), _plugin(base, ADDON, "ue-research-belt")]
    before = sorted(p.as_posix() for p in base.rglob("*")) + sorted(p.as_posix() for p in ue_repo.rglob("*"))
    for order in (roots, list(reversed(roots))):
        monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda order=order: order)
        route = urr.compose_route(ue_repo)
        assert route["agent_type"] == f"{ADDON}:ue-research-belt"
        assert route["source"] == "unreal" and route["plugin"] == ADDON
        assert ADDON in route["clause"]
    assert sorted(p.as_posix() for p in base.rglob("*")) + sorted(p.as_posix() for p in ue_repo.rglob("*")) == before


def test_a_failed_root_listing_is_a_refusal_naming_the_cause(ue_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import research_belts

    def _boom():
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(research_belts, "installed_plugin_roots", _boom)
    refusal = urr.route_for(ue_repo, defs=_Defs())
    assert isinstance(refusal, str) and "registry unreadable" in refusal and "never fall back to the web" in refusal
    report = urr.registration_check(ue_repo, defs=_Defs())
    assert report["route"] is None and "registry unreadable" in report["refusal"] and report["providers"] == []


def _gate_found(agent: str, sizing: str) -> dict:
    return {
        "schema": "research-found-material", "schema_version": 1, "producer": agent, "sizing": sizing,
        "findings": [], "thin_corpus": [{"topic": "t", "owner": "o", "note": "n"}],
    }


@pytest.mark.parametrize("proof,halts", [(None, True), ({"source": "unreal", "bands": ["engine_source"], "queries": 2}, False)])
def test_gate_holds_a_renamed_researcher_to_the_band_proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proof, halts: bool) -> None:
    from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate

    run, sizing, plugin = "warp-2026-11-30-belt-aaaaaa", "state/sizings/2026-11/s.yaml", "renamed-ue-addon"
    agent = f"{plugin}:ue-research-belt"
    monkeypatch.setattr(urr, "is_ue_repo", lambda _root: True)
    out_dir = tmp_path / "state" / "warp" / run / "pre-planning" / plugin
    out_dir.mkdir(parents=True)
    doc = _gate_found(agent, sizing)
    if proof is not None:
        doc[urr.BAND_PROOF_KEY] = proof
    (out_dir / "research-found-material.json").write_text(json.dumps(doc))
    (out_dir / "corpus-basis.md").write_text(
        "---\nverdict: SUFFICIENT\ndecisions:\n  - {id: D1, decision: d, confidence: high}\noverall_confidence: high\n"
        "research_commissions: []\n---\n\n## D1 - title\n\n```yaml\ndecision: d\nrecommended_method: m\n"
        "sources:\n  - {corpus_path: corpus/knowledge/a.md, title: A}\nconfidence: high\ngaps: \"\"\n```\n")
    out = gate._handler(
        {"run_id": run, "slot": "pre-planning", "sizing": sizing,
         "providers": [{"plugin": plugin, "agent_type": agent, "missing": False}]},
        repo_root=tmp_path)
    if halts:
        assert (out["cause"], out["plugin"]) == (ac.BELT_CAUSE_UE_BANDS_UNSEARCHED, plugin)
    else:
        assert out["verdict"] == "ok" and out["cause"] is None


def test_registration_report_names_the_engine_checkout_and_the_cli_exit_follows_the_refusal(ue_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    from coordinator_core.ops.dispatch_emit import research_belts

    identity = urr.engine_identity()
    assert identity["engine_root"] and (identity["checkout"] == "" or len(identity["checkout"]) == 40)
    base = tmp_path / "plugins"
    base.mkdir()
    only_game_dev = [_plugin(base, "game-dev", "ue-corpus-checker")]
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: only_game_dev)
    assert urr.main([str(ue_repo)]) == 1
    assert json.loads(capsys.readouterr().out)["engine"] == identity
    addon = [_plugin(base, ADDON, "ue-research-belt")]
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: addon)
    assert urr.main([str(ue_repo)]) == 0
    assert json.loads(capsys.readouterr().out)["route"]["plugin"] == ADDON
