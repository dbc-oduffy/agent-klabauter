"""An XS ask replayed through the default ask entry stays within the XS route's agent and startup-token bound."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, cli, xs_scout_values
from coordinator_core.ops.dispatch_emit.fanout_cost import STARTUP_TOKENS_PER_AGENT, FanoutCost

_FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "ask-20261210T113511-2a398d.json").read_text(encoding="utf-8"))

#: An XS ask emits a handful of agents; the startup bound follows from it at the per-agent estimate.
XS_AGENTS_BOUND = 6
XS_STARTUP_TOKENS_BOUND = XS_AGENTS_BOUND * STARTUP_TOKENS_PER_AGENT


def xs_bound_violations(fanout: dict | None) -> list[str]:
    """What a script's meta `fanout` object breaks of the XS route bound; empty when it holds."""
    if fanout is None:
        return ["the script carries no fanout meta"]
    out = []
    if fanout["expectedAgents"] > XS_AGENTS_BOUND:
        out.append(f"expectedAgents {fanout['expectedAgents']} > {XS_AGENTS_BOUND}")
    if fanout["startupTokensTotal"] > XS_STARTUP_TOKENS_BOUND:
        out.append(f"startupTokensTotal {fanout['startupTokensTotal']} > {XS_STARTUP_TOKENS_BOUND}")
    return out


def _script_names_land_run(reply: dict) -> bool:
    """Whether the emitted script at the reply's path routes its next_action through dispatch.land_run."""
    script = Path(reply["path"]).read_text(encoding="utf-8")
    return "next_action" in script and "dispatch.land_run" in script


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DELIVERABLE_ID", raising=False)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n")
    return tmp_path


def test_the_recorded_58_agent_estimate_breaks_the_bound() -> None:
    recorded = _FIXTURE["estimate_at_emit"]
    meta = FanoutCost(
        units=recorded["agents"], agents=recorded["agents"], basis="lower-bound",
        startup_tokens_per_agent=recorded["startup_tokens_per_agent"],
    ).meta_dict()
    assert meta["startupTokensTotal"] == recorded["startup_tokens_total"]
    assert len(xs_bound_violations(meta)) == 2


def test_an_over_bound_meta_fails_either_limit_alone() -> None:
    at_bound = FanoutCost(units=XS_AGENTS_BOUND, agents=XS_AGENTS_BOUND, basis="lower-bound").meta_dict()
    assert xs_bound_violations(at_bound) == []
    over_agents = FanoutCost(units=6, agents=XS_AGENTS_BOUND + 1, basis="lower-bound").meta_dict()
    assert [v.split()[0] for v in xs_bound_violations(over_agents)] == ["expectedAgents", "startupTokensTotal"]
    heavy = FanoutCost(units=1, agents=1, basis="lower-bound", startup_tokens_per_agent=XS_STARTUP_TOKENS_BOUND + 1).meta_dict()
    assert [v.split()[0] for v in xs_bound_violations(heavy)] == ["startupTokensTotal"]
    assert xs_bound_violations(None)


def test_the_replayed_xs_ask_emits_within_the_xs_bound(repo, capsys, monkeypatch) -> None:
    # The ask names no path, so the real supplier returns None for its text; the recorded scout values stand in for it.
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: _FIXTURE["scout_values"])
    assert cli.main(["--ask", _FIXTURE["ask_text"], "--repo-root", str(repo)]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert xs_bound_violations(reply["fanout"]) == []
    assert reply["fanout"]["expectedAgents"] < _FIXTURE["estimate_at_emit"]["agents"]
    assert _script_names_land_run(reply)
    assert any((repo / "state" / "sizings").rglob("*.yaml"))


#: Synthetic stand-in for ask-20261210T174939-712ef6 (text unavailable locally): one new JSON settings file plus two new
#: tests, sized M at emit with 76 agents / 4.1M startup tokens.
_712EF6_ASK = (
    "Create settings/widget_defaults.json holding the default widget limits, plus "
    "tests/test_widget_defaults.py and tests/test_widget_defaults_schema.py covering it."
)
_712EF6_ESTIMATE_AT_EMIT = {"agents": 76, "startup_tokens_total": 4_100_000}


@pytest.fixture
def small_surface_repo(repo):
    (repo / "settings").mkdir()
    (repo / "tests").mkdir()
    return repo


def test_the_recorded_76_agent_estimate_breaks_the_bound() -> None:
    meta = FanoutCost(units=76, agents=76, basis="lower-bound").meta_dict()
    assert meta["expectedAgents"] == _712EF6_ESTIMATE_AT_EMIT["agents"]
    assert len(xs_bound_violations(meta)) == 2


def test_a_three_new_file_surface_sizes_xs_through_the_real_supplier(small_surface_repo) -> None:
    values = xs_scout_values.xs_scout_values(str(small_surface_repo), _712EF6_ASK)
    assert values is not None
    assert values["tshirt"] in ("XS", "S")
    assert sorted(values["writes"]) == [
        "settings/widget_defaults.json",
        "tests/test_widget_defaults.py",
        "tests/test_widget_defaults_schema.py",
    ]


def test_the_three_new_file_ask_emits_within_the_xs_bound(small_surface_repo, capsys) -> None:
    assert cli.main(["--ask", _712EF6_ASK, "--repo-root", str(small_surface_repo)]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert xs_bound_violations(reply["fanout"]) == []
    assert reply["fanout"]["expectedAgents"] < _712EF6_ESTIMATE_AT_EMIT["agents"]
    assert _script_names_land_run(reply)
    assert any((small_surface_repo / "state" / "sizings").rglob("*.yaml"))


def test_a_four_source_file_ask_is_not_sized_by_the_scan(small_surface_repo) -> None:
    ask = (
        "Create settings/a_one.json, settings/b_two.json, settings/c_three.json and settings/d_four.json "
        "plus tests/test_a_one.py."
    )
    assert xs_scout_values.xs_scout_values(str(small_surface_repo), ask) is None


def test_the_replay_without_scout_values_is_what_the_bound_refuses(repo, capsys, monkeypatch) -> None:
    monkeypatch.setattr(xs_scout_values, "xs_scout_values", lambda *_: None)
    assert cli.main(["--ask", _FIXTURE["ask_text"], "--repo-root", str(repo)]) == 0
    reply = json.loads(capsys.readouterr().out)
    assert len(xs_bound_violations(reply["fanout"])) == 2
