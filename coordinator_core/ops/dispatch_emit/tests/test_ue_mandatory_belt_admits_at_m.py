"""A slot `mandatory_slots` owes keeps its declared providers at the run's size in every belt resolver, whatever their min_sizing."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, research_belts, ue_mandatory_belt
from coordinator_core.ops.dispatch_emit import plan_blitz_args as pba
from coordinator_core.ops.dispatch_emit import research_belt_gate_op as gate
from coordinator_core.ops.dispatch_emit.pipeline_compose import resolve_research_belts
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_research_belts import _plugin as _ask_plugin
from coordinator_core.ops.dispatch_emit.tests.test_emit_research_belts import _PLAN_REL, _UE, _plugin, _repo


class _NoDefs:
    def get(self, _agent_type: str):
        return None


def _ue(monkeypatch: pytest.MonkeyPatch, roots: list[Path], *, ue: bool) -> None:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ue_mandatory_belt, "is_ue_repo", lambda _root: ue)
    monkeypatch.setattr(research_belts.ue_route_source, "is_ue_repo", lambda _root: ue)


@pytest.mark.parametrize("ue,kept", [(True, True), (False, False)])
def test_research_belts_keep_a_provider_above_m_only_in_a_ue_repo(monkeypatch, tmp_path, ue, kept) -> None:
    roots = [_plugin(tmp_path, "late-plug", floor="L", triggers=_UE)]
    _ue(monkeypatch, roots, ue=ue)
    belts = resolve_research_belts("/repo", sizing_rel="s.yaml", tshirt="M", writes=["Source/a.cpp"], roots=roots, defs=_NoDefs())
    if kept:
        assert belts is not None and [p["plugin"] for p in belts.pre] == ["late-plug"]
        assert [p["plugin"] for p in belts.end] == ["late-plug"]
    else:
        assert belts is None


def test_a_ue_repo_below_m_still_gates_the_provider_by_size(monkeypatch, tmp_path) -> None:
    roots = [_plugin(tmp_path, "late-plug", floor="L", triggers=_UE)]
    _ue(monkeypatch, roots, ue=True)
    assert resolve_research_belts("/repo", sizing_rel="s.yaml", tshirt="S", writes=["Source/a.cpp"], roots=roots, defs=_NoDefs()) is None


@pytest.mark.parametrize("ue,kept", [(True, True), (False, False)])
def test_plan_belts_keep_a_provider_above_m_only_in_a_ue_repo(monkeypatch, tmp_path, ue, kept) -> None:
    repo = _repo(tmp_path, tshirt="M")
    roots = [_plugin(tmp_path, "late-plug", floor="L", triggers=_UE)]
    _ue(monkeypatch, roots, ue=ue)
    belts = emit.resolve_plan_belts((repo / _PLAN_REL).read_text(encoding="utf-8"), repo, plan_path=_PLAN_REL, roots=roots, defs=_NoDefs())
    if kept:
        assert belts is not None and [p["plugin"] for p in belts.pre] == ["late-plug"]
    else:
        assert belts is None


@pytest.mark.parametrize("ue,kept", [(True, True), (False, False)])
def test_plan_blitz_pre_planning_keeps_a_provider_above_m_only_in_a_ue_repo(monkeypatch, tmp_path, ue, kept) -> None:
    _ue(monkeypatch, [_plugin(tmp_path, "late-plug", floor="L", triggers=_UE)], ue=ue)
    got = pba.pre_planning(tmp_path, {"estimate": {"tshirt": "M"}, "writes": ["Source/a.cpp"]})
    if kept:
        assert got is not None and [p["plugin"] for p in got["providers"]] == ["late-plug"]
    else:
        assert got is None


@pytest.mark.parametrize("ue,owed", [(True, True), (False, False)])
def test_the_ask_size_filter_marks_an_owed_slot_so_the_run_time_filter_keeps_it(monkeypatch, tmp_path, ue, owed) -> None:
    _ue(monkeypatch, [], ue=ue)
    assert ask_compose.belt_slot_owed("REPO", research_belts.SLOT_PRE_PLANNING) is owed
    providers = research_belts.resolve(research_belts.SLOT_PRE_PLANNING, tmp_path, writes=["Source/a.cpp"], roots=[_ask_plugin(tmp_path, "late-plug", floor="L")])["providers"]
    leg = [f"const x = {ask_compose._belt_legs._providers_js(providers)};"]
    wrapped = "\n".join(ask_compose._belt_leg_lines(leg, providers, owed))
    assert ('"owed": true' in wrapped) is owed
    assert "m.owed && order.indexOf(t) >= order.indexOf('M')" in ask_compose._BELT_PICK_JS


def test_a_non_owed_slot_carries_no_owed_flag_in_the_size_filter() -> None:
    assert "owed" not in ask_compose._belt_sizes_js([{"plugin": "p", "min_sizing": "L"}])


def test_the_gate_admits_the_declared_provider_in_pre_planning_instead_of_halting_declaration_missing(monkeypatch, tmp_path) -> None:
    roots = [_plugin(tmp_path / "plugins", "late-plug", floor="L", triggers=_UE)]
    _ue(monkeypatch, roots, ue=True)
    out = gate._handler(
        {"run_id": "run-1", "slot": "pre-planning", "providers": [], "sizing": "s.yaml", "tshirt": "M", "writes": ["Source/a.cpp"]}, repo_root=tmp_path
    )
    assert out["verdict"] == gate.VERDICT_OK
    assert [(r["plugin"], r["cause"]) for r in out["skipped"]] == [("late-plug", "found_missing")]


def test_the_gate_admits_the_declared_provider_at_end_of_run_instead_of_halting_declaration_missing(monkeypatch, tmp_path) -> None:
    roots = [_plugin(tmp_path / "plugins", "late-plug", floor="L", triggers=_UE)]
    _ue(monkeypatch, roots, ue=True)
    out = gate._handler(
        {"run_id": "run-1", "slot": "end-of-run", "providers": [], "sizing": "s.yaml", "tshirt": "M", "writes": ["Source/a.cpp"]}, repo_root=tmp_path
    )
    assert (out["verdict"], out["cause"], out["plugin"]) == ("research_belt", "output_missing", "late-plug")


def test_an_admitted_provider_whose_checker_returns_without_the_declared_file_names_that_path(monkeypatch, tmp_path) -> None:
    run = "warp-2026-12-02-belt-cccccc"
    roots = [_plugin(tmp_path / "plugins", "late-plug", floor="L", triggers=_UE)]
    _ue(monkeypatch, roots, ue=True)
    elsewhere = tmp_path / "state" / "warp" / run / "pre-planning" / "elsewhere"
    elsewhere.mkdir(parents=True)
    (elsewhere / "research-found-material.json").write_text("{}", encoding="utf-8")
    out = gate._handler(
        {"run_id": run, "slot": "pre-planning", "providers": [], "sizing": "s.yaml", "tshirt": "M", "writes": ["Source/a.cpp"]}, repo_root=tmp_path
    )
    assert out["verdict"] == gate.VERDICT_OK
    assert [(r["plugin"], r["cause"]) for r in out["skipped"]] == [("late-plug", "found_missing")]
    assert f"state/warp/{run}/pre-planning/late-plug" in out["skipped"][0]["message"]


def test_the_gate_still_halts_declaration_missing_when_nothing_is_declared(monkeypatch, tmp_path) -> None:
    _ue(monkeypatch, [], ue=True)
    out = gate._handler({"run_id": "run-1", "slot": "pre-planning", "providers": [], "sizing": "s.yaml", "tshirt": "M"}, repo_root=tmp_path)
    assert out["verdict"] == "research_belt" and out["cause"] == "declaration_missing"


def test_the_end_of_run_gate_does_not_admit_a_provider_when_the_writes_carry_no_ue_surface(monkeypatch, tmp_path) -> None:
    roots = [_plugin(tmp_path / "plugins", "late-plug", floor="L", triggers=_UE)]
    _ue(monkeypatch, roots, ue=True)
    params = {"run_id": "run-1", "slot": "end-of-run", "providers": [], "sizing": "s.yaml", "tshirt": "M", "writes": ["README.md"]}
    assert gate._handler(params, repo_root=tmp_path).get("verdict") != "research_belt"
    assert gate._handler({**params, "writes": ["Source/a.cpp"]}, repo_root=tmp_path).get("cause") != "declaration_missing"


def test_a_non_ue_repo_gate_never_admits_a_declared_provider_for_an_empty_slot(monkeypatch, tmp_path) -> None:
    roots = [_plugin(tmp_path / "plugins", "late-plug", floor="L", triggers=_UE)]
    _ue(monkeypatch, roots, ue=False)
    out = gate._handler(
        {"run_id": "run-1", "slot": "pre-planning", "providers": [], "sizing": "s.yaml", "tshirt": "M", "writes": ["Source/a.cpp"]}, repo_root=tmp_path
    )
    assert out.get("verdict") == gate.VERDICT_OK
