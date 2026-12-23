"""Tests for the in-plane Group EM read pass (`coordinator_core/group_em/read_pass.py`).

Covers: the reader/fallback split (reader record present vs. `None`), the
fallback leg's delegation to `receiver_state.reduce_transcript_tail` +
`receiver_state.classify` (the classifier collapse, overengineering review
finding 1) including that a wide-window atis-latch burst no longer masks the
real last-substantive line, that a `PRODUCING` peer is excluded from the
candidate roster on both the reader leg and the fallback leg, the idle-side
stale-snapshot guard (defect B), and `stop_reason`-aware turn-ended detection
on the fallback tail (defect C).
"""

from __future__ import annotations

import types
import json

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete
from datetime import datetime, timedelta, timezone
from unittest import mock

from coordinator_core.group_em import read_pass
from coordinator_core.session import receiver_state


REPO_ROOT = "/repo/root"
_REAL_READ_REMOTE_SNAPSHOT = read_pass.read_remote_snapshot


def _agent(session_id: str = "peer-1", status: str = "idle", cwd=REPO_ROOT):
    return {"sessionId": session_id, "status": status, "cwd": cwd}


@pytest.fixture(autouse=True)
def _no_real_remote_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(read_pass, "read_remote_snapshot", lambda directory=None: {})


def _snapshot(**boxes):
    """`{box_id: (reachable, [(session_id, status)])}` as `remote_roster.read_snapshot` shapes it."""
    return {
        box: {
            "reachable": reachable,
            "sessions": [
                {"session_id": sid, "name": f"n-{sid}", "cwd": "/far/repo", "status": status, "address": f"n-{sid}"}
                for sid, status in sessions
            ],
        }
        for box, (reachable, sessions) in boxes.items()
    }


def _live_peers(snapshot, local_agents=None, **kwargs):
    local = local_agents if local_agents is not None else [_agent("peer-1", "busy")]
    with mock.patch.object(read_pass, "fetch_live_agents", return_value=local), mock.patch.object(
        read_pass.box_registry, "local_box_id", return_value="boxA"
    ):
        return read_pass.live_peers(REPO_ROOT, snapshot=snapshot, **kwargs)


def test_live_peers_merges_remote_rows_keyed_by_box_and_session() -> None:
    peers = _live_peers(_snapshot(boxB=(True, [("s9", "busy")])))
    by_key = {p["peerKey"]: p for p in peers}
    assert set(by_key) == {"boxA:peer-1", "boxB:s9"}
    assert by_key["boxA:peer-1"]["box_id"] == "boxA"
    remote = by_key["boxB:s9"]
    assert (remote["box_id"], remote["sessionId"], remote["remote"]) == ("boxB", "s9", True)
    assert remote["address"] == "n-s9"


def test_live_peers_can_leave_remote_rows_out() -> None:
    peers = _live_peers(_snapshot(boxB=(True, [("s9", "busy")])), include_remote=False)
    assert [p["peerKey"] for p in peers] == ["boxA:peer-1"]


def test_unreachable_box_contributes_no_rows_and_is_named_unreachable() -> None:
    snap = _snapshot(boxB=(False, []), boxC=(True, [("c1", "idle")]))
    assert {p["peerKey"] for p in _live_peers(snap)} == {"boxA:peer-1", "boxC:c1"}
    assert read_pass.unreachable_boxes(snap) == frozenset({"boxB"})


def test_ended_keys_are_the_reachable_boxes_own_ended_entries_only() -> None:
    snap = {
        "boxB": {"reachable": True, "sessions": [], "ended": [{"session_id": "s1"}, {"session_id": ""}, "x"]},
        "boxC": {"reachable": False, "sessions": [], "ended": [{"session_id": "c1"}]},
        "boxD": {"reachable": True, "sessions": []},
    }
    assert read_pass.ended_keys(snap) == frozenset({"boxB:s1"})


def test_ended_worker_keys_are_only_the_headless_marked_ended_entries() -> None:
    snap = {
        "boxB": {
            "reachable": True,
            "sessions": [],
            "ended": [{"session_id": "w1", "headless": True}, {"session_id": "e1"}, {"session_id": "e2", "headless": "yes"}],
        },
        "boxC": {"reachable": False, "sessions": [], "ended": [{"session_id": "c1", "headless": True}]},
    }
    assert read_pass.ended_worker_keys(snap) == frozenset({"boxB:w1"})
    assert read_pass.ended_keys(snap) == frozenset({"boxB:w1", "boxB:e1", "boxB:e2"})


