"""A subagent's `git remote add|remove|rm|set-url` on a repo under scratch is admitted; elsewhere it stays denied."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_subagent_destructive_action as guard


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.fixture
def machine_scratch(tmp_path: Path, monkeypatch) -> Path:
    from coordinator_core import machine_resolver

    root = tmp_path / "machine-scratch"
    (root / "mc05-c2" / "clone" / ".git").mkdir(parents=True)
    monkeypatch.setattr(
        machine_resolver,
        "registry_get",
        lambda key: str(root) if key == "paths.scratch_root" else None,
    )
    return root


def _run(command: str, cwd: Path):
    return guard.check(
        {
            "tool_name": "Bash",
            "tool_input": {"command": command},
            "session_id": "sess-remote-scratch",
            "agent_id": "deadbeef0123",
            "agent_type": "coordinator:executor",
            "cwd": str(cwd),
        }
    )


def _denied(result) -> bool:
    return bool(result) and "git remote" in str(result)


@pytest.mark.parametrize(
    "tail",
    ["remove origin", "rm origin", "set-url origin /x/y", "add up /x/y"],
)
def test_remote_edit_on_machine_scratch_clone_admitted(repo, machine_scratch, tail) -> None:
    clone = (machine_scratch / "mc05-c2" / "clone").as_posix()
    assert not _denied(_run(f"git -C {clone} remote {tail}", repo))


def test_remote_remove_from_cwd_in_scratch_clone_admitted(repo, machine_scratch) -> None:
    assert not _denied(_run("git remote remove origin", machine_scratch / "mc05-c2" / "clone"))


def test_remote_remove_in_repo_scratch_clone_admitted(repo) -> None:
    (repo / "scratch" / "clone" / ".git").mkdir(parents=True)
    assert not _denied(_run("git -C scratch/clone remote remove origin", repo))


@pytest.mark.parametrize("tail", ["remove origin", "rm origin", "set-url origin /x/y", "add up /x/y"])
def test_remote_edit_outside_scratch_keeps_denial(repo, machine_scratch, tmp_path, tail) -> None:
    other = tmp_path / "elsewhere" / "clone"
    (other / ".git").mkdir(parents=True)
    assert _denied(_run(f"git -C {other.as_posix()} remote {tail}", repo))
    assert _denied(_run(f"git remote {tail}", repo))


def test_remote_remove_dotdot_escape_denied(repo, machine_scratch) -> None:
    assert _denied(_run(f"git -C {machine_scratch.as_posix()}/mc05-c2/../../repo remote remove origin", repo))


def test_remote_remove_with_cd_or_git_dir_repoint_denied(repo, machine_scratch) -> None:
    clone = (machine_scratch / "mc05-c2" / "clone").as_posix()
    assert _denied(_run(f"git --git-dir={clone}/.git -C {clone} remote remove origin", repo))
    assert _denied(_run(f"git -C {clone} -C {repo.as_posix()} remote remove origin", repo))


def test_unset_machine_scratch_root_denies(repo, tmp_path, monkeypatch) -> None:
    from coordinator_core import machine_resolver

    clone = tmp_path / "machine-scratch" / "mc05-c2" / "clone"
    (clone / ".git").mkdir(parents=True)
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key: None)
    assert _denied(_run(f"git -C {clone.as_posix()} remote remove origin", repo))
