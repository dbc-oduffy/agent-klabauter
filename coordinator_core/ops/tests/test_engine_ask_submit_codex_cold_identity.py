"""engine_ask.submit identity binding for a cold (not warm-served) Codex thread, and the spool record for an unresolved identity."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ask_spool import record
from coordinator_core.ops import engine_ask_submit as op
from coordinator_core.ops.workflow_fire import authority

SID = "01a223e7-4e18-7972-9314-d23bcbc2244b"


def _setup(monkeypatch, *, env, role="em", principal_sid=SID, provider="codex", reg_role="em", registered=True):
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: dict(env))
    monkeypatch.setattr("coordinator_core.session.core.in_warm_served_request", lambda: False)
    monkeypatch.setattr(authority, "caller_principal", lambda *a: authority.Principal(principal_sid, role, dict(env)))
    row = {"session_id": SID, "provider": provider, "role": reg_role} if registered else None
    monkeypatch.setattr(op, "_registered_host", lambda sid: row)
    monkeypatch.setattr(op, "_interactive_em_family", lambda *a, **k: None)
    monkeypatch.setattr(op, "_vendor_em_family", lambda *a, **k: None)


def _bind(tmp_path: Path) -> dict:
    return op._with_bound_identity({"ask": "x", "ask_source": "pm"}, tmp_path)


def test_cold_matching_ids_with_codex_em_registration_binds(monkeypatch, tmp_path):
    _setup(monkeypatch, env={"CODEX_THREAD_ID": SID, "COORDINATOR_SESSION_ID": SID})
    bound = _bind(tmp_path)
    assert bound["session_id"] == SID
    assert bound["caller"] == "codex-em"


def test_mismatched_ids_stay_unbound(monkeypatch, tmp_path):
    _setup(monkeypatch, env={"CODEX_THREAD_ID": SID, "COORDINATOR_SESSION_ID": "other"})
    assert "caller" not in _bind(tmp_path)


def test_non_em_principal_stays_unbound(monkeypatch, tmp_path):
    _setup(monkeypatch, env={"CODEX_THREAD_ID": SID, "COORDINATOR_SESSION_ID": SID}, role="unknown")
    assert "caller" not in _bind(tmp_path)


def test_principal_naming_another_session_stays_unbound(monkeypatch, tmp_path):
    _setup(monkeypatch, env={"CODEX_THREAD_ID": SID, "COORDINATOR_SESSION_ID": SID}, principal_sid="other")
    assert "caller" not in _bind(tmp_path)


@pytest.mark.parametrize("kwargs", [{"provider": "claude"}, {"reg_role": "worker"}, {"registered": False}])
def test_non_codex_em_registration_stays_unbound(monkeypatch, tmp_path, kwargs):
    _setup(monkeypatch, env={"CODEX_THREAD_ID": SID, "COORDINATOR_SESSION_ID": SID}, **kwargs)
    assert "caller" not in _bind(tmp_path)


def test_headless_token_present_does_not_alias(monkeypatch, tmp_path):
    from coordinator_core.ops.workflow_fire.headless_em_grant import HEADLESS_EM_TOKEN_ENV

    _setup(monkeypatch, env={"CODEX_THREAD_ID": SID, "COORDINATOR_SESSION_ID": SID, HEADLESS_EM_TOKEN_ENV: "tok"})
    assert "caller" not in _bind(tmp_path)


def test_unresolved_identity_fires_nothing_and_leaves_a_spool_record(monkeypatch, tmp_path):
    _setup(monkeypatch, env={"CODEX_THREAD_ID": SID, "COORDINATOR_SESSION_ID": "other"})
    monkeypatch.setattr(op, "_mixed_markers_unresolved", lambda *a: None)
    monkeypatch.setattr(op, "_em_family", lambda *a: None)
    fired: list = []
    monkeypatch.setattr("coordinator_core.hooks._engine_ask_gates.submit_ask", lambda **k: fired.append(k))
    reply = op._submit_reply({"ask": "build it", "ask_source": "pm"}, tmp_path)
    assert reply["refused"] == "bad-request"
    assert reply["missing"] == ["session_id", "caller", "backend"]
    assert "Identity unresolved" in reply["reason"]
    assert not fired
    spool_id = reply["spool_id"]
    header, payload = record.read_entry(record.entry_path(str(tmp_path), spool_id))
    assert header["reason"] == "identity-unresolved"
    assert b"build it" in payload


def test_unresolved_without_an_ask_is_refused_without_spool(monkeypatch, tmp_path):
    _setup(monkeypatch, env={})
    monkeypatch.setattr(op, "_mixed_markers_unresolved", lambda *a: None)
    monkeypatch.setattr(op, "_em_family", lambda *a: None)
    reply = op._submit_reply({"ask_source": "pm"}, tmp_path)
    assert reply["refused"] == "bad-request"
    assert "spool_id" not in reply


def test_supplied_session_id_binds_interactive_family_without_token(monkeypatch, tmp_path):
    _setup(monkeypatch, env={"COORDINATOR_SESSION_ID": SID})
    monkeypatch.setattr(op, "_interactive_em_family", lambda *a, **k: (SID, "codex"))
    bound = op._with_bound_identity({"ask": "x", "ask_source": "pm", "session_id": SID}, tmp_path)
    assert bound["caller"] == "codex-em"


def test_supplied_session_id_with_token_present_skips_interactive_binding(monkeypatch, tmp_path):
    from coordinator_core.ops.workflow_fire.headless_em_grant import HEADLESS_EM_TOKEN_ENV

    _setup(monkeypatch, env={"COORDINATOR_SESSION_ID": SID, HEADLESS_EM_TOKEN_ENV: "tok"})
    monkeypatch.setattr(op, "_interactive_em_family", lambda *a, **k: (SID, "codex"))
    bound = op._with_bound_identity({"ask": "x", "ask_source": "pm", "session_id": SID}, tmp_path)
    assert "caller" not in bound