def test_same_name_on_two_boxes_gets_distinct_box_labelled_names() -> None:
    snap = {
        box: {
            "reachable": True,
            "sessions": [{"session_id": sid, "name": "example-game-repo-7e", "cwd": "/r", "status": "idle", "address": "example-game-repo-7e"}],
        }
        for box, sid in (("mac", "56c6a5"), ("machine-b", "6d1190"))
    }
    rows = _live_peers(snap, local_agents=[])
    remote = [r for r in rows if r.get("remote")]
    assert {r["name"] for r in remote} == {"example-game-repo-7e"}
    assert sorted(r["nameAtBox"] for r in remote) == ["example-game-repo-7e@machine-b", "example-game-repo-7e@mac"]


def test_local_row_is_box_labelled_beside_a_same_name_remote_row() -> None:
    snap = {"mac": {"reachable": True, "sessions": [{"session_id": "56c6a5", "name": "example-game-repo-7e", "status": "idle"}]}}
    rows = _live_peers(snap, local_agents=[{"sessionId": "loc1", "name": "example-game-repo-7e", "cwd": "/r", "status": "idle"}])
    local = [r for r in rows if not r.get("remote")]
    remote = [r for r in rows if r.get("remote")]
    assert local[0]["nameAtBox"] == "example-game-repo-7e@boxA"
    assert local[0]["nameAtBox"] != remote[0]["nameAtBox"] == "example-game-repo-7e@mac"


def test_nameless_local_row_has_no_box_labelled_name() -> None:
    (row,) = _live_peers({}, local_agents=[{"sessionId": "loc1", "cwd": "/r", "status": "idle"}])
    assert row["nameAtBox"] is None


def test_nameless_remote_session_has_no_box_labelled_name() -> None:
    snap = {"boxB": {"reachable": True, "sessions": [{"session_id": "s1", "status": "idle"}]}}
    (row,) = read_pass.remote_peer_rows(snap)
    assert row["name"] is None and row["nameAtBox"] is None


def test_remote_peer_rows_keep_only_top_level_sessions() -> None:
    sessions = [
        {"session_id": "e1", "status": "idle", "role": "em"},
        {"session_id": "s1", "status": "idle", "role": "subagent"},
        {"session_id": "w1", "status": "busy", "role": "worker_leg"},
        {"session_id": "n1", "status": "idle"},
    ]
    rows = read_pass.remote_peer_rows({"boxB": {"reachable": True, "sessions": sessions}})
    assert sorted(r["sessionId"] for r in rows) == ["e1", "n1"]


def test_remote_row_without_a_session_id_is_skipped() -> None:
    snap = {"boxB": {"reachable": True, "sessions": [{"session_id": "", "status": "busy"}, {"status": "busy"}]}}
    assert read_pass.remote_peer_rows(snap) == []


def test_classify_remote_uses_snapshot_status_and_reads_no_local_state() -> None:
    rows = {r["sessionId"]: r for r in read_pass.remote_peer_rows(_snapshot(boxB=(True, [("b1", "busy"), ("i1", "idle"), ("w1", "weird")])))}
    with mock.patch.object(read_pass, "read_receiver_state", side_effect=AssertionError("local read")), mock.patch.object(
        read_pass, "reduce_transcript_tail", side_effect=AssertionError("local transcript")
    ):
        busy = read_pass.classify_peer(REPO_ROOT, rows["b1"])
        idle = read_pass.classify_peer(REPO_ROOT, rows["i1"])
        odd = read_pass.classify_peer(REPO_ROOT, rows["w1"])
    assert (busy["state"], busy["source"], busy["peerKey"]) == (read_pass.STATE_PRODUCING, "remote", "boxB:b1")
    assert idle["state"] == read_pass.STATE_UNKNOWN and idle["candidate"] is False
    assert odd["reason"] == "unrecognized-status:weird" and odd["candidate"] is False


def test_read_remote_snapshot_degrades_to_empty_on_failure(tmp_path: Path) -> None:
    with mock.patch.object(read_pass.remote_roster, "read_snapshot", side_effect=RuntimeError("x")):
        assert _REAL_READ_REMOTE_SNAPSHOT(tmp_path) == {}


