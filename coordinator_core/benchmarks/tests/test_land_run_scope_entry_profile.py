"""The scope_entry profiler ends a land_deadline scope at its first boundary and reports the span."""

from __future__ import annotations

import subprocess
import sys

import pytest

from coordinator_core.win_portability import no_console_creationflags

from coordinator_core.benchmarks import land_run_scope_entry_profile as prof

pytestmark = [pytest.mark.complete]


def test_stop_is_not_an_exception_subclass() -> None:
    assert issubclass(prof.StopAtFirstCheck, BaseException)
    assert not issubclass(prof.StopAtFirstCheck, Exception)


def test_argv_head_takes_three_words_from_a_list_or_a_string() -> None:
    assert prof.argv_head(["git", "-C", "x", "status"]) == ["git", "-C", "x"]
    assert prof.argv_head("git status --porcelain -z") == ["git", "status", "--porcelain"]


def test_merged_wall_counts_overlap_once() -> None:
    assert prof.merged_wall_ms([(0.0, 1.0), (0.5, 1.5), (3.0, 3.25)]) == pytest.approx(1750.0)
    assert prof.merged_wall_ms([]) == 0.0


def test_off_cpu_split_caps_spawn_wait_at_the_remainder() -> None:
    split = prof.split_off_cpu(1000.0, 400.0, [(0.0, 0.2)])
    assert split == {"off_cpu_ms": 600.0, "spawn_wait_ms": 200.0, "other_wait_ms": 400.0}
    over = prof.split_off_cpu(1000.0, 900.0, [(0.0, 5.0)])
    assert over["spawn_wait_ms"] == 100.0 and over["other_wait_ms"] == 0.0
    assert prof.split_off_cpu(100.0, 300.0, [])["off_cpu_ms"] == 0.0


def _span(first_leg: str = "leg.one") -> dict:
    from coordinator_core.ops.dispatch_emit import land_deadline

    def call(_root: object, _base: str) -> None:
        with land_deadline.scope(budget_secs=60.0):
            subprocess.run([sys.executable, "-c", "pass"], check=True, **no_console_creationflags())
            land_deadline.check(first_leg)
            raise AssertionError("the op ran past the first check")

    return prof.profile_scope_entry(call, None, "")  # type: ignore[arg-type]


def test_the_span_ends_at_the_first_check_and_names_its_spawn() -> None:
    row = _span()
    assert row["outcome"] == "stopped_at_first_check"
    assert row["axis"] == prof.SCOPE_ENTRY_AXIS
    assert row["first_check"] == "leg.one"
    assert row["spawns"] == 1
    (site,) = row["spawn_sites"]
    assert site["argv_head"][0] == sys.executable and site["argv_head"][1:] == ["-c", "pass"]
    assert "test_land_run_scope_entry_profile.py:call" in site["site"]
    assert site["wall_ms"] > 0.0
    assert row["spawn_wait_ms"] > 0.0
    assert row["elapsed_ms"] >= row["spawn_wait_ms"]
    assert len(row["top_functions"]) <= prof.TOP_N and row["top_functions"]


def test_a_mark_ends_the_span_too_and_a_spawn_after_it_is_not_counted() -> None:
    from coordinator_core.ops.dispatch_emit import land_deadline

    def call(_root: object, _base: str) -> None:
        with land_deadline.scope(budget_secs=60.0):
            land_deadline.mark("leg.marked")

    row = prof.profile_scope_entry(call, None, "")  # type: ignore[arg-type]
    assert row["first_check"] == "leg.marked"
    assert row["spawns"] == 0 and row["spawn_sites"] == []


def test_through_records_each_prefix_leg_and_attributes_spawns_to_the_running_leg() -> None:
    from coordinator_core.ops.dispatch_emit import land_deadline

    def call(_root: object, _base: str) -> None:
        with land_deadline.scope(budget_secs=60.0):
            land_deadline.mark("leg.a")
            subprocess.run([sys.executable, "-c", "pass"], check=True, **no_console_creationflags())
            land_deadline.mark("leg.b")
            land_deadline.check("leg.end")
            raise AssertionError("the op ran past the through leg")

    row = prof.profile_scope_entry(call, None, "", through="leg.end")  # type: ignore[arg-type]
    assert row["outcome"] == "stopped_at_first_check" and row["through_reached"] is True
    assert row["first_check"] == "leg.a"
    assert [leg["leg"] for leg in row["prefix_legs"]] == [prof.SCOPE_ENTRY_AXIS, "leg.a", "leg.b"]
    assert [leg["spawns"] for leg in row["prefix_legs"]] == [0, 1, 0]
    assert row["prefix_total"]["spawns"] == 1
    assert [s["leg"] for s in row["spawn_sites"]] == ["leg.a"]


def test_without_through_the_prefix_is_the_scope_entry_leg_alone() -> None:
    row = _span()
    assert row["through_reached"] is False
    assert [leg["leg"] for leg in row["prefix_legs"]] == [prof.SCOPE_ENTRY_AXIS]
    assert row["prefix_total"]["spawns"] == row["spawns"] == 1


def test_a_run_that_never_reaches_through_reports_the_legs_it_closed() -> None:
    from coordinator_core.ops.dispatch_emit import land_deadline

    def call(_root: object, _base: str) -> None:
        with land_deadline.scope(budget_secs=60.0):
            land_deadline.mark("leg.a")

    row = prof.profile_scope_entry(call, None, "", through="leg.never")  # type: ignore[arg-type]
    assert row["outcome"] == "completed" and row["through_reached"] is False
    assert [leg["leg"] for leg in row["prefix_legs"]] == [prof.SCOPE_ENTRY_AXIS]


def test_the_patches_are_undone_after_a_run() -> None:
    from coordinator_core.ops.dispatch_emit import land_deadline

    before = (land_deadline.scope, land_deadline.check, land_deadline.mark, subprocess.Popen.__init__)
    _span()
    assert (land_deadline.scope, land_deadline.check, land_deadline.mark, subprocess.Popen.__init__) == before


def test_a_raised_op_is_a_row_not_a_crash() -> None:
    def call(_root: object, _base: str) -> None:
        raise ValueError("boom")

    row = prof.profile_scope_entry(call, None, "")  # type: ignore[arg-type]
    assert row["outcome"] == "raised:ValueError"
    assert row["first_check"] is None and row["spawns"] == 0
