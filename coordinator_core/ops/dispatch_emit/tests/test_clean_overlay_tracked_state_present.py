"""A full clean-overlay mirror holds tracked sizing files on disk and still hides the run-artifact trees."""
from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _git, _isolated_system_temp, _repo  # noqa: F401
from coordinator_core.session.record_homes import home_rel

pytestmark = pytest.mark.spawns_process

SIZING = home_rel("sizings") + "/2026-11/tracked-sizing.yaml"
WARP = home_rel("warp") + "/run-x/artifact.json"


@pytest.fixture
def tracked(tmp_path, _isolated_system_temp, monkeypatch):
    from coordinator_core.install import rag_fleet_registration

    root, _head = _repo(tmp_path)
    monkeypatch.setattr(rag_fleet_registration, "fleet_repo_roots", lambda: {"repo": root})
    _write(root, SIZING, "id: x\n")
    _write(root, WARP, "{}\n")
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "state")
    return root, _git(root, "rev-parse", "HEAD").strip()


def _no_leg(_name):
    from contextlib import nullcontext

    return nullcontext()


def test_default_mirror_has_tracked_sizing_and_hides_warp(tracked):
    root, sha = tracked
    mroot = cov.mirror_root(root)
    dest = cov._prepare(root, mroot, sha, _no_leg)
    assert (dest / SIZING).read_text(encoding="utf-8") == "id: x\n"
    assert not (dest / WARP).exists()


def test_sizings_home_is_not_sparse_excluded():
    assert not any(p.startswith(home_rel("sizings") + "/") for p in cov._SPARSE_EXCLUDE)
    assert all(p.startswith(cov._SPARSE_EXCLUDE) for p in (home_rel("warp") + "/x", "archive/x"))


def test_warm_mirror_built_under_older_patterns_is_rebuilt_with_sizings(tracked):
    root, sha = tracked
    mroot = cov.mirror_root(root)
    dest = cov._prepare(root, mroot, sha, _no_leg)
    sparse = dest / ".git" / "info" / "sparse-checkout"
    sparse.write_text(sparse.read_text(encoding="utf-8") + f"!/{home_rel('sizings')}/\n", encoding="utf-8", newline="\n")
    (dest / SIZING).unlink()
    assert cov._sparse_stale(dest)
    dest = cov._prepare(root, mroot, sha, _no_leg)
    assert (dest / SIZING).is_file() and not cov._sparse_stale(dest)


def test_current_patterns_are_not_stale(tracked):
    root, sha = tracked
    dest = cov._prepare(root, cov.mirror_root(root), sha, _no_leg)
    assert not cov._sparse_stale(dest)


def test_scoped_mirror_is_not_stale_and_is_not_rebuilt(tracked):
    root, sha = tracked
    mroot = cov.mirror_root(root)
    dest = cov._prepare(root, mroot, sha, _no_leg, closure=[SIZING])
    assert not (dest / ".git" / "info" / "sparse-checkout").exists()
    assert not cov._sparse_stale(dest)
    marker = dest / "marker.txt"
    marker.write_text("kept", encoding="utf-8")
    dest = cov._prepare(root, mroot, sha, _no_leg, closure=[SIZING])
    assert marker.read_text(encoding="utf-8") == "kept"
