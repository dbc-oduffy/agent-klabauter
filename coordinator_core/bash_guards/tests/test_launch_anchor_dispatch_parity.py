"""What anchor `hooks.dispatch_event` judges a `git merge` against.

With no session-start record, `resolve_launch_anchor` reads `CLAUDE_PROJECT_DIR` of the
evaluating process: a merge is refused only when that names another repo than the cwd.
"""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest

from coordinator_core.bash_guards import _write_bump_applicability as applicability
from coordinator_core.testing import git_setup
from coordinator_core.hooks import event_dispatch
from coordinator_core.subagent_sandbox import engine as _sandbox_engine
from coordinator_core.testing.home_sandbox import sandbox_home
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _repo(root: Path) -> Path:
    root.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"),
    ):
        git_setup.run(["git", *args], cwd=root, check=True, capture_output=True, **no_console_creationflags())
    return root


@pytest.fixture
def repos(monkeypatch, tmp_path):
    for var in ("CLAUDE_PROJECT_DIR", "CLAUDE_HOME", "MACHINE_LOCAL_REGISTRY_DIR"):
        monkeypatch.delenv(var, raising=False)
    sandbox_home(monkeypatch, tmp_path / "home")
    settings = tmp_path / "settings-home"
    settings.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("MACHINE_LOCAL_COORDINATOR_FEATURE_OUT_OF_REPO_WRITE_BLOCK", "on")
    fake_temp = tmp_path / "not-the-system-temp"
    fake_temp.mkdir()
    monkeypatch.setattr(applicability.tempfile, "gettempdir", lambda: str(fake_temp))
    monkeypatch.setattr(applicability, "_posix_tmp_literal", lambda: str(fake_temp))
    _sandbox_engine.reset_resolve_git_root_cache()
    yield _repo(tmp_path / "parity-repo"), _repo(tmp_path / "launched-elsewhere")
    _sandbox_engine.reset_resolve_git_root_cache()


def _merge(cwd: Path) -> str:
    out = event_dispatch.dispatch_event(
        {
            "hook_event_name": "PreToolUse",
            "session_id": f"parity-nat-{uuid.uuid4().hex[:16]}",
            "cwd": str(cwd),
            "tool_name": "Bash",
            "tool_input": {"command": "git merge main"},
        }
    )
    return json.dumps(out)


def test_no_anchor_in_the_evaluating_process_allows_the_merge(repos):
    cwd, _ = repos
    assert '"deny"' not in _merge(cwd)


def test_a_session_whose_own_repo_is_the_cwd_may_merge(repos, monkeypatch):
    cwd, _ = repos
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(cwd))
    assert '"deny"' not in _merge(cwd)


def test_an_anchor_in_another_repo_refuses_the_merge(repos, monkeypatch):
    cwd, other = repos
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(other))
    out = _merge(cwd)
    assert '"deny"' in out
    assert "launched-elsewhere" in out
