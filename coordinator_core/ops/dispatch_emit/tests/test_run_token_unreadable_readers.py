"""A reader that judges a run by a field its token record lacks says nothing about a record it could not read: a run
whose launcher is alive is never dead, unfired, retired or owed a start because one read stalled."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core import launch_records, warp_live
from coordinator_core.ops.dispatch_emit import blocker_check, co_tenant_owner
from coordinator_core.ops.dispatch_emit import run_token as rt
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_run_token_unreadable import (  # noqa: F401 -- fixtures
    CLAIMED, LIVE, RUN, SCRIPT, _files, repo, stall, twice,
)

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process]

SIZING = "state/sizings/a.yaml"


@pytest.fixture
def launched(repo, tmp_path, monkeypatch) -> Path:
    """RUN is minted under a live launcher and has a launch record; its submitting session is `sess-1`."""
    launches = tmp_path / "launches"
    launches.mkdir()
    monkeypatch.setattr(warp_live, "_launch_dirs", lambda tmpdir=None: [str(launches)])
    monkeypatch.setattr(rt, "_own_launcher_pid", os.getpid)
    rt.mint(repo, RUN, SCRIPT, session_id="sess-1", sizing_rel=SIZING)
    Path(launch_records.record_path(str(launches), "sess-1", "w1")).write_text(
        json.dumps({"scriptPath": SCRIPT, "fired_at": time.time()}), encoding="utf-8")
    return repo


def _owner(monkeypatch, exited: bool) -> None:
    monkeypatch.setattr(warp_live, "_owner_exited", lambda *a, **k: exited)


@pytest.fixture
def unlisted(monkeypatch):
    """`unlisted(True)`: a listing's worker reads no record inside its deadline; `unlisted(True, refused=True)`: no worker
    thread starts at all; `unlisted(False)`: listings read again."""
    real, off = rt.threading.Thread.start, []

    def start(self):
        if not off:
            return real(self)
        if off[0]:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(rt.threading.Thread, "start", start)

    def switch(on: bool, refused: bool = False) -> None:
        rt._RECORD_CACHE.clear()
        off[:] = [refused] if on else []

    return switch


def _stage(repo: Path, **fields) -> Path:
    directory = record_dir(repo, RUN)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run-stage.json").write_text(json.dumps(fields), encoding="utf-8")
    return directory


def test_a_run_under_a_live_launcher_is_not_reclaimed_when_its_session_ended(launched, stall, monkeypatch):
    from coordinator_core.ops.dispatch_emit import ask_stage

    _owner(monkeypatch, True)
    assert not co_tenant_owner.producers_dead(launched, RUN)
    before = _files(launched)
    stall(LIVE, 50)
    assert not co_tenant_owner.producers_dead(launched, RUN)
    hits = {RUN: ["a.py"]}
    assert ask_stage._reclaim_dead_producer_hits(launched, "ask-20261224T210000-000001", hits) == hits
    assert _files(launched) == before


def test_a_launched_run_never_reads_never_fired(launched, stall, monkeypatch):
    _owner(monkeypatch, False)
    monkeypatch.setattr(co_tenant_owner, "_HEARTBEAT_WINDOW_S", -1.0)
    assert not blocker_check._never_fired(launched, RUN)
    stall(LIVE, 50)
    assert not blocker_check._never_fired(launched, RUN)
    assert co_tenant_owner.holder_liveness(launched, RUN, fresh=True) == co_tenant_owner.LIVE


def test_an_exited_owner_proves_no_unstarted_mint_without_its_record(launched, stall, monkeypatch):
    _owner(monkeypatch, True)
    stall(LIVE, 50)
    assert not blocker_check._minted_unstarted_owner_gone(launched, RUN)


def test_a_listing_with_no_worker_thread_keeps_every_run(launched, unlisted):
    unlisted(True, refused=True)
    assert [(r["run_id"], rt.is_unreadable(r)) for r in rt.held_records(launched)] == [(RUN, True)]


def test_one_stalled_listing_is_no_lasting_not_live_answer(launched, unlisted, monkeypatch):
    _owner(monkeypatch, False)
    unlisted(True)
    during = warp_live.live_run_for_session(launched, "sess-1")
    unlisted(False)
    assert (during, warp_live.live_run_for_session(launched, "sess-1")) == (RUN, RUN)


def test_an_unread_record_is_neither_unfired_nor_ended(launched, stall, monkeypatch):
    _owner(monkeypatch, True)
    before = _files(launched)
    stall(LIVE, 50)
    record = rt._read_rec(launched, RUN)
    dirs = warp_live._launch_dirs(None)
    assert rt.is_unreadable(record) and not warp_live._unfired(launched, record, dirs)
    assert not warp_live.run_ended_on_evidence(launched, record)
    assert not warp_live.runner_unproven(launched, RUN, record=record, now=time.time() + 90000)
    assert warp_live._launched_after(launched, RUN, time.time() + 60, record, dirs)
    assert _files(launched) == before


def test_an_unread_record_never_names_a_size_stage_run(launched, unlisted, tmp_path, monkeypatch):
    from coordinator_core.ops.dispatch_emit import run_pointers

    _owner(monkeypatch, False)
    monkeypatch.setattr(run_pointers, "known_fields", lambda *a: {"session_id": "sess-1"})
    monkeypatch.setattr(warp_live, "_run_transcript_dir", lambda *a: str(tmp_path / "wf"))
    monkeypatch.setattr(warp_live, "_run_ended", lambda *a, **k: None)
    assert warp_live.size_stage_run(launched, "sess-1", str(tmp_path / "wf")) is None
    unlisted(True)
    assert warp_live.size_stage_run(launched, "sess-1", str(tmp_path / "wf")) is None


def test_a_launched_run_is_not_terminal_for_want_of_its_script(launched, stall, unlisted, monkeypatch):
    from coordinator_core.warm import live_runs

    _owner(monkeypatch, False)
    _stage(launched, stage="minted")
    monkeypatch.setattr(warp_live, "MINTED_RUNNER_GRACE_SECONDS", -1.0)
    assert not live_runs._never_started(launched, RUN)
    stall(LIVE, 50)
    unlisted(True)
    assert not live_runs._never_started(launched, RUN)


def test_a_landing_in_flight_is_not_a_retired_token(launched, stall):
    from coordinator_core.ops.dispatch_emit import ask_gate, live_run_index

    token = rt.mint(launched, RUN, SCRIPT, session_id="sess-1")
    assert rt.redeem_claim(launched, RUN, token, SCRIPT, budget_secs=600)
    assert not ask_gate.token_retired(launched, RUN)
    stall(CLAIMED, 50)
    assert not ask_gate.token_retired(launched, RUN)
    assert not live_run_index.run_holds_no_claim(launched, RUN)


def test_a_redeemed_run_is_owed_no_second_start(launched, stall):
    from coordinator_core.ops.dispatch_emit import stage_wait_status

    directory = _stage(launched, stage="halted")
    (directory / "halted.json").write_text(json.dumps({"status": "halted", "sizing_rel": SIZING}), encoding="utf-8")
    old = time.time() - 60
    os.utime(directory / "halted.json", (old, old))
    token = rt.mint(launched, RUN, SCRIPT, session_id="sess-1")
    assert rt.redeem(launched, RUN, token, SCRIPT)
    assert not stage_wait_status._start_owed(launched, RUN)
    stall(CLAIMED, 50)
    assert not stage_wait_status._start_owed(launched, RUN)


def test_an_unread_token_names_no_exited_owner(launched, stall, monkeypatch):
    from coordinator_core.ops.dispatch_emit import live_run_index, run_pointers

    monkeypatch.setattr(run_pointers, "known_fields", lambda *a: {})
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, minted: sid == "earlier-session")
    _stage(launched, stage="staged", session_id="earlier-session", last_activity_at="2026-01-01T00:00:00Z")
    assert not live_run_index.run_is_abandoned(launched, RUN) and not live_run_index.run_is_stale(launched, RUN)
    stall(LIVE, 50)
    assert not live_run_index.run_is_abandoned(launched, RUN) and not live_run_index.run_is_stale(launched, RUN)


def test_a_resend_is_refused_while_its_token_cannot_be_read(launched, twice, monkeypatch):
    from coordinator_core.ops.dispatch_emit import op, resume_gate

    monkeypatch.setattr(op, "_resend_holder", lambda *a, **k: RUN)
    before = _files(launched)
    twice(LIVE, 50)
    with pytest.raises(resume_gate.ResumeRefused, match="could not be read"):
        op._resent_live_emit({}, launched, SIZING, None)
    assert _files(launched) == before


def test_a_token_refresh_is_refused_while_its_owner_cannot_be_read(launched, twice, monkeypatch):
    from coordinator_core.ops.dispatch_emit import minted_run

    monkeypatch.setattr(minted_run, "_no_criterion_refusal", lambda *a: None)
    monkeypatch.setattr(minted_run, "emit_live", lambda *a: False)
    script = launched / SCRIPT
    script.parent.mkdir(parents=True)
    script.write_text("// script\n", encoding="utf-8")
    before = _files(launched)
    twice(LIVE, 1)
    monkeypatch.setattr(rt, "SECOND_READ_MS", 1500.0, raising=False)
    minted_run._refresh(launched, RUN, False)
    assert rt._read_rec(launched, RUN)["session_id"] == "sess-1"
    before = _files(launched)
    monkeypatch.setattr(rt, "SECOND_READ_MS", 20.0, raising=False)
    twice(LIVE, 50)
    assert minted_run.REFUSAL_TOKEN_UNREADABLE in json.dumps(minted_run._refresh(launched, RUN, False))
    assert _files(launched) == before


def test_a_session_with_an_unread_run_is_not_known_to_hold_one_run(launched, unlisted, monkeypatch):
    from coordinator_core.ops.dispatch_emit import review_edit_source, run_pointers

    monkeypatch.setattr(run_pointers, "known_fields", lambda *a: {})
    monkeypatch.setattr(review_edit_source, "session_agent_writes", lambda *a: {"agent": {"a.py"}})
    other = "ask-20261224T210000-000002"
    assert not review_edit_source.sole_run_attested_writes(launched, "sess-1", other, None)
    unlisted(True)
    assert not review_edit_source.sole_run_attested_writes(launched, "sess-1", other, None)