def test_read_remote_snapshot_reads_the_directory_it_is_given(tmp_path: Path) -> None:
    (tmp_path / "remote-roster").mkdir()
    (tmp_path / "remote-roster" / "boxB.json").write_text(
        json.dumps({"box_id": "boxB", "fetched_at": 1000.0, "ok": True, "sessions": [{"session_id": "s1"}]}),
        encoding="utf-8",
    )
    with mock.patch("time.time", return_value=1010.0), mock.patch.object(
        read_pass.box_registry, "local_box_id", return_value="boxA"
    ):
        snap = _REAL_READ_REMOTE_SNAPSHOT(tmp_path)
    assert snap["boxB"]["reachable"] is True
    assert snap["boxB"]["sessions"][0]["session_id"] == "s1"


def test_reader_leg_used_when_record_present() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={
            "verdict": "PAUSED",
            "reason": "turn-ended",
            "stamped_at": now.isoformat(),
        },
    ):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["source"] == "reader"
    assert verdict["state"] == "PAUSED"
    assert verdict["candidate"] is True


def test_fallback_leg_used_when_reader_returns_none() -> None:
    with mock.patch.object(read_pass, "read_receiver_state", return_value=None):
        verdict = read_pass.classify_peer(
            REPO_ROOT,
            _agent(status="busy"),
        )
    assert verdict["source"] == "fallback"
    assert verdict["state"] == read_pass.STATE_PRODUCING
    assert verdict["candidate"] is False


def test_reader_paused_contradicted_by_live_busy_status() -> None:
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended"},
    ):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="busy"))
    assert verdict["source"] == "reader"
    assert verdict["reason"] == "live-busy-contradicts-paused"
    assert verdict["candidate"] is False


def test_stale_paused_snapshot_with_idle_status_not_a_candidate() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    stamped_at = (now - timedelta(seconds=210)).isoformat().replace("+00:00", "Z")
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended", "stamped_at": stamped_at},
    ):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["source"] == "reader"
    assert verdict["reason"] == "stale-snapshot-contradicts-paused"
    assert verdict["candidate"] is False


def test_fresh_paused_snapshot_with_idle_status_is_still_a_candidate() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    stamped_at = (now - timedelta(seconds=10)).isoformat().replace("+00:00", "Z")
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended", "stamped_at": stamped_at},
    ):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["candidate"] is True
    assert verdict["reason"] == "turn-ended"


def test_stale_snapshot_but_transcript_still_reinstates_the_candidate() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    stamped_at = (now - timedelta(seconds=3600)).isoformat().replace("+00:00", "Z")
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended", "stamped_at": stamped_at},
    ), mock.patch.object(read_pass, "_transcript_moved_since", return_value=False):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["candidate"] is True
    assert verdict["reason"] == "turn-ended"


def test_stale_snapshot_with_moved_transcript_stays_out_defect_b_preserved() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    stamped_at = (now - timedelta(seconds=210)).isoformat().replace("+00:00", "Z")
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended", "stamped_at": stamped_at},
    ), mock.patch.object(read_pass, "_transcript_moved_since", return_value=True):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["candidate"] is False
    assert verdict["reason"] == "stale-snapshot-contradicts-paused"


def test_unreadable_transcript_leaves_the_age_verdict_standing() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    stamped_at = (now - timedelta(seconds=210)).isoformat().replace("+00:00", "Z")
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended", "stamped_at": stamped_at},
    ), mock.patch.object(read_pass, "_transcript_moved_since", return_value=None):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["candidate"] is False


def test_indeterminate_staleness_fails_closed_not_a_candidate() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended", "stamped_at": "not-a-timestamp"},
    ):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["reason"] == "stale-snapshot-unresolved"
    assert verdict["candidate"] is False


def test_missing_stamped_at_fails_closed_not_a_candidate() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended"},
    ):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["reason"] == "stale-snapshot-unresolved"
    assert verdict["candidate"] is False


# ---------------------------------------------------------------------------
# defect 4 -- a frozen PRODUCING reader verdict must not silently hide a
# stopped peer from the roster (state/dispatch-briefs/2026-08-31-the-group-
# em-tick-carries-standing-obligations/C7.md)
# ---------------------------------------------------------------------------


def test_stale_producing_snapshot_resolves_unknown_and_unclassifiable() -> None:
    """`write_receiver_state` has one writer (the Stop hook); a session that
    never takes another turn leaves this verdict frozen. Transcript growth
    after `stamped_at` is positive evidence the frozen PRODUCING verdict no
    longer describes the peer -- must resolve UNKNOWN, never PAUSED, and be
    flagged `unclassifiable` rather than silently dropped."""
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    stamped_at = (now - timedelta(seconds=3600)).isoformat().replace("+00:00", "Z")
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={
            "verdict": "PRODUCING",
            "reason": "delegated (overrides PAUSED: turn-ended)",
            "stamped_at": stamped_at,
        },
    ), mock.patch.object(read_pass, "_transcript_moved_since", return_value=True):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["state"] == read_pass.STATE_UNKNOWN
    assert verdict["state"] != read_pass.STATE_PAUSED
    assert verdict["candidate"] is False
    assert verdict["unclassifiable"] is True
    assert "stale-producing" in verdict["reason"]


