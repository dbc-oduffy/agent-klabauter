"""The destructive-rm check finds a target's repository by looking for `.git`: no git start for a folder outside any,
one per repository inside. Commands are question text; nothing runs them."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, List, Optional

import pytest

from coordinator_core.bash_guards import _dc_git_probe, _dc_rm, _rm_repo_lookup
from coordinator_core.testing import git_setup
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _git(cwd: Path, *args: str) -> None:
    git_setup.run(["git", *args], cwd=cwd, check=True, capture_output=True, **no_console_creationflags())


def _repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    for n in range(50):
        (root / ("d%02d" % n)).mkdir()
        (root / ("d%02d" % n) / "f.txt").write_text("x\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    return root


def _folders(parent: Path, count: int = 50) -> List[Path]:
    made = [parent / ("run-%02d" % n) for n in range(count)]
    for folder in made:
        folder.mkdir(parents=True)
        (folder / "f.txt").write_text("x\n", encoding="utf-8")
    return made


@pytest.fixture
def asked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> List[List[str]]:
    """The git questions of the check. The temp folder's own exemption is off, or no target would be looked at."""
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    for name in _rm_repo_lookup._GIT_DISCOVERY_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_dc_rm, "_resolves_under_repo_scratch", lambda _path: False)
    monkeypatch.setattr(_dc_rm, "_rm_flush_touch", lambda *_a, **_k: None)
    seen: List[List[str]] = []
    real = _dc_git_probe._run_git
    monkeypatch.setattr(_dc_git_probe, "_run_git", lambda args, *a, **k: seen.append(args) or real(args, *a, **k))
    _dc_git_probe._git_probe_unanswered.set(False)
    return seen


def _reason(command: str, cwd: Path, tool: str = "Bash") -> Optional[str]:
    verdict: Any = envelope_of(
        _dc_rm.check_destructive_rm(command, session_id="asker", payload={"cwd": str(cwd), "tool_name": tool})
    )
    return verdict and verdict["hookSpecificOutput"]["permissionDecisionReason"]


def _rm(folders: List[Path]) -> str:
    return "rm -rf " + " ".join("'%s'" % f.as_posix() for f in folders)


def _ps_lines(folders: List[Path]) -> str:
    return "\n".join("Remove-Item -Recurse -Force -Confirm:$false -LiteralPath '%s'" % f for f in folders)


@pytest.mark.parametrize("count", [1, 50])
@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_folders_outside_any_repository_start_no_git(
    tmp_path: Path, asked: List[List[str]], count: int, tool: str
) -> None:
    folders = _folders(tmp_path / "plain", count)
    command = _rm(folders) if tool == "Bash" else _ps_lines(folders)
    assert _reason(command, tmp_path, tool) is None
    assert asked == []
    assert not _dc_git_probe._git_probe_unanswered.get()


def test_the_46_lines_at_several_depths_start_no_git(tmp_path: Path, asked: List[List[str]]) -> None:
    folders = _folders(tmp_path / "plain", 39)
    for depth in range(1, 8):
        folders += _folders(tmp_path.joinpath("plain", "x%d" % depth, *["s"] * min(depth, 5)), 1)
    assert len(folders) == 46
    assert _reason(_ps_lines(folders), tmp_path, "PowerShell") is None
    assert asked == []


def test_a_repository_root_among_them_is_refused_by_name(tmp_path: Path, asked: List[List[str]]) -> None:
    folders = _folders(tmp_path / "plain")
    root = _repo(tmp_path / "plain" / "kept")
    said = _reason(_rm(folders[:25] + [root] + folders[25:]), tmp_path) or ""
    assert "ROOT of a git repository" in said and root.as_posix() in said


def test_folders_of_one_repository_cost_the_same_as_one(tmp_path: Path, asked: List[List[str]]) -> None:
    root = _repo(tmp_path / "repo")
    folders = [root / ("d%02d" % n) for n in range(50)]
    assert _reason(_rm(folders[:1]), root) is None
    one = len(asked)
    asked.clear()
    assert _reason(_rm(folders), root) is None
    assert 0 < len(asked) == one
    (root / "d49" / "new.txt").write_text("x\n", encoding="utf-8")
    assert "d49/new.txt" in (_reason(_rm(folders), root) or "")


def test_two_repositories_never_share_one_answer(tmp_path: Path, asked: List[List[str]]) -> None:
    clean, dirty = _repo(tmp_path / "clean"), _repo(tmp_path / "dirty")
    (dirty / "d01" / "new.txt").write_text("x\n", encoding="utf-8")
    targets = [clean / "d01", clean / "d02", dirty / "d01"]
    assert "d01/new.txt" in (_reason(_rm(targets), clean) or "")
    assert _reason(_rm(targets[:2] + [dirty / "d02"]), clean) is None


