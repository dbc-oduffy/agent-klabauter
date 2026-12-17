"""A run's own created directories join its footprint; a pre-existing directory's files never do."""

from __future__ import annotations

import subprocess

from coordinator_core.ops.dispatch_emit.ask_footprint import expand_run_created_dirs

NEW_DIR = "tests/fixtures/new_dir"
OLD_DIR = "tests/fixtures/old_dir"


def _git(repo, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout


def _repo(tmp_path):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / OLD_DIR).mkdir(parents=True)
    (tmp_path / OLD_DIR / "tracked.json").write_text("{}\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _start_dirs(repo) -> set:
    return {p.relative_to(repo).as_posix() for p in repo.rglob("*") if p.is_dir() and ".git" not in p.parts}


def test_files_under_a_directory_the_run_created_join_the_footprint_and_commit(tmp_path):
    repo = _repo(tmp_path)
    start = _start_dirs(repo)
    (repo / NEW_DIR).mkdir()
    (repo / NEW_DIR / "a.json").write_text("{}\n", encoding="utf-8")
    (repo / NEW_DIR / "b.json").write_text("{}\n", encoding="utf-8")

    landed = expand_run_created_dirs(repo, [NEW_DIR + "/"], existing_at_start=start)

    assert landed == [f"{NEW_DIR}/a.json", f"{NEW_DIR}/b.json"]
    _git(repo, "add", "--", *landed)
    _git(repo, "commit", "-q", "-m", "halt")
    names = _git(repo, "show", "--name-only", "--format=", "HEAD").split()
    assert set(landed) <= set(names)


def test_a_pre_existing_directorys_untracked_file_is_not_landed(tmp_path):
    repo = _repo(tmp_path)
    start = _start_dirs(repo)
    (repo / OLD_DIR / "stray.json").write_text("{}\n", encoding="utf-8")

    assert expand_run_created_dirs(repo, [OLD_DIR + "/"], existing_at_start=start) == []


def test_unsafe_or_absent_directories_contribute_nothing(tmp_path):
    repo = _repo(tmp_path)
    for entry in ("../out/", "/abs/", "a/*/", "missing_dir/", ""):
        assert expand_run_created_dirs(repo, [entry]) == []
