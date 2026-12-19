"""JSON-RPC "rulings.gate": refuse a plan or DR body that defers or contradicts an accepted PM ruling.

Params: exactly one of `body` (alias `text`) or `path` (repo-relative plan or DR inside the worktree);
optional `sizing` and `run_id` add that sizing's and run's PM verbatims to the register.
Reply: GateReply from coordinator_core.rulings.contract; `route` is "coordinator:apm" on refuse, which
also carries `citation_defects` and `legal_outcomes` when a citation or standing verbatim is at issue.

Negative-spec:
  - No override key; a newer PM turn clears one ruling by a `pm_turn:` line, and an APM memo's `clears:`
    text hash drops one defect of one sentence against one ruling (see rulings.detect).
  - No spawn, no git, no write: one register scan and at most one file read.
  - Not a deny guard: a refusal is this op's reply, acted on by the calling stage.
"""
from __future__ import annotations

import collections
import copy
import hashlib
import re
import threading
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import CallerFacingValidationError, register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.rulings import store
from coordinator_core.rulings.detect import detect
from coordinator_core.session import record_homes

_SCHEMA = {
    "type": "object",
    "properties": {
        "body": {"type": "string", "description": "Plan or DR text to gate."},
        "text": {"type": "string", "description": "Alias of body."},
        "path": {"type": "string", "description": "Repo-relative plan or DR file to gate."},
        "sizing": {"type": "string", "description": "Repo-relative sizing whose PM verbatims also bind."},
        "run_id": {"type": "string", "description": "Run id under state/warp whose PM verbatims also bind."},
    },
    "additionalProperties": False,
}


def gate_text(
    text: str, worktree_root: Path, *, sizing: Optional[str] = None, run_id: Optional[str] = None,
    path: Optional[str] = None,
) -> dict:
    """Gate `text` against the register under `worktree_root`; usable in-process (prep_gate).

    `path` names the source file in each defect row's `path:line`.

    `sizing` (repo-relative sizing path) and `run_id` (a `state/warp/<run_id>` directory) add
    that sizing's and run's PM verbatims to the register for this call. A refusal carries
    `citation_defects` and `legal_outcomes`: fulfil the verbatim or halt with `protest_pm_verbatim`.

    The reply is served from a process cache keyed on root, text sha, sizing, run id and path, and
    valid while every file the verdict read keeps its (mtime_ns, size); never expired by time. A
    verdict whose read failed, stalled or raised is not cached.
    """
    root = Path(worktree_root)
    sizing_path = contained_path(root / sizing, [root]) if sizing else None
    run_dir = contained_path(root / record_homes.home_rel("warp") / run_id, [root]) if run_id else None
    key = (str(root), hashlib.sha256(text.encode("utf-8")).hexdigest(), sizing, run_id, path)
    state = store.state_signature(root)
    with _LOCK:
        entry = _VERDICTS.get(key)
        if entry is not None:
            _VERDICTS.move_to_end(key)
    if entry is not None and entry[0] == state and _files_unchanged(entry[1]):
        return copy.deepcopy(entry[2])
    with store.recording() as log:
        rulings = store.load_with_verbatims(root, sizing_path=sizing_path, run_dir=run_dir)
        reply = detect(text, rulings, root, path=path)
    if not log.failed and store.state_signature(root) == state and _files_unchanged(log.sigs):
        with _LOCK:
            _VERDICTS[key] = (state, dict(log.sigs), copy.deepcopy(reply))
            _VERDICTS.move_to_end(key)
            while len(_VERDICTS) > _MAX_VERDICTS:
                _VERDICTS.popitem(last=False)
    return reply


_MAX_VERDICTS = 64
_LOCK = threading.Lock()
# key -> (register state signature, {path: signature or None} of every other file read, reply)
_VERDICTS: "collections.OrderedDict[tuple, tuple[tuple, dict, dict]]" = collections.OrderedDict()


def _files_unchanged(sigs: dict) -> bool:
    """True when every recorded file still has the signature taken before it was read."""
    try:
        return all(store.path_signature(p) == s for p, s in sigs.items())
    except OSError:
        return False


@register_op("rulings.gate", params_schema=_SCHEMA)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "rulings.gate". See module docstring."""
    if repo_root is None:
        raise CallerFacingValidationError("rulings.gate: no repo root")
    body = params.get("body", params.get("text"))
    path = params.get("path")
    if (body is None) == (path is None):
        raise CallerFacingValidationError("rulings.gate: pass exactly one of body (or text) or path")
    sizing, run_id = params.get("sizing"), params.get("run_id")
    for key, val in (("sizing", sizing), ("run_id", run_id)):
        if val is not None and (not isinstance(val, str) or not val.strip()):
            raise CallerFacingValidationError(f"rulings.gate: {key} must be a non-empty string")
    if run_id is not None and (run_id.startswith(".") or not re.fullmatch(r"[A-Za-z0-9._-]+", run_id)):
        raise CallerFacingValidationError("rulings.gate: run_id must be a bare run directory name")
    root = Path(main_worktree_root(repo_root))
    if sizing is not None and contained_path(root / sizing, [root]) is None:
        raise CallerFacingValidationError(f"rulings.gate: sizing is outside the worktree: {sizing!r}")
    source_path: Optional[str] = None
    if body is None:
        if not isinstance(path, str) or not path.strip():
            raise CallerFacingValidationError("rulings.gate: path must be a non-empty string")
        candidate = Path(path.strip())
        if not candidate.is_absolute():
            candidate = root / candidate
        if contained_path(candidate, [root]) is None or not candidate.is_file():
            raise CallerFacingValidationError(f"rulings.gate: no such file in the worktree: {path!r}")
        body = candidate.read_text(encoding="utf-8", errors="replace")
        source_path = candidate.relative_to(root).as_posix() if candidate.is_relative_to(root) else path.strip()
    elif not isinstance(body, str):
        raise CallerFacingValidationError("rulings.gate: body must be a string")
    return gate_text(body, root, sizing=sizing, run_id=run_id, path=source_path)
