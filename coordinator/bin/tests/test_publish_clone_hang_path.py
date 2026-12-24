"""The publish round's materialise step must not serialise per-file create latency.

`publish._extract_git_archive` hands every file create to one `git checkout-index` with parallel
checkout workers, so a slow create is overlapped instead of paid once per file in turn.

Run: python -m pytest coordinator/bin/tests/test_publish_clone_hang_path.py -q
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_BIN_DIR = Path(__file__).resolve().parent.parent
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_FILES = 24
_CPUS = 8


def _load_publish_module():
    spec = importlib.util.spec_from_file_location("publish_clone_hang_path_under_test", _BIN_DIR / "publish.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


publish = _load_publish_module()


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True, creationflags=_NO_WINDOW,
    ).stdout


@pytest.fixture
def fixture_repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    (root / "dir").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    for key, value in (("user.email", "t@agent-klabauter.test"), ("user.name", "t"), ("commit.gpgsign", "false")):
        _git(root, "config", key, value)
    for index in range(_FILES):
        (root / "dir" / f"file{index}.txt").write_bytes(f"payload {index}\n".encode())
    _git(root, "add", "--all")
    _git(root, "commit", "-q", "-m", "fixture")
    monkeypatch.setattr(publish, "_required_pathspec_for_toplevel", lambda toplevel, sha=None: ())
    return root, _git(root, "rev-parse", "HEAD").strip()


def test_extraction_unstalled_materialises_every_file(fixture_repo):
    """The accepting side: the tree lands complete when nothing is slow."""
    shadow = publish._extract_git_archive(*fixture_repo)
    try:
        landed = {path.name: path.read_bytes() for path in (shadow / "dir").iterdir()}
        assert landed == {f"file{index}.txt": f"payload {index}\n".encode() for index in range(_FILES)}
    finally:
        shutil.rmtree(shadow, ignore_errors=True)


def test_extraction_writes_every_file_from_one_parallel_checkout(fixture_repo, monkeypatch):
    """Every file is written by one `checkout-index` run with more than one checkout worker."""
    spawned: "list[list[str]]" = []
    real_run = subprocess.run

    def _recording_run(cmd, *args, **kwargs):
        spawned.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(publish.os, "cpu_count", lambda: _CPUS)
    monkeypatch.setattr(publish.subprocess, "run", _recording_run)

    shadow = publish._extract_git_archive(*fixture_repo)
    try:
        writers = [cmd for cmd in spawned if "checkout-index" in cmd]
        assert len(writers) == 1, spawned
        assert f"checkout.workers={_CPUS // 2}" in writers[0], writers[0]
    finally:
        shutil.rmtree(shadow, ignore_errors=True)
