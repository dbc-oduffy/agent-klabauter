"""notice.advisory_text names a session's startable minted run once per turn, again on a later turn until started, without scanning the record root."""

from __future__ import annotations

import os

from coordinator_core.ask_spool import minted_shells, notice
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at

_SID = "sess-each-turn"


def _mint(root, run_id, stage="minted"):
    rec = record_dir(root, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    write_run_stage_at(rec, stage, session_id=_SID)


def test_a_run_is_named_once_per_turn_and_again_next_turn_until_it_leaves_minted(tmp_path):
    _mint(tmp_path, "ask-aaa")
    assert notice.append_unstarted_notice(str(tmp_path), _SID, "ask-aaa")

    first = notice.advisory_text(str(tmp_path), _SID, "turn-1")
    second = notice.advisory_text(str(tmp_path), _SID, "turn-1")
    third = notice.advisory_text(str(tmp_path), _SID, "turn-2")
    fourth = notice.advisory_text(str(tmp_path), _SID, "turn-2")
    fifth = notice.advisory_text(str(tmp_path), _SID, "turn-3")

    assert first.count("ask-aaa") == 1
    assert second == "" and fourth == ""
    assert third.count("is minted, not started") == 1 and "dispatch.minted_run" in third
    assert "ask-aaa" in fifth

    _mint(tmp_path, "ask-aaa", stage="staged")
    assert notice.advisory_text(str(tmp_path), _SID, "turn-4") == ""
    assert not os.path.exists(notice._pending_start_path(str(tmp_path), _SID))
    assert notice.advisory_text(str(tmp_path), _SID, "turn-5") == ""


def test_without_a_turn_id_calls_in_one_window_name_the_run_once(tmp_path):
    _mint(tmp_path, "ask-fallback")
    notice.append_unstarted_notice(str(tmp_path), _SID, "ask-fallback")

    texts = [notice.advisory_text(str(tmp_path), _SID) for _ in range(3)]

    assert sum("ask-fallback" in t for t in texts) == 1


def test_other_sessions_run_is_never_named(tmp_path):
    rec = record_dir(tmp_path, "ask-theirs")
    rec.mkdir(parents=True)
    write_run_stage_at(rec, "minted", session_id="sess-other")
    os.makedirs(notice.notices_dir(str(tmp_path)), exist_ok=True)
    with open(notice._pending_start_path(str(tmp_path), _SID), "w", encoding="utf-8") as fh:
        fh.write('["ask-theirs"]')

    assert "ask-theirs" not in notice.advisory_text(str(tmp_path), _SID, "turn-1")


def test_no_pending_set_means_no_scan_of_the_record_root(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("shells scanned the record root")

    monkeypatch.setattr(minted_shells, "shells", boom)
    monkeypatch.setattr(minted_shells, "startable", boom)
    _mint(tmp_path, "ask-bbb")
    assert notice.advisory_text(str(tmp_path), _SID, "turn-1") == ""

    notice.append_unstarted_notice(str(tmp_path), _SID, "ask-bbb")
    assert "ask-bbb" in notice.advisory_text(str(tmp_path), _SID, "turn-1")
    assert "ask-bbb" in notice.advisory_text(str(tmp_path), _SID, "turn-2")


def test_surface_is_capped_with_a_more_suffix(tmp_path):
    ids = ["ask-c%d" % i for i in range(notice.STARTABLE_SURFACE_MAX + 2)]
    for run_id in ids:
        _mint(tmp_path, run_id)
        notice.append_unstarted_notice(str(tmp_path), _SID, run_id)
    notice.advisory_text(str(tmp_path), _SID, "turn-1")

    text = notice.advisory_text(str(tmp_path), _SID, "turn-2")

    assert sum(1 for r in ids if r in text) == notice.STARTABLE_SURFACE_MAX
    assert "+2 more" in text


def test_unsafe_session_id_surfaces_nothing(tmp_path):
    assert notice.advisory_text(str(tmp_path), "bad/sid", "turn-1") == ""
    assert notice.advisory_text(None, _SID, "turn-1") == ""


def test_live_postuse_op_names_the_start_call_once_per_turn(tmp_path):
    from coordinator_core.hooks import postuse_advisory_dispatch as pad

    _mint(tmp_path, "ask-live")
    notice.append_unstarted_notice(str(tmp_path), _SID, "ask-live")

    first = pad._ask_spool_notice_sync(_SID, tmp_path, turn_id="p1")
    second = pad._ask_spool_notice_sync(_SID, tmp_path, turn_id="p1")
    later = pad._ask_spool_notice_sync(_SID, tmp_path, turn_id="p2")

    assert first.count("is minted, not started") == 1
    assert second == ""
    assert later.count("is minted, not started") == 1 and "dispatch.minted_run" in later
    _mint(tmp_path, "ask-live", stage="staged")
    assert "ask-live" not in pad._ask_spool_notice_sync(_SID, tmp_path, turn_id="p3")
