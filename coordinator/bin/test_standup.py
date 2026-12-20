from __future__ import annotations

import os
import subprocess
import sys

import pytest

from coordinator_core.win_portability import no_console_creationflags
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(SCRIPT_DIR, "standup.py")
PYTHON = sys.executable


def _make_git_repo(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "test@example.com"],
        ["git", "config", "user.name", "Test"],
        ["git", "commit", "-q", "--allow-empty", "-m", "init"],
    ):
        r = subprocess.run(cmd, cwd=path, capture_output=True, text=True, **no_console_creationflags())
        if r.returncode != 0:
            raise RuntimeError(f"FATAL: git setup failed in {path}: {r.stderr}")


def _run_helper(cwd):
    r = subprocess.run(
        [PYTHON, HELPER],
        cwd=cwd,
        capture_output=True,
        text=True,
        **no_console_creationflags(),
    )
    return r.returncode, r.stdout, r.stderr


def test_state_root_child_runs_with_p_so_the_cwd_never_outranks_the_engine(tmp_path: Path, monkeypatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("standup_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = tmp_path / "engine"
    engine.mkdir()
    seen = {}

    class Done:
        returncode = 0
        stdout = "/x\n"
        stderr = ""

    monkeypatch.setattr(module, "_resolve_agent_klabauter_root_silent", lambda: str(engine))
    monkeypatch.setattr(module.subprocess, "run", lambda argv, **kw: seen.update(argv=argv, env=kw["env"]) or Done())
    assert module._resolve_state_root("--x") == "/x"
    assert seen["argv"][1:4] == ["-P", "-m", "coordinator_core.state_root"]
    assert seen["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(engine)


def test_no_bash_literal_in_source() -> None:
    with open(HELPER, "r", encoding="utf-8") as fh:
        source = fh.read()
    assert '"bash"' not in source and "'bash'" not in source


def test_not_a_git_repo_hard_errors(tmp_path: Path) -> None:
    nogit_dir = tmp_path / "nogit"
    nogit_dir.mkdir()
    code, so, se = _run_helper(str(nogit_dir))
    assert code == 1
    assert "not inside a git repository" in se


def test_fresh_git_repo_emits_all_sections(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_git_repo(str(repo))
    code, so, se = _run_helper(str(repo))
    assert code == 0
    assert "> Baseline:" in so
    assert "== Commits today ==" in so
    assert "== Files changed by dir ==" in so
    assert "== Handoffs touched today ==" in so
    assert "== Todo files touched today ==" in so
    assert "== Active handoffs ==" in so
