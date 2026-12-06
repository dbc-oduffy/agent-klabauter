"""run_live spawns two git status reads and the command, and nothing else (no clone, copy or checkout)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import live_tree_run as ltr
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

ENV = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, **no_console_creationflags(),
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _record(monkeypatch: pytest.MonkeyPatch) -> list:
    seen: list = []
    real = subprocess.Popen

    class Recording(real):
        def __init__(self, args, *a, **k):
            seen.append((list(args) if not isinstance(args, str) else [args], k.get("cwd"), k.get("shell")))
            super().__init__(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", Recording)
    return seen


def _subcommand(argv: list) -> str:
    if argv[0] != "git" and Path(argv[0]).stem != "git":
        return ""
    rest = iter(argv[1:])
    for a in rest:
        if a == "-c":
            next(rest, None)
        elif not a.startswith("-"):
            return a
    return ""


@pytest.mark.parametrize("code", ["pass", "import sys; sys.exit(1)"])
def test_two_status_reads_and_the_command_only(repo: Path, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    seen = _record(monkeypatch)
    command = [sys.executable, "-c", code]
    ltr.run_live(repo, command, (), timeout=60, env=ENV)
    spawned = [argv for argv, _, _ in seen]
    assert [a for a in spawned if a != command and _subcommand(a) != "status"] == []
    assert sum(1 for a in spawned if a == command) == 1
    assert sum(1 for a in spawned if a != command and _subcommand(a) == "status") == 2
    assert spawned[0] != command and spawned[-1] != command
    assert all(not shell for _, _, shell in seen)


def test_the_command_runs_at_the_live_root_with_no_pythonpath_added(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _record(monkeypatch)
    probe = "import os, sys; print(os.getcwd()); print(os.environ.get('PYTHONPATH', ''))"
    env = {k: v for k, v in ENV.items() if k != "PYTHONPATH"}
    ran = ltr.run_live(repo, [sys.executable, "-c", probe], (), timeout=60, env=env)
    cwd, pythonpath = ran.output.splitlines()[:2]
    assert Path(cwd).resolve() == repo.resolve()
    assert pythonpath == ""
    assert any(Path(c).resolve() == repo.resolve() for _, c, _ in seen if c)
