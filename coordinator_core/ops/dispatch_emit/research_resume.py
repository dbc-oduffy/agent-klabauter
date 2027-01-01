"""Automatic resume of a halted research run with no sizing: which runs qualify, the recomputed call and the successor link."""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halted_run, pipeline_run, returned_halt, staged_stall
from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED, DECISION, HALT_REMEDY, IRREVERSIBLE_KINDS
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT, RUN_ID_PREFIX

__all__ = [
    "EMITTER", "RerunRefused", "origin_of", "candidate", "needs_em", "unstarted_rerun", "recompute", "identity", "later_rerun", "ran_here",
    "emit", "keep_evidence", "carry_revisions", "link", "settle",
]

_CALL = re.compile(r"coordinator-invoke research\.rerun_emit '(\{.*\})'")
_SCRIPT_SUFFIX = ".workflow.mjs"
_RECEIPT_SUFFIX = _SCRIPT_SUFFIX + ".emitted.json"
#: The session id a re-run is emitted under; only a receipt carrying it is adopted after a stop.
EMITTER = "pending-oracle"
_FIRST_RUN_PREFIX = f"{RUN_ID_PREFIX}research-"
_RESEARCH_FOLDER = re.compile(rf"{_FIRST_RUN_PREFIX}[A-Za-z0-9-]+")
_STAMP = re.compile(r"\d{8}T\d{6}-[0-9a-f]+$")
# `driver_exited_unstaged` is a decision only for want of a re-run route; `usage_limit` waits for its reset.
_NOT_EM = ("driver_exited_unstaged", "usage_limit")


