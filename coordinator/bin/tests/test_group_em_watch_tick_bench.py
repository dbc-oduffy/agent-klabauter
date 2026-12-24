"""Smoke test: the tick bench prints its four measured fields on a small fixture roster."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

_BENCH = Path(__file__).resolve().parents[1] / "group-em-watch-tick-bench.py"


def _run(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "OMP_NUM_THREADS": "4"}
    return subprocess.run(
        [sys.executable, str(_BENCH), *args],
        capture_output=True, text=True, timeout=180, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_bench_prints_the_four_fields_for_a_small_roster() -> None:
    proc = _run("--sessions", "5", "--idle-seconds", "1")
    assert proc.returncode == 0, proc.stderr
    line = next(ln for ln in proc.stdout.splitlines() if ln.startswith("tick_cpu_ms="))
    assert re.fullmatch(
        r"tick_cpu_ms=\d+\.\d idle_cpu_pct=\d+\.\d\d spawns=\d+ snapshots=\d+", line
    ), line
    assert int(line.rsplit("snapshots=", 1)[1]) >= 1


def test_bench_profile_lists_tick_once_frame() -> None:
    proc = _run("--sessions", "3", "--idle-seconds", "1", "--profile")
    assert proc.returncode == 0, proc.stderr
    assert "tick_once" in proc.stdout
