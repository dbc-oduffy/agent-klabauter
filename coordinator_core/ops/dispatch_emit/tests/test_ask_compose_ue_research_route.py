"""compose_ask_script in a UE repo sends its research, prefetch, halt-fix and revise legs to the ue-addon agent."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.bash_guards import _rag_serving
from coordinator_core.ops.dispatch_emit import ask_compose, prompt_fragments, research_belts
from coordinator_core.ops.dispatch_emit import self_correction as sc
from coordinator_core.ops.dispatch_emit import ue_research_route as urr
from coordinator_core.ops.dispatch_emit.ask_plan_blitz import AskPlanBlitzRefused
from coordinator_core.ops.dispatch_emit.tests._shared_expand import merge_adjacent_literals
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_rag_prefetch import _STUB_KW

ADDON_AGENT = "example-retrieval-repo-ue-addon:ue-research-belt"
CLAUSE_MARK = "source=unreal"
REPO = "REPO"


def _plugin(base: Path, name: str, agent: str) -> Path:
    root = base / name
    (root / "agents").mkdir(parents=True)
    (root / "pre-planning-stage.json").write_text(json.dumps({
        "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": f"{name}:{agent}",
        "min_sizing": "XS", "model": "sonnet", "write_triggers": [{"kind": "ue-territory"}]}))
    (root / "agents" / f"{agent}.md").write_text("---\nname: x\nmodel: sonnet\n---\nb\n")
    return root


def _world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, ue: bool, addon: bool = True) -> str:
    base = tmp_path / "plugins"
    base.mkdir()
    roots = [_plugin(base, "game-dev", "ue-corpus-checker")]
    if addon:
        roots.append(_plugin(base, "project-rag-ue-addon", "ue-research-belt"))
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts.ue_route_source, "is_ue_repo", lambda _root: ue)
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: ue)
    monkeypatch.setattr(urr, "is_ue_repo", lambda _root: ue)
    monkeypatch.setattr(_rag_serving, "serves_repo", lambda cwd=None: True)
    monkeypatch.setattr(ask_compose, "sizing_declares_research_scope", lambda *_: True)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(
        ask_compose, "_resolve_stage_agents",
        lambda *_a, **_k: (dict(ask_compose._STAGE_DEFAULTS), {s: None for s in ask_compose._STAGE_DEFAULTS}, False),
    )
    monkeypatch.setattr(ask_compose, "_ue_docs_checker", lambda _root: (False, None))
    return REPO


def _compose(repo: str, staged_sink: dict | None = None) -> str:
    kw =dict(repo_root=repo, prompt="do a big thing", sizing_rel=None, run_id="run-1", session_id=None, script_path="x.mjs")
    staged: dict = {}
    try:
        script = ask_compose.compose_ask_script(**kw, staged_out=staged)
    except (AskPlanBlitzRefused, ask_compose.AskComposeRefused):
        staged = {}
        script = ask_compose.compose_ask_script(**kw, **_STUB_KW, staged_out=staged)
    if staged_sink is not None:
        staged_sink.update(staged)
    return script + "\n" + "\n".join(str(v) for v in staged.values())


def _call_options(script: str, label: str) -> str:
    return re.search(r"\{ label: '" + re.escape(label) + r"[^']*'.*?\}", script).group(0)


def test_ue_repo_prefetch_leg_takes_the_addon_agent_and_clause(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(_world(monkeypatch, tmp_path, ue=True))
    options = _call_options(script, "rag-prefetch")
    assert f"agentType: '{ADDON_AGENT}'" in options and "coordinator:research-scout" not in options
    assert CLAUSE_MARK in script


def test_non_ue_repo_script_carries_no_routing_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(_world(monkeypatch, tmp_path, ue=False))
    assert "agentType: 'coordinator:research-scout'" in _call_options(script, "rag-prefetch")
    assert CLAUSE_MARK not in script and ADDON_AGENT not in script


def test_non_ue_script_is_byte_identical_with_the_routing_removed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _world(monkeypatch, tmp_path, ue=False)
    routed = _compose(repo)
    monkeypatch.setattr(ask_compose, "_ue_research_route", lambda _root: None)
    assert _compose(repo) == routed


def _recover(ue_route):
    return ask_compose._review_recover_js(
        head="H", anchor="A", session_tail="", record_dir="rec", run_id="run-1", repo_root=REPO, ue_route=ue_route,
    )


def test_both_halt_fix_prompts_carry_the_clause_in_a_ue_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    route = ask_compose._ue_research_route(_world(monkeypatch, tmp_path, ue=True))
    assert route["agent_type"] == ADDON_AGENT and route["model"] == "sonnet"
    assert _recover(route).count(route["clause"]) == 2
    assert CLAUSE_MARK not in _recover(None)


def test_halt_fix_prompt_appends_the_clause_only_when_given() -> None:
    assert sc.halt_fix_prompt("g", "s", "f", "n.jsonl") == sc.halt_fix_prompt("g", "s", "f", "n.jsonl", "")
    assert sc.halt_fix_prompt("g", "s", "f", "n.jsonl", "CLAUSE-X").endswith(" CLAUSE-X")


def test_objective_research_leg_takes_the_addon_agent_in_a_ue_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    route = ask_compose._ue_research_route(_world(monkeypatch, tmp_path, ue=True))
    kw = dict(
        head="H", anchor="A", session_tail="", run_id="run-1", objective_rel="objectives/o.md",
        settings=ask_compose.objective_defaults(), credited_js="[]",
    )
    routed = ask_compose._objective_js(**kw, ue_route=route)
    assert f"agentType: '{ADDON_AGENT}'" in _call_options(routed, "objective-research")
    assert route["clause"] in routed
    plain = ask_compose._objective_js(**kw)
    assert "agentType: 'coordinator:research-scout'" in _call_options(plain, "objective-research")
    assert CLAUSE_MARK not in plain


def test_plan_revise_prompt_carries_the_clause_in_a_ue_repo_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    staged: dict = {}
    ue_script = merge_adjacent_literals(_compose(_world(monkeypatch, tmp_path, ue=True), staged))
    clause = urr.ROUTING_CLAUSE({"agent_type": ADDON_AGENT, "source": "unreal"})

    tail = ask_compose._LEDGER_SERVE_SENTENCE.rstrip()[-40:]
    revise = ue_script[: ue_script.index("label: 'plan-revise")].rsplit("await agent(", 1)[-1]
    assert re.search(re.escape(tail).replace("'", r"\\?'"), revise)
    assert clause in revise
    assert revise.index("Pulled plan: ") < revise.index(clause)

    prefetch = ue_script[: ue_script.index("label: 'rag-prefetch")].rsplit("await agent(", 1)[-1]
    assert any(clause in str(staged[ref]) for ref in re.findall(r"_readStagedPrompt\('([^']+)'\)", prefetch))

    halt_fix_prompts = [
        segment
        for text in (ue_script, *staged.values())
        for segment in merge_adjacent_literals(str(text)).split("label: 'halt-fix'")[:-1]
    ]
    assert len(halt_fix_prompts) >= 2
    assert all(clause in segment for segment in halt_fix_prompts)


def test_a_ue_repo_without_the_addon_never_routes_to_the_web(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    route = ask_compose._ue_research_route(_world(monkeypatch, tmp_path, ue=True, addon=False))
    assert "agent_type" not in route and "never fall back to the web" in route["clause"]
    assert ask_compose._routed_research_agent(route, "coordinator:research-scout") == {"agent_type": "coordinator:research-scout"}
