"""The submit-path benchmark drives the default `evaluate` and reports process ms, spawns and phases."""

from __future__ import annotations

import types

import pytest

from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.benchmarks import submit_engine_ask_process_budget as B
from pathlib import Path


@pytest.fixture(scope="module", autouse=True)
def _unbounded_record_io():
    """The emit's 0.2s record-write bound trips on a loaded box; these tests measure the submit path, not that bound."""
    from coordinator_core.ops.dispatch_emit import op

    mp = pytest.MonkeyPatch()
    mp.setattr(op, "run_bounded", lambda key, fn, **kw: fn())
    yield
    mp.undo()


@pytest.fixture(scope="module")
def report(_unbounded_record_io) -> dict:
    return B.measure(runs=1)


def test_every_shape_reaches_the_emit_and_allows(report) -> None:
    assert set(report) == set(B.SHAPES)
    for shape, res in report.items():
        assert res["decision"] == "allow", (shape, res["reason"])
        assert res["reached_emit_or_launch"], shape


def test_report_carries_process_ms_spawns_and_phase_split(report) -> None:
    sizing = report["sizing"]
    for key in ("cold_process_ms", "warm_process_ms", "spawns", "phases_ms", "other_ms"):
        assert key in sizing
    assert "mint" in sizing["phases_ms"] and "emit" not in sizing["phases_ms"]
    assert sizing["warm_process_ms"] >= 0.0
    assert "premint" not in report["ask"]["phases_ms"] and "emit" in report["ask"]["phases_ms"]


def test_cold_call_splits_into_legs_and_names_the_largest(report) -> None:
    sizing = report["sizing"]
    for key in ("cold_phases_ms", "cold_imports_ms", "cold_largest_leg", "cold_spawns"):
        assert key in sizing
    assert {"compose", "contract_checks"} <= set(B.EXTRA_PHASES)
    assert sizing["cold_largest_leg"] not in B._UMBRELLA


def test_asks_flag_reports_process_ms_spawns_and_counted_durable_writes() -> None:
    res = B.measure(runs=1, asks=3)["asks:3"]
    assert res["decision"] == "allow", res["reason"]
    for key in ("process_ms", "spawns", "durable_writes", "writes_by_primitive"):
        assert key in res
    assert res["durable_writes"] == sum(res["writes_by_primitive"].values()) >= 1
    assert "asks:3" not in B.SHAPES


def test_raw_ask_emits_in_the_em_process_and_reports_the_synchronous_envelope(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    B.build_fixture(repo)
    with fixture_settings_home(tmp_path):
        res = B.measure_shape(repo, "ask", runs=1)
    assert res["decision"] == "allow", res["reason"]
    assert res["envelope"] == B.ENVELOPE_SYNCHRONOUS, res["reason"]
    assert "emit" in res["phases_ms"] and "premint" not in res["phases_ms"]


def test_named_resume_ask_shape_is_an_ask_form_submit_naming_the_seeded_halted_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    B.build_fixture(repo)
    B.SEEDS[B.NAMED_RESUME_SHAPE](repo)
    args = B.shape_payload(repo, B.NAMED_RESUME_SHAPE)["tool_input"]["args"]
    assert "sizing" not in args and args["resume_run_id"] == B.HALTED_RUN
    assert (repo / "state" / "warp" / B.HALTED_RUN / "halted.json").is_file()


def test_named_resume_ask_shape_is_measured_and_allowed(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    B.build_fixture(repo)
    with fixture_settings_home(tmp_path):
        res = B.measure_shape(repo, B.NAMED_RESUME_SHAPE, runs=1)
    assert res["decision"] == "allow", res["reason"]
    assert res["warm_process_ms"] >= 0.0 and res["spawns"] >= 0


def test_sizing_refire_scenario_measures_a_halted_refire_with_integer_spawns() -> None:
    res = B.measure(runs=1, scenario=B.SCENARIO_SIZING_REFIRE)[B.SCENARIO_SIZING_REFIRE]
    assert res["decision"] == "allow", res["reason"]
    assert isinstance(res["spawns"], int) and isinstance(res["spawn_argv"], list)
    assert len(res["spawn_argv"]) == res["spawns"]
    assert res["process_ms"] >= 0.0 and "resume_route" in res["phases_ms"]


def test_sizing_refire_payload_names_the_sizing_and_the_seeded_halted_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    B.build_fixture(repo)
    args = B.shape_payload(repo, B.SIZING_REFIRE_SHAPE)["tool_input"]["args"]
    assert args == {"sizing": B.SIZING_REL, "resume_run_id": B.HALTED_RUN}
    assert B.SIZING_REFIRE_SHAPE not in B.SHAPES


def test_runner_less_scenario_reports_keys_and_names_the_minted_run_in_the_reply() -> None:
    res = B.measure(runs=1, scenario=B.SCENARIO_SIZING_REFIRE_RUNNER_LESS, tokens=5)[B.SCENARIO_SIZING_REFIRE_RUNNER_LESS]
    for key in ("process_ms", "spawns", "legs", "refused", "reply_run_ids", "warmth"):
        assert key in res
    assert [r["warmth"] for r in res["rounds"]] == ["cold", "warm"]
    assert all(r["decision"] == "allow" for r in res["rounds"]), [r["reason"] for r in res["rounds"]]
    assert res["refused"] is False and B.RUNNER_LESS_RUN in res["reply_run_ids"]
    assert "runner_less" in res["legs"] and res["tokens"] == 5


def test_runner_less_seed_leaves_the_run_unproven_among_n_other_tokens(tmp_path: Path) -> None:
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    repo = tmp_path / "repo"
    repo.mkdir()
    B.build_fixture(repo)
    with fixture_settings_home(tmp_path):
        ids = B.seed_runner_less(repo, tokens=3)
        assert len(ids) == 4
        assert len(list(run_token.live_records(repo))) == 4
        assert warp_live.runner_unproven(repo, B.RUNNER_LESS_RUN)


def test_enforce_bar_exits_2_when_over_and_0_when_under(capsys) -> None:
    base = {"tokens": 1, "rounds": [], "warmth": "cold", "spawns": 0, "legs": {}, "reply_run_ids": [], "spawn_argv": []}
    assert B._print_sizing_refire_runner_less({**base, "process_ms": B.BAR_MS, "refused": False}, True) == 2
    assert B._print_sizing_refire_runner_less({**base, "process_ms": 1.0, "refused": True}, True) == 2
    assert B._print_sizing_refire_runner_less({**base, "process_ms": 1.0, "refused": False}, True) == 0
    assert B._print_sizing_refire_runner_less({**base, "process_ms": B.BAR_MS, "refused": True}, False) == 0


def test_a_phase_function_the_hook_lacks_is_skipped_not_fatal() -> None:
    hook = types.SimpleNamespace(**{B.PHASES["emit"]: lambda: "emitted"})
    totals: dict = {}
    mp = pytest.MonkeyPatch()
    try:
        with B._timed_phases(mp, hook, totals):
            assert hook._default_emit() == "emitted"
    finally:
        mp.undo()
    assert set(totals) == {"emit"}
