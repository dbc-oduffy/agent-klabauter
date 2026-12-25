"""Veneer tests for groupem.roll_call / roll_call_reply / roll_call_status."""

from __future__ import annotations

import pytest

from coordinator_core import ipc
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.group_em import gem_home, roll_call, roll_call_deliver
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.op_scopes import OP_KEY_SCOPE
from coordinator_core.ops import _registry_map
from coordinator_core.ops import group_em_roll_call as ops

OPS = ("groupem.roll_call", "groupem.roll_call_reply", "groupem.roll_call_status")
FAR = [{"key": "b1:s1", "box_id": "b1", "name": "far-em"}]
LOCAL = [{"session_id": "sid-1", "name": "local-em"}]
GEM_SID = "gem-holder-sid"


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setattr(gem_home, "resolve_home", lambda: tmp_path)
    monkeypatch.setattr(
        roll_call,
        "resolve_addressees",
        lambda *a, **k: {"local": list(LOCAL), "far": list(FAR), "excluded": [{"key": "peer-codex-1", "reason": "codex_mirror"}]},
    )
    from coordinator_core.group_em import box_registry

    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "boxa")
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [])
    monkeypatch.setattr(gem_home, "gem_holder", lambda: {"session_id": GEM_SID, "live": True})
    monkeypatch.setenv("COORDINATOR_SESSION_ID", GEM_SID)
    from coordinator_core.group_em import member_box

    monkeypatch.setattr(member_box, "member_for_issuer", lambda *a, **k: None)
    monkeypatch.setattr(member_box, "member_box_id", lambda *a, **k: None)
    monkeypatch.setattr(
        member_box, "resolve_member_box", lambda *a, **k: {"ok": False, "reason": member_box.BOX_UNKNOWN}
    )
    launches = []
    monkeypatch.setattr(
        roll_call_deliver, "launch", lambda path, **k: launches.append(path) or {"launched": True, "pid": 7}
    )
    return launches


def test_registration_surfaces_agree():
    for op in OPS:
        assert _registry_map.OP_MODULE_MAP[op] == "coordinator_core.ops.group_em_roll_call"
        assert OP_KEY_SCOPE[op] == "none"
        assert ipc._REGISTRY.get(op) is not None
    assert OP_CLASSIFICATION["groupem.roll_call"] is OpClass.MUTATING
    assert OP_CLASSIFICATION["groupem.roll_call_reply"] is OpClass.MUTATING
    assert OP_CLASSIFICATION["groupem.roll_call_status"] is OpClass.COMPUTE_ONLY


def test_dry_run_writes_record_and_launches_nothing(home, tmp_path):
    out = ops._groupem_roll_call({"dry_run": True})
    assert out["local"] == LOCAL and out["far"] == FAR
    assert out["excluded"] == [{"key": "peer-codex-1", "reason": "codex_mirror"}]
    assert out["delivery"] == {"launched": False, "reason": "dry_run"}
    assert home == []
    assert (tmp_path / "roll-call" / (out["roll_call_id"] + ".json")).is_file()
    assert out["record_path"].endswith(out["roll_call_id"] + ".json")


def test_non_holder_caller_is_refused_and_writes_no_record_and_launches_nothing(home, tmp_path):
    out = ops._groupem_roll_call({"caller_session_id": "someone-else", "roll_call_id": "rc-nope"})
    assert out == {"ok": False, "reason": "not_group_em"}
    assert home == []
    assert not (tmp_path / "roll-call" / "rc-nope.json").exists()


def test_no_live_holder_is_refused(home, monkeypatch):
    monkeypatch.setattr(gem_home, "gem_holder", lambda: None)
    out = ops._groupem_roll_call({"caller_session_id": GEM_SID})
    assert out == {"ok": False, "reason": "not_group_em"}
    assert home == []


