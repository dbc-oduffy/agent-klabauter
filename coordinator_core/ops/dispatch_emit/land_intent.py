"""The durable land record of a keyed `dispatch.land_run` / `dispatch.terminal_commit` call.

The pool worker writes it at run-token claim-win and advances it across the commit
("claimed" -> "committing" -> "committed"+sha); the accept process's `AckStore` reads it
when the worker died and resolves it through `resolve`, so a reconcile poll answers
committed or never-ran rather than unknowable. Write and advance are one `os.replace`
each and never raise; cold callers (no dispatch key) write nothing.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional, Sequence, Union

KIND_LAND_RUN = "land_run"
KIND_HALTED_RECORD_COMMIT = "halted_record_commit"
KIND_SAFE_COMMIT = "safe_commit"

PHASE_CLAIMED = "claimed"
PHASE_COMMITTING = "committing"
PHASE_COMMITTED = "committed"

# The record this worker process is advancing: (journal_dir, dispatch_key, record).
# One keyed op runs per pool worker at a time; `record` always replaces it.
# trap: an op that records nothing leaves the previous op's record here; read it through `current`.
_held: Optional[tuple] = None


_ATTEMPT_ID_RE = re.compile(r"^Attempt-Id:[ \t]*(\S+)[ \t]*$", re.MULTILINE)


def parse_attempt_id(message: Optional[str]) -> Optional[str]:
    """The value of the last `Attempt-Id:` trailer line in a commit message, None when absent."""
    if not isinstance(message, str):
        return None
    found = _ATTEMPT_ID_RE.findall(message)
    return found[-1] if found else None


def record(
    root: Path,
    params: dict,
    *,
    script_path: object = None,
    kind: str = KIND_LAND_RUN,
    retry_params: Optional[dict] = None,
    attempt_id: Optional[str] = None,
) -> bool:
    """Write the "claimed" record for the dispatch this process runs; True when written.
    A no-op outside a keyed dispatch. Call only from the call that won the claim, or, for
    `KIND_HALTED_RECORD_COMMIT` (which wins no claim), with empty `params` so `resolve` matches
    no spent landing by run identity. `KIND_SAFE_COMMIT` records carry `retry_params` (the op's
    params verbatim, so an exact re-run can be printed) and `attempt_id` (the `Attempt-Id:`
    trailer value, see `parse_attempt_id`; None when absent)."""
    global _held
    _held = None
    from coordinator_core.warm import dispatch_ack, dispatch_fence

    held = dispatch_fence.current_dispatch()
    if held is None:
        return False
    claim_dir, key = held
    journal = dispatch_ack.journal_dir_beside(claim_dir)
    body = {
        "kind": kind,
        "repo_root": str(root),
        "run_id": params.get("run_id"),
        "token": params.get("run_token"),
        "script_path": script_path if script_path is not None else params.get("script_path"),
        "phase": PHASE_CLAIMED,
    }
    if retry_params is not None:
        body["retry_params"] = retry_params
    if attempt_id:
        body["attempt_id"] = attempt_id
    if not journal or not dispatch_ack.record_land_intent(journal, key, body):
        return False
    _held = (journal, key, body)
    return True


def current() -> Optional[tuple]:
    """The held record when the dispatch now running wrote it, else None: a warm worker keeps the
    last op's record, which may name another run in another repository."""
    from coordinator_core.warm import dispatch_fence

    running = dispatch_fence.current_dispatch()
    if _held is None or running is None or running[1] != _held[1]:
        return None
    return _held


def mark(
    phase: str,
    sha: Optional[str] = None,
    *,
    base: Optional[str] = None,
    expected_blobs: Optional[dict] = None,
    unlanded_product: Optional[Sequence[str]] = None,
) -> None:
    """Advance this process's land record to `phase` (with `sha` once committed; `base` and
    `expected_blobs` at "committing" so `resolve` can read the verdict off git; `unlanded_product` names the
    run's own product paths the commit set leaves out). A no-op
    when `record` wrote nothing; never raises."""
    global _held
    held = _held
    if held is None:
        return
    journal, key, body = held
    from coordinator_core.warm import dispatch_ack, dispatch_fence

    current = dispatch_fence.current_dispatch()
    if current is None or current[1] != key:
        _held = None  # a record from an earlier op in this worker never advances under another key
        return
    advanced = {**body, "phase": phase}
    if sha:
        advanced["sha"] = sha
        if phase == PHASE_COMMITTED:
            shas = list(body.get("committed_shas") or [])
            if sha not in shas:
                shas.append(sha)
            advanced["committed_shas"] = shas
    if base:
        advanced["base"] = base
    if phase == PHASE_COMMITTING and base:
        advanced.pop("expected_blobs", None)  # a new landing unit never inherits the previous unit's blobs
    if expected_blobs:
        advanced["expected_blobs"] = {str(p): w for p, w in expected_blobs.items()}
    if unlanded_product:
        advanced["unlanded_product"] = sorted(str(p) for p in unlanded_product)
    if dispatch_ack.record_land_intent(journal, key, advanced):
        _held = (journal, key, advanced)


