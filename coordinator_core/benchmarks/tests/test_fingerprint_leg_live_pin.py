"""Pin on `benchmarks.fingerprint_leg_live`: the JSON shape and the 500ms warm bar on a hermetic fixture."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.benchmarks import fingerprint_leg_live as bench

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

KEYS = {"cold_ms", "warm_ms", "git_spawns", "components", "equal"}


@pytest.fixture(scope="module")
def measured() -> dict:
    return bench.measure_fixture()


def test_the_report_carries_the_pinned_keys(measured) -> None:
    assert KEYS <= set(measured)
    assert set(measured["components"]) == set(bench.COMPONENTS)
    assert set(measured["cold_components"]) == set(bench.COMPONENTS)
    json.dumps(measured)


def test_the_warm_leg_stays_under_the_budget(measured) -> None:
    assert measured["warm_ms"] < bench.BAR_MS, measured


def test_the_cached_result_equals_a_recomputation(measured) -> None:
    assert measured["equal"] is True


def test_an_absent_halted_run_is_refused_not_guessed(tmp_path: Path) -> None:
    with pytest.raises(bench.NoHaltedRun):
        bench.newest_halted_run(tmp_path)


def test_a_run_without_resume_json_is_not_picked(tmp_path: Path) -> None:
    run = tmp_path / "state" / "warp" / "r1"
    run.mkdir(parents=True)
    (run / "halted.json").write_text(json.dumps({"sizing_rel": "s.yaml"}), encoding="utf-8")
    with pytest.raises(bench.NoHaltedRun):
        bench.newest_halted_run(tmp_path)
    (run / "resume.json").write_text("{}", encoding="utf-8")
    assert bench.newest_halted_run(tmp_path) == (run, "s.yaml")


def test_clear_memos_empties_the_engine_identity_and_named_memos() -> None:
    class Mod:
        _ENGINE_IDENTITY = [{"sha": "x"}]
        _FOO_MEMO = {"k": 1}
        _OTHER = {"k": 1}

    bench.clear_memos(Mod)
    assert Mod._ENGINE_IDENTITY == [] and Mod._FOO_MEMO == {} and Mod._OTHER == {"k": 1}
