"""Per (run, caller session) memory of `resume-foreign-driver` refusals, so a retrying session is stopped after a cap.

The ledger is `.coordinator-local/resume-refusals.json`, keyed `<run_id>|<caller_session>` to `{count, first_at, last_at}`.
It never pre-empts the resume gate: the caller runs the gate first and consults the ledger only on a refusal.
Any read or write failure answers not-capped and writes one line to stderr (a guard that cannot run allows)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Optional

REFUSAL_REPEAT_CAP = 3
WINDOW_S = 3600
LEDGER_REL = ".coordinator-local/resume-refusals.json"
#: Text every capped refusal carries; the submit hook skips its refusal-log append for a deny holding it.
CAPPED_MARK = "stop resubmitting"


def _key(run_id: str, sid: str) -> str:
    return f"{run_id}|{sid}"


def _say(what: str, exc: BaseException) -> None:
    sys.stderr.write(f"resume-refusal-backoff: {what} failed ({exc.__class__.__name__}: {exc}); not capping\n")


def _load(text: str) -> dict:
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _live(entry: object, now: float) -> bool:
    return isinstance(entry, dict) and isinstance(entry.get("first_at"), (int, float)) and now - entry["first_at"] <= WINDOW_S


def note_refusal(root: Path, run_id: str, sid: str, now: Optional[float] = None) -> int:
    """Count one refusal of `sid` for `run_id`; returns the count inside the window (0 when the ledger cannot be written).

    A count whose first refusal is older than `WINDOW_S` restarts at 1; entries past the window are dropped."""
    from coordinator_core.locked_write import locked_rmw

    moment = time.time() if now is None else now
    out = [0]

    def mutate(text: str) -> str:
        data = {k: v for k, v in _load(text).items() if _live(v, moment)}
        entry = data.get(_key(run_id, sid))
        count = int(entry["count"]) + 1 if isinstance(entry, dict) and isinstance(entry.get("count"), int) else 1
        first = entry["first_at"] if isinstance(entry, dict) else moment
        data[_key(run_id, sid)] = {"count": count, "first_at": first, "last_at": moment}
        out[0] = count
        return json.dumps(data, sort_keys=True)

    try:
        path = Path(root) / LEDGER_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        locked_rmw(path, mutate, repo_root=Path(root), missing_ok=True)
    except Exception as exc:  # noqa: BLE001 - a ledger that cannot be written never blocks the gate
        _say("note_refusal", exc)
        return 0
    return out[0]


def capped(root: Path, run_id: str, sid: str, now: Optional[float] = None) -> bool:
    """True when `sid` was refused for `run_id` `REFUSAL_REPEAT_CAP` times inside `WINDOW_S`; False on any read error."""
    moment = time.time() if now is None else now
    try:
        path = Path(root) / LEDGER_REL
        entry = _load(path.read_text(encoding="utf-8") if path.is_file() else "").get(_key(run_id, sid))
        return _live(entry, moment) and isinstance(entry.get("count"), int) and entry["count"] >= REFUSAL_REPEAT_CAP
    except Exception as exc:  # noqa: BLE001
        _say("capped", exc)
        return False


def clear(root: Path, run_id: str, sid: str) -> None:
    """Forget `sid`'s refusals for `run_id`; a failure is reported on stderr and otherwise ignored."""
    from coordinator_core.locked_write import locked_rmw

    path = Path(root) / LEDGER_REL
    try:
        if not path.is_file() or _key(run_id, sid) not in path.read_text(encoding="utf-8"):
            return
        locked_rmw(
            path, lambda text: json.dumps({k: v for k, v in _load(text).items() if k != _key(run_id, sid)}, sort_keys=True),
            repo_root=Path(root), missing_ok=True,
        )
    except Exception as exc:  # noqa: BLE001
        _say("clear", exc)
