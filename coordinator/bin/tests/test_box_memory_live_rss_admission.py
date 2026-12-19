"""A live holder's admission reservation is its measured RSS."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

_HOST = Path(__file__).resolve().parents[1] / "lib" / "box_memory_host.py"
_spec = importlib.util.spec_from_file_location("box_memory_host_live_rss_under_test", _HOST)
host = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = host
_spec.loader.exec_module(host)

GIB = host.GIB
MB = 1024 * 1024
PEAK_GIB = 1.2
COMMAND_KEY = "grok-workflow-plan"
_CREATE_TIME = 10.0
_HOLDER_PID = 5
_NEWCOMER_PID = 9001


def _rss_bytes(rss_mb: float) -> int:
    return int(rss_mb * MB)


def _status(avail: int) -> host.MemoryStatus:
    return host.MemoryStatus(avail, 64 * GIB, 0, 100 * GIB)


def _seams(rss_mb: float) -> dict:
    return dict(
        rss_fn=lambda _pid, rss_mb=rss_mb: float(rss_mb),
        alive_fn=lambda _pid: True,
        create_time_fn=lambda _pid: _CREATE_TIME,
        image_fn=lambda _pid: "python.exe",
        now_fn=lambda: 1000.0,
    )


def _ledger(tmp_path: Path, declared_peak_mb: int) -> Path:
    adm = tmp_path / "admission.jsonl"
    adm.write_text(json.dumps({
        "phase": "START",
        "session_id": "holder",
        "run": "box-memory-snapshot",
        "pids": [_HOLDER_PID],
        "declared_peak_mb": declared_peak_mb,
        "create_time": _CREATE_TIME,
    }) + "\n", encoding="utf-8")
    return adm


def _admit(tmp_path: Path, *, declared_peak_mb: int, rss_mb: float, avail: int):
    """Drive ``admit_and_register``, the ``--admit-peak`` check-and-register entry."""
    status = _status(avail)
    verdict, reserved = host.admit_and_register(
        _ledger(tmp_path, declared_peak_mb),
        COMMAND_KEY,
        _NEWCOMER_PID,
        PEAK_GIB,
        status,
        cpu_budget=64,
        **_seams(rss_mb),
    )
    return verdict, reserved, status


def _need(status: host.MemoryStatus) -> float:
    return host.admit(int(PEAK_GIB * GIB), status).need_avail


def test_live_rss_admits_when_free_covers_the_peak(tmp_path: Path) -> None:
    """800 GiB declared, 160 MB RSS, 11 GiB free: the reservation is the RSS."""
    rss_mb = 160.0
    verdict, reserved, status = _admit(
        tmp_path, declared_peak_mb=800 * 1024, rss_mb=rss_mb, avail=11 * GIB,
    )
    rss_bytes = _rss_bytes(rss_mb)
    assert reserved == rss_bytes
    assert verdict.reserved_bytes == rss_bytes
    assert reserved != _rss_bytes(800 * 1024 - rss_mb)
    assert verdict.need_avail == _need(status)
    assert verdict.avail_ok and verdict.commit_ok and verdict.admit


def test_live_rss_holds_when_free_after_rss_is_below_the_peak(tmp_path: Path) -> None:
    """3 GiB RSS under a peak only 200 MB higher, against 4 GiB free, still holds."""
    rss_mb = 3 * 1024
    declared_peak_mb = rss_mb + 200
    verdict, reserved, status = _admit(
        tmp_path, declared_peak_mb=declared_peak_mb, rss_mb=float(rss_mb), avail=4 * GIB,
    )
    rss_bytes = _rss_bytes(rss_mb)
    assert reserved == rss_bytes
    assert verdict.reserved_bytes == rss_bytes
    assert reserved != _rss_bytes(declared_peak_mb - rss_mb)
    assert verdict.need_avail == _need(status)
    assert verdict.commit_ok
    assert not verdict.avail_ok
    assert not verdict.admit
