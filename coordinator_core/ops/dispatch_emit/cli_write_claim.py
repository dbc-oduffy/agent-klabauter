"""``dispatch.claim_cli_write``: a row claims a declared ``writes`` path its own CLI produced.

Params: ``{"run_id": str, "row_id": str, "path": str, "cli": str, "agent_id": str}``; ``agent_id`` is
the calling executor's own agent id, which no envelope field carries to an op.
Reply on success: ``{ok, claimed, sha256, row_id, run_id}``; on refusal ``{ok: false, error}``, the
error naming the row's declared writes when ``path`` is not one of them.

The path must be in the row's ``manifest.json`` ``writes``, or strictly under one of its ``writes_under``
directories (whole path segments), or be the ``.pending`` sibling of one of its ``writes``, and present on disk. The op appends one
hashed write TOUCH event to the executor's own ``.agents/<agent_id>`` sink through
``touch_record.append_event`` (the event the Write/Edit hook records, which the terminal commit reads
as the row's expectation; an agent with no ``em-session-id.txt`` back-pointer is owned by its run's
fire when the engine's worker-attribution record names it as the row's Codex thread) and records
``{row, path, cli, sha256}`` in the run record's ``cli_writes.json``. A repeat claim of one
(row, path) replaces its entry. Never adopts a path by mtime; no spawn, no git call.

An absolute path is claimed against the row's own external ``widen_row`` receipt (the received path itself, or a
file under it): the entry adds ``scope: external``, ``receipt`` and ``size``, and ``sha256`` is over the raw bytes.
Invariant: an external claim appends no TOUCH event, so scratch output never enters a commit.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path
from typing import Optional

from coordinator_core.ipc import register_op

OP_NAME = "dispatch.claim_cli_write"
CLI_WRITES_FILE = "cli_writes.json"
#: Largest external file hashed inside the op's budget; a larger one is reported by its producer's own hash.
EXTERNAL_HASH_CAP_BYTES = 256 * 1024 * 1024
_STR_PARAMS = ("run_id", "row_id", "path", "cli", "agent_id")


def _refuse(error: str) -> dict:
    return {"ok": False, "error": error}


@register_op(OP_NAME)
def _handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.claim_cli_write": record the on-disk sha of a row-declared, CLI-written path."""
    if repo_root is None:
        return _refuse(f"{OP_NAME} requires repo_root")
    given = params if isinstance(params, dict) else {}
    missing = [k for k in _STR_PARAMS if not isinstance(given.get(k), str) or not given[k].strip()]
    if missing:
        return _refuse(f"{', '.join(missing)} must be non-empty string(s); pass {{{', '.join(repr(k) for k in _STR_PARAMS)}}}")
    from coordinator_core.lifecycle import main_worktree_root
    from coordinator_core.ops._path_guard import safe_id
    from coordinator_core.ops.dispatch_emit import kept_work
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.session import core, touch_record

    run_id, row_id, cli, agent_id = (given[k].strip() for k in ("run_id", "row_id", "cli", "agent_id"))
    if not (safe_id(run_id) and safe_id(agent_id)):
        return _refuse("run_id and agent_id must each be a single safe path segment")
    root = main_worktree_root(Path(repo_root))
    try:
        rdir = record_dir(root, run_id)
    except ValueError as exc:
        return _refuse(str(exc))
    scope = kept_work.manifest_write_scope(rdir, row_id)
    if scope is None:
        return _refuse(f"row {row_id!r} is not in run {run_id!r}'s manifest.json; nothing to claim")
    from coordinator_core.ops.dispatch_emit.run_add_writes import is_absolute

    if is_absolute(given["path"]):
        return _claim_external(root, rdir, run_id, row_id, given["path"], cli, agent_id)
    declared, prefixes = scope
    rel = kept_work._norm(given["path"])
    pending_of_declared = rel is not None and rel.endswith(".pending") and rel[: -len(".pending")] in declared
    if rel is None or not (rel in declared or pending_of_declared or any(rel.startswith(p + "/") for p in prefixes)):
        hint = (
            "; a manifest staged before writes_under was carried omits the brief's prefixes; "
            "re-fire the plan so dispatch.ask_stage re-stages manifest.json"
            if not prefixes
            else ""
        )
        return _refuse(
            f"{given['path']!r} is not a declared write of row {row_id!r}; "
            f"its declared writes: {declared}; its declared writes_under: {prefixes}{hint}"
        )
    sha = touch_record.compute_content_hash(root / rel)
    if not sha:
        return _refuse(f"{rel} is absent or unreadable on disk; run the CLI before claiming its output")
    hub = core.sessions_dir(str(root))
    if not hub:
        return _refuse("session hub unresolvable")
    agent_dir = Path(hub) / ".agents" / agent_id
    owner = _agent_owner(root, agent_dir, run_id, row_id, agent_id)
    if not owner:
        return _refuse(f"agent {agent_id!r} has no recorded owning session; pass your own agent id")
    touch_record.append_event(
        touch_record.sink_path(agent_dir),
        session_id=owner,
        agent_id=agent_id,
        verb=touch_record.VERB_TOUCH,
        path=rel,
        content_hash=sha,
        kind=touch_record.KIND_WRITE,
    )
    _record(rdir, {"row": row_id, "path": rel, "cli": cli, "sha256": sha})
    return {"ok": True, "claimed": rel, "sha256": sha, "row_id": row_id, "run_id": run_id}


