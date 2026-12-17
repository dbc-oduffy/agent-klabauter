"""The dirty-tree benchmark reports `gates.import_closure_gate` with numeric process_ms, integer spawns and the parsed path set."""

from __future__ import annotations

import pytest

from coordinator_core.benchmarks import commit_v2_dirty_tree_scaling as harness
from coordinator_core.benchmarks import fixture_settings_home

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PACKED_PY = 20
LANDED_PY = {"targets.py", "test_likeness_target_delivery.py", "new_module.py"}


@pytest.fixture(scope="module")
def profile(tmp_path_factory: pytest.TempPathFactory) -> dict:
    base = tmp_path_factory.mktemp("dts-gate")
    with fixture_settings_home(base):
        harness.measure(base, "warmup", 5, 5, 0, False, False, tracked=5)
        return harness.measure(base, "gate-share", 20, 20, PACKED_PY, True, False, tracked=20)


def test_the_landing_commits(profile: dict) -> None:
    assert profile["committed"] is True, profile["refusal"]


def test_import_closure_gate_row_has_the_reported_shape(profile: dict) -> None:
    row = profile["gates"]["import_closure_gate"]
    assert row["calls"] >= 1
    assert isinstance(row["process_ms"], float) and row["process_ms"] >= 0.0
    assert isinstance(row["spawns"], int) and not isinstance(row["spawns"], bool)
    assert isinstance(row["parsed_paths"], list)


def test_parsed_paths_are_the_removed_name_files_and_no_packed_importer(profile: dict) -> None:
    parsed = set(profile["gates"]["import_closure_gate"]["parsed_paths"])
    assert "targets.py" in parsed
    assert parsed <= LANDED_PY | {"helpers.py"}
    assert not any(p.startswith("lib/") for p in parsed)
    assert "<unknown>" not in parsed


def test_the_gate_parse_is_scoped_to_the_gate_call(profile: dict) -> None:
    row = profile["gates"]["import_closure_gate"]
    assert row["parse_calls"] >= len(row["parsed_paths"])
