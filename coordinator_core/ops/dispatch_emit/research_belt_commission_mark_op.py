"""`dispatch.research_belt_commission_mark`: mark an issued research-belt commission answered or not needed.

An `answered` mark writes a valid `research-answer` to `<run>/pre-planning/research-leg/by-question/<key>.json`;
a `not_needed` mark records the question key in `<run>/pre-planning/research-leg/dispositions.json` and is
refused with `commission_depended_on` when the plan at `plan_path` names the commission.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit.research_belt_gate_op import (
    ANSWER_SCHEMA,
    ANSWERS_DIR,
    BY_QUESTION_DIR,
    _answer_doc,
    _issued,
    _read,
)
from coordinator_core.session import record_homes

OP_NAME = "dispatch.research_belt_commission_mark"
DISPOSITIONS_FILE = "dispositions.json"
DISPOSITION_ANSWERED = "answered"
DISPOSITION_NOT_NEEDED = "not_needed"


def plan_names_commission(plan_text: str, commission_id: str, decision_id: str) -> bool:
    """True when `plan_text` names the qualified `commission_id` or the `decision_id` as a whole word.
    invariant: never the bare `G<n>` id; ids are positional per pass, and plans cite run-local `G1`/`G2` for unrelated runs."""
    for token in (commission_id, decision_id):
        if isinstance(token, str) and token.strip() and re.search(rf"(?<!\w){re.escape(token.strip())}(?!\w)", plan_text):
            return True
    return False


def read_dispositions(run_dir: Path) -> dict:
    """Map question key to its disposition record, read from the run's `dispositions.json`; empty when absent or unreadable."""
    raw = _read(run_dir / ANSWERS_DIR / DISPOSITIONS_FILE)
    try:
        doc = json.loads(raw.decode("utf-8")) if raw else {}
    except (ValueError, UnicodeDecodeError):
        return {}
    return {k: v for k, v in doc.items() if isinstance(k, str) and isinstance(v, dict)} if isinstance(doc, dict) else {}


def _refused(message: str, **fields: Any) -> dict:
    return {"ok": False, "verdict": "refused", "error": message, "message": message, **fields}


def _root(repo_root: Optional[Path]) -> Path:
    root = Path(repo_root) if repo_root else Path.cwd()
    try:
        return main_worktree_root(root)
    except ValueError:
        return root


def _plan_text(root: Path, plan_path: str) -> Optional[str]:
    target = (root / plan_path).resolve()
    try:
        target.relative_to(root.resolve())
        return target.read_text(encoding="utf-8")
    except (ValueError, OSError, UnicodeDecodeError):
        return None


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Mark one issued research-belt commission answered or not needed.

    Params: ``run_id``, ``commission_id`` (as issued, e.g. `plugin/G1`), ``disposition`` (`answered` or
    `not_needed`). `answered` needs ``answer`` (text) and ``cites`` (non-empty list of strings) and writes
    `by-question/<key>.json`. `not_needed` needs ``reason`` and writes `dispositions.json`; optional
    ``plan_path`` (repo-relative) and ``decision_id`` make it refuse with cause `commission_depended_on`
    when the plan names the commission. An id the run never issued is refused.
    Returns {ok, verdict, commission_id, question_key, disposition, path}; a refusal adds error, message and cause.
    """
    params = params if isinstance(params, dict) else {}
    run_id, cid, disposition = params.get("run_id"), params.get("commission_id"), params.get("disposition")
    if not (isinstance(run_id, str) and safe_id(run_id)):
        return _refused("run_id must be one safe path segment")
    if not (isinstance(cid, str) and cid.strip()):
        return _refused("commission_id is required")
    if disposition not in (DISPOSITION_ANSWERED, DISPOSITION_NOT_NEEDED):
        return _refused(f"disposition must be {DISPOSITION_ANSWERED} or {DISPOSITION_NOT_NEEDED}")
    root = _root(repo_root)
    run_dir = root / record_homes.home_rel("warp") / run_id
    key = _issued(run_dir).get(cid)
    if not isinstance(key, str) or not key:
        return _refused(f"commission {cid} was never issued for run {run_id}", cause="commission_unissued")
    answers = run_dir / ANSWERS_DIR
    if disposition == DISPOSITION_ANSWERED:
        doc = {"schema": ANSWER_SCHEMA, "commission_id": cid, "answer": params.get("answer"), "cites": params.get("cites")}
        raw = (json.dumps(doc, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if _answer_doc(raw, (cid,)) is None:
            return _refused("an answered mark needs a non-empty answer and a non-empty list of non-blank cites", cause="answer_invalid")
        target = answers / BY_QUESTION_DIR / f"{key}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, raw)
    else:
        reason = params.get("reason")
        if not (isinstance(reason, str) and reason.strip()):
            return _refused("a not_needed mark needs a reason", cause="reason_missing")
        decision_id = params.get("decision_id")
        plan_path = params.get("plan_path")
        if isinstance(plan_path, str) and plan_path.strip():
            text = _plan_text(root, plan_path)
            if text is None:
                return _refused(f"plan_path {plan_path} is not a readable file under the repo")
            if plan_names_commission(text, cid, decision_id if isinstance(decision_id, str) else ""):
                return _refused(
                    f"the plan at {plan_path} names commission {cid}; it cannot be marked not_needed",
                    cause=ac.COMMISSION_DEPENDED_ON, commission_id=cid, question_key=key)
        record: dict[str, Any] = {"commission_id": cid, "disposition": DISPOSITION_NOT_NEEDED, "reason": reason.strip()}
        if isinstance(decision_id, str) and decision_id.strip():
            record["decision_id"] = decision_id.strip()
        merged = {**read_dispositions(run_dir), key: record}
        target = answers / DISPOSITIONS_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(target, (json.dumps(merged, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return {
        "ok": True, "verdict": "ok", "commission_id": cid, "question_key": key, "disposition": disposition,
        "path": target.relative_to(root).as_posix(),
    }