def test_holder_opens_the_record_with_one_holder_lookup_and_a_scout_deadline(home, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(
        gem_home, "gem_holder", lambda: calls.append(1) or {"session_id": GEM_SID, "live": True}
    )
    out = ops._groupem_roll_call(
        {"caller_session_id": GEM_SID, "roll_call_id": "rc-ok", "deadline_minutes": 10, "scout_deadline_minutes": 30}
    )
    assert out["delivery"] == {"launched": True, "pid": 7} and len(home) == 1
    assert len(calls) == 1
    deadlines = roll_call.load_record("rc-ok")["deadlines"]
    assert deadlines["scout"] - deadlines["checkin"] == pytest.approx(20 * 60)


def test_live_call_launches_one_worker_on_the_record(home, tmp_path):
    out = ops._groupem_roll_call({"note": "hi", "deadline_minutes": 5})
    assert out["delivery"] == {"launched": True, "pid": 7}
    assert home == [tmp_path / "roll-call" / (out["roll_call_id"] + ".json")]
    assert "hi" in out["text"]


def test_local_only_addressees_still_launch_the_worker(home, monkeypatch):
    monkeypatch.setattr(
        roll_call, "resolve_addressees", lambda *a, **k: {"local": list(LOCAL), "far": [], "excluded": []}
    )
    out = ops._groupem_roll_call({})
    assert out["delivery"] == {"launched": True, "pid": 7} and len(home) == 1


def test_no_addressees_launches_nothing(home, monkeypatch):
    monkeypatch.setattr(
        roll_call, "resolve_addressees", lambda *a, **k: {"local": [], "far": [], "excluded": []}
    )
    out = ops._groupem_roll_call({})
    assert out["delivery"] == {"launched": False, "reason": "no_addressees"} and home == []


def test_existing_id_is_not_relaunched(home):
    first = ops._groupem_roll_call({"roll_call_id": "rc-a"})
    again = ops._groupem_roll_call({"roll_call_id": "rc-a"})
    assert len(home) == 1
    assert again["delivery"]["reason"] == "existing_roll_call"
    assert again["far"] == first["far"]


def test_bad_params_are_caller_errors(home):
    for bad in ({"roll_call_id": "../x"}, {"deadline_minutes": 0}, {"deadline_minutes": True}, {"note": ""}):
        with pytest.raises(CallerFacingValidationError):
            ops._groupem_roll_call(bad)
    with pytest.raises(CallerFacingValidationError):
        ops._groupem_roll_call_reply({"session_key": "k"})
    with pytest.raises(CallerFacingValidationError):
        ops._groupem_roll_call_status({})


def _goal(**over):
    goal = {
        "goal_id": "G1", "target": "p95 < 500ms", "measured_now": "420ms", "gap": "none",
        "next_lever": "cache roster", "expected_gain": "-80ms", "owner": "agent-klabauter-0e", "eta": "2026-12-01",
    }
    goal.update(over)
    return goal


def _reply(rc, key="sid-1", goals=None, **kw):
    return ops._groupem_roll_call_reply(
        {
            "roll_call_id": rc, "session_key": key, "goals": [_goal()] if goals is None else goals,
            "priority_goal_id": "G1", **kw,
        }
    )


def test_reply_twice_leaves_one_reply_and_status_lists_missing(home):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    assert _reply(rc)["result"] == "stored"
    assert _reply(rc)["result"] == "unchanged"
    status = ops._groupem_roll_call_status({"roll_call_id": rc})
    assert status["replied"] == ["sid-1"]
    assert [g["goal_id"] for g in status["goals"]] == ["G1"]
    assert [m["key"] for m in status["missing"]] == ["b1:s1"]


def test_refused_reply_returns_typed_envelope_and_stores_nothing(home, tmp_path):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    out = _reply(
        rc,
        goals=[
            _goal(eta="TBD"),
            _goal(goal_id="G2", gap=""),
            _goal(goal_id="G3", blocked_on={"what": "review", "owner": "doe", "date": "soon"}),
        ],
        activity="done: x",
    )
    assert out["ok"] is False and out["error"] == "RollCallReplyRefused"
    assert out["roll_call_id"] == rc and out["session_key"] == "sid-1"
    pairs = {(r["goal_id"], r["field"]) for r in out["refusals"]}
    assert {("G1", "eta"), ("G2", "gap"), ("G3", "blocked_on.date")} <= pairs
    status = ops._groupem_roll_call_status({"roll_call_id": rc})
    assert status["replied"] == [] and status["goals"] == []
    assert not (tmp_path / "roll-call" / (rc + ".log.jsonl")).exists()


def test_activity_goes_to_the_log_never_the_brief(home, tmp_path):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    assert _reply(rc, activity="did the thing")["result"] == "stored"
    log = (tmp_path / "roll-call" / (rc + ".log.jsonl")).read_text(encoding="utf-8")
    assert "did the thing" in log
    assert "did the thing" not in str(ops._groupem_roll_call_status({"roll_call_id": rc}))
    assert "did the thing" not in (tmp_path / "roll-call" / (rc + ".json")).read_text(encoding="utf-8")


def test_priority_goal_is_required_and_marked(home):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    for bad in (None, "G9"):
        out = _reply(rc, priority_goal_id=bad)
        assert out["ok"] is False and out["error"] == "RollCallReplyRefused"
        assert {(r["goal_id"], r["field"]) for r in out["refusals"]} == {(None, "priority_goal_id")}
    assert _reply(rc)["result"] == "stored"
    goals = ops._groupem_roll_call_status({"roll_call_id": rc})["goals"]
    assert [g["priority"] for g in goals] == [True]


def test_late_reply_is_stamped(home, monkeypatch):
    rc = ops._groupem_roll_call({"dry_run": True, "deadline_minutes": 1})["roll_call_id"]
    monkeypatch.setattr(roll_call.time, "time", lambda: 1e12)
    assert _reply(rc)["late"] is True


@pytest.fixture
def boxes(monkeypatch):
    from coordinator_core.group_em import box_registry, box_transport

    sent: list = []
    monkeypatch.setattr(box_registry, "local_box_id", lambda home=None: "boxa")
    monkeypatch.setattr(
        box_registry, "read_boxes", lambda directory=None: [{"box_id": "boxa"}, {"box_id": "boxz"}]
    )

    def invoke(box, op, params, runner=None, *, timeout):
        sent.append((box["box_id"], op, params))
        return {"ok": True, "reply": {"ok": True, "result": "stored", "late": False}}

    monkeypatch.setattr(box_transport, "invoke_remote", invoke)
    return sent


def test_reply_naming_another_box_is_forwarded_there_without_origin_box(home, boxes):
    out = _reply("rc-1", key="b1:s1", origin_box="boxz")
    assert out == {"ok": True, "result": "stored", "late": False}
    ((box_id, op, params),) = boxes
    assert (box_id, op) == ("boxz", "groupem.roll_call_reply")
    assert "origin_box" not in params and params["session_key"] == "b1:s1"
    assert params["forwarded_by"] == "boxa"


def test_origin_token_naming_id_and_label_routes_to_the_box_registered_under_the_label(home, boxes, monkeypatch):
    # rc-pm-59623e2660cb: the issuing box id (box-1301cee8) was unknown on the Mac, which knows it as `machine-a`.
    from coordinator_core.group_em import box_registry

    monkeypatch.setattr(
        box_registry, "read_boxes",
        lambda directory=None: [{"box_id": "boxa"}, {"box_id": "mac-side-name", "transport": {"host": "Machine-a-lan"}}],
    )
    out = _reply("rc-1", key="b1:s1", origin_box="box-1301cee8,machine-a")
    assert out == {"ok": True, "result": "stored", "late": False}
    ((box_id, op, params),) = boxes
    assert box_id == "mac-side-name" and "origin_box" not in params


def test_the_roll_call_ask_pins_the_box_id_and_its_label(home, monkeypatch):
    from coordinator_core.session import peer_roster

    monkeypatch.setattr(peer_roster, "_local_box", lambda: "machine-a")
    out = ops._groupem_roll_call({"dry_run": True})
    assert "origin_box: pass boxa,machine-a verbatim" in out["text"]


def test_reply_naming_this_box_or_no_box_upserts_locally(home, boxes):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    assert _reply(rc, origin_box="BOXA")["result"] == "stored"
    assert _reply(rc, key="other")["result"] == "stored"
    assert boxes == []


def test_reply_without_origin_box_and_without_a_local_record_is_forwarded_to_the_minting_box(home, boxes):
    out = _reply("rc-far", key="b1:s1")
    assert out == {"ok": True, "result": "stored", "late": False}
    ((box_id, op, params),) = boxes
    assert (box_id, op) == ("boxz", "groupem.roll_call_reply")
    assert params["forwarded_by"] == "boxa" and params["session_key"] == "b1:s1"


def test_reply_without_origin_box_is_stored_locally_when_no_box_has_the_record(home, boxes, monkeypatch):
    from coordinator_core.group_em import box_transport

    monkeypatch.setattr(
        box_transport,
        "invoke_remote",
        lambda *a, **k: {"ok": True, "reply": {"ok": False, "reason": "unknown_roll_call"}},
    )
    out = _reply("rc-none")
    assert out["ok"] is False and out["result"] == "stored" and out["stored_locally"] is True
    assert out["forward_reason"] == out["reason"] == "forward_no_box_had_the_roll_call"
    assert "Stored on this box only. The issuing box (unknown) has not received it" in out["message"]
    assert "sid-1" in roll_call.load_record("rc-none")["replies"]


def test_reply_with_a_local_record_never_probes_other_boxes(home, boxes):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    assert _reply(rc)["result"] == "stored"
    assert boxes == []


def test_a_forwarded_leg_never_probes_further(home, boxes):
    assert _reply("rc-none", key="b1:s1", forwarded_by="boxz") == {"ok": False, "reason": "unknown_roll_call"}
    assert boxes == []


def test_stored_reply_carries_the_minting_box_and_the_forwarding_box(home, boxes):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    assert _reply(rc, key="b1:s1", forwarded_by="boxz")["result"] == "stored"
    assert _reply(rc)["result"] == "stored"
    replies = roll_call.load_record(rc)["replies"]
    far, own = replies["b1:s1"]["checkin"], replies["sid-1"]["checkin"]
    assert far["origin_box"] == "boxa" and far["forwarded_by"] == "boxz"
    assert own["origin_box"] == "boxa" and "forwarded_by" not in own


def test_unregistered_origin_box_is_stored_locally_with_origin_kept_and_no_send(home, boxes):
    out = _reply("rc-1", origin_box="nowhere")
    assert out["ok"] is False and out["result"] == "stored" and out["stored_locally"] is True
    assert out["forward_reason"] == "forward_unknown_origin_box"
    assert out["message"].startswith("Stored on this box only. The issuing box (nowhere) has not received it: ")
    assert roll_call.load_record("rc-1")["replies"]["sid-1"]["checkin"]["origin_box"] == "nowhere"
    assert boxes == []


def test_forward_failure_is_a_reason_not_a_raise(home, boxes, monkeypatch):
    from coordinator_core.group_em import box_transport

    monkeypatch.setattr(
        box_transport, "invoke_remote", lambda *a, **k: {"ok": False, "state": "unknown", "reason": "ssh_timeout"}
    )
    out = _reply("rc-1", origin_box="boxz")
    assert out["ok"] is False and out["stored_locally"] is True
    assert out["forward_reason"] == "forward_failed:ssh_timeout"
    monkeypatch.setattr(
        box_transport, "invoke_remote", lambda *a, **k: {"ok": False, "state": "unknown", "reason": "not_ssh_transport"}
    )
    assert _reply("rc-2", origin_box="boxz")["forward_reason"] == "forward_unsupported_transport"


def _registered_far_box(monkeypatch):
    from coordinator_core.group_em import box_registry

    row = {"box_id": "boxz", "transport": {"kind": "ssh", "host": "boxz", "invoke": "/old/coordinator-invoke"}}
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [{"box_id": "boxa"}, row])


