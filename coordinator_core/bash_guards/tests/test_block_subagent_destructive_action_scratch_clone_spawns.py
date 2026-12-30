"""A subagent may not clone a local repository, however it spells the source or destination; a network clone of an absent destination still passes."""

from __future__ import annotations

import subprocess

import pytest

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

from coordinator_core.bash_guards import block_subagent_destructive_action as guard
from coordinator_core.testing import git_setup


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "scratch").mkdir()
    (root / "sub" / "deep").mkdir(parents=True)
    (tmp_path / "other" / ".git").mkdir(parents=True)
    return root


def _run(command, cwd):
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess-clone",
        "agent_id": "deadbeef0123",
        "agent_type": "coordinator:executor",
    }
    if cwd is not None:
        payload["cwd"] = str(cwd)
    return guard.check(payload)


def _p(path):
    return str(path).replace("\\", "/")


def _git(*args, cwd):
    git_setup.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.fixture
def source(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _git("init", "-q", cwd=src)
    (src / "a.txt").write_text("a")
    _git("add", "a.txt", cwd=src)
    _git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init", cwd=src)
    return src


def test_real_local_source_clone_is_denied_into_any_destination(repo, source, tmp_path):
    empty = tmp_path / "out" / "empty"
    empty.mkdir(parents=True)
    absent = tmp_path / "out" / "absent"
    for dest in (empty, absent):
        result = _run(f"git clone {_p(source)} {_p(dest)}", repo)
        assert result is not None
        assert "git clone (of a local repository)" in result.summary
    assert _run(f"git clone {_p(source)} fresh", repo) is not None


@pytest.mark.parametrize("opt", ["--template=/x", "--separate-git-dir=/x/g", "-u /x", "--upload-pack=/x", "-c core.hooksPath=/x"])
def test_refused_options_stay_refused_for_an_empty_dest(repo, source, tmp_path, opt):
    dest = tmp_path / "out" / "empty2"
    dest.mkdir(parents=True)
    assert _run(f"git clone {opt} {_p(source)} {_p(dest)}", repo) is not None


@pytest.mark.parametrize("spelling", ["F:/dev/example-game-repo/clones/x", "F:\\dev\\example-game-repo\\clones\\x", "'F:\\dev\\x'"])
def test_drive_letter_dest_does_not_hide_a_local_source(repo, source, spelling):
    assert _run(f"git clone {_p(source)} {spelling}", repo) is not None
    assert "F:" not in {entry.name for entry in repo.iterdir()}
