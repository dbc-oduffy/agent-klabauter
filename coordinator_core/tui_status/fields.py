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
SEPARATOR = " · "
PARTIAL_MARK = ""  # empty: the leading `~` already marks every cost as an estimate, unfinished counts included


def _registered_alias(vendor: str, wanted: set[str]) -> str | None:
    """The alias a live `address_version == 1` registry row gives `wanted`; None unless exactly one name resolves."""
    from coordinator_core.session import host_session_registry
    from coordinator_core.tui_status.session_status import registered_session_owner

    provider = "mistral" if vendor in ("mistral", "vibe") else vendor
    names: set[str] = set()
    for sid in wanted:
        try:
            row = host_session_registry.lookup(sid)
            if row is None or row.get("provider") != provider or row.get("address_version") != 1:
                continue
            owner = registered_session_owner(sid)
        except (KeyError, ValueError):
            continue
        if owner is not None and owner.alias:
            names.add(owner.alias)
    return names.pop() if len(names) == 1 else None


def resolve_name(vendor: str, ids: Iterable[str]) -> str | None:
    """The router's published name for an exact session ID, else a live registry alias; None without a unique match.

    A published route is final, including an ambiguous one. Without one (no snapshot, or no entry for any
    ID) the registry is read in-process, so a session not yet promoted by the router keeps its alias.
    """
    wanted = {i for i in ids if isinstance(i, str) and i}
    if not wanted:
        return None
    routes = None
    try:
        with (peers_path().parent / "router" / "footer-routes.json").open("rb") as stream:
            data = stream.read((1 << 20) + 1)
        if len(data) <= 1 << 20:
            value = json.loads(data)
            routes = value.get(vendor) if isinstance(value, dict) else None
    except (OSError, ValueError, RuntimeError):
        routes = None
    if isinstance(routes, dict):
        matches = {name for sid in wanted if isinstance(name := routes.get(sid), str) and name}
        if matches:
            return matches.pop() if len(matches) == 1 else None
    return _registered_alias(vendor, wanted)


_EFFORT_SUFFIX = re.compile(r"\s*\((minimal|low|medium|high|xhigh|max)\)\s*$", re.IGNORECASE)


def clean_model_effort(model: object, effort: object) -> tuple[str | None, str | None]:
    """`(model, effort)` with one effort slot: a trailing `(Medium)` is stripped from `model` and fills a missing `effort`.

    `effort` is a non-empty string or a mapping carrying `level` / `effort`; anything else is None.
    """
    if isinstance(effort, Mapping):
        effort = next((v for k in ("level", "effort") if isinstance(v := effort.get(k), str) and v.strip()), None)
    level = effort.strip() if isinstance(effort, str) and effort.strip() else None
    name = model.strip() if isinstance(model, str) and model.strip() else None
    if name is not None and (match := _EFFORT_SUFFIX.search(name)) and match.start() > 0:
        if level is None:
            level = match.group(1).lower()
        name = name[:match.start()]
    if name is not None and level is not None:
        name = re.sub(rf"\s*\(\s*{re.escape(level)}\s*\)\s*$", "", name, flags=re.IGNORECASE) or name
    return name, level


def terminal_columns() -> int | None:
    """Read the footer's column budget without starting a process.

    Served by the warm engine only `COLUMNS` counts: the descriptors belong to the engine.
    """
    try:
        columns = int(os.environ.get("COLUMNS", ""))
    except ValueError:
        columns = 0
    if columns > 0:
        return columns
    if os.environ.get("COORDINATOR_SERVED_ENTRYPOINT"):
        return None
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