def test_a_stale_registry_row_falls_back_to_the_verified_member_route(home, boxes, monkeypatch):
    # rc-pm-4ccfe73d0422: the row for `machine-a` named a removed settings folder and the wrong login shell.
    from coordinator_core.group_em import box_transport

    _registered_far_box(monkeypatch)
    relayed = []
    monkeypatch.setattr(
        box_transport, "invoke_remote", lambda *a, **k: {"ok": False, "state": "unknown", "reason": "ssh_exit_1"}
    )
    monkeypatch.setattr(ops, "_member_route", lambda names: ({"box_id": "machine-a", "transport": {"relay_key": "k"}}, ""))
    monkeypatch.setattr(
        box_transport, "relay_roll_call_reply",
        lambda box, params, **k: relayed.append((box["box_id"], params["session_key"]))
        or {"ok": True, "reply": {"ok": True, "result": "stored", "late": False}},
    )
    assert _reply("rc-1", key="b1:s1", origin_box="boxz") == {"ok": True, "result": "stored", "late": False}
    assert relayed == [("machine-a", "b1:s1")]


def test_a_registry_row_that_answers_is_never_sent_a_second_way(home, boxes, monkeypatch):
    from coordinator_core.group_em import box_transport

    _registered_far_box(monkeypatch)
    monkeypatch.setattr(
        box_transport, "invoke_remote", lambda *a, **k: {"ok": True, "reply": {"ok": False, "reason": "not_an_addressee"}}
    )
    monkeypatch.setattr(ops, "_member_route", lambda names: pytest.fail("a judged reply needs no second route"))
    assert _reply("rc-1", origin_box="boxz") == {"ok": False, "reason": "not_an_addressee"}