def test_a_folder_reached_through_a_link_into_a_repository_is_refused(tmp_path: Path, asked: List[List[str]]) -> None:
    root = _repo(tmp_path / "repo")
    (root / "d01" / "deep").mkdir()
    (root / "d01" / "deep" / "new.txt").write_text("x\n", encoding="utf-8")
    plain = tmp_path / "plain"
    plain.mkdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(root / "d01"), str(plain / "link"))
    else:
        (plain / "link").symlink_to(root / "d01", target_is_directory=True)
    assert "new.txt" in (_reason(_rm([plain / "link" / "deep"]), plain) or "")


@pytest.mark.parametrize("failing", [".git", "HEAD"])
def test_a_failed_lookup_asks_git(
    tmp_path: Path, asked: List[List[str]], monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    root = _repo(tmp_path / "repo")
    plain = _folders(tmp_path / "plain", 1)[0]
    real = os.stat

    def stat(path: Any, *a: Any, **k: Any) -> os.stat_result:
        if str(path).replace("\\", "/") in (plain.as_posix() + "/" + failing, root.as_posix() + "/" + failing):
            raise PermissionError(13, "denied", str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(_rm_repo_lookup.os, "stat", stat)
    assert _reason(_rm([plain]), tmp_path) is None
    assert [args for args in asked if plain.as_posix() in args]
    (root / "d00" / "new.txt").write_text("x\n", encoding="utf-8")
    assert "d00/new.txt" in (_reason(_rm([root / "d00"]), tmp_path) or "")


def test_the_folder_is_looked_at_once(
    tmp_path: Path, asked: List[List[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    folders = _folders(tmp_path / "plain")
    looked: List[str] = []
    real = _rm_repo_lookup._there
    monkeypatch.setattr(_rm_repo_lookup, "_there", lambda path: looked.append(path) or real(path))
    assert _reason(_rm(folders), tmp_path) is None
    assert looked and len(looked) == len(set(looked))


def test_a_linked_worktree_and_a_folder_in_it(tmp_path: Path, asked: List[List[str]]) -> None:
    root = _repo(tmp_path / "repo")
    tree = tmp_path / "tree"
    _git(root, "worktree", "add", "-q", str(tree), "-b", "side")
    assert "this worktree's own uncommitted work" in (_reason(_rm([tree]), tmp_path) or "")
    assert _reason(_rm([tree / "d00"]), tmp_path) is None
    (tree / "d00" / "new.txt").write_text("x\n", encoding="utf-8")
    assert "d00/new.txt" in (_reason(_rm([tree / "d00"]), tmp_path) or "")


def test_a_submodule_and_a_folder_in_it(tmp_path: Path, asked: List[List[str]]) -> None:
    root, source = _repo(tmp_path / "repo"), _repo(tmp_path / "source")
    _git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
    _git(root, "commit", "-qm", "sub")
    assert (root / "sub" / ".git").is_file()
    assert "ROOT of a git repository" in (_reason(_rm([root / "sub"]), tmp_path) or "")
    assert _reason(_rm([root / "sub" / "d00"]), tmp_path) is None
    (root / "sub" / "d00" / "new.txt").write_text("x\n", encoding="utf-8")
    assert "d00/new.txt" in (_reason(_rm([root / "sub" / "d00"]), tmp_path) or "")


def test_a_bare_repository(tmp_path: Path, asked: List[List[str]]) -> None:
    bare = tmp_path / "store"
    bare.mkdir()
    _git(bare, "init", "-q", "--bare")
    assert "ROOT of a git repository" in (_reason(_rm([bare]), tmp_path) or "")


def test_an_empty_git_folder_does_not_hide_the_repository_above(tmp_path: Path, asked: List[List[str]]) -> None:
    root = _repo(tmp_path / "repo")
    (root / "d00" / ".git").mkdir()
    (root / "d00" / "new.txt").write_text("x\n", encoding="utf-8")
    assert "d00/new.txt" in (_reason(_rm([root / "d00"]), tmp_path) or "")


def test_a_git_environment_variable_keeps_git(
    tmp_path: Path, asked: List[List[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path / "repo")
    (root / "d00" / "new.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(root))
    assert _reason(_rm([root / "d00"]), tmp_path) is None
    assert [args for args in asked if (root / "d00").as_posix() in args]
