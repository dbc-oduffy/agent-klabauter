"""coordinator_core.hooks._engine_ask_gates -- the one function that decides whether an ask may be
emitted as a warp run, and as what script.

Both doors call `submit_ask`: the PreToolUse(Workflow) hook (`hooks.submit_engine_ask`) and the
`engine_ask.submit` op a non-Claude caller (Codex) invokes. Every gate the hook runs -- sizing
and mint, cross-repo refusal, live overlap, door deadline, emit -- runs behind it; this module
holds none of them twice.

Contract: explicit arguments in (no hook payload, no environment-derived identity), a result dict
out that is never empty -- `{run_id, script_path, sha256}` (plus `fire_args` when the run needs
them), `{queued, spool_id, blockers}` for a submission held behind a run or a commit, or
`{refused, reason}` where `refused` is one of `REFUSAL_CODES`.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

REFUSAL_CODES = ("bad-request", "gate-refused", "no-run")

_RUN_ID = re.compile(r"Submitted to the engine as run (\S+?)[.:,]?(?:\s|$)")
_DEFERRED_RUN_ID = re.compile(r"Engine submission: run (\S+?),")

EvaluateFn = Callable[[Mapping[str, Any]], dict]

HELD_RELEASED_KEY = "released"
QUEUED_KEY = "queued"
QUEUE_FIRE_KEY = "queue_fire"


EXISTING_RUN_KEY = "existingRunId"
SUCCESSOR_RUN_KEY = "successorRunId"
PREDECESSOR_RUN_KEY = "predecessorRunId"
NEAR_TEXT_MIN = 0.8
NEAR_PATHS_MIN = 0.5
RECENT_LANDED_SECS = 24 * 3600.0

_PATH_RE = re.compile(r"(?<![\w/.-])(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]+")


def ask_paths(text: str) -> frozenset:
    """The repo-path-shaped tokens (`dir/file.ext`) an ask's text names, slash-normalized."""
    return frozenset(m.replace("\\", "/").strip("/").casefold() for m in _PATH_RE.findall(text or ""))


