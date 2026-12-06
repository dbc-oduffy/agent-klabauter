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
