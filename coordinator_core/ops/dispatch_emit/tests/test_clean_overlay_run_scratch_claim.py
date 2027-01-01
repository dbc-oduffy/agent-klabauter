"""The clean-overlay run holder is a run_scratch scratch claim: present while a verify's pytest runs, gone when it returns or raises, and a dead worker's holder is swept by the next claim."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from coordinator_core import run_scratch
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

pytestmark = [pytest.mark.complete]

DEAD_PID = 2**22 + 12345
SEGMENT = cov._repo_segment(Path("myrepo"))


@pytest.fixture()
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "scratch-root"
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(root))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", str(tmp_path / "build-root"))
    return root


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "work" / "myrepo"
    path.mkdir(parents=True)
    return path


def _stub_body(monkeypatch: pytest.MonkeyPatch, run) -> None:
    monkeypatch.setattr(cov, "_pytest_argv", lambda *a, **k: ["pytest"])
    monkeypatch.setattr(cov, "_pytest_env", lambda *a, **k: {})
    monkeypatch.setattr(cov, "_run_pytest_retrying", run)


def _in_tree_run(repo: Path, tmp_path: Path):
    """The in-tree verdict leg: pytest over the seeds in the working tree under a run holder claim."""
    return cov._real_tree_verdict(repo, "run-1", ["t.py::x"], None, "src.py", [])


def _kind_dir(scratch: Path) -> Path:
    return scratch / SEGMENT / cov.RUN_HOLDER_KIND


def test_a_consumer_sweep_of_every_kind_under_the_repo_segment_leaves_the_holder(scratch, repo) -> None:
    consumer = run_scratch.claim("myrepo", "other-kind", "theirs")
    run_scratch.claim("myrepo", cov.RUN_HOLDER_KIND, "same-kind")
    holder, basetemp, tmp = cov._claim_run_dirs(repo, "run-5")
    try:
        for kind_dir in filter(Path.is_dir, (scratch / "myrepo").iterdir()):
            for leaf in kind_dir.iterdir():
                if run_scratch._NAME_RE.match(leaf.name):
                    shutil.rmtree(leaf)
        assert not consumer.exists()
        assert run_scratch.read_mark(holder)["pid"] == os.getpid()
        assert basetemp.is_dir() and tmp.is_dir()
    finally:
        run_scratch.finish(holder)


def test_the_engine_sweep_still_removes_a_dead_holder_in_the_overlay_segment(scratch, repo) -> None:
    holder, _, _ = cov._claim_run_dirs(repo, "run-6")
    try:
        dead = run_scratch.claim(SEGMENT, cov.RUN_HOLDER_KIND, "left-behind", pid=DEAD_PID)
        assert dead.parent == holder.parent and dead.is_dir()
        assert run_scratch.sweep(scratch) == [str(dead)]
        assert not dead.exists() and holder.is_dir()
    finally:
        run_scratch.finish(holder)


def test_run_holder_is_a_live_scratch_claim_during_the_run_and_gone_after(scratch, repo, tmp_path, monkeypatch) -> None:
    seen: dict = {}

    def run(argv, dest, *a, **k):
        holders = list(_kind_dir(scratch).iterdir())  # the in-tree verdict leg's claim
        seen["holders"] = holders
        mark = run_scratch._read_mark(holders[0])
        seen["owner"] = mark["pid"]
        seen["peer"] = run_scratch.claim(SEGMENT, cov.RUN_HOLDER_KIND, "peer")
        seen["swept_live"] = not holders[0].exists()
        return SimpleNamespace(stdout="", stderr="")

    _stub_body(monkeypatch, run)
    assert _in_tree_run(repo, tmp_path) is None
    assert len(seen["holders"]) == 1 and seen["owner"] == os.getpid()
    assert not seen["swept_live"]
    assert not seen["holders"][0].exists()
    assert seen["peer"].exists()


def test_run_holder_is_gone_when_the_run_raises(scratch, repo, tmp_path, monkeypatch) -> None:
    def run(*a, **k):
        raise OSError("launch failed")

    _stub_body(monkeypatch, run)
    assert _in_tree_run(repo, tmp_path) is None
    assert list(_kind_dir(scratch).iterdir()) == []


def test_a_dead_workers_holder_is_swept_by_the_next_claim(scratch, repo) -> None:
    dead = run_scratch.claim(SEGMENT, cov.RUN_HOLDER_KIND, "left-behind", pid=DEAD_PID)
    live = run_scratch.claim(SEGMENT, cov.RUN_HOLDER_KIND, "mine")
    holder, basetemp, tmp = cov._claim_run_dirs(repo, "run-2")
    assert not dead.exists()
    assert live.exists() and holder.exists() and basetemp.is_dir() and tmp.is_dir()
    assert holder.parent == _kind_dir(scratch)
    run_scratch.finish(holder)
    assert not holder.exists()


@pytest.mark.parametrize("inside", ["scratch-root", "pytest-run-root"])
def test_a_scratch_root_inside_the_repo_relocates_the_basetemp_outside_it(inside, repo, tmp_path, monkeypatch) -> None:
    from coordinator_core import temp_layout

    (repo / ".git").mkdir()
    monkeypatch.setattr(temp_layout, "_pytest_temp_parent", lambda: tmp_path / "disk")
    monkeypatch.setattr(cov.scoped_pytest.machine_resolver, "registry_get", lambda key: str(repo / "pt") if inside == "pytest-run-root" else None)
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(repo / "scratch"))
    holder, basetemp, tmp = cov._claim_run_dirs(repo, "run-3")
    try:
        for path in (holder, basetemp, tmp):
            assert not cov.scoped_pytest.inside_repo(path, repo)
        assert basetemp.is_dir() and tmp.is_dir()
        assert run_scratch.read_mark(holder)["pid"] == os.getpid()
        assert list((repo / "scratch").rglob("run-3*")) == []
    finally:
        run_scratch.finish(holder)
    assert not holder.exists()


def test_a_scratch_root_outside_the_repo_is_used_as_is(scratch, repo) -> None:
    holder, basetemp, _ = cov._claim_run_dirs(repo, "run-4")
    try:
        assert holder.parent == _kind_dir(scratch) and basetemp.parent == holder
    finally:
        run_scratch.finish(holder)


def test_a_slug_with_path_characters_still_claims(scratch, repo) -> None:
    holder, _, _ = cov._claim_run_dirs(repo, "ask-1:run/2")
    try:
        assert holder.parent == _kind_dir(scratch)
    finally:
        run_scratch.finish(holder)


def test_a_relocated_holder_sweeps_a_dead_workers_relocated_holder_and_tolerates_a_name_clash(scratch, repo, tmp_path, monkeypatch) -> None:
    from coordinator_core import temp_layout

    monkeypatch.setattr(temp_layout, "_pytest_temp_parent", lambda: tmp_path / "disk")
    monkeypatch.setattr(cov.scoped_pytest.machine_resolver, "registry_get", lambda key: None)
    kind_dir = cov.scoped_pytest.per_run_root(repo) / cov.RUN_HOLDER_KIND
    dead = run_scratch.claim(SEGMENT, cov.RUN_HOLDER_KIND, "left-behind", pid=DEAD_PID)
    dead_moved = cov._relocate_holder(dead, repo)
    assert dead_moved.parent == kind_dir and not dead.exists()
    live = run_scratch.claim(SEGMENT, cov.RUN_HOLDER_KIND, "mine")
    clash = kind_dir / live.name
    clash.mkdir()
    moved = cov._relocate_holder(live, repo)
    try:
        assert not dead_moved.exists()
        assert moved == clash and run_scratch.read_mark(moved)["pid"] == os.getpid()
    finally:
        run_scratch.finish(moved)


def test_vanished_holder_is_recreated_and_pytest_launched(scratch, repo, tmp_path, monkeypatch) -> None:
    seen: dict = {"launched": 0}
    real_claim = cov._claim_run_dirs

    def claim_then_vanish(root, slug):
        holder, basetemp, tmp = real_claim(root, slug)
        shutil.rmtree(holder)
        return holder, basetemp, tmp

    def run(argv, dest, *a, **k):
        seen["launched"] += 1
        seen["bt"] = (_kind_dir(scratch) / next(iter(p.name for p in _kind_dir(scratch).iterdir())) / "bt").is_dir()
        return SimpleNamespace(stdout="", stderr="")

    _stub_body(monkeypatch, run)
    monkeypatch.setattr(cov, "_claim_run_dirs", claim_then_vanish)
    assert _in_tree_run(repo, tmp_path) is None
    assert seen["launched"] == 1 and seen["bt"] is True
    assert list(_kind_dir(scratch).iterdir()) == []


def test_two_claims_shared_root_peer_cleanup_leaves_verify_running(scratch, repo, tmp_path, monkeypatch) -> None:
    seen: dict = {}

    def run(argv, dest, *a, **k):
        peer = run_scratch.claim(SEGMENT, cov.RUN_HOLDER_KIND, "peer")
        own = next(p for p in _kind_dir(scratch).iterdir() if p != peer)
        run_scratch.finish(peer)
        seen["kind_dir"] = _kind_dir(scratch).is_dir()
        seen["own"] = own.is_dir() and run_scratch.read_mark(own)["pid"] == os.getpid()
        seen["peer_gone"] = not peer.exists()
        seen["launched"] = seen.get("launched", 0) + 1
        return SimpleNamespace(stdout="", stderr="")

    _stub_body(monkeypatch, run)
    assert _in_tree_run(repo, tmp_path) is None
    assert seen == {"kind_dir": True, "own": True, "peer_gone": True, "launched": 1}
    assert list(_kind_dir(scratch).iterdir()) == []
