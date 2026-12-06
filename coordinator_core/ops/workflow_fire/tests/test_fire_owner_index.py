"""Owner index: hook in fire._write_record, listing, and the one-time legacy bootstrap."""
import json
import os

import pytest

from coordinator_core.ops.workflow_fire import fire, fire_owner_index as idx


pytestmark = pytest.mark.skipif(not idx.supports_coverage(), reason="directory fence unavailable on Windows")


def _record(fire_id, **extra):
    base = {"fire_id": fire_id, "executor": "headless", "caller_session_id": "sess-1",
            "registration_generation": "g1", "run_id": "run-" + fire_id, "state": "pending",
            "started_at": "2026-12-04T00:00:00Z"}
    base.update(extra)
    return base


def test_write_record_indexes_owned_headless_fire(tmp_path):
    fire._write_record(tmp_path / "f1.json", _record("f1"))
    entry = tmp_path / "owners" / "sess-1" / "g1" / "f1"
    assert json.loads(entry.read_text())["state"] == "pending"
    assert idx.list_owner_fires(tmp_path, "sess-1", "g1") == ["f1"]


def test_terminal_rewrite_updates_entry(tmp_path):
    fire._write_record(tmp_path / "f1.json", _record("f1"))
    fire._write_record(tmp_path / "f1.json", _record("f1", state="exited", exit_code=0))
    entry = tmp_path / "owners" / "sess-1" / "g1" / "f1"
    assert json.loads(entry.read_text())["state"] == "exited"


def test_unowned_or_non_headless_writes_no_entry(tmp_path):
    fire._write_record(tmp_path / "a.json", _record("a", executor="native"))
    fire._write_record(tmp_path / "b.json", _record("b", caller_session_id=None))
    fire._write_record(tmp_path / "c.json", _record("c", registration_generation="../x"))
    assert not (tmp_path / "owners").exists()


def test_generationless_owner_is_filed_legacy_and_listed(tmp_path):
    fire._write_record(tmp_path / "f1.json", _record("f1", registration_generation=None))
    fire._write_record(tmp_path / "f2.json", _record("f2"))
    assert (tmp_path / "owners" / "sess-1" / "_legacy" / "f1").is_file()
    assert sorted(idx.list_owner_fires(tmp_path, "sess-1", "g1")) == ["f1", "f2"]
    assert idx.list_owner_fires(tmp_path, "sess-1", "g2") == ["f1"]
    assert idx.list_owner_fires(tmp_path, "other", "g1") == []


def test_index_oserror_never_fails_write_and_clears_marker(tmp_path, monkeypatch):
    fire._write_record(tmp_path / "f1.json", _record("f1"))
    idx.ensure_bootstrapped(tmp_path)
    marker = tmp_path / "owners" / idx.BOOTSTRAP_MARKER
    assert marker.is_file()

    def boom(*a, **kw):
        raise OSError("disk")

    monkeypatch.setattr(idx, "record_owner_entry", boom)
    saved = fire._write_record(tmp_path / "f2.json", _record("f2"))
    assert (tmp_path / "f2.json").is_file() and saved["fire_id"] == "f2"
    assert not marker.exists()
    monkeypatch.undo()
    idx.ensure_bootstrapped(tmp_path)
    assert "f2" in idx.list_owner_fires(tmp_path, "sess-1", "g1")
    assert marker.is_file()


def test_bootstrap_indexes_legacy_records_once(tmp_path, monkeypatch):
    for n in range(3):
        (tmp_path / f"f{n}.json").write_text(json.dumps(_record(f"f{n}")))
    (tmp_path / "x.json").write_text(json.dumps(_record("x", caller_session_id=None)))
    (tmp_path / "bad.json").write_text("{not json")
    idx.ensure_bootstrapped(tmp_path)
    assert sorted(idx.list_owner_fires(tmp_path, "sess-1", "g1")) == ["f0", "f1", "f2"]
    assert (tmp_path / "owners" / idx.BOOTSTRAP_MARKER).is_file()

    reads = []
    real = type(tmp_path).read_text
    monkeypatch.setattr(type(tmp_path), "read_text", lambda self, *a, **k: reads.append(self) or real(self, *a, **k))
    idx.ensure_bootstrapped(tmp_path)
    assert [r for r in reads if r.suffix == ".json"] == []


