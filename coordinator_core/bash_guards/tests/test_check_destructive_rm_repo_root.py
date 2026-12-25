"""Regression tests for repo-ROOT targets in
``coordinator_core.bash_guards.dispatch_checks.check_destructive_rm``.

Subject: the 2026-07-31 ``~/.claude`` destruction. A probe-cleanup
``rm -rf ~/.Claude`` — believed to name a throwaway case-variant directory —
deleted the live ``~/.claude`` install, because APFS is case-insensitive and
the two spellings are one inode. The guard that exists precisely to stop this
ran and ALLOWED it.

Two independent defects, both fixed here, both pinned below.

  1. RESOLUTION (the root cause). The dirty-work branch resolved the owning
     repository from ``os.path.dirname(tgt_abs)`` — the target's PARENT —
     and ``continue``d when that came back non-zero. A checkout's parent is
     normally not itself a repo (``~`` for ``~/.claude``; the containing
     projects directory for an ordinary clone), so the branch silently
     skipped every repository ROOT in the fleet while correctly denying
     their SUBdirectories. The protection was not missing; it never ran on
     the paths with the most to lose. ``TestRepoRootIsDenied`` is the proof.

  2. IDENTITY. Root-ness must be decided on ``st_dev``/``st_ino``
     (``_is_same_dir``), never a string compare. ``os.path.normcase`` is an
     identity function off Windows, so on the very filesystem that caused
     this incident it reports ``.Claude`` and ``.claude`` as different paths
     — the guard would resolve the toplevel correctly and then fail to
     recognize that the target IS it. ``TestCaseVariantAliasing`` pins the
     aliasing case directly and is skipped on case-sensitive filesystems,
     where the alias cannot be constructed.

The deny is on IDENTITY, not dirty-state: ``TestCleanRepoRootStillDenied``
pins that a pristine worktree does not soften it, because deleting a root
takes the ``.git`` store (unpushed commits, stashes, reflog) and every
gitignored file — ``settings.json``, session state, credentials — none of
which any ``git status --porcelain`` row would have reported.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from coordinator_core.bash_guards import _dc_rm, destructive_rm_support
from coordinator_core.bash_guards.dispatch_checks import (
    _is_same_dir,
    check_destructive_rm,
)
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _git(*args: str, cwd: str) -> None:
    git_setup.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull},
    **no_console_creationflags())


def _make_repo(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    _git("init", "-q", cwd=path)
    _git("config", "user.email", "t@t.invalid", cwd=path)
    _git("config", "user.name", "t", cwd=path)
    with open(os.path.join(path, "tracked.txt"), "w", encoding="utf-8") as fh:
        fh.write("committed\n")
    _git("add", "tracked.txt", cwd=path)
    _git("commit", "-qm", "init", cwd=path)
    return path


def _denied(cmd: str) -> bool:
    return _enveloped(check_destructive_rm)(cmd) is not None


def _reason(cmd: str) -> str:
    out = _enveloped(check_destructive_rm)(cmd)
    assert out is not None, f"expected a deny for: {cmd}"
    return out["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.fixture()
def repo_outside_any_repo(tmp_path: Path) -> str:
    parent = tmp_path / "home"
    parent.mkdir()
    return _make_repo(str(parent / "checkout"))


class TestRepoRootIsDenied:
    def test_root_denied_though_parent_is_not_a_repo(self, repo_outside_any_repo) -> None:
        assert _denied(f"rm -rf {repo_outside_any_repo}")

    def test_deny_names_root_ness_and_the_store(self, repo_outside_any_repo) -> None:
        reason = _reason(f"rm -rf {repo_outside_any_repo}")
        assert "ROOT of a git repository" in reason
        assert ".git store" in reason

    def test_subdirectory_of_same_repo_still_denied(self, repo_outside_any_repo) -> None:
        sub = os.path.join(repo_outside_any_repo, "sub")
        os.makedirs(sub)
        with open(os.path.join(sub, "untracked.txt"), "w", encoding="utf-8") as fh:
            fh.write("uncommitted\n")
        assert _denied(f"rm -rf {sub}")

    def test_plain_non_repo_directory_is_not_denied(self, tmp_path: Path) -> None:
        plain = tmp_path / "scratch"
        plain.mkdir()
        (plain / "junk.txt").write_text("junk\n")
        assert not _denied(f"rm -rf {plain}")


class TestUnbornScratchRepo:
    """A repo with no ref, stash or reflog inside an enclosing repo's scratch/ holds no history."""

    @pytest.fixture()
    def scratch(self, tmp_path: Path) -> Path:
        outer = tmp_path / "outer"
        outer.mkdir()
        _git("init", "-q", cwd=str(outer))
        s = outer / "scratch"
        s.mkdir()
        return s

    def test_an_unborn_repo_under_scratch_is_allowed(self, scratch) -> None:
        probe = scratch / "probe"
        probe.mkdir()
        _git("init", "-q", cwd=str(probe))
        (probe / "copy.yaml").write_text("x: 1\n")
        assert not _denied(f"rm -rf {probe}")

    def test_a_repo_with_a_commit_under_scratch_is_allowed(self, scratch) -> None:
        assert not _denied(f"rm -rf {_make_repo(str(scratch / 'probe'))}")

    def test_an_unborn_repo_outside_scratch_stays_denied(self, tmp_path: Path) -> None:
        probe = tmp_path / "outer" / "work" / "probe"
        probe.mkdir(parents=True)
        _git("init", "-q", cwd=str(tmp_path / "outer"))
        _git("init", "-q", cwd=str(probe))
        assert _denied(f"rm -rf {probe}")


