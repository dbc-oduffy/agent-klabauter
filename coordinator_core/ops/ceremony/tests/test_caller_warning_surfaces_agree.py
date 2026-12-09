"""The native stderr admission advisory and the structured caller warning read one resolution.

Drives the exact `_emit_admission_advisory` wrapper around a fake successful function against a
closed-marker directory; no git repo, no real commit.
"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from coordinator_core.git.agent_provenance import ADMISSION_MARKER, caller_warning
from coordinator_core.ops.ceremony import git_native
from coordinator_core.session.caller_env import bind_caller_env
from coordinator_core.session.core import canonical_session_env_value, session_identity_override, warm_served_request
from coordinator_core.warm.caller_context import CallerContext, merge_env_axis
from coordinator_core.warm.entry_seam import per_request_state

_CLAUDE_SID = "abcdef12-3456-4890-abcd-ef1234567890"
_DETECTION_ENV = (
    "CODEX_THREAD_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CLAUDECODE",
    "COORDINATOR_AGENT_VENDOR",
    "COORDINATOR_AGENT_MODEL",
    "COORDINATOR_AGENT_SESSION",
)


@git_native._emit_admission_advisory
def _fake_commit(paths, cwd=None):
    return SimpleNamespace(ok=True)


@pytest.fixture
def closed_repo(tmp_path, monkeypatch):
    for name in _DETECTION_ENV:
        monkeypatch.delenv(name, raising=False)
    marker = tmp_path / ADMISSION_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text('{"closed_to_non_claude": true}\n', encoding="utf-8")
    return tmp_path


def _surfaces(repo, capsys):
    capsys.readouterr()
    _fake_commit(["a.txt"], cwd=repo)
    stderr = capsys.readouterr().err.strip()
    return stderr, caller_warning(repo)


def _assert_agree(stderr, warning, *, warns):
    assert bool(stderr) is warns
    assert (warning is not None) is warns
    if warns:
        assert stderr == warning["advisory"]
        assert "Route the change through a Claude EM." in stderr


def test_unchanged_claude_control_neither_surface_warns(closed_repo, capsys):
    with bind_caller_env({"CLAUDECODE": "1", "CLAUDE_SESSION_ID": _CLAUDE_SID}):
        stderr, warning = _surfaces(closed_repo, capsys)
    _assert_agree(stderr, warning, warns=False)


def test_unchanged_codex_control_both_surfaces_warn(closed_repo, capsys):
    with bind_caller_env({"CODEX_THREAD_ID": "thr-codex"}):
        stderr, warning = _surfaces(closed_repo, capsys)
    _assert_agree(stderr, warning, warns=True)
    assert warning["vendor"] == "codex"


def test_cold_codex_environment_both_surfaces_warn(closed_repo, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", "thr-cold")
    stderr, warning = _surfaces(closed_repo, capsys)
    _assert_agree(stderr, warning, warns=True)


def test_mixed_carried_claude_with_stale_codex_in_process_env_neither_warns(closed_repo, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", "thr-stale-spawner")
    with bind_caller_env({"CLAUDECODE": "1", "CLAUDE_SESSION_ID": _CLAUDE_SID}):
        stderr, warning = _surfaces(closed_repo, capsys)
    _assert_agree(stderr, warning, warns=False)


def test_mixed_warm_carried_claude_with_stale_codex_in_carried_env_neither_warns(closed_repo, capsys):
    carried = {"CLAUDECODE": "1", "CLAUDE_SESSION_ID": _CLAUDE_SID, "CODEX_THREAD_ID": "thr-stale"}
    with warm_served_request(), session_identity_override(_CLAUDE_SID), bind_caller_env(carried):
        stderr, warning = _surfaces(closed_repo, capsys)
    _assert_agree(stderr, warning, warns=False)


def test_warm_codex_matching_carried_session_both_warn(closed_repo, capsys):
    sid = canonical_session_env_value("CODEX_THREAD_ID", "thr-codex-warm", vendor="codex")
    with warm_served_request(), session_identity_override(sid), bind_caller_env(
        {"CODEX_THREAD_ID": "thr-codex-warm"}
    ):
        stderr, warning = _surfaces(closed_repo, capsys)
    _assert_agree(stderr, warning, warns=True)


def test_warm_request_without_carried_env_ignores_spawner_codex(closed_repo, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", "thr-spawner")
    with warm_served_request():
        stderr, warning = _surfaces(closed_repo, capsys)
    _assert_agree(stderr, warning, warns=False)


def _warm_surfaces(repo, capsys, env, *, isolated):
    with per_request_state(env=env, warm_served=True, isolated=isolated):
        seen = os.environ.get("CODEX_THREAD_ID")
        stderr, warning = _surfaces(repo, capsys)
    return stderr, warning, seen


def test_warm_isolated_codex_omitted_spawner_cleared_neither_warns(closed_repo, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", "thr-spawner")
    env = {"CLAUDECODE": "1", "CLAUDE_SESSION_ID": _CLAUDE_SID}
    stderr, warning, seen = _warm_surfaces(closed_repo, capsys, env, isolated=True)
    assert seen is None
    _assert_agree(stderr, warning, warns=False)


def test_warm_isolated_explicit_stale_codex_surfaces_agree(closed_repo, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", "thr-spawner")
    env = {"CLAUDECODE": "1", "CLAUDE_SESSION_ID": _CLAUDE_SID, "CODEX_THREAD_ID": "thr-stale"}
    stderr, warning, seen = _warm_surfaces(closed_repo, capsys, env, isolated=True)
    assert seen == "thr-stale"
    _assert_agree(stderr, warning, warns=False)


def test_warm_non_isolated_codex_omitted_spawner_retained_surfaces_agree(closed_repo, monkeypatch, capsys):
    monkeypatch.setenv("CODEX_THREAD_ID", "thr-spawner")
    env = {"CLAUDECODE": "1", "CLAUDE_SESSION_ID": _CLAUDE_SID}
    stderr, warning, seen = _warm_surfaces(closed_repo, capsys, env, isolated=False)
    assert seen == "thr-spawner"
    _assert_agree(stderr, warning, warns=False)


def test_warm_isolated_codex_caller_both_surfaces_warn(closed_repo, capsys):
    sid = canonical_session_env_value("CODEX_THREAD_ID", "thr-codex-warm", vendor="codex")
    env = {"CODEX_THREAD_ID": "thr-codex-warm", "COORDINATOR_SESSION_ID": sid}
    stderr, warning, _ = _warm_surfaces(closed_repo, capsys, env, isolated=True)
    _assert_agree(stderr, warning, warns=True)
    assert warning["vendor"] == "codex"


def _merged(env_payload):
    caller = CallerContext(plugin_root=None, cwd=None, session_id=None, agent_id=None, pid=None)
    return merge_env_axis(caller, env_payload).env


def _merged_surfaces(repo, capsys, env_payload):
    merged = _merged(env_payload)
    with per_request_state(env=merged, warm_served=True, isolated=False):
        stderr, warning = _surfaces(repo, capsys)
    return merged, stderr, warning


def test_shared_mode_mixed_explicit_claude_drops_stale_codex(closed_repo, capsys):
    payload = {
        "COORDINATOR_AGENT_VENDOR": "claude",
        "CLAUDE_SESSION_ID": _CLAUDE_SID,
        "CODEX_THREAD_ID": "thr-stale",
    }
    merged, stderr, warning = _merged_surfaces(closed_repo, capsys, payload)
    assert "CODEX_THREAD_ID" not in merged
    _assert_agree(stderr, warning, warns=False)


def test_shared_mode_omitted_codex_control(closed_repo, capsys):
    payload = {"COORDINATOR_AGENT_VENDOR": "claude", "CLAUDE_SESSION_ID": _CLAUDE_SID}
    merged, stderr, warning = _merged_surfaces(closed_repo, capsys, payload)
    assert "CODEX_THREAD_ID" not in merged
    _assert_agree(stderr, warning, warns=False)


def test_shared_mode_codex_vendor_keeps_thread_and_both_warn(closed_repo, capsys):
    payload = {"COORDINATOR_AGENT_VENDOR": "codex", "CODEX_THREAD_ID": "thr-codex-shared"}
    merged, stderr, warning = _merged_surfaces(closed_repo, capsys, payload)
    assert merged["CODEX_THREAD_ID"] == "thr-codex-shared"
    _assert_agree(stderr, warning, warns=True)


def test_shared_mode_stale_codex_without_claude_vendor_is_kept_and_flagged_in_both_surfaces(closed_repo, capsys):
    payload = {"CLAUDE_SESSION_ID": _CLAUDE_SID, "CODEX_THREAD_ID": "thr-stale"}
    merged, stderr, warning = _merged_surfaces(closed_repo, capsys, payload)
    assert merged["CODEX_THREAD_ID"] == "thr-stale"
    _assert_agree(stderr, warning, warns=True)


def test_no_private_roster_authorize_returns_none_so_shared_merge_is_the_only_guard(monkeypatch):
    from coordinator_core.warm import workflow_peer

    monkeypatch.delenv(workflow_peer.PRIVATE_ROSTER_ENV, raising=False)
    assert workflow_peer.authorize(None, {"method": "x"}) is None
