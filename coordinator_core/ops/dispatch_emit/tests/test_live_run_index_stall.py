"""A live-run index that cannot be read is never overwritten, and the refused run is still found."""

import json
import threading
import time
from pathlib import Path

import pytest

from coordinator_core import _settings_home, warp_live
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import live_run_index as idx
from coordinator_core.ops.dispatch_emit import live_run_writes, run_token

SCRIPT = "scratch/w.mjs"
WRITES = ["mint", "stage", "remove"]


@pytest.fixture(autouse=True)
def _isolated_machine_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_settings_home, "machine_local_dir", lambda: tmp_path / "ml-home")
    monkeypatch.setenv("COORDINATOR_LOCK_ROOT", str(tmp_path / "locks"))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    _stage(tmp_path, "run-a", "a.py")
    return tmp_path


def _stage(root: Path, run_id: str, path: str) -> None:
    live_run_writes.index_stage(root, run_id, {"rows": [{"writes": [path]}]}, time.time())


def _write(root: Path, kind: str) -> None:
    if kind == "mint":
        run_token.mint(root, "run-b", SCRIPT, session_id="s")
    elif kind == "stage":
        _stage(root, "run-b", "b.py")
    else:
        live_run_writes.index_remove(root, "run-b")


def _stalled(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(idx, "_bounded_read_with_fallback", lambda *a: hrr.STALLED)


def _refused_write(root: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    with monkeypatch.context() as patch:
        _stalled(patch)
        _write(root, kind)


def _spy_mutate(patch: pytest.MonkeyPatch, path: Path) -> list:
    """(result, index bytes) as each `_mutate` returns, before any later repair step."""
    seen: list = []
    real = idx._mutate

    def spy(root: Path, fn: object) -> bool:
        result = real(root, fn)
        seen.append((result, path.read_bytes()))
        return result

    patch.setattr(idx, "_mutate", spy)
    return seen


@pytest.mark.parametrize("kind", WRITES)
def test_stalled_read_leaves_the_index_bytes(root: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    before = idx.index_path(root).read_bytes()
    _refused_write(root, monkeypatch, kind)
    assert idx.index_path(root).read_bytes() == before
    assert "run-a" in idx.read(root, 60_000.0)


@pytest.mark.parametrize("kind", WRITES)
@pytest.mark.parametrize("bad", [b"{not json", b'{"schema": "live-run-index/1", "runs": []}'])
def test_unparseable_index_is_not_overwritten_by_the_mutation(
    root: Path, monkeypatch: pytest.MonkeyPatch, kind: str, bad: bytes
) -> None:
    path = idx.index_path(root)
    path.write_bytes(bad)
    seen = _spy_mutate(monkeypatch, path)
    _write(root, kind)
    assert seen and all(entry == (False, bad) for entry in seen)


@pytest.mark.parametrize("kind", ["stage", "remove"])
def test_unparseable_index_with_no_token_records_is_left_alone(root: Path, kind: str) -> None:
    idx.index_path(root).write_bytes(b"{not json")
    _write(root, kind)
    assert idx.index_path(root).read_bytes() == b"{not json"


def test_unparseable_index_is_rebuilt_from_the_token_records(root: Path) -> None:
    run_token.mint(root, "run-c", SCRIPT, session_id="s")
    idx.index_path(root).write_bytes(b"{not json")
    run_token.mint(root, "run-b", SCRIPT, session_id="s")
    assert set(idx.read(root, 60_000.0)) == {"run-b", "run-c"}


def test_unreadable_manifest_blocks_the_repair(root: Path) -> None:
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    run_token.mint(root, "run-c", SCRIPT, session_id="s")
    manifest = root / RUN_DIR_ROOT / "run-c" / "manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_bytes(b"{not json")
    idx.index_path(root).write_bytes(b"{not json")
    assert idx.repair(root) is False
    assert idx.index_path(root).read_bytes() == b"{not json"


def test_another_schema_version_is_not_repaired(root: Path) -> None:
    run_token.mint(root, "run-c", SCRIPT, session_id="s")
    newer = b'{"schema": "live-run-index/2", "runs": {}}'
    idx.index_path(root).write_bytes(newer)
    assert idx.repair(root) is False
    assert idx.index_path(root).read_bytes() == newer


def test_present_but_unopenable_index_is_not_overwritten(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = idx.index_path(root)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        real = hrr._read_file

        def deny(p: Path) -> bytes:
            if p == path:
                raise PermissionError(p)
            return real(p)

        patch.setattr(hrr, "_read_file", deny)
        assert idx.add(root, "run-b", 1.0) is False
    assert path.read_bytes() == before


def test_unreadable_legacy_index_is_not_shadowed(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / idx.INDEX_FILE).write_bytes(b"{not json")
    assert idx.add(tmp_path, "run-b", 1.0) is False
    assert not idx.index_path(tmp_path).exists()


def test_refused_mint_is_listed(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _refused_write(root, monkeypatch, "mint")
    assert idx.read(root, 60_000.0)["run-b"] is None


def test_refused_stage_is_listed_and_blocks_a_third_claim(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(warp_live, "_owner_exited", lambda sid, m: False)
    _refused_write(root, monkeypatch, "stage")
    assert idx.read(root, 60_000.0)["run-b"] == frozenset({"b.py"})
    assert idx.claim(root, "run-c", ["b.py"]) == {"run-b": ["b.py"]}
    assert live_run_writes.declared_in_index(root, "run-b", "b.py")


def test_refused_remint_drops_the_old_footprint(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stage(root, "run-b", "b.py")
    real = idx.remove

    def refused_removal(r: Path, rid: str) -> bool:
        with monkeypatch.context() as patch:
            _stalled(patch)
            return real(r, rid)

    monkeypatch.setattr(idx, "remove", refused_removal)
    live_run_writes.index_mint(root, "run-b", time.time())
    assert idx.read(root, 60_000.0)["run-b"] is None


@pytest.mark.parametrize("kind", ["mint", "stage"])
def test_a_later_mutation_records_the_refused_run(root: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    _refused_write(root, monkeypatch, kind)
    _stage(root, "run-c", "c.py")
    stored = json.loads(idx.index_path(root).read_text(encoding="utf-8"))["runs"]
    assert set(stored) == {"run-a", "run-b", "run-c"}
    assert not (idx.index_path(root).parent / idx.REFUSED_DIR).exists()


@pytest.mark.parametrize("stalled_removal", [False, True])
def test_a_consumed_refused_run_is_gone(root: Path, monkeypatch: pytest.MonkeyPatch, stalled_removal: bool) -> None:
    _refused_write(root, monkeypatch, "stage")
    if stalled_removal:
        _refused_write(root, monkeypatch, "remove")
    else:
        _write(root, "remove")
    assert set(idx.read(root, 60_000.0)) == {"run-a"}


def test_release_path_is_not_reported_when_the_index_is_unreadable(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        _stalled(patch)
        assert live_run_writes.index_release_path(root, "run-a", "a.py") is False
    assert idx.read(root, 60_000.0)["run-a"] == frozenset({"a.py"})


def test_release_path_is_not_reported_when_only_one_read_succeeds(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = idx._bounded_read_with_fallback
    reads: list = []

    def second_only(*a: object) -> object:
        reads.append(1)
        return real(*a) if len(reads) == 2 else hrr.STALLED

    with monkeypatch.context() as patch:
        patch.setattr(idx, "_bounded_read_with_fallback", second_only)
        assert live_run_writes.index_release_path(root, "run-a", "a.py") is False


def test_read_with_nothing_refused_lists_no_directory(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_listing(*a: object) -> list:
        raise AssertionError("listed a directory")

    with monkeypatch.context() as patch:
        patch.setattr(idx.os, "listdir", no_listing)
        assert set(idx.read(root, 60_000.0)) == {"run-a"}


def test_a_record_rewritten_during_the_store_is_kept(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _refused_write(root, monkeypatch, "stage")
    real = idx._store

    def store_then_peer_note(path: Path, runs: dict) -> bool:
        stored = real(path, runs)
        idx.note_refused(root, "run-b", ["newer.py"], None, replace=True)
        return stored

    with monkeypatch.context() as patch:
        patch.setattr(idx, "_store", store_then_peer_note)
        _stage(root, "run-c", "c.py")
    assert idx.read(root, 60_000.0)["run-b"] == frozenset({"newer.py"})


@pytest.mark.parametrize("by", ["stage", "claim"])
def test_an_unread_refused_record_does_not_override_a_newer_footprint(
    root: Path, monkeypatch: pytest.MonkeyPatch, by: str
) -> None:
    _refused_write(root, monkeypatch, "stage")
    with monkeypatch.context() as patch:
        patch.setattr(idx, "_refused", lambda path, deadline_ms: {})
        if by == "stage":
            _stage(root, "run-b", "newer.py")
        else:
            assert idx.claim(root, "run-b", ["newer.py"]) == {}
    assert idx.read(root, 60_000.0)["run-b"] == frozenset({"newer.py"})


def test_a_refused_record_being_read_by_another_thread_is_waited_for(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refused_write(root, monkeypatch, "stage")
    key = str(idx._refused_file(idx.index_path(root), "run-b"))
    done = threading.Event()

    def finish() -> None:
        with hrr._inflight_lock:
            hrr._inflight.pop(key, None)
        done.set()

    monkeypatch.setitem(hrr._inflight, key, done)
    timer = threading.Timer(0.05, finish)
    timer.start()
    try:
        assert idx.read(root, 60_000.0)["run-b"] == frozenset({"b.py"})
    finally:
        timer.join()


@pytest.mark.deliberate_wall_clock(reason="the index write stands still; a note must not wait for it")
def test_a_note_does_not_wait_long_while_the_index_write_is_outstanding(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    real = hrr.atomic_write_bytes

    def held(p: Path, d: bytes, **kw: object) -> None:
        gate.wait(30)
        real(p, d, **kw)

    monkeypatch.setattr(hrr, "atomic_write_bytes", held)
    monkeypatch.setattr(idx, "write_outstanding", lambda p: True)
    monkeypatch.setattr(idx, "WRITE_DEADLINE_MS", 20_000.0)
    started = time.perf_counter()
    try:
        idx.note_refused(root, "run-b", None, 1.0, replace=True)
        assert time.perf_counter() - started < 5.0
    finally:
        gate.set()


def test_a_refused_stage_keeps_the_stored_mint_time(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert idx.add(root, "run-b", 1.0) is True
    _refused_write(root, monkeypatch, "stage")
    _stage(root, "run-c", "c.py")
    stored = json.loads(idx.index_path(root).read_text(encoding="utf-8"))["runs"]
    assert stored["run-b"] == {"footprint": ["b.py"], "minted_at": 1.0}


def test_a_refused_stage_keeps_the_refused_mint_time(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        _stalled(patch)
        assert idx.add(root, "run-b", 1.0) is False
        assert idx.stage(root, "run-b", ["b.py"], 2.0) is False
    _stage(root, "run-c", "c.py")
    stored = json.loads(idx.index_path(root).read_text(encoding="utf-8"))["runs"]
    assert stored["run-b"] == {"footprint": ["b.py"], "minted_at": 1.0}


def test_a_refused_stage_over_a_refused_remint_keeps_the_new_mint_time(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert idx.add(root, "run-b", 1.0) is True
    with monkeypatch.context() as patch:
        _stalled(patch)
        idx.note_refused(root, "run-b", None, 2.0, replace=True)
        assert idx.stage(root, "run-b", ["b.py"], 3.0) is False
    _stage(root, "run-c", "c.py")
    stored = json.loads(idx.index_path(root).read_text(encoding="utf-8"))["runs"]
    assert stored["run-b"] == {"footprint": ["b.py"], "minted_at": 2.0}


def test_refused_records_get_only_what_the_index_read_left(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_read = idx._bounded_read_with_fallback
    given: list = []

    def slow_read(*a: object) -> object:
        time.sleep(0.2)
        return real_read(*a)

    monkeypatch.setattr(idx, "_bounded_read_with_fallback", slow_read)
    monkeypatch.setattr(idx, "_refused", lambda path, deadline_ms: given.append(deadline_ms) or {})
    idx.read(root, 60_000.0)
    assert given and given[0] <= 59_850.0


def test_a_missing_index_is_created_by_the_first_mint(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    run_token.mint(tmp_path, "run-b", SCRIPT, session_id="s")
    assert idx.read(tmp_path, 60_000.0) == {"run-b": None}
