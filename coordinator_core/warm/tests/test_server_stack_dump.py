"""coordinator_core/warm/tests/test_server_stack_dump.py — C5 of
`docs/plans/2026-09-20-stop-the-engine-spawning-to-talk-to-itself.md`.

Subject: `_register_stack_dump_signal`, the handler that lets an operator ask a
slow resident server what its threads are waiting on.

The properties worth pinning are not "does faulthandler work". They are the ones
that decide whether an operator on a bad day gets an answer: the dump reaches a
FILE (a detached server's stderr is `DEVNULL`), the registration never takes the
server down with it, and the no-signal platform SAYS SO instead of shipping a
handler that silently is not there.
"""

from __future__ import annotations

import os
import signal
import sys
import time

import pytest

from coordinator_core.warm import server as srv
from pathlib import Path


_POSIX_ONLY = pytest.mark.skipif(
    getattr(signal, "SIGUSR1", None) is None,
    reason="SIGUSR1 does not exist on this platform — the absent branch is covered separately",
)


@pytest.fixture(autouse=True)
def _svc_dir_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Autouse: a test that forgot would register a real signal handler in the
    test process and append to the operator's live svc dir."""
    monkeypatch.setattr(srv.breadcrumb, "svc_dir", lambda engine_root=None: tmp_path)
    yield tmp_path
    srv._STACK_DUMP_FILE = None


@_POSIX_ONLY
def test_the_dump_goes_to_a_file_beside_the_breadcrumb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A resident server is spawned detached with `stderr=DEVNULL`, so a dump to
    stderr is a dump into nothing. The file is the whole point."""
    registered = {}
    monkeypatch.setattr(srv.signal, "signal", lambda sig, handler: registered.update(sig=sig, handler=handler))

    remedy = srv._register_stack_dump_signal()
    assert remedy is not None

    assert registered["sig"] == signal.SIGUSR1
    assert callable(registered["handler"])
    assert srv._STACK_DUMP_FILE.name == str(tmp_path / srv.STACK_DUMP_FILENAME)
    assert str(tmp_path / srv.STACK_DUMP_FILENAME) in remedy
    assert str(srv.os.getpid()) in remedy

    registered["handler"](signal.SIGUSR1, None)
    deadline = time.monotonic() + 5.0
    target = tmp_path / srv.STACK_DUMP_FILENAME
    while time.monotonic() < deadline and "most recent call first" not in target.read_text(encoding="utf-8"):
        time.sleep(0.02)
    assert "most recent call first" in target.read_text(encoding="utf-8")


def test_the_dump_never_goes_through_faulthandler_register(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv.signal, "signal", lambda sig, handler: None)

    def _must_not_run(*a, **kw):  # pragma: no cover -- the assertion is that it never runs
        raise AssertionError("faulthandler.register reached")

    monkeypatch.setattr(srv.faulthandler, "register", _must_not_run, raising=False)

    assert srv._register_stack_dump_signal() is not None


@_POSIX_ONLY
def test_the_file_object_is_held_so_its_descriptor_cannot_be_collected(monkeypatch: pytest.MonkeyPatch) -> None:
    """`faulthandler.register` keeps only the fd. If the file object it came from
    is garbage-collected the fd closes, and the handler then writes into a closed
    — or recycled — descriptor. Holding it at module scope is the fix, so the
    reference is the assertion."""
    monkeypatch.setattr(srv.signal, "signal", lambda *a, **kw: None)

    srv._register_stack_dump_signal()

    assert srv._STACK_DUMP_FILE is not None
    assert not srv._STACK_DUMP_FILE.closed


@_POSIX_ONLY
def test_the_dump_appends_rather_than_truncating(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Several dumps over one server life must accumulate. An operator who takes
    a second sample to compare against the first must not destroy the first."""
    monkeypatch.setattr(srv.signal, "signal", lambda *a, **kw: None)
    target = tmp_path / srv.STACK_DUMP_FILENAME
    target.write_text("earlier dump\n", encoding="utf-8")

    srv._register_stack_dump_signal()
    srv._STACK_DUMP_FILE.write("later dump\n")
    srv._STACK_DUMP_FILE.flush()

    body = target.read_text(encoding="utf-8")
    assert "earlier dump" in body
    assert "later dump" in body


