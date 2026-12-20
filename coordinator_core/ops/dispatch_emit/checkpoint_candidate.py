"""``dispatch.checkpoint_candidate``: lands one run's row candidate (a commit from a retained isolated checkout) as a checkpoint.

Params: ``run_id`` or ``session_id`` (the owning live run; a session resolves through
``checkpoint_hunks.checkpoint_run_id``), ``plan_path``, ``rows`` (row ids of that plan), ``candidate`` (40-hex commit in
the common object store) and ``receipt`` (a readable file naming the candidate sha or the blob of a candidate path).
The candidate's diff against its first parent, limited to the named rows' declared ``writes``, is the only content
that lands: per path a blob of HEAD plus those hunks, committed through ``ceremony.commit_v2`` as ``supplied_blobs``
under a ``Checkpoint-Plan:`` message, so ``checkpoint_guard.checkpoint_refusal`` still applies. Every other row's
worktree hunk stays in place; a candidate hunk that overlaps a different worktree hunk refuses naming it, and any
refused path refuses the whole call (a row lands whole or not at all). Row ownership is read from the plan's ``writes``; this op never assigns
hunks to rows. Reply: ``{ok, commit, rows, paths, receipt}`` or ``{ok: false, error}``.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
from pathlib import Path
from typing import Generator, Optional

from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root

OP_NAME = "dispatch.checkpoint_candidate"

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX_TOKEN_RE = re.compile(r"[0-9a-fA-F]{7,64}")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_RECEIPT_MAX_BYTES = 1024 * 1024

_VOUCHED: "contextvars.ContextVar[frozenset]" = contextvars.ContextVar("checkpoint_candidate_vouched", default=frozenset())


def vouched_paths() -> frozenset:
    """The paths whose supplied blob this op built from a candidate commit, set only for the duration of its
    in-process ``commit_v2`` call; ``commit_v2``'s checkpoint phase does not re-attribute them against the worktree."""
    return _VOUCHED.get()


@contextlib.contextmanager
def _vouching(paths: frozenset) -> Generator[None, None, None]:
    token = _VOUCHED.set(paths)
    try:
        yield
    finally:
        _VOUCHED.reset(token)


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


def _norm(path: str) -> str:
    return str(path).replace("\\", "/")


def _plan_rel(root: Path, plan_path: str) -> Optional[str]:
    """*plan_path* as a root-relative forward-slash path of an existing file; ``None`` when it names none."""
    p = Path(plan_path)
    try:
        rel = p.resolve().relative_to(root.resolve()).as_posix() if p.is_absolute() else _norm(plan_path)
    except ValueError:
        return None
    return rel if (root / rel).is_file() else None


def _candidates(live: list) -> str:
    return "candidate runs: " + (", ".join(str(r.get("run_id")) for r in live[:10]) or "none")


def _resolve_run(root: Path, params: dict, plan_rel: str) -> tuple[Optional[dict], Optional[str]]:
    """``(live run record, None)`` of the one live run that works *plan_rel* and that the params name, else
    ``(None, refusal)``. A ``run_id`` and a ``session_id`` naming different runs refuse."""
    from coordinator_core.git import checkpoint_hunks
    from coordinator_core.git.checkpoint_guard import checkpoint_plan_matches
    from coordinator_core.ops.dispatch_emit import run_token

    run_id, session_id = params.get("run_id"), params.get("session_id")
    if run_id is None and session_id is None:
        return None, f"{OP_NAME} requires run_id or session_id naming the owning run"
    for name, value in (("run_id", run_id), ("session_id", session_id)):
        if value is not None and not (isinstance(value, str) and value.strip()):
            return None, f"{OP_NAME} {name} must be a non-empty string"
    probe = f"checkpoint(wave 0): 1 row — x\n\nCheckpoint-Plan: {plan_rel}\n"
    if session_id is not None:
        resolution = checkpoint_hunks.resolve_checkpoint_run(root, probe, session_id)
        resolved = resolution.run_id
        if resolved is None:
            return None, (f"{OP_NAME}: no single live run of session {session_id} works plan {plan_rel}"
                          f" ({resolution.reason})")
        if run_id is not None and run_id != resolved:
            return None, f"{OP_NAME}: run {run_id} is not the live run {resolved} of session {session_id}; foreign run"
        run_id = resolved
    live = list(run_token.live_records(root))
    record = next((r for r in live if r.get("run_id") == run_id), None)
    if record is None:
        return None, (f"{OP_NAME}: unknown run {run_id}: no live run record names it"
                      f" ({_candidates(live)})")
    own = checkpoint_hunks._record_plan(root, record)
    if not own or not checkpoint_plan_matches(plan_rel, own):
        return None, (f"{OP_NAME}: run {run_id} works plan {own or 'unknown'}, not {plan_rel}; foreign run"
                      f" ({_candidates(live)})")
    return record, None