class RerunRefused(Exception):
    """The re-run cannot be computed, preserved or emitted; ``reason`` is the text for the owner.

    ``transient`` marks a failure that is no decision about the run, so a later try may pass."""

    def __init__(self, reason: str, *, transient: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


def _marker(root: Path, run_id: str) -> Optional[dict]:
    try:
        return halted_run.read_strict(pipeline_run.state_run_dir(Path(root), run_id))
    except ValueError:
        return None


def _call_names(marker: dict, run_id: str) -> bool:
    action = marker.get(halted_run.HALT_NEXT_ACTION_FIELD)
    call = action.get("call") if isinstance(action, dict) else None
    found = _CALL.fullmatch(call.strip()) if isinstance(call, str) else None
    if found is None:
        return False
    try:
        params = json.loads(found[1])
    except ValueError:
        return False
    return isinstance(params, dict) and params.get("run_id") == run_id


def _receipt(root: Path, run_id: str) -> dict:
    try:
        data = json.loads((Path(root) / RUN_DIR_ROOT / f"{run_id}{_RECEIPT_SUFFIX}").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _brief_run(root: Path, run_id: str) -> Optional[str]:
    """The first-run folder the run's emitted brief sits in, else None."""
    brief = _receipt(root, run_id).get("brief")
    if not isinstance(brief, str):
        return None
    folders = brief.replace("\\", "/").split("/")[:-1]
    return next((part for part in reversed(folders) if _RESEARCH_FOLDER.fullmatch(part)), None)


def origin_of(root: Path, run_id: str) -> Optional[str]:
    """The first run of ``run_id``'s re-run chain: ``resumed_from`` links, else the brief's folder.

    A re-run emitted through the research route has a ``pipeline-research-*`` id of its own, so the id alone
    does not name the origin."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    if returned_halt.research_run_id(run_id) is None or not safe_id(run_id):
        return None
    current, seen = run_id, {run_id}
    while len(seen) <= rl.CARRIED_HOP_CAP:
        try:
            record = rl.read_run(rl.run_dir(Path(root), current)) or {}
        except rl.LedgerRefused:
            record = {}
        prior = record.get(rl.RESUMED_FROM_FIELD) or _brief_run(root, current)
        if not isinstance(prior, str) or not safe_id(prior) or prior in seen:
            break
        current = prior
        seen.add(prior)
    return current if current.startswith(_FIRST_RUN_PREFIX) else None


def candidate(root: Path, run_id: str) -> Optional[str]:
    """The origin run id when ``run_id`` is halted, names no sizing and records its own ``research.rerun_emit`` call."""
    if not isinstance(run_id, str) or not safe_id(run_id):
        return None
    marker = _marker(root, run_id)
    if not marker or marker.get("status") != halted_run.STATUS_HALTED or marker.get("sizing_rel"):
        return None
    if not _call_names(marker, run_id):
        return None
    return origin_of(root, run_id)


def needs_em(marker: dict) -> Optional[str]:
    """Why this halt goes to the EM, or None when the run may be re-run."""
    kind = marker.get("halted")
    if not isinstance(kind, str) or not kind:
        return "the halt record names no halt kind"
    if kind in _NOT_EM:
        return None
    if kind in IRREVERSIBLE_KINDS:
        return IRREVERSIBLE_KINDS[kind]
    if (
        kind.startswith("research_belt") or kind in CAUSE_CLEARED
        or HALT_REMEDY.get(kind, ("", None))[0] == DECISION
    ):
        return f"a {kind} halt is the EM's to decide"
    return None


def _emitted(root: Path) -> Iterator[tuple[float, str]]:
    """``(receipt mtime, run_id)`` of every emitted pipeline run under ``root``."""
    try:
        paths = list((Path(root) / RUN_DIR_ROOT).glob(f"{RUN_ID_PREFIX}*{_RECEIPT_SUFFIX}"))
    except OSError:
        return
    for path in paths:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        yield mtime, path.name[: -len(_RECEIPT_SUFFIX)]


def _order(mtime: float, run_id: str) -> tuple[float, str]:
    """Sort key; the id's timestamp settles equal mtimes on a coarse file clock."""
    stamp = _STAMP.search(run_id)
    return mtime, stamp[0] if stamp else ""


def _halted(root: Path, run_id: str) -> bool:
    return (Path(root) / pipeline_run.halted_rel(run_id)).is_file() or pipeline_run.state_halted(Path(root), run_id)


def _finished(root: Path, run_id: str) -> bool:
    return (Path(root) / pipeline_run.finished_rel(run_id)).is_file()


def _started(root: Path, run_id: str) -> bool:
    return pipeline_run.state_fired(Path(root), run_id) or ran_here(root, run_id)


def is_newer(root: Path, other: str, run_id: str) -> bool:
    """True when ``other`` was emitted after ``run_id``; False when either has no receipt."""
    keys = []
    for name in (other, run_id):
        try:
            mtime = (Path(root) / RUN_DIR_ROOT / f"{name}{_RECEIPT_SUFFIX}").stat().st_mtime
        except OSError:
            return False
        keys.append(_order(mtime, name))
    return keys[0] > keys[1]


def unstarted_rerun(root: Path, origin: str, since: float) -> Optional[str]:
    """The newest re-run of ``origin`` emitted since ``since`` (epoch seconds) that never started or halted."""
    found = sorted(
        ((_order(mtime, run_id), run_id) for mtime, run_id in _emitted(root) if mtime >= since and run_id != origin),
        reverse=True,
    )
    for _key, run_id in found:
        if (
            _receipt(root, run_id).get("session_id") == EMITTER
            and origin_of(root, run_id) == origin
            and not _finished(root, run_id) and not _halted(root, run_id) and not _started(root, run_id)
        ):
            return run_id
    return None


def later_rerun(root: Path, origin: str, run_id: str) -> Optional[str]:
    """A run of ``origin`` newer than ``run_id`` that is live, finished or landed, else None."""
    runs = {other: _order(mtime, other) for mtime, other in _emitted(root)}
    mine = runs.get(run_id)
    if mine is None:
        return None
    for other, key in sorted(runs.items(), key=lambda item: item[1], reverse=True):
        if other == run_id or key < mine or returned_halt.research_run_id(other) is None:
            continue
        marker = _marker(root, other)
        done = bool(marker and marker.get("status") == halted_run.STATUS_LANDED) or _finished(root, other)
        # Trap: an emitted run with no marker reads "live" even when nothing ever started it.
        if (done or (not _halted(root, other) and _started(root, other))) and origin_of(root, other) == origin:
            return other
    return None


def ran_here(root: Path, run_id: str) -> bool:
    """True when this box holds a fire record of the run."""
    return bool(staged_stall.fire_records_for_run(Path(root), run_id))


def recompute(root: Path, run_id: str) -> dict:
    """The ``dispatch.emit`` params ``research.rerun_emit`` computes now; raises RerunRefused."""
    from coordinator_core.ipc import CallerFacingValidationError
    from coordinator_core.ops import research_rerun_emit_op

    try:
        return research_rerun_emit_op._handler({"run_id": run_id, "repo_root": str(root)})["params"]
    except CallerFacingValidationError as exc:
        raise RerunRefused(str(exc)) from exc
    except Exception as exc:
        raise RerunRefused(f"research.rerun_emit failed: {type(exc).__name__}: {exc}", transient=True) from exc


def identity(root: Path, run_id: str, event: dict, *, launched: bool = False) -> Optional[str]:
    """The entry's caller-independent key, or None when ``event`` no longer matches the records.

    ``launched`` also accepts a marker superseded into a run that records it resumed ``run_id``."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    if not isinstance(event, dict) or event.get("repo") != str(root):
        return None
    if not isinstance(run_id, str) or not safe_id(run_id):
        return None
    origin = event.get("research_origin")
    witness = event.get("clearing_witness")
    if witness != {"kind": "run_ended", "ref": run_id}:
        return None
    if not origin or origin_of(root, run_id) != origin:
        return None
    marker = _marker(root, run_id)
    if not marker or marker.get("sizing_rel") or not _call_names(marker, run_id):
        return None
    if marker.get("status") != halted_run.STATUS_HALTED:
        evidence = marker.get(halted_run.SUPERSEDED_EVIDENCE_FIELD)
        successor = evidence.get("successor") if isinstance(evidence, dict) else None
        if not launched or marker.get("status") != halted_run.STATUS_SUPERSEDED or not isinstance(successor, str):
            return None
        try:
            record = rl.read_run(rl.run_dir(Path(root), successor))
        except rl.LedgerRefused:
            return None
        if not record or record.get(rl.RESUMED_FROM_FIELD) != run_id:
            return None
    return json.dumps([os.path.normcase(str(root)), "research-rerun", origin, witness], sort_keys=True)


def emit(root: Path, params: dict) -> dict:
    """``dispatch.emit`` for ``params``: ``{run_id, script_path, sha256}``; raises RerunRefused."""
    from coordinator_core.hooks import submit_engine_ask

    try:
        reply = submit_engine_ask._default_emit({**params, "session_id": EMITTER}, Path(root))
    except Exception as exc:
        raise RerunRefused(f"dispatch.emit failed: {type(exc).__name__}: {exc}"[:600], transient=True) from exc
    path = reply.get("path")
    sha256 = reply.get("sha256")
    if reply.get("ok", True) is False or not path or not sha256:
        detail = reply.get("error") or reply.get("findings") or "no script was written"
        raise RerunRefused(f"dispatch.emit refused: {detail}"[:600])
    name = Path(path).name
    run_id = reply.get("run_id") or (name[: -len(_SCRIPT_SUFFIX)] if name.endswith(_SCRIPT_SUFFIX) else None)
    if not run_id:
        raise RerunRefused(f"dispatch.emit named no run id for {name}")
    return {"run_id": run_id, "script_path": str(path), "sha256": sha256}


def keep_evidence(root: Path, run_id: str, scratch_dir: str) -> Path:
    """Copy the scratch folder to the sibling ``<folder>.kept-<run_id>``; an existing copy is left as it is.

    A scratch folder that does not exist holds nothing the emit could overwrite, so nothing is copied."""
    source = Path(root) / scratch_dir
    target = source.with_name(f"{source.name}.kept-{run_id}")
    if target.is_dir() or not source.exists():
        return target
    try:
        # The rename is what makes an existing `target` mean a complete copy.
        partial = Path(tempfile.mkdtemp(prefix=f"{target.name}.partial-", dir=source.parent))
        shutil.copytree(source, partial, dirs_exist_ok=True)
        os.rename(partial, target)
    except (OSError, shutil.Error) as exc:
        why = f"the evidence of {run_id} could not be copied: {type(exc).__name__}: {exc}"
        raise RerunRefused(why[:600], transient=True) from exc
    return target


def carry_revisions(root: Path, run_id: str, successor: str) -> None:
    """Append ``run_id``'s revisions to ``successor``, each once, under its ``carried from`` line."""
    held = {entry["note"].split("\n", 1)[0] for entry in pipeline_run.revision_entries(Path(root), successor)}
    for entry in pipeline_run.revision_entries(Path(root), run_id):
        note = entry["note"]
        # An already carried text keeps its first origin, so a chain of re-runs does not nest the line.
        if not note.startswith("carried from "):
            note = f"carried from {entry['run']}: {entry['id']}\n\n{note}"
        head = note.split("\n", 1)[0]
        if head in held:
            continue
        pipeline_run.append_revision(
            Path(root), successor, note, "research-resume", "carried", revision_kind=entry["kind"],
        )
        held.add(head)


def link(root: Path, run_id: str, successor: str) -> None:
    """Record ``resumed_from`` in the successor's run.json; repeating it changes nothing."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    # Not `rl.start`: it stamps a minted run stage, which a pipeline run does not have.
    folder = rl.run_dir(Path(root), successor)
    record = rl.read_run(folder) or {}
    if record.get(rl.RESUMED_FROM_FIELD) == run_id:
        return
    folder.mkdir(parents=True, exist_ok=True)
    rl._write_run(folder, {**record, rl.RESUMED_FROM_FIELD: run_id})


def settle(root: Path, run_id: str, successor: str) -> None:
    """Mark the halted run superseded by ``successor``; call only once its launch receipt exists."""
    folder = pipeline_run.state_run_dir(Path(root), run_id)
    halted_run.mark_superseded_by_refire(
        folder, prior_engine=halted_run.ran_under_engine(folder), engine=None,
        at=datetime.now(timezone.utc).isoformat(), successor=successor,
    )
