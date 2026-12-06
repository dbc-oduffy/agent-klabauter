"""The default research route in a UE repo at M with scratch-only writes names the declared belt providers and the gate does not halt declaration_missing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate
from coordinator_core.ops.dispatch_emit import research_belts as rb
from coordinator_core.ops.dispatch_emit import ue_mandatory_belt
from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_pipeline_script, resolve_research_belts
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_research_belts import (
    KW,
    UE,
    _Defs,
    _decl,
    _plugin,
    _segment,
)

RUN = "warp-2026-12-03-research-route-aaaaaa"
SIZING = "state/sizings/2026-12/s.yaml"
SCRATCH = "state/scratch/research-run"
GAME_DEV = "game-dev"
ADDON = "example-retrieval-repo-ue-addon"
AGENTS = {
    f"{GAME_DEV}:planner": {"model": "sonnet"}, f"{GAME_DEV}:aligner": {"model": "sonnet"},
    f"{ADDON}:planner": {"model": "sonnet"}, f"{ADDON}:aligner": {"model": "sonnet"},
}


def _declare(tmp_path: Path, name: str) -> Path:
    return _plugin(tmp_path, name, **{
        "pre-planning-stage.json": _decl(name, "planner", "M", [UE], output_contract="json-only"),
        "end-of-run-research-check.json": _decl(
            name, "aligner", "L", [UE],
            schema="plugin-end-of-run-research-check", aligns_against="research-found-material",
        ),
    })


@pytest.fixture
def ue_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    roots = [_declare(tmp_path, GAME_DEV), _declare(tmp_path, ADDON)]
    monkeypatch.setattr(rb, "installed_plugin_roots", lambda: roots)
    monkeypatch.setattr(ue_mandatory_belt, "installed_plugin_roots", lambda: roots)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.agent_route._Definitions", lambda: _Defs(AGENTS))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "Example-Game-Repo.uproject").write_text("{}", encoding="utf-8")
    (repo / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")
    return repo


def _found(plugin: str) -> dict:
    return {
        "schema": "research-found-material", "schema_version": 1, "producer": f"{plugin}:planner", "sizing": SIZING,
        "findings": [{"topic": "t", "tool": "x", "query": "q", "cite": "c", "summary": "s"}], "thin_corpus": [],
    }


def _gate(repo: Path, slot: str, providers: list[dict], **params) -> dict:
    return gate._handler(
        {"run_id": RUN, "slot": slot, "providers": providers, "sizing": SIZING, "tshirt": "M", **params}, repo,
    )


def test_the_default_research_emit_names_both_plugins_for_scratch_only_writes(ue_repo: Path) -> None:
    belts = emit_op._research_belts_for(
        ue_repo, sizing_rel=SIZING, tshirt="M", ask_text="Research the sizing", writes=[SCRATCH],
    )
    assert belts is not None and belts.mandatory
    assert {p["plugin"] for p in belts.pre} == {ADDON, GAME_DEV}
    assert {p["plugin"] for p in belts.end} == {ADDON, GAME_DEV}


def test_the_pre_planning_leg_sends_research_and_no_writes_and_the_end_leg_sends_the_scratch_dirs(ue_repo: Path) -> None:
    belts = emit_op._research_belts_for(
        ue_repo, sizing_rel=SIZING, tshirt="M", ask_text="Research the sizing", writes=[SCRATCH],
    )
    script = compose_pipeline_script(*_segment(), rag_root=ue_repo.as_posix(), belts=belts, **KW)
    pre = script.split("_beltLeg('pre-planning'", 1)[1].split(");", 1)[0]
    assert "research: true" in pre and "writes:" not in pre
    end = script.split("_beltLeg('end-of-run'", 1)[1].split(");", 1)[0]
    assert "research: false" in end and "writes: _changedPaths" in end
    assert 'const _changedPaths = ["state/scratch/y"]' in script


def test_the_end_of_run_gate_with_the_emitted_providers_and_scratch_writes_is_not_declaration_missing(ue_repo: Path) -> None:
    belts = emit_op._research_belts_for(
        ue_repo, sizing_rel=SIZING, tshirt="M", ask_text="Research the sizing", writes=[SCRATCH],
    )
    reply = _gate(ue_repo, "end-of-run", list(belts.end), writes=[SCRATCH])
    assert reply.get("cause") != "declaration_missing", reply


def test_the_research_gate_with_scratch_writes_is_not_declaration_missing(ue_repo: Path) -> None:
    belts = emit_op._research_belts_for(
        ue_repo, sizing_rel=SIZING, tshirt="M", ask_text="Research the sizing", writes=[SCRATCH],
    )
    run_dir = ue_repo / "state" / "warp" / RUN
    for plugin in (GAME_DEV, ADDON):
        found = run_dir / "pre-planning" / plugin
        found.mkdir(parents=True)
        (found / "research-found-material.json").write_text(json.dumps(_found(plugin)), encoding="utf-8")
    reply = _gate(ue_repo, "pre-planning", list(belts.pre), research=True, writes=[SCRATCH])
    assert reply.get("cause") != "declaration_missing"
    assert reply["verdict"] == "ok", reply


def test_the_gate_with_no_providers_and_scratch_writes_resolves_the_declared_ones(ue_repo: Path) -> None:
    reply = _gate(ue_repo, "pre-planning", [], research=True, writes=[SCRATCH])
    assert reply.get("cause") != "declaration_missing"
    assert reply.get("cause") != "agent_missing"


def test_a_plan_run_with_real_non_ue_writes_owes_only_pre_planning(ue_repo: Path) -> None:
    assert ue_mandatory_belt.mandatory_slots(ue_repo, "M", ["scripts/a.py"]) == ("pre-planning",)
    plan_run = resolve_research_belts(
        ue_repo.as_posix(), sizing_rel=SIZING, tshirt="M", writes=["scripts/a.py"], research=False,
    )
    assert plan_run is not None and plan_run.end == ()
    assert {p["plugin"] for p in plan_run.pre} == {"game-dev", "example-retrieval-repo-ue-addon"}
    reply = _gate(ue_repo, "end-of-run", [], writes=["scripts/a.py"])
    assert reply["verdict"] == "ok", reply
    assert _gate(ue_repo, "pre-planning", [], writes=["scripts/a.py"]).get("cause") != "declaration_missing"