def _row_writes(root: Path, plan_rel: str, rows: list) -> tuple[dict, Optional[str]]:
    """``({row id: [declared writes]}, None)`` for *rows* read from the plan spine, else ``({}, refusal)``."""
    from coordinator_core.ops.dispatch_emit.spine_read import load_rows_memo

    try:
        spine = getattr(load_rows_memo((root / plan_rel).read_text(encoding="utf-8")), "rows", None) or []
    except (OSError, ValueError) as exc:
        return {}, f"{OP_NAME}: plan {plan_rel} unreadable ({exc})"
    declared = {str(r.get("id")): r.get("writes") for r in spine if isinstance(r, dict)}
    missing = [r for r in rows if r not in declared]
    if missing:
        return {}, f"{OP_NAME}: plan {plan_rel} has no row {', '.join(missing)}"
    out: dict = {}
    for row in rows:
        writes = declared[row]
        out[row] = [_norm(w) for w in writes if isinstance(w, str)] if isinstance(writes, list) else []
    empty = [r for r, w in out.items() if not w]
    if empty:
        return {}, f"{OP_NAME}: row {', '.join(empty)} declares no writes to land"
    return out, None


def _receipt_names(receipt: str, root: Path, candidate: str, blobs: list) -> tuple[bool, Optional[str]]:
    """``(True, None)`` when the receipt file names *candidate* or one of *blobs* by a 7+ hex prefix."""
    p = Path(receipt)
    path = p if p.is_absolute() else root / p
    try:
        if not path.is_file() or path.stat().st_size > _RECEIPT_MAX_BYTES:
            return False, f"{OP_NAME}: receipt {receipt} is not a readable file under {_RECEIPT_MAX_BYTES} bytes"
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return False, f"{OP_NAME}: receipt {receipt} unreadable ({exc})"
    tokens = {t.lower() for t in _HEX_TOKEN_RE.findall(text)}
    named = [candidate, *blobs]
    if any(full.startswith(tok) or tok.startswith(full) for full in named for tok in tokens):
        return True, None
    return False, f"{OP_NAME}: receipt {receipt} names neither candidate {candidate[:12]} nor any of its blobs"


def _lines(data: bytes) -> list:
    return data.splitlines(keepends=True)


def _blob_bytes(common: Path, sha: str) -> Optional[bytes]:
    from coordinator_core.git import git_objects

    got = git_objects.read_object(common, sha)
    return got[1] if got is not None and got[0] == "blob" else None


