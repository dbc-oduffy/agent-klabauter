"""verified_reuse_checkout: one persistent slot reused when verified, a fresh clone whenever it is not."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.benchmarks import isolated_clone
from coordinator_core.testing import git_setup
from coordinator_core.benchmarks.isolated_clone import verified_reuse_checkout
from coordinator_core.locked_write import held_lock

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process]


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout.strip()


@pytest.fixture()
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / ".git" / "info" / "exclude").write_text("scratch/\n", encoding="utf-8")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "one")
    return root, _git(root, "rev-parse", "HEAD")


def _slot(root: Path) -> Path:
    return root / "scratch" / "checkout-reuse.noindex" / "ccp"


def _fresh_dirs(root: Path) -> list[Path]:
    return [p for p in root.rglob("ccp-*") if ".git" not in p.parts]


def test_first_use_builds_the_slot_and_the_second_reuses_it(repo):
    root, sha = repo
    with verified_reuse_checkout(root, sha, label="t") as first:
        assert first.path == _slot(root)
        assert first.reused is False
        assert (first.path / "a.txt").read_text(encoding="utf-8") == "one\n"
    with verified_reuse_checkout(root, sha, label="t") as second:
        assert second.path == _slot(root)
        assert second.reused is True
    assert _slot(root).is_dir()
    assert _fresh_dirs(root) == []
    assert "mirror pool not used" in second.note


def test_reuse_resets_dirt_and_follows_a_new_sha(repo):
    root, sha = repo
    with verified_reuse_checkout(root, sha, label="t") as first:
        (first.path / "a.txt").write_text("edited\n", encoding="utf-8")
        (first.path / "stray.txt").write_text("x\n", encoding="utf-8")
    (root / "a.txt").write_text("two\n", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "two")
    newer = _git(root, "rev-parse", "HEAD")

    with verified_reuse_checkout(root, newer, label="t") as again:
        assert again.reused is True
        assert (again.path / "a.txt").read_text(encoding="utf-8") == "two\n"
        assert not (again.path / "stray.txt").exists()
        assert _git(again.path, "rev-parse", "HEAD") == newer


def test_foreign_alternates_fall_back_to_a_fresh_clone_and_drop_the_slot(repo, tmp_path):
    root, sha = repo
    with verified_reuse_checkout(root, sha, label="t"):
        pass
    (_slot(root) / ".git" / "objects" / "info" / "alternates").write_text(
        str(tmp_path / "other" / ".git" / "objects") + "\n", encoding="utf-8"
    )

    with verified_reuse_checkout(root, sha, label="t") as fallback:
        assert fallback.reused is False
        assert fallback.path != _slot(root)
        assert fallback.path.parent.name.startswith("ccp-")
        assert "alternates" in fallback.note
        assert (fallback.path / "a.txt").is_file()
    assert _fresh_dirs(root) == []
    assert not _slot(root).exists()

    with verified_reuse_checkout(root, sha, label="t") as rebuilt:
        assert rebuilt.path == _slot(root)
        assert rebuilt.reused is False


def test_held_slot_lock_falls_back_without_touching_the_slot(repo):
    root, sha = repo
    with verified_reuse_checkout(root, sha, label="t"):
        pass
    marker = _slot(root) / "marker.txt"
    marker.write_text("keep\n", encoding="utf-8")

    with held_lock(_slot(root), timeout=0, holder_label="other"):
        with verified_reuse_checkout(root, sha, label="t") as fallback:
            assert fallback.reused is False
            assert fallback.path != _slot(root)
            assert "lock held" in fallback.note
    assert marker.read_text(encoding="utf-8") == "keep\n"
    assert _fresh_dirs(root) == []


def test_slot_never_lives_under_the_stale_clone_reaper_root(repo):
    root, sha = repo
    with verified_reuse_checkout(root, sha, label="t") as checkout:
        reaper_root = root.joinpath(*isolated_clone._SCRATCH_RELPATH)
        assert reaper_root not in checkout.path.parents
        assert os.path.commonpath([str(checkout.path), str(root)]) == str(root)


def _spoof_slot_git(monkeypatch, command: str, stdout: str):
    real = isolated_clone._slot_git

    def fake(args, slot):
        done = real(args, slot)
        if args and args[0] == command:
            return _Spoof(done, stdout)
        return done

    monkeypatch.setattr(isolated_clone, "_slot_git", fake)


class _Spoof:
    def __init__(self, real, stdout: str):
        self._real, self.stdout = real, stdout

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_verify_rejects_a_slot_that_stays_dirty_after_reset(repo, monkeypatch):
    root, sha = repo
    with verified_reuse_checkout(root, sha, label="t"):
        pass
    _spoof_slot_git(monkeypatch, "status", " M a.txt\n")
    assert isolated_clone._verify_slot(_slot(root), root, sha) == "slot is dirty after reset"
    with pytest.raises(RuntimeError, match="fresh clone failed verification.*slot is dirty after reset"):
        with verified_reuse_checkout(root, sha, label="t"):
            pass
    assert not _slot(root).exists()
    assert _fresh_dirs(root) == []


def test_verify_rejects_a_slot_whose_head_is_not_the_requested_sha(repo, monkeypatch):
    root, sha = repo
    with verified_reuse_checkout(root, sha, label="t"):
        pass
    _spoof_slot_git(monkeypatch, "rev-parse", "0" * 40 + "\n")
    assert isolated_clone._verify_slot(_slot(root), root, sha) == "slot HEAD is not the requested sha"
    monkeypatch.undo()
    assert isolated_clone._verify_slot(_slot(root), root, sha) is None
