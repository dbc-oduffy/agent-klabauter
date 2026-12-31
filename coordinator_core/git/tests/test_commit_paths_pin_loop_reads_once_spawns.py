"""One commit_paths pass opens each attribute file once, however many CR-bearing text-pinned paths it lands."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.git import call_io_scope
from coordinator_core.testing import git_setup
from coordinator_core.git.commit import commit_paths

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]


def _git(root: Path, *args: str) -> None:
    env = dict(
        os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t.example", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t.example",
    )
    git_setup.run(
        ["git", "-C", str(root), *args], env=env, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _repo(tmp_path: Path, n: int, attrs: str) -> list[str]:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    (root / ".gitattributes").write_text(attrs, encoding="ascii", newline="\n")
    names = [f"d{i % 4}/f{i}.txt" for i in range(n)]
    for i, name in enumerate(names):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_bytes(f"a {i}\nb\n".encode())
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "seed")
    for i, name in enumerate(names):
        (root / name).write_bytes(f"a {i}\r\nb\r\nc\r\n".encode())
    return names


def _count_attr_reads(monkeypatch) -> list[str]:
    reads: list[str] = []
    orig = call_io_scope._read

    def counting(path: str, bounded: bool = False) -> "bytes | None":
        if path.endswith("attributes") or path.endswith(".gitattributes"):
            reads.append(path)
        return orig(path, bounded)

    monkeypatch.setattr(call_io_scope, "_read", counting)
    return reads


@pytest.mark.parametrize("attrs", ["* text=auto\n", "* text\n", "* -text\n"])
def test_attribute_file_reads_do_not_grow_with_path_count(tmp_path, monkeypatch, attrs):
    names = _repo(tmp_path, 12, attrs)
    reads = _count_attr_reads(monkeypatch)
    commit_paths(tmp_path / "repo", names, "pin loop")
    small = len(reads)

    reads.clear()
    names2 = _repo(tmp_path / "again", 48, attrs)
    commit_paths(tmp_path / "again" / "repo", names2, "pin loop")
    # Slack for per-directory .gitattributes files the larger fixture adds (d0..d3 are shared); never per path.
    assert len(reads) <= small + 4, (small, len(reads))


def test_index_snapshot_requested_once_per_pass_not_per_path(tmp_path, monkeypatch):
    from coordinator_core.git import commit as commit_mod

    names = _repo(tmp_path, 24, "* text=auto\n")
    calls: list[int] = []
    for name in ("locate_selective", "parse_index_identity"):
        def counting(*args, _orig=getattr(commit_mod, name), **kwargs) -> "dict | None":
            calls.append(1)
            return _orig(*args, **kwargs)

        monkeypatch.setattr(commit_mod, name, counting)
    commit_paths(tmp_path / "repo", names, "pin loop")
    assert len(calls) == 2, (len(calls), len(names))  # staged read, post-landing stat refresh


def test_commit_blob_stays_the_git_blob(tmp_path):
    names = _repo(tmp_path, 3, "* text=auto\n")
    root = tmp_path / "repo"
    commit_paths(root, names, "pin loop")
    for name in names:
        done = subprocess.run(
            ["git", "-C", str(root), "show", f"HEAD:{name}"], capture_output=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert b"\r" not in done.stdout
