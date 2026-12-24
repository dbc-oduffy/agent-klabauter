"""Tests for uncommitted-name-closure-check.py: dangling references to names HEAD's module lacks, and unplaced snapshot paths."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

SCRIPT = Path(__file__).resolve().parents[1] / "uncommitted-name-closure-check.py"
_NOCONSOLE = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def _git(repo: Path, *args: str) -> str:
    r = git_setup.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=_ENV, creationflags=_NOCONSOLE)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _load():
    spec = importlib.util.spec_from_file_location("closure_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def repo(tmp_path: Path) -> dict:
    """Base commit B (pkg.mod defines foo), snapshot commit S (adds bar, snap.py), HEAD == B checked out."""
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _write(r, "pkg/__init__.py", "")
    _write(r, "pkg/mod.py", "def foo():\n    return 1\n")
    _write(r, "pkg/other.py", "X = 1\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "base")
    base = _git(r, "rev-parse", "HEAD")
    _write(r, "pkg/mod.py", "def foo():\n    return 1\n\n\ndef bar():\n    return 2\n")
    _write(r, "pkg/snap.py", "Z = 3\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-qm", "snapshot")
    snap = _git(r, "rev-parse", "HEAD")
    _git(r, "reset", "-q", "--hard", base)
    return {"repo": r, "base": base, "snap": snap}


def _run(repo: Path, capsys, *extra: str):
    rc = _load().main(["--repo", str(repo), *extra])
    out = capsys.readouterr().out
    return rc, out


def test_a_name_only_the_snapshot_defines_dangles_and_a_head_name_does_not(repo, capsys):
    r = repo["repo"]
    _write(r, "pkg/use_bar.py", "from pkg import mod\n\n\ndef f():\n    return mod.bar()\n")
    _write(r, "pkg/use_foo.py", "from pkg import mod\n\n\ndef f():\n    return mod.foo()\n")
    rc, out = _run(r, capsys)
    assert rc == 1
    assert "pkg/use_bar.py" in out and "pkg.mod.bar" in out
    assert "use_foo" not in out
    assert "dangling: 1" in out


def test_from_import_of_a_snapshot_only_name_dangles(repo, capsys):
    r = repo["repo"]
    _write(r, "pkg/use.py", "from pkg.mod import bar\n")
    rc, out = _run(r, capsys, "--snapshot", repo["snap"], "--base", repo["base"])
    assert rc == 1
    assert "pkg/use.py:1: pkg.mod.bar" in out and "defined only on the snapshot" in out


def test_a_name_defined_only_in_another_uncommitted_file_dangles(repo, capsys):
    r = repo["repo"]
    _write(r, "pkg/newmod.py", "def made():\n    return 1\n")
    _write(r, "pkg/use.py", "from pkg import newmod\n\n\ndef f():\n    return newmod.made()\n")
    rc, out = _run(r, capsys)
    assert rc == 1
    assert "pkg.newmod.made" in out and "module absent at HEAD" in out


def test_a_name_added_to_a_head_module_in_the_tree_dangles(repo, capsys):
    r = repo["repo"]
    _write(r, "pkg/other.py", "X = 1\n\n\ndef added():\n    return 2\n")
    _write(r, "pkg/use.py", "from pkg.other import added\n")
    rc, out = _run(r, capsys)
    assert rc == 1
    assert "pkg.other.added" in out and "defined only in an uncommitted file" in out


def test_dunders_shadowed_aliases_and_submodules_are_not_dangling(repo, capsys):
    r = repo["repo"]
    _write(r, "pkg/use.py",
           "from pkg import mod, other\n\nprint(mod.__file__)\n\n\ndef f(other):\n    return other.get('k')\n\n\n"
           "def g():\n    from pkg import mod as m\n    return m.foo()\n")
    rc, out = _run(r, capsys)
    assert rc == 0, out
    assert "dangling: 0" in out


def test_scope_with_snapshot_counts_peer_in_flight_names_as_out_of_scope(repo, capsys):
    r = repo["repo"]
    _write(r, "peer/a.py", "def only_in_a():\n    return 1\n")
    _write(r, "peer/b.py", "from peer import a\n\n\ndef f():\n    return a.only_in_a()\n")
    rc, out = _run(r, capsys, "--snapshot", repo["snap"], "--base", repo["base"])
    assert "out_of_scope: 1" in out
    assert "dangling: 0" in out
    assert "peer/b.py" not in out.split("out_of_scope")[0]


def test_unplaced_requires_a_fate_row_and_the_tree_to_match_it(repo, capsys):
    r = repo["repo"]
    aside = r / "scratch" / "aside-x"
    args = ("--snapshot", repo["snap"], "--base", repo["base"], "--aside-dir", "scratch/aside-x")
    rc, out = _run(r, capsys, *args)
    assert rc == 1 and "unplaced: 2" in out and "UNPLACED pkg/mod.py: no fate row" in out

    _write(r, "scratch/aside-x/mod.tree.py", "def foo():\n    return 1\n\n\ndef bar():\n    return 2\n")
    _write(r, "scratch/aside-x/MANIFEST-T9.md",
           "| source | fate | aside |\n|---|---|---|\n"
           "| pkg/mod.py | aside | scratch/aside-x/mod.tree.py |\n| pkg/snap.py | excluded: ops | - |\n")
    rc, out = _run(r, capsys, *args)
    assert rc == 0 and "unplaced: 0" in out

    (aside / "mod.tree.py").unlink()
    rc, out = _run(r, capsys, *args)
    assert rc == 1 and "aside copy missing" in out and "unplaced: 1" in out


def test_landed_fate_must_match_head_and_identical_to_head_alone_is_not_placed(repo, capsys):
    r = repo["repo"]
    args = ("--snapshot", repo["snap"], "--base", repo["base"], "--aside-dir", "scratch/aside-x")
    _write(r, "scratch/aside-x/MANIFEST-T9.md", "- pkg/mod.py landed\n- pkg/snap.py excluded\n")
    _write(r, "pkg/mod.py", "def foo():\n    return 1\n\n\ndef bar():\n    return 2\n")
    rc, out = _run(r, capsys, *args)
    assert rc == 1 and "UNPLACED pkg/mod.py: landed but tree differs from HEAD" in out
    _git(r, "add", "pkg/mod.py")
    _git(r, "commit", "-qm", "land")
    rc, out = _run(r, capsys, *args)
    assert rc == 0 and "unplaced: 0" in out


def test_production_cli_exits_nonzero_on_dangling_and_zero_when_clean(repo):
    r = repo["repo"]
    cmd = [sys.executable, str(SCRIPT), "--repo", str(r)]
    clean = subprocess.run(cmd, capture_output=True, text=True, creationflags=_NOCONSOLE)
    assert clean.returncode == 0 and "dangling: 0" in clean.stdout and "unplaced: 0" in clean.stdout
    _write(r, "pkg/use.py", "from pkg.mod import bar\n")
    dirty = subprocess.run(cmd, capture_output=True, text=True, creationflags=_NOCONSOLE)
    assert dirty.returncode == 1 and "dangling: 1" in dirty.stdout
