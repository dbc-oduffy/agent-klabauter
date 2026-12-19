"""Pins the non-pytest cost of a publish-test-parity run: the in-memory sweep reads the transform memo, records its misses,
and spends a constant number of git spawns however many files the tree holds."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from coordinator_core.percolate import engine  # noqa: E402
from coordinator_core.percolate import test_transform_parity as parity  # noqa: E402

K_GIT_SPAWNS = 3  # ls-tree, one cat-file --batch, and headroom; never per file
K_SECOND_SWEEP_TRANSFORMS = 0

SENSITIVE = "NAME = 'project-mak" + "ima'\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _seed(tmp_path: Path, n_files: int) -> Path:
    repo = tmp_path / f"seed{n_files}"
    (repo / "pkg").mkdir(parents=True)
    for i in range(n_files):
        (repo / "pkg" / f"mod_{i}.py").write_text(SENSITIVE if i % 3 == 0 else f"VALUE_{i} = {i}\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "seed")
    return repo


@pytest.fixture
def counters(tmp_path, monkeypatch):
    memo_dir = tmp_path / "memo"
    monkeypatch.setattr(engine, "_transform_memo_dir", lambda: memo_dir)
    calls = {"transform": 0, "git": 0}
    real_apply, real_git = engine._apply_content_transforms, parity._git

    def counting_apply(*a, **k):
        calls["transform"] += 1
        return real_apply(*a, **k)

    def counting_git(*a, **k):
        calls["git"] += 1
        return real_git(*a, **k)

    monkeypatch.setattr(engine, "_apply_content_transforms", counting_apply)
    monkeypatch.setattr(parity, "_git", counting_git)
    return calls


def _sweep(repo: Path):
    entries = parity._ls_tree_entries("HEAD", repo)
    src = parity._mem_extract(entries, repo, parity.DEFAULT_TARGET)
    try:
        xf = parity._mem_sweep(src, parity.DEFAULT_TARGET)
        return {rel: xf.read(xf.xf_rel(rel)) for rel in src.surface if xf.has(xf.xf_rel(rel))}, xf.changed_src
    finally:
        src.close()


def test_second_sweep_reads_the_memo_and_matches_the_first(tmp_path, counters):
    repo = _seed(tmp_path, 12)
    first, first_changed = _sweep(repo)
    ran_first = counters["transform"]
    assert ran_first > 0
    assert first_changed, "the seeded literal must be rewritten, or the memo path proves nothing"

    counters["transform"] = 0
    second, second_changed = _sweep(repo)

    assert counters["transform"] <= K_SECOND_SWEEP_TRANSFORMS
    assert second == first
    assert second_changed == first_changed


def test_git_spawns_do_not_grow_with_file_count(tmp_path, counters):
    spawns = {}
    for n in (6, 60):
        counters["git"] = 0
        _sweep(_seed(tmp_path, n))
        spawns[n] = counters["git"]
    assert spawns[60] <= K_GIT_SPAWNS
    assert spawns[60] - spawns[6] <= 0


def test_a_changed_file_misses_and_is_transformed_again(tmp_path, counters):
    repo = _seed(tmp_path, 4)
    _sweep(repo)
    (repo / "pkg" / "mod_1.py").write_text(SENSITIVE + "EXTRA = 1\n")
    _git(repo, "commit", "-q", "-a", "-m", "edit")

    counters["transform"] = 0
    after, changed = _sweep(repo)

    assert counters["transform"] == 1
    assert "pkg/mod_1.py" in changed
    assert b"EXTRA" in after["pkg/mod_1.py"]


def _plant_tree(root: Path) -> dict[str, bytes]:
    files = {f"top.txt": b"t", "a/x.py": b"x", "a/b/y.py": b"y", "c/z.py": b"z", "c/d/e/w.py": b"w", "empty_sub/k/f.txt": b"f"}
    for rel, body in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(body)
    return files


def test_link_tree_mirrors_every_file_as_a_hardlink(tmp_path):
    files = _plant_tree(tmp_path / "src")
    (tmp_path / "src" / "hollow" / "deeper").mkdir(parents=True)
    parity._link_tree(tmp_path / "src", tmp_path / "xf")
    for rel, body in files.items():
        linked = tmp_path / "xf" / rel
        assert linked.read_bytes() == body
        assert linked.stat().st_nlink == 2
    assert (tmp_path / "xf" / "hollow" / "deeper").is_dir()


def test_rmtree_removes_a_read_only_tree_and_leaves_a_sibling_alone(tmp_path):
    _plant_tree(tmp_path / "gone")
    _plant_tree(tmp_path / "kept")
    (tmp_path / "gone" / "c" / "z.py").chmod(0o444)
    (tmp_path / "gone" / "a" / "b").chmod(0o555)
    parity._rmtree(tmp_path / "gone")
    assert not (tmp_path / "gone").exists()
    assert (tmp_path / "kept" / "c" / "d" / "e" / "w.py").read_bytes() == b"w"


def test_rmtree_of_a_flat_tree_and_of_a_path_already_gone(tmp_path):
    (tmp_path / "flat").mkdir()
    (tmp_path / "flat" / "only.txt").write_text("1")
    parity._rmtree(tmp_path / "flat")
    assert not (tmp_path / "flat").exists()
    parity._rmtree(tmp_path / "never_existed")
