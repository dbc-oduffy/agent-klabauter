"""Per-call record of the hook step running now and what each finished step took. Stdlib only.

Step and guard names only; never payload text.
"""
from __future__ import annotations

import contextlib
import threading
import time
from typing import Any, Dict, Iterator, Optional

MAX_STEPS = 16
MAX_NAME = 64

# Trap: per thread, never a module global: a timed-out worker keeps running into the next call.
_local = threading.local()


def bind(record: Dict[str, Any]) -> None:
    """Attach `record`, this call's own dict, to the current thread."""
    _local.record = record


@contextlib.contextmanager
def step(name: str) -> Iterator[None]:
    """Open the step `name` on this thread's record and close it with its ms; a no-op with no record bound."""
    record: Optional[Dict[str, Any]] = getattr(_local, "record", None)
    if record is None:
        yield
        return
    entry = (str(name)[:MAX_NAME], time.perf_counter())
    opened = record.setdefault("open", [])
    opened.append(entry)
    try:
        yield
    finally:
        ms = (time.perf_counter() - entry[1]) * 1000
        done = record.setdefault("done", [])
        if len(done) < MAX_STEPS:
            done.append((entry[0], ms))
        else:
            record["other"] = record.get("other", 0.0) + ms
        opened.pop()


def snapshot(record: Dict[str, Any], now: float) -> Dict[str, Any]:
    """{"running": innermost open step or None, "running_ms": float, "steps": [[name, ms], ...]} at `now`
    (`time.perf_counter`). Safe to call from another thread. Past `MAX_STEPS` the rest sum into "other"."""
    opened = list(record.get("open") or ())
    steps = [[name, round(ms, 1)] for name, ms in list(record.get("done") or ())]
    if "other" in record:
        steps.append(["other", round(record["other"], 1)])
    running, since = opened[-1] if opened else (None, now)
    return {"running": running, "running_ms": round((now - since) * 1000, 1), "steps": steps}