def test_bootstrap_swallows_oserror(tmp_path, monkeypatch):
    (tmp_path / "f0.json").write_text(json.dumps(_record("f0")))

    def boom(*a, **kw):
        raise OSError("disk")

    monkeypatch.setattr(idx, "atomic_write_bytes", boom)
    idx.ensure_bootstrapped(tmp_path)
    assert not (tmp_path / "owners" / idx.BOOTSTRAP_MARKER).exists()


def _write(root, fire_id, **extra):
    (root / f"{fire_id}.json").write_text(json.dumps(_record(fire_id, **extra)))


def _scoped(root, tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import session_runs

    monkeypatch.setattr(fire, "_registry_dir", lambda *a: root)
    monkeypatch.setattr("coordinator_core.ops.dispatch_emit.ask_contract.read_run_stage", lambda *a, **k: {})
    return session_runs.scoped_session_run_status(tmp_path, "sess-1", "g1", None)


def test_failed_bootstrap_leaves_marker_absent_and_read_falls_back(tmp_path, monkeypatch):
    root = tmp_path / "reg"
    root.mkdir()
    _write(root, "f1", state="running")
    real = idx.atomic_write_bytes

    def boom(path, *a, **kw):
        if path.parent.name == "g1":
            raise PermissionError("denied")
        return real(path, *a, **kw)

    monkeypatch.setattr(idx, "atomic_write_bytes", boom)
    assert idx.ensure_bootstrapped(root) is False
    assert not idx.is_complete(root)
    hit = _scoped(root, tmp_path, monkeypatch)
    assert hit is not None and hit.run_id == "run-f1"
    monkeypatch.setattr(idx, "atomic_write_bytes", real)
    assert idx.ensure_bootstrapped(root) is True
    assert idx.list_owner_fires(root, "sess-1", "g1") == ["f1"]


def test_unreadable_receipt_leaves_coverage_incomplete(tmp_path, monkeypatch):
    root = tmp_path / "reg"
    root.mkdir()
    _write(root, "f1", state="running")
    _write(root, "f2", state="exited")
    real = type(root).read_text

    def flaky(self, *a, **k):
        if self.name == "f2.json":
            raise PermissionError("locked")
        return real(self, *a, **k)

    monkeypatch.setattr(type(root), "read_text", flaky)
    assert idx.ensure_bootstrapped(root) is False
    assert not idx.is_complete(root)
    monkeypatch.setattr(type(root), "read_text", real)
    assert idx.ensure_bootstrapped(root) is True


def test_invalidate_during_bootstrap_blocks_stale_marker(tmp_path, monkeypatch):
    root = tmp_path / "reg"
    root.mkdir()
    _write(root, "f1", state="running")
    real = idx.record_owner_entry

    def racing(registry, record):
        out = real(registry, record)
        with idx._coverage_lock(registry):
            idx._invalidate_locked(registry)
        return out

    monkeypatch.setattr(idx, "record_owner_entry", racing)
    assert idx.ensure_bootstrapped(root) is False
    assert not idx.is_complete(root)
    monkeypatch.setattr(idx, "record_owner_entry", real)
    assert idx.ensure_bootstrapped(root) is True and idx.is_complete(root)


def test_marker_of_older_generation_is_not_trusted(tmp_path):
    root = tmp_path / "reg"
    root.mkdir()
    _write(root, "f1")
    assert idx.ensure_bootstrapped(root) is True
    with idx._coverage_lock(root):
        idx._invalidate_locked(root)
    assert not idx.is_complete(root)
    (root / "owners" / idx.BOOTSTRAP_MARKER).write_text("0\n")
    assert not idx.is_complete(root)
    assert idx.ensure_bootstrapped(root) is True


def test_kernel_lock_preserves_ownership_of_an_old_lock_file(tmp_path):
    from coordinator_core.group_em.atomic_record import LockTimeout

    lock = tmp_path / ".owner-index.lock"
    with idx._coverage_lock(tmp_path):
        os.utime(lock, (1, 1))
        inode = lock.stat().st_ino
        with pytest.raises(LockTimeout), idx._coverage_lock(tmp_path):
            pytest.fail("a stale waiter acquired a live owner's lock")
        assert lock.stat().st_ino == inode
    with idx._coverage_lock(tmp_path):
        assert lock.stat().st_ino == inode


def test_failed_index_publication_cannot_race_a_new_complete_marker(tmp_path, monkeypatch):
    from threading import Event, Thread

    _write(tmp_path, "old")
    assert idx.ensure_bootstrapped(tmp_path)
    writing = Event()
    finish = Event()
    new = tmp_path / "new.json"
    fail_path = idx.entry_dir(tmp_path, "sess-1", "g1") / "new"
    write_bytes = idx.atomic_write_bytes

    def fail_owner(path, *args, **kwargs):
        if path == fail_path and not finish.is_set():
            raise OSError("owner entry temporarily unavailable")
        return write_bytes(path, *args, **kwargs)

    monkeypatch.setattr(idx, "atomic_write_bytes", fail_owner)

    def publish():
        writing.set()
        assert finish.wait(2)
        _write(tmp_path, "new")

    writer = Thread(target=idx.write_record, args=(new, _record("new"), publish))
    writer.start()
    try:
        assert writing.wait(2)
        assert not idx.is_complete(tmp_path)
        assert not idx.ensure_bootstrapped(tmp_path)
    finally:
        finish.set()
        writer.join(2)
    assert not writer.is_alive() and new.is_file()
    assert not idx.is_complete(tmp_path)
    assert idx.ensure_bootstrapped(tmp_path)
    assert sorted(idx.list_owner_fires(tmp_path, "sess-1", "g1")) == ["new", "old"]


def test_legacy_status_read_does_not_bootstrap_an_incomplete_index(tmp_path, monkeypatch):
    root = tmp_path / "reg"
    root.mkdir()
    _write(root, "f1", state="running")
    monkeypatch.setattr(idx, "ensure_bootstrapped", lambda *a: pytest.fail("status tried to bootstrap"))
    assert _scoped(root, tmp_path, monkeypatch).fire_id == "f1"
    assert not idx.is_complete(root)


def test_unreadable_owner_directory_falls_back_to_fire_records(tmp_path, monkeypatch):
    root = tmp_path / "reg"
    root.mkdir()
    _write(root, "f1", state="running")
    assert idx.ensure_bootstrapped(root)
    real = os.listdir

    def inaccessible(path):
        if path == idx.entry_dir(root, "sess-1", "g1"):
            raise PermissionError("owner directory unreadable")
        return real(path)

    monkeypatch.setattr(os, "listdir", inaccessible)
    assert _scoped(root, tmp_path, monkeypatch).fire_id == "f1"


def test_status_read_scale_after_background_preparation(tmp_path, monkeypatch):
    import subprocess
    from time import process_time_ns

    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.workflow_fire.session_runs import scoped_session_run_status
    from coordinator_core.warm import server

    registry = tmp_path / "registry"
    registry.mkdir()
    _write(registry, "owned", state="running", repo_root=str(tmp_path))
    for n in range(5000):
        _write(registry, f"unrelated-{n}", state="exited", caller_session_id=f"other-{n}")
    monkeypatch.setattr(fire, "_registry_dir", lambda *a: registry)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("status query spawned a process"))

    def read(**kwargs):
        return scoped_session_run_status(tmp_path, "sess-1", "g1", None, **kwargs)

    legacy = read()
    with monkeypatch.context() as patch:
        patch.setattr(idx, "ensure_bootstrapped", lambda *a: pytest.fail("reader bootstrapped the index"))
        start = process_time_ns()
        assert read(bound_run_id="run-owned", bound_fire_id="owned") == legacy
        assert process_time_ns() - start < 50_000_000
    assert not idx.is_complete(registry)

    monkeypatch.setattr(drain, "run", lambda *a: None)
    server._run_ask_spool_drain(tmp_path)
    assert idx.is_complete(registry)

    records = []
    read_record = fire._read_record

    def track(path):
        records.append(path.name)
        return read_record(path)

    monkeypatch.setattr(fire, "_read_record", track)
    start = process_time_ns()
    assert read() == legacy
    assert process_time_ns() - start < 50_000_000
    assert records == ["owned.json"]
    records.clear()
    assert scoped_session_run_status(tmp_path, "quiet", "g1", None) is None
    assert records == []


