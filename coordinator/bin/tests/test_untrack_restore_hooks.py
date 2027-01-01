"""The installed post-merge and post-checkout hooks keep an untracked file on a box that pulls the commit."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.untrack_rows import untrack_trailers
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

BIN = Path(__file__).resolve().parents[1]
KEPT = "state/warp/run x/blob a.json"


def _installer():
    sys.path.insert(0, str(BIN / "lib"))
    spec = importlib.util.spec_from_file_location("git_hook_install_under_test", BIN / "lib" / "git_hook_install.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._resolve_coord_bin = lambda bin_dir, name, **kw: str(BIN)
    return module


def _git(cwd: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
        capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def boxes(tmp_path: Path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    first, second = tmp_path / "first", tmp_path / "second"
    _git(tmp_path, "clone", "-q", str(origin), str(first))
    (first / KEPT).parent.mkdir(parents=True)
    (first / KEPT).write_bytes(b"payload\n")
    _git(first, "add", "-f", "-A")
    _git(first, "commit", "-q", "-m", "seed")
    _git(first, "push", "-q", "origin", "HEAD")
    _git(tmp_path, "clone", "-q", str(origin), str(second))
    _git(first, "rm", "-q", "--cached", "--", KEPT)
    _git(first, "commit", "-q", "-m", "untrack\n\n" + "\n".join(untrack_trailers([KEPT])) + "\n")
    _git(first, "push", "-q", "origin", "HEAD")
    return first, second


def test_the_installer_writes_both_hooks_and_a_fast_forward_pull_keeps_the_file(boxes) -> None:
    _first, second = boxes
    installer = _installer()
    outcome: list = []
    installer.ensure_untrack_restore_hooks(str(BIN), root=str(second), outcome=outcome)
    hooks = second / ".git" / "hooks"
    assert (hooks / "post-merge").is_file() and (hooks / "post-checkout").is_file(), outcome
    _git(second, "pull", "-q", "--ff-only")
    assert (second / KEPT).read_bytes() == b"payload\n"
    assert _git(second, "ls-files", "--", KEPT) == ""


def test_pull_rebase_keeps_the_file(boxes) -> None:
    _first, second = boxes
    _installer().ensure_untrack_restore_hooks(str(BIN), root=str(second), outcome=[])
    _git(second, "pull", "-q", "--rebase")
    assert (second / KEPT).read_bytes() == b"payload\n"
