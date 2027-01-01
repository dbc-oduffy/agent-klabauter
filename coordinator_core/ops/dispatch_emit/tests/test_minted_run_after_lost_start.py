"""After a lost first start: the owner can start again and a run that did start stays quiet."""
import time

import pytest

from coordinator_core.ask_spool import drain, handoff_watch, notice
from coordinator_core.ops.dispatch_emit import auto_resume_gate, handoff_start, staged_stall
from coordinator_core.ops.dispatch_emit.tests.test_minted_run_initial_start import (
    RUN, OWNER, _owned_initial, _start, repo,  # noqa: F401
)


@pytest.fixture
def heard(repo, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(repo.parent / "private"))
    monkeypatch.setattr(auto_resume_gate, "since", lambda: 0.0)
    monkeypatch.setattr(auto_resume_gate, "admit", lambda run_id: None)
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    got = []
    for name in ("append_never_launched_notice", "append_unstarted_notice"):
        if hasattr(notice, name):
            monkeypatch.setattr(notice, name, lambda *args: got.append(args) or True)
    return got


def _later(repo, seconds, fires=None):
    now = time.time() + seconds
    ticket = handoff_watch.ticket(repo, RUN)
    if ticket.exists():
        handoff_watch._visit(ticket, now)
    drain._sweep_minted_never_launched(
        str(repo), now, fire=lambda *a: (fires if fires is not None else []).append(a) or {"fire_id": "x", "state": "running"})


@pytest.mark.parametrize("initial_only", [False, True])
def test_the_owner_can_start_again_after_the_reminder(repo, heard, monkeypatch, initial_only):
    rd, _ = _owned_initial(repo)
    assert _start(repo)["ok"]
    _later(repo, 1000)
    assert len(heard) == 1, heard
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 1100)
    answer = _start(repo, initial_only=initial_only)
    if initial_only:
        assert not answer["ok"], "the first start was given twice"
    else:
        assert answer["ok"], answer
        assert not _start(repo, caller="someone-else", initial_only=False)["ok"], "a stranger got a start"
        assert handoff_start.recovery(rd)["owner"] == OWNER
        _later(repo, 1000)
        assert len(heard) == 2, "the second start was lost as well and nobody hears of it"


def test_a_run_that_started_stays_quiet(repo, heard, monkeypatch):
    _owned_initial(repo)
    assert _start(repo)["ok"]
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda *a, **k: [(repo / "live.json", {"fire_id": "live", "execution_started": True})])
    fires = []
    for after in (1000, 3700, 7300, 80000):
        _later(repo, after, fires)
    assert not heard and not fires, (heard, fires)
