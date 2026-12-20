"""A headless fire of a plan-only script owns a live run record for as long as the fire runs.

`dispatch.emit` mints a run token only for an ask; a plan emission carries none, so a fire of it left
the checkpoint resolver no live run to find. `bind` mints that record at the fire door and `release`
drops it when the fire's record reads exited. The fire record's own `run_id` stays unset.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Optional

_SUFFIX = ".workflow.mjs"
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_STEM = 150


def _receipt(script: Path) -> Optional[dict]:
    try:
        data = json.loads(script.with_name(script.name + ".emitted.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _plan_only(receipt: Optional[dict]) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_MANIFEST_MARKER

    if receipt is None or not isinstance(receipt.get("plan_relpath"), str) or not receipt["plan_relpath"]:
        return False
    markers = receipt.get("landing_markers")
    return not any(isinstance(m, str) and m.startswith(ASK_MANIFEST_MARKER) for m in (markers or ()))


def _run_id(rel: str) -> str:
    """`<script name less .workflow.mjs>-<8 hex of sha256(rel)>`, safe for `run_token._RUN_ID_RE`."""
    name = rel.rsplit("/", 1)[-1]
    stem = name[: -len(_SUFFIX)] if name.endswith(_SUFFIX) else name
    stem = _UNSAFE.sub("-", stem).lstrip("._-")[:_MAX_STEM] or "plan"
    return f"{stem}-{hashlib.sha256(rel.encode('utf-8')).hexdigest()[:8]}"


def bind(root: Path, script: Path, session_id: Optional[str]) -> dict:
    """Mint the live run record of a plan-only fire and return `{"plan_run_id", "plan_run_minted_at"}`.

    `{}` when `session_id` is empty or the script is not a plan-only emission: its receipt
    `<script>.emitted.json` is absent, names no `plan_relpath`, or carries an ask-manifest landing
    marker. A mint that raises returns `{"plan_run_error": "<text>"}`. Never raises."""
    try:
        if not session_id:
            return {}
        script = Path(script)
        if not _plan_only(_receipt(script)):
            return {}
        from coordinator_core.ops.dispatch_emit import run_token

        root = Path(root)
        try:
            rel = script.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            return {"plan_run_error": f"script {script} is not under {root}"}
        run_id = _run_id(rel)
        run_token.mint(root, run_id, rel, session_id=session_id)
        minted = run_token.minted_at(root, run_id)
        if minted is None:
            return {"plan_run_error": f"run record {run_id} unreadable after mint"}
        return {"plan_run_id": run_id, "plan_run_minted_at": minted}
    except Exception as exc:  # noqa: BLE001 -- the fire goes on; its record shows the error
        return {"plan_run_error": f"{type(exc).__name__}: {exc}"}


def release(record: dict) -> None:
    """Discard the live record `bind` minted once `record` reads exited, only while the record on disk
    still carries the `plan_run_minted_at` of this fire's mint: a refire's newer token stays. Idempotent;
    never raises."""
    try:
        run_id = record.get("plan_run_id")
        minted = record.get("plan_run_minted_at")
        if record.get("state") != "exited" or not isinstance(run_id, str) or not run_id or minted is None:
            return
        repo = record.get("repo_root")
        if not isinstance(repo, str) or not repo:
            return
        from coordinator_core.ops.dispatch_emit import run_token

        root = Path(repo)
        if run_token.minted_at(root, run_id) == minted:
            run_token.discard(root, run_id)
    except Exception:  # noqa: BLE001 -- a stale token expires with its TTL
        pass
