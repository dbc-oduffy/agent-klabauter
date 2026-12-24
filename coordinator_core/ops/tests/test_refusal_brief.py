"""refusal_brief.brief: the four-key projection and its byte ceiling."""

from __future__ import annotations

import json

from coordinator_core.ops.refusal_brief import CEILING_BYTES, brief, size

_KEYS = {"refused", "fact", "next", "record"}
_LONG = ("The ledger holds an unmet item and the run cannot land. " * 40).strip()


def test_gate_refusal_projects_four_keys_under_the_ceiling():
    out = brief({"refused": "bad-request", "reason": "ask_source is required"})
    assert set(out) == _KEYS
    assert out["refused"] == "bad-request" and out["fact"] == "ask_source is required"
    assert out["next"] is None and out["record"] is None
    assert size(out) <= CEILING_BYTES


def test_ledger_unmet_terminal_commit_reply_fits_and_names_the_record():
    reply = {
        "committed": False, "sha": None, "error": _LONG, "refused": "ledger-unmet",
        "ledger_failures": [{"id": f"R{i}", "why": "x" * 200} for i in range(20)],
        "accountable_run": "warp-2026-12-11-abc", "ledger_items": 3,
        "next_action": {"call": "coordinator-invoke workflow.revise '{}'", "em_rule": _LONG * 3},
    }
    out = brief(reply)
    assert set(out) == _KEYS and size(out) <= CEILING_BYTES
    assert out["record"] == "state/warp/warp-2026-12-11-abc"
    assert out["next"] == "coordinator-invoke workflow.revise '{}'"
    assert out["fact"].endswith(".")


def test_test_infra_failure_halted_record_fits():
    reply = {
        "halted_by": {"halted": "test_infra_failure", "detail": _LONG + "\nsecond line", "run_id": "r-1"},
        "halt_commit": {"dump": "y" * 4000},
        "next_action": "Refire the run with the same sizing. Then check the leg. " + _LONG,
    }
    out = brief(reply)
    assert out["refused"] == "test_infra_failure"
    assert out["next"] == "Refire the run with the same sizing."
    assert "second line" not in out["fact"] and out["record"] == "state/warp/r-1"
    assert size(out) <= CEILING_BYTES


def test_halted_string_counts_and_given_record_wins():
    out = brief({"halted": "review_blocked", "detail": "blocked"}, record="state/warp/given")
    assert out["refused"] == "review_blocked" and out["record"] == "state/warp/given"


def test_non_refusal_replies_are_none():
    assert brief({"committed": True, "sha": "abc"}) is None
    assert brief({"refused": ["a", "b"], "applied": []}) is None
    assert brief({"refused": [], "halted": None}) is None
    assert brief({"refused": "  "}) is None


def test_a_refused_string_beside_a_list_is_not_confused_by_the_list():
    assert brief({"refused": ["x"], "halted": "usage_limit", "reason": "wait"})["refused"] == "usage_limit"


def test_fact_without_a_sentence_end_is_cut_to_fit_with_an_ellipsis():
    out = brief({"refused": "bad-request", "reason": "word " * 300, "accountable_run": "r"})
    assert size(out) <= CEILING_BYTES and out["fact"].endswith("…")


def test_multibyte_text_is_measured_in_utf8_bytes():
    out = brief({"refused": "bad-request", "error": "é" * 600})
    assert size(out) <= CEILING_BYTES
    assert size(out) == len(json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def test_oversized_next_and_record_are_still_under_the_ceiling():
    out = brief({"refused": "x", "reason": "r", "next_action": "go " * 400}, record="p/" * 300)
    assert size(out) <= CEILING_BYTES


def test_split_halt_next_is_the_fire_next_sibling_call_ahead_of_next_action():
    reply = {"halted": "split", "reason": "r", "split": {"parent_id": "parent-aa11"}, "next_action": "Refire it."}
    assert brief(reply)["next"] == 'dispatch.fire_next_sibling {"parent_id":"parent-aa11"}'
    nested = {"halted_by": {"halted": "split", "split": {"parent_id": "p2"}}}
    assert brief(nested)["next"] == 'dispatch.fire_next_sibling {"parent_id":"p2"}'


def test_non_split_halt_next_is_unchanged():
    assert brief({"halted": "x", "split": {}, "next_action": "Refire it."})["next"] == "Refire it."


def test_fact_key_is_read_ahead_of_reason():
    assert brief({"refused": "x", "fact": "the fact.", "reason": "the reason"})["fact"] == "the fact."


def test_next_key_string_and_typed_none_are_projected():
    assert brief({"refused": "x", "fact": "f", "next": "Do this. Then that."})["next"] == "Do this."
    assert brief({"refused": "x", "fact": "f", "next": {"none": "nothing to do"}})["next"] == "none: nothing to do"
    assert brief({"refused": "x", "fact": "f", "next": "wins", "next_action": "loses"})["next"] == "wins"


def test_every_halt_kind_projects_a_fact_when_the_op_gave_none():
    from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc

    kinds = {*hrc.HALT_REMEDY, *hrc.IRREVERSIBLE_KINDS, *hrc.PM_RULED_KEEPER}
    assert kinds
    for kind in sorted(kinds):
        for reply in ({"halted": kind}, {"refused": kind}, {"halted_by": {"halted": kind}}):
            assert kind[:40] in brief(reply)["fact"], (kind, reply)


def test_a_long_next_step_on_a_landed_halt_leaves_room_for_the_fact_and_the_sha():
    out = brief({
        "halted": "criterion_not_met", "committed": True, "sha": "a" * 40, "error": _LONG, "next": "run " + "n" * 900,
        "run_id": "warp-" + "r" * 120,
    })
    assert out["committed"] is True and out["sha"] == "a" * 40 and len(out["fact"]) > 40
    assert size(out) <= CEILING_BYTES


def test_next_dict_with_call_or_fire_is_projected_from_a_run_result():
    for action in ({"kind": "refire", "call": "dispatch.x {}"}, {"fire": "dispatch.x {}"}):
        assert brief({"halted_by": {"halted": "parked", "next": action}})["next"] == "dispatch.x {}"
        assert brief({"refused": "x", "next": action})["next"] == "dispatch.x {}"


def test_typed_none_is_projected_only_when_no_place_names_an_action():
    reply = {"refused": "x", "next": {"none": "nothing"}, "halted_by": {"next_action": "Refire it."}}
    assert brief(reply)["next"] == "Refire it."
    assert brief({"refused": "x", "next": {"none": "nothing"}, "halted_by": {}})["next"] == "none: nothing"


def test_reply_next_action_precedes_the_halt_record_next():
    assert brief({"refused": "x", "next_action": "mine", "halted_by": {"next": "theirs"}})["next"] == "mine"


def test_a_halt_that_landed_nothing_names_no_commit():
    assert set(brief({"halted": "parked", "committed": False, "sha": None})) == _KEYS
