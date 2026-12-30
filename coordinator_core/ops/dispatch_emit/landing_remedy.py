"""Remedy text, param withhold read and review-only anchor shared by the two landing ops.

Invariant: every line printed here is one the op honours as printed. Stdlib only; spawns no process;
callers import it lazily inside their refusal and landing branches.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Sequence

WITHHOLD_PARAM = "withhold_paths"
_UNQUOTABLE = "<>&'\r\n"
_PLACEHOLDER = "TASK_OUTPUT_PATH"
_GENERIC_DRIFT = "Re-review the current bytes and pass their blob, or leave the path out."
_DRIFT_REASON = "blob-drift: bytes changed after the run's review"
REVIEW_CARRIED_REASON = "review-only carried: uncommitted at emit, outside the committed range the review read"
REVIEW_LEFT_OUT_FILE = "review-left-out.jsonl"
REVIEW_LEFT_OUT_REASON = "left out of review"
_RECORDED_AT = re.compile(r"^recorded_at:\s*['\"]?([0-9T:.\-+Z]+)", re.MULTILINE)


def invoke_call(op: str, task_output_path: Optional[str], extra: dict) -> str:
    """``coordinator-invoke <op> --from-task-output '<path>' '<json extra>'``; ``extra`` keys are
    top-level params, which win over the task output's ``next_action.params``. A missing or
    unquotable path prints ``TASK_OUTPUT_PATH``."""
    ok = isinstance(task_output_path, str) and task_output_path and not any(c in task_output_path for c in _UNQUOTABLE)
    target = f"'{task_output_path}'" if ok else _PLACEHOLDER
    body = json.dumps(extra, ensure_ascii=False)
    return f"coordinator-invoke {op} --from-task-output {target} '{body}'"


def release_held_call(op: str, task_output_path: Optional[str], held_ids: Sequence[str]) -> str:
    """The invoke line that lands the named held chunks."""
    return invoke_call(op, task_output_path, {"release_held": sorted(held_ids)})


def revise_resolves(root: Path, run_id: str) -> bool:
    """True when ``workflow.revise`` can resolve ``run_id``: its record dir holds a ``run.json``."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    try:
        return rl.read_run(rl.run_dir(Path(root), run_id)) is not None
    except rl.LedgerRefused:
        return False


def blob_drift_remedy(
    error: str, root: Path, run_id: str, op: str, task_output_path: Optional[str],
    drift_paths: Sequence[str],
) -> str:
    """``error`` with commit_v2's generic trailing remedy replaced by a route that resolves: the
    ``workflow.revise`` refire when the run keeps a ledger, else the review-only re-emit or a
    ``withhold_paths`` invoke line."""
    if revise_resolves(root, run_id):
        from coordinator_core.ops.dispatch_emit.peer_claim_contract import WITHHOLD_CALL

        remedy = (
            f"Real drift: call workflow.revise run_id={run_id} with a note, then make the refire call "
            "its reply's next.call returns; the expectation moves to the bytes the refire's own review "
            "pass reads or writes, so a land before that review repeats this refusal. "
            f"Or leave the path out: {WITHHOLD_CALL.format(run_id=run_id)}"
        )
    else:
        withheld = [{"path": p, "reason": _DRIFT_REASON} for p in drift_paths]
        remedy = (
            "Real drift on a run with no ledger record. Order: (1) leave the drifted paths out with the "
            "withhold call below; (2) commit them with ceremony.commit_v2; (3) re-emit review-only over the "
            "committed range to review them "
            "(emit-dispatch-workflow --plan <plan> | --inventory <inv> --review-only --rows <DONE ids> "
            "--run-base <sha>); review-only reviews committed shas only. "
            f"Withhold call: {invoke_call(op, task_output_path, {WITHHOLD_PARAM: withheld})}"
        )
    return error.replace(_GENERIC_DRIFT, remedy) if _GENERIC_DRIFT in error else f"{error} {remedy}"


def param_withholds(params: dict) -> dict:
    """``{path: reason}`` from ``params["withhold_paths"]`` via ``run_withhold.validate``; ``{}``
    when absent; ``ValueError`` on a malformed list."""
    raw = params.get(WITHHOLD_PARAM) if isinstance(params, dict) else None
    if raw is None:
        return {}
    from coordinator_core.ops.dispatch_emit import run_withhold

    return {e["path"]: e["reason"] for e in run_withhold.validate(raw)}


