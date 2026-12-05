"""Batch-shape falsifier for _external_session_snapshot: offline fixtures, no CLI, socket or live DB."""
import importlib.util
import json
import sqlite3
from contextlib import closing
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

_BIN = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("router_discovery_batch", _BIN / "unimatrix-peer-router.py")
R = importlib.util.module_from_spec(spec)
spec.loader.exec_module(R)

LIVE_PIDS = set(range(1000, 1700))
DEAD_PID = 99999
FAR_BOX = "far-box"
ROSTER_SIZE = 105


def _uid(tag):
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, "discovery-batch-" + str(tag)))


def _db(home, ids, child_ids=()):
    with closing(sqlite3.connect(Path(home) / "state_5.sqlite")) as conn, conn:
        conn.execute("CREATE TABLE threads(id TEXT,cwd TEXT,source TEXT,thread_source TEXT,agent_path TEXT)")
        for tid in ids:
            conn.execute("INSERT INTO threads VALUES(?,?,?,?,?)", (tid, str(home), "vscode", "user", None))
        for tid in child_ids:
            conn.execute("INSERT INTO threads VALUES(?,?,?,?,?)",
                         (tid, str(home), json.dumps({"subagent": {"thread_spawn": {"depth": 1}}}),
                          "subagent", "/root/child"))


def _local(name, pid, target, **extra):
    return {"name": name, "vendor": "codex", "pid": pid, "target": target, "session_id": target, **extra}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    roster = R._roster()
    monkeypatch.setattr(roster, "session_identity",
                        lambda e: {"vendor": e.get("vendor", "unknown")})
    monkeypatch.setattr(roster, "claude_worker", lambda e, *a, **k: e.get("role") == "worker")
    monkeypatch.setattr(roster, "pid_alive", lambda pid: pid in LIVE_PIDS)
    monkeypatch.setattr(roster, "proc_start", lambda pid: "birth-" + str(pid))
    monkeypatch.setattr(roster, "pid_domain", lambda: "test-domain")
    contract = R._contract()
    monkeypatch.setattr(contract, "local_box", lambda: "local-box")
    monkeypatch.setattr(contract, "box_id", lambda b: b)
    home = tmp_path / "codex"
    home.mkdir()
    router = R.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                      endpoint_dir=tmp_path / "eps", adapters={})
    router.codex_home = home
    return router, home


def _roster_105(home):
    """105 rows covering every shape the discovery path classifies."""
    ids = {"missing": _uid("missing"), "mismatch_a": _uid("mm-a"), "mismatch_b": _uid("mm-b"),
           "dead": _uid("dead"), "child": _uid("child"), "transport": _uid("transport")}
    roots = [_uid("root-%d" % i) for i in range(80)]
    _db(home, roots + [ids["mismatch_a"], ids["mismatch_b"], ids["dead"], ids["transport"]],
        child_ids=[ids["child"]])
    entries = [_local("local-root-%d" % i, 1000 + i, t) for i, t in enumerate(roots)]
    entries += [
        _local("local-child", 1100, ids["child"]),
        _local("missing-row", 1101, ids["missing"]),
        _local("mismatch", 1102, ids["mismatch_a"], session_id=ids["mismatch_b"]),
        _local("dead-local", DEAD_PID, ids["dead"]),
        _local("malformed-uuid", 1103, "not-a-uuid"),
        _local("transport-row", 1104, ids["transport"], unimatrixTransport=True),
    ]
    remote = {"vendor": "codex", "unimatrixRemote": "me@far", "macSocketPath": "uds:/x.sock",
              "box": FAR_BOX, "farPid": 812, "pidDomain": "test-domain"}
    entries += [
        {"name": "remote-live.far", "pid": 1105, "procStart": "birth-1105", **remote},
        {"name": "remote-stale.far", "pid": 1106, "procStart": "birth-OTHER", **remote},
    ]
    entries += [{"name": "claude-root-%d" % i, "vendor": "claude", "pid": 1200 + i, "role": "root"}
                for i in range(5)]
    entries += [{"name": "claude-worker-%d" % i, "vendor": "claude", "pid": 1300 + i, "role": "worker"}
                for i in range(5)]
    extra = [_uid("pad-%d" % i) for i in range(ROSTER_SIZE - len(entries))]
    _db_more(home, extra)
    entries += [_local("pad-root-%d" % i, 1400 + i, t) for i, t in enumerate(extra)]
    assert len(entries) == ROSTER_SIZE
    return entries


def _db_more(home, ids):
    with closing(sqlite3.connect(Path(home) / "state_5.sqlite")) as conn, conn:
        for tid in ids:
            conn.execute("INSERT INTO threads VALUES(?,?,?,?,?)", (tid, str(home), "vscode", "user", None))


def _reference(router, rows):
    """Per-target HEAD semantics: external_codex_sendable called once per entry."""
    roster = R._roster()
    return [e for e in rows
            if isinstance(e.get("name"), str) and e["name"] not in router.peers
            and e["name"] not in router.transport_sources and not e.get("unimatrixTransport")
            and isinstance(e.get("pid"), int) and roster.pid_alive(e["pid"])
            and router.external_codex_sendable(e)]


def _count_connects(monkeypatch):
    real, calls = sqlite3.connect, []

    def counting(*a, **k):
        calls.append(a)
        return real(*a, **k)
    monkeypatch.setattr(sqlite3, "connect", counting)
    return calls


def test_batched_snapshot_names_equal_per_target_reference(harness):
    router, home = harness
    rows = _roster_105(home)
    expected = [e["name"] for e in _reference(router, rows)]
    _, eligible = router._external_session_snapshot(rows)
    got = [e["name"] for e in eligible]
    assert got == expected
    assert "local-child" not in got and "missing-row" not in got and "mismatch" not in got
    assert "dead-local" not in got and "malformed-uuid" not in got and "transport-row" not in got
    assert "remote-live.far" in got and "remote-stale.far" not in got
    assert "claude-root-0" in got and "claude-worker-0" not in got
    assert "local-root-0" in got and len(got) > 80


def test_snapshot_opens_state_db_once(harness, monkeypatch):
    router, home = harness
    rows = _roster_105(home)
    calls = _count_connects(monkeypatch)
    router._external_session_snapshot(rows)
    assert len(calls) == 1, "sqlite3.connect calls per snapshot: %d" % len(calls)


def test_snapshot_without_local_codex_row_opens_no_db(harness, monkeypatch):
    router, home = harness
    rows = [e for e in _roster_105(home) if e.get("vendor") != "codex" or e.get("unimatrixRemote")]
    calls = _count_connects(monkeypatch)
    router._external_session_snapshot(rows)
    assert len(calls) == 0


def _snapshot_cpu(router, home, count):
    ids = [_uid("flat-%d-%d" % (count, i)) for i in range(count)]
    _db(home, ids)
    rows = [_local("flat-%d" % i, 1000 + (i % 600), t) for i, t in enumerate(ids)]
    best = None
    for _ in range(5):
        start = time.process_time()
        router._external_session_snapshot(rows)
        spent = time.process_time() - start
        best = spent if best is None else min(best, spent)
    return best


def test_snapshot_cpu_is_flat_in_local_row_count(harness, tmp_path):
    router, home = harness
    small = _snapshot_cpu(router, home, 24)
    (home / "state_5.sqlite").unlink()
    large = _snapshot_cpu(router, home, 400)
    assert large / 400 <= 2 * max(small / 24, 2e-5), "cpu 24 rows %.2f ms, 400 rows %.2f ms" % (small * 1e3, large * 1e3)
