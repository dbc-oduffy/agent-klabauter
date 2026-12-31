"""The distillation log as HEAD holds it, and the runs a PRESERVE row holds."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.distill import warp_consumed as wc
from coordinator_core.testing import git_setup
from coordinator_core.distill.log_store import CANONICAL_LOG_RELPATH, SHARD_DIR_RELPATH
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.spawns_process


def _git(root: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True, capture_output=True,
        **no_console_creationflags(),
    )


def _row(run: str, fate: str = "EPHEMERAL") -> str:
    return f"- state/warp/{run}/ -> {fate}, a reason (run: d1)\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    log = tmp_path / CANONICAL_LOG_RELPATH
    log.parent.mkdir(parents=True)
    log.write_text("## Run d1\n" + _row("old"), encoding="utf-8")
    shard = tmp_path / SHARD_DIR_RELPATH / "2026-12.md"
    shard.parent.mkdir(parents=True)
    shard.write_text("## Run d1\n" + _row("sharded"), encoding="utf-8")
    return tmp_path


def test_only_committed_rows_are_read_from_the_file_and_its_shards(repo: Path) -> None:
    assert wc.read_committed_log_rows(repo) == []
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "log")
    with (repo / CANONICAL_LOG_RELPATH).open("a", encoding="utf-8") as fh:
        fh.write(_row("later"))
    assert wc.consumed_run_names(wc.read_committed_log_rows(repo)) == {"old", "sharded"}
    assert wc.consumed_run_names(wc.read_log_rows(repo)) == {"old", "sharded", "later"}


def test_a_preserve_row_anywhere_under_a_run_holds_it(repo: Path) -> None:
    with (repo / CANONICAL_LOG_RELPATH).open("a", encoding="utf-8") as fh:
        fh.write("- state/warp/kept/requirements.md -> PRESERVE, still read (run: d1)\n")
    assert wc.held_run_names(wc.read_log_rows(repo)) == {"kept"}
