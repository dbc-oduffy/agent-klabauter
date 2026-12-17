"""The integrity-leg profile reports a per-N row from the production leg meter and exits red on growth.

Pinned: the row shape, that the fixture's halt lands through the registered op and the span covers the
integrity leg, that the touched set (not the untouched dirt) is what the leg's reads scale with, and both
sides of the verdict (a bar breach or spawn/byte growth fails; a flat, under-bar set passes).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.benchmarks import land_integrity_leg_profile as prof

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ROW_KEYS = {
    "axis", "dirty_paths", "integrity_ms", "spawns", "spawn_argv_top", "attribution", "bytes_read",
    "child_cpu_ms", "outcome", "committed", "py_paths", "touched_paths", "legs",
}


def _row(n: int, ms: float = 10.0, spawns: int = 0, nbytes: int = 0) -> prof.IntegrityRow:
    return prof.IntegrityRow(prof.AXIS, n, integrity_ms=ms, spawns=spawns, bytes_read=nbytes)


@pytest.fixture()
def scratch(tmp_path: Path) -> Path:
    return tmp_path


def test_row_shape_and_the_span_starts_at_the_integrity_leg(scratch) -> None:
    row = prof.profile_dirty_paths(4, scratch, attribute=False)

    assert set(prof.asdict(row)) == ROW_KEYS
    assert row.axis == prof.AXIS and row.dirty_paths == 4
    assert row.outcome == "committed" and row.committed is True
    assert row.legs and row.legs[0]["leg"] == prof.INTEGRITY_LEG
    assert all(leg["leg"] != prof.COMMIT_LEG for leg in row.legs)
    assert row.integrity_ms == round(sum(leg["process_time_ms"] for leg in row.legs), 1)


def test_attribute_names_a_coordinator_core_callee(scratch) -> None:
    row = prof.profile_dirty_paths(4, scratch, attribute=True)

    top = row.attribution["top_functions"]
    assert top and all(set(t) == {"cum_ms", "fn", "calls", "self_ms"} for t in top)


def test_leg_reads_scale_with_the_touched_set_and_not_with_untouched_dirt(scratch) -> None:
    untouched_small = prof.profile_dirty_paths(3, scratch, attribute=False, touched_share=0.0)
    untouched_large = prof.profile_dirty_paths(12, scratch, attribute=False, touched_share=0.0)
    touched_small = prof.profile_dirty_paths(3, scratch, attribute=False, touched_share=1.0)
    touched_large = prof.profile_dirty_paths(12, scratch, attribute=False, touched_share=1.0)

    assert untouched_large.bytes_read == untouched_small.bytes_read
    assert touched_large.bytes_read > touched_small.bytes_read
    assert touched_large.touched_paths == 12 and untouched_large.touched_paths == 0


def test_mirror_shape_counts_tracked_dirty_paths(scratch) -> None:
    root, _run_id, _params = _built(scratch, 5)

    count, share = prof.mirror_shape(root)

    assert count == 5 + 2 and 0.0 < share < 1.0  # the own test file is untracked, so `--untracked-files=no` omits it


def _built(workdir: Path, n: int) -> tuple:
    from coordinator_core.benchmarks import fixture_settings_home

    with fixture_settings_home(workdir):
        return prof.build_fixture(workdir, n)


def test_verdict_passes_a_flat_under_bar_set() -> None:
    assert prof.verdict([_row(10, 4.0, 2, 100), _row(110, 9.0, 2, 100)]) is None


@pytest.mark.parametrize(
    "rows,named",
    [
        ([_row(10), _row(110, ms=prof.BAR_MS)], "integrity_ms"),
        ([_row(10, spawns=1), _row(110, spawns=2)], "spawns grew"),
        ([_row(10, nbytes=5), _row(110, nbytes=6)], "bytes_read grew"),
    ],
    ids=["at-the-bar", "spawn-growth", "byte-growth"],
)
def test_verdict_refuses_each_breach(rows, named) -> None:
    out = prof.verdict(rows)

    assert out is not None and out.startswith("KILL-GATE") and named in out


def test_verdict_just_under_the_bar_passes() -> None:
    assert prof.verdict([_row(10), _row(110, ms=prof.BAR_MS - 0.1)]) is None
