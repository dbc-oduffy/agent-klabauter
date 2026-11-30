"""coordinator_core.warm.boot_death -- the warm-server boot-death record and respawn backoff.

A detached warm-server child that exits before serving appends one row to
`<svc dir>/server-boot-death.jsonl`; a child that reaches election appends a streak-clearing
`served` row. The client names both paths to the child through `BOOT_DEATH_PATH_ENV` /
`BOOT_STDERR_PATH_ENV`, so the record never depends on engine-root resolution.

Pure stdlib, one small file read, no spawn, no git.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional

BOOT_DEATH_FILENAME = "server-boot-death.jsonl"
BOOT_STDERR_FILENAME = "server-boot-stderr.log"
BOOT_DEATH_PATH_ENV = "COORDINATOR_WARM_BOOT_DEATH_PATH"
BOOT_STDERR_PATH_ENV = "COORDINATOR_WARM_BOOT_STDERR_PATH"

MAX_ROWS = 20
RESPAWN_BACKOFF_BASE_SECS = 5.0
RESPAWN_BACKOFF_CAP_SECS = 60.0

_KIND_DEATH = "death"
_KIND_SERVED = "served"


def boot_death_path(svc: Path) -> Path:
    """The record file under the runtime dir `svc`."""
    return Path(svc) / BOOT_DEATH_FILENAME


def boot_stderr_path(svc: Path) -> Path:
    """The capture file for a child's stderr under the runtime dir `svc`."""
    return Path(svc) / BOOT_STDERR_FILENAME


def _read_rows(path: Path) -> list:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    rows = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("kind") in (_KIND_DEATH, _KIND_SERVED):
            rows.append(row)
    return rows


def _append(path: Path, row: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)
    rows = _read_rows(path)
    if len(rows) > MAX_ROWS:
        from coordinator_core.atomic_replace import atomic_write_bytes  # trap: its tempfile import is ~3ms on the client boot path

        atomic_write_bytes(
            path,
            "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows[-MAX_ROWS:]).encode("utf-8"),
        )


def record_boot_death(
    path: Path,
    *,
    stage: str,
    reason: str,
    exit_code: Optional[int],
    pid: Optional[int],
) -> bool:
    """Append one death row; keep the last `MAX_ROWS`. Never raises; False when nothing was written."""
    try:
        _append(
            path,
            {
                "kind": _KIND_DEATH,
                "ts": time.time(),
                "stage": stage,
                "reason": reason,
                "exit_code": exit_code,
                "pid": pid,
            },
        )
        return True
    except Exception:  # noqa: BLE001 -- the record is a hint; a failed write must not mask the death
        return False


def record_served(path: Path) -> bool:
    """Append a row that ends the death streak. Never raises."""
    try:
        _append(path, {"kind": _KIND_SERVED, "ts": time.time(), "pid": os.getpid()})
        return True
    except Exception:  # noqa: BLE001
        return False


def latest(path: Path) -> Optional[dict]:
    """The newest death row when no served row follows it, else None."""
    rows = _read_rows(path)
    if rows and rows[-1]["kind"] == _KIND_DEATH:
        return rows[-1]
    return None


def _streak(rows: list) -> int:
    n = 0
    for row in reversed(rows):
        if row["kind"] != _KIND_DEATH:
            break
        n += 1
    return n


def consecutive_deaths(path: Path) -> int:
    """Death rows since the last served row."""
    return _streak(_read_rows(path))


def respawn_wait_secs(path: Path, now: float) -> float:
    """Seconds until a spawn is allowed again: `base * 2**(n-1)` (capped) after the last death, 0.0 when due."""
    rows = _read_rows(path)
    n = _streak(rows)
    if n == 0:
        return 0.0
    ts = rows[-1].get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return 0.0
    wait = min(
        RESPAWN_BACKOFF_BASE_SECS * 2 ** min(n - 1, 30),
        max(RESPAWN_BACKOFF_CAP_SECS, RESPAWN_BACKOFF_BASE_SECS),
    )
    return max(0.0, min(float(ts) + wait - now, wait))
