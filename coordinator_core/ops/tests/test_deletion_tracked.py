import os
import subprocess

import pytest

from coordinator_core.git import git_index
from coordinator_core.ops import deletion_tracked as mod

_OLD = 1_000_000_000


def _git(repo, *args, check=True):
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false", *args],
        check=check, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _write(repo, rel, data=b"one\n"):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (_OLD, _OLD))
    return path


def _repo(tmp_path, *tracked):
    _git(tmp_path, "init", "-q")
    for rel in tracked:
        _write(tmp_path, rel)
        _git(tmp_path, "add", "-f", rel)
    return tmp_path


def _entry(repo, rel, roots=("scratch",)):
    return mod.TrackedFiles(repo, roots).entry(rel)


def test_tracked_and_untracked_files_in_one_entry(tmp_path):
    repo = _repo(tmp_path, "scratch/a/t1", "scratch/a/sub/t2", "scratch/ab/other", "scratch/a-x")
    _write(repo, "scratch/a/untracked")
    assert _entry(repo, "scratch/a") == (["scratch/a/sub/t2", "scratch/a/t1"], [])


def test_a_tracked_file_that_is_the_entry(tmp_path):
    repo = _repo(tmp_path, "scratch/f.txt")
    assert _entry(repo, "scratch/f.txt") == (["scratch/f.txt"], [])
    _write(repo, "scratch/g.txt")
    assert _entry(repo, "scratch/g.txt") == ([], [])


def test_a_tracked_file_no_longer_on_disk_is_not_listed(tmp_path):
    repo = _repo(tmp_path, "scratch/a/t1", "scratch/a/t2")
    (repo / "scratch/a/t1").unlink()
    assert _entry(repo, "scratch/a") == (["scratch/a/t2"], [])


@pytest.mark.parametrize("data", [b"two\n", b"longer than before\n"])
def test_an_edited_file_is_changed(tmp_path, data):
    repo = _repo(tmp_path, "scratch/a/t1", "scratch/a/t2")
    (repo / "scratch/a/t1").write_bytes(data)
    assert _entry(repo, "scratch/a") == (["scratch/a/t1", "scratch/a/t2"], ["scratch/a/t1"])


def test_a_same_size_edit_with_the_indexed_mtime_after_the_index_write_is_hashed(tmp_path):
    repo = _repo(tmp_path, "scratch/t")
    path = repo / "scratch/t"
    path.write_bytes(b"two\n")
    os.utime(path, (_OLD, _OLD))
    os.utime(repo / ".git" / "index", (_OLD, _OLD))
    assert _entry(repo, "scratch/t") == (["scratch/t"], ["scratch/t"])


def test_a_touched_but_identical_file_is_not_changed(tmp_path):
    repo = _repo(tmp_path, "scratch/t")
    os.utime(repo / "scratch/t", (_OLD + 500, _OLD + 500))
    assert _entry(repo, "scratch/t") == (["scratch/t"], [])


def test_a_crlf_checkout_is_not_changed(tmp_path):
    repo = _repo(tmp_path, "scratch/t")
    (repo / "scratch/t").write_bytes(b"one\r\n")
    assert _entry(repo, "scratch/t") == (["scratch/t"], [])


def test_a_staged_edit_is_not_changed(tmp_path):
    repo = _repo(tmp_path, "scratch/t")
    _write(repo, "scratch/t", b"staged edit\n")
    _git(repo, "add", "-f", "scratch/t")
    assert _entry(repo, "scratch/t") == (["scratch/t"], [])


def test_hashing_past_the_cap_lists_the_file_as_changed(tmp_path, monkeypatch):
    repo = _repo(tmp_path, "scratch/a/t1", "scratch/a/t2")
    for rel in ("scratch/a/t1", "scratch/a/t2"):
        os.utime(repo / rel, (_OLD + 500, _OLD + 500))
    monkeypatch.setattr(mod, "_HASH_CAP_BYTES", 4)
    assert _entry(repo, "scratch/a")[1] == ["scratch/a/t2"]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_symlink_is_compared_by_its_target(tmp_path):
    repo = _repo(tmp_path)
    (repo / "scratch").mkdir()
    link = repo / "scratch/l"
    link.symlink_to("first")
    _git(repo, "add", "-f", "scratch/l")
    assert _entry(repo, "scratch/l") == (["scratch/l"], [])
    link.unlink()
    link.symlink_to("other")
    assert _entry(repo, "scratch/l") == (["scratch/l"], ["scratch/l"])