def _jaccard(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def near_duplicate(ask: str, paths: frozenset, candidates: Any, paths_required: bool = False) -> Optional[str]:
    """The run id of the first `(run_id, text, paths)` candidate that carries this ask, else None.

    Same normalized text (whitespace folded, case folded) is a match unless both sides name target paths
    and the sets are disjoint; otherwise a match needs token overlap >= NEAR_TEXT_MIN and path overlap >=
    NEAR_PATHS_MIN. `paths_required` drops the text-only match: an equal text needs overlapping paths too.
    Normalized text and paths only: no embeddings, no model."""
    from coordinator_core.ops.dispatch_emit.extant_work import _tokens, normalized_ask_hash

    own_hash, own_tokens = normalized_ask_hash(ask), _tokens(ask)
    for run_id, text, cand_paths in candidates:
        if not isinstance(text, str) or not text.strip():
            continue
        both = bool(paths) and bool(cand_paths)
        if normalized_ask_hash(text) == own_hash:
            if (both or not paths_required) and (not both or paths & cand_paths):
                return run_id
            continue
        if both and _jaccard(own_tokens, _tokens(text)) >= NEAR_TEXT_MIN and _jaccard(paths, cand_paths) >= NEAR_PATHS_MIN:
            return run_id
    return None


def _refused(code: str, reason: str) -> dict:
    return {"refused": code, "reason": reason}


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _args(
    *,
    ask: Optional[str],
    sizing: Optional[str],
    ask_source: Optional[str],
    repo: Optional[str],
    extras: Mapping[str, Any],
) -> dict:
    args: dict = {}
    if ask is not None:
        args["ask"] = ask
        args["source"] = ask_source
    else:
        args["sizing"] = sizing
    if repo is not None:
        args["repo"] = repo
    args.update({k: v for k, v in extras.items() if v is not None})
    return args


def successor_run(hso: Any) -> Optional[str]:
    """The run id an allow envelope's `hookSpecificOutput` names under SUCCESSOR_RUN_KEY, else None."""
    value = hso.get(SUCCESSOR_RUN_KEY) if isinstance(hso, Mapping) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def predecessor_run(hso: Any) -> Optional[str]:
    """The run id an allow envelope's `hookSpecificOutput` names under PREDECESSOR_RUN_KEY, else None."""
    value = hso.get(PREDECESSOR_RUN_KEY) if isinstance(hso, Mapping) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _reply_of(envelope: Any) -> dict:
    """The result dict for the hook's answer envelope; a deny and an empty answer are named refusals."""
    hso = envelope.get("hookSpecificOutput") if isinstance(envelope, dict) else None
    if not isinstance(hso, dict):
        return _refused("no-run", "The gates answered with no run and no refusal. Check for an existing run record before re-submitting.")
    if hso.get("permissionDecision") == "deny":
        reason = str(hso.get("permissionDecisionReason") or "").strip()
        refusal = _refused("gate-refused", reason or "The gates refused the submission and recorded no reason.")
        existing = hso.get(EXISTING_RUN_KEY)
        if isinstance(existing, str) and existing:
            refusal["existing_run_id"] = existing
        return refusal
    queued = hso.get(QUEUED_KEY)
    if isinstance(queued, dict) and queued.get("spool_id"):
        return {"queued": True, "spool_id": queued["spool_id"], "blockers": list(queued.get("blockers") or [])}
    updated = hso.get("updatedInput")
    script = updated.get("scriptPath") if isinstance(updated, dict) else None
    if not isinstance(script, str) or not script:
        return _refused("no-run", "The gates allowed the submission but emitted no script. Check for an existing run record before re-submitting.")
    path = Path(script)
    try:
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        return _refused("no-run", f"The emitted script {script} is unreadable: {type(exc).__name__}: {exc}.")
    context = str(hso.get("additionalContext") or "")
    run_id = successor_run(hso)
    if run_id is None:
        found = _RUN_ID.search(context) or _DEFERRED_RUN_ID.search(str(hso.get("permissionDecisionReason") or ""))
        run_id = found.group(1) if found else None
    reply: dict = {"run_id": run_id, "script_path": str(path), "sha256": sha}
    if updated.get("args"):
        reply["fire_args"] = updated["args"]
    if hso.get("detached"):
        reply["detached_steps"] = list(hso.get("detachedSteps") or [])
    return reply


def _denied_lock_dir(exc: BaseException) -> Optional[str]:
    """The machine lock directory when `exc` (or its cause chain) is a PermissionError on a path under it, else None."""
    import os

    from coordinator_core.locked_write import _machine_lock_dir

    lock_dir = _machine_lock_dir()
    root = os.path.normcase(os.path.abspath(lock_dir))
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        name = getattr(cur, "filename", None)
        if isinstance(cur, PermissionError) and name:
            path = os.path.normcase(os.path.abspath(os.fsdecode(name)))
            if path == root or path.startswith(root + os.sep):
                return str(lock_dir)
        cur = cur.__cause__ or cur.__context__
    return None


def submit_ask(
    *,
    ask: Optional[str] = None,
    sizing: Optional[str] = None,
    ask_source: Optional[str] = None,
    session_id: Optional[str] = None,
    caller: Optional[str] = None,
    cwd: Optional[str] = None,
    repo: Optional[str] = None,
    agent_id: Optional[str] = None,
    require_em: bool = False,
    extras: Optional[Mapping[str, Any]] = None,
    evaluate: Optional[EvaluateFn] = None,
    queue_fire: Optional[Mapping[str, Any]] = None,
) -> dict:
    """Run the submission gates for one ask or one sizing; return the run handle or a named refusal.

    `ask` (the PM's or the relayed words) xor `sizing` (a sizing path); an `ask` needs `ask_source`
    in `ask_contract.ASK_SOURCES`. `session_id`, `caller` and absolute `cwd` are required: the live
    overlap and cross-repo gates key on them. `agent_id` names a subagent caller, which only the EM
    may not be. `extras` carries the optional args the hook already accepts (em_context, context,
    brief, route_preference, em_rationale, em_size, stop_after, chatty, cross_repo_approved,
    supersedes, writes, after_run). `evaluate` is the gate runner, by default the hook's `evaluate`.

    `queue_fire` ({backend, executor, notify_to, caller_session_id, private_engine, start}) is how a
    non-Claude caller launches the run: the gates store it in the held entry when the submission queues,
    and the reply is then `{queued: True, spool_id, blockers}` in place of a run handle."""
    from coordinator_core.ops.dispatch_emit.ask_contract import ASK_SOURCES
    from coordinator_core.warp_fire import SUBMIT_WORKFLOW_NAME

    ask, sizing, source = _text(ask), _text(sizing), _text(ask_source)
    session, who, where = _text(session_id), _text(caller), _text(cwd)
    if (ask is None) == (sizing is None):
        return _refused("bad-request", "Submit exactly one of ask, sizing.")
    if ask is not None and source not in ASK_SOURCES:
        return _refused("bad-request", f"ask_source must be one of: {', '.join(ASK_SOURCES)}; got {ask_source!r}.")
    absent = [name for name, value in (("session_id", session), ("caller", who)) if value is None]
    if absent:
        absent += ["cwd"] if where is None else []
        return _refused("bad-request", f"{', '.join(absent)} {'is' if len(absent) == 1 else 'are'} required.")
    if where is None or not Path(where).is_absolute() or not Path(where).is_dir():
        return _refused("bad-request", f"cwd must be an absolute existing directory; got {cwd!r}.")

    if require_em:
        from coordinator_core.ops.workflow_fire.authority import require_submission_em

        reason = require_submission_em(session, where)
        if agent_id or reason:
            return _refused("gate-refused", reason or "A subagent cannot submit a new root workflow.")

    payload: dict = {
        "tool_name": "Workflow",
        "tool_input": {
            "name": SUBMIT_WORKFLOW_NAME,
            "args": _args(ask=ask, sizing=sizing, ask_source=source, repo=_text(repo), extras=extras or {}),
        },
        "session_id": session,
        "cwd": where,
    }
    if agent_id:
        payload["agent_id"] = agent_id
    if queue_fire:
        payload[QUEUE_FIRE_KEY] = dict(queue_fire)
    if evaluate is None:
        from coordinator_core.hooks.submit_engine_ask import evaluate as hook_evaluate

        evaluate = hook_evaluate
    from coordinator_core.ops.workflow_fire.issued_deadline import DeadlineRefused

    try:
        envelope = evaluate(payload)
    except DeadlineRefused as exc:
        return _refused(exc.code, f"Issued submit deadline refused ({exc.code}).")
    except Exception as exc:
        lock_dir = _denied_lock_dir(exc)
        if lock_dir:
            return _refused("gate-refused", f"The sandbox denies writes to the engine lock directory {lock_dir}. Grant it as a writable root: --add-dir {lock_dir}.")
        return _refused("gate-refused", f"The submission gates failed: {type(exc).__name__}: {exc}. Check for an existing run record before re-submitting.")
    return _reply_of(envelope)


__all__ = [
    "EXISTING_RUN_KEY",
    "PREDECESSOR_RUN_KEY",
    "REFUSAL_CODES",
    "SUCCESSOR_RUN_KEY",
    "ask_paths",
    "near_duplicate",
    "predecessor_run",
    "submit_ask",
    "successor_run",
]
