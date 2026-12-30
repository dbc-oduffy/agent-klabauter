"""A records-only halt commit is reported under ``halt_commit``, never as the landing, even when a left-out
declared write still exists in the tree with older content. Driven through the ``dispatch.land_run`` handler."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM
from coordinator_core.ops.dispatch_emit.tests import test_land_run_halt_record as halt
from coordinator_core.ops.dispatch_emit.tests.test_halt_commit_states_contents import (  # noqa: F401
    A1,
    BLOCKED,
    _declare,
    _head_text,
    _peer_holds,
    _seed,
    halt_repo,
    HEAD_TEXT,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _land(root) -> dict:
    return land_run._handler(
        {"script_path": "run.mjs", "run_id": halt.RUN, HALTED_RECORD_PARAM: BLOCKED}, root
    )


def test_a_stale_left_out_write_makes_the_records_commit_not_a_landing(halt_repo, monkeypatch):
    _seed(halt_repo, A1)
    _declare(halt_repo, {"C1": [A1]})
    _peer_holds(monkeypatch, A1)

    out = _land(halt_repo)

    assert out["committed"] is False and out["sha"] is None, out
    assert out["ok"] is False and out["landed"] is False, out
    assert out["missing_code_writes"] == [A1], out
    assert out["halt_commit"]["committed"] is True and out["halt_commit"]["sha"], out
    assert _head_text(halt_repo, A1) == HEAD_TEXT


def test_a_run_whose_declared_code_is_all_at_head_stays_committed(halt_repo):
    _seed(halt_repo, A1)
    _declare(halt_repo, {"C1": [A1]})
    halt._git(halt_repo, "add", A1)
    halt._git(halt_repo, "commit", "-q", "-m", "already landed")

    out = _land(halt_repo)

    assert out["committed"] is True and out["sha"], out
    assert "missing_code_writes" not in out and "halt_commit" not in out, out
