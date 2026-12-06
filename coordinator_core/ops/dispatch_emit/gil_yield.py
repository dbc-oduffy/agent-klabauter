"""Bounded-interval GIL yield for CPU-bound Python loops that run inside the warm server.

`maybe_yield()` is called once per iteration of such a loop; it sleeps zero seconds (releasing the GIL to a
waiting thread) at most once per interval on the calling thread, so the per-iteration cost is one monotonic read.
It never touches `sys.setswitchinterval`, which is interpreter-global.
"""

from __future__ import annotations

import threading
import time

DEFAULT_INTERVAL_S = 0.002

_local = threading.local()


def _now() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def maybe_yield(interval_s: float = DEFAULT_INTERVAL_S) -> bool:
    """Release the GIL via `time.sleep(0)` when `interval_s` has passed since this thread's last yield.

    The first call on a thread only stamps the clock. Returns True when it yielded. The stamp is per thread, so
    two threads each yield on their own cadence.
    """
    now = _now()
    last = getattr(_local, "stamp", None)
    if last is None:
        _local.stamp = now
        return False
    if now - last < interval_s:
        return False
    _local.stamp = now
    _sleep(0)
    return True