@pytest.mark.parametrize("listed, used, skipped", [
    ({"boxz"}, "boxz", ["box-0ld"]), (set(), "box-0ld", None), ({"box-0ld", "boxz"}, "box-0ld", None),
])
def test_a_row_the_member_list_names_goes_before_an_unlisted_one_for_the_same_host(
    home, boxes, monkeypatch, listed, used, skipped
):
    from coordinator_core.group_em import box_registry, box_transport, member_box

    rows = [{"box_id": i, "transport": {"kind": "ssh", "host": "boxz", "invoke": "/i"}} for i in ("box-0ld", "boxz")]
    monkeypatch.setattr(box_registry, "read_boxes", lambda directory=None: [{"box_id": "boxa"}, *rows])
    monkeypatch.setattr(member_box, "listed_ids", lambda *a, **k: listed)
    sent = []
    monkeypatch.setattr(
        box_transport, "invoke_remote",
        lambda box, *a, **k: sent.append(box["box_id"]) or {"ok": True, "reply": {"ok": True, "result": "stored"}},
    )
    out = _reply("rc-1", key="b1:s1", origin_box="boxz")
    assert sent == [used] and out["ok"] is True and out.get("registry_rows_skipped") == skipped


def test_a_failed_forward_carries_the_far_sides_error_text(home, boxes, monkeypatch):
    from coordinator_core.group_em import box_transport

    _registered_far_box(monkeypatch)
    stderr = "\x1b[31;1mcoordinator-invoke.exe:\x1b[0m\n  cannot find the path specified.\n"
    monkeypatch.setattr(
        box_transport, "invoke_remote",
        lambda *a, **k: {"ok": False, "state": "unknown", "reason": "ssh_exit_1", "stderr": stderr},
    )
    monkeypatch.setattr(ops, "_member_route", lambda names: (None, ""))
    out = _reply("rc-1", origin_box="boxz")
    assert out["forward_reason"] == "forward_failed:ssh_exit_1" and out["stored_locally"] is True
    assert out["forward_error"] == "coordinator-invoke.exe: cannot find the path specified."
    assert out["forward_error"] in out["message"]