def _agent_owner(root: Path, agent_dir: Path, run_id: str, row_id: str, agent_id: str) -> str:
    """The session that owns ``agent_id``, else ``""``."""
    from coordinator_core.session import touch_record

    owner, conclusive = touch_record.agent_owner_sid(str(agent_dir))
    if not conclusive:
        return ""
    return owner or _placed_worker_owner(root, run_id, row_id, agent_id)


def _external_receipts(rdir: Path, row_id: str) -> list[tuple[str, str]]:
    """``[(absolute path, receipt)]`` of the external ``widen_row`` admissions recorded for ``row_id``
    by this run or a run it resumes (a refire keeps the admission in the prior run's record)."""
    from coordinator_core.ops.dispatch_emit.own_edit_journal import _lineage_dirs
    from coordinator_core.ops.dispatch_emit.run_add_writes import WIDEN_ROW_FILE

    lines = []
    for directory in dict.fromkeys([rdir, *_lineage_dirs(rdir)]):
        try:
            lines += (Path(directory) / WIDEN_ROW_FILE).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
    out = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("scope") != "external" or entry.get("chunk") != row_id:
            continue
        path, receipt = entry.get("path"), entry.get("receipt")
        if isinstance(path, str) and path and isinstance(receipt, str) and receipt:
            out.append((path, receipt))
    return out


def _covering_receipt(target: Path, receipts: list[tuple[str, str]]) -> str:
    """The receipt whose path is ``target`` or holds it, both symlink-resolved, else ``""``."""
    real = os.path.normcase(os.path.realpath(target))
    for path, receipt in receipts:
        base = os.path.normcase(os.path.realpath(path))
        if real == base or real.startswith(base.rstrip(os.sep) + os.sep):
            return receipt
    return ""


def _claim_external(root: Path, rdir: Path, run_id: str, row_id: str, raw_path: str, cli: str, agent_id: str) -> dict:
    """Record the raw-byte sha256 of a scratch file the row's external receipt covers; no TOUCH event."""
    from coordinator_core.session import core

    path = raw_path.strip().replace("\\", "/")
    receipts = _external_receipts(rdir, row_id)
    receipt = _covering_receipt(Path(path), receipts)
    if not receipt:
        return _refuse(
            f"{raw_path!r} is outside row {row_id!r}'s external receipts: {[p for p, _r in receipts]}; "
            "workflow.revise widen_row admits a path under paths.scratch_root"
        )
    hub = core.sessions_dir(str(root))
    if not hub:
        return _refuse("session hub unresolvable")
    if not _agent_owner(root, Path(hub) / ".agents" / agent_id, run_id, row_id, agent_id):
        return _refuse(f"agent {agent_id!r} has no recorded owning session; pass your own agent id")
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if size > EXTERNAL_HASH_CAP_BYTES:
                return _refuse(f"{path} is {size} bytes, over the {EXTERNAL_HASH_CAP_BYTES} hashed here; name its size and sha256 in your report")
            for block in iter(lambda: stream.read(1 << 20), b""):
                digest.update(block)
    except OSError:
        return _refuse(f"{path} is absent or unreadable on disk; run the CLI before claiming its output")
    sha = digest.hexdigest()
    _record(rdir, {"row": row_id, "path": path, "cli": cli, "sha256": sha, "scope": "external", "receipt": receipt, "size": size})
    return {"ok": True, "claimed": path, "sha256": sha, "row_id": row_id, "run_id": run_id, "scope": "external", "receipt": receipt}


