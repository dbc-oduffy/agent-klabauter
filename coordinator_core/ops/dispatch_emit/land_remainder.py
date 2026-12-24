"""``dispatch.land_verified_remainder``: resume a halted run at its commit step and commit its verified
remainder under the run's id.

Order: refuse a run that is not halted, check the run token (only checked, never spent, as
``land_run_halt`` does), refuse requested paths outside the run's declared writes, verify the on-disk
bytes (import closure inline, retest from the detached child), then commit through
``git.commit.commit_paths`` with ``Run-Id:`` and ``Lands-Chunks:`` trailers. Declared dirty paths the
commit leaves out are named in the reply's ``omitted``.
"""

from __future__ import annotations

import json
import logging
from functools import partial
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op
from coordinator_core.ops.dispatch_emit import land_remainder_contract as contract
from coordinator_core.ops.dispatch_emit import land_remainder_verify as verify
from coordinator_core.ops.dispatch_emit import land_remainder_writeset as writeset


_LOG = logging.getLogger(__name__)


def _reply(**extra: object) -> dict:
    return {
        "landed": False, "sha": None, "refused": None, "omitted": [], "closure_open": [], "retest": None,
        "snapshot_id": None, "diverged": [], "reattributed": [], **extra,
    }


def _refusal(code: str, error: str, **extra: object) -> dict:
    return _reply(refused=code, error=error, **extra)


