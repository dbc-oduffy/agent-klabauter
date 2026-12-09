"""Warm entry cases: the native stderr advisory and the structured caller warning agree.

Drives `per_request_state` with synthetic requests around the exact `_emit_admission_advisory`
wrapper over a fake successful function and a closed-marker directory; no git repo, no real commit.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from coordinator_core.git.agent_provenance import ADMISSION_MARKER, caller_warning
from coordinator_core.ops.ceremony import git_native
from coordinator_core.warm.entry_seam import per_request_state

_CLAUDE_SID = "abcdef12-3456-4890-abcd-ef1234567890"
_CLAUDE_ENV = {"CLAUDECODE": "1", "CLAUDE_SESSION_ID": _CLAUDE_SID}
_DETECTION_ENV = (
    "CODEX_THREAD_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CLAUDECODE",
    "CLAUDE_SESSION_ID",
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
    monkeypatch.setenv("CODEX_THREAD_ID", "thr-spawner")
    marker = tmp_path / ADMISSION_MARKER
    marker.parent.mkdir(parents=True)
    marker.write_text('{"closed_to_non_claude": true}\n', encoding="utf-8")
    return tmp_path


def _surfaces(repo, capsys, *, env, isolated, warm_served):
    import os

    capsys.readouterr()
    with per_request_state(env=env, isolated=isolated, warm_served=warm_served):
        spawner_codex = os.environ.get("CODEX_THREAD_ID")
        _fake_commit(["a.txt"], cwd=repo)
        stderr = capsys.readouterr().err.strip()
        warning = caller_warning(repo)
    return stderr, warning, spawner_codex


def _assert_agree(stderr, warning, *, warns):
    assert bool(stderr) is warns
    assert (warning is not None) is warns
    if warns:
        assert stderr == warning["advisory"]


def test_a_isolated_codex_omitted_spawner_cleared_neither_warns(closed_repo, capsys):
    stderr, warning, spawner = _surfaces(
        closed_repo, capsys, env=dict(_CLAUDE_ENV), isolated=True, warm_served=True
    )
    assert spawner is None
    _assert_agree(stderr, warning, warns=False)


def test_b_isolated_explicit_stale_codex_surfaces_agree_warm_served(closed_repo, capsys):
    env = {**_CLAUDE_ENV, "CODEX_THREAD_ID": "thr-stale"}
    stderr, warning, spawner = _surfaces(closed_repo, capsys, env=env, isolated=True, warm_served=True)
    assert spawner == "thr-stale"
    _assert_agree(stderr, warning, warns=False)


def test_b_isolated_explicit_stale_codex_surfaces_agree_when_not_marked_warm_served(closed_repo, capsys):
    env = {**_CLAUDE_ENV, "CODEX_THREAD_ID": "thr-stale"}
    stderr, warning, spawner = _surfaces(closed_repo, capsys, env=env, isolated=True, warm_served=None)
    assert spawner == "thr-stale"
    _assert_agree(stderr, warning, warns=True)
    assert warning["vendor"] == "codex"
    assert "Route the change through a Claude EM." in stderr


def test_c_non_isolated_codex_omitted_spawner_retained_surfaces_agree(closed_repo, capsys):
    stderr, warning, spawner = _surfaces(
        closed_repo, capsys, env=dict(_CLAUDE_ENV), isolated=False, warm_served=True
    )
    assert spawner == "thr-spawner"
    _assert_agree(stderr, warning, warns=False)


def test_c_non_isolated_codex_omitted_spawner_retained_surfaces_agree_when_not_marked_warm_served(
    closed_repo, capsys
):
    stderr, warning, spawner = _surfaces(
        closed_repo, capsys, env=dict(_CLAUDE_ENV), isolated=False, warm_served=None
    )
    assert spawner == "thr-spawner"
    _assert_agree(stderr, warning, warns=False)