def test_forward_with_no_invoke_path_stores_the_reply_locally(home, boxes, monkeypatch):
    from coordinator_core.group_em import box_transport

    monkeypatch.setattr(
        box_transport, "invoke_remote", lambda *a, **k: {"ok": False, "state": "unknown", "reason": "no_invoke_path"}
    )
    out = _reply("rc-far", key="b1:s1", origin_box="boxz")
    assert out["result"] == "stored" and out["forward_reason"] == "forward_failed:no_invoke_path"
    assert roll_call.load_record("rc-far")["replies"]["b1:s1"]["checkin"]["goals"][0]["goal_id"] == "G1"


def test_session_key_defaults_to_the_callers_own_session(home, boxes, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "my-sid")
    rc = ops._groupem_roll_call({"dry_run": True, "caller_session_id": GEM_SID})["roll_call_id"]
    out = ops._groupem_roll_call_reply({"roll_call_id": rc, "eta": "2026-12-01"})
    assert out["result"] == "stored"
    assert ops._groupem_roll_call_status({"roll_call_id": rc})["replied"] == ["my-sid"]
    monkeypatch.delenv("COORDINATOR_SESSION_ID")
    for var in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(CallerFacingValidationError):
        ops._groupem_roll_call_reply({"roll_call_id": rc, "eta": "2026-12-01"})


def test_defaulted_key_for_an_unknown_roll_call_travels_box_qualified(home, boxes, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "my-sid")
    out = ops._groupem_roll_call_reply({"roll_call_id": "rc-far", "eta": "2026-12-01"})
    assert out == {"ok": True, "result": "stored", "late": False}
    ((box_id, op, params),) = boxes
    assert (box_id, op) == ("boxz", "groupem.roll_call_reply")
    assert params["session_key"] == "boxa:my-sid" and params["forwarded_by"] == "boxa"


def test_minimal_reply_without_goals_is_stored_and_shown(home, boxes):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    jobs = [{"id": "j1", "pid": 42, "cores": 2, "hard_stop": "2026-11-28T00:00:00Z"}]
    out = ops._groupem_roll_call_reply(
        {"roll_call_id": rc, "session_key": "sid-1", "jobs": jobs, "queued": ["plan-x"], "eta": "2026-11-28"}
    )
    assert out["result"] == "stored"
    status = ops._groupem_roll_call_status({"roll_call_id": rc})
    assert status["replied"] == ["sid-1"] and status["goals"] == []
    assert status["reports"] == [
        {"session_key": "sid-1", "late": False, "jobs": jobs, "queued": ["plan-x"], "eta": "2026-11-28"}
    ]
    again = ops._groupem_roll_call_reply(
        {"roll_call_id": rc, "session_key": "sid-1", "jobs": jobs, "queued": ["plan-x"], "eta": "2026-11-28"}
    )
    assert again["result"] == "unchanged"


def test_empty_reply_and_malformed_extras_are_refused(home, boxes):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    out = ops._groupem_roll_call_reply({"roll_call_id": rc, "session_key": "sid-1"})
    assert out["error"] == "RollCallReplyRefused"
    assert {(r["field"], r["reason"]) for r in out["refusals"]} == {("reply", "missing")}
    bad = ops._groupem_roll_call_reply({"roll_call_id": rc, "session_key": "sid-1", "jobs": "x"})
    assert {(r["field"], r["reason"]) for r in bad["refusals"]} == {("jobs", "not_a_list")}
    assert ops._groupem_roll_call_status({"roll_call_id": rc})["replied"] == []


