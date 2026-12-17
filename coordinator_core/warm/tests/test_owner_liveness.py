"""owner_alive: each live signal, the 5s birth tolerance, and the positive-gone-witness rule."""

from __future__ import annotations

import os

from coordinator_core.warm import owner_liveness as ol

NOW = 1_000_000.0


def _patch(monkeypatch, *, state=True, birth=100.0, desc=False):
    monkeypatch.setattr(ol, "_pid_state", lambda pid: state)
    monkeypatch.setattr(ol, "_pid_birth", lambda pid: birth)
    monkeypatch.setattr(ol, "_live_descendant", lambda pid: desc)


def test_pid_and_birth_within_tolerance_live(monkeypatch):
    _patch(monkeypatch, birth=104.9)
    v = ol.owner_alive(pid=7, pid_birth=100.0, now=NOW)
    assert (v.state, v.basis) == ("live", "pid+birth")


def test_birth_off_by_more_than_tolerance_is_dead(monkeypatch):
    _patch(monkeypatch, birth=105.1)
    assert ol.owner_alive(pid=7, pid_birth=100.0, now=NOW).state == "dead"


def test_pid_not_running_is_dead(monkeypatch):
    _patch(monkeypatch, state=False)
    assert ol.owner_alive(pid=7, pid_birth=100.0, now=NOW).state == "dead"


def test_live_descendant_upgrades_dead_witness(monkeypatch):
    _patch(monkeypatch, state=False, desc=True)
    v = ol.owner_alive(pid=7, pid_birth=100.0, now=NOW)
    assert (v.state, v.basis) == ("live", "descendant")


def test_unreadable_descendant_table_is_unknown(monkeypatch):
    _patch(monkeypatch, state=False, desc=None)
    assert ol.owner_alive(pid=7, pid_birth=100.0, now=NOW).state == "unknown"


def test_fresh_heartbeat_never_overrides_dead_witness(monkeypatch, tmp_path):
    _patch(monkeypatch, state=False)
    hb = tmp_path / "hb.log"
    hb.write_text("x")
    os.utime(hb, (NOW, NOW))
    assert ol.owner_alive(pid=7, pid_birth=100.0, heartbeat_paths=(hb,), now=NOW).state == "dead"


def test_fresh_heartbeat_upgrades_unknown(monkeypatch, tmp_path):
    hb = tmp_path / "hb.log"
    hb.write_text("x")
    os.utime(hb, (NOW - 10, NOW - 10))
    v = ol.owner_alive(heartbeat_paths=(None, hb), now=NOW)
    assert (v.state, v.basis) == ("live", "heartbeat")


def test_stale_heartbeat_is_unknown(tmp_path):
    hb = tmp_path / "hb.log"
    hb.write_text("x")
    os.utime(hb, (NOW - 10_000, NOW - 10_000))
    assert ol.owner_alive(heartbeat_paths=(hb,), now=NOW).state == "unknown"


def test_transcript_inside_the_window_is_fresh(tmp_path):
    tr = tmp_path / "t.jsonl"
    tr.write_text("a")
    os.utime(tr, (NOW - 5, NOW - 5))
    assert ol.owner_alive(transcript_path=tr, now=NOW).basis == "transcript-fresh"


def test_malformed_birth_is_not_a_pid_signal(monkeypatch):
    _patch(monkeypatch, state=True, birth=100.0)
    assert ol.owner_alive(pid=7, pid_birth="100", now=NOW).state == "unknown"


def test_all_absent_is_unknown_not_dead():
    assert ol.owner_alive(now=NOW).state == "unknown"


DEAD = ol.OwnerVerdict("dead", "pid-gone")
LIVE = ol.OwnerVerdict("live", "pid+birth")
UNKNOWN = ol.OwnerVerdict("unknown", "no-signal")


def test_terminal_stamped_before_owner_birth_is_not_final():
    # 941f67ab shape: status stamped 1s before the owner was born, exit_code null.
    assert not ol.terminal_status_is_final(
        state="exited", exit_code=None, stamped_at=1000.0, owner_birth=1001.0, verdict=DEAD
    )
    assert not ol.terminal_status_is_final(
        state="failed", exit_code=None, stamped_at=1001.0, owner_birth=1001.0, verdict=UNKNOWN
    )


def test_terminal_stamped_after_owner_birth_with_dead_owner_is_final():
    assert ol.terminal_status_is_final(
        state="exited", exit_code=None, stamped_at=1002.0, owner_birth=1001.0, verdict=DEAD
    )


def test_terminal_with_exit_code_before_birth_stays_final_unless_live():
    assert ol.terminal_status_is_final(
        state="exited", exit_code=1, stamped_at=1000.0, owner_birth=1001.0, verdict=DEAD
    )
    assert not ol.terminal_status_is_final(
        state="exited", exit_code=1, stamped_at=1000.0, owner_birth=1001.0, verdict=LIVE
    )


def test_terminal_stamped_long_before_a_later_born_owner_stays_final():
    # a stamp more than OWNER_BIRTH_TOLERANCE_S before the pid's birth is a recycled pid, not this owner.
    far = 1001.0 + ol.OWNER_BIRTH_TOLERANCE_S + 1.0
    assert ol.terminal_status_is_final(
        state="exited", exit_code=None, stamped_at=1001.0, owner_birth=far, verdict=DEAD
    )
    assert not ol.terminal_status_is_final(
        state="exited", exit_code=None, stamped_at=1001.0, owner_birth=1001.0 + ol.OWNER_BIRTH_TOLERANCE_S, verdict=DEAD
    )


def test_session_id_alone_upgrades_unknown_to_live(monkeypatch):
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "owner_live", lambda sid: sid == "sess-a")
    assert (ol.owner_alive(session_id="sess-a", now=NOW).state, ol.owner_alive(session_id="sess-a", now=NOW).basis) == ("live", "session")
    assert ol.owner_alive(session_id="sess-b", now=NOW).state == "unknown"


def test_live_owner_contradicts_terminal_status():
    assert not ol.terminal_status_is_final(
        state="failed", exit_code=None, stamped_at=2000.0, owner_birth=1001.0, verdict=LIVE
    )


def test_non_terminal_state_is_not_final():
    assert not ol.terminal_status_is_final(
        state="running", exit_code=None, stamped_at=2000.0, owner_birth=1001.0, verdict=DEAD
    )


def test_real_self_reads_live():
    me = os.getpid()
    assert ol.owner_alive(pid=me, pid_birth=ol._pid_birth(me), now=NOW).state == "live"
