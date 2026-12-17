"""`ceremony.commit_v2` does the same work for a 3-path landing on a small and a large dirty tree.

A 200-path and a 2000-path dirty tree (each with two foreign staged deletions and git hooks
installed) get the same non-dry 3-path landing; spawn counts and per-phase call counts must match
and the peer's staged entries must stay byte-identical.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.benchmarks import commit_v2_dirty_tree_scaling as harness
from coordinator_core.benchmarks import fixture_settings_home

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SMALL = (150, 50)
LARGE = (1500, 500)


def _calls(profile: dict) -> dict:
    return {row["phase"]: row["calls"] for row in profile["phases"]}


@pytest.fixture(scope="module")
def profiles(tmp_path_factory: pytest.TempPathFactory) -> dict:
    base = tmp_path_factory.mktemp("dts")
    with fixture_settings_home(base):
        harness.measure(base, "warmup", 5, 5, 0, False, False)
        small = harness.measure(base, "small", SMALL[0], SMALL[1], 0, False, False)
        large = harness.measure(base, "large", LARGE[0], LARGE[1], 0, False, False)
    return {"small": small, "large": large}


def test_both_trees_commit_the_three_paths(profiles: dict) -> None:
    for name in ("small", "large"):
        assert profiles[name]["committed"] is True, profiles[name]["refusal"]
        assert profiles[name]["sha"]


def test_dirty_tree_size_does_not_change_spawn_count(profiles: dict) -> None:
    assert profiles["large"]["total"]["spawns"] == profiles["small"]["total"]["spawns"]


def test_dirty_tree_size_does_not_change_per_phase_call_counts(profiles: dict) -> None:
    assert _calls(profiles["large"]) == _calls(profiles["small"])
    per_phase_spawns = {name: {r["phase"]: r["spawns"] for r in profiles[name]["phases"]} for name in profiles}
    assert per_phase_spawns["large"] == per_phase_spawns["small"]


def test_foreign_staged_entries_preserved_byte_for_byte(profiles: dict) -> None:
    for name in ("small", "large"):
        fi = profiles[name]["foreign_index"]
        assert len(fi["before"]["staged_deletions"]) == 2
        assert fi["entries_unchanged"] is True
        assert fi["staged_deletions_unchanged"] is True


def test_landing_is_flat_in_process_time(profiles: dict) -> None:
    large = profiles["large"]["total"]["process_ms"]
    small = profiles["small"]["total"]["process_ms"]
    assert large < harness.BAR_MS
    assert large <= small + 250.0, (small, large)
