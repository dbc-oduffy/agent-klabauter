"""merge_env_axis in shared mode: a stale CODEX_THREAD_ID beside explicit canonical Claude identity.

Function-level only: no server, no private roster (`PRIVATE_ROSTER_ENV` unset, so
`workflow_peer.authorize` returns None), no commit.
"""
from __future__ import annotations

import pytest

from coordinator_core.git.agent_provenance import detect_agent_provenance
from coordinator_core.warm import workflow_peer
from coordinator_core.warm.caller_context import CallerContext, merge_env_axis

_CLAUDE_SID = "abcdef12-3456-4890-abcd-ef1234567890"
_CLAUDE_ENV = {
    "CLAUDE_SESSION_ID": _CLAUDE_SID,
    "COORDINATOR_AGENT_VENDOR": "claude",
    "CLAUDECODE": "1",
}


@pytest.fixture(autouse=True)
def shared_mode(monkeypatch):
    monkeypatch.delenv(workflow_peer.PRIVATE_ROSTER_ENV, raising=False)


def _caller():
    return CallerContext(plugin_root=None, cwd=None, session_id=None, agent_id=None, pid=None)


def test_shared_mode_has_no_private_roster_canonicalization():
    assert workflow_peer.authorize(None, {"method": "x"}) is None


def test_mixed_explicit_claude_drops_stale_codex_thread():
    merged = merge_env_axis(_caller(), {**_CLAUDE_ENV, "CODEX_THREAD_ID": "thr-stale"})
    assert "CODEX_THREAD_ID" not in merged.env
    assert merged.session_id == _CLAUDE_SID
    assert merged.env["CLAUDE_SESSION_ID"] == _CLAUDE_SID
    assert detect_agent_provenance(merged.env) is None


def test_omitted_codex_is_unchanged():
    merged = merge_env_axis(_caller(), dict(_CLAUDE_ENV))
    assert "CODEX_THREAD_ID" not in merged.env
    assert merged.session_id == _CLAUDE_SID
    assert detect_agent_provenance(merged.env) is None


def test_shared_fallback_codex_without_claude_identity_is_kept():
    merged = merge_env_axis(
        _caller(), {"CODEX_THREAD_ID": "thr-real", "COORDINATOR_AGENT_VENDOR": "codex"}
    )
    assert merged.env["CODEX_THREAD_ID"] == "thr-real"
    assert detect_agent_provenance(merged.env).vendor == "codex"


def test_claude_session_without_explicit_vendor_keeps_codex_thread():
    merged = merge_env_axis(
        _caller(), {"CLAUDE_SESSION_ID": _CLAUDE_SID, "CODEX_THREAD_ID": "thr-real"}
    )
    assert merged.env["CODEX_THREAD_ID"] == "thr-real"
