"""The refire-fallback spool entry carries the `queue_fire` fire spec, principal and grant token in its header."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from coordinator_core.ask_spool import record
from coordinator_core.hooks import submit_engine_ask as sea
from coordinator_core.ops.workflow_fire import authority, queue_grant


def _payload(queue_fire: dict) -> dict:
    return {
        "session_id": "sess-1", "tool_use_id": "toolu_1", "cwd": "x",
        "tool_name": "Workflow", "tool_input": {"scriptPath": "a.mjs"}, "queue_fire": queue_fire,
    }


def _entry(root, answer):
    assert answer is not None
    (spool_id,) = record.list_pending(str(root))
    header, body = record.read_entry(record.entry_path(str(root), spool_id))
    return header, body


@pytest.fixture()
def principal(monkeypatch):
    who = SimpleNamespace(session_id="sess-1", role="em", grant_verified=False)
    monkeypatch.setattr(authority, "require_queue_authority", lambda cwd, session: who)
    return who


def test_queue_fire_start_is_spooled_with_spec_principal_and_token(tmp_path, principal) -> None:
    answer = sea._refire_fallback_spool(tmp_path, _payload({"start": True}), "reach-budget", "boom")
    header, body = _entry(tmp_path, answer)
    fire = header["fire"]
    assert fire["start"] is True
    assert fire["principal"] == {"session_id": "sess-1", "role": "em", "grant_verified": False}
    assert fire["token"]
    assert b"queue_fire" not in body
    assert queue_grant.verify(fire, hashlib.sha256(body).hexdigest(), str(tmp_path))
    assert "SPOOLED" in str(answer)


def test_authority_refusal_spools_without_a_fire_spec(tmp_path, monkeypatch) -> None:
    def refuse(cwd, session):
        raise ValueError("no queue authority")

    monkeypatch.setattr(authority, "require_queue_authority", refuse)
    answer = sea._refire_fallback_spool(tmp_path, _payload({"start": True}), "reach-budget", "boom")
    header, body = _entry(tmp_path, answer)
    assert "fire" not in header
    assert b"queue_fire" not in body


def test_a_payload_without_queue_fire_has_no_fire_header(tmp_path) -> None:
    payload = _payload({"start": True})
    del payload["queue_fire"]
    answer = sea._refire_fallback_spool(tmp_path, payload, "reach-budget", "boom")
    header, _ = _entry(tmp_path, answer)
    assert "fire" not in header


def test_start_false_carries_the_spec_without_principal_or_token(tmp_path, principal) -> None:
    answer = sea._refire_fallback_spool(tmp_path, _payload({"start": False}), "reach-budget", "boom")
    header, _ = _entry(tmp_path, answer)
    assert header["fire"] == {"start": False}
