"""The clean mirror never builds, overlays or resets onto a source repo root: each refuses with SourceRootTargetError
before any clone, write or delete, while a mirror under the coordinator temp root still builds."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401
from coordinator_core.percolate.output_root_guard import SourceRootTargetError

pytestmark = pytest.mark.spawns_process


@pytest.fixture
def registry(monkeypatch):
    from coordinator_core.install import rag_fleet_registration

    roots = {}
    monkeypatch.setattr(rag_fleet_registration, "fleet_repo_roots", lambda: dict(roots))
    return roots


def _no_leg(_name):
    from contextlib import nullcontext

    return nullcontext()


def test_build_refuses_mroot_equal_to_source_root_before_clone_or_drop(tmp_path, monkeypatch, registry):
    root, _head = _repo(tmp_path)
    dropped, cloned = [], []
    monkeypatch.setattr(cov, "_drop", lambda p: dropped.append(p))
    monkeypatch.setattr(cov, "run_git", lambda *a, **k: cloned.append(a))
    with pytest.raises(SourceRootTargetError, match="SourceRootTargetError"):
        cov._build(root, root, _no_leg)
    assert dropped == [] and cloned == []
    assert (root / ".git").is_dir()


def test_build_refuses_mroot_containing_source_root(tmp_path, monkeypatch, registry):
    root, _head = _repo(tmp_path)
    monkeypatch.setattr(cov, "_drop", lambda p: pytest.fail("dropped"))
    with pytest.raises(SourceRootTargetError, match="contains"):
        cov._build(root, tmp_path, _no_leg)


def test_build_refuses_mroot_containing_a_registered_other_root(tmp_path, monkeypatch, registry):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    root, _head = _repo(tmp_path / "a")
    other, _ = _repo(tmp_path / "b")
    registry["other"] = other
    monkeypatch.setattr(cov, "_drop", lambda p: pytest.fail("dropped"))
    with pytest.raises(SourceRootTargetError):
        cov._build(root, other, _no_leg)


def test_build_allows_a_mirror_outside_every_source_root(tmp_path, _isolated_system_temp, registry):
    root, _head = _repo(tmp_path)
    registry["repo"] = root
    mroot = cov.mirror_root(root)
    dest = cov._build(root, mroot, _no_leg)
    assert dest == mroot / root.name and (dest / ".git").exists()


def test_overlay_refuses_dest_equal_to_source_root_before_any_write(tmp_path, registry):
    root, head = _repo(tmp_path)
    _write(root, "t/data.txt", "changed\n")
    before = (root / "t/data.txt").read_bytes()
    with pytest.raises(SourceRootTargetError):
        cov._overlay(root, root, tmp_path / "m", head, ["t/data.txt"], None, {"t/data.txt": b"SUBSTITUTED\n"})
    assert (root / "t/data.txt").read_bytes() == before
    assert not (tmp_path / "m").exists()


def test_reset_mirror_refuses_a_slot_that_is_the_source_root(tmp_path, monkeypatch, registry):
    root, _head = _repo(tmp_path)
    monkeypatch.setattr(cov, "mirror_root", lambda r, slot=0: r)
    monkeypatch.setattr(cov, "_drop", lambda p: pytest.fail("dropped"))
    with pytest.raises(SourceRootTargetError):
        cov.reset_mirror(root)
    assert (root / ".git").is_dir()


def test_reset_mirror_still_deletes_a_real_mirror_slot(tmp_path, _isolated_system_temp, registry):
    root, _head = _repo(tmp_path)
    mroot = cov.mirror_root(root)
    cov._build(root, mroot, _no_leg)
    cov.reset_mirror(root)
    assert not mroot.exists()
