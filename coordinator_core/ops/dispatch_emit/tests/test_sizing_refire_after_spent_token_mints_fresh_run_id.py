"""A sizing refire after a spent-token refusal never resumes a spent run id; an unspent halted run keeps its id."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit.halted_run import halted_ask_run_for, halted_run_for, write_halt_marker
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_refire_ledger_halted_sizing_resumes import _git

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

OLD_ASK = "ask-20261201T100000-aaaaaa"
NEW_ASK = "ask-20261201T105819-65197a"
UNSPENT_ASK = "ask-20261201T110000-bbbbbb"
WARP = "warp-2026-10-01-gate-20261027T142436-989a2d"


@pytest.fixture(autouse=True)
def _git_repo(repo):  # noqa: F811
    _git(repo, "init", "-q")


def _halt(repo, run):  # noqa: F811
    rd = repo / "state" / "warp" / run
    write_halt_marker(rd, halted="refusal", sizing_rel=REL)
    return rd


def _spend(repo, run):  # noqa: F811
    ask_gate._mark_token_spent(repo, run)


def test_every_spent_halted_ask_is_retired_not_just_the_newest(repo):  # noqa: F811
    _halt(repo, OLD_ASK)
    _halt(repo, NEW_ASK)
    _spend(repo, OLD_ASK)
    _spend(repo, NEW_ASK)
    assert ask_gate.retire_token_spent_halt(repo, REL) == NEW_ASK
    assert halted_ask_run_for(repo, REL) is None


def test_spent_warp_and_spent_ask_both_retired(repo):  # noqa: F811
    _halt(repo, WARP)
    _halt(repo, NEW_ASK)
    _spend(repo, WARP)
    _spend(repo, NEW_ASK)
    assert ask_gate.retire_token_spent_halt(repo, REL) is not None
    assert halted_run_for(repo, REL) is None
    assert halted_ask_run_for(repo, REL) is None


def test_unspent_halted_run_keeps_its_id(repo):  # noqa: F811
    _halt(repo, NEW_ASK)
    _halt(repo, UNSPENT_ASK)
    _spend(repo, NEW_ASK)
    assert ask_gate.retire_token_spent_halt(repo, REL) == NEW_ASK
    assert halted_ask_run_for(repo, REL) == UNSPENT_ASK


def test_halted_run_with_no_spent_token_is_untouched(repo):  # noqa: F811
    _halt(repo, NEW_ASK)
    assert ask_gate.retire_token_spent_halt(repo, REL) is None
    assert halted_ask_run_for(repo, REL) == NEW_ASK
