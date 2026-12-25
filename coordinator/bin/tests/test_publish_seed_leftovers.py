"""A publish removes seed folders whose mirror is gone, and nothing else that shares their names.

Run: python -m pytest coordinator/bin/tests/test_publish_seed_leftovers.py -q
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from coordinator_core import run_scratch

_TESTS_DIR = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


parity = _load("publish_seed_leftovers_round_harness", _TESTS_DIR / "test_publish_diff_driven_parity.py")
publish = parity.publish

_SHA = "a" * 40


@pytest.fixture(autouse=True)
def roots(tmp_path, monkeypatch):
    scratch, build = tmp_path / "scratch-root", tmp_path / "build-root"
    scratch.mkdir()
    build.mkdir()
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    monkeypatch.setenv(run_scratch.BUILD_PIN_ENV, str(build))
    return scratch, build


def _age(path: Path, secs: float = 7200) -> None:
    then = time.time() - secs
    no_follow = {"follow_symlinks": False} if os.utime in os.supports_follow_symlinks else {}  # not on Windows
    for p in (*sorted(path.rglob("*"), reverse=True), path):
        os.utime(p, (then, then), **no_follow)


def _seed(parent: Path, mirror: str, *, idle: float = 7200) -> Path:
    seed = parent / f".{mirror}.publish-seed"
    tree = seed / "row-a" / _SHA / "tree"
    tree.mkdir(parents=True)
    (tree / "f").write_text("x")
    (seed / "row-a" / _SHA / publish._STAGING_SEED_META).write_text("{}")
    _age(seed, idle)
    return seed


def test_a_publish_round_removes_the_seed_of_a_missing_mirror(tmp_path, monkeypatch, capsys, roots):
    scratch, build = roots
    side = parity.Side(tmp_path / "side", monkeypatch, capsys)
    beside = side.dest.parent
    (build / "present-mirror").mkdir()
    gone = [_seed(scratch, "gone-mirror"), _seed(build, "other-gone"), _seed(beside, "gone-beside")]
    kept = _seed(build, "present-mirror")

    rc, out = side.run()

    assert rc == 0, out
    assert [s.exists() for s in gone] == [False, False, False]
    assert kept.exists()


def test_a_dry_run_round_removes_no_seed(tmp_path, monkeypatch, capsys, roots):
    scratch, _build = roots
    side = parity.Side(tmp_path / "side", monkeypatch, capsys)
    seed = _seed(scratch, "gone-mirror")

    side.run("--dry-run")

    assert seed.exists()


def test_a_recently_changed_seed_stays(roots):
    scratch, _build = roots
    recent = _seed(scratch, "swapping", idle=60)
    publish._reap_orphan_seeds([])
    assert recent.exists()


def test_a_folder_without_the_layout_publish_writes_and_a_link_are_left_alone(tmp_path, roots):
    scratch, _build = roots
    stray_file = scratch / ".a.publish-seed"
    stray_file.mkdir()
    (stray_file / "notes.txt").write_text("x")
    stray_dirs = scratch / ".b.publish-seed"
    (stray_dirs / "row" / "not-a-sha").mkdir(parents=True)
    empty = scratch / ".c.publish-seed"
    empty.mkdir()
    for p in (stray_file, stray_dirs, empty):
        _age(p)
    outside = _seed(tmp_path, "elsewhere")
    links = []
    if os.name != "nt":
        link = scratch / ".d.publish-seed"
        link.symlink_to(outside, target_is_directory=True)
        links.append(link)
    publish._reap_orphan_seeds([])
    assert all(p.exists() for p in (stray_file, stray_dirs, empty, outside, *links))


def test_a_failed_removal_is_reported_and_the_rest_still_go(monkeypatch, capsys, roots):
    scratch, _build = roots
    stuck, other = _seed(scratch, "a-stuck"), _seed(scratch, "b-other")
    real = shutil.rmtree

    def refuse(path, *a, **k):
        if Path(path) == stuck:
            raise OSError("locked")
        real(path, *a, **k)

    monkeypatch.setattr(publish.shutil, "rmtree", refuse)
    publish._reap_orphan_seeds([])
    assert stuck.exists() and not other.exists()
    assert "orphan publish seed not removed" in capsys.readouterr().err


def test_an_unset_key_skips_that_root(tmp_path, monkeypatch):
    monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV)
    monkeypatch.delenv(run_scratch.BUILD_PIN_ENV)
    monkeypatch.setattr(run_scratch, "configured", lambda _key: None)
    beside = _seed(tmp_path, "gone")
    publish._reap_orphan_seeds([tmp_path / "mirror"])
    assert not beside.exists()