def test_a_file_added_between_two_calls_is_seen(tmp_path):
    repo = _repo(tmp_path, "scratch/a/t1")
    files = mod.TrackedFiles(repo, ["scratch"])
    _write(repo, "scratch/b/t2")
    assert files.entry("scratch/b") == ([], [])
    _git(repo, "add", "-f", "scratch/b/t2")
    assert files.entry("scratch/b") == (["scratch/b/t2"], [])


def test_an_entry_outside_the_roots_is_still_answered(tmp_path):
    repo = _repo(tmp_path, "state/scratch/x/t", "scratch/t")
    files = mod.TrackedFiles(repo, ["scratch"])
    assert files.entry("scratch/t") == (["scratch/t"], [])
    assert files.entry("state/scratch/x") == (["state/scratch/x/t"], [])
    assert mod.TrackedFiles(repo, []).entry("scratch") == (["scratch/t"], [])


def test_an_index_v4_repo(tmp_path):
    repo = _repo(tmp_path, "scratch/a/t1", "scratch/a/t2")
    _git(repo, "update-index", "--index-version", "4")
    assert (repo / ".git" / "index").read_bytes()[4:8] == b"\x00\x00\x00\x04"
    (repo / "scratch/a/t2").write_bytes(b"two\n")
    assert _entry(repo, "scratch/a") == (["scratch/a/t1", "scratch/a/t2"], ["scratch/a/t2"])


def test_an_unmerged_path_is_tracked_and_changed(tmp_path):
    repo = _repo(tmp_path, "scratch/t")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "side")
    _write(repo, "scratch/t", b"side\n")
    _git(repo, "commit", "-q", "-a", "-m", "side")
    _git(repo, "checkout", "-q", "-")
    _write(repo, "scratch/t", b"main\n")
    _git(repo, "commit", "-q", "-a", "-m", "main")
    _git(repo, "merge", "side", check=False)
    assert _entry(repo, "scratch/t") == (["scratch/t"], ["scratch/t"])


@pytest.mark.parametrize("content", [b"garbage", b"DIRC\x00\x00\x00\x09\x00\x00\x00\x00"])
def test_a_corrupt_index_is_unknown(tmp_path, content):
    repo = _repo(tmp_path, "scratch/t")
    (repo / ".git" / "index").write_bytes(content)
    assert _entry(repo, "scratch/t") == ("unknown", [])


def test_a_split_index_is_unknown(tmp_path):
    repo = _repo(tmp_path, "scratch/t")
    _git(repo, "update-index", "--split-index")
    assert _entry(repo, "scratch/t") == ("unknown", [])


def test_a_folder_without_git_and_a_repo_without_an_index_hold_nothing(tmp_path):
    plain = tmp_path / "plain"
    _write(plain, "scratch/t")
    assert _entry(plain, "scratch/t") == ([], [])
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    _repo(unborn)
    _write(unborn, "scratch/t")
    assert _entry(unborn, "scratch/t") == ([], [])


def test_no_process_is_spawned_and_the_index_is_read_once(tmp_path, monkeypatch):
    repo = _repo(tmp_path, *[f"scratch/e{i}/t" for i in range(5)])
    os.utime(repo / "scratch/e0/t", (_OLD + 500, _OLD + 500))
    reads = []
    real = git_index.locate_entries

    def counting(*args, **kwargs):
        reads.append(1)
        return real(*args, **kwargs)

    def refuse(*args, **kwargs):
        raise AssertionError("spawned a process")

    monkeypatch.setattr(git_index, "locate_entries", counting)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(os, "system", refuse)
    files = mod.TrackedFiles(repo, ["scratch"])
    for i in range(5):
        assert files.entry(f"scratch/e{i}") == ([f"scratch/e{i}/t"], [])
    assert len(reads) == 1


def test_another_case_spelling_finds_the_indexed_files_where_case_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "_FOLDS_CASE", True)
    (tmp_path / "Scratch" / "Held").mkdir(parents=True)
    (tmp_path / "Scratch" / "Held" / "A.txt").write_text("a\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-f", "Scratch"]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    files = mod.TrackedFiles(tmp_path, ["scratch"])
    assert files.entry("scratch/held") == (["Scratch/Held/A.txt"], [])
    assert files.entry("scratch/hel") == ([], [])