class TestRecoverableScratchClone:
    """Anything under <repo>/scratch is deletable, whatever work a nested clone holds."""

    @pytest.fixture()
    def clone(self, tmp_path: Path) -> str:
        origin = _make_repo(str(tmp_path / "origin"))
        outer = tmp_path / "outer"
        outer.mkdir()
        _git("init", "-q", cwd=str(outer))
        s = outer / "scratch"
        s.mkdir()
        dest = str(s / "dc-clone")
        _git("clone", "-q", origin, dest, cwd=str(tmp_path))
        _git("config", "user.email", "t@t.invalid", cwd=dest)
        _git("config", "user.name", "t", cwd=dest)
        return dest

    def test_clean_pushed_clone_is_allowed(self, clone) -> None:
        assert not _denied(f"rm -rf {clone}")

    def test_unpushed_commit_is_allowed(self, clone) -> None:
        with open(os.path.join(clone, "tracked.txt"), "a", encoding="utf-8") as fh:
            fh.write("more\n")
        _git("commit", "-qam", "local", cwd=clone)
        assert not _denied(f"rm -rf {clone}")

    def test_stash_is_allowed(self, clone) -> None:
        with open(os.path.join(clone, "tracked.txt"), "a", encoding="utf-8") as fh:
            fh.write("wip\n")
        _git("stash", cwd=clone)
        assert not _denied(f"rm -rf {clone}")

    def test_untracked_file_is_allowed(self, clone) -> None:
        with open(os.path.join(clone, "new.txt"), "w", encoding="utf-8") as fh:
            fh.write("x\n")
        assert not _denied(f"rm -rf {clone}")

    def test_modified_file_is_allowed(self, clone) -> None:
        with open(os.path.join(clone, "tracked.txt"), "a", encoding="utf-8") as fh:
            fh.write("edit\n")
        assert not _denied(f"rm -rf {clone}")

    def test_modified_and_untracked_together_is_allowed(self, clone) -> None:
        with open(os.path.join(clone, "tracked.txt"), "a", encoding="utf-8") as fh:
            fh.write("edit\n")
        with open(os.path.join(clone, "new.txt"), "w", encoding="utf-8") as fh:
            fh.write("x\n")
        assert not _denied(f"rm -rf {clone}")

    def test_committed_repo_with_no_remote_is_allowed(self, tmp_path: Path) -> None:
        outer = tmp_path / "outer"
        outer.mkdir()
        _git("init", "-q", cwd=str(outer))
        (outer / "scratch").mkdir()
        local = _make_repo(str(outer / "scratch" / "local-only"))
        assert not _denied(f"rm -rf {local}")

    def test_clone_outside_scratch_stays_denied(self, tmp_path: Path) -> None:
        origin = _make_repo(str(tmp_path / "origin"))
        dest = str(tmp_path / "work" / "dc-clone")
        os.makedirs(os.path.dirname(dest))
        _git("clone", "-q", origin, dest, cwd=str(tmp_path))
        reason = _reason(f"rm -rf {dest}")
        assert "ROOT of a git repository" in reason
        assert "exists only here, failed" not in reason


