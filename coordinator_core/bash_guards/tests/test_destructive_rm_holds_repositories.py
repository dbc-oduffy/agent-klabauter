"""Which recursive deletes are refused around whole repositories, asked of real folders: a parent of repositories,
pieces of a git store, links, and the throwaway clones that must stay free. Commands are question text; nothing runs
them."""

from __future__ import annotations

import contextlib
import os
import subprocess
from pathlib import Path
from typing import Any, List, Optional

import pytest

from coordinator_core import machine_resolver
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import _dc_rm, _rm_repo_lookup, destructive_rm_support
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]



def _git(cwd: Path, *args: str) -> None:
    git_setup.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, **no_console_creationflags(),
    )


def _write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n", encoding="utf-8")


def _repo(root: Path, *init: str) -> Path:
    _write(root / "clean" / "f.txt")
    _git(root, "init", "-q", *init)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "seed")
    _write(root / "sub" / "deep" / "new.txt")
    return root


def _link(at: Path, to: Path) -> None:
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(to), str(at))
    else:
        at.symlink_to(to, target_is_directory=True)


@pytest.fixture(scope="module")
def tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("holds")
    repo, out = _repo(base / "repo"), base / "out"
    (out / "plain").mkdir(parents=True)
    _repo(repo / "inner")
    (repo / "empty" / ".git").mkdir(parents=True)
    _write(repo / "empty" / "w" / "new.txt")
    _link(out / "link", repo / "sub")
    _link(out / "tolink", out / "link")
    _link(out / "rootlink", repo)

    (base / "parent" / "an-ordinary-one").mkdir(parents=True)
    _repo(base / "parent" / "one")
    _repo(base / "parent" / "deeper" / "two")
    _git(base, "clone", "-q", "--bare", str(repo), str(out / "bare"))
    _repo(out / "sep", "--separate-git-dir", str(out / "store"))
    _git(repo, "worktree", "add", "-q", str(out / "linked"), "-b", "side")
    _write(out / "linked" / "w" / "new.txt")

    _git(base, "clone", "-q", str(repo), str(base / "clones" / "pushed"))
    _git(repo, "worktree", "add", "-q", str(base / "trees" / "clean"), "-b", "other-side")
    (base / "hollow" / "none" / ".git").mkdir(parents=True)
    _git(base, "clone", "-q", str(repo), str(base / "stashed" / "one"))
    (base / "stashed" / "one" / "clean" / "f.txt").write_text("changed\n", encoding="utf-8")
    _git(base / "stashed" / "one", "stash", "-q")
    _git(base / "stashed" / "one", "pack-refs", "--all")
    for root in ("scratch-root", "build-root"):
        _git(base, "clone", "-q", str(repo), str(base / root / "job" / "clone"))
    _git(base, "clone", "-q", str(repo), str(base / "build-root" / "job" / "unpushed"))
    _git(base / "build-root" / "job" / "unpushed", "commit", "-q", "--allow-empty", "-m", "only here")
    return base


@pytest.fixture
def refused(tree: Path, monkeypatch: pytest.MonkeyPatch):
    """The temp folder's own exemption is off, or nothing below it would be looked at."""
    monkeypatch.delenv("COORDINATOR_ALLOW_RM", raising=False)
    for name in _rm_repo_lookup._GIT_DISCOVERY_ENV:
        monkeypatch.delenv(name, raising=False)
    roots = {"paths.scratch_root": str(tree / "scratch-root"), "paths.build_root": str(tree / "build-root")}
    monkeypatch.setattr(machine_resolver, "registry_get", lambda key, *_a, **_k: roots.get(key))
    monkeypatch.setattr(destructive_rm_support, "_resolves_under_temp_or_scratch_dir", lambda *_a, **_k: False)
    monkeypatch.setattr(_dc_rm, "_rm_flush_touch", lambda *_a, **_k: None)

    def ask(*targets: str) -> Optional[str]:
        command = "rm -rf " + " ".join("'%s/%s'" % (tree.as_posix(), t) for t in targets)
        verdict: Any = envelope_of(_dc_rm.check_destructive_rm(
            command, session_id="asker", payload={"cwd": str(tree), "tool_name": "Bash"}))
        return verdict and verdict["hookSpecificOutput"]["permissionDecisionReason"]

    return ask