def review_carried_withholds(request) -> dict:
    """``{path: REVIEW_CARRIED_REASON}`` for a review-only request's ``review_carried``; ``{}``
    for any other request."""
    if not getattr(request, "review_only", False):
        return {}
    return {p: REVIEW_CARRIED_REASON for p in getattr(request, "review_carried", ())}


def record_review_left_out(root: Path, run_id: str, looked_at: Sequence, left_out: dict) -> None:
    """Append what this prep left out of review, ``{path: (reason, owners)}``, and which held paths it did review.

    invariant: one line per prep and never a rewrite, since a run may cut each slice with a prep of its own, two at a
    time: a prep lifts only a path it looked at. Raises OSError or ValueError: an unrecorded path would land unreviewed."""
    from coordinator_core.atomic_append import append_line
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    sink = record_dir(Path(root), run_id) / REVIEW_LEFT_OUT_FILE
    reviewed = sorted(set(_left_out_held(sink)) & {str(p) for p in looked_at} - set(left_out))
    if not left_out and not reviewed:
        return
    held = {p: {"reason": why, "owners": list(owners)} for p, (why, owners) in sorted(left_out.items())}
    sink.parent.mkdir(parents=True, exist_ok=True)
    if append_line(sink, (json.dumps({"left_out": held, "reviewed": reviewed}) + "\n").encode("utf-8")) is False:
        raise TimeoutError(f"{REVIEW_LEFT_OUT_FILE} of run {run_id} was not written in time")


def _left_out_held(sink: Path) -> dict:
    """``{path: {reason, owners}}`` still left out after every line of ``sink``, in order; ``{}`` without the file.
    ValueError when a line cannot be read."""
    held: dict = {}
    try:
        for line in sink.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            for path in entry["reviewed"]:
                held.pop(path, None)
            held.update({p: {"reason": str(e["reason"]), "owners": list(e["owners"])} for p, e in entry["left_out"].items()})
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{REVIEW_LEFT_OUT_FILE} of run {sink.parent.name} is unreadable: {exc}") from exc
    return held


def review_left_out_withholds(root: Path, run_ids: Sequence, inline_review: object) -> dict:
    """``{path: reason}`` for the paths the runs' preps left out of review, less those the landing's own review
    sliced. An unreadable record raises ValueError: which files went unreviewed is then unknown."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    prep = inline_review.get("prep") if isinstance(inline_review, dict) else None
    sliced = prep.get("slice_files") if isinstance(prep, dict) else None
    reviewed = set(sliced) if isinstance(sliced, list) else set()
    out: dict = {}
    for run_id in dict.fromkeys(r for r in run_ids if isinstance(r, str) and r):
        for path, e in _left_out_held(record_dir(Path(root), run_id) / REVIEW_LEFT_OUT_FILE).items():
            if path not in reviewed:
                out[path] = f"{REVIEW_LEFT_OUT_REASON}: {e['reason']} (held by {', '.join(e['owners']) or 'none named'})"
    return out


def _epoch(stamp: str) -> Optional[float]:
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def review_only_anchor(root: Path, request, inline_review: object) -> tuple:
    """``(epoch the run's review read the bytes, the review rows' declared write paths)`` for a
    review-only request, else ``(None, frozenset())``. The epoch is the prep sidecar's
    ``recorded_at``, else its mtime; a sidecar that does not resolve under ``root`` yields none."""
    none: tuple = (None, frozenset())
    if not getattr(request, "review_only", False) or not isinstance(inline_review, dict):
        return none
    rel = inline_review.get("prep_sidecar")
    if not isinstance(rel, str) or not rel:
        return none
    root = Path(root)
    target = root / rel
    try:
        if root.resolve() not in target.resolve().parents:
            return none
        at = target.stat().st_mtime
        head = target.read_text(encoding="utf-8")[:4096]
    except (OSError, ValueError):
        return none
    found = _RECORDED_AT.search(head)
    stamped = _epoch(found.group(1)) if found else None
    paths = frozenset(p for c in request.chunks for p in c.paths)
    return (stamped if stamped is not None else at), paths
