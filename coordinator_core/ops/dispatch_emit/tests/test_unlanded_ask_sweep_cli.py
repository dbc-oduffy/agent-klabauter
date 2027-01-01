"""unlanded_ask_sweep CLI: resolves its repo, ticks once from a cold cache and prints the actions as JSON."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import unlanded_ask, unlanded_ask_sweep
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.complete

REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def git_root(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    git_setup.run(["git", "init", "-q"], cwd=str(root), check=True, **no_console_creationflags())
    return root


def test_repo_argument_is_ticked_after_a_reset_and_the_actions_are_printed(git_root, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(unlanded_ask, "reset", lambda: calls.append("reset"))
    monkeypatch.setattr(unlanded_ask, "tick", lambda root: calls.append(("tick", Path(root))) or [{"action": "auto-closed", "run_id": "r", "sha": "a" * 40}])

    assert unlanded_ask_sweep.main(["--repo", str(git_root)]) == 0

    assert calls[0] == "reset" and calls[1][0] == "tick" and calls[1][1].resolve() == git_root.resolve()
    assert json.loads(capsys.readouterr().out) == [{"action": "auto-closed", "run_id": "r", "sha": "a" * 40}]


def test_default_repo_is_the_main_worktree_of_the_cwd(git_root, monkeypatch, capsys):
    seen = []
    monkeypatch.setattr(unlanded_ask, "tick", lambda root: seen.append(Path(root)) or [])
    monkeypatch.chdir(git_root)

    assert unlanded_ask_sweep.main([]) == 0

    assert seen[0].resolve() == git_root.resolve()
    assert json.loads(capsys.readouterr().out) == []


def test_module_entry_point_prints_a_json_list_for_a_repo_with_no_runs(git_root, tmp_path):
    import os

    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(tmp_path / "settings"), "PYTHONPATH": str(REPO_ROOT)}
    done = subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.dispatch_emit.unlanded_ask_sweep", "--repo", str(git_root)],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=180, **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1]) == []


def test_a_checkout_on_hold_is_left_alone_and_told(git_root, monkeypatch, capsys):
    hold = git_root / ".coordinator-local" / "automatic-recovery.hold"
    hold.parent.mkdir()
    hold.write_text("held\n", encoding="utf-8")
    monkeypatch.setattr(unlanded_ask, "tick", lambda root: pytest.fail("ticked on hold"))

    assert unlanded_ask_sweep.main(["--repo", str(git_root)]) == 3

    said = capsys.readouterr()
    assert said.out == "" and "on hold" in said.err
