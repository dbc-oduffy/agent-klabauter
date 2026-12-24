"""coordinator-safe-commit's peer-contest gate stays silent in a checkout no session hub names, and still warns when an existing hub is unreadable."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import pathlib
import subprocess

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BIN_DIR = pathlib.Path(__file__).resolve().parent.parent
_SELF = "self-session"
_WARNING = "peer-contest check could not complete"


def _load_cli_module():
    loader = importlib.machinery.SourceFileLoader(
        "coordinator_safe_commit", str(_BIN_DIR / "coordinator-safe-commit.py")
    )
    spec = importlib.util.spec_from_loader("coordinator_safe_commit", loader)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    loader.exec_module(mod)
    return mod


def _git(repo, *args) -> str:
    return git_setup.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def clone(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "seed.txt").write_text("seed", encoding="utf-8")
    _git(tmp_path, "add", "seed.txt")
    _git(tmp_path, "commit", "-q", "-m", "seed")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", _SELF)
    return tmp_path


def test_isolated_clone_with_no_session_hub_gets_no_peer_contest_warning(clone, capsys):
    mod = _load_cli_module()
    (clone / "seed.txt").write_text("changed", encoding="utf-8")
    hub = clone / ".coordinator-local" / "coordinator-sessions"
    assert not hub.exists()

    mod._refuse_contested_pathspec(["seed.txt"], str(clone))

    assert _WARNING not in capsys.readouterr().err


def test_unreadable_session_hub_still_warns(clone, capsys):
    mod = _load_cli_module()
    hub = clone / ".coordinator-local" / "coordinator-sessions"
    hub.mkdir(parents=True)
    hub.chmod(0)
    try:
        if os.access(hub, os.R_OK):
            pytest.skip("permissions not enforced for this user")
        mod._refuse_contested_pathspec(["seed.txt"], str(clone))
        assert _WARNING in capsys.readouterr().err
    finally:
        hub.chmod(0o755)