def format_parts(name: str | None, context_pct: float | None, usd: float | None,
                 partial: bool = False, middle: tuple[str, ...] = (), *,
                 ascii_context: bool = False, basis: str = "compaction",
                 run: object | None = None, columns: int | None = None, run_slot: bool = False,
                 lead_optional: tuple[str, ...] = (), idle: str | None = None,
                 cost_note: str | None = None,
                 ) -> tuple[tuple[str, ...], int | None]:
    """The footer's parts and the index of the context part (None when shed).

    Wide order is `name · *lead_optional · context · cost · workflow · *middle`; `idle` fills the workflow
    slot when `run` is None. Under a width budget the parts shed lowest first: `middle`, the workflow's tail
    and long id, `lead_optional` last-first, the workflow, the gauge cells, the cost note, telemetry.
    `cost_note` follows an observed cost after a space and is ignored when `usd` is None.
    """
    identity = (name,) if name else ()
    estimate = UNKNOWN if usd is None else f"~${usd:.2f}"
    partial = usd is not None and partial
    short_cost = estimate + (PARTIAL_MARK if partial else "")
    cost = f"{short_cost} {cost_note}" if cost_note and usd is not None else short_cost
    if basis not in CONTEXT_BASES:
        raise ValueError(f"basis must be one of {sorted(CONTEXT_BASES)}, not {basis!r}")
    plain_context = UNKNOWN if context_pct is None else f"{context_pct:.0f}% {CONTEXT_BASES[basis]}"
    context = UNKNOWN if context_pct is None else _gauge(context_pct, ascii_context, plain_context)
    workflow = footer(run, compact=not run_slot) or (idle if run is None else None)
    lead = tuple(part for part in lead_optional if part)

    def assemble(leads: tuple[str, ...], flow: str | None, tail: tuple[str, ...]) -> tuple[tuple[str, ...], int]:
        parts = (*identity, *leads, context, cost, *((flow,) if flow else ()), *tail)
        return parts, len(identity) + len(leads)

    if columns is None:
        return assemble(lead, workflow, middle)

    parts, at = assemble((), None, ())
    if _columns(SEPARATOR.join(parts)) <= columns:
        forms: tuple[str, ...] = ()
        if workflow and run is None:
            forms = (workflow,)
        elif workflow:
            candidates = (workflow, footer(run, compact=not run_slot, tail=False))
            if run_slot:
                candidates = (*candidates, footer(run, compact=True, label=True))
            forms = tuple(dict.fromkeys(form for form in candidates if form))
        leads: list[str] = []
        flow = forms[-1] if forms and _columns(SEPARATOR.join(assemble((), forms[-1], ())[0])) <= columns else None
        for part in lead:
            if _columns(SEPARATOR.join(assemble((*leads, part), flow, ())[0])) <= columns:
                leads.append(part)
        for form in forms:
            if _columns(SEPARATOR.join(assemble(tuple(leads), form, ())[0])) <= columns:
                flow = form
                break
        tail: list[str] = []
        for part in middle:
            if _columns(SEPARATOR.join(assemble(tuple(leads), flow, (*tail, part))[0])) <= columns:
                tail.append(part)
        return assemble(tuple(leads), flow, tuple(tail))
    for shrunk in ((plain_context, cost), (plain_context, short_cost), (plain_context,), (short_cost,)):
        if _columns(SEPARATOR.join((*identity, *shrunk))) <= columns:
            return (*identity, *shrunk), (len(identity) if shrunk[0] == plain_context else None)
    return ((name,) if name else ()), None


def format_line(name: str | None, context_pct: float | None, usd: float | None,
                partial: bool = False, middle: tuple[str, ...] = (), *,
                ascii_context: bool = False, basis: str = "compaction",
                run: object | None = None, columns: int | None = None, run_slot: bool = False,
                lead_optional: tuple[str, ...] = (), idle: str | None = None,
                cost_note: str | None = None) -> str:
    """Render the visible footer, with the whole name and telemetry ahead of optional fields.

    `context_pct` is the percent used, filling the gauge toward 100. `basis` names what 100 means:
    `compaction` renders `N% ctx` (100 is the compaction threshold) and `window` renders `N% win`
    (100 is the whole context window, for a family with no compaction threshold).

    `run_slot` renders the run as `wf <run_id> <state> -> <tail>`, shedding the tail before the slot.
    `lead_optional` (model, effort) sits between the name and the gauge; `middle` follows the workflow.

    Omit the route slot until a name is available. A width budget drops optional fields
    and gauge cells before dropping telemetry (see `format_parts`).
    """
    parts, _ = format_parts(name, context_pct, usd, partial, middle, ascii_context=ascii_context, basis=basis,
                            run=run, columns=columns, run_slot=run_slot, lead_optional=lead_optional, idle=idle,
                            cost_note=cost_note)
    return SEPARATOR.join(parts)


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