def test_stale_producing_snapshot_reaches_the_roster_payload_though_not_a_candidate() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    stamped_at = (now - timedelta(seconds=3600)).isoformat().replace("+00:00", "Z")
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={
            "verdict": "PRODUCING",
            "reason": "delegated (overrides PAUSED: turn-ended)",
            "stamped_at": stamped_at,
        },
    ), mock.patch.object(read_pass, "_transcript_moved_since", return_value=True):
        roster = read_pass.build_candidate_roster(
            REPO_ROOT,
            agents=[_agent(session_id="peer-1", status="idle")],
            caller_session_id_value="caller",
            now=now,
        )
    assert len(roster) == 1
    assert roster[0]["unclassifiable"] is True
    assert roster[0]["candidate"] is False


def test_producing_snapshot_not_moved_since_stays_producing_not_unclassifiable() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    stamped_at = (now - timedelta(seconds=3600)).isoformat().replace("+00:00", "Z")
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={
            "verdict": "PRODUCING",
            "reason": "delegated (overrides PAUSED: turn-ended)",
            "stamped_at": stamped_at,
        },
    ), mock.patch.object(read_pass, "_transcript_moved_since", return_value=False):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["state"] == read_pass.STATE_PRODUCING
    assert verdict["unclassifiable"] is False
    assert verdict["candidate"] is False


def test_producing_snapshot_indeterminate_movement_stays_producing_not_unclassifiable() -> None:
    now = datetime(2026, 8, 30, 18, 39, 22, tzinfo=timezone.utc)
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={
            "verdict": "PRODUCING",
            "reason": "delegated (overrides PAUSED: turn-ended)",
            "stamped_at": "not-a-timestamp",
        },
    ), mock.patch.object(read_pass, "_transcript_moved_since", return_value=None):
        verdict = read_pass.classify_peer(REPO_ROOT, _agent(status="idle"), now=now)
    assert verdict["state"] == read_pass.STATE_PRODUCING
    assert verdict["unclassifiable"] is False


def _write_transcript(tmp_path, records) -> str:
    path = tmp_path / "transcript.jsonl"
    path.write_text(
        "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
    )
    return str(path)


def _reduced_lines_for(tmp_path, records):
    path = _write_transcript(tmp_path, records)
    reduced, _any_unparseable, _cap_reached = receiver_state.reduce_transcript_tail(path)
    return reduced


def test_classify_fallback_status_unknown_on_unrecognised_type_only(tmp_path: Path) -> None:
    reduced = _reduced_lines_for(tmp_path, [{"type": "atis-latch", "atis": ""}])
    state, _reason = read_pass.classify_fallback_status(
        "idle", reduced, now_epoch=0.0
    )
    assert state == read_pass.STATE_UNKNOWN


def test_classify_fallback_status_unknown_on_empty(tmp_path: Path) -> None:
    state, _reason = read_pass.classify_fallback_status("idle", [], now_epoch=0.0)
    assert state == read_pass.STATE_UNKNOWN


def test_classify_fallback_status_atis_latch_burst_does_not_mask_real_line(tmp_path: Path) -> None:
    records = [{"type": "system", "subtype": "turn_duration"}]
    records += [{"type": "atis-latch", "atis": ""} for _ in range(35)]
    reduced = _reduced_lines_for(tmp_path, records)
    state, reason = read_pass.classify_fallback_status("idle", reduced, now_epoch=0.0)
    assert state == read_pass.STATE_PAUSED
    assert "turn-ended" in reason


def test_classify_fallback_status_end_turn_is_paused_without_system_line(tmp_path: Path) -> None:
    reduced = _reduced_lines_for(
        tmp_path, [{"type": "assistant", "message": {"stop_reason": "end_turn"}}]
    )
    state, _reason = read_pass.classify_fallback_status("idle", reduced, now_epoch=0.0)
    assert state == read_pass.STATE_PAUSED


def test_classify_fallback_status_tool_use_stop_reason_still_producing(tmp_path: Path) -> None:
    reduced = _reduced_lines_for(
        tmp_path, [{"type": "assistant", "message": {"stop_reason": "tool_use"}}]
    )
    state, _reason = read_pass.classify_fallback_status(
        "idle", reduced, now_epoch=0.0, transcript_activity_epoch=0.0
    )
    assert state == read_pass.STATE_PRODUCING