def _land_blob(
    common: Path, path: str, par: object, cand: str, head: Optional[str],
) -> tuple[Optional[str], list, Optional[str]]:
    """``(blob sha, hunks in HEAD coordinates, None)`` of HEAD plus the candidate hunks of *path*, else
    ``(None, [], reason)``. HEAD equal to the candidate's parent takes the candidate blob as it is; a HEAD that moved
    takes the candidate hunks shifted past the HEAD hunks, refusing where they overlap."""
    from coordinator_core.git import git_objects
    from coordinator_core.git.rollback_check import ABSENT
    from coordinator_core.ops.dispatch_emit import own_hunk_stage

    cand_bytes = _blob_bytes(common, cand)
    if cand_bytes is None:
        return None, [], f"{path}: candidate blob {cand} unreadable"
    if par is ABSENT:
        if head is None:
            return cand, [], None
        return (cand, [], None) if head == cand else (None, [], f"{path}: new in the candidate but present in HEAD with other content")
    if head is None:
        return None, [], f"{path}: tracked in the candidate's parent but absent from HEAD"
    if head == par:
        hunks = own_hunk_stage._hunks_of(path, _lines(_blob_bytes(common, str(par)) or b""), _lines(cand_bytes))
        return cand, hunks, None
    base_bytes, head_bytes = _blob_bytes(common, str(par)), _blob_bytes(common, head)
    if base_bytes is None or head_bytes is None:
        return None, [], f"{path}: parent or HEAD blob unreadable"
    base_lines, cand_lines, head_lines = _lines(base_bytes), _lines(cand_bytes), _lines(head_bytes)
    theirs = own_hunk_stage._hunks_of(path, base_lines, cand_lines)
    moved = own_hunk_stage._hunks_of(path, base_lines, head_lines)
    shifted = []
    for h in theirs:
        clash = next((m for m in moved if m.overlaps(h)), None)
        if clash is not None:
            return None, [], f"{path}: candidate lines {h.old_start}-{h.old_start + max(h.old_len, 1) - 1} overlap a change HEAD already carries"
        shift = sum(m.new_len - m.old_len for m in moved if m.span()[1] < h.span()[0])
        shifted.append(type(h)(path, h.old_start + shift, h.old_len, h.new_start, h.new_len))
    data = own_hunk_stage.splice_hunks(
        path, head_lines, cand_lines, [(h.old_start, h.old_len, h.new_start, h.new_len) for h in shifted]
    )
    return git_objects.write_object(common, b"blob", data), shifted, None


