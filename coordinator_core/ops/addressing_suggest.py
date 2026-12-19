"""coordinator_core.ops.addressing_suggest -- JSON-RPC "addressing.suggest".

Purpose: for a SendMessage name that matches no live session, return the closest live same-box session names,
ranked. Suggests only: it never sends, never rewrites the address, and returns an empty list when nothing is close.

Registered in `_EAGER_OP_MODULES`, `_registry_map.OP_MODULE_MAP`, `op_scopes.py` (scope "none", the roster is
machine-global) and `authz/classification.py` (COMPUTE_ONLY).

Negative-spec:
    - With `rows` supplied the registry is never read; without, exactly one `build_roster` discovery read.
    - An unreadable or empty census is an error reply, never an empty suggestion list.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.session import peer_roster

_BIN_DIR = Path(__file__).resolve().parents[2] / "coordinator" / "bin"
_ACCEPTED_PARAMS = ("name", "rows", "limit")
_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "rows": {"type": "array", "items": {"type": "object"}},
        "limit": {"type": "integer"},
    },
    "required": ["name"],
    "additionalProperties": False,
}
DEFAULT_LIMIT = 5


def _addressing() -> object:
    """`_unimatrix.addressing`, imported off the vendored bin dir."""
    if "_unimatrix" not in sys.modules and str(_BIN_DIR) not in sys.path:
        sys.path.insert(0, str(_BIN_DIR))
    return importlib.import_module("_unimatrix.addressing")


def _census_rows() -> list:
    """This box's live sessions as suggest rows: each row's plain `name` (never its `address`, which can carry a
    ` [ref]` suffix). Raises when the registry cannot be read or is empty."""
    roster = peer_roster.build_roster(
        discovery=True, roles=False, raise_on_failure=True, raise_on_empty_snapshot=True
    )
    local = peer_roster._local_box()
    return [
        {"name": row.name, "same_box": row.box is None or row.box == local, "live": True, "stale": False}
        for row in roster
        if row.name and row.address is not None
    ]


@register_op("addressing.suggest", params_schema=_SCHEMA)
def _addressing_suggest(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "addressing.suggest" handler.

    Params:
        name (str, required) -- the mistyped SendMessage name.
        rows (list of {name, same_box, live, stale}, optional) -- rank these and read no registry.
        limit (int, optional, default 5) -- at most this many suggestions.

    Returns {"suggestions": [name, ...]}, closest first, ties by name; [] when nothing is close.
    An unknown or wrongly typed param is refused with CallerFacingValidationError; an unreadable census raises.
    """
    if not isinstance(params, dict):
        raise CallerFacingValidationError("addressing.suggest: params must be an object")
    unknown = sorted(set(params) - set(_ACCEPTED_PARAMS))
    if unknown:
        raise CallerFacingValidationError(
            f"addressing.suggest: unsupported param(s) {unknown}; accepted: {list(_ACCEPTED_PARAMS)}."
        )
    name = params.get("name")
    if not isinstance(name, str):
        raise CallerFacingValidationError("addressing.suggest: `name` is required and must be a string")
    rows = params.get("rows")
    if rows is not None and not (isinstance(rows, list) and all(isinstance(r, dict) for r in rows)):
        raise CallerFacingValidationError("addressing.suggest: `rows` must be a list of objects")
    limit = params.get("limit", DEFAULT_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise CallerFacingValidationError("addressing.suggest: `limit` must be an integer")
    if rows is None:
        rows = _census_rows()
    return {"suggestions": _addressing().suggest(name, rows, limit)}
