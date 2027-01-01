"""Per-arm CPU of the warm server's idle tick, written as one telemetry row per window.

`lap(name)` books the watchdog thread's CPU since the previous lap to `name`; `end_tick()` closes the
tick and, once `WINDOW_SECS` have passed, appends one `idle-tick-cpu.jsonl` row and starts a new
window. Thread CPU only: a child process an arm spawns is not counted here.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Callable, Optional

FILENAME = "idle-tick-cpu.jsonl"
WINDOW_SECS = 300.0


class TickCpu:
    def __init__(
        self,
        *,
        window_secs: float = WINDOW_SECS,
        clock: Callable[[], float] = time.monotonic,
        cpu: Callable[[], float] = time.thread_time,
    ) -> None:
        self._window = window_secs
        self._clock = clock
        self._cpu = cpu
        self._since = clock()
        self._mark = cpu()
        self._ticks = 0
        self._tick_ms: list = []
        self._tick_start = self._mark
        self._arms: dict = {}

    def start_tick(self) -> None:
        self._mark = self._tick_start = self._cpu()

    def lap(self, name: str) -> None:
        now = self._cpu()
        ms = (now - self._mark) * 1000.0
        self._mark = now
        calls, total, peak = self._arms.get(name, (0, 0.0, 0.0))
        self._arms[name] = (calls + 1, total + ms, max(peak, ms))

    def end_tick(self, path: Optional[Path]) -> Optional[dict]:
        """Close the tick; return (and append to `path`) the window's row once it is due, else None."""
        self._ticks += 1
        self._tick_ms.append((self._cpu() - self._tick_start) * 1000.0)
        elapsed = self._clock() - self._since
        if elapsed < self._window:
            return None
        row = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "pid": os.getpid(),
            "window_secs": round(elapsed, 1),
            "ticks": self._ticks,
            "tick_cpu_ms": round(sum(self._tick_ms), 1),
            "tick_max_ms": round(max(self._tick_ms), 1),
            "arms": {
                name: {"calls": c, "cpu_ms": round(t, 1), "max_ms": round(p, 1)}
                for name, (c, t, p) in sorted(self._arms.items(), key=lambda kv: -kv[1][1])
            },
        }
        self._since = self._clock()
        self._ticks = 0
        self._tick_ms = []
        self._arms = {}
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row) + "\n")
            except OSError:
                pass
        return row
