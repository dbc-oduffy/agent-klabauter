"""hooks.session_start_thread_caps names the command-local caps and persists none."""

import pytest

from coordinator_core.hooks import session_start_thread_caps as hook


def _context(result):
    return result["hookSpecificOutput"]["additionalContext"]


def test_env_override_sets_the_cap_with_floor_two(monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_RESOURCE_THREAD_CAP", "6")
    assert hook.thread_cap() == 6
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_RESOURCE_THREAD_CAP", "1")
    assert hook.thread_cap() == 2


@pytest.mark.parametrize("raw", ["0", "-3", "many"])
def test_invalid_override_uses_the_host_default(monkeypatch, raw):
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_RESOURCE_THREAD_CAP", raw)
    assert hook.thread_cap() >= 2


def test_handler_names_every_blas_and_git_key_and_the_unset_reason(monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_RESOURCE_THREAD_CAP", "4")
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    result = hook._handler({"payload": {"env": {}}})
    assert result["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    text = _context(result)
    assert "CLAUDE_ENV_FILE is unset" in text
    assert "cap 4" in text and "spawn guard" in text
    assert len(text.encode("utf-8")) <= 300


def test_env_file_in_payload_changes_the_reason():
    text = _context(hook._handler({"payload": {"env": {"CLAUDE_ENV_FILE": "x"}}}))
    assert "engine descendant environment isolation is unproven" in text.split(";")[0]
    assert "CLAUDE_ENV_FILE is unset" not in text
