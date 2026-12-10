"""A mirror red with no failure message is a leg-infrastructure fault, never a failing test; a red with a message stays one."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.tests.test_test_leg_run_consistent_owned_set import (  # noqa: F401 -- fixture
    OWNED, _declare, _leg, _put, run_repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

BLANK = f"{OWNED}::test_blank"
LOUD = f"{OWNED}::test_loud"


def _receipt(run_repo, tmp_path, monkeypatch, reds):
    """The first (mirror) phase reds `reds`; any later phase passes."""
    calls: list[str] = []

    def phase(first, run_cwd, left, all_reds, shown, red_non, batch):
        calls.append(run_cwd)
        if len(calls) > 1:
            return 0, ["1 passed in 0.01s"], [], "", ""
        all_reds.update(reds)
        return 1, ["1 failed in 0.01s"], list(reds), "", ""

    _put(run_repo, OWNED, "def test_blank():\n    pass\n")
    _declare(run_repo, OWNED)
    monkeypatch.setattr(tlr, "_cwd_phase", phase)
    monkeypatch.setattr(tlr, "_recheck_in_place", lambda *a, **k: None)
    return _leg(run_repo, tmp_path / "o.json"), calls


def test_blank_message_only_reds_are_a_leg_infra_fault_never_a_failing_test(run_repo, tmp_path, monkeypatch):
    receipt, _calls = _receipt(run_repo, tmp_path, monkeypatch, {BLANK: ""})

    assert receipt["leg_infra_fault"] == [BLANK], receipt
    assert receipt["failing"] == [] and receipt["failing_detail"] == [], receipt
    assert receipt["leg_type"] == "test_infra" and receipt["status_after"] == "fail", receipt
    assert receipt["status"] == "error", receipt


def test_a_blank_red_beside_a_real_one_is_a_leg_infra_fault_and_the_real_one_stays_failing(
        run_repo, tmp_path, monkeypatch):
    receipt, _calls = _receipt(run_repo, tmp_path, monkeypatch, {BLANK: "", LOUD: "assert 1 == 2"})

    assert receipt["failing"] == [LOUD], receipt
    assert receipt["leg_infra_fault"] == [BLANK], receipt
    assert BLANK not in json.dumps(receipt["failing_detail"]), receipt
    assert receipt["leg_type"] == "test_infra", receipt