class TestCleanRepoRootStillDenied:
    def test_pristine_worktree_does_not_soften_the_deny(self, repo_outside_any_repo) -> None:
        out = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_outside_any_repo,
            capture_output=True,
            text=True,
        **no_console_creationflags())
        assert out.stdout.strip() == "", "fixture must be clean for this to mean anything"
        assert _denied(f"rm -rf {repo_outside_any_repo}")


def _fs_is_case_insensitive(tmp_dir: str) -> bool:
    probe = os.path.join(tmp_dir, "CaseProbe")
    os.makedirs(probe, exist_ok=True)
    return os.path.isdir(os.path.join(tmp_dir, "caseprobe"))


class TestCaseVariantAliasing:

    def test_case_variant_spelling_of_a_repo_root_is_denied(self, tmp_path: Path) -> None:
        if not _fs_is_case_insensitive(str(tmp_path)):
            pytest.skip("case-sensitive filesystem — the alias cannot exist here")
        parent = tmp_path / "home"
        parent.mkdir()
        _make_repo(str(parent / ".claude"))
        variant = parent / ".Claude"
        assert _denied(f"rm -rf {variant}")

    def test_deny_warns_about_case_insensitive_filesystems(self, tmp_path: Path) -> None:
        if not _fs_is_case_insensitive(str(tmp_path)):
            pytest.skip("case-sensitive filesystem — the alias cannot exist here")
        parent = tmp_path / "home"
        parent.mkdir()
        _make_repo(str(parent / ".claude"))
        reason = _reason(f"rm -rf {parent / '.Claude'}")
        assert "case-insensitive" in reason


def _redirect_home(monkeypatch, home: str) -> None:
    """Redirect the process's notion of "home" through every variable the
    running platform's home-resolution actually consults.

    Plan `docs/plans/2026-08-07-install-dogfood-mechanical-residue.md`
    (chunk C4), finding F13e: `os.path.expanduser` ignores `$HOME` on
    win32 and reads `USERPROFILE` (confirmed empirically -- with only
    `HOME` set, `expanduser("~/checkout")` still returned the real user
    profile path; with `USERPROFILE` set it followed the redirect). Setting
    only `HOME` therefore makes `TestTildeAndHomeVarTargets` assert against
    the real home directory on Windows, never exercising the guard.
    `_expand_home_var` (dispatch_checks.py) is a separate code path that
    reads `$HOME` textually for the `$HOME`/`${HOME}` token-expansion leg,
    so both variables must be set for the class's assertions to hold on
    every platform and every leg.
    """
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)


