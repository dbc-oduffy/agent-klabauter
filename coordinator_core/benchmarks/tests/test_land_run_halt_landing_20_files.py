"""`--halt-landing-files` lands both halt kinds through the commit and gates on commit plus whole-op time."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.benchmarks import land_run_leg_budget_profile as prof


pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _whole(case: str, ms: float, committed: bool) -> prof.AxisRow:
    return prof.AxisRow(prof.WHOLE_OP, ms, attribution={"halt_case": case, "committed": committed, "outcome": "x"})


def test_verdict_passes_only_committed_cases_under_the_bar() -> None:
    under = [_whole(case, prof.BAR_MS - 1, True) for case in prof.HALT_CASES]
    assert prof.halt_landing_breaches(under) == []
    over = [_whole(prof.HALT_CASES[0], prof.BAR_MS, True), _whole(prof.HALT_CASES[1], 1.0, False)]
    breaches = prof.halt_landing_breaches(over)
    assert len(breaches) == 2 and "bar" in breaches[0] and "no halt commit" in breaches[1]
    assert prof.halt_landing_breaches(under[:1]) == [f"{prof.HALT_CASES[1]}: no {prof.WHOLE_OP} row"]


def test_the_fixture_names_twenty_files_split_between_products_and_tests() -> None:
    products, tests = prof.halt_landing_paths(20)
    assert len(products) == len(tests) == 10
    with pytest.raises(ValueError):
        prof.halt_landing_paths(1)


def test_a_small_halt_landing_commits_for_both_kinds_and_reaches_its_steps(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    rows = prof.run_halt_landing(source, 4, attribute=False)

    reached = {}
    for case in prof.HALT_CASES:
        case_rows = [r for r in rows if r.attribution["halt_case"] == case]
        whole = next(r for r in case_rows if r.axis == prof.WHOLE_OP)
        assert whole.attribution["committed"] is True, whole.attribution
        reached[case] = {r.attribution["leg"] for r in case_rows
                         if r.axis.startswith(prof.LEG_AXIS_PREFIX) and r.attribution["measured"]}
        assert prof.LEG_HALT_COMMIT in reached[case]
        assert {r.attribution["leg"] for r in case_rows if r.axis.startswith(prof.LEG_AXIS_PREFIX)} >= set(prof.HALT_STEP_LEGS)

    assert "halted_record_eviction.close_over" in reached["dependents_unstarted"]
    assert "land_run_halt._land.own_set" in reached["review_blocked"]
