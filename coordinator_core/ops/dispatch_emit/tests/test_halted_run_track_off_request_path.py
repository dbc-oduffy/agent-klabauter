"""Halted-run tracking writes run on the writer thread, never the caller; reads see a pending write."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run as hr
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

SIZING = "state/sizings/2026-12-04-target.yaml"
RUN = "ask-20261204T120000-abcdef"
PAYLOAD = {"status": "halted", "halted": "x", "sizing_rel": SIZING}


@pytest.fixture
def gated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Async tracking with the atomic writer held shut until `release` is set; records the threads that wrote."""
    monkeypatch.setattr(hr, "_force_async", True)
    release = threading.Event()
    writers: list = []
    real = hr.atomic_write_bytes

    def held(path, data, **kw):
        writers.append(threading.current_thread())
        release.wait(5)
        return real(path, data, **kw)

    monkeypatch.setattr(hr, "atomic_write_bytes", held)
    record_dir = tmp_path / RECORD_DIR_ROOT / RUN
    record_dir.mkdir(parents=True)
    d = hr._bound_dir(tmp_path, SIZING)
    d.mkdir(parents=True)
    (d / hr.BOUND_FILLED).touch()
    yield tmp_path, record_dir, release, writers
    release.set()
    hr.flush_deferred(5)


def test_track_lookup_returns_while_the_writer_is_blocked_and_writes_off_thread(gated) -> None:
    root, record_dir, release, writers = gated
    hr._track_lookup(record_dir, PAYLOAD)
    assert all(t is not threading.current_thread() for t in writers)
    release.set()
    hr.flush_deferred(5)
    assert writers and all(t.name == "halted-run-tracking-writer" for t in writers)
    assert (hr._bound_dir(root, SIZING) / (RUN + hr.BOUND_HALT_SUFFIX)).is_file()
    assert hr._indexed_runs(root, SIZING) == {RUN}


def test_reads_see_a_pending_write_before_it_lands(gated) -> None:
    root, record_dir, release, _ = gated
    hr._track_lookup(record_dir, PAYLOAD)
    assert not (hr._bound_dir(root, SIZING) / (RUN + hr.BOUND_HALT_SUFFIX)).exists()
    assert hr._indexed_runs(root, SIZING) == {RUN}
    assert hr.bound_runs(root, SIZING) == {RUN: {"status": "halted", "halted": "x"}}


def test_a_pending_removal_hides_the_entry_it_has_not_yet_unlinked(gated) -> None:
    root, record_dir, release, _ = gated
    hr._track_lookup(record_dir, PAYLOAD)
    release.set()
    hr.flush_deferred(5)
    release.clear()
    hr._track_lookup(record_dir, {**PAYLOAD, "status": "landed"})
    assert hr._indexed_runs(root, SIZING) == set()
    assert hr.bound_runs(root, SIZING)[RUN]["status"] == "landed"


def test_inline_under_pytest_when_not_forced_async(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "_force_async", False)
    record_dir = tmp_path / RECORD_DIR_ROOT / RUN
    record_dir.mkdir(parents=True)
    hr._track_lookup(record_dir, PAYLOAD)
    assert (hr._bound_dir(tmp_path, SIZING) / (RUN + hr.BOUND_HALT_SUFFIX)).is_file()
