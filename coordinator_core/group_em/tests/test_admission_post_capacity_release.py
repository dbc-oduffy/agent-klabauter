"""Tests for the END hook of coordinator_core.group_em.admission_post; every case writes under tmp_path only."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import admission_post, nomination
from coordinator_core.group_em import capacity_admit as ca

GEM = {"session_id": "gem", "live": True}


def _gone_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    proc.wait()
    return proc.pid


def _row(run, **extra) -> dict:
    return {"run": run, "job_type": "t", "box_id": "local", "granted_at": time.time(), "ttl_s": 600.0,
            "ram_mb": 1000, "vram_mib": 10, "cores": 1, **extra}


def _put(home: Path, *rows: dict) -> Path:
    path = ca.grants_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")
    return path


def _gdir(home: Path) -> Path:
    return home / "state" / "group-em"


def _holder(monkeypatch, record) -> None:
    monkeypatch.setattr(nomination, "box_holder", lambda directory=None, now=None: record)
    monkeypatch.setattr(nomination, "fleet_holder", lambda directory=None, now=None, local_id=None: None)


def _channel_lines(home: Path) -> list[dict]:
    path = admission_post.admission_path(_gdir(home))
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def _end(home: Path, run="go-a", sid="me", pids=(), **kw) -> dict:
    return admission_post.post("END", sid, list(pids), run=run, directory=_gdir(home), **kw)


def test_an_end_with_its_pids_gone_releases_and_reads_the_box_back(tmp_path: Path, monkeypatch) -> None:
    _holder(monkeypatch, GEM)
    _put(tmp_path, _row("go-a", owner_sid="me"), _row("go-b"))
    out = _end(tmp_path, pids=[_gone_pid()])
    assert out["delivered"] is True
    rel = out["capacity_release"]
    assert rel["ok"] is True and rel["released"] is True and rel["reason"] == "ended"
    assert [r["run"] for r in rel["remaining"]] == ["go-b"]
    assert [r["run"] for r in ca.read_held(None, tmp_path)] == ["go-b"]


def test_a_live_pid_keeps_the_grant(tmp_path: Path, monkeypatch) -> None:
    _holder(monkeypatch, GEM)
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    before = path.read_bytes()
    out = _end(tmp_path, pids=[os.getpid()])
    assert out["delivered"] is True
    assert out["capacity_release"]["reason"] == "pid_alive" and out["capacity_release"]["released"] is False
    assert path.read_bytes() == before


def test_a_pidless_end_is_verified_from_the_start_line(tmp_path: Path, monkeypatch) -> None:
    _holder(monkeypatch, GEM)
    _put(tmp_path, _row("go-a", owner_sid="me"))
    admission_post.post("START", "me", [], run="go-a", directory=_gdir(tmp_path), now=time.time() - 5)
    gone = _gone_pid()
    lines = admission_post.admission_path(_gdir(tmp_path))
    start = json.loads(lines.read_text().splitlines()[0])
    start["pids"] = [gone]
    lines.write_text(json.dumps(start) + "\n", encoding="utf-8")
    out = _end(tmp_path)
    assert out["capacity_release"]["released"] is True
    assert [x["phase"] for x in _channel_lines(tmp_path)] == ["START", "END"]


def test_another_sessions_end_is_an_owner_mismatch(tmp_path: Path, monkeypatch) -> None:
    _holder(monkeypatch, GEM)
    path = _put(tmp_path, _row("go-a", owner_sid="me"))
    before = path.read_bytes()
    out = _end(tmp_path, sid="stranger", pids=[_gone_pid()])
    assert out["delivered"] is True
    assert out["capacity_release"]["reason"] == "owner_mismatch" and path.read_bytes() == before


def test_the_spooled_no_holder_path_releases(tmp_path: Path, monkeypatch) -> None:
    _holder(monkeypatch, None)
    _put(tmp_path, _row("go-a", owner_sid="me"), _row("go-b"))
    out = _end(tmp_path, pids=[_gone_pid()])
    assert out["posted"] is False and out["degraded"] is True and out["spooled"] is True
    assert out["capacity_release"]["released"] is True
    assert [r["run"] for r in out["capacity_release"]["remaining"]] == ["go-b"]


def test_a_second_end_reports_already_absent_and_neighbours_survive(tmp_path: Path, monkeypatch) -> None:
    _holder(monkeypatch, GEM)
    _put(tmp_path, _row("go-a", owner_sid="me"), _row("go-b"))
    gone = _gone_pid()
    assert _end(tmp_path, pids=[gone])["capacity_release"]["released"] is True
    again = _end(tmp_path, pids=[gone])["capacity_release"]
    assert again["ok"] is True and again["released"] is False and again["reason"] == "already_absent"
    assert [r["run"] for r in again["remaining"]] == ["go-b"]


def test_a_release_failure_never_changes_posted_or_delivered(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.group_em import capacity_release

    _holder(monkeypatch, GEM)

    def boom(*a, **k):
        raise RuntimeError("nope")

    monkeypatch.setattr(capacity_release, "release", boom)
    out = _end(tmp_path, pids=[_gone_pid()])
    assert out["posted"] is True and out["delivered"] is True
    assert out["capacity_release"]["ok"] is False and out["capacity_release"]["released"] is False


def test_the_end_line_failing_to_write_keeps_the_release(tmp_path: Path, monkeypatch) -> None:
    _holder(monkeypatch, GEM)
    _put(tmp_path, _row("go-a", owner_sid="me"))
    monkeypatch.setattr(admission_post, "_append_verified", lambda path, data: "write_failed:OSError:x")
    out = _end(tmp_path, pids=[_gone_pid()])
    assert out["posted"] is False
    assert out["capacity_release"]["released"] is True


def test_start_request_and_a_runless_end_gain_no_key(tmp_path: Path, monkeypatch) -> None:
    _holder(monkeypatch, GEM)
    assert "capacity_release" not in admission_post.post("START", "me", [], run="go-a", directory=_gdir(tmp_path))
    assert "capacity_release" not in admission_post.post(
        "REQUEST", "me", [], run="go-a", directory=_gdir(tmp_path), declared_peak_mb=10.0)
    assert "capacity_release" not in admission_post.post("END", "me", [], run="", directory=_gdir(tmp_path))


def test_a_busy_ledger_never_delays_the_end(tmp_path: Path, monkeypatch) -> None:
    from coordinator_core.group_em.atomic_record import holder_lock

    _holder(monkeypatch, {"session_id": "gem", "live": True})
    ledger = _put(tmp_path, _row("go-a", owner_sid="me"))
    before = ledger.read_bytes()
    with holder_lock(ledger, timeout=1.0):
        began = time.monotonic()
        out = _end(tmp_path, pids=[_gone_pid()])
        waited = time.monotonic() - began
    assert out["delivered"] is True and out["capacity_release"]["reason"] == "ledger_unavailable", out
    assert waited < 1.0 and ledger.read_bytes() == before
