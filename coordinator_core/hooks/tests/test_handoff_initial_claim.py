"""Initial starts and repeat submissions use the same owner and recovery lock."""
from __future__ import annotations

import time

import pytest

from coordinator_core.ask_spool import drain, handoff_watch, notice
from coordinator_core.hooks.tests import test_submit_engine_ask_lost_rewrite as repeat
from coordinator_core.hooks.tests.test_submit_engine_ask_lost_rewrite import submission  # noqa: F401
from coordinator_core.ops.dispatch_emit import ask_contract, auto_resume_gate, handoff_start, minted_run, run_token
from coordinator_core.ops.dispatch_emit.tests.test_minted_run_initial_start import (
    RUN, OWNER, _owned_initial, _start, repo,  # noqa: F401
)


@pytest.mark.parametrize("escrowed", [False, True])
def test_initial_start_without_a_roster_has_a_reminder_but_no_second_start(repo, monkeypatch, escrowed):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo.parent / "private"))
    monkeypatch.setattr(auto_resume_gate, "since", lambda: 0.0)
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    heard = []
    monkeypatch.setattr(notice, "append_unstarted_notice", lambda *a: heard.append(a) or True)
    rd, _ = _owned_initial(repo, escrowed=escrowed)
    assert _start(repo)["ok"]
    claim = handoff_start.recovery(rd)
    assert claim["owner"] == OWNER and claim["starting"] == "owner"
    assert not _start(repo, initial_only=False)["ok"]
    ticket = handoff_watch.ticket(repo, RUN)
    assert ticket.exists()
    for after in (899, 901, 1801):
        if ticket.exists():
            handoff_watch._visit(ticket, claim["claimed_at"] + after)
        assert len(heard) == int(after >= 900)
    assert not ticket.exists()
    assert handoff_start.recovery(rd)["notified_at"]


def test_failed_initial_token_bind_leaves_no_grant_or_ticket(repo, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo.parent / "private"))
    rd, _ = _owned_initial(repo, escrowed=False)
    monkeypatch.setattr(run_token, "bind_resume_token", lambda *a: None)
    assert not _start(repo)["ok"]
    assert not handoff_start.recovery(rd)
    assert not handoff_watch.ticket(repo, RUN).exists()
    assert not ask_contract.read_run_stage(repo, RUN).get("driver_session_ids")


def test_retry_of_a_lost_hook_answer_is_an_owner_start(submission):
    root, first = submission
    repeat._refused(root)
    repeat._same_input(first, repeat._repeat(root))
    state = handoff_start.recovery(ask_contract.record_dir(root, repeat.RUN))
    assert state["owner"] == repeat.SID and state["starting"] == "owner"
    assert handoff_watch.ticket(root, repeat.RUN).is_file()


@pytest.mark.parametrize("bound", [False, True])
def test_repeat_of_the_same_ask_during_recovery_gets_no_launch_input(submission, monkeypatch, bound):
    root, _ = submission
    monkeypatch.setattr(auto_resume_gate, "since", lambda: 0.0)
    monkeypatch.setattr(auto_resume_gate, "admit", lambda _: None)
    rd = ask_contract.record_dir(root, repeat.RUN)
    calls = []
    now = time.time()
    handoff_watch.remember(root, repeat.RUN, repeat.SID, now, repeat.SCRIPT)

    def recovering(repo, run_id):
        assert handoff_start.recovery(rd)["starting"] == "recovery"
        if bound:
            assert minted_run.start_args(repo, run_id, wait=False, mint=True)["ok"]
        calls.append(_checked_repeat(repo))
        return {"state": "running", "fire_id": "first"}

    def _checked_repeat(repo):
        result = repeat._repeat(repo, call="toolu_first")
        assert result["permissionDecision"] == "deny" and "updatedInput" not in result
        return run_token._read_rec(repo, repeat.RUN)["run_id"]

    result = drain._sweep_minted_never_launched(str(root), now + 910, fire=recovering)
    assert result["refired"] == 1 and calls == [repeat.RUN], handoff_start.recovery(rd)
    assert handoff_start.recovery(rd)["fired"] == "first"


def test_failed_mint_does_not_withdraw_another_claim(repo, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo.parent / "private"))
    rd, _ = _owned_initial(repo, escrowed=False)

    def replace_claim(*args):
        with ask_contract.run_stage_section(rd):
            handoff_start.record_owner(repo, RUN, "replacement")
        return None

    monkeypatch.setattr(run_token, "bind_resume_token", replace_claim)
    assert not _start(repo)["ok"]
    assert handoff_start.recovery(rd)["owner"] == "replacement"
    assert ask_contract.read_run_stage(repo, RUN)["driver_session_ids"] == [OWNER]
