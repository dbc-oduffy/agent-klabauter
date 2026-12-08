"""A refire after a staged-prompt stall converges: a prompt already on disk with the same bytes is not
rewritten, so a write that would stall again never refuses the emit; differing bytes still stall."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit import op


@pytest.fixture
def stalling(monkeypatch: pytest.MonkeyPatch) -> list:
    calls: list = []

    def stall(path, data, deadline_ms, **_kw):
        calls.append(path)
        return hrr.STALLED

    monkeypatch.setattr(hrr, "bounded_write", stall)
    return calls


def test_identical_prompt_on_disk_is_not_rewritten(tmp_path: Path, stalling: list) -> None:
    target = tmp_path / "halt-commit.md"
    target.write_bytes(b"brief\n")
    op._write_staged_prompt(target, b"brief\n")
    assert stalling == []


def test_changed_prompt_still_stalls(tmp_path: Path, stalling: list) -> None:
    target = tmp_path / "halt-commit.md"
    target.write_bytes(b"old\n")
    with pytest.raises(op.StagedPromptWriteIndeterminate):
        op._write_staged_prompt(target, b"new\n")
    assert stalling == [target, target]


def test_absent_prompt_still_stalls(tmp_path: Path, stalling: list) -> None:
    with pytest.raises(op.StagedPromptWriteIndeterminate):
        op._write_staged_prompt(tmp_path / "revise-notes.md", b"x\n")


def test_first_refire_waits_out_outstanding_same_path_write(tmp_path: Path) -> None:
    target = tmp_path / "halt-commit.md"
    key = str(target)
    _hold(key)
    releaser = threading.Timer(0.05, lambda: _release(key))
    releaser.start()
    try:
        op._write_staged_prompt(target, b"brief\n")
    finally:
        releaser.join()
        _release(key)
    assert target.read_bytes() == b"brief\n"


def test_outstanding_same_path_write_past_the_deadline_still_refuses(tmp_path: Path) -> None:
    target = tmp_path / "halt-commit.md"
    key = str(target)
    _hold(key)
    try:
        with pytest.raises(op.StagedPromptWriteIndeterminate):
            op._write_staged_prompt(target, b"brief\n", deadline_ms=40.0)
    finally:
        _release(key)
    assert not target.exists()


def test_outstanding_write_that_lands_the_same_bytes_converges_without_a_second_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "halt-commit.md"
    key = str(target)
    _hold(key)

    def land_and_release() -> None:
        target.write_bytes(b"brief\n")
        _release(key)

    calls: list = []
    real = hrr.bounded_write
    monkeypatch.setattr(hrr, "bounded_write", lambda *a, **k: (calls.append(a[0]), real(*a, **k))[1])
    releaser = threading.Timer(0.05, land_and_release)
    releaser.start()
    try:
        op._write_staged_prompt(target, b"brief\n")
    finally:
        releaser.join()
        _release(key)
    assert calls == [target]


def test_eight_stalled_background_writes_on_other_paths_never_refuse_a_staged_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = threading.Event()
    real = hrr.atomic_write_bytes

    def stuck_unless_staged(path, data, **kw) -> None:
        if str(path).endswith("-stuck.bin"):
            gate.wait(10)
            return
        real(path, data, **kw)

    monkeypatch.setattr(hrr, "atomic_write_bytes", stuck_unless_staged)
    try:
        for i in range(hrr.MAX_OUTSTANDING_WRITES):
            assert hrr.bounded_write(tmp_path / f"{i}-stuck.bin", b"x", 1) is hrr.STALLED
        assert not hrr.write_admitted(tmp_path / "background.bin")
        target = tmp_path / "p-abc.md"

        op._write_staged_prompt(target, b"brief\n")

        assert target.read_bytes() == b"brief\n"
    finally:
        gate.set()


def test_concurrent_identical_content_addressed_writes_converge(tmp_path: Path) -> None:
    target = tmp_path / "p-abc.md"
    errors: list = []

    def stage() -> None:
        try:
            op._write_staged_prompt(target, b"brief\n" * 4096)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=stage) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert target.read_bytes() == b"brief\n" * 4096


def test_measure_in_server_staged_write_has_no_indeterminate_or_refused_writes(tmp_path: Path) -> None:
    from coordinator_core.benchmarks import warm_write_stall_probe as probe

    for threads in (4, 8):
        out = probe.measure_in_server_staged_write(root=tmp_path, writes=4, contention_threads=threads)
        assert out["indeterminate_count"] == 0
        assert out["refused_unstarted"] == 0


def _hold(key: str) -> None:
    with hrr._write_inflight_lock:
        hrr._write_inflight[key] = threading.Event()


def _release(key: str) -> None:
    with hrr._write_inflight_lock:
        done = hrr._write_inflight.pop(key, None)
    if done is not None:
        done.set()
