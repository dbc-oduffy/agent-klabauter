from pathlib import Path

import pytest

from coordinator_core.group_em import roll_call, roll_call_document, roll_call_run

ID = "rc-run-1"
T0 = 1_800_000_000.0
DS = Path(__file__).resolve().parents[3] / "docs" / "design" / "roll-call-output" / "project" / "ds" / "cockpit"


def _goal():
    return {
        "goal_id": "g1", "target": "t", "measured_now": "m", "gap": "g", "next_lever": "n",
        "expected_gain": "e", "owner": "alpha", "eta": "2026-12-05",
    }


def _report():
    return {
        "goal": "g", "slice_evidence": "e", "remaining_distance": "d", "next_action": "n",
        "blocker_owner": "none", "pause_changed": "no",
    }


@pytest.fixture
def home(tmp_path):
    addressees = {
        "local": [
            {"session_id": "aaaa-1", "name": "alpha", "kind": "claude"},
            {"session_id": "bbbb-2", "name": "beta", "kind": "claude"},
        ],
        "far": [],
        "excluded": [],
    }
    roll_call.open_roll_call_once(ID, addressees, "ask", deadline_minutes=10, now=T0, home=tmp_path)
    roll_call_run.mark_started(ID, "turn-7", "gem-1", home=tmp_path, now=T0)
    return tmp_path


def _reply(home, key, phase, at):
    if phase == "checkin":
        roll_call.upsert_reply(ID, key, [_goal()], priority_goal_id="g1", now=at, home=home)
    else:
        roll_call.upsert_reply(ID, key, None, now=at, home=home, phase="scout", report=_report())


def _advance(home, **kw):
    return roll_call_run.advance(ID, home=home, ds_dir=DS, **kw)


def test_invocation_id_is_stable_per_turn_ref():
    first = roll_call_run.invocation_roll_call_id("turn-7")
    assert first == roll_call_run.invocation_roll_call_id(" turn-7 ")
    assert first != roll_call_run.invocation_roll_call_id("turn-8")
    roll_call.record_path(first)


def test_mark_started_keeps_the_first_invocation(home):
    again = roll_call_run.mark_started(ID, "turn-9", "gem-2", home=home, now=T0 + 5)
    assert again["pm_invocation"] == "turn-7" and again["stage"] == "collecting"


def test_collecting_waits_before_the_deadlines_with_gaps_in_coverage(home):
    _reply(home, "aaaa-1", "checkin", T0 + 60)
    out = _advance(home, now=T0 + 120)
    assert out["stage"] == "collecting" and out["waiting"] is True
    assert out["coverage"]["checkin"]["missing"] == ["beta"]
    assert out["coverage"]["scout"]["missing"] == ["alpha", "beta"]
    assert not roll_call_document.document_path(ID, home).exists()


def test_all_replied_advances_before_the_deadlines(home):
    for key in ("aaaa-1", "bbbb-2"):
        _reply(home, key, "checkin", T0 + 60)
        _reply(home, key, "scout", T0 + 70)
    assert _advance(home, now=T0 + 80)["stage"] == "rewrite_pending"


def test_deadlines_passing_assembles_one_brief_naming_the_scout_gap(home):
    for key in ("aaaa-1", "bbbb-2"):
        _reply(home, key, "checkin", T0 + 60)
    _reply(home, "aaaa-1", "scout", T0 + 70)
    out = _advance(home, now=T0 + 3600)
    assert out["stage"] == "rewrite_pending"
    rewrite = out["rewrite"]
    assert rewrite["agent_type"] == "coordinator:lean-reader"
    assert "- Scout missing: beta" in rewrite["brief_text"]
    assert "Check-in missing" not in rewrite["brief_text"]
    assert Path(rewrite["brief_path"]).read_text(encoding="utf-8") == rewrite["brief_text"]
    assert _advance(home, now=T0 + 7200)["rewrite"]["brief_text"] == rewrite["brief_text"]
    assert roll_call.load_record(ID, home)["run"]["stage"] == "rewrite_pending"


def test_exec_text_before_the_brief_is_refused_and_writes_nothing(home):
    out = _advance(home, exec_text="early", now=T0 + 1)
    assert out == {"ok": False, "reason": "rewrite_not_ready", "stage": "collecting"}
    assert not roll_call_document.exec_path(ID, home).exists()


def test_exec_text_completes_the_package_and_done_is_stable(home):
    _advance(home, now=T0 + 3600)
    assert _advance(home, exec_text="  ", now=T0 + 3601)["reason"] == "empty_exec_text"
    done = _advance(home, exec_text="## Achievements\n- shipped", now=T0 + 3602)
    assert done["stage"] == "done"
    index = Path(done["package_path"])
    assert index.name == "index.html" and index.is_file()
    assert Path(done["source"]["record"]).is_file() and Path(done["source"]["receipts"]).is_file()
    first = index.read_bytes()
    again = _advance(home, exec_text="a different rewrite", now=T0 + 9999)
    assert again["package_path"] == done["package_path"]
    assert index.read_bytes() == first
    assert roll_call_document.exec_path(ID, home).read_text(encoding="utf-8").startswith("## Achievements")


def test_unknown_and_unstarted_ids_are_typed(home, tmp_path):
    assert roll_call_run.advance("rc-none", home=home)["reason"] == "unknown_roll_call"
    roll_call.open_roll_call_once("rc-plain", {"local": [], "far": [], "excluded": []}, "ask", home=home)
    assert roll_call_run.advance("rc-plain", home=home)["reason"] == "not_a_started_roll_call"


def test_d6_replies_under_any_alias_count_once_and_coverage_is_per_box(tmp_path):
    addressees = {
        "local": [{"session_id": "aaaa-1", "name": "alpha", "unimatrix_address": "alpha"}],
        "far": [
            {"key": "uni-mini:sid-2", "box_id": "uni-mini", "name": "mini-em", "session_id": "sid-2",
             "unimatrix_address": "mini-em.uni-mini"},
            {"key": "uni-gipsy:sid-3", "box_id": "uni-gipsy", "name": "gipsy-em", "session_id": "sid-3",
             "unimatrix_address": "gipsy-em.uni-gipsy"},
        ],
        "excluded": [],
    }
    roll_call.open_roll_call_once("rc-d6", addressees, "ask", deadline_minutes=10, now=T0, home=tmp_path)
    roll_call_run.mark_started("rc-d6", "turn-d6", "gem-1", home=tmp_path, now=T0)
    for key in ("mini-em", "sid-2", "mini-em.uni-mini", "uni-mini:sid-2"):
        roll_call.upsert_reply("rc-d6", key, [_goal()], priority_goal_id="g1", now=T0 + 60, home=tmp_path)
    roll_call.upsert_reply("rc-d6", "alpha", [_goal()], priority_goal_id="g1", now=T0 + 61, home=tmp_path)
    record = roll_call.load_record("rc-d6", tmp_path)
    status = roll_call.status("rc-d6", tmp_path)
    assert len(status["phases"]["checkin"]["replied"]) == 5
    assert roll_call_run.coverage(status, record)["checkin"]["replied"] == 2
    assert roll_call_run.coverage(status, record)["checkin"]["missing"] == ["gipsy-em"]
    by_box = roll_call_run.box_coverage(record, status)
    assert {box: v["checkin"] for box, v in by_box.items()} == {
        "local": {"replied": 1, "total": 1},
        "uni-mini": {"replied": 1, "total": 1},
        "uni-gipsy": {"replied": 0, "total": 1},
    }
