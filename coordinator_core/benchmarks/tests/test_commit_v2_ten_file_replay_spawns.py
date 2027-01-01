"""The ten-file replay harness lands its commit in a clone and leaves the source repository alone."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

import pytest

from coordinator_core.benchmarks import commit_v2_ten_file_replay as replay
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _commit(repo: Path, files: int, value: int) -> str:
    for i in range(files):
        (repo / f"m{i}.py").write_text(f"VALUE = {value}\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"v{value}")
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def source(tmp_path: Path, monkeypatch):
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@t.example")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    monkeypatch.setenv("COORDINATOR_SCRATCH_ROOT_PIN", str(tmp_path / "scratch"))
    return repo


def _args(repo: Path, base: str, target: str) -> argparse.Namespace:
    return argparse.Namespace(repo=str(repo), base=base, target=target, door="handler", engine_ref=None)


def _state(repo: Path) -> tuple:
    return (
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "for-each-ref"),
        (repo / ".git" / "index").read_bytes(),
    )


def test_replay_commits_ten_files_and_leaves_the_source_untouched(source: Path, tmp_path: Path):
    base = _commit(source, 10, 1)
    _git(source, "repack", "-q", "-d")
    target = _commit(source, 10, 2)
    _git(source, "repack", "-q", "-d")
    # A shallow source is the case `git clone --local` silently repacks.
    (source / ".git" / "shallow").write_text(base + "\n", encoding="utf-8", newline="\n")
    before = _state(source)

    result = replay.run(_args(source, base, target))

    assert result["committed"] is True, result
    assert result["packs"] == 2
    assert result["sha"] and result["budget_s"] == replay.DISPATCH_TIMEOUT_SECS
    assert Path(result["engine_path"]).is_relative_to(replay.ENGINE_ROOT)
    assert {"import_closure_gate", "landed_names_gate"} <= {r["gate"] for r in result["gates"]}
    assert all(set(r) == {"gate", "process_ms", "wall_ms", "spawns"} for r in result["gates"])
    assert all(r["wall_ms"] is not None for r in result["gates"])
    assert _state(source) == before
    assert not list((tmp_path / "scratch" / "throwaway.noindex" / source.name).iterdir())


def test_replay_refuses_a_set_that_is_not_ten(source: Path, tmp_path: Path):
    base = _commit(source, 9, 1)
    target = _commit(source, 9, 2)

    with pytest.raises(RuntimeError, match="exactly 10"):
        replay.run(_args(source, base, target))

    assert not (tmp_path / "scratch").exists()


def test_replay_refuses_an_engine_ref_for_the_live_door():
    with pytest.raises(SystemExit) as refused:
        replay.main(["--door", "live", "--engine-ref", "HEAD"])

    assert refused.value.code == 2