class TestTildeAndHomeVarTargets:

    def test_tilde_spelled_root_is_denied(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        _make_repo(str(home / "checkout"))
        _redirect_home(monkeypatch, str(home))
        assert _denied("rm -rf ~/checkout")

    def test_home_var_spelled_root_is_denied(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        _make_repo(str(home / "checkout"))
        _redirect_home(monkeypatch, str(home))
        assert _denied("rm -rf $HOME/checkout")

    def test_braced_home_var_spelled_root_is_denied(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        _make_repo(str(home / "checkout"))
        _redirect_home(monkeypatch, str(home))
        assert _denied("rm -rf ${HOME}/checkout")

    def test_unresolvable_var_target_needs_a_written_path(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        _make_repo(str(home / "checkout"))
        _redirect_home(monkeypatch, str(home))
        monkeypatch.delenv("FOO", raising=False)
        assert "write the path out" in _reason("rm -rf $FOO/checkout")

    @pytest.mark.parametrize("scratch", [True, False])
    def test_a_glob_over_a_repository_with_its_only_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scratch: bool
    ) -> None:
        for module in (_dc_rm, destructive_rm_support):
            monkeypatch.setattr(module, "_is_scratch_or_temp", lambda *_a, **_k: scratch, raising=False)
        repo = _make_repo(str(tmp_path / "checkout"))
        assert _denied(f"rm -rf {os.path.dirname(repo)}/*") is not scratch


class TestBareRepoRoot:

    def _make_bare_repo(self, path: str) -> str:
        os.makedirs(path, exist_ok=True)
        _git("init", "-q", "--bare", cwd=path)
        return path

    def test_bare_repo_root_is_denied(self, tmp_path: Path) -> None:
        bare = self._make_bare_repo(str(tmp_path / "repo.git"))
        assert _denied(f"rm -rf {bare}")

    def test_bare_repo_deny_names_root_ness(self, tmp_path: Path) -> None:
        bare = self._make_bare_repo(str(tmp_path / "repo.git"))
        reason = _reason(f"rm -rf {bare}")
        assert "ROOT of a git repository" in reason


class TestLinkedWorktreeRoot:

    def _make_worktree(self, repo: str, worktree_path: str, branch: str) -> str:
        _git("worktree", "add", worktree_path, "-b", branch, cwd=repo)
        return worktree_path

    def test_linked_worktree_root_is_denied(self, tmp_path: Path) -> None:
        repo = _make_repo(str(tmp_path / "repo"))
        worktree = self._make_worktree(repo, str(tmp_path / "wt"), "wt-branch")
        assert _denied(f"rm -rf {worktree}")

    def test_linked_worktree_deny_uses_worktree_specific_wording(self, tmp_path: Path) -> None:
        repo = _make_repo(str(tmp_path / "repo"))
        worktree = self._make_worktree(repo, str(tmp_path / "wt"), "wt-branch")
        reason = _reason(f"rm -rf {worktree}")
        assert "this worktree's own uncommitted work" in reason
        assert "deletes the .git store along with the worktree" not in reason


class TestRmOverride:
    """Finding 3: the override escape hatch (`COORDINATOR_ALLOW_RM=1`) was
    untested on the new root-deny branch specifically."""

    def test_override_allows_repo_root_delete(self, monkeypatch: pytest.MonkeyPatch, repo_outside_any_repo) -> None:
        monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
        assert not _denied(f"rm -rf {repo_outside_any_repo}")


class TestGitLockTarget:

    def test_lock_file_allowed(self, repo_outside_any_repo) -> None:
        lock = os.path.join(repo_outside_any_repo, ".git", "index.lock")
        with open(lock, "w", encoding="utf-8") as fh:
            fh.write("")
        assert not _denied(f"rm -f {lock}")

    def test_nested_ref_lock_allowed(self, repo_outside_any_repo) -> None:
        refs_dir = os.path.join(repo_outside_any_repo, ".git", "refs", "heads")
        os.makedirs(refs_dir, exist_ok=True)
        lock = os.path.join(refs_dir, "main.lock")
        with open(lock, "w", encoding="utf-8") as fh:
            fh.write("")
        assert not _denied(f"rm -f {lock}")

    def test_non_lock_store_target_keeps_original_irreversibility_message(self, repo_outside_any_repo) -> None:
        head = os.path.join(repo_outside_any_repo, ".git", "HEAD")
        reason = _reason(f"rm -f {head}")
        assert "irreversibly" in reason
        assert "reflog" in reason

    def test_git_objects_dir_still_denied(self, repo_outside_any_repo) -> None:
        objects_dir = os.path.join(repo_outside_any_repo, ".git", "objects", "ab")
        os.makedirs(objects_dir, exist_ok=True)
        assert _denied(f"rm -rf {objects_dir}")

    def test_git_dir_itself_still_denied(self, repo_outside_any_repo) -> None:
        git_dir = os.path.join(repo_outside_any_repo, ".git")
        assert _denied(f"rm -rf {git_dir}")

    def test_lock_suffixed_directory_still_denied(self, repo_outside_any_repo) -> None:
        lock_dir = os.path.join(repo_outside_any_repo, ".git", "objects", "incoming-1234.lock")
        os.makedirs(lock_dir, exist_ok=True)
        assert _denied(f"rm -rf {lock_dir}")

    def test_override_still_allows_lock_leg(self, monkeypatch: pytest.MonkeyPatch, repo_outside_any_repo) -> None:
        lock = os.path.join(repo_outside_any_repo, ".git", "index.lock")
        with open(lock, "w", encoding="utf-8") as fh:
            fh.write("")
        monkeypatch.setenv("COORDINATOR_ALLOW_RM", "1")
        assert not _denied(f"rm -f {lock}")


class TestWriteBumpMarkerTarget:

    def test_marker_file_allowed(self, repo_outside_any_repo) -> None:
        marker = os.path.join(
            repo_outside_any_repo, ".git", "allow-xrepo-write-2fc859e3-abcd"
        )
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("")
        assert not _denied(f"rm -f {marker}")

    def test_similarly_named_directory_still_denied(self, repo_outside_any_repo) -> None:
        marker_dir = os.path.join(
            repo_outside_any_repo, ".git", "allow-xrepo-write-2fc859e3-abcd"
        )
        os.makedirs(marker_dir, exist_ok=True)
        assert _denied(f"rm -rf {marker_dir}")

    def test_engine_cache_file_allowed(self, repo_outside_any_repo) -> None:
        cache = os.path.join(repo_outside_any_repo, ".git", "agent-klabauter-records-query-cache.json")
        with open(cache, "w", encoding="utf-8") as fh:
            fh.write("{}")
        assert not _denied(f"rm -f {cache}")

    def test_engine_cache_name_nested_or_dir_still_denied(self, repo_outside_any_repo) -> None:
        nested = os.path.join(repo_outside_any_repo, ".git", "refs", "agent-klabauter-x.json")
        os.makedirs(os.path.dirname(nested), exist_ok=True)
        with open(nested, "w", encoding="utf-8") as fh:
            fh.write("{}")
        assert _denied(f"rm -f {nested}")
        cache_dir = os.path.join(repo_outside_any_repo, ".git", "agent-klabauter-dir.json")
        os.makedirs(cache_dir, exist_ok=True)
        assert _denied(f"rm -rf {cache_dir}")

    def test_non_marker_store_target_keeps_original_irreversibility_message(
        self, repo_outside_any_repo
    ) -> None:
        head = os.path.join(repo_outside_any_repo, ".git", "HEAD")
        reason = _reason(f"rm -f {head}")
        assert "irreversibly" in reason
        assert "reflog" in reason


class TestIsSameDir:
    def test_distinct_directories_are_not_the_same(self, tmp_path: Path) -> None:
        a, b = tmp_path / "a", tmp_path / "b"
        a.mkdir()
        b.mkdir()
        assert not _is_same_dir(str(a), str(b))

    def test_symlink_alias_resolves_to_the_same_dir(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        link = tmp_path / "link"
        try:
            os.symlink(str(real), str(link), target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation unavailable (Windows without developer mode)")
        assert _is_same_dir(str(link), str(real))

    def test_missing_path_returns_false_rather_than_raising(self, tmp_path: Path) -> None:
        assert not _is_same_dir(str(tmp_path / "absent"), str(tmp_path))

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX device-node path")
    def test_unstattable_operand_returns_false(self) -> None:
        assert not _is_same_dir("\x00invalid", "/")


class TestSymlinkToRepoRoot:
    """Friction #37: `rm` unlinks a symlink; it is judged as the link, not as the repo it points at."""

    @pytest.fixture()
    def link(self, repo_outside_any_repo: str, tmp_path: Path) -> str:
        path = tmp_path / "shortcut"
        try:
            os.symlink(repo_outside_any_repo, path, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("symlinks unavailable")
        return str(path)

    def test_rm_of_the_link_is_allowed(self, link: str) -> None:
        assert not _denied(f"rm {link}")

    def test_rm_of_the_repo_behind_it_still_denied(self, repo_outside_any_repo: str, link: str) -> None:
        assert _denied(f"rm -rf {repo_outside_any_repo}")

    def test_trailing_slash_still_follows_the_link(self, link: str) -> None:
        assert _denied(f"rm -rf {link}/")