def test_headless_checkpoint_indexes_the_owner_but_artifact_save_does_not(tmp_path):
    from coordinator_core.ops.workflow_fire import headless

    artifact = tmp_path / "artifact"
    artifact.mkdir()
    headless._save(artifact / "result.json", _record("f1"))
    assert not (artifact / idx.OWNERS_DIRNAME).exists()
    headless._save_record(tmp_path / "f1.json", _record("f1"))
    assert idx.list_owner_fires(tmp_path, "sess-1", "g1") == ["f1"]
    assert fire._read_record(tmp_path / "f1.json")["state"] == "pending"


def test_prepared_index_preserves_active_survivor_and_generation(tmp_path, monkeypatch):
    registry = tmp_path / "reg"
    registry.mkdir()
    _write(registry, "survivor", state="running", started_at=1)
    _write(registry, "finished", state="exited", started_at=2, exit_code=0, outcome="clean")
    _write(registry, "old-generation", state="running", registration_generation="g0", started_at=3)
    _write(registry, "other-owner", state="running", caller_session_id="other", started_at=4)
    legacy = _scoped(registry, tmp_path, monkeypatch)
    assert idx.ensure_bootstrapped(registry)
    assert _scoped(registry, tmp_path, monkeypatch) == legacy
    assert legacy.fire_id == "survivor"


