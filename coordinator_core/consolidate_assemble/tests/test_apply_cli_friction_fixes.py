"""`apply()` dogfood fixes for non-Claude (Vibe/mistral) callers.

2026-12-01 consolidate-git friction lesson: a Vibe CLI session carries no
Claude-slot session env var, so `apply` refused with "no session id
resolvable" unless `--session-id` was passed by hand; and one conflicted
absorb halted the whole run at the first failure. Fixed here: `apply()`
falls back to the engine's canonical native ladder
(`COORDINATOR_AGENT_SESSION` etc., per
docs/reference/non-claude-session-identity.md) and passes
`continue_on_error=True` so per-branch merge failures are collected and
reported at the end instead of aborting the run.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from coordinator_core.consolidate_assemble import apply as apply_mod
from coordinator_core.testing import git_setup
from coordinator_core.contract import apply_base
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SESSION_ENV_VARS = (
    "COORDINATOR_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "GROK_SESSION_ID",
    "COORDINATOR_AGENT_SESSION",
)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return git_setup.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True,
        check=check, **no_console_creationflags(),
    )


@pytest.fixture()
def bare_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@local")
    _git(root, "config", "user.name", "t")
    (root / "a.txt").write_text("x\n", encoding="utf-8", newline="\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "seed")
    return root


@pytest.fixture()
def no_session_env(monkeypatch):
    for var in _SESSION_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def no_telemetry(monkeypatch):
    monkeypatch.setattr(apply_mod, "make_fleet_budget", lambda *a, **k: None)
    monkeypatch.setattr(apply_mod, "flush_composition_record", lambda *a, **k: None)


def test_apply_refuses_when_no_session_id_anywhere(no_session_env, no_telemetry, bare_repo):
    exit_code, report = apply_mod.apply(session_id=None, repo_root=bare_repo)
    assert exit_code == apply_base.APPLY_EXIT_TRANSPORT_FAIL
    assert "no session id resolvable" in report["error"]
    assert "COORDINATOR_AGENT_SESSION" in report["error"]


def test_apply_resolves_native_launcher_session_env(
    no_session_env, no_telemetry, bare_repo, monkeypatch
):
    # The documented non-Claude convention: COORDINATOR_AGENT_VENDOR +
    # COORDINATOR_AGENT_SESSION (docs/reference/non-claude-session-identity.md).
    monkeypatch.setenv("COORDINATOR_AGENT_VENDOR", "mistral")
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", "vibe-opaque-1")
    exit_code, report = apply_mod.apply(session_id=None, repo_root=bare_repo)
    assert exit_code == apply_base.APPLY_EXIT_OK
    assert report["landed"] == []


def test_apply_passes_continue_on_error_to_execute_directives(
    no_session_env, no_telemetry, bare_repo, monkeypatch
):
    monkeypatch.setenv("COORDINATOR_AGENT_SESSION", "vibe-opaque-1")
    captured: dict[str, Any] = {}
    real = apply_base.execute_directives

    def _capturing(*args, **kwargs):
        captured.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(apply_base, "execute_directives", _capturing)
    exit_code, _report = apply_mod.apply(session_id=None, repo_root=bare_repo)
    assert exit_code == apply_base.APPLY_EXIT_OK
    assert captured["continue_on_error"] is True
