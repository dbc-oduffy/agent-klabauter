"""Tests for the ``fleet.scratch_hygiene`` apply executor."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.fleet.scratch_hygiene_apply import apply_purge, remove_tree_no_follow
from coordinator_core.ops.fleet.scratch_hygiene_records import purge_record
from coordinator_core.ops.fleet.tests._scratch_hygiene_fixture import (
    REPO_NAME,
    ScratchHygieneFixture,
    build_two_root_fixture,
)


def _digest(root: Path) -> str:
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            f = Path(dirpath) / name
            h.update(str(f.relative_to(root)).encode())
            h.update(f.read_bytes())
    return h.hexdigest()


def _planned(fx: ScratchHygieneFixture) -> list[dict]:
    return [
        purge_record(REPO_NAME, p, action, bytes=3, files=1, age_days=10.0, repo_root=fx.repo_root)
        for p, action in fx.expected.items()
    ]


def _always_delete(_path: Path) -> dict:
    return {"action": "would-delete"}


@pytest.fixture
def fx(tmp_path, monkeypatch):
    fixture = build_two_root_fixture(tmp_path, monkeypatch)
    yield fixture
    fixture.close()


@pytest.fixture
def no_spawn(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("subprocess spawned")

    monkeypatch.setattr(subprocess, "Popen", boom)


def test_deleted_set_equals_would_delete_set(fx, no_spawn):
    before = _digest(fx.outside)
    out = apply_purge(fx.repo_root, _planned(fx), recheck=_always_delete)
    deleted = {fx.repo_root / r["path"] if not Path(r["path"]).is_absolute() else Path(r["path"]) for r in out if r["action"] == "deleted"}
    assert deleted == fx.would_delete()
    for p in fx.would_delete():
        assert not os.path.lexists(p)
    for p, action in fx.expected.items():
        if action != "would-delete":
            assert os.path.lexists(p), p
    assert _digest(fx.outside) == before


def test_nested_link_removed_target_identical(fx, no_spawn):
    assert fx.nested_link is not None and fx.top_link is not None
    before = _digest(fx.outside)
    apply_purge(fx.repo_root, _planned(fx), recheck=_always_delete)
    assert not os.path.lexists(fx.nested_link)
    assert os.path.lexists(fx.top_link)
    assert (fx.outside / "keep.txt").read_bytes() == b"must survive"
    assert _digest(fx.outside) == before


def test_skipped_records_pass_through_unchanged(fx):
    planned = _planned(fx)
    out = apply_purge(fx.repo_root, planned, recheck=_always_delete)
    skipped_in = [r for r in planned if r["action"] != "would-delete"]
    assert [r for r in out if r["action"].startswith("skipped-")] == skipped_in


def test_recheck_change_leaves_entry_in_place(fx):
    target = next(iter(fx.would_delete()))

    def recheck(path: Path) -> dict:
        if path == target:
            return {"action": "skipped-young", "reason": "became-young"}
        return {"action": "would-delete"}

    out = apply_purge(fx.repo_root, _planned(fx), recheck=recheck)
    assert target.exists()
    rec = next(r for r in out if r["reason"] == "became-young")
    assert rec["action"] == "skipped-young"
    assert rec["bytes"] == 3 and rec["kind"] == "purge"


def test_path_outside_roots_refused(fx):
    victim = fx.outside / "keep.txt"
    rec = purge_record(REPO_NAME, victim, "would-delete")
    out = apply_purge(fx.repo_root, [rec], recheck=_always_delete)
    assert victim.exists()
    assert out[0]["action"] == "skipped-live" and out[0]["reason"].startswith("refused:")


def test_state_scratch_entry_is_deleted_and_its_root_refused(fx):
    root = fx.repo_root / "state" / "scratch"
    victim = root / "old.txt"
    victim.parent.mkdir(parents=True)
    victim.write_text("x")
    recs = [
        purge_record(REPO_NAME, victim, "would-delete", repo_root=fx.repo_root),
        purge_record(REPO_NAME, root, "would-delete", repo_root=fx.repo_root),
    ]
    out = apply_purge(fx.repo_root, recs, recheck=_always_delete)
    assert not victim.exists() and root.exists()
    assert out[1]["reason"].startswith("refused:")


def test_scratch_hold_and_root_refused(fx):
    recs = [
        purge_record(REPO_NAME, fx.hold_readme, "would-delete", repo_root=fx.repo_root),
        purge_record(REPO_NAME, fx.scratch, "would-delete", repo_root=fx.repo_root),
    ]
    out = apply_purge(fx.repo_root, recs, recheck=_always_delete)
    assert fx.hold_readme.exists() and fx.scratch.exists()
    assert all(r["action"] == "skipped-live" and r["reason"].startswith("refused:") for r in out)


def test_fleet_dir_refused(fx):
    from coordinator_core.temp_layout import fleet_temp_root

    f = fleet_temp_root() / "fleet-posture.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("{}")
    out = apply_purge(fx.repo_root, [purge_record(REPO_NAME, f, "would-delete")], recheck=_always_delete)
    assert f.exists()
    assert out[0]["reason"].startswith("refused:")


def test_top_level_link_never_removed_even_if_recheck_says_delete(fx):
    rec = purge_record(REPO_NAME, fx.top_link, "would-delete", repo_root=fx.repo_root)
    before = _digest(fx.outside)
    out = apply_purge(fx.repo_root, [rec], recheck=_always_delete)
    assert out[0]["action"] == "skipped-link"
    assert os.path.lexists(fx.top_link)
    assert _digest(fx.outside) == before
    assert (fx.outside / "keep.txt").exists()


def test_remove_tree_no_follow_on_plain_tree(tmp_path):
    root = tmp_path / "t"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "f").write_bytes(b"x")
    remove_tree_no_follow(root)
    assert not root.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory mode bits")
def test_rmdir_retry_keeps_owner_rwx_on_directory(tmp_path, monkeypatch):
    root = tmp_path / "t"
    root.mkdir()
    root.chmod(0o500)
    real_rmdir = os.rmdir
    modes: list[int] = []

    def flaky_rmdir(p, *a, **kw):
        if not modes:
            modes.append(-1)
            raise PermissionError(13, "denied", str(p))
        modes.append(os.stat(p).st_mode & 0o777)
        return real_rmdir(p, *a, **kw)

    monkeypatch.setattr(os, "rmdir", flaky_rmdir)
    remove_tree_no_follow(root)
    assert modes[1] & 0o700 == 0o700
    assert not root.exists()


def test_name_and_bytes_logged_before_delete_even_when_delete_fails(fx, monkeypatch):
    from coordinator_core.ops.fleet import scratch_hygiene_apply as mod

    target = next(iter(fx.would_delete()))
    seen: list[str] = []

    def failing(_path):
        assert any(str(target) in line for line in seen)
        raise OSError(5, "boom")

    monkeypatch.setattr(mod, "remove_tree_no_follow", failing)
    rec = purge_record(REPO_NAME, target, "would-delete", bytes=1234, files=1, age_days=10.0, repo_root=fx.repo_root)
    out = apply_purge(fx.repo_root, [rec], recheck=_always_delete, log=seen.append)
    assert len(seen) == 1 and "bytes=1234" in seen[0]
    assert out[0]["action"] == "skipped-live" and out[0]["reason"].startswith("delete-failed")


def test_default_log_goes_to_stderr(fx, capsys):
    target = next(iter(fx.would_delete()))
    rec = purge_record(REPO_NAME, target, "would-delete", bytes=77, repo_root=fx.repo_root)
    apply_purge(fx.repo_root, [rec], recheck=_always_delete)
    assert f"{target}" in capsys.readouterr().err


def test_prune_repo_output_names_deleted_paths_and_bytes(tmp_path, monkeypatch):
    from coordinator_core.install import pruner_runner

    recs = [
        {"kind": "purge", "action": "deleted", "path": "scratch/a", "bytes": 42},
        {"kind": "purge", "action": "deleted", "path": "scratch/gone", "bytes": 0, "reason": "already-gone"},
        {"kind": "purge", "action": "skipped-live", "path": "scratch/b", "bytes": 9},
    ]
    monkeypatch.setattr(pruner_runner, "run_hygiene", lambda _p: {"records": recs, "walk": {"deleted": 1}})
    out = pruner_runner.prune_repo(tmp_path)
    assert out["deleted"] == [{"path": "scratch/a", "bytes": 42}]


@pytest.mark.parametrize("configured", [True, False])
def test_hygiene_ages_throwaway_copies_by_maker_and_mirror_lock(tmp_path, monkeypatch, configured):
    from coordinator_core import run_scratch
    from coordinator_core.locked_write import _plat_try_lock, _plat_unlock
    from coordinator_core.ops.fleet.scratch_hygiene import run_hygiene
    from coordinator_core.ops.fleet.tests._scratch_hygiene_fixture import age

    repo = tmp_path / REPO_NAME
    (repo / "scratch").mkdir(parents=True)
    if configured:
        (tmp_path / "scratch-root").mkdir()
        monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(tmp_path / "scratch-root"))
        folder = tmp_path / "scratch-root" / "throwaway.noindex" / REPO_NAME
    else:
        monkeypatch.delenv(run_scratch.SCRATCH_PIN_ENV, raising=False)
        monkeypatch.setattr(run_scratch, "configured", lambda key: None)
        folder = repo / "scratch" / "throwaway.noindex" / REPO_NAME
    bench = repo / "scratch" / "benchmark-clones"
    live = folder / f"ab-{os.getpid()}-abcdef"
    bench_live = bench / f"ab-{os.getpid()}-abcdef"
    dead = folder / "ab-999999999-abcdef"
    bench_dead = bench / "ab-999999999-abcdef"
    mirror = folder / "warm-idle-mirror"
    held, free, basetemp = mirror / "held", mirror / "free", folder / "pytest" / "run"
    for d in (live, bench_live, dead, bench_dead, held, free, basetemp):
        d.mkdir(parents=True)
        (d / "f").write_bytes(b"x")
    for key in (held, free):
        key.with_name(key.name + ".lock").write_bytes(b"")
    age(repo / "scratch")
    age(folder)

    fd = os.open(mirror / "held.lock", os.O_RDWR)
    try:
        assert _plat_try_lock(fd)
        out = run_hygiene({"repo_root": str(repo), "cadence": "workday_start", "apply": True, "budget_secs": 30})
        _plat_unlock(fd)
    finally:
        os.close(fd)

    assert out["exit_code"] == 0
    for kept in (live, bench_live, held, mirror / "held.lock", basetemp, folder, bench):
        assert kept.exists(), kept
    for gone in (dead, bench_dead, free):
        assert not gone.exists(), gone


def test_apply_keeps_a_mirror_locked_after_planning(tmp_path, monkeypatch):
    from coordinator_core import run_scratch
    from coordinator_core.locked_write import _plat_try_lock, _plat_unlock

    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(tmp_path / "scratch-root"))
    repo = tmp_path / REPO_NAME
    repo.mkdir()
    key = tmp_path / "scratch-root" / "throwaway.noindex" / REPO_NAME / "warm-idle-mirror" / "k"
    key.mkdir(parents=True)
    key.with_name("k.lock").write_bytes(b"")
    plan = [purge_record(REPO_NAME, key, "would-delete", repo_root=repo)]

    fd = os.open(key.with_name("k.lock"), os.O_RDWR)
    try:
        assert _plat_try_lock(fd)
        out = apply_purge(repo, plan, recheck=_always_delete)
        _plat_unlock(fd)
    finally:
        os.close(fd)

    assert (out[0]["action"], out[0]["reason"]) == ("skipped-live", "mirror-lock-held")
    assert key.exists()
    assert apply_purge(repo, plan, recheck=_always_delete)[0]["action"] == "deleted"


def test_missing_entry_reported_deleted(fx):
    gone = fx.scratch / "never-existed"
    out = apply_purge(fx.repo_root, [purge_record(REPO_NAME, gone, "would-delete", repo_root=fx.repo_root)], recheck=_always_delete)
    assert out[0]["action"] == "deleted" and out[0]["reason"] == "already-gone"
