"""``dispatch.reemit``: the one EM-facing hand re-emit route.

Params: ``{params_file: str}`` (a path, absolute or under the repo root) or ``{params: dict}``: the
``dispatch.emit`` params to re-run. Runs ``dispatch.emit`` in-process so the EM can start the emitted script.
Success returns ``{ok, script_path, run_id, fire_args}``. The script path is relative to the repo
when it is under the repo root. Refusal returns ``{ok, script_path, refusal}`` with a null script path.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root

OP_NAME = "dispatch.reemit"
REFUSAL_NO_REPO = "no-repo-root"
REFUSAL_BAD_PARAMS = "bad-params"


def _refuse(refusal: str) -> dict:
    return {"ok": False, "script_path": None, "refusal": refusal}


def _read_params(root: Path, p: dict) -> tuple[Optional[dict], Optional[str]]:
    """``(emit_params, None)`` or ``(None, one-line refusal)``."""
    inline = p.get("params")
    if isinstance(inline, dict) and inline:
        return inline, None
    raw = p.get("params_file")
    if not isinstance(raw, str) or not raw.strip():
        return None, f'{REFUSAL_BAD_PARAMS}: pass {{"params_file": "<path>"}} or {{"params": {{...}}}}'
    path = Path(raw.strip().replace("\\", "/"))
    path = path if path.is_absolute() else root / path
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"{REFUSAL_BAD_PARAMS}: cannot read params_file {raw.strip()}: {type(exc).__name__}"
    if not isinstance(loaded, dict) or not loaded:
        return None, f"{REFUSAL_BAD_PARAMS}: params_file {raw.strip()} is not a non-empty JSON object"
    return loaded, None


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.reemit": emit one ``dispatch.emit`` params set in-process."""
    from coordinator_core.ops.dispatch_emit.fan_launcher import LAUNCHER_CHILD_EMIT_PARAM
    from coordinator_core.ops.dispatch_emit.op import _dispatch_emit

    if repo_root is None:
        return _refuse(f"{REFUSAL_NO_REPO}: {OP_NAME} requires repo_root")
    # Trap: the engine keys this op `common_dir`, so repo_root arrives as `<repo>/.git`, not the worktree root.
    root = main_worktree_root(Path(repo_root))
    emit_params, refusal = _read_params(root, params if isinstance(params, dict) else {})
    if refusal is not None:
        return _refuse(refusal)
    emit_params = {k: v for k, v in emit_params.items() if k != LAUNCHER_CHILD_EMIT_PARAM}
    emit_params.setdefault("target_root", root.as_posix())
    try:
        reply = _dispatch_emit(emit_params, root)
    except OSError as exc:
        return _refuse(f"write-failed: cannot emit: {type(exc).__name__}")
    path = reply.get("path") if isinstance(reply, dict) else None
    if not isinstance(path, str) or not path.strip():
        return _refuse(f"emit-refused: {(reply or {}).get('error') if isinstance(reply, dict) else reply}")
    script = Path(path)
    try:
        rel = script.relative_to(root).as_posix() if script.is_absolute() else script.as_posix()
    except ValueError:
        rel = script.as_posix()
    return {"ok": True, "script_path": rel, "run_id": reply.get("run_id"), "fire_args": reply.get("fire_args") or {}}
