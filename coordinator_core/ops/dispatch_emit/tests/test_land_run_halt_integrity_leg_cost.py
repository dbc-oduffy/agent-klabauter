"""The halted landing's integrity leg is bounded by the run's own footprint, not by the dirty tree.

Drives `dispatch.land_run`'s halt path through the integrity-leg profile and reads the production leg meter
(`land_deadline.leg_costs()`). Pinned: the leg is under the 500ms bar at 110 foreign dirty paths; its spawns
and bytes_read at 110 foreign paths outside the run's touch record equal those at 10; and the own-delta
derivation over the run's touched paths reads the run's base, journal and HEAD once per leg, not once per path.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.benchmarks import land_integrity_leg_profile as prof
from coordinator_core.ops.dispatch_emit import own_delta_live

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SMALL, LARGE = 10, 110


def test_foreign_dirt_outside_the_footprint_does_not_grow_the_leg(tmp_path: Path) -> None:
    small = prof.profile_dirty_paths(SMALL, tmp_path, attribute=False, touched_share=0.0)
    large = prof.profile_dirty_paths(LARGE, tmp_path, attribute=False, touched_share=0.0)

    assert small.outcome == large.outcome == "committed"
    assert large.integrity_ms < prof.BAR_MS
    assert large.spawns == small.spawns
    assert large.bytes_read == small.bytes_read


def test_touched_dirt_stays_under_the_bar_with_equal_spawns(tmp_path: Path) -> None:
    small = prof.profile_dirty_paths(SMALL, tmp_path, attribute=False, touched_share=1.0)
    large = prof.profile_dirty_paths(LARGE, tmp_path, attribute=False, touched_share=1.0)

    assert large.outcome == "committed" and large.touched_paths == LARGE
    assert large.integrity_ms < prof.BAR_MS
    assert large.spawns == small.spawns


def test_own_delta_run_state_is_read_once_per_leg_not_per_touched_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    builds: list = []
    real = own_delta_live._Run.__init__

    def counting(self, root, run_id, paths, *args, **kwargs) -> None:
        builds.append(len(paths))
        real(self, root, run_id, paths, *args, **kwargs)

    monkeypatch.setattr(own_delta_live._Run, "__init__", counting)

    row = prof.profile_dirty_paths(LARGE, tmp_path, attribute=False, touched_share=1.0)

    assert row.outcome == "committed"
    # The profile warms the engine on a 2-path fixture first; per-path derivation would add >= 110 builds.
    max_builds = 4  # warm-up fixture plus the measured land, each a bounded few builds
    assert len(builds) <= max_builds, builds
    assert max(builds) >= LARGE, "the measured leg derives every touched path in one batch"
