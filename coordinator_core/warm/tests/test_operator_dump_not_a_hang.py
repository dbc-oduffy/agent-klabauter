"""Operator dump requests are woken by datagram and never count as hangs; real stalls still restart."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core.warm import breadcrumb, hang_restart, server

NOW = 1_800_000_000.0


def _stamp(epoch: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(epoch))


def _records(stall: Path, n: int, key: str, *, end: float = NOW, pid: int = 111) -> None:
    stall.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (stall / f"{_stamp(end - i)}-{pid}-{key}{i if key != hang_restart.OPERATOR_STOP_KEY else ''}.txt").write_text("x")


def _decide(tmp_path: Path):
    exits: list = []
    out = hang_restart.maybe_restart(tmp_path / "stall-dumps", server_pid=777, now=NOW, exit_fn=exits.append)
    return out, exits, tmp_path / hang_restart.HANG_RESTART_LOG_FILENAME


@pytest.fixture(autouse=True)
def _clean_hang_state(monkeypatch):
    monkeypatch.setattr(hang_restart, "_progress_last", None)
    monkeypatch.setattr(hang_restart, "_worker_replacer", None)
    monkeypatch.setattr(hang_restart, "_first_suppress", {})


def test_operator_stop_records_are_not_hang_evidence(tmp_path):
    stall = tmp_path / "stall-dumps"
    stall.mkdir()
    for i in range(40):
        (stall / f"{_stamp(NOW - i % 50)}-{i}-{hang_restart.OPERATOR_STOP_KEY}.txt").write_text("x")
    out, exits, log = _decide(tmp_path)
    assert out is None and exits == [] and not log.exists()
    assert hang_restart._recent_dumps(stall, NOW - 60) == []
    assert hang_restart._window_io_held(stall, NOW - 60) is False


def test_eight_real_stalls_still_restart_and_ignore_the_operator_records_beside_them(tmp_path):
    stall = tmp_path / "stall-dumps"
    _records(stall, 40, hang_restart.OPERATOR_STOP_KEY)
    _records(stall, hang_restart.HANG_DUMP_THRESHOLD, "k", pid=2)
    out, exits, log = _decide(tmp_path)
    assert out == "restart" and exits == [777]
    (line,) = log.read_text(encoding="utf-8").splitlines()
    assert f"count={hang_restart.HANG_DUMP_THRESHOLD}" in line


def test_operator_records_do_not_top_up_a_short_real_stall_streak(tmp_path):
    stall = tmp_path / "stall-dumps"
    _records(stall, 40, hang_restart.OPERATOR_STOP_KEY)
    _records(stall, hang_restart.HANG_DUMP_THRESHOLD - 1, "k", pid=2)
    out, exits, log = _decide(tmp_path)
    assert out is None and exits == [] and not log.exists()


def test_hang_record_predicate_skips_recycle_and_operator_stop_only():
    assert hang_restart.counts_as_hang_record("20260101T000000Z-1-k.txt")
    assert not hang_restart.counts_as_hang_record("20260101T000000Z-1-recycle.txt")
    assert not hang_restart.counts_as_hang_record("20260101T000000Z-1-operator-stop.txt")


def test_the_poll_is_not_ten_times_a_second():
    assert server.DUMP_REQUEST_POLL_SECS >= 5.0


class _SteppedTime:
    """`time` whose no-argument `gmtime` advances one second per call, so records written back to back
    carry distinct one-second stamps."""

    def __init__(self) -> None:
        self._t = int(time.time())

    def gmtime(self, *args):
        if args:
            return time.gmtime(*args)
        self._t += 1
        return time.gmtime(self._t)

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture
def _fast_dump(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "time", _SteppedTime())
    monkeypatch.setattr(server, "_render_all_thread_stacks", lambda: "stacks\n")
    monkeypatch.setattr(server, "_collect_worker_stacks", lambda _d: "")
    monkeypatch.setattr(server, "_fs_probe_ms", lambda _d: 0)
    monkeypatch.setattr(server, "_repo_drive_probe_ms", lambda _r: 0)
    monkeypatch.setattr(server, "_engine_clone_root", lambda: tmp_path)
    monkeypatch.setattr(server, "_read_engine_stamp_lines", lambda: "")
    from coordinator_core.warm import box_sample, io_probe

    monkeypatch.setattr(box_sample, "box_side_lines", lambda: "")
    monkeypatch.setattr(io_probe, "arm", lambda *a, **k: None)
    monkeypatch.setattr(server, "_WORKER_STALL_DIR", None)


def _decision_spy(monkeypatch):
    real = hang_restart.maybe_restart
    calls: list = []
    exits: list = []

    def spy(stall_dir, *, server_pid, **kw):
        calls.append(stall_dir)
        return real(stall_dir, server_pid=server_pid, exit_fn=exits.append, **kw)

    monkeypatch.setattr(hang_restart, "maybe_restart", spy)
    return calls, exits


def _request_and_wait(svc: Path, port: int, secs: float = 5.0) -> bool:
    request = svc / server.DUMP_REQUEST_FILENAME
    request.write_text("", encoding="utf-8")
    server._send_dump_wake(port)
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if not request.exists():
            return True
        time.sleep(0.005)
    return False


def _published_port(svc: Path) -> int:
    deadline = time.monotonic() + 5
    path = svc / server.DUMP_REQUEST_PORT_FILENAME
    while time.monotonic() < deadline:
        try:
            return int(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            time.sleep(0.01)
    raise AssertionError("poll thread published no port")


def test_forty_dump_requests_through_the_poll_thread_write_forty_records_and_no_restart(
    tmp_path, monkeypatch, _fast_dump
):
    svc = tmp_path / "svc"
    svc.mkdir()
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda *_a, **_k: svc)
    calls, exits = _decision_spy(monkeypatch)
    stop = server._start_dump_request_poll(tmp_path)
    try:
        port = _published_port(svc)
        for _ in range(40):
            assert _request_and_wait(svc, port)
    finally:
        stop.set()
    records = sorted((svc / server._STALL_DUMPS_DIRNAME).glob("*-operator-stop.txt"))
    assert len(records) == 40
    assert calls == [] and exits == []
    assert not (svc / hang_restart.HANG_RESTART_LOG_FILENAME).exists()


def test_eight_real_stall_records_still_reach_the_restart_decision(tmp_path, monkeypatch, _fast_dump):
    calls, exits = _decision_spy(monkeypatch)
    stall = tmp_path / "svc" / server._STALL_DUMPS_DIRNAME
    for _ in range(hang_restart.HANG_DUMP_THRESHOLD):
        server._write_stall_record(stall, None, key="real-hang", full=True)
    assert len(calls) == hang_restart.HANG_DUMP_THRESHOLD
    assert exits == [server.os.getpid()]


@pytest.mark.deliberate_wall_clock(reason="the thread waits on a long timeout; the stop must end it at once")
def test_stop_event_ends_the_poll_thread_without_waiting_out_the_timeout(tmp_path, monkeypatch):
    import threading

    svc = tmp_path / "svc"
    svc.mkdir()
    stop = server._DumpPollStop()
    thread = threading.Thread(target=server._poll_dump_requests, args=(svc, svc / "stall-dumps", stop), daemon=True)
    thread.start()
    _published_port(svc)
    began = time.monotonic()
    stop.set()
    thread.join(3)
    assert not thread.is_alive()
    assert time.monotonic() - began < 2.0
    assert not (svc / server.DUMP_REQUEST_PORT_FILENAME).exists()


def test_a_request_written_by_hand_is_served_by_the_timeout_alone(tmp_path, monkeypatch, _fast_dump):
    import threading

    svc = tmp_path / "svc"
    svc.mkdir()
    monkeypatch.setattr(server, "DUMP_REQUEST_POLL_SECS", 0.2)
    stop = server._DumpPollStop()
    thread = threading.Thread(target=server._poll_dump_requests, args=(svc, svc / "stall-dumps", stop), daemon=True)
    thread.start()
    try:
        request = svc / server.DUMP_REQUEST_FILENAME
        request.write_text("", encoding="utf-8")
        deadline = time.monotonic() + 3
        while request.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not request.exists()
    finally:
        stop.set()
        thread.join(2)


def test_a_failed_bind_falls_back_to_the_timeout(tmp_path, monkeypatch, _fast_dump):
    import threading

    svc = tmp_path / "svc"
    svc.mkdir()
    monkeypatch.setattr(server, "_bind_dump_wake_socket", lambda _svc: None)
    monkeypatch.setattr(server, "DUMP_REQUEST_POLL_SECS", 0.2)
    stop = server._DumpPollStop()
    thread = threading.Thread(target=server._poll_dump_requests, args=(svc, svc / "stall-dumps", stop), daemon=True)
    thread.start()
    try:
        request = svc / server.DUMP_REQUEST_FILENAME
        request.write_text("", encoding="utf-8")
        deadline = time.monotonic() + 3
        while request.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not request.exists()
        assert not (svc / server.DUMP_REQUEST_PORT_FILENAME).exists()
    finally:
        stop.set()
        thread.join(2)


@pytest.mark.skipif(server.os.name == "nt", reason="the NTFS owner inventory is not gated")
def test_fire_owner_maintenance_skips_an_unchanged_registry_and_reruns_on_a_changed_record(tmp_path, monkeypatch):
    import os

    from coordinator_core.ops.workflow_fire import fire, fire_owner_index
    from coordinator_core.warm import idle_watch

    idle_watch.GATE.reset_for_test()
    registry = tmp_path / "workflow-fires"
    registry.mkdir()
    record = registry / "f1.json"
    record.write_text("{}", encoding="utf-8")
    old = time.time() - 600
    for path in (record, registry):
        os.utime(path, (old, old))
    monkeypatch.setattr(fire, "_registry_dir", lambda _repo: str(registry))
    monkeypatch.setattr(fire_owner_index, "is_complete", lambda _registry: True)
    calls: list = []
    monkeypatch.setattr(server, "_prepare_fire_owners", lambda repo: calls.append(repo))

    now = time.time()
    server._prepare_fire_owners_gated(tmp_path, now)
    assert len(calls) == 1
    assert server._fire_owner_gate_skips(tmp_path, now + 15)
    server._prepare_fire_owners_gated(tmp_path, now + 15)
    assert len(calls) == 1

    record.write_text('{"changed": true}', encoding="utf-8")
    os.utime(record, (old, old + 1))
    assert not server._fire_owner_gate_skips(tmp_path, now + 30)
    server._prepare_fire_owners_gated(tmp_path, now + 30)
    assert len(calls) == 2
    idle_watch.GATE.reset_for_test()


@pytest.mark.skipif(server.os.name == "nt", reason="the NTFS owner inventory is not gated")
def test_fire_owner_maintenance_reruns_while_the_index_is_incomplete_or_the_registry_missing(tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import fire, fire_owner_index
    from coordinator_core.warm import idle_watch

    idle_watch.GATE.reset_for_test()
    monkeypatch.setattr(fire, "_registry_dir", lambda _repo: str(tmp_path / "absent"))
    calls: list = []
    monkeypatch.setattr(server, "_prepare_fire_owners", lambda repo: calls.append(repo))
    now = time.time()
    server._prepare_fire_owners_gated(tmp_path, now)
    server._prepare_fire_owners_gated(tmp_path, now + 15)
    assert len(calls) == 2

    registry = tmp_path / "workflow-fires"
    registry.mkdir()
    monkeypatch.setattr(fire, "_registry_dir", lambda _repo: str(registry))
    monkeypatch.setattr(fire_owner_index, "is_complete", lambda _registry: False)
    server._prepare_fire_owners_gated(tmp_path, now + 30)
    server._prepare_fire_owners_gated(tmp_path, now + 45)
    assert len(calls) == 4
    idle_watch.GATE.reset_for_test()


def test_datagram_content_is_never_trusted(tmp_path, monkeypatch, _fast_dump):
    svc = tmp_path / "svc"
    svc.mkdir()
    monkeypatch.setattr(breadcrumb, "svc_dir", lambda *_a, **_k: svc)
    stop = server._start_dump_request_poll(tmp_path)
    try:
        import socket

        port = _published_port(svc)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"dump now please", ("127.0.0.1", port))
        time.sleep(0.3)
        assert not (svc / server._STALL_DUMPS_DIRNAME).exists() or not list(
            (svc / server._STALL_DUMPS_DIRNAME).glob("*.txt")
        )
    finally:
        stop.set()