def test_classify_fallback_status_user_line_still_producing(tmp_path: Path) -> None:
    reduced = _reduced_lines_for(tmp_path, [{"type": "user"}])
    state, _reason = read_pass.classify_fallback_status("idle", reduced, now_epoch=0.0)
    assert state == read_pass.STATE_PRODUCING


# ---------------------------------------------------------------------------
# PRODUCING peers are never candidates, on either leg
# ---------------------------------------------------------------------------


def test_producing_peer_excluded_on_reader_leg() -> None:
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PRODUCING", "reason": "mid-turn"},
    ):
        roster = read_pass.build_candidate_roster(
            REPO_ROOT,
            agents=[_agent(session_id="peer-1", status="busy")],
            caller_session_id_value="caller",
        )
    assert roster == []


def test_producing_peer_excluded_on_fallback_leg_via_busy_status() -> None:
    with mock.patch.object(read_pass, "read_receiver_state", return_value=None):
        roster = read_pass.build_candidate_roster(
            REPO_ROOT,
            agents=[_agent(session_id="peer-1", status="busy")],
            caller_session_id_value="caller",
        )
    assert roster == []


def test_producing_peer_excluded_on_fallback_leg_via_live_tail(tmp_path: Path) -> None:
    reduced = _reduced_lines_for(tmp_path, [{"type": "assistant"}])

    def fake_read_tail(session_id, cwd):
        return reduced

    with mock.patch.object(read_pass, "read_receiver_state", return_value=None):
        roster = read_pass.build_candidate_roster(
            REPO_ROOT,
            agents=[_agent(session_id="peer-1", status="idle")],
            caller_session_id_value="caller",
            read_tail=fake_read_tail,
        )
    assert roster == []


def test_paused_fallback_peer_is_a_candidate(tmp_path: Path) -> None:
    reduced = _reduced_lines_for(tmp_path, [{"type": "system", "subtype": "turn_duration"}])

    def fake_read_tail(session_id, cwd):
        return reduced

    with mock.patch.object(read_pass, "read_receiver_state", return_value=None):
        roster = read_pass.build_candidate_roster(
            REPO_ROOT,
            agents=[_agent(session_id="peer-1", status="idle")],
            caller_session_id_value="caller",
            read_tail=fake_read_tail,
        )
    assert len(roster) == 1
    assert roster[0]["state"] == read_pass.STATE_PAUSED
    assert roster[0]["candidate"] is True


def test_caller_excluded_from_own_roster() -> None:
    with mock.patch.object(
        read_pass,
        "read_receiver_state",
        return_value={"verdict": "PAUSED", "reason": "turn-ended"},
    ):
        roster = read_pass.build_candidate_roster(
            REPO_ROOT,
            agents=[_agent(session_id="caller", status="idle")],
            caller_session_id_value="caller",
        )
    assert roster == []


def _peer_row(session_id: str = "peer-1", status: str = "idle", cwd=REPO_ROOT, is_self: bool = False):
    from coordinator_core.session.peer_roster import PeerRow

    return PeerRow(
        session_id=session_id,
        address=None,
        name=None,
        ref=None,
        cwd=cwd,
        status=status,
        running_seconds=0.0,
        is_self=is_self,
        self_determination="resolved",
        messaging_available=False,
    )


def test_fetch_live_agents_sources_peer_roster_not_a_subprocess() -> None:
    with mock.patch.object(
        read_pass.peer_roster,
        "build_roster",
        return_value=[_peer_row(session_id="peer-1", status="busy")],
    ) as fake_build_roster:
        agents = read_pass.fetch_live_agents(REPO_ROOT)
    # BOTH REFUSALS DEFAULT OFF, asserted rather than omitted. The two flags
    # (added 2026-09-01 for `watch.gone`, which cannot tell an unreadable
    # registry from an empty one) are forwarded on every call, so this pin
    # would break silently if a future edit flipped a default and turned every
    # existing caller's quiet `[]` into a raise.
    fake_build_roster.assert_called_once_with(
        repo_root=REPO_ROOT,
        raise_on_failure=False,
        raise_on_empty_snapshot=False,
        box_wide=False,
    )
    assert agents == [
        {"sessionId": "peer-1", "status": "busy", "cwd": REPO_ROOT, "name": None, "role": "em", "runningSeconds": 0.0}
    ]