def _worktree_conflicts(root: Path, common: Path, landed: dict) -> list:
    """Refusal lines for each candidate hunk (HEAD coordinates) that overlaps a different hunk of the worktree.
    A worktree hunk with the same range and the same new lines is the candidate's own and is no conflict."""
    from coordinator_core.git import git_objects
    from coordinator_core.ops.dispatch_emit import own_hunk_stage

    out: list = []
    diffs, _unreadable = own_hunk_stage.read_diff_each(root, list(landed))
    for path, (blob, hunks) in landed.items():
        diff = diffs.get(path)
        if diff is None or not hunks:
            continue
        got = git_objects.read_object(common, blob)
        cand_lines = _lines(got[1]) if got is not None else []
        try:
            wt_lines = own_hunk_stage._worktree_lines(root, path)
        except own_hunk_stage.OwnHunkRefused:
            wt_lines = []
        for h in hunks:
            for w in diff.hunks:
                if not h.overlaps(w):
                    continue
                same = (
                    (h.old_start, h.old_len, h.new_len) == (w.old_start, w.old_len, w.new_len)
                    and cand_lines[h.new_start - 1 : h.new_start - 1 + h.new_len]
                    == wt_lines[w.new_start - 1 : w.new_start - 1 + w.new_len]
                )
                if not same:
                    out.append(
                        f"{path}: candidate lines {h.old_start}-{h.old_start + max(h.old_len, 1) - 1} overlap worktree "
                        f"lines {w.new_start}-{w.new_start + max(w.new_len, 1) - 1} (a hunk outside the candidate)"
                    )
    return out


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.checkpoint_candidate": land the named rows' candidate hunks from a retained commit as one checkpoint."""
    from coordinator_core.git.commit_walk import commit_meta
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.git.rollback_check import ABSENT, _blob_at_commit

    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    params = params if isinstance(params, dict) else {}
    plan_path, rows, candidate, receipt = (params.get(k) for k in ("plan_path", "rows", "candidate", "receipt"))
    if not isinstance(plan_path, str) or not plan_path.strip():
        return _refuse(f"{OP_NAME} requires a string plan_path")
    if not (isinstance(rows, list) and rows and all(isinstance(r, str) and r.strip() for r in rows)):
        return _refuse(f"{OP_NAME} requires rows: a non-empty list of row id strings")
    rows = list(dict.fromkeys(r.strip() for r in rows))
    root = main_worktree_root(Path(repo_root))
    named_run = params.get("run_id")
    if isinstance(named_run, str) and named_run.strip():
        from coordinator_core.ops.dispatch_emit import run_token

        live_runs = list(run_token.live_records(root))
        if not any(r.get("run_id") == named_run for r in live_runs):
            return _refuse(f"{OP_NAME}: unknown run {named_run}: no live run record names it"
                           f" ({_candidates(live_runs)})")
    plan_rel = _plan_rel(root, plan_path)
    if plan_rel is None:
        return _refuse(f"{OP_NAME} needs plan_path to name an existing plan file under the repo: {plan_path}")
    record, refusal = _resolve_run(root, params, plan_rel)
    if record is None:
        return _refuse(refusal or f"{OP_NAME}: run unresolved")
    if not (isinstance(candidate, str) and _SHA_RE.match(candidate)):
        return _refuse(f"{OP_NAME} requires candidate: a 40-hex commit sha")
    if not isinstance(receipt, str) or not receipt.strip():
        return _refuse(f"{OP_NAME} requires a receipt path")
    common = resolve_git_common_dir(root)
    meta = commit_meta(common, candidate)
    parents = (meta or {}).get("parents") or []
    if meta is None or not parents:
        return _refuse(f"{OP_NAME}: candidate {candidate[:12]} is not a non-root commit in the common object store")
    parent = parents[0]
    writes, refusal = _row_writes(root, plan_rel, rows)
    if refusal:
        return _refuse(refusal)
    paths = list(dict.fromkeys(w for row in rows for w in writes[row]))
    changed: dict = {}
    for path in paths:
        cand, par = _blob_at_commit(common, candidate, path), _blob_at_commit(common, parent, path)
        if cand is None or par is None:
            return _refuse(f"{OP_NAME}: {path} unreadable in candidate {candidate[:12]} or its parent")
        if cand is ABSENT:
            if par is not ABSENT:
                return _refuse(f"{OP_NAME}: {path} is deleted by the candidate; a deletion is not landed by this op")
            continue
        if cand != par:
            changed[path] = (cand, par)
    if not changed:
        return _refuse(f"{OP_NAME}: candidate {candidate[:12]} changes none of rows {', '.join(rows)}' declared writes")
    named, refusal = _receipt_names(receipt, root, candidate, [c for c, _p in changed.values()])
    if not named:
        return _refuse(refusal or f"{OP_NAME}: receipt names nothing of the candidate")
    in_head = head_blobs(root, list(changed))
    blobs: dict = {}
    landed: dict = {}
    refused: list = []
    for path, (cand, par) in changed.items():
        entry = in_head.get(path)
        blob, hunks, why = _land_blob(common, path, par, cand, entry[1] if entry else None)
        if blob is None:
            refused.append(why or f"{path}: not landable")
            continue
        if entry is not None and entry[1] == blob:
            continue
        blobs[path] = blob
        landed[path] = (blob, hunks)
    refused += _worktree_conflicts(root, common, {p: v for p, v in landed.items() if v[1]})
    if refused:
        return _refuse(f"{OP_NAME}: rows {', '.join(rows)} land whole or not at all; refused: " + "; ".join(refused))
    if not blobs:
        return _refuse(f"{OP_NAME}: HEAD already carries the candidate's content for rows {', '.join(rows)}")
    message = (
        f"checkpoint(wave 0): {len(rows)} row{'s' if len(rows) != 1 else ''} — {', '.join(rows)}\n\n"
        f"Checkpoint-Plan: {plan_rel}\nCheckpoint-Base: {parent}\nCheckpoint-Run-Id: {record['run_id']}\n"
        f"Checkpoint-Candidate: {candidate}\n"
    )
    commit_params: dict = {"paths": sorted(blobs), "message": message, "supplied_blobs": blobs}
    sid = record.get("session_id")
    if isinstance(sid, str) and _UUID_RE.match(sid):
        commit_params["session_id"] = sid
    from coordinator_core.ops.ceremony import commit_v2

    with _vouching(frozenset(blobs)):
        result = commit_v2._handler(commit_params, repo_root=common)
    if not isinstance(result, dict) or not result.get("committed"):
        return _refuse(f"{OP_NAME}: commit_v2 refused: {(result or {}).get('error', 'no result')}")
    return {
        "ok": True, "commit": result.get("sha"), "rows": rows, "paths": sorted(blobs), "receipt": receipt,
        "run_id": record["run_id"],
    }
