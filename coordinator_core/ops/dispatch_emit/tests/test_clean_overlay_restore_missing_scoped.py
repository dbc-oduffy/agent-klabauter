"""A clean export never queries or restores a file lost outside the export paths."""
from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEST = "tests/test_mod.py"
OTHER = "pkg/other.py"


@pytest.fixture(autouse=True)
def _isolated_system_temp(tmp_path, monkeypatch):
    import tempfile

    (tmp_path / "systemp").mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "systemp"))


def _git(root, *args):
    return git_setup.run(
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
    _write(root, OTHER, "O = 1\n")
    _write(root, TEST, "def test_mod():\n    pass\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _record(monkeypatch):
    seen = []
    real = cov._run

    def spy(argv, *a, **k):
        seen.append(list(argv))
        return real(argv, *a, **k)

    monkeypatch.setattr(cov, "_run", spy)
    return seen


def _ls_deleted(seen):
    return [a for a in seen if "ls-files" in a and "-d" in a]


def test_a_file_lost_outside_the_export_paths_is_not_queried(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    with cov.clean_export(root, "run1", [], argv=[]) as dest:
        (dest / OTHER).unlink()
    seen = _record(monkeypatch)

    with cov.clean_export(root, "run2", [], argv=[TEST]) as dest:
        assert not (dest / OTHER).exists()
    assert all(OTHER not in argv for argv in _ls_deleted(seen))
