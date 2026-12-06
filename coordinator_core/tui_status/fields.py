"""Status-line field contract: Unimatrix name resolver and the one line formatter.

An unobserved field prints `unknown`, never 0 and never a full gauge.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Iterable, Mapping

from coordinator_core.agent_pipe.contract import peers_path

UNKNOWN = "unknown"
PARTIAL_MARK = "+ [coverage incomplete]"  # appended to the cost with no separator: "~$1.00+ [coverage incomplete]"


def resolve_name(vendor: str, ids: Iterable[str]) -> str | None:
    """Read the router's published name for an exact session ID, or None without a unique match."""
    wanted = {i for i in ids if isinstance(i, str) and i}
    if not wanted:
        return None
    try:
        with (peers_path().parent / "router" / "footer-routes.json").open("rb") as stream:
            data = stream.read((1 << 20) + 1)
        if len(data) > 1 << 20:
            return None
        value = json.loads(data)
    except (OSError, ValueError, RuntimeError):
        return None
    routes = value.get(vendor) if isinstance(value, dict) else None
    if not isinstance(routes, dict):
        return None
    matches = {name for sid in wanted if isinstance(name := routes.get(sid), str) and name}
    return matches.pop() if len(matches) == 1 else None


def terminal_columns() -> int | None:
    """Read the footer's column budget without starting a process."""
    try:
        columns = int(os.environ.get("COLUMNS", ""))
    except ValueError:
        columns = 0
    if columns > 0:
        return columns
    for fd in (1, 2, 0):
        try:
            columns = os.get_terminal_size(fd).columns
        except OSError:
            continue
        if columns > 0:
            return columns
    if hasattr(os, "ctermid"):
        try:
            with open(os.ctermid(), "rb") as tty:
                return os.get_terminal_size(tty.fileno()).columns or None
        except OSError:
            pass
    return None


def _gauge(pct: float, ascii_context: bool, label: str) -> str:
    filled = max(0, min(5, round(pct / 20)))
    if ascii_context:
        cells = "#" * filled
    else:
        cells = "▰" * filled + "▱" * (5 - filled)
    return f"{cells} {label}" if cells else label


CONTEXT_BASES = {"compaction": "ctx", "window": "win"}


def format_line(name: str | None, context_pct: float | None, usd: float | None,
                partial: bool = False, middle: tuple[str, ...] = (), *,
                ascii_context: bool = False, basis: str = "compaction",
                run: object | None = None, columns: int | None = None, run_slot: bool = False) -> str:
    """Render the visible footer, with the whole name and telemetry ahead of optional fields.

    `context_pct` is the percent used, filling the gauge toward 100. `basis` names what 100 means:
    `compaction` renders `N% ctx` (100 is the compaction threshold) and `window` renders `N% win`
    (100 is the whole context window, for a family with no compaction threshold).

    `run_slot` renders the run as `wf <run_id> <state> -> <tail>`, shedding the tail before the slot.

    Omit the route slot until a name is available. A width budget drops optional fields
    and gauge cells before dropping telemetry.
    """
    identity = (name,) if name else ()
    estimate = UNKNOWN if usd is None else f"~${usd:.2f}"
    partial = usd is not None and partial
    cost = estimate + (PARTIAL_MARK if partial else "")
    if basis not in CONTEXT_BASES:
        raise ValueError(f"basis must be one of {sorted(CONTEXT_BASES)}, not {basis!r}")
    plain_context = UNKNOWN if context_pct is None else f"{context_pct:.0f}% {CONTEXT_BASES[basis]}"
    context = UNKNOWN if context_pct is None else _gauge(context_pct, ascii_context, plain_context)
    workflow = footer(run, compact=not run_slot)
    sep = " · "
    if columns is None:
        return sep.join((*identity, context, cost, *((workflow,) if workflow else ()), *middle))

    line = sep.join((*identity, context, cost))
    if _columns(line) <= columns:
        forms = (workflow, footer(run, compact=not run_slot, tail=False),
                 footer(run, compact=True, label=True)) if workflow and run_slot else (
            (workflow, footer(run, compact=not run_slot, tail=False)) if workflow else ())
        for slot in (forms, *((m,) for m in middle)):
            for extra in dict.fromkeys(slot):
                candidate = line + sep + extra
                if _columns(candidate) <= columns:
                    line = candidate
                    break
        return line
    short_cost = estimate + ("+" if partial else "")
    for tail in ((plain_context, cost), (plain_context, short_cost), (plain_context,), (short_cost,)):
        line = sep.join((*identity, *tail))
        if _columns(line) <= columns:
            return line
    return name or ""


def _columns(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in text if not unicodedata.combining(ch))


_LABEL_FULL_ID = re.compile(r"^(?P<kind>[A-Za-z][A-Za-z0-9]*)-\d{8}T\d{6}-(?P<tail>[0-9a-f]{6})$")
_LABEL_MAX = 16


def run_label(run_id: str) -> str:
    """Short displayed run id that always keeps the id's distinguishing tail.

    `ask-20261203T212859-001d69` shows as `ask-001d69`; any other id over 16 characters keeps its first 8 and
    last 6 around an ellipsis. The label names a run on screen only; every action uses the full `run_id`.
    """
    if match := _LABEL_FULL_ID.match(run_id):
        return f"{match['kind']}-{match['tail']}"
    if len(run_id) <= _LABEL_MAX:
        return run_id
    return f"{run_id[:8]}…{run_id[-6:]}"


def footer(run: object | None, *, idle: bool = False, compact: bool = False, tail: bool = True,
           label: bool = False) -> str | None:
    """Project a run record as `wf <run_id> <state>` plus an optional tail; `compact` drops the run id and the tail.

    `state` is the terminal outcome when there is one, else the stage. The tail is ` -> stale` for a stale run,
    ` -> <next_action>` for a live one, and absent for a terminal run, a run without a next action, or `tail=False`.
    `compact` with `label` keeps the run's `run_label` in place of the whole id.
    """
    if run is None:
        return "wf idle" if idle else None
    get = run.get if isinstance(run, Mapping) else lambda key: getattr(run, key, None)
    run_id = get("run_id")
    if not isinstance(run_id, str) or not run_id:
        return None
    outcome = get("terminal_outcome")
    state = outcome or get("stage") or UNKNOWN
    if compact:
        token = f"wf {run_label(run_id)} {state}" if label else f"wf {state}"
    else:
        token = f"wf {run_id} {state}"
    code = get("exit_code")
    if isinstance(code, int) and not isinstance(code, bool) and code != 0:
        token += f" exit {code}"
    if tail and not compact and not outcome and get("freshness") != "terminal":
        if get("freshness") == "stale":
            token += " -> stale"
        elif isinstance(action := get("next_action"), str) and action:
            token += f" -> {action}"
    return token
