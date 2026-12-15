"""Top-level `reason` and `message` fields on refused `groupem.enter` / `_refusal` payloads."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.group_em import human_entry
from coordinator_core.ipc import get_op_handler
from coordinator_core.ops import group_em_enter as gee

SID = "11111111-2222-3333-4444-555555555555"


def test_refusal_helper_populates_top_level_reason_and_message() -> None:
    out = gee._refusal({"as_of": "2026-12-06T00:00:00Z"}, SID, "missing human entry proof")
    assert out["refusal"] == human_entry.REFUSAL
    assert out["exit_code"] == gee.EXIT_NOT_HUMAN_ENTERED
    assert out["nomination"] is None
    assert out["reason"] == "missing human entry proof"
    assert out["message"] == "missing human entry proof"
    assert out["standing"]["claimed"] is False
    assert out["standing"]["message"] == "missing human entry proof"


HOLDER = "99999999-8888-7777-6666-555555555555"


def test_unclaimed_pending_nomination_states_its_cause_within_the_hook_limit() -> None:
    pending = {"claimed": False, "holder": HOLDER, "entry_status": "pending"}
    standing = gee.build_standing(pending, SID, None)
    assert standing["claimed"] is False
    assert HOLDER in standing["message"] and "pending" in standing["message"]
    assert standing["message"] != "nomination refused"
    assert len(standing["message"]) <= 120


def test_unclaimed_without_pending_status_still_names_the_holder() -> None:
    standing = gee.build_standing({"claimed": False, "holder": HOLDER}, SID, None)
    assert HOLDER in standing["message"] and standing["message"] != "nomination refused"


def test_unclaimed_without_a_holder_does_not_name_the_caller() -> None:
    standing = gee.build_standing({"claimed": False}, SID, None)
    assert standing["message"] == "nomination refused: claim returned unclaimed"
    assert SID not in standing["message"]


def test_claimed_nomination_message_is_unchanged() -> None:
    standing = gee.build_standing({"claimed": True, "holder": SID}, SID, None)
    assert standing["message"] == f"nominated {SID} as Group EM"


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"entry_evidence": "bogus"},
        {"entry_evidence": "home-start", "prompt_id": "p-1"},
    ],
)
def test_group_em_enter_refusal_exposes_top_level_reason_and_message(
    tmp_path: Path, params: dict
) -> None:
    handler = get_op_handler("groupem.enter")
    assert handler is not None
    res = handler({"repo_root": str(tmp_path), "caller_session_id": SID, **params})
    assert res["refusal"] == human_entry.REFUSAL
    assert res["exit_code"] == gee.EXIT_NOT_HUMAN_ENTERED
    assert isinstance(res.get("reason"), str) and res["reason"]
    assert isinstance(res.get("message"), str) and res["message"]
    assert res["reason"] == res["message"] == res["standing"]["message"]


def test_group_em_enter_claim_time_refusal_exposes_top_level_reason_and_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _refuse(*args, **kwargs):
        raise gee.group_em_nomination.NotHumanEnteredError("transcript lacked human prompt")

    monkeypatch.setattr(gee.group_em_nomination, "claim", _refuse)
    res = gee._group_em_enter({"repo_root": str(tmp_path), "caller_session_id": SID, "prompt_id": "p-1"})
    assert res["refusal"] == human_entry.REFUSAL
    assert res["exit_code"] == gee.EXIT_NOT_HUMAN_ENTERED
    assert res.get("reason") == "transcript lacked human prompt"
    assert res.get("message") == "transcript lacked human prompt"
    assert res["standing"]["message"] == "transcript lacked human prompt"