def test_headless_checkpoint_survives_an_index_write_failure(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import headless

    assert idx.ensure_bootstrapped(tmp_path)

    def fail(*a, **k):
        raise PermissionError("owner entry cannot be written")

    monkeypatch.setattr(idx, "record_owner_entry", fail)
    headless._save_record(tmp_path / "f1.json", _record("f1"))
    assert not idx.is_complete(tmp_path)
    assert fire._read_record(tmp_path / "f1.json")["state"] == "pending"


@pytest.mark.parametrize("invalidate", [False, True])
def test_bootstrap_yields_and_resumes_only_a_current_generation(tmp_path, monkeypatch, invalidate):
    for fire_id in ("first", "last", "middle"):
        _write(tmp_path, fire_id)
    monkeypatch.setattr(idx, "_BOOTSTRAP_SLICE_NS", 0)
    progress = tmp_path / idx.OWNERS_DIRNAME / idx._BOOTSTRAP_PROGRESS

    def interrupted(delay):
        assert delay == idx._BOOTSTRAP_YIELD_S
        assert json.loads(progress.read_text())["after"] == "first.json"
        assert not idx.is_complete(tmp_path)
        raise InterruptedError("maintenance thread interrupted between batches")

    with monkeypatch.context() as pause:
        pause.setattr(idx.time, "sleep", interrupted)
        assert not idx.ensure_bootstrapped(tmp_path)

    if invalidate:
        with idx._coverage_lock(tmp_path):
            idx._invalidate_locked(tmp_path)
    seen = []
    write = idx.record_owner_entry
    monkeypatch.setattr(idx, "record_owner_entry", lambda root, record: seen.append(record["fire_id"]) or write(root, record))
    assert idx.ensure_bootstrapped(tmp_path)
    assert idx.is_complete(tmp_path)
    assert seen == (["first", "last", "middle"] if invalidate else ["last", "middle"])
    assert not progress.exists()
    assert sorted(idx.list_owner_fires(tmp_path, "sess-1", "g1")) == ["first", "last", "middle"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX registry listing permissions")
def test_unlistable_registry_cannot_certify_empty_coverage(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir()
    _write(registry, "existing", state="running")
    registry.chmod(0o300)
    try:
        try:
            with os.scandir(registry) as entries:
                list(entries)
        except PermissionError:
            pass
        else:
            pytest.skip("this test process can list the registry despite its mode")
        assert not idx.ensure_bootstrapped(registry)
        assert not idx.is_complete(registry)
    finally:
        registry.chmod(0o700)

    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "existing"
    assert idx.ensure_bootstrapped(registry)
    assert idx.is_complete(registry)
    assert idx.list_owner_fires(registry, "sess-1", "g1") == ["existing"]


@pytest.mark.parametrize("existing", [False, True], ids=["append", "replace"])
def test_old_writer_receipt_invalidates_prepared_coverage(tmp_path, monkeypatch, existing):
    registry = tmp_path / "reg"
    registry.mkdir()
    _write(registry, "previous", state="running", started_at=1)
    if existing:
        _write(registry, "new", state="pending", started_at=2, caller_session_id=None)
    assert idx.ensure_bootstrapped(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "previous"

    _write(tmp_path, "new", state="running", started_at=2)
    os.replace(tmp_path / "new.json", registry / "new.json")
    assert not idx.is_complete(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "new"
    assert idx.ensure_bootstrapped(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "new"
    assert sorted(idx.list_owner_fires(registry, "sess-1", "g1")) == ["new", "previous"]


def test_transient_lock_and_owner_failure_recover_on_next_maintenance(tmp_path, monkeypatch):
    from coordinator_core.group_em.atomic_record import LockTimeout

    registry = tmp_path / "reg"
    registry.mkdir()
    _write(registry, "previous", state="running", started_at=1)
    assert idx.ensure_bootstrapped(registry)

    def fail(*args, **kwargs):
        raise PermissionError("owner entry temporarily unavailable")

    with monkeypatch.context() as transient:
        transient.setattr(idx, "record_owner_entry", fail)
        with idx._coverage_lock(registry):
            with pytest.raises(LockTimeout), idx._coverage_lock(registry):
                pytest.fail("coverage lock unexpectedly available")
            fire._write_record(registry / "new.json", _record("new", state="running", started_at=2))
            assert not idx.ensure_bootstrapped(registry)

    assert not idx.is_complete(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "new"
    assert idx.ensure_bootstrapped(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "new"
    assert sorted(idx.list_owner_fires(registry, "sess-1", "g1")) == ["new", "previous"]


def test_changed_registry_discards_interrupted_cursor(tmp_path, monkeypatch):
    _write(tmp_path, "middle", state="running")
    monkeypatch.setattr(idx, "_BOOTSTRAP_SLICE_NS", 0)

    def interrupt(_delay):
        raise InterruptedError("maintenance interrupted between slices")

    with monkeypatch.context() as pause:
        pause.setattr(idx.time, "sleep", interrupt)
        assert not idx.ensure_bootstrapped(tmp_path)
    _write(tmp_path, "first", state="running")
    assert idx.ensure_bootstrapped(tmp_path)
    assert sorted(idx.list_owner_fires(tmp_path, "sess-1", "g1")) == ["first", "middle"]


def test_maintenance_reads_only_changed_receipts_after_a_sealed_scan(tmp_path, monkeypatch):
    _write(tmp_path, "untouched", state="running")
    _write(tmp_path, "changed", state="exited", caller_session_id="other")
    assert idx.ensure_bootstrapped(tmp_path)

    with monkeypatch.context() as observe:
        reads = []
        real = type(tmp_path).read_text

        def track(self, *a, **kw):
            if self.suffix == ".json":
                reads.append(self.name)
            return real(self, *a, **kw)

        observe.setattr(type(tmp_path), "read_text", track)
        data = json.dumps(_record("changed", state="running"))
        (tmp_path / "changed-pending.json").write_text(data, encoding="utf-8")
        os.replace(tmp_path / "changed-pending.json", tmp_path / "changed.json")
        assert not idx.is_complete(tmp_path)
        assert idx.ensure_bootstrapped(tmp_path)
        assert reads == ["changed.json"]
    assert sorted(idx.list_owner_fires(tmp_path, "sess-1", "g1")) == ["changed", "untouched"]


def test_indexed_writers_keep_readers_on_the_owner_index(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    registry = tmp_path / "reg"
    registry.mkdir()
    _write(registry, "owned", state="running", started_at=1)
    for number in range(40):
        _write(registry, f"other-{number}", state="exited", caller_session_id="other")
    assert idx.ensure_bootstrapped(registry)
    _scoped(registry, tmp_path, monkeypatch)
    real = fire._read_record
    reads = []

    def count(path):
        reads.append(path.name)
        return real(path)

    monkeypatch.setattr(fire, "_read_record", count)
    start = Barrier(21)

    def save(number):
        start.wait(timeout=2)
        path = registry / f"other-{number}.json"
        fire._write_record(path, _record(path.stem, state="running", caller_session_id="other"))

    with ThreadPoolExecutor(max_workers=20) as pool:
        jobs = [pool.submit(save, number) for number in range(20)]
        start.wait(timeout=2)
        for _ in range(20):
            assert _scoped(registry, tmp_path, monkeypatch).fire_id == "owned"
        for job in jobs:
            job.result(timeout=2)
    assert idx.is_complete(registry)
    assert reads == ["owned.json"] * 20


def test_indexed_writer_does_not_hide_a_legacy_replacement_in_its_write_window(tmp_path, monkeypatch):
    registry = tmp_path / "reg"
    registry.mkdir()
    _write(registry, "owned", state="running", started_at=1)
    _write(registry, "legacy", state="pending", caller_session_id=None)
    assert idx.ensure_bootstrapped(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "owned"

    def publish():
        _write(tmp_path, "legacy", state="running", started_at=2)
        os.replace(tmp_path / "legacy.json", registry / "legacy.json")
        data = json.dumps(_record("owned", state="running", started_at=1)).encode()
        staged = tmp_path / "ours.tmp"
        staged.write_bytes(data)
        os.replace(staged, registry / "owned.json")
        return data

    idx.write_record(registry / "owned.json", _record("owned", state="running"), publish)
    assert not idx.is_complete(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "legacy"
    assert idx.ensure_bootstrapped(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "legacy"


def test_indexed_write_reseals_after_concurrency_lock_leaves_registry(tmp_path, monkeypatch):
    registry = tmp_path / "reg"
    registry.mkdir()
    _write(registry, "owned", state="running", started_at=1)
    assert idx.ensure_bootstrapped(registry)

    lock = fire._acquire_cap_lock(registry)
    try:
        fire._write_record(registry / "new.json", _record("new", executor="native"))
        assert idx.is_complete(registry)
    finally:
        fire._release_cap_lock(lock)

    assert not idx.is_complete(registry)
    fire._write_record(registry / "new.json", _record("new", state="running", started_at=2))
    assert idx.is_complete(registry)
    assert _scoped(registry, tmp_path, monkeypatch).fire_id == "new"
