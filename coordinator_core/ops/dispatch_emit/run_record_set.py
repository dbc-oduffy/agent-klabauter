"""What a run owes the tree: its run-dir files and declared record writes that are untracked or dirty."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, NamedTuple, Optional

from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit import process_artifact_policy
from coordinator_core.ops.dispatch_emit import run_artifacts
from coordinator_core.ops.dispatch_emit.run_artifacts import is_run_state, outcome_locate
from coordinator_core.ops.state_commit_policy import is_cross_box_record, state_blob_violations
from coordinator_core.ops.dispatch_emit.run_write_set import (
    _json_object,
    _norm,
    _plan_row_writes,
    _sizing_rel,
    _split_peer_held,
    run_write_set_full,
)

_SCRATCH_PREFIX = "scratch/"
_RECORD_ROOTS = ("state/", "docs/")
_ARTIFACT_CLASSES = (
    "sizing", "baton", "plan", "evidence-sidecar", "seam-sidecar", "slice-sizing", "handoff", "delivery-note",
)


def run_artifact_paths(root: Path, run_id: str) -> list:
    """Repo-relative record files the run's own record graph names outside the run dir, its outcome included."""
    found = run_artifacts.candidate_paths(Path(root), run_id)
    named = [p for cls in _ARTIFACT_CLASSES for p in found.by_class.get(cls, ())]
    outcome = outcome_locate(Path(root), run_id)
    return list(dict.fromkeys([*named, *([outcome] if (Path(root) / outcome).is_file() else [])]))


def split_oversize(root: Path, paths: list) -> tuple:
    """`(landable, oversize)`: `paths` minus `state/` files the blob gate would refuse for size; each oversize
    one is added to the repo's local exclude so it does not read as untracked dirt."""
    from coordinator_core.git.run import run_git

    def read(rel: str) -> Optional[bytes]:
        try:
            return (Path(root) / rel).read_bytes()
        except OSError:
            return None

    def head_size(rel: str) -> Optional[int]:
        proc = run_git(["-C", str(root), "cat-file", "-s", f"HEAD:{rel}"])
        return int(proc.stdout.strip()) if proc.returncode == 0 else None

    refused = state_blob_violations(paths, read, head_size=head_size)
    oversize = [line.rpartition(": ")[0] for line in refused if " bytes > " in line]
    if not oversize:
        return list(paths), []
    process_artifact_policy.exclude_locally(root, oversize)
    return [p for p in paths if p not in set(oversize)], sorted(oversize)


class RunRecordSet(NamedTuple):
    """untracked (land whole), dirty_tracked (land own hunks), product (never a record), withheld (unprinted untracked record writes), incomplete (the run-dir listing hit its cap: the remainder is left for a retry)."""

    untracked: tuple
    dirty_tracked: tuple
    product: tuple
    withheld: tuple
    incomplete: bool = False


RUN_DIR_MAX_DEPTH = 6
RUN_DIR_MAX_FILES = 5000


