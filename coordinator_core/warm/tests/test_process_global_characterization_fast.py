"""Fast-tier companion to `test_process_global_characterization.py`.

Purpose: C30 of `docs/plans/2026-08-20-a-refusal-cannot-exit-zero.md` (W21) --
the cadence-only module guards all nine process-global sites the 2026-08-15
warm-engine plan's C-chunks catalogued, but `pytestmark = pytest.mark.cadence`
on that module means a regression in any of the nine is NOT caught per-commit.

This module re-collects the SAME nine test functions (imported by reference,
not copied) under a module that carries no `cadence` marker, so they run on
the fast tier too. Pytest marker application is a collection-time property of
the module a test is COLLECTED from, not where its body is defined --
re-binding the function objects here is sufficient to make them fast-tier
tests without duplicating a single assertion or drifting out of sync with the
slow module's HISTORY/FIXED-BEHAVIOUR docstrings, which stay authoritative on
the original module.

Each site's own docstring already documents its actual wall-clock shape: the
`threading`-driven sites (3, 5, 6, 7) synchronize via `threading.Event`s with
a 5s timeout CEILING, not a 5s sleep -- in the passing case every one resolves
in well under a second, which is why duplicating them onto the fast tier is
safe under the machine load norm rather than reintroducing cadence-only
weight through the back door.

Spec backlink: docs/plans/2026-08-20-a-refusal-cannot-exit-zero.md § C30 (W21)
"""

from __future__ import annotations

import pytest

from coordinator_core.warm.tests import test_process_global_characterization as _slow


@pytest.fixture(autouse=True)
def _engine_root_env_unset(monkeypatch):
    """The repo-root `conftest.py` exports `COORDINATOR_ENGINE_ROOT` process-wide at
    import. `coordinator_engine_root_with_class` answers from that rung before it ever
    loads the gate shim, so Site 9's memo test (which clears only the retired
    `AGENT_KLABAUTER_ROOT`) sees zero gate walks whenever a run's collection loaded that conftest.
    The slow module's bodies are shared by reference, so the env is cleared here."""
    monkeypatch.delenv("COORDINATOR_ENGINE_ROOT", raising=False)

test_blanket_disarm_cache_does_not_fail_open_past_expiry = (
    _slow.test_blanket_disarm_cache_does_not_fail_open_past_expiry
)

test_load_deliverable_ledger_serves_each_roots_own_ledger = (
    _slow.test_load_deliverable_ledger_serves_each_roots_own_ledger
)
test_ledger_artifact_readable_serves_each_roots_own_verdict = (
    _slow.test_ledger_artifact_readable_serves_each_roots_own_verdict
)
test_ledger_validated_flag_still_validates_a_second_roots_ledger = (
    _slow.test_ledger_validated_flag_still_validates_a_second_roots_ledger
)

test_session_identity_does_not_cross_contaminate_under_interleave = (
    _slow.test_session_identity_does_not_cross_contaminate_under_interleave
)
test_mirror_session_env_for_subprocess_scoped_to_one_call = (
    _slow.test_mirror_session_env_for_subprocess_scoped_to_one_call
)

test_registry_snapshot_cache_serves_within_ttl_not_for_process_lifetime = (
    _slow.test_registry_snapshot_cache_serves_within_ttl_not_for_process_lifetime
)
test_registry_snapshot_cache_re_fetches_after_ttl_expiry = (
    _slow.test_registry_snapshot_cache_re_fetches_after_ttl_expiry
)

test_reentrancy_guard_isolates_unrelated_concurrent_dispatches = (
    _slow.test_reentrancy_guard_isolates_unrelated_concurrent_dispatches
)
test_reentrancy_guard_still_detects_genuine_same_context_nesting = (
    _slow.test_reentrancy_guard_still_detects_genuine_same_context_nesting
)

test_git_probe_deadline_not_shared_across_interleaved_dispatches = (
    _slow.test_git_probe_deadline_not_shared_across_interleaved_dispatches
)

test_capture_session_does_not_cross_contaminate_under_interleave = (
    _slow.test_capture_session_does_not_cross_contaminate_under_interleave
)

test_file_lock_eviction_is_held_aware = _slow.test_file_lock_eviction_is_held_aware

test_engine_root_gate_memo_is_session_independent = (
    _slow.test_engine_root_gate_memo_is_session_independent
)