def test_goals_still_refuse_when_supplied_incomplete(home, boxes):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    out = _reply(rc, goals=[_goal(gap="")], eta="2026-12-01")
    assert out["error"] == "RollCallReplyRefused"


def test_forwarded_reply_lands_only_for_a_far_addressee(home, boxes):
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    refused = _reply(rc, key="sid-1", forwarded_by="boxz")
    assert refused == {"ok": False, "reason": "not_an_addressee"}
    assert ops._groupem_roll_call_status({"roll_call_id": rc})["replied"] == []
    assert _reply(rc, key="b1:s1", forwarded_by="boxz")["result"] == "stored"
    assert ops._groupem_roll_call_status({"roll_call_id": rc})["replied"] == ["b1:s1"]
    assert boxes == []


def test_forwarded_reply_for_an_unknown_roll_call_is_unknown_roll_call(home, boxes):
    assert _reply("rc-none", key="b1:s1", forwarded_by="boxz") == {"ok": False, "reason": "unknown_roll_call"}


@pytest.fixture
def member_route(home, monkeypatch):
    """Empty registry; the verified membership lists machine-a, reached over a relay-key row."""
    from coordinator_core.group_em import box_registry, box_transport, member_box

    row = {"box_id": "machine-a", "transport": {"kind": "ssh", "host": "u@machine-a", "relay_key": "/k"}}
    resolved: list = []

    def resolve(token, *a, **k):
        resolved.append(token)
        if token.lower() == "machine-a":
            return {"ok": True, "box": row}
        return {"ok": False, "reason": member_box.BOX_UNKNOWN}

    monkeypatch.setattr(member_box, "resolve_member_box", resolve)
    sent: list = []
    state = {"reply": {"ok": True, "result": "stored", "late": False}, "busy": 0}

    def relay(box, params, runner=None, timeout=15.0):
        sent.append((box["box_id"], dict(params)))
        if state["busy"] > 0:
            state["busy"] -= 1
            return {"ok": False, "state": "unknown", "reason": "box_busy"}
        reply = state["reply"]
        return {"ok": True, "reply": reply(params) if callable(reply) else reply}

    monkeypatch.setattr(box_transport, "relay_roll_call_reply", relay)
    monkeypatch.setattr(
        box_transport, "invoke_remote", lambda *a, **k: pytest.fail("a relay row must not use invoke_remote")
    )
    monkeypatch.setattr(ops.time, "sleep", lambda s: None)
    assert box_registry.read_boxes() == []
    return type("Route", (), {"sent": sent, "state": state, "resolved": resolved, "row": row})


def test_unregistered_origin_with_a_membership_route_is_sent_over_the_relay(member_route):
    out = _reply("rc-1", key="boxa:sid-1", origin_box="box-1301cee8,machine-a")
    assert out == {"ok": True, "result": "stored", "late": False}
    ((box_id, params),) = member_route.sent
    assert box_id == "machine-a" and params["forwarded_by"] == "boxa" and "origin_box" not in params
    assert roll_call.load_record("rc-1") is None


def test_origin_with_no_route_is_stored_and_says_so(home, monkeypatch):
    from coordinator_core.group_em import member_box

    monkeypatch.setattr(
        member_box, "resolve_member_box", lambda *a, **k: {"ok": False, "reason": "membership_unverified:no_snapshot"}
    )
    out = _reply("rc-1", origin_box="box-1301cee8,machine-a")
    assert out["ok"] is False and out["stored_locally"] is True
    assert out["forward_reason"] == out["reason"] == "forward_unknown_origin_box:membership_unverified:no_snapshot"
    assert out["message"] == (
        "Stored on this box only. The issuing box (box-1301cee8,machine-a) has not received it: "
        "forward_unknown_origin_box:membership_unverified:no_snapshot. It is sent when a later reply reaches that box."
    )


def test_a_later_call_forwards_despite_the_orphan_record(home, member_route, monkeypatch):
    from coordinator_core.group_em import member_box

    resolver = member_box.resolve_member_box
    monkeypatch.setattr(member_box, "resolve_member_box", lambda *a, **k: {"ok": False, "reason": member_box.BOX_UNKNOWN})
    first = _reply("rc-1", key="boxa:sid-1", origin_box="machine-a")
    assert first["stored_locally"] is True and roll_call.is_orphan(roll_call.load_record("rc-1"))
    monkeypatch.setattr(member_box, "resolve_member_box", resolver)
    second = _reply("rc-1", key="boxa:sid-1", origin_box="machine-a", eta="2026-12-02")
    assert second == {"ok": True, "result": "stored", "late": False}
    third = _reply("rc-1", key="boxa:sid-1", eta="2026-12-03")
    assert third["ok"] is True and "stored_locally" not in third
    assert [p["eta"] for _, p in member_route.sent if "eta" in p] == ["2026-12-02", "2026-12-03"]


