"""A recorded EM family bound in-process governs resolve_agent_model ahead of host resolution."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.em_family import CLAUDE_EMITTABLE, bind_recorded_family, recorded_family


def _no_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: {})
    monkeypatch.setattr(emit._em_family, "em_family", lambda repo_root: None)


def test_bound_codex_family_resolves_a_codex_model_with_no_host(monkeypatch, capsys):
    _no_host(monkeypatch)
    monkeypatch.setattr(emit, "_UNCHECKED_FAMILY_REPORTED", [])
    monkeypatch.setitem(emit._AGENT_MODELS, "coordinator:verify", "opus")
    with bind_recorded_family("codex"):
        model = emit.resolve_agent_model("coordinator:verify")
    assert model not in CLAUDE_EMITTABLE
    assert "pins stand unchecked" not in capsys.readouterr().err


def test_unbound_still_falls_back_to_host(monkeypatch):
    _no_host(monkeypatch)
    monkeypatch.setattr("coordinator_core.session.caller_env.effective_caller_env", lambda: {"CLAUDECODE": "1"})
    monkeypatch.setitem(emit._AGENT_MODELS, "coordinator:verify", "gpt-6-luna")
    assert emit.resolve_agent_model("coordinator:verify") in CLAUDE_EMITTABLE


def test_binding_is_scoped_and_rejects_unknown_family():
    assert recorded_family() is None
    with bind_recorded_family("codex"):
        assert recorded_family() == "codex"
    assert recorded_family() is None
    with pytest.raises(ValueError):
        with bind_recorded_family("nope"):
            pass
    with bind_recorded_family(None):
        assert recorded_family() is None
