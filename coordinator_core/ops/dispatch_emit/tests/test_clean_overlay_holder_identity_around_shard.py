"""The attempt holder's identity is re-checked around each shard: a missing or changed holder types the shard infrastructure, every cleanup records its owner, and a shard's session scratch never touches the attempt dir."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest

from coordinator_core import run_scratch
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git
from coordinator_core.ops.dispatch_emit.tests.test_clean_overlay_shard_claim_lost import (
    _identity_rows,
    _shard_then,
    _spy_launch,
    _verify_with_shard,
    _watch_claim,
)
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import (
    READER,
    _importer_repo,
    _isolated_system_temp,  # noqa: F401
    _repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _scratch_root(tmp_path, monkeypatch):
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_SCRATCH_ROOT", str(tmp_path / "scratch-root"))
    monkeypatch.setenv("MACHINE_LOCAL_PATHS_BUILD_ROOT", str(tmp_path / "build-root"))


_IDENTITY_KEYS = ("runId", "pid", "procStart", "procStartScheme", "site")


def _foreign(holder):
    other = next(s for s in run_scratch.SCHEMES if s != run_scratch.proc_start_scheme())
    mark = run_scratch.read_mark(holder)
    run_scratch._write_mark(holder, {**mark, "pid": os.getppid(), "procStart": "someone-else", "procStartScheme": other})


def _assert_shard_discarded(out):
    assert "file(s) unverified" in out.detail and "pytest exit 0" in out.detail, out.detail
    assert out.summaries == () and out.failing == (), out


def _assert_identity_rows(root, holder):
    """Every identity line for this holder carries run id, pid, birth token, its scheme and the call site."""
    rows = [r for r in _identity_rows(root) if r["path"] == str(holder)]
    assert rows, _identity_rows(root)
    for row in rows:
        assert all(key in row for key in _IDENTITY_KEYS), row
        assert row["runId"] == "run1" and row["site"], row
        assert row["pid"] == os.getpid() and row["procStartScheme"] in run_scratch.SCHEMES, row
    return rows


def test_kind_parent_present_attempt_holder_missing_is_claim_lost_naming_attempt_path_and_shard_not_run(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path)
    seen = _watch_claim(monkeypatch, shutil.rmtree)
    _spy_launch(monkeypatch, seen)

    out = cov.verify(root, "run1", _git(root, "rev-parse", "HEAD").strip(), [READER])

    holder = seen["holders"][0]
    assert holder.parent.is_dir() and not holder.exists()
    assert out.verdict == "inconclusive" and out.cause == cov.CLAIM_LOST_CAUSE, out
    assert f"claim parent missing: {holder}" in out.detail
    assert seen["launched"] == []
    assert not holder.exists()
    assert not list(holder.parent.iterdir())
    _assert_identity_rows(root, holder)


def test_holder_removed_after_seeds_before_shard_spawn_never_runs_the_shard(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    real = cov._run_pytest_retrying

    def seeds_then_lose(argv, dest, env):
        done = real(argv, dest, env)
        shutil.rmtree(seen["holders"][0])
        return done

    _spy_launch(monkeypatch, seen, after=seeds_then_lose)

    out = _verify_with_shard(root, head)

    holder = seen["holders"][0]
    assert out.verdict != "green", out
    assert "infrastructure" in out.detail and f"claim parent missing: {holder}" in out.detail, out.detail
    assert len(seen["launched"]) == 1, seen["launched"]
    assert holder.parent.is_dir() and not holder.exists()
    _assert_identity_rows(root, holder)


def test_holder_mark_changed_after_pytest_exit_is_infrastructure_despite_summary(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _shard_then(monkeypatch, seen, _foreign)

    out = _verify_with_shard(root, head)

    assert "importer shard did not complete" in out.detail and "infrastructure" in out.detail, out.detail
    assert f"claim parent {seen['holders'][0]} is held by pid" in out.detail, out.detail
    _assert_shard_discarded(out)


def test_foreign_scheme_live_pid_holder_is_infrastructure_and_survives_a_sweep(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _shard_then(monkeypatch, seen, _foreign)

    out = _verify_with_shard(root, head)

    holder = seen["holders"][0]
    _assert_shard_discarded(out)
    assert "importer shard did not complete" in out.detail and "infrastructure" in out.detail, out.detail
    mark = run_scratch.read_mark(holder)
    assert mark["pid"] == os.getppid() and mark["procStartScheme"] != run_scratch.proc_start_scheme()
    assert run_scratch.owner_verdict(mark) == "held"

    removed = run_scratch.sweep_kind(holder.parent, keep=0)

    assert removed == [] and holder.is_dir(), removed
    assert run_scratch.read_mark(holder) == mark
    _assert_identity_rows(root, holder)


def test_holder_absent_after_pytest_exit_is_infrastructure_despite_summary(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _shard_then(monkeypatch, seen, shutil.rmtree)

    out = _verify_with_shard(root, head)

    assert "importer shard did not complete" in out.detail and "infrastructure" in out.detail, out.detail
    assert f"claim parent missing: {seen['holders'][0]}" in out.detail, out.detail
    _assert_shard_discarded(out)
    _assert_identity_rows(root, seen["holders"][0])


def test_attempt_holder_cleanup_records_run_id_pid_birth_call_site(tmp_path, monkeypatch):
    root, head = _importer_repo(tmp_path)
    seen = _watch_claim(monkeypatch, lambda holder: None)
    _shard_then(monkeypatch, seen, lambda holder: None)

    _verify_with_shard(root, head)

    holder = str(seen["holders"][0])
    finishes = [r for r in _identity_rows(root) if r["action"] == "finish" and r["path"] == holder]
    assert len(finishes) == 1
    row = finishes[0]
    assert row["runId"] == "run1" and row["site"] == "verify"
    assert row["pid"] == os.getpid() and row["procStart"] == run_scratch.proc_start(os.getpid()) and row["at"]
    assert row["procStartScheme"] == run_scratch.proc_start_scheme()


_SESSION_TMP_TEST = (
    "import pytest\n\n\n"
    "@pytest.fixture(scope='session')\n"
    "def shared(tmp_path_factory):\n"
    "    return tmp_path_factory.mktemp('shared')\n\n\n"
    "def test_session_scratch(shared, tmp_path):\n"
    "    assert shared.is_dir() and tmp_path.is_dir()\n"
)


def test_shard_session_scratch_never_removes_or_recreates_attempt_dir(tmp_path):
    root, _ = _repo(tmp_path)
    (root / "t").mkdir(exist_ok=True)
    (root / "t" / "test_session_tmp.py").write_text(_SESSION_TMP_TEST, encoding="utf-8")
    holder, basetemp, tmp = cov._claim_run_dirs(root, "session-scratch")
    try:
        before_ino = holder.stat().st_ino
        before_mark = run_scratch.read_mark(holder)
        env = cov._pytest_env(tmp, root, ["t/test_session_tmp.py"])
        child = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(root),
             "--basetemp", str(basetemp), "t/test_session_tmp.py"],
            cwd=root, env=env, capture_output=True, text=True,
        )
        assert child.returncode == 0, child.stdout + child.stderr
        assert holder.stat().st_ino == before_ino
        assert run_scratch.read_mark(holder) == before_mark
        assert cov._claim_gap(holder, basetemp, tmp) == ""
        assert env["MACHINE_LOCAL_PATHS_SCRATCH_ROOT"].startswith(str(tmp))
        assert env["MACHINE_LOCAL_PATHS_BUILD_ROOT"].startswith(str(tmp))
    finally:
        cov._finish_holder(holder, root, "session-scratch", "test")
