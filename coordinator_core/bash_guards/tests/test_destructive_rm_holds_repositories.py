"""Which recursive deletes are refused around whole repositories, asked of real folders: a parent of repositories,
pieces of a git store, links, and the throwaway clones that must stay free. Commands are question text; nothing runs
them."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, List, Optional

import pytest

from coordinator_core import machine_resolver
from coordinator_core.bash_guards import _dc_rm, _rm_repo_lookup, destructive_rm_support
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NOT_YET = pytest.mark.xfail(strict=True, reason="allowed today: the history in it exists nowhere else")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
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

    _repo(base / "parent" / "one")
    _repo(base / "parent" / "deeper" / "two")
    _git(base, "clone", "-q", "--bare", str(repo), str(out / "bare"))
    _repo(out / "sep", "--separate-git-dir", str(out / "store"))
    _git(repo, "worktree", "add", "-q", str(out / "linked"), "-b", "side")
    _write(out / "linked" / "w" / "new.txt")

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
    pytest.param("parent", marks=_NOT_YET, id="a-folder-of-unregistered-repositories"),
    pytest.param("parent/deeper", marks=_NOT_YET, id="the-same-one-level-down"),
    pytest.param("out/bare/objects", marks=_NOT_YET, id="the-objects-of-a-bare-repository"),
    pytest.param("out/bare/refs", marks=_NOT_YET, id="the-refs-of-a-bare-repository"),
    pytest.param("out/store", marks=_NOT_YET, id="a-separate-git-dir"),
    pytest.param("out/store/objects", marks=_NOT_YET, id="the-objects-of-a-separate-git-dir"),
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
    pytest.param("build-root/job/clone", id="a-clone-under-the-build-root-that-holds-nothing-of-its-own", marks=(
        pytest.mark.xfail(strict=True, reason="refused today: only a repository's own scratch folder asks this"))),
    "repo/clean", "out/plain", "out/rootlink/clean",
])
def test_what_is_lost_without_harm_stays_free(refused, target: str) -> None:
    assert refused(target) is None


@pytest.mark.parametrize("target", ["out/link", "out/rootlink"])
def test_a_link_itself_is_free_and_a_junction_is_refused(refused, target: str) -> None:
    """Several Windows programs delete through a junction, so the guard's refusal there is wanted."""
    assert bool(refused(target)) == (os.name == "nt")
