"""Drain new door fail-open log lines into engine-friction telemetry, once each.

`drain` reads `<settings home>/state/door-fail-open.log` from a byte cursor kept beside it
(`door-fail-open.cursor`), and for each new line records one `warm.telemetry.record_degrade` row
(the DR-402 seam, `warm/degrade.jsonl`) and one `kind=engine-friction` row in
`<repo root>/.coordinator-local/engine-friction.jsonl`. A recoverable line and an
irreversible-class line are both recorded; the row carries the class. Nothing here refuses,
denies or raises.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.warm import swap_window_report as swr

CURSOR_NAME = "door-fail-open.cursor"
#: The mirror log, relative to the repo root (same file `submit_engine_ask.FRICTION_LOG_REL` names).
FRICTION_LOG_REL = ".coordinator-local/engine-friction.jsonl"
#: Cause prefix owning this plane's `cold_failed` rows in the shared degrade sink.
DEGRADE_CAUSE_PREFIX = "door-fail-open:"
SOURCE = "warm.fail_open_friction"
#: With no cursor yet, only lines younger than this are recorded (no flood from an old log).
FIRST_DRAIN_MAX_AGE_SECS = 3600


@dataclass(frozen=True)
class DrainResult:
    """`recorded`: new lines recorded this call; `irreversible`: how many of them were
    irreversible-class. `status` is "drained", "no_log", "no_settings_home" or "error"."""

    status: str
    recorded: int = 0
    irreversible: int = 0
    detail: str = ""


def _cursor_path(settings_home: Path) -> Path:
    return swr.log_path(settings_home).with_name(CURSOR_NAME)


def _read_cursor(path: Path) -> Optional[int]:
    try:
        value = int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return value if value >= 0 else None


def _write_cursor(path: Path, value: int) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(str(value), encoding="ascii")
    os.replace(tmp, path)


def find_repo_root(start: Path) -> Optional[Path]:
    """The nearest ancestor of `start` holding a `.git` entry, or None."""
    try:
        for candidate in (start, *start.parents):
            if (candidate / ".git").exists():
                return candidate
    except OSError:
        return None
    return None


def _event_text(line: swr.FailOpenLine) -> str:
    where = f" op={line.op}" if line.op else ""
    who = f" session={line.session}" if line.session else ""
    return f"door guard fail-open class={line.fail_class}{where}{who}: {line.cause}"


def _record_degrade(line: swr.FailOpenLine, engine_root: Optional[Path]) -> None:
    from coordinator_core.warm.telemetry import KIND_COLD_FAILED, record_degrade

    record_degrade(
        kind=KIND_COLD_FAILED,
        cause=f"{DEGRADE_CAUSE_PREFIX} class={line.fail_class} {line.cause}"[:400],
        engine_root=engine_root,
        session_id=line.session,
        op=line.op,
    )


def _mirror_friction(line: swr.FailOpenLine, repo_root: Path) -> None:
    log = repo_root / FRICTION_LOG_REL
    log.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "kind": "engine-friction",
        "source": SOURCE,
        "class": line.fail_class,
        "event": _event_text(line),
    }
    if line.session:
        row["session_id"] = line.session
    if line.op:
        row["op"] = line.op
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def drain(
    settings_home: Optional[Path],
    repo_root: Optional[Path],
    *,
    engine_root: Optional[Path] = None,
    now: Optional[float] = None,
) -> DrainResult:
    """Record each door fail-open line not yet seen, once. Never raises.

    The cursor advances past a line only after both sinks were attempted for it, and a failing
    sink never blocks the other. `repo_root` None, or equal to `engine_root` (a publish clone),
    skips the `.coordinator-local` mirror."""
    try:
        if settings_home is None:
            return DrainResult("no_settings_home")
        home = Path(settings_home)
        log = swr.log_path(home)
        if not log.is_file():
            return DrainResult("no_log")
        cursor_file = _cursor_path(home)
        cursor = _read_cursor(cursor_file)
        lines, new_cursor = swr.read_new_lines(log, cursor if cursor is not None else 0)
        floor = None
        if cursor is None:
            floor = int(now if now is not None else time.time()) - FIRST_DRAIN_MAX_AGE_SECS
        mirror = repo_root is not None and (engine_root is None or Path(repo_root) != Path(engine_root))
        recorded = irreversible = 0
        for line in lines:
            if floor is not None and (line.epoch is None or line.epoch < floor):
                continue
            try:
                _record_degrade(line, engine_root)
            except Exception:  # noqa: BLE001 -- one sink failing never blocks the other
                pass
            if mirror:
                try:
                    _mirror_friction(line, Path(repo_root))
                except Exception:  # noqa: BLE001
                    pass
            recorded += 1
            if line.fail_class == swr.CLASS_IRREVERSIBLE:
                irreversible += 1
        _write_cursor(cursor_file, new_cursor)
        return DrainResult("drained", recorded, irreversible)
    except Exception as exc:  # noqa: BLE001 -- a drain never fails the handover
        return DrainResult("error", detail=repr(exc))
