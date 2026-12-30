"""
coordinator_core.testing.test_collect — scoped tests for the collect.py engine.

Purpose: hermetic (no DoE dependency) proof that `discover()` classifies all four
families and excludes bundled-venv `test_*.py` decoys (DEC-2); plus a guarded
DoE-present integration smoke that asserts classification integrity (non-empty
discovery, valid family, correct runner_kind) against the real sibling tree —
not that tree's content mix, which this repo does not own.

Port source: none — net-new (DR-059 harness authoring).
Spec backlink: pln-agent-klabauter-python-full-test-runner-f8ca5a § C1 (AC1, AC9-partial)

Negative-spec: the committed `test_*.py` modules under `coordinator_core/testing/`
are the allow-listed set in `_REAL_TEST_MODULES` below (this module plus the runner
tests, `test_golden.py` — the parity-goldens helper's unit test — and
`test_suite_mutex.py`, the machine-wide test-suite mutex's own unit test, and
`test_tier_t_slots.py`, the Tier-T slot semaphore's, `test_orphan_reaper.py`, `test_state_write_audit.py`, `test_fs_containment.py`, `test_content_root_fixture.py` and `test_git_write.py`) — every
fixture repo tree this module exercises is built via the shared `fixture_tree`
factory (conftest.py) under pytest's `tmp_path`, never committed to disk (Finding 9).
"""

from __future__ import annotations

import glob
from pathlib import Path

import pytest

from coordinator_core.testing.collect import (
    ALL_FAMILIES,
    FAMILY_RUNNER_KIND,
    discover,
)
from coordinator_core.testing.content_root import content_root_and_present

pytestmark = pytest.mark.complete

_TESTING_PKG_DIR = Path(__file__).resolve().parent
_REAL_TEST_MODULES = {
    "test_collect.py",
    "test_fs_containment.py",
    "test_run.py",
    "test_tier_t_slots.py",
    "test_full_runner.py",
    "test_home_sandbox.py",
    "test_golden.py",
    "test_suite_mutex.py",
    "test_symlink_capability.py",
    "test_orphan_reaper.py",
    "test_state_write_audit.py",
    "test_content_root_fixture.py",
    "test_baseline_export.py",
    "test_baseline_export_contract.py",
    "test_suite_run_record.py",
    "test_suite_run_reuse.py",
    "test_git_write.py",  # real unit test of testing/git_write.py
    "test_baseline_cache.py",  # real unit test of testing/baseline_cache.py
    "test_nested_session_guard.py",  # real unit test of the nested pytest-session guard
    "test_owner_watchdog.py",  # real unit test of the owner-death watchdog plugin
    "test_peak_rss.py",  # real unit test of the per-file peak-memory measurer
    "test_scoped_file_peak_rss_bound.py",  # peak-memory bound guard over the scoped test files
    "test_pytest_child_private_commit.py",  # real unit test of the pytest child's private commit
    "test_pytest_depth_sentinel_entry_points.py",  # real unit test of the pytest depth sentinel's entry points
    "test_pytest_spawners_capped.py",  # real unit test of the capped pytest spawners
    "test_scoped_pytest.py",  # real unit test of the scoped pytest runner
    "test_spawn_depth.py",  # real unit test of the spawn-depth guard
    "test_watch_parent.py",  # real unit test of the parent watcher
    "test_baseline_export_inherit_rebind.py",
    "test_early_exit_guard.py",
    "test_fast_tier_profile.py",
    "test_fast_tier_profile_spawns.py",
    "test_fs_containment_spawns.py",
    "test_git_setup.py",
    "test_green_run_exit_status.py",
    "test_leg_batch.py",
    "test_leg_credit.py",
    "test_nested_session_guard_spawns.py",
    "test_node_host.py",
    "test_node_starts.py",
    "test_owner_watchdog_spawns.py",
    "test_process_starts.py",
    "test_registry_sandbox_real_registry_guard.py",
    "test_restricted_ancestor.py",
    "test_scan_report.py",
    "test_scoped_pytest_spawns.py",
    "test_settings_home_guard.py",
    "test_script_host.py",
    "test_ssh_keygen.py",
    "test_suite_admission.py",
    "test_suite_admission_custody.py",
    "test_tier_collect_skip.py",
    "test_tier_t_slots_spawns.py",
    "test_tmp_git_repo.py",
    "test_validation_blob_export.py",
}


def test_all_four_families_discovered_and_classified(fixture_tree) -> None:
    tree = fixture_tree()
    suites = discover(tree.repo_root)

    found_families = {s.family for s in suites}
    assert found_families == ALL_FAMILIES

    by_family = {s.family: s for s in suites}
    for family, expected_path in tree.family_files.items():
        suite = by_family[family]
        assert suite.path == expected_path
        assert suite.runner_kind == FAMILY_RUNNER_KIND[family]


def test_decoy_venv_test_file_is_excluded(fixture_tree) -> None:
    tree = fixture_tree(venv_dirname=".venv")
    suites = discover(tree.repo_root)

    discovered_paths = {s.path for s in suites}
    assert tree.decoy_venv_test not in discovered_paths
    assert tree.family_files["py-native"] in discovered_paths


def test_decoy_site_packages_and_coordinator_venv_excluded(fixture_tree) -> None:
    for venv_dirname in ("site-packages", ".coordinator-venv"):
        tree = fixture_tree(root=None, venv_dirname=venv_dirname)
        suites = discover(tree.repo_root)
        discovered_paths = {s.path for s in suites}
        assert tree.decoy_venv_test not in discovered_paths


def test_no_stray_test_py_files_committed_under_testing_package() -> None:
    stray = []
    for path_str in glob.glob(str(_TESTING_PKG_DIR / "**" / "test_*.py"), recursive=True):
        path = Path(path_str)
        if path.name not in _REAL_TEST_MODULES:
            stray.append(path)
    assert stray == [], f"stray test_*.py fixture(s) committed under {_TESTING_PKG_DIR}: {stray}"


_CONTENT_ROOT, _CONTENT_PRESENT = content_root_and_present()


@pytest.mark.skipif(not _CONTENT_PRESENT, reason="content repo root not resolvable on this machine")
def test_doe_integration_discovers_and_classifies_real_tree() -> None:
    suites = discover(_CONTENT_ROOT)

    assert suites, f"discover() found no suites at all under {_CONTENT_ROOT}"
    for suite in suites:
        assert suite.family in ALL_FAMILIES
        assert suite.runner_kind == FAMILY_RUNNER_KIND[suite.family]
