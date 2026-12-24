"""Tests for unimatrix-registry-audit.py: record classification, positive-witness gone verdicts, router discovery."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

_spec = importlib.util.spec_from_file_location("unimatrix_registry_audit", BIN_DIR / "unimatrix-registry-audit.py")
audit = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(audit)

ROUTER = 1000
START = "Fri Dec  4 13:22:44 2026"
ALIVE = {ROUTER}


def _alive(pid):
    return pid in ALIVE


def _start(pid):
    return START


def _rec(name, **extra):
    base = {"peerProtocol": 1, "pid": ROUTER, "procStart": START, "name": name, "vendor": "mistral",
            "messagingSocketPath": "/live.sock", "unimatrixRouterPid": ROUTER, "unimatrixRouterStart": START}
    base.update(extra)
    return base


FNS = {"pid_alive_fn": _alive, "proc_start_fn": _start, "exists_fn": lambda p: p == "/live.sock"}


def test_live_peer_is_not_gone():
    assert audit.peer_gone("1000.aaaaaaaaaaaaaaaa.json", _rec("m1"), {ROUTER}, **FNS) is None


def test_missing_route_is_a_positive_witness():
    rec = _rec("m1", messagingSocketPath="/gone.sock")
    assert audit.peer_gone("1000.aaaaaaaaaaaaaaaa.json", rec, {ROUTER}, **FNS) is True


def test_grok_host_pid_gone_is_a_positive_witness():
    rec = _rec("g1", vendor="grok", hostPid=4242, hostProcStart=START)
    assert audit.peer_gone("1000.aaaaaaaaaaaaaaaa.json", rec, {ROUTER}, **FNS) is True


def test_dead_owner_router_orphans_the_record():
    rec = _rec("m1", unimatrixRouterPid=2000, pid=2000)
    assert audit.peer_gone("2000.aaaaaaaaaaaaaaaa.json", rec, {ROUTER}, **FNS) is True


def test_owner_pid_reused_by_another_process_is_gone():
    rec = _rec("m1", unimatrixRouterPid=ROUTER, unimatrixRouterStart="Thu Jan  1 00:00:00 2026")
    assert audit.peer_gone("x.json", rec, set(), **FNS) is True


def test_real_session_record_is_not_judged():
    rec = {"pid": ROUTER, "name": "real", "vendor": "claude", "procStart": START}
    assert audit.peer_gone("1000.json", rec, {ROUTER}, **FNS) is None
    assert audit.owner_router_pid("1000.json", rec, {ROUTER}) is None


def test_audit_records_counts_proxy_transport_and_gone(tmp_path):
    def put(fname, rec):
        (tmp_path / fname).write_text(json.dumps(rec), encoding="utf-8")

    put("1000.aaaaaaaaaaaaaaaa.json", _rec("m1"))
    put("1000.bbbbbbbbbbbbbbbb.json", _rec("m2", messagingSocketPath="/gone.sock"))
    put("1000.cccccccccccccccc.json", _rec("unimatrix-transport-x-on-box", vendor="transport"))
    put("1000.dddddddddddddddd.json", _rec("unimatrix-transport-y-on-box", vendor="transport",
                                           messagingSocketPath="/gone.sock"))
    put("7.json", {"pid": 7, "name": "real", "vendor": "claude", "peerProtocol": 1})
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    (tmp_path / "1000.key").write_text("k", encoding="utf-8")
    got = audit.audit_records(tmp_path, {ROUTER}, **FNS)
    assert got["total_records"] == 6
    assert got["unparseable_records"] == 1
    assert got["session_records"] == 1
    assert got["proxy_records"] == 4
    assert got["transport_records"] == 2
    assert got["gone_peer_proxy_records"] == 1
    assert got["gone_peer_transport_records"] == 1
    assert got["delivered_faces_held"] == 1
    assert got["records_by_owner_pid"] == {"1000": 4}


def test_parse_router_argv_serve_vs_subcommand():
    py = "/usr/bin/python3"
    script = "/x/unimatrix/unimatrix-peer-router.py"
    assert audit.parse_router_argv([py, script]) == {"state_dir": None, "sessions_dir": None}
    got = audit.parse_router_argv([py, script, "--state-dir", "/s", "--sessions-dir=/d"])
    assert got == {"state_dir": "/s", "sessions_dir": "/d"}
    assert audit.parse_router_argv([py, script, "discovery-stats"]) is None
    assert audit.parse_router_argv([py, script, "--restart"]) is None
    assert audit.parse_router_argv(["grep", script]) is None
    assert audit.parse_router_argv([py, "other.py", "--x", script]) is None


def test_find_routers_reports_each_state_dir():
    table = [(10, "python3 /x/unimatrix-peer-router.py"),
             (11, "python3 /x/unimatrix-peer-router.py --state-dir /other"),
             (12, "grep unimatrix-peer-router.py"), (13, "python3 other.py")]
    argv = {10: ["python3", "/x/unimatrix-peer-router.py"],
            11: ["python3", "/x/unimatrix-peer-router.py", "--state-dir", "/other"],
            12: ["grep", "unimatrix-peer-router.py"]}
    got = audit.find_routers(table, argv_fn=argv.get)
    assert [(r["pid"], r["state_dir"]) for r in got] == [(10, None), (11, "/other")]


def test_cpu_text_seconds_formats():
    assert audit._cpu_text_seconds("89:35.52") == 89 * 60 + 35.52
    assert audit._cpu_text_seconds("1-02:03:04") == 86400 + 2 * 3600 + 3 * 60 + 4
    assert audit._cpu_text_seconds("garbage") is None


def _fake_ps(monkeypatch, listing):
    started = []

    def _run(argv, **kwargs):
        started.append(argv)
        return subprocess.CompletedProcess(argv, 1, listing, "")

    monkeypatch.setattr(audit.sys, "platform", "linux")
    monkeypatch.setattr(audit.subprocess, "run", _run)
    return started


@pytest.mark.parametrize("count", [1, 5])
def test_sample_cpu_starts_two_processes_whatever_the_pid_count(monkeypatch, count):
    pids = list(range(100, 100 + count))
    started = _fake_ps(monkeypatch, "".join(f"  {p} 0:01.00\n" for p in pids))
    assert audit.sample_cpu(pids, 0.01) == {p: 0.0 for p in pids}
    assert len(started) == 2


def test_cpu_seconds_many_reads_a_dead_pid_as_none(monkeypatch):
    _fake_ps(monkeypatch, "  100 1:02.50\n")
    assert audit.cpu_seconds_many([100, 200]) == {100: 62.5, 200: None}


def test_cpu_seconds_many_starts_nothing_for_no_pids(monkeypatch):
    started = _fake_ps(monkeypatch, "")
    assert audit.cpu_seconds_many([]) == {}
    assert started == []


def test_main_prints_the_acceptance_keys(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(audit, "find_routers", lambda: [])
    assert audit.main(["--sample-seconds", "0", "--sessions-dir", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    for key in ("total_records", "gone_peer_proxy_records", "gone_peer_transport_records",
                "delivered_faces_held", "router_processes", "router_pids", "router_idle_cpu_cores"):
        assert key in out
    assert out["router_processes"] == 0
