"""ask_spool.withdraw: closed params, pending entry retired with a recorded reason, other states reported."""

from __future__ import annotations

import pytest
from pathlib import Path

pytestmark = pytest.mark.complete

from coordinator_core.ask_spool import record
from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import ask_spool_withdraw as op
from coordinator_core.ops._registry_map import OP_MODULE_MAP


def _spool(root) -> str:
    sid, _ = record.spool_ask(str(root), b'{"a":1}', session_id="s", tool_use_id="tu", reason="engine_unreachable")
    return sid


def test_withdraw_pending_records_reason_through_the_handler(tmp_path: Path) -> None:
    sid = _spool(tmp_path)
    out = op._handler({"spool_id": sid, "reason": "hand-done"}, tmp_path)
    assert out == {"spool_id": sid, "state": "withdrawn", "withdrawn": True}
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))
    assert header["withdraw_reason"] == "hand-done"
    assert record.list_pending(str(tmp_path)) == []


def test_repo_root_param_wins_over_the_dispatcher_root(tmp_path: Path) -> None:
    sid = _spool(tmp_path)
    out = op._handler({"spool_id": sid, "reason": "r", "repo_root": str(tmp_path)}, None)
    assert out["withdrawn"] is True


def test_absent_and_claimed_entries_are_reported_not_retired(tmp_path: Path) -> None:
    assert op._handler({"spool_id": "0" * 16, "reason": "r"}, tmp_path)["state"] == "absent"
    sid = _spool(tmp_path)
    record.claim(str(tmp_path), sid)
    out = op._handler({"spool_id": sid, "reason": "r"}, tmp_path)
    assert (out["state"], out["withdrawn"]) == ("claimed", False)


@pytest.mark.parametrize("bad", ["", "xyz", "A" * 16, "0" * 15, "0" * 17, "../" + "0" * 13])
def test_a_malformed_spool_id_is_refused(tmp_path: Path, bad) -> None:
    with pytest.raises(CallerFacingValidationError):
        op._handler({"spool_id": bad, "reason": "r"}, tmp_path)


def test_blank_reason_and_missing_root_are_refused(tmp_path: Path) -> None:
    with pytest.raises(CallerFacingValidationError):
        op._handler({"spool_id": "0" * 16, "reason": "   "}, tmp_path)
    with pytest.raises(CallerFacingValidationError):
        op._handler({"spool_id": "0" * 16, "reason": "r"}, None)


def test_param_set_is_closed() -> None:
    assert op._SCHEMA["additionalProperties"] is False
    assert set(op._SCHEMA["properties"]) == {"spool_id", "reason", "repo_root"}
    assert set(op._SCHEMA["required"]) == {"spool_id", "reason"}


def test_op_is_registered_classified_and_scoped() -> None:
    from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
    from coordinator_core.op_scopes import _OP_KEY_SCOPE

    assert OP_MODULE_MAP[op.OP_KEY] == "coordinator_core.ops.ask_spool_withdraw"
    assert OP_CLASSIFICATION[op.OP_KEY] is OpClass.MUTATING
    assert _OP_KEY_SCOPE[op.OP_KEY] == "show_top"


def test_handler_retires_an_owned_minted_entry_of_a_halted_run(tmp_path: Path, monkeypatch) -> None:
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "owner-sess")
    sid, _ = record.spool_ask(str(tmp_path), b'{"a":1}', session_id="owner-sess", tool_use_id="tu", reason="r")
    path = record.claim(str(tmp_path), sid)
    header, payload = record.read_entry(path)
    from coordinator_core.ask_spool import drain

    drain._rewrite(path, {**header, "run_id": "ask-20261213T191934-a6816f"}, payload)
    record.mark_minted(str(tmp_path), sid)
    rd = tmp_path / RECORD_DIR_ROOT / "ask-20261213T191934-a6816f"
    rd.mkdir(parents=True)
    (rd / "halted.json").write_text(json.dumps({"status": "halted", "halted": "refusal"}), encoding="utf-8")
    assert op._handler({"spool_id": sid, "reason": "cannot fire"}, tmp_path)["withdrawn"] is True
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "other")
    assert op._handler({"spool_id": sid, "reason": "again"}, tmp_path)["state"] == "withdrawn"
