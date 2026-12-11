"""A halt records a new file a concurrent live run wrote (seen only as measured dirt) in neither run's kept.json."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit, kept_work, stage_dirt_snapshot
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_halted_record_commit_peer_hunks_excluded import _scene, _write
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    LEDGER,
    PASSING,
    RUN,
    _call,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PEER_PLAN = "docs/plans/2026-12/peer-new-plan.md"


def _halt_with_peer_file(repo, monkeypatch, live: list) -> dict:
    _scene(repo, own_recorded=True, peer_recorded=False)
    _write(repo, PEER_PLAN, "peer plan\n")
    monkeypatch.setattr(stage_dirt_snapshot, "run_edits", lambda root, record, declared=(): [PEER_PLAN])
    monkeypatch.setattr(halted_record_commit, "_live_run_ids", lambda root: live)
    _call(repo, LEDGER, **PASSING)
    return kept_work.read(repo / RECORD_DIR_ROOT / RUN)[kept_work.POST_CHECKPOINT_KEY]


def test_a_concurrent_runs_new_file_is_not_captured_as_this_runs_hunk(repo, monkeypatch):
    post = _halt_with_peer_file(repo, monkeypatch, [RUN, "peer-run"])

    assert PEER_PLAN not in post
    assert (repo / PEER_PLAN).read_text(encoding="utf-8") == "peer plan\n"


def test_the_same_measured_file_is_captured_when_no_other_run_is_live(repo, monkeypatch):
    assert PEER_PLAN in _halt_with_peer_file(repo, monkeypatch, [RUN])
