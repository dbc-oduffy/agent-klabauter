"""Runs every shape in fixtures/session_registry_key_variants.json through parse_row."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

_BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_BIN))

from lib import session_registry  # noqa: E402

_FIXTURE = Path(__file__).parent / "fixtures" / "session_registry_key_variants.json"
_CASES = json.loads(_FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _CASES, ids=[c["label"] for c in _CASES])
def test_parse_row_projection(case, tmp_path):
    path = tmp_path / "row.json"
    path.write_text(json.dumps(case["file"]), encoding="utf-8")
    row = session_registry.parse_row(path)
    if case["expected"] is None:
        assert row is None
        return
    assert row is not None
    projection = {k: getattr(row, k) for k in case["expected"]}
    assert projection == case["expected"]
    assert row.path == path


def _write(directory, name, data):
    (directory / name).write_text(json.dumps(data), encoding="utf-8")


def _proxy(pid, vendor="mistral", target="t1"):
    return {"sessionId": f"peer-{vendor}-{pid}", "pid": pid, "peerProtocol": 1, "vendor": vendor,
            "unimatrixRouterPid": pid, "target": target}


def test_proxy_record_with_live_router_and_no_witness_is_live(tmp_path, monkeypatch):
    _write(tmp_path, "a.json", _proxy(os.getpid()))
    monkeypatch.setattr(session_registry, "live_router_pids", lambda: {os.getpid()})
    live, row = session_registry.is_live({"session_id": f"peer-mistral-{os.getpid()}"}, tmp_path)
    assert live is True and row is not None


def test_proxy_record_whose_router_is_gone_is_not_live_though_pid_alive(tmp_path, monkeypatch):
    _write(tmp_path, "a.json", _proxy(os.getpid()))
    monkeypatch.setattr(session_registry, "live_router_pids", lambda: set())
    live, _ = session_registry.is_live({"session_id": f"peer-mistral-{os.getpid()}"}, tmp_path)
    assert live is False


def test_proxy_record_whose_host_session_ended_is_not_live(tmp_path, monkeypatch):
    from _unimatrix import registry_liveness

    _write(tmp_path, "a.json", _proxy(os.getpid()))
    monkeypatch.setattr(session_registry, "live_router_pids", lambda: {os.getpid()})
    monkeypatch.setattr(registry_liveness, "_host_session_ended", lambda provider, sid: True)
    live, _ = session_registry.is_live({"session_id": f"peer-mistral-{os.getpid()}"}, tmp_path)
    assert live is False


def test_real_session_with_peer_protocol_still_judged_by_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(session_registry, "live_router_pids", lambda: set())
    _write(tmp_path, "a.json", {"sessionId": "real-1", "pid": os.getpid(), "peerProtocol": 1})
    _write(tmp_path, "b.json", {"sessionId": "real-2", "pid": 2**22 + 7, "peerProtocol": 1})
    assert session_registry.is_live({"session_id": "real-1"}, tmp_path)[0] is True
    assert session_registry.is_live({"session_id": "real-2"}, tmp_path)[0] is False


def test_live_router_pids_reads_router_pid_file(tmp_path, monkeypatch):
    from _unimatrix import proc

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    pid_file = tmp_path / "unimatrix" / "router" / "router.pid.json"
    pid_file.parent.mkdir(parents=True)
    pid_file.write_text(json.dumps({"pid": os.getpid(), "procStart": proc.proc_start(os.getpid())}), encoding="utf-8")
    assert session_registry.live_router_pids() == {os.getpid()}
    pid_file.write_text(json.dumps({"pid": os.getpid(), "procStart": "not-the-start"}), encoding="utf-8")
    assert session_registry.live_router_pids() == set()
    pid_file.unlink()
    assert session_registry.live_router_pids() == set()


def test_live_router_pids_resolves_through_singleton_holder_record(tmp_path, monkeypatch):
    from _unimatrix import paths, proc, singleton

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    holder = singleton.lock_path("peer-router", paths.local_box()).with_suffix(".holder.json")
    holder.parent.mkdir(parents=True)
    rec = {"pid": os.getpid(), "procStart": proc.proc_start(os.getpid()), "role": "peer-router"}
    holder.write_text(json.dumps(rec), encoding="utf-8")
    assert session_registry.live_router_pids() == {os.getpid()}
    holder.write_text(json.dumps({**rec, "procStart": "not-the-start"}), encoding="utf-8")
    assert session_registry.live_router_pids() == set()
    holder.write_text(json.dumps({**rec, "pid": 2**22 + 7}), encoding="utf-8")
    assert session_registry.live_router_pids() == set()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset() is POSIX-only; the rule applies to macOS alone")
def test_live_router_pids_accepts_a_utc_or_local_stamp_on_darwin(tmp_path, monkeypatch):
    from _unimatrix import proc

    monkeypatch.setenv("TZ", "EST+5")
    time.tzset()
    try:
        monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(session_registry, "pid_alive", lambda pid: True)
        monkeypatch.setattr(proc, "proc_start", lambda pid, platform=None: "Tue Dec 22 21:30:00 2026")
        pid_file = tmp_path / "unimatrix" / "router" / "router.pid.json"
        pid_file.parent.mkdir(parents=True)
        for stamp, expected in (("Wed Dec 23 02:30:00 2026", {4242}), ("Tue Dec 22 21:30:00 2026", {4242}),
                                ("Wed Dec 23 03:30:00 2026", set())):
            pid_file.write_text(json.dumps({"pid": 4242, "procStart": stamp}), encoding="utf-8")
            assert session_registry.live_router_pids() == expected, stamp
    finally:
        monkeypatch.undo()
        time.tzset()


def test_unparseable_file_is_rejected(tmp_path):
    path = tmp_path / "row.json"
    path.write_text("{not json", encoding="utf-8")
    assert session_registry.parse_row(path) is None
