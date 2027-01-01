"""A live peer has no ``kept.json``; its unrecorded hunk in a file this run also edited stays out of
this run's commit and stays in the worktree."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_landing_parity import (  # noqa: F401 -- fixtures
    RUN_A,
    RUN_DIR_ROOT,
    X,
    _fire_b,
    _git,
    shared_repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_a_live_peers_unrecorded_hunk_in_a_shared_file_stays_out_of_the_commit(shared_repo):
    (shared_repo / "state" / "warp" / RUN_A / "kept.json").unlink()

    out = _fire_b("new", shared_repo)

    assert out["committed"] is True, out
    assert "A-EDIT" not in _git(["show", f"HEAD:{X}"], shared_repo)
    assert "A-EDIT" in (shared_repo / X).read_bytes().decode("utf-8")
