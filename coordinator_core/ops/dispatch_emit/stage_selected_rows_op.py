"""``dispatch.stage_selected_rows``: stage only the named rows of an approved plan under a run's lineage, with a write fence.

Params: ``{run_id, plan_path?, rows}``. One ``ask_stage.stage`` call with ``only_rows=rows`` (``ledger_resume`` when the run
has recorded revisions), then the sorted union of the staged rows' effective ``writes`` is stamped into the run's
``manifest.json`` under ``selected_rows_fence`` and ``run-stage.json`` records that the stage is a selected-rows stage.
Refuses a row id the spine lacks, a dependency outside ``rows`` that is not landed, and a plan whose ``status`` is not
approved, certified or executing. Reply: ``{ok, run_id, plan_path, rows, selected_rows_fence, manifest_path}`` or
``{ok: False, refusal}``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle import main_worktree_root
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import stage_ancestry
from coordinator_core.ops.dispatch_emit.ask_contract import stop_after_source
from coordinator_core.ops.dispatch_emit.selected_rows_contract import FENCE_KEY, OP_STAGE_SELECTED_ROWS

#: Receipt and reply key naming the explicit plan stop this stage superseded.
PLAN_STOP_KEY = "plan_stop_superseded"
APPROVED_STATUSES = frozenset({"approved", "certified", "executing"})
_STATUS = re.compile(r"^status:\s*['\"]?([A-Za-z_-]+)", re.MULTILINE)
_REVISION_FILES = ("revisions.jsonl", "notes.jsonl")


def _refuse(message: str, run_id: Optional[str] = None) -> dict:
    out: dict[str, Any] = {"ok": False, "refusal": message}
    if run_id is not None:
        out["run_id"] = run_id
    return out


def _plan_status(plan_text: str) -> Optional[str]:
    split = split_frontmatter(plan_text)
    match = _STATUS.search(split.fm_text) if split is not None else None
    return match.group(1).lower() if match else None


def _has_revisions(record: Path) -> bool:
    for name in _REVISION_FILES:
        try:
            if (record / name).stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _spine_refusal(plan_text: str, rows: list[str]) -> Optional[str]:
    """A refusal when a requested id is not a spine row, or a dependency outside `rows` is not landed; None otherwise."""
    from coordinator_core.ops.dispatch_emit.spine_read import NON_DISPATCHABLE_DISPOSITIONS, load_rows_memo

    loaded = load_rows_memo(plan_text)
    spine = {str(r.get("id")): r for r in loaded.rows if isinstance(r, dict) and r.get("id")}
    if not spine:
        return "the plan's task spine is absent or unreadable"
    unknown = sorted(set(rows) - set(spine))
    if unknown:
        return f"row id(s) not in the plan's spine: {unknown}"
    wanted = set(rows)
    for rid in rows:
        for edge in spine[rid].get("depends_on") or ():
            target = edge.get("chunk") if isinstance(edge, dict) else None
            if target is None or target in wanted:
                continue
            landed = target in spine and spine[target].get("disposition") in NON_DISPATCHABLE_DISPOSITIONS
            if not landed:
                return f"row {rid} depends_on {target!r}, which is outside the selected rows and not landed"
    return None


def _fence_of(manifest: dict) -> list[str]:
    paths: set[str] = set()
    for row in manifest.get("rows") or ():
        if not isinstance(row, dict):
            continue
        for w in row.get("writes") or ():
            if isinstance(w, str) and w.strip():
                paths.add(PurePosixPath(w.strip().replace("\\", "/")).as_posix())
    return sorted(paths)


def _stamp_run_stage(record: Path) -> None:
    path = record / "run-stage.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[FENCE_KEY] = True
    atomic_write_bytes(path, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def _write_receipt(root: Path, record: Path, plan_rel: str, launcher: dict, superseded: Optional[dict]) -> None:
    """Write the stage receipt vouching the fenced manifest; it lists exactly the selected rows and carries the launcher
    block (row set and fence) and the plan stop this stage superseded. The stop marker stays on disk."""
    from coordinator_core.ops.dispatch_emit import ask_stage, ask_stage_receipt, reply_sidecar

    manifest_path = record / ask_stage_receipt.MANIFEST_NAME
    handle, _ = reply_sidecar.handle_and_twin(root, manifest_path)
    digest = ask_stage_receipt.params_digest(
        {"run_id": launcher["run_id"], "plan_path": plan_rel, "only_rows": launcher["rows"], "op": OP_STAGE_SELECTED_ROWS}
    )
    ask_stage_receipt.write(record, digest, handle, ask_stage._spine_sha(root, plan_rel))
    receipt_path = record / ask_stage_receipt.RECEIPT_NAME
    data = json.loads(receipt_path.read_text(encoding="ascii"))
    data["rows"] = launcher["rows"]
    data[FENCE_KEY] = launcher[FENCE_KEY]
    data["launcher"] = launcher
    if superseded is not None:
        data[PLAN_STOP_KEY] = superseded
    atomic_write_bytes(receipt_path, (json.dumps(data, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii"), preserve_mode=False)


def stage_selected(root: Path, params: dict) -> dict:
    """The ``dispatch.stage_selected_rows`` reply for `params` over the main worktree `root`."""
    from coordinator_core.ops.dispatch_emit import ask_stage
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.dispatch_emit.stage_preview_op import _plan_rel

    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not safe_id(run_id):
        return _refuse("run_id must be a single safe path segment")
    raw_rows = params.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows or not all(isinstance(r, str) and r.strip() for r in raw_rows):
        return _refuse("rows must be a non-empty list of row ids", run_id)
    rows = list(dict.fromkeys(r.strip() for r in raw_rows))
    plan_rel = _plan_rel(root, run_id, params)
    if not plan_rel or not (root / plan_rel).is_file():
        return _refuse("no plan to stage: name plan_path or record one in halted.json", run_id)
    plan_text = (root / plan_rel).read_text(encoding="utf-8")
    status = _plan_status(plan_text)
    if status not in APPROVED_STATUSES:
        return _refuse(f"plan status {status!r} is not approved or certified: a selected-rows stage runs an approved plan only", run_id)
    refusal = _spine_refusal(plan_text, rows)
    if refusal:
        return _refuse(refusal, run_id)
    record = record_dir(root, run_id)
    with stage_ancestry.hold(record):
        snap = stage_ancestry.snapshot(record)
        try:
            reply = _stage_and_stamp(root, record, run_id, plan_rel, rows)
        except BaseException:
            stage_ancestry.restore(record, snap)
            raise
        if reply.get("ok") is not True:
            stage_ancestry.restore(record, snap)
        elif snap.manifest is not None:
            stage_ancestry.retain(record, snap)
    return reply


def _stage_and_stamp(root: Path, record: Path, run_id: str, plan_rel: str, rows: list[str]) -> dict:
    """Stage `rows` exactly, check no stray row, stamp the fence, receipt and run-stage; a refusal reply or raise leaves
    the rollback to the caller, which holds the record's run-stage lock."""
    from coordinator_core.ops.dispatch_emit import ask_stage, reply_sidecar

    superseded = stop_after_source(root, run_id)  # read before the stage stamps staged_at over the marker
    try:
        manifest_model = ask_stage.stage(
            root, run_id=run_id, plan_rel=plan_rel, only_rows=rows, ledger_resume=_has_revisions(record),
            exact_rows=True,
        )
    except ask_stage.AskStageError as exc:
        return _refuse(str(exc), run_id)
    staged = [r.id for r in manifest_model.rows]
    stray = sorted(set(staged) - set(rows))
    if stray:
        return _refuse(f"the stage added row(s) outside the selection: {stray}", run_id)
    manifest_path = record / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _refuse(f"stage manifest unreadable: {exc}", run_id)
    fence = _fence_of(manifest)
    manifest[FENCE_KEY] = fence
    reply_sidecar.write_reply(root, manifest_path, manifest)
    launcher = {"run_id": run_id, "plan_path": plan_rel, "rows": sorted(staged), FENCE_KEY: fence}
    _write_receipt(root, record, plan_rel, launcher, superseded)
    _stamp_run_stage(record)
    reply: dict[str, Any] = {
        "ok": True, "run_id": run_id, "plan_path": plan_rel, "rows": staged, FENCE_KEY: fence,
        "manifest_path": manifest_path.relative_to(root).as_posix(), "launcher": launcher,
    }
    if superseded is not None:
        reply[PLAN_STOP_KEY] = superseded
    return reply


@register_op(OP_STAGE_SELECTED_ROWS)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.stage_selected_rows": stage only the named rows of an approved plan and stamp the write fence."""
    if repo_root is None:
        return _refuse(f"{OP_STAGE_SELECTED_ROWS} requires repo_root")
    try:
        return stage_selected(main_worktree_root(Path(repo_root)), params if isinstance(params, dict) else {})
    except (OSError, ValueError) as exc:
        return _refuse(f"{type(exc).__name__}: {exc}")
