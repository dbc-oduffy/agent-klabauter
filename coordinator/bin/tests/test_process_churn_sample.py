"""Unit tests for coordinator/bin/process-churn-sample.py using a faked psutil."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "process-churn-sample.py"


def _load():
    spec = importlib.util.spec_from_file_location("process_churn_sample", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _NoSuch(Exception):
    pass


class _Denied(Exception):
    pass


class _Zombie(Exception):
    pass


class _FakeProc:
    def __init__(self, table, pid):
        if pid not in table:
            raise _NoSuch(pid)
        self._name, self._ppid = table[pid]
        self._table = table

    def name(self):
        return self._name

    def parent(self):
        if self._ppid not in self._table:
            return None
        return _FakeProc(self._table, self._ppid)


def _fake_psutil(mod, monkeypatch, snapshots, table):
    calls = {"i": 0}

    def pids():
        i = min(calls["i"], len(snapshots) - 1)
        calls["i"] += 1
        return list(snapshots[i])

    fake = type("FakePsutil", (), {})()
    fake.pids = pids
    fake.Process = lambda pid: _FakeProc(table, pid)
    fake.NoSuchProcess = _NoSuch
    fake.AccessDenied = _Denied
    fake.ZombieProcess = _Zombie
    monkeypatch.setattr(mod, "psutil", fake)


def _clock():
    t = {"v": 0.0}

    def clock():
        t["v"] += 1.0
        return t["v"]

    return clock


def test_counts_new_gone_and_breakdowns(monkeypatch):
    mod = _load()
    table = {
        1: ("python.exe", 0),
        10: ("git.exe", 1),
        11: ("conhost.exe", 10),
        12: ("git.exe", 1),
    }
    # pid 99 appears but is gone before read (absent from table).
    snapshots = [[1], [1, 10, 11, 99], [1, 10, 11, 99, 12], [1, 12]]
    _fake_psutil(mod, monkeypatch, snapshots, table)
    # clock: start=1, then 2,3,4... deadline start+3 -> loop ends after 3rd tick check
    result = mod.sample(seconds=3, interval_ms=1, clock=_clock(), sleep=lambda s: None)
    assert result["new_processes"] == 4
    assert result["gone_before_read"] == 1
    assert result["by_image"] == {"git.exe": 2, "conhost.exe": 1}
    assert result["by_parent_image"]["git.exe->conhost.exe"] == 1
    assert result["by_parent_image"]["python.exe->git.exe"] == 2
    assert result["spawns_per_s"] > 0


def test_main_json_output(monkeypatch, capsys):
    mod = _load()
    table = {1: ("python.exe", 0), 10: ("git.exe", 1)}
    _fake_psutil(mod, monkeypatch, [[1], [1, 10]], table)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    assert mod.main(["--seconds", "0", "--interval-ms", "1", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) >= {"spawns_per_s", "gone_before_read", "by_image", "by_parent_image"}
    assert out["by_image"] == {"git.exe": 1}


def test_main_table_output(monkeypatch, capsys):
    mod = _load()
    _fake_psutil(mod, monkeypatch, [[1], [1]], {1: ("python.exe", 0)})
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    assert mod.main(["--seconds", "0", "--interval-ms", "1"]) == 0
    assert "spawns_per_s=" in capsys.readouterr().out


def test_missing_psutil_is_typed_refusal(monkeypatch, capsys):
    mod = _load()
    monkeypatch.setattr(mod, "psutil", None)
    assert mod.main(["--seconds", "0"]) == mod.MISSING_PSUTIL_EXIT
    assert "psutil" in capsys.readouterr().err