def _halted_record(root: Path, run_id: str) -> Optional[dict]:
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        data = json.loads((record_dir(root, run_id) / "halted.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("halted") else None


def _landed_chunks(root: Path, run_id: str, committed: set, omitted: set) -> list[str]:
    """Spine row ids with a committed declared path and no declared path left out of the commit."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.pathspec import _declared_paths
    from coordinator_core.ops.dispatch_emit.run_write_set import _plan_rel, _sizing_rel
    from coordinator_core.ops.dispatch_emit.spine_read import read_spine

    run_dir = record_dir(root, run_id)
    plan_rel = _plan_rel(root, writeset.manifest(run_dir), _sizing_rel(run_dir))
    if not plan_rel:
        return []
    out: list[str] = []
    for row in read_spine(root / plan_rel):
        declared = {p.replace("\\", "/") for p in _declared_paths(row)}
        if declared & committed and not declared & omitted:
            out.append(row.id)
    return sorted(out)


def _message(run_id: str, chunks: list[str], deleted: list[str]) -> str:
    lines = [f"warp: land verified remainder of {run_id}", "", f"Run-Id: {run_id}"]
    if chunks:
        lines.append("Lands-Chunks: " + ", ".join(chunks))
    if deleted:
        lines.append("Removes: " + ", ".join(deleted))
    return "\n".join(lines)


def _release_landed_claims(root: Path, landed: list[str]) -> None:
    """Release the resolved session's touch claims on the landed paths; a failure retains them."""
    from coordinator_core.session import core as session_core
    from coordinator_core.session import scope as session_scope

    try:
        sid = session_core.resolve_session_id(str(root))
    except Exception:
        return
    session_scope.release_committed_claims_or_retain(root, landed, sid, "land_remainder")


def _freeze(root: Path, run_id: str, params: dict) -> dict:
    """``freeze`` mode: record the blobs of ``paths`` (hashed from the worktree) or of ``frozen_blobs`` and
    reply ``snapshot_id``. Every frozen path must be in the run's write set."""
    from coordinator_core.git.commit import CommitRefused
    from coordinator_core.ops.dispatch_emit import land_remainder_snapshot as snapshot

    given = params.get("frozen_blobs")
    requested = params.get("paths")
    blob_map: Optional[dict[str, str]] = None
    path_list: Optional[list[str]] = None
    external: Optional[str] = None
    if isinstance(given, dict) and given:
        blob_map = {str(p): str(sha) for p, sha in given.items()}
        names = list(blob_map)
        external = params.get("snapshot_id")
    elif isinstance(requested, list) and requested:
        if params.get("snapshot_id") is not None:
            return _refusal("freeze-failed", "params.snapshot_id is accepted only with params.frozen_blobs")
        path_list = [str(p) for p in requested]
        names = path_list
    else:
        return _refusal("freeze-empty", "freeze needs params.paths or params.frozen_blobs")
    try:
        outside = writeset.refuse_out_of_write_set(root, run_id, names)
    except ValueError as exc:
        return _refusal("no-write-set", str(exc))
    if outside:
        return _refusal(
            contract.REFUSED_OUT_OF_WRITE_SET, "paths outside the run's declared writes: " + ", ".join(outside),
            out_of_write_set=outside,
        )
    try:
        sid = snapshot.freeze(root, run_id, blob_map if blob_map is not None else path_list or [], snapshot_id=external)
    except (ValueError, CommitRefused) as exc:
        return _refusal("freeze-failed", str(exc))
    return _reply(snapshot_id=sid)


def _land_snapshot(root: Path, run_id: str, params: dict) -> dict:
    """``snapshot_id`` mode: land the frozen blobs by sha, never the worktree bytes."""
    from coordinator_core.git.commit import CommitRefused, NothingToCommit, commit_paths
    from coordinator_core.git.git_dir import resolve_git_common_dir
    from coordinator_core.git.git_objects import read_object_header
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import land_remainder_snapshot as snapshot

    sid = params["snapshot_id"]
    holder = params.get("snapshot_run_id") or run_id
    if not isinstance(holder, str) or not safe_id(holder):
        return _refusal(contract.REFUSED_SNAPSHOT_UNKNOWN, f"params.snapshot_run_id {holder!r} is not a single safe path segment")
    try:
        record = snapshot.load(root, holder, sid)
    except ValueError:
        record = None
    if record is None:
        return _refusal(contract.REFUSED_SNAPSHOT_UNKNOWN, f"no frozen snapshot {sid!r} under run {holder!r}")
    blobs = dict(record["blobs"])
    try:
        outside = writeset.refuse_out_of_write_set(root, run_id, list(blobs))
    except ValueError as exc:
        return _refusal("no-write-set", str(exc))
    if outside:
        return _refusal(
            contract.REFUSED_OUT_OF_WRITE_SET, "paths outside the run's declared writes: " + ", ".join(outside),
            out_of_write_set=outside, snapshot_id=sid,
        )
    differs = snapshot.diverged(root, record)
    if differs and not params.get("take_frozen"):
        return _refusal(
            contract.REFUSED_WORKTREE_DIVERGES,
            "worktree bytes differ from the frozen blobs: " + ", ".join(differs) + "; pass take_frozen to land the frozen blobs",
            diverged=differs, snapshot_id=sid,
        )
    paths = sorted(blobs)
    common = resolve_git_common_dir(root)
    absent = [p for p in paths if read_object_header(common, blobs[p]) is None]
    if absent:
        return _refusal(
            "commit-refused", "frozen blobs absent from the object store: " + ", ".join(absent),
            diverged=differs, snapshot_id=sid,
        )
    from coordinator_core.git.git_objects import read_object

    landing = {p: found[1] for p in paths if (found := read_object(common, blobs[p])) is not None}
    by_claim: set = set()
    unrecorded = _unrecorded(
        root, run_id, paths, landing, {"snapshot_id": sid, "snapshot_run_id": holder}, by_claim=by_claim,
    )
    if unrecorded:
        from coordinator_core.ops.dispatch_emit.write_proof import NO_RECORD_OF_A_WRITE

        return _refusal(NO_RECORD_OF_A_WRITE, f"landing refused: {unrecorded}", diverged=differs, snapshot_id=sid)
    verdict = verify.verify_remainder(root, run_id, [], blobs=blobs)
    if verdict.get("refused"):
        return _reply(
            refused=verdict["refused"], closure_open=verdict.get("closure_open") or [], retest=verdict.get("retest"),
            diverged=differs, snapshot_id=sid,
        )
    chunks = _landed_chunks(root, run_id, set(paths), set())
    try:
        outcome = commit_paths(root, paths, _message(run_id, chunks, []), supplied_blobs=blobs)
    except NothingToCommit:
        return _reply(retest=verdict.get("retest"), nothing_to_commit=True, diverged=differs, snapshot_id=sid)
    except CommitRefused as exc:
        return _refusal("commit-refused", str(exc), retest=verdict.get("retest"), diverged=differs, snapshot_id=sid)
    moved: list[str] = []
    if holder != run_id:
        try:
            moved = list(snapshot.reattribute(root, record, run_id).get("reattributed_from", []))
        except OSError as exc:
            _LOG.warning("frozen snapshot %s landed as %s but was not reattributed to %s: %s", sid, outcome.sha, run_id, exc)
    _release_landed_claims(root, paths)
    return _reply(
        landed=True, sha=outcome.sha, retest=verdict.get("retest"), paths=paths, landed_chunks=chunks,
        diverged=differs, snapshot_id=sid, reattributed=moved, **_overlaps(root, run_id, paths), **_claimed(by_claim),
    )


def _overlaps(root: Path, run_id: str, paths: list[str]) -> dict:
    from coordinator_core.ops.dispatch_emit import hand_edit_record

    out: dict = {}
    hand_edit_record.add_note(out, "shell_overlaps", lambda: hand_edit_record.overlap_notes(root, run_id, paths))
    return out


def _claimed(by_claim: set) -> dict:
    return {"landed_by_claim": sorted(by_claim)} if by_claim else {}


def _unrecorded(root: Path, run_id: str, paths: list[str], landing: Optional[dict] = None, snapshot: Optional[dict] = None, *, by_claim: set) -> str:
    """The refusal text when no record shows the run wrote the bytes of a path (``landing``, else the worktree's), or
    deleted it; '' when all are its own. ``by_claim`` (out-param) receives the paths a CLI write claim proves."""
    from coordinator_core.ops.dispatch_emit import write_proof
    from coordinator_core.ops.dispatch_emit.refire_own_delta_union import own_delta_union

    union = own_delta_union(root, run_id)
    left = write_proof.unproven(root, run_id, paths, union, whole=True, landing=landing, by_claim=by_claim)
    return write_proof.remedy(root, run_id, left, union, landing=landing, snapshot=snapshot) if left else ""


def land(root: Path, params: dict) -> dict:
    """Run the lane against worktree ``root``; the reply carries ``contract.REPLY_KEYS``."""
    from coordinator_core.ops._path_guard import safe_id

    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _refusal("run-id-unsafe", f"params.run_id {run_id!r} is not a single safe path segment")
    halted = _halted_record(root, run_id)
    if halted is None:
        return _refusal(contract.REFUSED_NOT_HALTED, f"run {run_id!r} has no halt record; the lane resumes a halted run only")
    token = params.get("run_token")
    if token is not None:
        from coordinator_core.ops.dispatch_emit import run_token

        if not run_token.admits(root, run_id, token, params.get("script_path")):
            return _refusal("run-token", "params.run_token does not match a live, unspent token for params.run_id and this script")

    if params.get("freeze"):
        return _freeze(root, run_id, params)
    if params.get("snapshot_id") is not None:
        return _land_snapshot(root, run_id, params)

    requested = params.get("paths")
    try:
        if isinstance(requested, list) and requested:
            outside = writeset.refuse_out_of_write_set(root, run_id, [str(p) for p in requested])
            if outside:
                return _refusal(
                    contract.REFUSED_OUT_OF_WRITE_SET,
                    "paths outside the run's declared writes: " + ", ".join(outside),
                    out_of_write_set=outside,
                )
        to_stage, omitted = writeset.dirty_declared(root, run_id)
    except ValueError as exc:
        return _refusal("no-write-set", str(exc))
    except writeset.DirtyWriteSetError as exc:
        return _refusal("dirty-check-failed", str(exc))
    if isinstance(requested, list) and requested:
        wanted = {str(p).replace("\\", "/") for p in requested}
        omitted = omitted + [(p, "not-requested") for p in to_stage if p not in wanted]
        to_stage = [p for p in to_stage if p in wanted]
    omitted_reply = [{"path": p, "reason": r} for p, r in omitted]
    if not to_stage:
        return _reply(omitted=omitted_reply, nothing_to_commit=True)

    by_claim: set = set()
    unrecorded = _unrecorded(root, run_id, to_stage, by_claim=by_claim)
    if unrecorded:
        from coordinator_core.ops.dispatch_emit.write_proof import NO_RECORD_OF_A_WRITE

        return _refusal(NO_RECORD_OF_A_WRITE, f"landing refused: {unrecorded}", omitted=omitted_reply)
    verdict = verify.verify_remainder(root, run_id, to_stage)
    if verdict.get("refused"):
        return _reply(
            refused=verdict["refused"], omitted=omitted_reply,
            closure_open=verdict.get("closure_open") or [], retest=verdict.get("retest"),
        )

    paths = [p for p in to_stage if (root / p).is_file()]
    deleted = [p for p in to_stage if p not in set(paths)]
    chunks = _landed_chunks(root, run_id, set(to_stage), {p for p, _ in omitted})
    from coordinator_core.git.commit import (
        CommitRefused,
        NothingToCommit,
        commit_paths,
        hash_worktree_blobs_via_spawn,
    )

    try:
        outcome = commit_paths(
            root, paths, _message(run_id, chunks, deleted), deleted_paths=deleted, declared_reverts=deleted,
            blob_fallback=partial(hash_worktree_blobs_via_spawn, cwd=root),
        )
    except NothingToCommit:
        return _reply(omitted=omitted_reply, retest=verdict.get("retest"), nothing_to_commit=True)
    except CommitRefused as exc:
        return _refusal("commit-refused", str(exc), omitted=omitted_reply, retest=verdict.get("retest"))
    _release_landed_claims(root, paths + deleted)
    return _reply(
        landed=True, sha=outcome.sha, omitted=omitted_reply, retest=verdict.get("retest"),
        paths=sorted(paths + deleted), landed_chunks=chunks, **_overlaps(root, run_id, paths + deleted),
        **_claimed(by_claim),
    )


@register_op("dispatch.land_verified_remainder")
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """Land a halted run's verified remainder: params ``run_id`` (required), optional ``paths``,
    ``run_token`` and ``script_path``; reply keys are ``land_remainder_contract.REPLY_KEYS``."""
    if repo_root is None:
        return _refusal("no-repo-root", f"{contract.OP_NAME} requires a common_dir-keyed dispatch; repo_root was not supplied")
    from coordinator_core.git.call_io_scope import call_io_scope
    from coordinator_core.lifecycle import main_worktree_root

    with call_io_scope():
        return land(main_worktree_root(repo_root), params)
