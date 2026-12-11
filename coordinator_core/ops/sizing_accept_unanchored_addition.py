"""
coordinator_core.ops.sizing_accept_unanchored_addition -- JSON-RPC "sizing.accept_unanchored_addition".

Purpose: the explicit EM accept for an `intent` clause that sizing-assemble refused as an
unanchored addition (it traces to no PM, relayed or EM row). The op records the clause as a
`requirement_register` row anchored `revision@<UTC> from <session_id>`, the EM-row anchor the
gate already honors, so the clause is anchored by a named row and a named session instead of
passing silently.

Negative-spec: writes only `requirement_register` (one appended row, rollup recomputed). Does
not edit `intent`, never accepts a clause that is not currently flagged on the sizing, never
accepts without `em_rationale` and `session_id`, does not commit.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import yaml

from coordinator_core.frontmatter.schema_validate import (
    format_validation_errors,
    validate_frontmatter,
)
from coordinator_core.ipc import register_op
from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.session import record_homes

_SIZING_SCHEMA_PATH: Path = (
    Path(__file__).parent.parent / "frontmatter" / "schemas" / "sizing-object.schema.json"
)
_PARAMS_HINT = "params: sizing (path under state/sizings/), clause, em_rationale, session_id (all required)"


def _err(msg: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": msg, "message": msg}


def _next_row_id(rows: list[Any]) -> str:
    taken = {str(r.get("id")) for r in rows if isinstance(r, dict)}
    n = 1
    while f"A{n}" in taken:
        n += 1
    return f"A{n}"


@register_op("sizing.accept_unanchored_addition")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Record an EM accept of one flagged intent clause as an anchored register row.

    Params: sizing, clause (the flagged intent clause, verbatim), em_rationale, session_id.
    Returns {exit_code, applied, message|error}. exit_code 1: a missing param, a sizing outside
    state/sizings/ or absent, a clause the gate does not flag, schema failure, lock timeout.
    exit_code 0 applied False: the clause is already anchored (idempotent no-op)."""
    sizing_raw = str(params.get("sizing") or "").strip()
    clause = " ".join(str(params.get("clause") or "").split())
    rationale = " ".join(str(params.get("em_rationale") or "").split())
    session_id = str(params.get("session_id") or "").strip()
    for name, value in (("sizing", sizing_raw), ("clause", clause),
                        ("em_rationale", rationale), ("session_id", session_id)):
        if not value:
            return _err(f"missing required param: {name} -- {_PARAMS_HINT}")
    if repo_root is None:
        return _err("sizing.accept_unanchored_addition: repo_root is required")

    worktree = main_worktree_root(repo_root)
    p = Path(sizing_raw)
    if not p.is_absolute():
        p = worktree / p
    p = contained_path(p, [Path(record_homes.home_dir(str(worktree), "sizings"))])
    if p is None:
        return _err(f"sizing escapes state/sizings/: {sizing_raw!r}")
    if not p.is_file():
        return _err(f"sizing-object not found on disk: {sizing_raw}")

    state = {"applied": False}

    def mutate(old_text: str) -> str:
        from coordinator_core.ops import requirement_register as rr
        from coordinator_core.sizing_assemble import unanchored_intent_clauses

        try:
            doc = yaml.safe_load(old_text) or {}
        except Exception as exc:  # noqa: BLE001
            raise MutateAbort(f"YAML parse error: {exc}") from exc
        if not isinstance(doc, dict):
            raise MutateAbort("sizing-object is not a YAML mapping")
        flagged = unanchored_intent_clauses(doc)
        if clause not in flagged:
            if clause in " ".join(str(doc.get("intent") or "").split()):
                return old_text
            raise MutateAbort(f"clause is not part of the intent on {p}: {clause!r}")
        register = doc.get(rr.REGISTER_KEY)
        block = dict(register) if isinstance(register, dict) else {
            rr.SOURCES_KEY: [{"doc": str(p.relative_to(worktree)).replace("\\", "/"),
                              "ref": "accepted unanchored addition"}],
            rr.ROWS_KEY: [],
        }
        rows = list(block.get(rr.ROWS_KEY) or [])
        now = datetime.now(timezone.utc)
        rows.append({
            "id": _next_row_id(rows),
            "source_text": f"{clause} (EM rationale: {rationale})",
            "anchor": f"revision@{now.strftime('%Y-%m-%dT%H:%M:%SZ')} from {session_id}",
            "surface": "internal",
            "status": "open",
            "claimed_by": [],
        })
        block[rr.ROWS_KEY] = rows
        new_text = rr.write_register_text(old_text, block, now)
        new_doc = yaml.safe_load(new_text) or {}
        errors = validate_frontmatter(new_doc, _SIZING_SCHEMA_PATH)
        if errors:
            raise MutateAbort(f"post-mutation schema validation failed: {format_validation_errors(errors)}")
        state["applied"] = True
        return new_text

    try:
        locked_rmw(p, mutate, repo_root=repo_root)
    except FileNotFoundError:
        return _err(f"sizing-object disappeared before the lock could be acquired: {p}")
    except LockTimeout as exc:
        return _err(f"timed out waiting for file lock on {p}: {exc}")
    except MutateAbort as exc:
        return _err(str(exc.args[0]) if exc.args else "accept_unanchored_addition: mutation aborted")
    except Exception as exc:  # noqa: BLE001
        return _err(f"accept_unanchored_addition: {type(exc).__name__}: {exc}")

    if state["applied"]:
        return {"exit_code": 0, "applied": True,
                "message": f"recorded the accepted unanchored addition on {sizing_raw}"}
    return {"exit_code": 0, "applied": False,
            "message": f"{sizing_raw} already anchors this clause -- idempotent no-op"}
