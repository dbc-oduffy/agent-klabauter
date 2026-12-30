"""A run held on purpose by the PM: `held.json` beside `halted.json` in the run record dir.

A sibling file, never a field of `halted.json`, so no halt rewrite drops it. Reads cost one open.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git import call_io_scope

HELD_FILE = "held.json"
#: The `args` key a non-holder sends to proceed against a held run, valued with the run id.
CONTINUE_KEY = "continue_held"

_FIELDS = ("holder_session", "pm_turn_ref", "release_condition", "held_at")


@dataclass(frozen=True)
class HeldRun:
    holder_session: str
    pm_turn_ref: str
    release_condition: str
    held_at: str = ""


#: `HoldState.kind` values: no hold file, a valid hold, a hold file that cannot be read as a hold.
ABSENT = "absent"
ACTIVE = "held"
UNREADABLE = "unreadable"


@dataclass(frozen=True)
class HoldState:
    """`kind` is ABSENT, ACTIVE (`hold` set) or UNREADABLE (`detail` names why)."""

    kind: str
    hold: Optional[HeldRun] = None
    detail: str = ""


def read_hold_state(record_dir: Path) -> HoldState:
    """Tri-state read for any path that launches or closes on the answer.

    ABSENT only when `held.json` does not exist. A directory, an unreadable file, invalid UTF-8, malformed
    JSON, a wrong shape or a missing holder is UNREADABLE: the caller keeps eligibility and launches nothing.
    """
    path = Path(record_dir) / HELD_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return HoldState(ABSENT)
    except (OSError, ValueError) as exc:
        return HoldState(UNREADABLE, detail=f"unreadable: {exc}")
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not an object")
        if not all(isinstance(data.get(k, ""), str) for k in _FIELDS):
            raise ValueError("non-string field")
        hold = HeldRun(*(data.get(k, "") for k in _FIELDS))
        if not hold.holder_session:
            raise ValueError("no holder_session")
    except ValueError as exc:
        return HoldState(UNREADABLE, detail=f"malformed: {exc}")
    return HoldState(ACTIVE, hold)


def read_hold(record_dir: Path) -> Optional[HeldRun]:
    """The run's hold for display readers: None when absent, unreadable or malformed (a logged advisory).

    A path that launches or closes reads `read_hold_state`, where unreadable is not absent."""
    state = read_hold_state(record_dir)
    if state.kind == UNREADABLE:
        logging.getLogger(__name__).warning("held record %s %s", Path(record_dir) / HELD_FILE, state.detail)
    return state.hold


def blocks_launch(root: Path, run_id: str) -> bool:
    """True when `run_id` has an active hold or an unreadable `held.json`: nothing launches, wakes or closes it.

    Only an absent file (or an unsafe run id) reads False."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        return read_hold_state(record_dir(Path(root), run_id)).kind != ABSENT
    except ValueError:
        return False


def release_hint(run_id: str) -> str:
    """Only an explicit, authorized clear may release a held start."""
    return (
        f"{run_id} is blocked by held.json. When authorized to release it, use run.hold "
        f'with your session_id, run_id="{run_id}", clear=true and continue_held="{run_id}".'
    )


def write_hold(record_dir: Path, hold: HeldRun) -> Path:
    """Write `hold` atomically to `<record_dir>/held.json` and return the path."""
    target = Path(record_dir) / HELD_FILE
    payload = {k: getattr(hold, k) for k in _FIELDS}
    atomic_write_bytes(target, (json.dumps(payload, indent=2) + "\n").encode("utf-8"))
    call_io_scope.invalidate(path=target)
    return target


def clear_hold(record_dir: Path) -> bool:
    """Remove the hold; True when a file was removed."""
    target = Path(record_dir) / HELD_FILE
    try:
        target.unlink()
    except FileNotFoundError:
        return False
    call_io_scope.invalidate(path=target)
    return True


def held_reply(run_id: str, hold: HeldRun) -> str:
    """The typed held reply: the one fact, then the one-line continue."""
    return (
        f"Run {run_id} is held by session {hold.holder_session} ({hold.pm_turn_ref}); "
        f"releases when: {hold.release_condition}. "
        f'To proceed, pass args.{CONTINUE_KEY}: "{run_id}".'
    )
