"""peer_roster_registry_cost: report shape over a small fixture and the exit-code logic; no timing assertion."""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks import peer_roster_registry_cost as bench

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _report(roster: float = 10.0, holds: float = 10.0, unreg: float = 1.0, within: bool = True, removed: int = 0) -> dict:
    return {
        "peer_roster": {"worst_process_ms": roster},
        "co_declared_peer_holds": {"worst_process_ms": holds},
        "unregister": {"process_ms": unreg},
        "idle_growth": {"growth_ms": 0.1 if within else 9.0, "within_bound": within},
        "live_rows_removed": removed,
    }


def test_a_report_inside_every_bound_has_no_failures() -> None:
    assert bench.bar_failures(_report()) == []


@pytest.mark.parametrize(
    ("report", "figure"),
    [
        (_report(roster=bench.BAR_MS), "session.peer_roster"),
        (_report(holds=bench.BAR_MS), "co_declared_peer_holds"),
        (_report(unreg=bench.BAR_MS), "unregister"),
        (_report(within=False), "idle_growth"),
        (_report(removed=1), "live_rows_removed"),
    ],
)
def test_each_figure_over_its_bound_is_named(report: dict, figure: str) -> None:
    failures = bench.bar_failures(report)
    assert len(failures) == 1
    assert figure in failures[0]


def test_enforce_bar_exits_2_on_a_failed_figure_and_0_without_the_flag(monkeypatch, capsys) -> None:
    failing = {**_report(roster=999.0), "failures": ["session.peer_roster worst warm process_ms 999.0 >= 200"]}
    monkeypatch.setattr(bench, "measure", lambda **_k: failing)
    assert bench.main(["--enforce-bar"]) == 2
    assert "BAR NOT MET: session.peer_roster" in capsys.readouterr().err
    assert bench.main([]) == 0
    monkeypatch.setattr(bench, "measure", lambda **_k: {**_report(), "failures": []})
    assert bench.main(["--enforce-bar"]) == 0


def test_a_small_fixture_reports_both_calls_the_split_idle_growth_and_no_removed_live_row() -> None:
    report = bench.measure(ended=50, old_ended=10, live=6, siblings=3, dead=4, repeats=2)
    assert report["tree"]["coordinator_core_file"].endswith("__init__.py")
    for key in ("peer_roster", "co_declared_peer_holds"):
        assert len(report[key]["warm_process_ms"]) == 2
        assert report[key]["worst_process_ms"] == max(report[key]["warm_process_ms"])
        assert report[key]["first_call_process_ms"] >= 0
        assert report[key]["legs"]
    assert "host_session_registry.snapshot" in report["peer_roster"]["legs"]
    assert "sibling_claims.unlanded_run_ids" in report["co_declared_peer_holds"]["legs"]
    assert set(report["idle"]) == {"ended_rows", "zero_ended_rows"}
    assert set(report["idle_growth"]) == {"growth_ms", "bound_ms", "within_bound"}
    assert report["live_rows_removed"] == 0
    assert report["failures"] == bench.bar_failures(report)
