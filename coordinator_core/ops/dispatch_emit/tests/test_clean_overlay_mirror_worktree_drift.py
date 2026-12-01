"""A warm clean mirror whose index lists files its worktree lost gets them back, scoped or full."""
from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEST = "tests/test_mod.py"
LOST = ["conftest.py", "pkg/helper.py", "pkg/deep/more.py"]


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True, capture_output=True, text=True, **no_console_creationflags(),
    ).stdout.strip()


def _write(root, rel, text):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _write(root, "conftest.py", "X = 1\n")
    _write(root, "pkg/__init__.py", "")
    _write(root, "pkg/helper.py", "H = 1\n")
    _write(root, "pkg/deep/more.py", "M = 1\n")
    _write(root, TEST, "def test_mod():\n    pass\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _lose(dest):
    indexed = _git(dest, "ls-files").splitlines()
    for rel in indexed:
        (dest / rel).unlink()
    for folder in sorted((p for p in dest.rglob("*") if p.is_dir() and ".git" not in p.parts), reverse=True):
        folder.rmdir()
    assert _git(dest, "ls-files", "-d").splitlines() == indexed
    return indexed


@pytest.mark.parametrize("argv, full", [([], True), ([TEST], False)], ids=["full", "scoped"])
def test_a_warm_mirror_regains_the_indexed_files_its_worktree_lost(tmp_path, argv, full):
    root = _repo(tmp_path)
    with cov.clean_export(root, "run1", [], argv=argv) as dest:
        warm = dest
        lost = _lose(dest)
    assert TEST in lost
    assert (cov._mirror_closure(dest.parent) is None) == full

    with cov.clean_export(root, "run2", [], argv=argv) as dest:
        assert dest == warm
        assert all((dest / rel).is_file() for rel in lost)
        assert _git(dest, "ls-files", "-d") == ""
    if full:
        assert all((dest / rel).is_file() for rel in LOST)


def test_an_intact_warm_mirror_writes_nothing(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    with cov.clean_export(root, "run1", [], argv=[TEST]):
        pass
    calls = []
    real = cov._stage_and_write
    monkeypatch.setattr(cov, "_stage_and_write", lambda *a, **k: calls.append(a) or real(*a, **k))
    seen = []
    real_run = cov._run
    monkeypatch.setattr(cov, "_run", lambda argv, *a, **k: seen.append(argv) or real_run(argv, *a, **k))

    with cov.clean_export(root, "run2", [], argv=[TEST]):
        pass

    assert calls == []
    assert not any("checkout-index" in argv for argv in seen)
