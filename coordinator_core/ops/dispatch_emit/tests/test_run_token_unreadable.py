"""A token record that exists but could not be read is never taken for "no token": a mint, bind or claim reads once
more and else refuses with nothing changed; every other reader sees a live stand-in that admits nothing."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_resume_record as hr
from coordinator_core.ops.dispatch_emit import run_token as rt
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process]

RUN = "ask-20261224T200000-abc123"
SCRIPT = f"scratch/warp/{RUN}.workflow.mjs"
LIVE, CLAIMED, ESCROW = rt._DIR, rt._CLAIMED, rt._ESCROW


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    root = tmp_path / "repo"
    git_setup.run(["git", "init", "-q", str(root)], check=True, **no_console_creationflags())
    return root


class _Stall:
    def __init__(self) -> None:
        self.where, self.left, self.reads = None, 0, 0

    def __call__(self, where: str, reads: int) -> None:
        if not reads and self.reads:
            time.sleep(0.4)  # the abandoned slow read of the file is still running
        self.where, self.left, self.reads = where, reads, 0


@pytest.fixture
def stall(monkeypatch: pytest.MonkeyPatch) -> _Stall:
    """`stall(folder, n)`: the next `n` reads of a record in `folder` outlive the 250 ms deadline."""
    state, real = _Stall(), hr._read_file

    def read(path: Path) -> bytes:
        if path.parent.name == state.where:
            state.reads += 1
            if state.left:
                state.left -= 1
                time.sleep(0.3)
        return real(path)

    monkeypatch.setattr(hr, "_read_file", read)
    return state


@pytest.fixture
def twice(stall: _Stall, monkeypatch: pytest.MonkeyPatch) -> _Stall:
    """`stall` with a second read too short to wait for the slow one."""
    monkeypatch.setattr(rt, "SECOND_READ_MS", 20.0, raising=False)
    return stall


def _files(repo: Path) -> dict:
    home = rt._record_home(repo) / rt._DIR
    return {str(p.relative_to(home)): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


def _escrowed_mint(repo: Path) -> str:
    token = rt.mint(repo, RUN, SCRIPT)
    assert rt.escrow(repo, RUN, token)
    return token


# --- the mint, bind and claim paths ---------------------------------------------------------------------------


def test_a_remint_under_a_live_launcher_is_refused_after_one_stalled_read(repo, stall):
    running = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE, **no_console_creationflags())
    try:
        token = rt.mint(repo, RUN, SCRIPT, launcher_pid=running.pid, launcher_id="one")
        stall(LIVE, 1)
        with pytest.raises(rt.RunInFlight):
            rt.mint(repo, RUN, SCRIPT, carry_prior=True, launcher_id="two")
        assert rt.admits(repo, RUN, token, SCRIPT)
    finally:
        running.communicate(b"\n")


def test_a_resume_during_a_landing_keeps_the_claim_after_one_stalled_read(repo, stall):
    token = _escrowed_mint(repo)
    claim = rt.redeem_claim(repo, RUN, token, SCRIPT, budget_secs=60)
    stall(CLAIMED, 1)
    assert rt.bind_resume_token(repo, RUN, SCRIPT) == token
    assert rt.holds_claim(repo, RUN, token, SCRIPT, claim)


def test_a_resume_keeps_the_running_scripts_token_after_one_stalled_escrow_read(repo, stall):
    token = _escrowed_mint(repo)
    stall(ESCROW, 1)
    assert rt.bind_resume_token(repo, RUN, SCRIPT) == token


def test_a_claim_is_won_after_one_stalled_read(repo, stall):
    token = rt.mint(repo, RUN, SCRIPT)
    stall(LIVE, 1)
    assert rt.redeem(repo, RUN, token, SCRIPT)


@pytest.mark.parametrize("act", [
    lambda repo, token: rt.mint(repo, RUN, SCRIPT, carry_prior=True),
    lambda repo, token: rt.bind_resume_token(repo, RUN, SCRIPT),
    lambda repo, token: rt.redeem(repo, RUN, token, SCRIPT),
], ids=["mint", "bind", "redeem"])
def test_two_stalled_reads_refuse_and_change_nothing(repo, twice, act):
    token = _escrowed_mint(repo)
    before = _files(repo)
    twice(LIVE, 50)
    with pytest.raises(rt.TokenUnreadable, match="could not be read; nothing was changed; call again"):
        act(repo, token)
    assert _files(repo) == before


def test_two_stalled_reads_of_a_claim_leave_the_landing_its_claim(repo, twice):
    token = _escrowed_mint(repo)
    claim = rt.redeem_claim(repo, RUN, token, SCRIPT, budget_secs=60)
    before = _files(repo)
    twice(CLAIMED, 50)
    with pytest.raises(rt.TokenUnreadable):
        rt.bind_resume_token(repo, RUN, SCRIPT)
    twice(CLAIMED, 0)
    assert _files(repo) == before and rt.holds_claim(repo, RUN, token, SCRIPT, claim)


def test_a_missing_or_wrong_token_is_refused_at_once(repo, stall):
    assert rt.redeem(repo, RUN, "0" * 32, SCRIPT) is False
    rt.mint(repo, RUN, SCRIPT)
    stall(LIVE, 0)
    assert rt.redeem(repo, RUN, "0" * 32, SCRIPT) is False
    assert (rt._record_path(repo, RUN)).is_file()


def test_the_second_read_stays_inside_the_ops_budget(repo, stall):
    from coordinator_core import dispatch_abandon

    token = rt.mint(repo, RUN, SCRIPT)
    stall(LIVE, 50)
    bound = dispatch_abandon.DEADLINE.set(time.monotonic() + dispatch_abandon.REPLY_MARGIN_SECS)
    try:
        with pytest.raises(rt.TokenUnreadable):
            rt.redeem(repo, RUN, token, SCRIPT)
        assert stall.reads == 1
    finally:
        dispatch_abandon.DEADLINE.reset(bound)


def test_a_landing_names_the_unread_token(repo, twice):
    from coordinator_core.ops.dispatch_emit import land_run, run_landing, terminal_commit

    token = rt.mint(repo, RUN, SCRIPT)
    twice(LIVE, 50)
    for answer in (
        land_run._redeem_or_answer(repo, RUN, token, SCRIPT),
        terminal_commit._redeem_or_answer(repo, RUN, token, SCRIPT),
        run_landing._claim_token(repo, {"run_id": RUN, "run_token": token, "script_path": SCRIPT}),
    ):
        assert "run-token-unreadable" in json.dumps(answer), answer


# --- every other reader ---------------------------------------------------------------------------------------


def test_an_unread_record_is_live_everywhere_and_admits_nothing(repo, stall):
    token = rt.mint(repo, RUN, SCRIPT, session_id="sess-1", sizing_rel="state/sizings/a.yaml")
    rt._RECORD_CACHE.clear()
    stall(LIVE, 50)
    assert rt.is_live(repo, RUN)
    record = rt._read_rec(repo, RUN)
    assert rt.is_unreadable(record) and record["session_id"] == "sess-1" and record["sizing_rel"] == "state/sizings/a.yaml"
    assert not rt.admits(repo, RUN, token, SCRIPT) and not rt.halt_own_token(repo, RUN, token, SCRIPT)
    assert stall.reads <= 12


@pytest.mark.parametrize("listing", ["live_records", "held_records"])
def test_a_listing_keeps_a_run_whose_record_the_batch_read_did_not_reach(repo, monkeypatch, listing):
    rt.mint(repo, RUN, SCRIPT, session_id="sess-1")
    assert [r["run_id"] for r in getattr(rt, listing)(repo)] == [RUN]
    rt._RECORD_CACHE.clear()
    monkeypatch.setattr(hr, "JSON_READ_DEADLINE_MS", 1.0)
    real = open

    def slow(path, *a, **k):
        if str(path).endswith(f"{RUN}.json"):
            time.sleep(0.1)
        return real(path, *a, **k)

    monkeypatch.setattr(rt, "open", slow, raising=False)
    assert [(r["run_id"], r["session_id"], rt.is_unreadable(r)) for r in getattr(rt, listing)(repo)] == [(RUN, "sess-1", True)]
    assert not rt._RECORD_CACHE


@pytest.mark.parametrize("threads", [2, 4, 8])
def test_simultaneous_reads_of_a_live_token_all_see_it(repo, threads):
    rt.mint(repo, RUN, SCRIPT)
    wrong, gate = [], threading.Barrier(threads)

    def read() -> None:
        gate.wait()
        wrong.extend(1 for _ in range(300) if not (rt._read_rec(repo, RUN) or {}).get("sha256") or not rt.is_live(repo, RUN))

    readers = [threading.Thread(target=read) for _ in range(threads)]
    [t.start() for t in readers]
    [t.join() for t in readers]
    assert wrong == []


def test_a_denied_read_that_passes_is_read_again_and_one_that_stays_is_no_token(repo, monkeypatch):
    rt.mint(repo, RUN, SCRIPT)
    real, denials = hr._read_file, [1]

    def read(path: Path) -> bytes:
        if path.parent.name == LIVE and denials[0]:
            denials[0] -= 1
            raise PermissionError(13, "being replaced", str(path))
        return real(path)

    monkeypatch.setattr(hr, "_read_file", read)
    assert rt._read_rec(repo, RUN)["sha256"]
    denials[0] = 1000
    assert rt._read_rec(repo, RUN) is None and not rt.is_live(repo, RUN)


def test_a_broken_record_is_no_token_and_blocks_no_mint(repo):
    rt.mint(repo, RUN, SCRIPT)
    rt._record_path(repo, RUN).write_text("{broken", encoding="utf-8")
    assert not rt.is_live(repo, RUN)
    assert rt.admits(repo, RUN, rt.mint(repo, RUN, SCRIPT, carry_prior=True), SCRIPT)


def test_an_unread_record_stops_counting_when_its_mint_time_ages_out(repo, stall, monkeypatch):
    rt.mint(repo, RUN, SCRIPT)
    stall(LIVE, 50)
    now = time.time()
    monkeypatch.setattr(rt.time, "time", lambda: now + rt.TTL_SECONDS + 5)
    assert not rt.is_live(repo, RUN)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork only")
def test_a_forked_child_reads_the_token(repo):
    rt.mint(repo, RUN, SCRIPT)
    assert rt.is_live(repo, RUN)
    child = os.fork()
    if not child:
        os._exit(0 if (rt._read_rec(repo, RUN) or {}).get("sha256") else 1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0


# --- nothing is written from, or retired on, an unread record ---------------------------------------------------


@pytest.mark.parametrize("act", [
    lambda repo: rt.bind_sizing(repo, RUN, "state/sizings/b.yaml"),
    lambda repo: rt.bind_launcher(repo, RUN, "launcher-1"),
    lambda repo: rt.note_halt_landing(repo, RUN, "0" * 32, SCRIPT, {"sha": "x"}),
    lambda repo: rt.release(repo, RUN, "0" * 32, SCRIPT),
], ids=["bind_sizing", "bind_launcher", "note_halt_landing", "release"])
def test_a_writer_leaves_an_unread_record_as_it_is(repo, twice, act):
    rt.mint(repo, RUN, SCRIPT)
    before = _files(repo)
    twice(LIVE, 50)
    assert not act(repo)
    assert _files(repo) == before


def test_an_unread_claim_has_no_dead_holder(repo, twice):
    token = rt.mint(repo, RUN, SCRIPT)
    assert rt.redeem(repo, RUN, token, SCRIPT)
    path = rt._record_path(repo, RUN, claimed=True)
    os.utime(path, (time.time() - 600, time.time() - 600))
    before = _files(repo)
    twice(CLAIMED, 50)
    record = rt._read_rec(repo, RUN, claimed=True)
    assert rt.is_unreadable(record) and not rt._claim_expirable(record, path)
    assert rt.landing_held(repo, RUN) and rt.claim_pending(repo, RUN, token, SCRIPT)
    assert rt._adopt_expired_claim(path, record, RUN, token, SCRIPT, None, repo) == (None, None)
    with pytest.raises(rt.TokenUnreadable):
        rt.redeem(repo, RUN, token, SCRIPT)
    assert _files(repo) == before


def test_a_spent_landing_writes_no_receipt_from_an_unread_record(repo, twice):
    rt.mint(repo, RUN, SCRIPT)
    twice(LIVE, 50)
    rt.consume(repo, RUN, landed={"sha": "x"})
    assert not rt._record_path(repo, RUN, spent=True).exists() and not rt._record_path(repo, RUN).exists()


def test_a_waiters_refire_leaves_a_token_it_could_not_read(repo, twice):
    _escrowed_mint(repo)
    before = _files(repo)
    twice(ESCROW, 50)
    assert rt._refire_stage_waiter(repo, {"run_id": RUN, "sizing_rel": "state/sizings/a.yaml"}) == rt.REFIRE_OBSTRUCTED
    assert _files(repo) == before


def test_a_start_that_cannot_read_the_token_mints_nothing(repo, twice):
    from coordinator_core.ops.dispatch_emit import minted_run

    token = _escrowed_mint(repo)
    before = _files(repo)
    twice(ESCROW, 50)
    with pytest.raises(rt.TokenUnreadable):
        minted_run._start_token(repo, RUN, SCRIPT)
    twice(ESCROW, 0)
    assert _files(repo) == before and rt.escrowed(repo, RUN) == token


def test_the_dead_run_sweep_spares_a_run_whose_token_it_could_not_read(repo, stall):
    from coordinator_core.ask_spool import drain
    from coordinator_core.ask_spool.tests.test_minted_without_dispatch_deadline import DIED, LATE, _died

    record_dir = _died(repo)
    rt.mint(repo, DIED, f"scratch/warp/{DIED}.workflow.mjs")
    stall(LIVE, 50)
    drain._sweep_stalled_launcher_children(str(repo), time.time() + LATE)
    assert stall.reads and not (record_dir / "halted.json").exists()


def test_a_resume_starts_nothing_on_a_token_it_could_not_read(repo, twice):
    from coordinator_core.hooks import submit_engine_ask

    _escrowed_mint(repo)
    before = _files(repo)
    twice(LIVE, 50)
    answer = submit_engine_ask._resume_fire_args(repo, RUN, "state/sizings/a.yaml", None, SCRIPT)
    assert "fire_args" not in answer and "could not be read" in answer["unreadable"]
    assert _files(repo) == before
