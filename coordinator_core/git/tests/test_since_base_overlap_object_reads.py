"""since_base_overlap reads in process, and fetches what it cannot with one spawn per call."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.git import rollback_check, since_base_overlap
from coordinator_core.git.git_objects import build_tree, write_object
from coordinator_core.git.tests.test_since_base_overlap import _Repo

PATHS = [f"pkg/sub{i % 3}/mod{i}.py" for i in range(20)]


def _commit(repo: _Repo, files: dict, message: str) -> str:
    for text in files.values():
        write_object(repo.gitdir, b"blob", text.encode())
    return repo.commit(files, message)


def _setup(tmp_path: Path):
    repo = _Repo(tmp_path)
    base_files = {p: f"a_{i} = 1\nb_{i} = 2\n" for i, p in enumerate(PATHS)}
    base = _commit(repo, base_files, "base")
    foreign_files = {p: text + f"foreign_{i} = 3\n" for i, (p, text) in enumerate(base_files.items())}
    _commit(repo, foreign_files, "foreign commit")
    for p, text in base_files.items():
        target = tmp_path / p
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode())
    return repo, base


def _hide(monkeypatch: pytest.MonkeyPatch, kinds: tuple) -> None:
    real = rollback_check.read_object

    def read(common_dir, sha):
        obj = real(common_dir, sha)
        return None if obj is not None and obj[0] in kinds else obj

    for module in (rollback_check, since_base_overlap):
        monkeypatch.setattr(module, "read_object", read)
    monkeypatch.setattr(rollback_check, "_ENTRY_CACHE", {})


def _count_spawns(monkeypatch: pytest.MonkeyPatch) -> list:
    spawns: list = []
    real = rollback_check.run_git

    def run_git(args, **kwargs):
        spawns.append(args)
        return real(args, **kwargs)

    monkeypatch.setattr(rollback_check, "run_git", run_git)
    return spawns


def _summary(result) -> tuple:
    findings, notes = result
    return [(f.path, f.reason, f.detail) for f in findings], notes


def test_readable_objects_cost_no_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo, base = _setup(tmp_path)
    spawns = _count_spawns(monkeypatch)

    findings, notes = since_base_overlap.check(tmp_path, PATHS, base)

    assert [f.path for f in findings] == PATHS
    assert notes == []
    assert spawns == []


@pytest.mark.parametrize("kinds", [("blob",), ("tree",), ("tree", "blob")])
def test_unreadable_objects_cost_one_spawn_and_give_the_same_verdicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kinds: tuple
) -> None:
    _repo, base = _setup(tmp_path)
    expected = _summary(since_base_overlap.check(tmp_path, PATHS, base))
    _hide(monkeypatch, kinds)
    spawns = _count_spawns(monkeypatch)

    assert _summary(since_base_overlap.check(tmp_path, PATHS, base)) == expected
    assert len(spawns) == 1


def test_an_object_git_cannot_read_either_stays_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, base = _setup(tmp_path)
    head_blob = rollback_check._blob_at_commit(repo.gitdir, repo.head, PATHS[0])
    (repo.gitdir / "objects" / head_blob[:2] / head_blob[2:]).unlink()
    real = rollback_check.read_object
    for module in (rollback_check, since_base_overlap):
        monkeypatch.setattr(module, "read_object", lambda c, sha: None if sha == head_blob else real(c, sha))
    spawns = _count_spawns(monkeypatch)

    findings, notes = since_base_overlap.check(tmp_path, PATHS, base)

    assert notes == [f"unreadable:{PATHS[0]}"]
    assert [f.path for f in findings] == PATHS[1:]
    assert len(spawns) == 1


def test_an_absent_path_under_unreadable_trees_is_not_a_finding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, base = _setup(tmp_path)
    new_path = "pkg/sub0/new.py"
    (tmp_path / new_path).write_bytes(b"x = 1\n")
    _hide(monkeypatch, ("tree",))
    spawns = _count_spawns(monkeypatch)

    assert since_base_overlap.check(tmp_path, [new_path], base) == ([], [])
    assert len(spawns) == 1