def _run_dir_listing(root: Path, run_id: str) -> tuple:
    """`(files, truncated)`: repo-relative files under the run dir, symlinks skipped, depth capped at `RUN_DIR_MAX_DEPTH`, count at `RUN_DIR_MAX_FILES`."""
    out: list = []
    truncated = False
    pending = [(f"{RECORD_DIR_ROOT}/{run_id}", 0)]
    while pending:
        if len(out) >= RUN_DIR_MAX_FILES:
            truncated = True
            break
        rel_dir, depth = pending.pop()
        try:
            with os.scandir(root / rel_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for entry in entries:
            rel = f"{rel_dir}/{entry.name}"
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < RUN_DIR_MAX_DEPTH:
                        pending.append((rel, depth + 1))
                    else:
                        truncated = True
                elif entry.is_file(follow_symlinks=False):
                    out.append(rel)
            except OSError:
                continue
    if len(out) > RUN_DIR_MAX_FILES:
        truncated = True
    return sorted(out[:RUN_DIR_MAX_FILES]), truncated


def run_dir_files(root: Path, run_id: str) -> list:
    """Repo-relative files under the run dir: symlinks skipped, depth capped at `RUN_DIR_MAX_DEPTH`, count at `RUN_DIR_MAX_FILES`."""
    return _run_dir_listing(root, run_id)[0]


def _norm_paths(paths: object) -> set:
    return {n for n in (_norm(p) for p in paths if isinstance(p, str)) if n and n != "."}


def _product_paths(root: Path, run_id: str) -> list:
    base = record_dir(root, run_id)
    manifest = _json_object(base / "manifest.json")
    if manifest is None:
        return []
    credited, em = _plan_row_writes(root, base, manifest, _sizing_rel(base), with_em=True)
    return [n for n in (_norm(p) for p in (*credited, *em)) if n and n != "." and not n.startswith(_SCRATCH_PREFIX)]


def _commit_request_paths(root: Path, base: Path) -> set:
    """Paths the run's commit-request chunks declare; empty when the marker is unreadable."""
    from coordinator_core.ops.dispatch_emit.commit_request import parse_marker

    manifest = _json_object(base / "manifest.json")
    marker_rel = manifest.get("marker_path") if manifest else None
    if not isinstance(marker_rel, str) or not marker_rel:
        return set()
    try:
        marker = (root / marker_rel).resolve()
        marker.relative_to(Path(root).resolve())
        request = parse_marker(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    if request is None:
        return set()
    return _norm_paths(p for chunk in request.chunks for p in (*chunk.paths, *(chunk.declared or ())))


def _withheld_keys(base: Path) -> set:
    """Keys a run withheld for a reason other than `HALT_RECORD_ONLY`: a peer or the run itself holds them, so they are no record member."""
    from coordinator_core.ops.dispatch_emit import run_withhold
    from coordinator_core.ops.dispatch_emit.halted_run import halted_withheld
    from coordinator_core.ops.dispatch_emit.kept_work import HALT_RECORD_ONLY

    halted = {k: r for k, r in halted_withheld(base).items() if r != HALT_RECORD_ONLY}
    return _norm_paths([*halted, *run_withhold.read([base])])


def _check_ignore(root: Path, paths: list) -> list:
    from coordinator_core.git.run import run_git

    if not paths:
        return []
    proc = run_git(
        ["-C", str(root), "--no-optional-locks", "check-ignore", "-z", "--stdin"],
        binary=True,
        input=b"\0".join(p.encode("utf-8", "surrogateescape") for p in paths) + b"\0",
    )
    if proc.returncode not in (0, 1):
        return []
    hit = {raw.decode("utf-8", "surrogateescape") for raw in proc.stdout_bytes.split(b"\0") if raw}
    return [p for p in paths if p in hit]


def _differs_from_head(root: Path, paths: list) -> list:
    from coordinator_core.git.git_state import head_blobs
    from coordinator_core.ops.dispatch_emit.kept_work import blob_sha

    heads = head_blobs(root, paths)
    dirty: list = []
    for rel in paths:
        try:
            live = blob_sha((root / rel).read_bytes())
        except OSError:
            continue
        entry = heads.get(rel)
        if entry is None or entry[1] != live:
            dirty.append(rel)
    return dirty


def run_record_set(
    root: Path, run_id: str, *, ignored_among: Optional[Callable[[list], list]] = None
) -> RunRecordSet:
    """The run dir's cross-box files (`is_cross_box_record`) and the run's record writes' untracked and dirty paths, peer-held and ignored dropped; one index read, one batched check-ignore spawn only over untracked candidates (`ignored_among` replaces it).

    A record member is under the run dir, or under `state/` or `docs/` and not a withheld key (a `HALT_RECORD_ONLY` key still counts) and not declared by a plan row or commit-request chunk; every other declared path is `product`.
    """
    from coordinator_core.git.git_state import read_index_paths
    from coordinator_core.ops.dispatch_emit import run_write_prints

    root = Path(root)
    base = record_dir(root, run_id)
    ordered, held = run_write_set_full(root, run_id, "")
    plan_row_paths = [p for p in _product_paths(root, run_id) if p not in held]
    plan_rows = set(plan_row_paths)
    declared_product = plan_rows | _commit_request_paths(root, base)
    withheld_keys = _withheld_keys(base)
    listing, truncated = _run_dir_listing(root, run_id)
    run_dir = [p for p in listing if is_cross_box_record(p)]
    in_run_dir = set(run_dir)

    def local_store(p: str) -> bool:
        return is_run_state(p) and not is_cross_box_record(p)

    def is_record(p: str) -> bool:
        if p in in_run_dir:
            return True
        if p in withheld_keys or p in declared_product:
            return False
        return p.startswith(_RECORD_ROOTS)

    live = [p for p in ordered if p not in held and not local_store(p)]
    product = tuple(dict.fromkeys([*plan_row_paths, *(p for p in live if not is_record(p))]))
    records = [p for p in live if p not in plan_rows and is_record(p)]
    named_artifacts = [
        p for p in run_artifact_paths(root, run_id)
        if p not in held and p not in withheld_keys and p not in declared_product
    ]
    artifacts = set(_split_peer_held(root, named_artifacts, "", run_id)[0]) if named_artifacts else set()
    records += [p for p in named_artifacts if p in artifacts]
    candidates = [p for p in dict.fromkeys([*run_dir, *records]) if (root / p).is_file() and not (root / p).is_symlink()]

    tracked = read_index_paths(root)
    new = [p for p in candidates if p not in tracked]
    ignored = set((ignored_among or (lambda ps: _check_ignore(root, ps)))(new)) if new else set()
    new = [p for p in new if p not in ignored]
    named = {_norm(p) for p in (run_write_prints.read(root, run_id) or {})}
    admitted = in_run_dir | named | artifacts
    untracked = tuple(p for p in new if p in admitted)
    withheld = tuple(p for p in new if p not in admitted)
    dirty = tuple(_differs_from_head(root, [p for p in candidates if p in tracked]))
    return RunRecordSet(untracked=untracked, dirty_tracked=dirty, product=product, withheld=withheld, incomplete=truncated)


def commit_run_records(root: Path, run_ids: list, message: str) -> dict:
    """One `ceremony.commit_v2` commit over several ended runs: each run's untracked record members plus the dirty tracked files of its own run and evidence dirs; other dirty tracked paths stay. `{sha, paths}`, `{error, paths}`, or `{}` when nothing is owed or the repo hosts no coordinator state. Never raises."""
    paths: list = []
    try:
        if not process_artifact_policy.hosts_coordinator_state(root):
            return {}
        from coordinator_core.ops.dispatch_emit.halted_record_commit import _commit_v2_retrying_ref_cas

        for run_id in run_ids:
            owed = run_record_set(Path(root), run_id)
            own = (f"{RECORD_DIR_ROOT}/{run_id}/", outcome_locate(Path(root), run_id).rpartition("/")[0] + "/")
            paths += [*owed.untracked, *(p for p in owed.dirty_tracked if p.startswith(own))]
        paths, oversize = split_oversize(Path(root), list(dict.fromkeys(paths)))
        if not paths:
            return {"paths": [], "oversize": oversize} if oversize else {}
        params = {"paths": paths, "message": message, "carry_stopped_runs": False}
        landed = _commit_v2_retrying_ref_cas(Path(root), Path(root), params)
    except Exception as exc:  # noqa: BLE001 -- a record commit never fails its caller
        return {"error": f"{type(exc).__name__}: {exc}", "paths": sorted(paths)}
    if not isinstance(landed, dict) or not landed.get("committed"):
        why = (landed.get("error") or landed.get("refused")) if isinstance(landed, dict) else repr(landed)
        return {"error": str(why or "ceremony.commit_v2 committed nothing"), "paths": sorted(paths)}
    out: dict = {"sha": landed.get("process_sha") or landed.get("sha"), "paths": sorted(paths)}
    if oversize:
        out["oversize"] = oversize
    return out


def commit_run_record(root: Path, repo_root: Path, run_id: str, message: str = "") -> dict:
    """One `ceremony.commit_v2` named-path commit of the run's untracked and dirty record members: `{sha, paths}`, `{error, paths}`, or `{}` when nothing is owed or the repo hosts no coordinator state. A dirty tracked path under the run dir or its evidence dir lands whole (engine stamps such as `run-stage.json` carry no write print, and no peer edits them); any other dirty tracked path lands only the run's own hunks (a peer's stay dirty); a path wholly a peer's is named under `withheld`, one over the state blob limit under `oversize`. Never raises."""
    try:
        if not process_artifact_policy.hosts_coordinator_state(root):
            return {}
        from coordinator_core.git.checkpoint_hunks import checkpoint_own_blobs
        from coordinator_core.ops.dispatch_emit.halted_record_commit import _commit_v2_retrying_ref_cas

        owed = run_record_set(Path(root), run_id)
        if not (owed.untracked or owed.dirty_tracked):
            return {}
        subject = message or f"warp run {run_id}: record of the run dir and its record writes"
        own_prefixes = (f"{RECORD_DIR_ROOT}/{run_id}/", outcome_locate(Path(root), run_id).rpartition("/")[0] + "/")
        in_run_dir = [p for p in owed.dirty_tracked if p.startswith(own_prefixes)]
        blobs, held = checkpoint_own_blobs(
            Path(root), run_id, [p for p in owed.dirty_tracked if p not in set(in_run_dir)], subject
        )
        paths = [*owed.untracked, *in_run_dir, *(p for p in owed.dirty_tracked if p not in set(in_run_dir) and p not in set(held))]
        paths, oversize = split_oversize(Path(root), paths)
        if not paths:
            if oversize:
                return {"paths": [], "oversize": oversize, **({"withheld": sorted(held)} if held else {})}
            return {"error": "every owed record path holds a peer hunk", "paths": [], "withheld": sorted(held)}
        params: dict = {"paths": paths, "message": subject, "carry_stopped_runs": False}
        if blobs:
            params["supplied_blobs"] = blobs
        landed = _commit_v2_retrying_ref_cas(Path(root), Path(repo_root), params)
    except Exception as exc:  # noqa: BLE001 -- a record commit never fails its caller's terminal
        return {"error": f"{type(exc).__name__}: {exc}", "paths": []}
    if not isinstance(landed, dict) or not landed.get("committed"):
        why = (landed.get("error") or landed.get("refused")) if isinstance(landed, dict) else repr(landed)
        return {"error": str(why or "ceremony.commit_v2 committed nothing"), "paths": sorted(paths)}
    out: dict = {"sha": landed.get("process_sha") or landed.get("sha"), "paths": sorted(paths)}
    if held:
        out["withheld"] = sorted(held)
    if oversize:
        out["oversize"] = oversize
    if owed.incomplete:
        out["incomplete"] = True
    return out
