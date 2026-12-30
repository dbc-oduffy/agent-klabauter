"""A publish ships the committed tree, never the working tree.

Builds a real git repo, commits, then dirties the working tree (edited,
untracked, deleted). The materialized source must carry the committed bytes
(CRLF kept exactly as committed) and, with `--source-ref` semantics, the bytes
of an older commit.

Run: python -m pytest coordinator/bin/tests/test_publish_source_is_the_committed_tree.py -q
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from coordinator_core.testing import git_setup

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _load_publish_module():
    spec = importlib.util.spec_from_file_location(
        "publish_source_is_committed_tree_under_test", _BIN_DIR / "publish.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _git(root: Path, *args: str) -> str:
    return git_setup.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        check=True,
        text=True,
        creationflags=_NO_WINDOW,
    ).stdout.strip()


def _toplevel_key(root: Path) -> str:
    return str(Path(_git(root, "rev-parse", "--show-toplevel")))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "t@agent-klabauter.test")
    _git(root, "config", "user.name", "T")
    _git(root, "config", "commit.gpgsign", "false")
    (root / ".gitattributes").write_bytes(b"* -text\n")
    (root / "pkg").mkdir()
    (root / "pkg" / "mod.py").write_bytes(b"VALUE = 1\n")
    (root / "pkg" / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    (root / "run.sh").write_bytes(b"#!/bin/sh\necho one\n")
    (root / "gone.txt").write_bytes(b"committed\n")
    _git(root, "add", "-A")
    _git(root, "update-index", "--chmod=+x", "run.sh")
    # `commit -a` below re-stages from the work tree; a 0644 work file would
    # silently downgrade the index's 0755 (core.filemode=true hosts).
    if os.name != "nt":
        (root / "run.sh").chmod(0o755)
    _git(root, "commit", "-q", "-m", "one")
    first = _git(root, "rev-parse", "HEAD")
    (root / "pkg" / "mod.py").write_bytes(b"VALUE = 2\n")
    _git(root, "commit", "-q", "-am", "two")
    second = _git(root, "rev-parse", "HEAD")
    publish._MATERIALIZED_REF_CACHE.clear()
    return root, first, second


def _dirty(root: Path) -> None:
    (root / "pkg" / "mod.py").write_bytes(b"VALUE = 999  # uncommitted\n")
    (root / "pkg" / "crlf.txt").write_bytes(b"changed\n")
    (root / "untracked.txt").write_bytes(b"never committed\n")
    (root / "gone.txt").unlink()


def test_materialized_source_carries_committed_bytes_not_dirty_ones(repo):
    root, _first, _second = repo
    _dirty(root)

    shadow = publish._git_materialize_ref(root, ref="HEAD")

    assert (shadow / "pkg" / "mod.py").read_bytes() == b"VALUE = 2\n"
    assert (shadow / "pkg" / "crlf.txt").read_bytes() == b"a\r\nb\r\n"
    assert (shadow / "gone.txt").read_bytes() == b"committed\n"
    assert not (shadow / "untracked.txt").exists()
    publish._cleanup_shadow_roots((shadow,))


@pytest.mark.skipif(os.name == "nt", reason="extraction cannot set exec bits on Windows")
def test_materialized_source_preserves_executable_mode(repo):
    root, _first, _second = repo
    shadow = publish._git_materialize_ref(root, ref="HEAD")
    assert (shadow / "run.sh").is_file()
    assert (shadow / "run.sh").stat().st_mode & 0o111
    assert not (shadow / "pkg" / "mod.py").stat().st_mode & 0o111
    publish._cleanup_shadow_roots((shadow,))


def test_source_ref_override_pins_the_named_commit(repo, monkeypatch):
    root, first, second = repo
    _dirty(root)
    pins: dict = {}

    monkeypatch.setattr(publish, "_engine_toplevel_key", lambda: _toplevel_key(root))
    monkeypatch.setattr(publish, "_source_ref_override", "")
    assert publish._round_pin_source_sha(root, pins, out=open(os.devnull, "w", encoding="utf-8")) == second

    pins.clear()
    monkeypatch.setattr(publish, "_source_ref_override", first)
    pinned = publish._round_pin_source_sha(root, pins, out=open(os.devnull, "w", encoding="utf-8"))
    assert pinned == first

    shadow = publish._git_materialize_ref(root, ref=pinned)
    assert (shadow / "pkg" / "mod.py").read_bytes() == b"VALUE = 1\n"
    publish._cleanup_shadow_roots((shadow,))


def test_root_deleted_from_working_tree_is_present_in_the_committed_tree(repo):
    root, _first, second = repo
    shutil.rmtree(root / "pkg")
    pins: dict = {}

    assert not (root / "pkg").exists()
    assert publish._root_present_in_commit(root / "pkg", pins)
    assert pins[str(root)] == second

    shadow = publish._git_materialize_ref(root / "pkg", ref=second)
    assert (shadow / "mod.py").read_bytes() == b"VALUE = 2\n"
    publish._cleanup_shadow_roots((shadow.parent,))


def test_root_never_committed_is_absent_even_when_the_working_tree_has_it(repo):
    root, _first, _second = repo
    (root / "newdir").mkdir()
    (root / "newdir" / "file.txt").write_bytes(b"untracked\n")

    assert (root / "newdir").is_dir()
    assert not publish._root_present_in_commit(root / "newdir", {})
    assert not publish._root_present_in_commit(root / "absent" / "deeper", {})


def test_unresolvable_source_ref_refuses_rather_than_falling_back(repo, monkeypatch):
    root, _first, _second = repo
    monkeypatch.setattr(publish, "_engine_toplevel_key", lambda: _toplevel_key(root))
    monkeypatch.setattr(publish, "_source_ref_override", "no-such-ref")
    pinned = publish._round_pin_source_sha(root, {}, out=open(os.devnull, "w", encoding="utf-8"))
    with pytest.raises(publish.GitMaterializeError):
        publish._git_materialize_ref(root, ref=pinned)