@pytest.mark.parametrize("target", [
    pytest.param("parent", id="a-folder-of-unregistered-repositories"),
    pytest.param("parent/deeper", id="the-same-one-level-down"),
    pytest.param("out/bare/objects", id="the-objects-of-a-bare-repository"),
    pytest.param("out/bare/refs", id="the-refs-of-a-bare-repository"),
    pytest.param("out/store", id="a-separate-git-dir"),
    pytest.param("out/store/objects", id="the-objects-of-a-separate-git-dir"),
    pytest.param("stashed", id="a-folder-of-a-clone-with-a-packed-stash"),
    pytest.param("parent/one", id="an-unregistered-repository"),
    "build-root/job/unpushed",
    "repo", "repo/inner", "out/bare", "out/sep", "out/linked", "out/rootlink/",
    "repo/sub", "repo/inner/sub", "repo/empty", "repo/empty/w", "out/sep/sub", "out/linked/w",
    "out/link/", "out/link/deep", "out/tolink/deep", "out/rootlink/sub",
])
def test_what_git_cannot_bring_back_is_refused(refused, target: str) -> None:
    assert refused(target)
    assert refused("out/plain", target)


@pytest.mark.parametrize("target", [
    "scratch-root/job", "scratch-root/job/clone", "build-root/job",
    pytest.param("build-root/job/clone", id="a-clone-under-the-build-root-that-holds-nothing-of-its-own"),
    "repo/clean", "out/plain", "out/rootlink/clean",
    pytest.param("clones", id="a-folder-of-a-clone-that-holds-nothing-of-its-own"),
    pytest.param("trees", id="a-folder-of-a-clean-worktree"),
    pytest.param("hollow", id="an-empty-git-folder-is-no-repository"),
])
def test_what_is_lost_without_harm_stays_free(refused, target: str) -> None:
    assert refused(target) is None


def test_the_contents_and_the_link_with_a_slash_are_asked_too(refused, tree: Path) -> None:
    base = tree.as_posix()
    for command in ("rm -rf %s/parent/*", "rm -rf %s/out/bare/*", "rm -rf %s/parent/", "cd %s && rm -rf parent"):
        verdict = envelope_of(_dc_rm.check_destructive_rm(
            command % base, session_id="asker", payload={"cwd": base, "tool_name": "Bash"}))
        assert verdict and verdict["hookSpecificOutput"]["permissionDecision"] == "deny", command


def test_an_ordinary_folder_before_a_repository_does_not_end_the_look(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for folder in ("a/plain", "b/.git", "c/.git", "d"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "c" / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    scan, stat = os.scandir, os.stat

    @contextlib.contextmanager
    def in_order(folder):
        with scan(folder) as entries:
            yield sorted(entries, key=lambda entry: entry.name)

    def as_windows(path, *args, **kwargs):
        try:
            return stat(path, *args, **kwargs)
        except FileNotFoundError as exc:
            if not os.path.isdir(os.path.dirname(path)):
                exc.winerror = 3
            raise

    with monkeypatch.context() as patched:
        patched.setattr(_rm_repo_lookup.os, "scandir", in_order)
        patched.setattr(_rm_repo_lookup.os, "stat", as_windows)
        found, finished = _rm_repo_lookup.held_repositories(str(tmp_path))
    assert ([Path(f).name for f in found], finished) == (["c"], True)


def test_many_repositories_are_not_all_asked(refused, tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards import _rm_work_elsewhere

    assert refused("clones") is None
    asked = []
    monkeypatch.setattr(_rm_work_elsewhere, "clone_failure", lambda *a: asked.append(a) or [])
    for name in range(_rm_work_elsewhere._MOST_ASKED):
        (tree / "many" / str(name) / ".git").mkdir(parents=True)
        (tree / "many" / str(name) / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert refused("many") is None and len(asked) == _rm_work_elsewhere._MOST_ASKED
    (tree / "many" / "more" / ".git").mkdir(parents=True)
    (tree / "many" / "more" / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert "too many to check" in str(refused("many"))


def test_a_folder_too_large_to_look_through_is_allowed_and_told(refused, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_rm_repo_lookup, "_LOOK_ENTRIES", 0)
    _dc_rm._dc_git_probe._records_unread.set(False)
    assert refused("parent") is None and _dc_rm._dc_git_probe._records_unread.get()
    _dc_rm._dc_git_probe._records_unread.set(False)
    assert refused("out/plain") is None and not _dc_rm._dc_git_probe._records_unread.get()


@pytest.mark.parametrize("target", ["out/link", "out/rootlink"])
def test_a_link_itself_is_free_and_a_junction_is_refused(refused, target: str) -> None:
    """Several Windows programs delete through a junction, so the guard's refusal there is wanted."""
    assert bool(refused(target)) == (os.name == "nt")