def test_orphan_record_origin_is_used_when_the_call_names_none(home, member_route, monkeypatch):
    from coordinator_core.group_em import member_box

    resolver = member_box.resolve_member_box
    monkeypatch.setattr(member_box, "resolve_member_box", lambda *a, **k: {"ok": False, "reason": member_box.BOX_UNKNOWN})
    _reply("rc-1", key="boxa:sid-1", origin_box="machine-a")
    monkeypatch.setattr(member_box, "resolve_member_box", resolver)
    out = _reply("rc-1", key="boxa:sid-1", phase="scout", goals=[], report=None, eta="2026-12-04")
    assert out["ok"] is True and "stored_locally" not in out
    assert member_route.sent[-1][0] == "machine-a"


def test_an_orphan_origin_naming_this_box_probes_the_other_boxes(home, boxes):
    _reply("rc-1", key="b1:s1", origin_box="boxa")
    assert boxes == []
    out = _reply("rc-1", key="b1:s1", eta="2026-12-05")
    assert out == {"ok": True, "result": "stored", "late": False}
    assert [b for b, _, _ in boxes] == ["boxz"]


def test_a_stored_here_repeat_of_a_delivered_reply_answers_ok(home, member_route, monkeypatch):
    from coordinator_core.group_em import member_box

    resolver = member_box.resolve_member_box
    monkeypatch.setattr(member_box, "resolve_member_box", lambda *a, **k: {"ok": False, "reason": member_box.BOX_UNKNOWN})
    _reply("rc-1", key="boxa:sid-1", origin_box="machine-a")
    roll_call.settle_held("rc-1", "boxa:sid-1", "checkin", now=123.0)
    out = _reply("rc-1", key="boxa:sid-1", origin_box="machine-a")
    assert out == {"ok": True, "result": "unchanged", "late": False, "forwarded_at": 123.0}


def test_a_validation_refusal_is_returned_whole_without_stored_locally(home):
    out = _reply("rc-1", origin_box="nowhere", goals=[_goal(gap="")])
    assert out["error"] == "RollCallReplyRefused" and "stored_locally" not in out
    assert roll_call.load_record("rc-1") is None


def _hold(rc, key, origin, **kw):
    roll_call.upsert_reply(rc, key, None, eta=kw.pop("eta", "2026-12-01"), origin_box=origin, create_if_missing=True, **kw)


def test_held_replies_go_out_once_when_a_route_works(home, member_route):
    _hold("rc-a", "boxa:s1", "box-1301cee8,machine-a")
    _hold("rc-a", "boxa:s2", "machine-a", phase="scout", report={
        "goal": "g", "slice_evidence": "e", "remaining_distance": "d", "next_action": "n",
        "blocker_owner": "none", "pause_changed": "no"})
    _hold("rc-b", "boxa:s3", "elsewhere")
    out = _reply("rc-1", key="boxa:s9", origin_box="machine-a")
    assert out["ok"] is True and out["held_delivered"] == 2
    sent = {(p["roll_call_id"], p["session_key"], p["phase"]) for _, p in member_route.sent[1:]}
    assert sent == {("rc-a", "boxa:s1", "checkin"), ("rc-a", "boxa:s2", "scout")}
    assert all("activity" not in p for _, p in member_route.sent)
    held_left = {(h["roll_call_id"], h["session_key"]) for h in roll_call.held_replies()}
    assert held_left == {("rc-b", "boxa:s3")}
    again = _reply("rc-1", key="boxa:s9", origin_box="machine-a")
    assert "held_delivered" not in again and len(member_route.sent) == 4


def test_a_held_transport_failure_stops_the_pass_and_leaves_the_rest_held(home, member_route, monkeypatch):
    from coordinator_core.group_em import box_transport

    _hold("rc-a", "boxa:s1", "machine-a")
    _hold("rc-a", "boxa:s2", "machine-a")
    calls = []

    def relay(box, params, runner=None, timeout=15.0):
        calls.append(params["session_key"])
        if params["session_key"] == "boxa:s9":
            return {"ok": True, "reply": {"ok": True, "result": "stored", "late": False}}
        return {"ok": False, "state": "unknown", "reason": "ssh_timeout"}

    monkeypatch.setattr(box_transport, "relay_roll_call_reply", relay)
    out = _reply("rc-1", key="boxa:s9", origin_box="machine-a")
    assert out["ok"] is True and "held_delivered" not in out
    assert calls == ["boxa:s9", "boxa:s1"]
    assert len(roll_call.held_replies()) == 2