def test_the_absent_signal_branch_returns_none_rather_than_a_dead_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows has no SIGUSR1. Registering nothing and SAYING so is the
    contract: an operator who believes the box carries an instrument it does not
    is worse off than one told plainly that it does not."""
    monkeypatch.delattr(srv.signal, "SIGUSR1", raising=False)

    def _must_not_run(*a, **kw):  # pragma: no cover -- the assertion is that it never runs
        raise AssertionError("signal.signal reached on a platform with no SIGUSR1")

    monkeypatch.setattr(srv.signal, "signal", _must_not_run)

    assert srv._register_stack_dump_signal() is None


@pytest.mark.parametrize(
    "boom",
    [OSError("unwritable"), RuntimeError("handler refused"), ValueError("signal only works in main thread")],
)
def test_a_registration_failure_never_takes_the_server_down(monkeypatch: pytest.MonkeyPatch, boom) -> None:
    """A server that cannot describe itself must still serve. Every failure here
    degrades to `None`; none of them reaches the boot sequence as an exception."""

    def _boom(*a, **kw):
        raise boom

    monkeypatch.setattr(srv.signal, "SIGUSR1", 10, raising=False)
    monkeypatch.setattr(srv.signal, "signal", _boom)

    assert srv._register_stack_dump_signal() is None
    assert srv._STACK_DUMP_FILE is None


def test_an_unwritable_svc_dir_degrades_rather_than_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        srv.breadcrumb, "svc_dir", lambda engine_root=None: (_ for _ in ()).throw(OSError("no dir"))
    )

    assert srv._register_stack_dump_signal() is None


def test_the_dump_file_is_not_the_telemetry_file() -> None:
    """`telemetry.jsonl` is one JSON row per server life. A stack dump is
    free-form multi-thread text appended on request; sharing the file would make
    neither parseable."""
    from coordinator_core.warm import telemetry

    assert srv.STACK_DUMP_FILENAME != telemetry.TELEMETRY_FILENAME


@_POSIX_ONLY
def test_a_signal_storm_renders_once_while_a_render_is_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    registered = {}
    monkeypatch.setattr(srv.signal, "signal", lambda sig, handler: registered.update(handler=handler))
    started, release, renders = threading.Event(), threading.Event(), []

    def slow_render(_fh, header: str = "") -> None:
        renders.append(1)
        started.set()
        release.wait(5.0)

    monkeypatch.setattr(srv, "_append_rendered_stacks", slow_render)
    assert srv._register_stack_dump_signal() is not None

    registered["handler"](signal.SIGUSR1, None)
    assert started.wait(5.0)
    before = threading.active_count()
    for _ in range(50):
        registered["handler"](signal.SIGUSR1, None)
    assert threading.active_count() == before
    release.set()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and threading.active_count() >= before:
        time.sleep(0.02)

    registered["handler"](signal.SIGUSR1, None)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and len(renders) < 2:
        time.sleep(0.02)
    assert len(renders) == 2


@pytest.mark.skipif(sys.platform == "win32", reason="FIFO transport is POSIX-only")
def test_a_full_fifo_reports_the_request_as_pending(tmp_path: Path) -> None:
    fifo = srv._worker_stack_fifo_path(tmp_path, 4242)
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    filler = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    try:
        while True:
            try:
                os.write(filler, b"\0" * 4096)
            except BlockingIOError:
                break
        assert srv._signal_worker_stack(4242, tmp_path) is True
    finally:
        os.close(filler)
        os.close(reader)


def test_a_missing_fifo_reports_the_worker_unreachable(tmp_path: Path) -> None:
    assert srv._signal_worker_stack(4243, tmp_path) is False