def _placed_worker_owner(root: Path, run_id: str, row_id: str, agent_id: str) -> str:
    """The owning session of a Codex worker the engine itself ran for ``(run_id, row_id)``, else ``""``.

    The worker-attribution record must name ``agent_id`` as the row's thread; the owner is the caller
    session of the run's unique fire record. A missing, stale, mismatched or ambiguous record yields ``""``."""
    from coordinator_core.codex_runner import worker_attribution
    from coordinator_core.ops.workflow_fire import session_runs

    try:
        thread = str(uuid.UUID(agent_id))
        attribution = worker_attribution.read_attribution_for(run_id, row_id)
    except (ValueError, worker_attribution.WorkerRecordRefusal):
        return ""
    if not attribution or attribution.get("thread_id") != thread:
        return _engine_keyed_worker_owner(root, run_id, row_id, thread)
    ownership = session_runs.resolve_run_fire(root, run_id)
    owner = (ownership.record or {}).get("caller_session_id") if ownership.status == session_runs.UNIQUE else None
    return owner.strip() if isinstance(owner, str) else ""


def _stdout_thread(worker_dir: Path) -> str:
    """The thread id of the worker's own ``thread.started`` event in its captured stdout, else ``""``."""
    try:
        with open(worker_dir / "stdout.jsonl", encoding="utf-8") as stream:
            for _ in range(20):
                event = json.loads(stream.readline() or "null")
                if isinstance(event, dict) and event.get("type") == "thread.started":
                    return str(uuid.UUID(str(event.get("thread_id"))))
    except (OSError, ValueError):
        pass
    return ""


def _journal_labels_request(fire_dir: Path, request_id: str, row_id: str) -> bool:
    """True when the fire's journal starts agent ``request_id`` with the label ``work:<row_id>``."""
    from coordinator_core.ops.dispatch_emit.work_label import parse_work_label

    try:
        with open(fire_dir / "journal.jsonl", encoding="utf-8") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict) and entry.get("type") == "agent" and str(entry.get("id")) == request_id:
                    options = entry.get("options")
                    label = options.get("label") if isinstance(options, dict) else None
                    return isinstance(label, str) and parse_work_label(label) == row_id
    except OSError:
        pass
    return False


def _engine_keyed_worker_owner(root: Path, run_id: str, row_id: str, thread: str) -> str:
    """The owning session of a worker whose attribution record is keyed by broker request id, else ``""``.

    The engine keys a record by the request id and may not yet know the thread. Such a record proves the
    claim only when its own run dir holds the worker's stdout naming ``thread`` (or the record names it) and
    the same fire's journal labels that request ``work:<row_id>``; the owner is that fire's caller session."""
    from coordinator_core.codex_runner import worker_attribution
    from coordinator_core.ops.workflow_fire import session_runs

    try:
        records = worker_attribution.read_attributions_for_run(run_id)
    except worker_attribution.WorkerRecordRefusal:
        return ""
    for record in records:
        request_id, worker_dir = record.get("row_id"), record.get("run_dir")
        if not (isinstance(request_id, str) and isinstance(worker_dir, str) and worker_dir):
            continue
        worker_dir = Path(worker_dir)
        fire_dir = worker_dir.parent.parent
        if worker_dir.name != request_id or worker_dir.parent.name != "agents":
            continue
        if record.get("thread_id") not in (None, thread) or _stdout_thread(worker_dir) != thread:
            continue
        if not _journal_labels_request(fire_dir, request_id, row_id):
            continue
        fire = session_runs.fire_record_of_run(root, run_id, fire_dir.name)
        owner = (fire or {}).get("caller_session_id")
        if isinstance(owner, str) and owner.strip():
            return owner.strip()
    return ""


def _record(rdir: Path, entry: dict) -> None:
    """Upsert ``entry`` into ``<rdir>/cli_writes.json`` keyed on (row, path)."""
    from coordinator_core.atomic_replace import atomic_write_bytes

    from coordinator_core.locked_write import held_lock

    target = rdir / CLI_WRITES_FILE
    with held_lock(target, anchor_root=rdir, holder_label=OP_NAME):
        try:
            held = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = []
        kept = [e for e in held if isinstance(e, dict) and (e.get("row"), e.get("path")) != (entry["row"], entry["path"])]
        atomic_write_bytes(target, (json.dumps([*kept, entry], indent=2) + "\n").encode("utf-8"))
