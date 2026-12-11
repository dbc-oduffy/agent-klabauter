"""unimatrix-doctor names a ready Codex leg whose router pending queue stays undrained past the router's age bound."""
import importlib.util
import io
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
TURN_GAP_S = 596.2  # longest observed echo latency of an aged Codex id


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def doctor(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    (tmp_path / "settings" / "bin").mkdir(parents=True)
    return _load("unimatrix_doctor_codex_undrained", "unimatrix-doctor.py")


def _main(doctor, tmp_path, **kw):
    out = io.StringIO()
    al = doctor._load("unimatrix_autolink", "unimatrix-autolink.py")
    rc = doctor.main([], out=out, roster=al._roster(), autolink=al, authorized_keys=tmp_path / "authorized_keys",
                     self_names={"me"}, launchctl_list=lambda: "", relay_ps=lambda: "", environ={"PATH": ""},
                     agy_config_dir=tmp_path / "no-agy", is_admin=lambda: False, **kw)
    return rc, out.getvalue()


def _reply(ready, pending):
    return {"ok": True, "ready": ready, "codex_pending": pending}


def _entry(count, age):
    return {"pending": count, "oldest_age_s": age, "failed": []}


def test_a_ready_leg_with_pending_older_than_the_bound_is_a_problem_naming_the_leg(doctor, tmp_path):
    reply = _reply({"codex-a": True}, {"codex-a": _entry(2, 900.0)})
    rc, out = _main(doctor, tmp_path, router_list=lambda: reply, inflight_age_bound_s=120)
    assert rc == 1
    line = next(x for x in out.splitlines() if "codex-a" in x)
    assert line.startswith("problem: codex-a: ready Codex leg holds 2 pending") and "900.0s past the 120s bound" in line


def test_a_young_queue_an_empty_queue_and_an_unready_leg_are_not_flagged(doctor, tmp_path):
    reply = _reply({"young": True, "empty": True, "away": False},
                   {"young": _entry(3, 30.0), "empty": _entry(0, 0.0), "away": _entry(4, 9999.0)})
    problems, notes = doctor.codex_undrained_problems(
        {"router_list": lambda: reply, "inflight_age_bound_s": 120}, tmp_path)
    assert problems == [] and notes == []
    _, out = _main(doctor, tmp_path, router_list=lambda: reply, inflight_age_bound_s=120)
    assert "undrained" not in out


def test_ready_comes_from_the_reply_never_inferred_and_a_list_form_is_read(doctor, tmp_path):
    pending = {"codex-a": _entry(1, 500.0)}
    not_ready = doctor.codex_undrained_problems({"router_list": lambda: _reply({}, pending), "inflight_age_bound_s": 120}, tmp_path)
    as_list = doctor.codex_undrained_problems({"router_list": lambda: _reply(["codex-a"], pending), "inflight_age_bound_s": 120}, tmp_path)
    assert not_ready == ([], []) and len(as_list[0]) == 1


@pytest.mark.parametrize("reply", [{"ok": True, "ready": {}}, {"ok": False}, "garbage"])
def test_a_reply_without_a_pending_map_is_a_note_not_a_pass(doctor, tmp_path, reply):
    problems, notes = doctor.codex_undrained_problems({"router_list": lambda: reply}, tmp_path)
    assert problems == [] and len(notes) == 1 and "were not checked" in notes[0]
    rc, out = _main(doctor, tmp_path, router_list=lambda: reply)
    assert "info: router list reply carries no codex_pending map" in out


def test_an_unreachable_router_adds_a_note_and_is_not_a_clean_bill(doctor, tmp_path):
    def down():
        raise ConnectionRefusedError("no router")

    problems, notes = doctor.codex_undrained_problems({"router_list": down}, tmp_path)
    assert problems == [] and notes and "Codex pending queues were not checked" in notes[0] and "ConnectionRefusedError" in notes[0]
    _, out = _main(doctor, tmp_path, router_list=down)
    assert "info: router list unreadable" in out


def test_with_no_router_lease_the_live_read_is_skipped_with_a_note(doctor, tmp_path):
    al = doctor._load("unimatrix_autolink", "unimatrix-autolink.py")
    problems, notes = doctor.codex_undrained_problems({"autolink": al}, tmp_path)
    assert problems == [] and len(notes) == 1 and "no router holds this box's lease" in notes[0]


def test_a_queue_waiting_a_normal_codex_turn_gap_is_not_undrained_but_past_the_sized_bound_is(doctor, tmp_path):
    router = _load("unimatrix_peer_router_doctor_bound", "unimatrix-peer-router.py")
    bound = router.INFLIGHT_AGE_BOUND_S
    assert bound > TURN_GAP_S
    within = _reply({"codex-a": True}, {"codex-a": _entry(1, TURN_GAP_S)})
    past = _reply({"codex-a": True}, {"codex-a": _entry(1, bound + 1.0)})
    assert doctor.codex_undrained_problems({"router_list": lambda: within}, tmp_path) == ([], [])
    problems, _ = doctor.codex_undrained_problems({"router_list": lambda: past}, tmp_path)
    assert len(problems) == 1 and "codex-a" in problems[0] and f"{bound}s bound" in problems[0]


def test_an_aged_out_unechoed_id_keeps_the_ready_leg_flagged_after_pending_drains(doctor, tmp_path):
    router = _load("unimatrix_peer_router_doctor_aged", "unimatrix-peer-router.py")
    aged = {"pending": 0, "oldest_age_s": 0.0, "failed": [], "outcomes": {"id-1": router.AGED_OUTCOME}}
    echoed = {"pending": 0, "oldest_age_s": 0.0, "failed": [], "outcomes": {"id-1": router.LATE_OUTCOME}}
    problems, _ = doctor.codex_undrained_problems({"router_list": lambda: _reply({"codex-a": True}, {"codex-a": aged})}, tmp_path)
    assert len(problems) == 1 and "codex-a" in problems[0] and "id-1" in problems[0]
    assert doctor.codex_undrained_problems({"router_list": lambda: _reply({"codex-a": True}, {"codex-a": echoed})}, tmp_path) == ([], [])
    not_ready = {"router_list": lambda: _reply({"codex-a": False}, {"codex-a": aged})}
    assert doctor.codex_undrained_problems(not_ready, tmp_path) == ([], [])


def _sending(ids, age=12.4):
    return {"pending": 0, "oldest_age_s": 0.0, "failed": [], "aged_while_sending": {"ids": ids, "last_send_age_s": age}}


def test_a_peer_whose_holds_aged_out_while_it_was_sending_is_named_with_ids_and_remedy(doctor, tmp_path):
    reply = _reply({"codex-a": True}, {"codex-a": _sending(["id-1", "id-2"])})
    problems, notes = doctor.codex_undrained_problems({"router_list": lambda: reply}, tmp_path)
    assert notes == [] and len(problems) == 1
    line = problems[0]
    assert line.startswith("codex-a: Codex peer aged out 2 held message(s) (id-1, id-2) while it was sending (last send 12s ago)")
    assert "unimatrix-send.py --resend <id>" in line and "restart the router if the hand-on-send footer is missing" in line
    rc, out = _main(doctor, tmp_path, router_list=lambda: reply)
    assert rc == 1 and "problem: codex-a: Codex peer aged out 2 held message(s)" in out


def test_aged_while_sending_is_flagged_even_when_the_leg_is_not_ready_and_is_not_double_reported(doctor, tmp_path):
    router = _load("unimatrix_peer_router_doctor_sending", "unimatrix-peer-router.py")
    entry = {**_sending(["id-1"]), "outcomes": {"id-1": router.AGED_OUTCOME}}
    for ready in ({"codex-a": False}, {}, {"codex-a": True}):
        problems, _ = doctor.codex_undrained_problems({"router_list": lambda r=ready: _reply(r, {"codex-a": entry})}, tmp_path)
        assert len(problems) == 1 and "while it was sending" in problems[0]


def test_an_empty_or_absent_aged_while_sending_adds_no_sending_line(doctor, tmp_path):
    for entry in (_entry(0, 0.0), _sending([]), {**_entry(0, 0.0), "aged_while_sending": None}):
        problems, notes = doctor.codex_undrained_problems(
            {"router_list": lambda e=entry: _reply({"codex-a": True}, {"codex-a": e})}, tmp_path)
        assert (problems, notes) == ([], [])