def test_a_held_refusal_is_settled_as_refused(home, member_route):
    _hold("rc-a", "boxa:s1", "machine-a")
    _hold("rc-a", "boxa:s2", "machine-a")
    calls = []

    def reply(params):
        calls.append(params["session_key"])
        if params["session_key"] == "boxa:s9":
            return {"ok": True, "result": "stored", "late": False}
        return {"ok": False, "reason": "not_an_addressee"}

    member_route.state["reply"] = reply
    out = _reply("rc-1", key="boxa:s9", origin_box="machine-a")
    assert out["ok"] is True and "held_delivered" not in out
    assert roll_call.held_replies() == []
    entry = roll_call.load_record("rc-a")["replies"]["boxa:s1"]["checkin"]
    assert entry["forward_refused"] == "not_an_addressee"


def test_held_send_skips_an_entry_replaced_before_its_turn(home, member_route, monkeypatch):
    _hold("rc-a", "boxa:s1", "machine-a")
    real = roll_call.held_replies

    def stale_listing(*a, **k):
        listed = real(*a, **k)
        _hold("rc-a", "boxa:s1", "machine-a", eta="2026-12-09")
        return listed

    monkeypatch.setattr(roll_call, "held_replies", stale_listing)
    out = _reply("rc-1", key="boxa:s9", origin_box="machine-a")
    assert "held_delivered" not in out
    assert [p["session_key"] for _, p in member_route.sent] == ["boxa:s9"]


def test_box_busy_is_retried_for_this_sessions_own_reply(home, member_route):
    member_route.state["busy"] = 2
    out = _reply("rc-1", key="boxa:s9", origin_box="machine-a")
    assert out == {"ok": True, "result": "stored", "late": False}
    assert len(member_route.sent) == 3


def test_box_busy_past_the_budget_stores_here(home, member_route, monkeypatch):
    member_route.state["busy"] = 99
    clock = iter([0.0] + [20.0] * 50)
    monkeypatch.setattr(ops.time, "monotonic", lambda: next(clock))
    out = _reply("rc-1", key="boxa:s9", origin_box="machine-a")
    assert out["ok"] is False and out["forward_reason"] == "forward_failed:box_busy"
    assert len(member_route.sent) == 1


def test_a_session_holding_both_key_forms_settles_both(home, member_route):
    _hold("rc-a", "boxa:s1", "machine-a")
    _hold("rc-a", "s1", "machine-a", eta="2026-12-06")
    out = _reply("rc-a", key="boxa:s1", origin_box="machine-a", eta="2026-12-07")
    assert out["ok"] is True and "held_delivered" not in out
    assert roll_call.held_replies() == []


def test_forwarded_leg_never_lands_on_an_orphan_record(home):
    _hold("rc-a", "b1:s1", "machine-a")
    assert _reply("rc-a", key="b1:s1", forwarded_by="boxz") == {"ok": False, "reason": "unknown_roll_call"}


def test_forwarded_reply_keyed_by_box_id_lands_for_the_member_named_addressee(home, monkeypatch):
    from coordinator_core.group_em import member_box

    aliases = {"box-65fdb5b0": "mac-mini", "mac-mini": "mac-mini", "machine-a": "machine-a"}
    monkeypatch.setattr(member_box, "member_for_issuer", lambda b, *a, **k: aliases.get(b))
    monkeypatch.setattr(member_box, "member_box_id", lambda b, *a, **k: aliases.get(b))
    monkeypatch.setattr(
        roll_call,
        "resolve_addressees",
        lambda *a, **k: {"local": [], "far": [{"key": "mac-mini:s1", "box_id": "mac-mini", "name": "em"}], "excluded": []},
    )
    rc = ops._groupem_roll_call({"dry_run": True})["roll_call_id"]
    out = _reply(rc, key="box-65fdb5b0:s1", forwarded_by="box-65fdb5b0")
    assert out["result"] == "stored"
    assert "mac-mini:s1" in roll_call.load_record(rc)["replies"]
    other = _reply(rc, key="box-65fdb5b0:s1", forwarded_by="machine-a")
    assert other == {"ok": False, "reason": "not_an_addressee"}


def test_unknown_roll_call_is_a_reply(home):
    assert _reply("rc-none") == {"ok": False, "reason": "unknown_roll_call"}
    assert ops._groupem_roll_call_status({"roll_call_id": "rc-none"}) == {
        "ok": False,
        "reason": "unknown_roll_call",
    }