def resolve(land_record: dict) -> Optional[dict]:
    """The accept process's verdict on a dead worker's record: `{"verdict": "committed", "sha"}`
    when the receipt or the record's sha is on HEAD, `{"verdict": "never-ran"}` only while the
    phase is "claimed" (no commit spawned), else None (unresolved: no re-run license)."""
    from coordinator_core.ops.dispatch_emit import land_run

    if not land_record.get("repo_root"):
        return None
    root = Path(str(land_record["repo_root"]))
    if land_record.get("kind") == KIND_SAFE_COMMIT:
        return _resolve_safe_commit(root, land_record)
    landed = land_run.already_landed_reply(
        root, land_record.get("run_id"), land_record.get("token"), land_record.get("script_path")
    )
    if landed is not None:
        return {"verdict": "committed", "sha": landed["sha"]}
    sha = land_record.get("sha")
    if isinstance(sha, str) and sha and land_run.landed_on_head(root, sha):
        return {"verdict": "committed", "sha": sha}
    expected = land_record.get("expected_blobs")
    if isinstance(expected, dict) and expected:
        from coordinator_core.ops.dispatch_emit.land_reconcile import reconcile_landing

        found = reconcile_landing(root, land_record.get("base"), expected)
        if found.get("verdict") == "committed" and found.get("sha"):
            return {"verdict": "committed", "sha": found["sha"]}
        return None  # partial / not_committed / unknown: a commit may still be mid-flight
    if land_record.get("phase") == PHASE_CLAIMED:
        return {"verdict": "never-ran"}
    return None


def _resolve_safe_commit(root: Path, land_record: dict) -> dict:
    """Three-way verdict for a `KIND_SAFE_COMMIT` record: committed (+sha), not_committed, or
    inconclusive (+settles_on). Attribution: the journaled sha, then the `Attempt-Id` trailer
    bounded at the recorded base, else the expected blobs since base. Never raises."""
    from coordinator_core.ops.dispatch_emit import land_run

    carried = [s for s in (land_record.get("committed_shas") or []) if isinstance(s, str) and s]
    extra = {"committed_shas": carried} if carried else {}
    base = land_record.get("base")
    attempt_id = land_record.get("attempt_id")
    try:
        sha = land_record.get("sha")
        if (
            land_record.get("phase") == PHASE_COMMITTED
            and isinstance(sha, str)
            and sha
            and land_run.landed_on_head(root, sha)
        ):
            return {"verdict": "committed", "sha": sha, **extra}
        if attempt_id:
            from coordinator_core.ops.ceremony.commit_reconcile import _reconcile_landed_despite_failure

            probe = _reconcile_landed_despite_failure(
                root, f"Attempt-Id: {attempt_id}", base if isinstance(base, str) and base else None
            )
            if probe.sha:
                return {"verdict": "committed", "sha": probe.sha, **extra}
            if probe.decline == "no-candidate" and base and _base_reaches_head(root, base):
                return {"verdict": "not_committed", "base": base, "attempt_id": attempt_id, **extra}
            return {"verdict": "inconclusive", "settles_on": ["attributable_commit"], **extra}
        expected = land_record.get("expected_blobs")
        if isinstance(expected, dict) and expected:
            from coordinator_core.ops.dispatch_emit.land_reconcile import reconcile_landing

            found = reconcile_landing(root, base, expected)
            if found.get("verdict") == "committed" and found.get("sha"):
                return {"verdict": "committed", "sha": found["sha"], **extra}
            if (
                found.get("verdict") == "not_committed"
                and isinstance(base, str)
                and base
                and _base_reaches_head(root, base)
            ):
                return {"verdict": "not_committed", "base": base, **extra}
            return {"verdict": "inconclusive", "settles_on": ["attributable_commit"], **extra}
        if land_record.get("phase") == PHASE_CLAIMED and not base:
            return {"verdict": "not_committed", "base": base, **extra}
    except Exception:
        pass
    return {"verdict": "inconclusive", "settles_on": ["attributable_commit"], **extra}


def _base_reaches_head(root: Path, base: str) -> bool:
    """True only when `base` is an ancestor of HEAD, so a `base..HEAD` absence search covers the
    whole relevant history; a rewound or discontinuous ref reads False (inconclusive)."""
    from coordinator_core.ops.ceremony import git_native

    try:
        result = git_native._git(["merge-base", "--is-ancestor", base, "HEAD"], cwd=root, timeout=30)
    except Exception:
        return False
    return result.returncode == 0


def retry_gate(
    verdict: Union[dict, str, None], worker_ended: bool, retry_command: Optional[str]
) -> dict:
    """The `retry` dict of the verdict contract. Fails closed: eligible only for a `not_committed`
    verdict whose worker has ended; otherwise `eligible` is False and `settles_on` names what would
    settle it (`worker_end` while the worker may still write, `attributable_commit` when git cannot
    attribute)."""
    v = verdict if isinstance(verdict, dict) else {"verdict": verdict}
    kind = v.get("verdict")
    if kind == "committed":
        return {"eligible": False, "reason": "already committed"}
    settles = [s for s in (v.get("settles_on") or []) if s != "worker_end"]
    if kind == "not_committed":
        if v.get("committed_shas"):
            return {"eligible": False, "reason": "earlier groups already landed", "settles_on": []}
        if worker_ended and retry_command:
            base, aid = v.get("base"), v.get("attempt_id")
            gate = "worker ended; no commit" + (f" since {base}" if base else "")
            gate += f" carries Attempt-Id {aid}" if aid else " carries the expected blobs"
            return {"eligible": True, "command": retry_command, "gate": gate}
        settles = []
    elif not settles:
        settles = ["attributable_commit"]
    if not worker_ended:
        settles = ["worker_end", *settles]
    return {"eligible": False, "settles_on": settles}
