"""coordinator_core.ops.dispatch_emit.preexisting_blocker — is an outside-footprint gate-blocker red at HEAD.

Purpose: `red_at_head` answers whether every test node id a row's `gate-blocker: outside-footprint:`
line names is already red at HEAD, from recorded evidence only (no spawn, no git): the run's
clean-overlay verdict when it is `pre_existing`, the EM's pre_existing rulings, and the sandbox
`.baseline-reds.json`. Every unreadable source contributes nothing, so the answer fails closed.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit import baseline_reds, clean_overlay_verify

PREFIX = "pre-existing red: "

_TOKEN_SPLIT = re.compile(r"[\s,;()\[\]<>\"'`]+")


def _norm(node_id: str) -> str:
    """Posix-normalised node id, matching baseline_reds' `_baselineNorm`."""
    return node_id.replace("\\", "/")


def blocker_ids(blocker_rest: str) -> list:
    """Node-id shaped tokens (`path/test_x.py::name`) of a blocker line's rest, posix-normalised, in order, deduplicated.
    A token with no `::` part is a bare file or prose and is not a node id."""
    found = []
    for token in _TOKEN_SPLIT.split(blocker_rest or ""):
        token = token.rstrip(".:")
        if "::" in token and clean_overlay_verify._node_id_shaped(token):
            found.append(_norm(token))
    return list(dict.fromkeys(found))


def _verdict_failing(root: Path, run_id: Optional[str]) -> set:
    """Failing node ids of the run's overlay verdict when its verdict is `pre_existing`, else empty."""
    if not isinstance(run_id, str) or not run_id:
        return set()
    try:
        data = json.loads(clean_overlay_verify.verdict_path(Path(root), run_id).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- an unreadable verdict records nothing
        return set()
    if not isinstance(data, dict) or data.get("verdict") != "pre_existing":
        return set()
    failing = data.get("failing_ids")
    if not isinstance(failing, list):
        return set()
    return {_norm(i) for i in failing if isinstance(i, str)}


def red_at_head(root: Path, run_id: Optional[str], blocker_rest: str) -> Optional[str]:
    """`"pre-existing red: <ids>"` when the blocker names at least one node id and every one is red at HEAD by a
    recorded source (a `pre_existing` overlay verdict's failing ids, an EM pre_existing ruling for `run_id`, or
    `.baseline-reds.json` test_ids); else None."""
    ids = blocker_ids(blocker_rest)
    if not ids:
        return None
    root = Path(root)
    red = _verdict_failing(root, run_id)
    # trap: reverify_delivery imports execute_review, which imports land_run; a module-level import closes that cycle.
    from coordinator_core.ops.dispatch_emit import reverify_delivery

    red |= {_norm(i) for i in reverify_delivery.ruled_pre_existing_ids(root, run_id, ids)}
    red |= {_norm(i) for i in baseline_reds.load_manifest(root)["test_ids"]}
    if not all(i in red for i in ids):
        return None
    return PREFIX + ", ".join(ids)
