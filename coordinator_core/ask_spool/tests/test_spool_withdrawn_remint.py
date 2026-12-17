"""A fresh submission never lands on a spool id a withdrawn marker holds."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record


def _spool(root: Path, payload: bytes = b'{"a":1}') -> tuple[str, bool]:
    return record.spool_ask(
        str(root), payload, session_id="s1", tool_use_id="tu1", reason="engine_unreachable"
    )


@pytest.mark.parametrize("suffix", [record.WITHDRAWN_SUFFIX, record.LEGACY_WITHDRAWN_SUFFIX])
def test_withdrawn_derived_id_remints_fresh_pending_entry(tmp_path: Path, suffix: str) -> None:
    root = str(tmp_path)
    derived = record.spool_id_for("s1", "tu1", b'{"a":1}')
    os.makedirs(record.spool_dir(root))
    marker = record.entry_path(root, derived, suffix)
    with open(marker, "wb") as fh:
        fh.write(b"{}\n")
    sid, created = _spool(tmp_path)
    assert created is True
    assert sid != derived
    header, payload = record.read_entry(record.entry_path(root, sid))
    assert header["spool_id"] == sid
    assert payload == b'{"a":1}'
    assert os.path.exists(marker)
    assert record.list_pending(root) == [sid]


def test_withdraw_then_resubmit_is_drainable_under_new_id(tmp_path: Path) -> None:
    root = str(tmp_path)
    first, created = _spool(tmp_path)
    assert created
    record.withdraw(root, first, "duplicate fire")
    second, created = _spool(tmp_path)
    assert created and second != first
    assert os.path.exists(record.entry_path(root, second))
    assert os.path.exists(record.entry_path(root, first, record.WITHDRAWN_SUFFIX))


def test_spool_envelope_resubmit_after_withdraw_names_a_new_pending_id(tmp_path: Path) -> None:
    from coordinator_core.hooks import submit_engine_ask as hook

    payload = {"tool_name": "Workflow", "cwd": str(tmp_path), "session_id": "s1", "tool_use_id": "tu-env",
               "tool_input": {"name": hook.SUBMIT_WORKFLOW_NAME, "args": {"sizing": "x"}}}
    assert hook._spool_envelope(payload, tmp_path, "dispatch-timeout") is not None
    (first_id,) = record.list_pending(str(tmp_path))
    record.withdraw(str(tmp_path), first_id, "duplicate fire")
    reply = hook._spool_envelope(payload, tmp_path, "dispatch-timeout")
    assert reply is not None
    (second_id,) = record.list_pending(str(tmp_path))
    assert second_id != first_id
    assert second_id in str(reply)
    assert first_id not in str(reply)


def test_live_pending_entry_still_dedupes(tmp_path: Path) -> None:
    first, created = _spool(tmp_path)
    assert created
    again, created = _spool(tmp_path)
    assert (again, created) == (first, False)


def test_withdrawn_beside_live_entry_still_refuses(tmp_path: Path) -> None:
    root = str(tmp_path)
    first, _ = _spool(tmp_path)
    with open(record.entry_path(root, first, record.WITHDRAWN_SUFFIX), "wb") as fh:
        fh.write(b"{}\n")
    again, created = _spool(tmp_path)
    assert (again, created) == (first, False)


def test_second_resubmit_after_withdraw_dedupes_onto_the_remint(tmp_path: Path) -> None:
    first, _ = _spool(tmp_path)
    record.withdraw(str(tmp_path), first, "duplicate fire")
    second, created = _spool(tmp_path)
    assert created
    third, created = _spool(tmp_path)
    assert (third, created) == (second, False)
    assert record.list_pending(str(tmp_path)) == [second]
