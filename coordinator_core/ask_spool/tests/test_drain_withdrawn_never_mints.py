"""A spool entry withdrawn via the ask_spool.withdraw op is never minted by drain.run."""

from __future__ import annotations

import json
import os
from pathlib import Path

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.ask_spool_withdraw import _handler as withdraw_op

PAYLOAD = json.dumps(
    {"session_id": "s1", "tool_use_id": "tu1", "tool_input": {"name": "coordinator:engine-ask", "args": {"ask": "hello"}}}
).encode()


def _spool(root: Path) -> str:
    sid, created = record.spool_ask(str(root), PAYLOAD, session_id="s1", tool_use_id="tu1", reason="engine_unreachable")
    assert created
    return sid


def _withdraw(root: Path, sid: str) -> dict:
    return withdraw_op({"spool_id": sid, "reason": "operator retired it"}, repo_root=root)


class _Evaluate:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, payload):
        self.calls += 1
        return {}


def _exists(root: Path, sid: str, suffix: str) -> bool:
    return os.path.exists(record.entry_path(str(root), sid, suffix))


def test_withdraw_landing_while_drain_holds_the_claim_never_mints(tmp_path: Path, monkeypatch) -> None:
    sid = _spool(tmp_path)
    seen: dict = {}

    def withdraw_mid_drain(header, parsed):
        seen["out"] = _withdraw(tmp_path, sid)
        return False

    monkeypatch.setattr(drain, "_legacy_recovery", withdraw_mid_drain)
    evaluate = _Evaluate()
    counts = drain.run(str(tmp_path), evaluate=evaluate)
    assert (seen["out"]["state"], seen["out"]["withdrawn"]) == ("claimed", False)
    assert evaluate.calls == 0
    assert counts["minted"] == 0 and counts["withdrawn"] == 1
    assert _exists(tmp_path, sid, record.WITHDRAWN_SUFFIX)
    assert not _exists(tmp_path, sid, record.MINTED_SUFFIX)
    assert not _exists(tmp_path, sid, record.CLAIMED_SUFFIX)


def test_withdraw_request_left_on_a_released_claim_is_honored_at_the_next_claim(tmp_path: Path) -> None:
    sid = _spool(tmp_path)
    assert record.claim(str(tmp_path), sid)
    assert _withdraw(tmp_path, sid)["withdrawn"] is False
    record.release(str(tmp_path), sid)
    evaluate = _Evaluate()
    counts = drain.run(str(tmp_path), evaluate=evaluate)
    assert evaluate.calls == 0
    assert counts["minted"] == 0 and counts["withdrawn"] == 1
    assert _exists(tmp_path, sid, record.WITHDRAWN_SUFFIX)
    assert not _exists(tmp_path, sid, record.WITHDRAW_REQUEST_SUFFIX)


def test_a_pending_withdraw_is_never_claimed_or_minted(tmp_path: Path) -> None:
    sid = _spool(tmp_path)
    assert _withdraw(tmp_path, sid)["withdrawn"] is True
    evaluate = _Evaluate()
    counts = drain.run(str(tmp_path), evaluate=evaluate)
    assert evaluate.calls == 0
    assert counts["minted"] == 0
    assert not _exists(tmp_path, sid, record.MINTED_SUFFIX)


def test_an_unwithdrawn_claim_is_not_retired_by_the_request_check(tmp_path: Path) -> None:
    sid = _spool(tmp_path)
    assert record.claim(str(tmp_path), sid)
    assert record.apply_withdraw_request(str(tmp_path), sid) is False
    assert _exists(tmp_path, sid, record.CLAIMED_SUFFIX)
    assert not _exists(tmp_path, sid, record.WITHDRAWN_SUFFIX)
