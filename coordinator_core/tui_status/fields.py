"""Status-line field contract: Unimatrix name resolver and the one line formatter.

An unobserved field prints `unknown`, never 0 and never a full gauge.
"""
from __future__ import annotations

import importlib.util
import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from coordinator_core.agent_pipe.contract import peers_path
from coordinator_core.bin_lib_binding import exec_module_bin_bound

UNKNOWN = "unknown"


def resolve_name(vendor: str, ids: Iterable[str]) -> str | None:
    """Unimatrix name of the single `vendor` peer row whose target is in `ids`; None on zero or several matches.

    A registered session (address_version 1) whose name is among the matches wins.
    """
    wanted = {i for i in ids if isinstance(i, str) and i}
    if not wanted:
        return None
    try:
        value = json.loads(peers_path().read_text(encoding="utf-8"))
        rows = value.get("peers", []) if isinstance(value, dict) else value
        matches = sorted({row["name"] for row in rows if isinstance(row, dict)
                          and row.get("vendor") == vendor and row.get("target") in wanted
                          and isinstance(row.get("name"), str)})
    except (OSError, ValueError, TypeError, KeyError):
        matches = []
    if len(matches) > 1:
        try:
            from coordinator_core.session import external_registry
            for sid in sorted(wanted):
                owned = external_registry.lookup(sid)
                if owned and owned.get("address_version") == 1 and owned.get("name") in matches:
                    return owned["name"]
        except (OSError, ValueError, TypeError, KeyError):
            pass
        return None
    if matches:
        return matches[0]
    return _session_source_name(vendor, wanted)


_BIN_SCRIPTS: dict[str, object | None] = {}


def _bin_script(filename: str, modname: str):
    """Load a `coordinator/bin` script by path, once per process; None when absent or failing to import.

    Cold load measured 25ms (grok) and 4ms (router). A failed import is cached as None.
    """
    if filename in _BIN_SCRIPTS:
        return _BIN_SCRIPTS[filename]
    _BIN_SCRIPTS[filename] = _load_bin_script(filename, modname)
    return _BIN_SCRIPTS[filename]


def _load_bin_script(filename: str, modname: str):
    path = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / filename
    try:
        spec = importlib.util.spec_from_file_location(modname, path)
        module = importlib.util.module_from_spec(spec)
        exec_module_bin_bound(spec.loader, module, str(path.parent))
        return module
    except Exception:
        return None


def _session_source_name(vendor: str, wanted: set[str]) -> str | None:
    """Roster name for a grok or agy session absent from peers.json, derived as the peer router derives it.

    Grok: the `active_sessions.json` row for the session id. Agy: the `agy-legs/<conversation>.json`
    record beside peers.json. Reads only; no liveness probe.
    """
    try:
        if vendor == "grok":
            grok = _bin_script("unimatrix-peer-grok.py", "unimatrix_peer_grok")
            if grok is None:
                return None
            rows = json.loads((grok.grok_home() / "active_sessions.json").read_text(encoding="utf-8"))
            found = sorted({grok.peer_name(r["session_id"], r["cwd"]) for r in rows if isinstance(r, dict)
                            and r.get("session_id") in wanted and isinstance(r.get("cwd"), str) and r["cwd"]})
        elif vendor == "agy":
            router = _bin_script("unimatrix-peer-router.py", "unimatrix_peer_router")
            if router is None:
                return None
            found = []
            for conv in sorted(wanted):
                if not re.fullmatch(r"[A-Za-z0-9_-]+", conv):
                    continue
                try:
                    rec = json.loads((peers_path().parent / "agy-legs" / f"{conv}.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if isinstance(rec, dict) and rec.get("conversation") == conv:
                    found.append(router.readable_peer_name("agy", conv, rec.get("cwd")))
            found = sorted(set(found))
        else:
            return None
        return found[0] if len(found) == 1 else None
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _statusline() -> Any:
    """`coordinator/bin/statusline.py`, the one status-line formatter; raises ImportError when it cannot load."""
    module = _bin_script("statusline.py", "coordinator_statusline")
    if module is None:
        raise ImportError("coordinator/bin/statusline.py did not load")
    return module


def payload_model(payload: dict) -> str | None:
    """The model a host's status payload names: `model.display_name`, `model.id`, or a bare `model` string."""
    model = payload.get("model")
    if isinstance(model, dict):
        model = model.get("display_name") or model.get("id")
    return model if isinstance(model, str) and model else None


def payload_effort(payload: dict) -> str | None:
    """The reasoning effort a host's status payload names, under any of the keys hosts use; None when absent."""
    model = payload.get("model")
    for source in (payload, model if isinstance(model, dict) else {}):
        for key in ("effort", "reasoning_effort", "effort_level"):
            value = source.get(key)
            if isinstance(value, dict):
                value = value.get("level")
            if isinstance(value, str) and value:
                return value
    return None


def spend_text(usd: object, partial: bool = False) -> str | None:
    """`~$N.NN[+]`, or None when unobserved; see `statusline.spend_text`."""
    return _statusline().spend_text(usd, partial)


def canonical_line(name: str | None = None, model: str | None = None, effort: str | None = None,
                   context_pct: float | None = None, spend: str | None = None, workflow: str | None = None) -> str:
    """The one status line: `name · model · effort · gauge · spend[ · workflow]`; see `statusline.canonical_line`."""
    return _statusline().canonical_line(name, model, effort, context_pct, spend, workflow)


def footer(run: object | None, *, idle: bool = False) -> str | None:
    """The one workflow footer token: `wf <run-id> <outcome or stage>[ exit N]`, `wf idle`, or None.

    `run` is a session-status run record (run_id, terminal_outcome, stage, exit_code). None yields `wf idle`
    when `idle` is set, else None. The run id is whole so it stays selectable and copyable.
    """
    if run is None:
        return "wf idle" if idle else None
    field = run.get if isinstance(run, dict) else lambda key: getattr(run, key, None)
    run_id = field("run_id")
    if not isinstance(run_id, str) or not run_id:
        return None
    token = f"wf {run_id} {field('terminal_outcome') or field('stage') or UNKNOWN}"
    code = field("exit_code")
    if isinstance(code, int) and not isinstance(code, bool) and code != 0:
        token += f" exit {code}"
    return token