def test_fetch_live_agents_empty_when_build_roster_empty() -> None:
    with mock.patch.object(read_pass.peer_roster, "build_roster", return_value=[]):
        assert read_pass.fetch_live_agents(REPO_ROOT) == []


def test_build_candidate_roster_uses_fetch_live_agents_when_agents_omitted() -> None:
    with mock.patch.object(
        read_pass, "fetch_live_agents", return_value=[]
    ) as fake_fetch:
        roster = read_pass.build_candidate_roster(
            REPO_ROOT, caller_session_id_value="caller"
        )
    fake_fetch.assert_called_once_with(REPO_ROOT)
    assert roster == []


def test_module_imports_no_subprocess_and_defines_no_command_constant() -> None:
    import sys

    assert "subprocess" not in vars(read_pass)
    assert not hasattr(read_pass, "_CLAUDE_AGENTS_CMD")
    module = sys.modules[read_pass.__name__]
    assert "subprocess" not in getattr(module, "__dict__", {})


def _write_clock_transcript(tmp_path, session_id, cwd, records, mtime_epoch=None) -> str:
    import os

    projects = tmp_path / "projects" / read_pass._PATH_SEP_RE.sub("-", cwd)
    projects.mkdir(parents=True, exist_ok=True)
    path = projects / f"{session_id}.jsonl"
    with open(path, "w", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")
    if mtime_epoch is not None:
        os.utime(path, (mtime_epoch, mtime_epoch))
    return str(path)


def _patch_transcript_root(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        read_pass,
        "_transcript_path_for",
        lambda session_id, cwd: str(
            tmp_path / "projects" / read_pass._PATH_SEP_RE.sub("-", cwd) / f"{session_id}.jsonl"
        ),
    )


def test_activity_epoch_ignores_an_mtime_pushed_forward_by_bookkeeping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transcript_root(monkeypatch, tmp_path)
    last_real = datetime(2026, 8, 31, 15, 40, 48, tzinfo=timezone.utc)
    _write_clock_transcript(
        tmp_path,
        "peer-stalled",
        REPO_ROOT,
        [
            {"type": "assistant", "timestamp": last_real.isoformat().replace("+00:00", "Z")},
            {"type": "last-prompt"},
            {"type": "ai-title"},
            {"type": "cost-state"},
        ],
        mtime_epoch=last_real.timestamp() + 420.0,
    )

    epoch, trusted = read_pass.transcript_activity_epoch("peer-stalled", REPO_ROOT)

    assert trusted is True
    assert epoch == last_real.timestamp()


def test_activity_epoch_falls_back_to_mtime_untrusted_when_nothing_is_timestamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_transcript_root(monkeypatch, tmp_path)
    _write_clock_transcript(
        tmp_path, "peer-no-stamps", REPO_ROOT, [{"type": "cost-state"}], mtime_epoch=1000.0
    )

    epoch, trusted = read_pass.transcript_activity_epoch("peer-no-stamps", REPO_ROOT)

    assert trusted is False
    assert epoch == 1000.0


def test_activity_epoch_is_none_when_the_transcript_is_absent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transcript_root(monkeypatch, tmp_path)
    assert read_pass.transcript_activity_epoch("peer-missing", REPO_ROOT) == (None, False)


def test_moved_since_is_not_answered_from_an_untrusted_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transcript_root(monkeypatch, tmp_path)
    stamp = datetime(2026, 8, 31, 15, 0, 0, tzinfo=timezone.utc)
    _write_clock_transcript(
        tmp_path,
        "peer-bookkeeping-only",
        REPO_ROOT,
        [{"type": "cost-state"}],
        mtime_epoch=stamp.timestamp() + 600.0,
    )

    assert read_pass._transcript_moved_since("peer-bookkeeping-only", REPO_ROOT, stamp) is None


def test_moved_since_still_answers_true_on_a_real_later_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transcript_root(monkeypatch, tmp_path)
    stamp = datetime(2026, 8, 31, 15, 0, 0, tzinfo=timezone.utc)
    later = (stamp + timedelta(seconds=90)).isoformat().replace("+00:00", "Z")
    _write_clock_transcript(
        tmp_path, "peer-really-moved", REPO_ROOT, [{"type": "assistant", "timestamp": later}]
    )

    assert read_pass._transcript_moved_since("peer-really-moved", REPO_ROOT, stamp) is True


def test_moved_since_answers_false_from_an_untrusted_clock_that_never_passed_the_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_transcript_root(monkeypatch, tmp_path)
    stamp = datetime(2026, 8, 31, 15, 0, 0, tzinfo=timezone.utc)
    _write_clock_transcript(
        tmp_path,
        "peer-still",
        REPO_ROOT,
        [{"type": "cost-state"}],
        mtime_epoch=stamp.timestamp() - 120.0,
    )

    assert read_pass._transcript_moved_since("peer-still", REPO_ROOT, stamp) is False


def test_classify_peer_threads_its_activity_epoch_onto_the_verdict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_transcript_root(monkeypatch, tmp_path)
    last_real = datetime(2026, 8, 31, 15, 40, 48, tzinfo=timezone.utc)
    _write_clock_transcript(
        tmp_path,
        "peer-threaded",
        REPO_ROOT,
        [
            {
                "type": "assistant",
                "timestamp": last_real.isoformat().replace("+00:00", "Z"),
                "message": {"stop_reason": "end_turn", "content": []},
            }
        ],
    )
    monkeypatch.setattr(read_pass, "read_receiver_state", lambda sid, root: None)

    verdict = read_pass.classify_peer(REPO_ROOT, _agent(session_id="peer-threaded"))

    assert verdict["activity_epoch"] == last_real.timestamp()


def test_the_projection_carries_the_peer_name_it_used_to_drop(monkeypatch: pytest.MonkeyPatch) -> None:
    row = types.SimpleNamespace(
        session_id="peer-1", status="idle", cwd=REPO_ROOT, name="agent-klabauter-65", role="em"
    )
    monkeypatch.setattr(read_pass.peer_roster, "build_roster", lambda **_: [row])

    projected = read_pass.fetch_live_agents(REPO_ROOT)

    assert projected == [
        {"sessionId": "peer-1", "status": "idle", "cwd": REPO_ROOT, "name": "agent-klabauter-65", "role": "em"}
    ]


def test_build_roster_is_exported_under_the_name_the_doctrine_plane_calls() -> None:
    assert callable(getattr(read_pass, "build_roster", None))


def test_the_candidate_shortlist_is_a_subset_of_the_full_roster(monkeypatch: pytest.MonkeyPatch) -> None:
    agents = [
        {"sessionId": "caller", "cwd": "/repo", "name": "self", "status": "busy"},
        {"sessionId": "peer-a", "cwd": "/repo", "name": "a", "status": "idle"},
        {"sessionId": "peer-b", "cwd": "/repo", "name": "b", "status": "busy"},
    ]
    full = read_pass.build_roster(
        "/repo", agents=agents, caller_session_id_value="caller"
    )
    shortlist = read_pass.build_candidate_roster(
        "/repo", agents=agents, caller_session_id_value="caller"
    )
    assert len(full) == 2
    full_ids = {v["session_id"] for v in full}
    assert {v["session_id"] for v in shortlist} <= full_ids


class TestIsAdmitted:

    def test_candidate_is_admitted(self) -> None:
        verdict = {"candidate": True, "unclassifiable": False, "contradicted": False}
        assert read_pass.is_admitted(verdict) is True

    def test_unclassifiable_is_admitted(self) -> None:
        verdict = {"candidate": False, "unclassifiable": True, "contradicted": False}
        assert read_pass.is_admitted(verdict) is True

    def test_contradicted_is_admitted(self) -> None:
        verdict = {"candidate": False, "unclassifiable": False, "contradicted": True}
        assert read_pass.is_admitted(verdict) is True

    def test_none_of_the_three_is_not_admitted(self) -> None:
        verdict = {"candidate": False, "unclassifiable": False, "contradicted": False}
        assert read_pass.is_admitted(verdict) is False

    def test_build_candidate_roster_calls_through_is_admitted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        agents = [{"sessionId": "peer-a", "cwd": "/repo", "status": "idle"}]
        monkeypatch.setattr(read_pass, "is_admitted", lambda verdict: True)
        admitted_all = read_pass.build_candidate_roster(
            "/repo", agents=agents, caller_session_id_value=None
        )
        monkeypatch.setattr(read_pass, "is_admitted", lambda verdict: False)
        admitted_none = read_pass.build_candidate_roster(
            "/repo", agents=agents, caller_session_id_value=None
        )
        assert len(admitted_all) == 1
        assert admitted_none == []


class TestFallbackStatusFallThroughNamesWhatItSaw:

    @pytest.mark.parametrize("status", [None, ""], ids=["none", "empty"])
    def test_absent_status_says_absent(self, status) -> None:
        state, reason = read_pass.classify_fallback_status(status, reduced_lines=[])
        assert (state, reason) == (read_pass.STATE_UNKNOWN, "status-absent")

    def test_unrecognized_status_names_the_value_it_could_not_map(self) -> None:
        state, reason = read_pass.classify_fallback_status("wedged", reduced_lines=[])
        assert state == read_pass.STATE_UNKNOWN
        assert reason == "unrecognized-status:wedged"

    def test_case_variant_of_a_known_status_is_not_silently_absent(self) -> None:
        state, reason = read_pass.classify_fallback_status("BUSY", reduced_lines=[])
        assert (state, reason) == (read_pass.STATE_UNKNOWN, "unrecognized-status:BUSY")

    def test_known_arms_are_untouched(self) -> None:
        assert read_pass.classify_fallback_status("busy", reduced_lines=[]) == (
            read_pass.STATE_PRODUCING,
            "status-busy",
        )


class TestShellIsAnExecutingStatus:

    def test_shell_classifies_as_producing_and_names_itself(self) -> None:
        assert read_pass.classify_fallback_status("shell", reduced_lines=[]) == (
            read_pass.STATE_PRODUCING,
            "status-shell",
        )

    def test_the_reason_still_distinguishes_which_executing_status_it_saw(self) -> None:
        _, busy = read_pass.classify_fallback_status("busy", reduced_lines=[])
        _, shell = read_pass.classify_fallback_status("shell", reduced_lines=[])
        assert busy != shell

    def test_an_unknown_status_is_still_unrecognized_not_swept_into_executing(self) -> None:
        assert read_pass.classify_fallback_status("wedged", reduced_lines=[]) == (
            read_pass.STATE_UNKNOWN,
            "unrecognized-status:wedged",
        )

    def test_a_live_shell_contradicts_a_stored_paused_verdict_as_busy_does(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            read_pass,
            "read_receiver_state",
            lambda session_id, repo_root: {
                "verdict": read_pass.STATE_PAUSED,
                "reason": "turn-ended",
                "stamped_at": "2026-09-02T20:00:00Z",
            },
        )
        verdicts = {
            status: read_pass.classify_peer(
                str(tmp_path),
                {"sessionId": "s1", "status": status, "cwd": str(tmp_path)},
                read_tail=lambda session_id, cwd: [],
            )
            for status in ("busy", "shell")
        }
        assert verdicts["shell"]["contradicted"] == verdicts["busy"]["contradicted"]
        assert verdicts["shell"]["candidate"] == verdicts["busy"]["candidate"]


def test_live_peers_refuses_unreadable_reads_drops_sandboxes_and_excluded_ids() -> None:
    agents = [
        {"sessionId": "a", "cwd": "/r"},
        {"sessionId": "b", "cwd": "/r"},
        {"sessionId": "c", "cwd": "/x/w-0123456789ab"},
    ]
    with mock.patch.object(read_pass, "fetch_live_agents", return_value=agents) as fetch:
        peers = read_pass.live_peers("/r", ["a", None])
    assert [p["sessionId"] for p in peers] == ["b"]
    assert fetch.call_args.kwargs["raise_on_failure"] is True
    assert fetch.call_args.kwargs["raise_on_empty_snapshot"] is True


def test_live_peers_drops_local_transport_faces() -> None:
    local = [
        _agent("peer-1", "busy"),
        _agent("peer-unimatrix-transport-x-41156", "idle"),
        {**_agent("t2"), "name": "unimatrix-transport-x-on-y"},
    ]
    peers = _live_peers({}, local_agents=local)
    assert [p["sessionId"] for p in peers] == ["peer-1"]
    assert not any("unimatrix-transport" in str(p) for p in peers)


def test_live_peers_with_sessions_filters_by_repo_and_never_builds_the_roster() -> None:
    rows = [
        {"session_id": "in", "name": "n", "cwd": REPO_ROOT, "status": "idle"},
        {"session_id": "out", "name": "n", "cwd": "/elsewhere", "status": "idle"},
        {"session_id": "peer-unimatrix-transport-x-1", "name": "n", "cwd": REPO_ROOT, "status": "idle"},
    ]
    with mock.patch.object(read_pass.peer_roster, "build_roster", side_effect=AssertionError), mock.patch.object(
        read_pass.box_registry, "local_box_id", return_value="boxA"
    ):
        scoped = read_pass.live_peers(REPO_ROOT, sessions=rows, include_remote=False)
        wide = read_pass.live_peers(REPO_ROOT, box_wide=True, sessions=rows, include_remote=False)
    assert [p["sessionId"] for p in scoped] == ["in"]
    assert [p["sessionId"] for p in wide] == ["in", "out"]
