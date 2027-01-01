"""Halt marker for a sizing run: write it, find the halted run a refire resumes, mark it taken.

The marker is `halted.json` in the run's record dir. It is rewritten to `resumed`, never
unlinked: terminal_commit drops record-dir deletions, so an unlinked marker would stay an
uncommitted tracked deletion. The marker may carry `run_base_sha` (the halted run's review base,
read by `halted_run_base`); `halted_ask_run_for` finds a halted `ask-*` run naming a sizing.
`revised_at` is stamped by `mark_revised` when workflow.revise lands on a halted or resumed run and read by `revised_halt`; `mark_resumed` records the stamp it consumed (`revised_consumed_at`), so a resumed marker holds an unread revision only when `revised_at` differs from it (a marker with no consumed key predates the field and holds none). Stdlib plus the atomic writer; no git. A halt over a split dependency tree stamps `live_breakage` and spawns one detached unimatrix-send alert to the live Group EM (`halt_split_tree`); no other subprocess.

`halted_run_for` skips minted-only shell dirs and re-halts a `resumed` marker whose resumer died unstaged.
Trap: a live resumer still at `minted` looks the same as a dead one, so a second refire in that window re-halts it
(pinned by `test_replay_halted_run_shadow.py::test_resumed_with_a_dead_unstaged_resumer_is_halted_again`).

Accepted residual: two concurrent refires of one halted sizing can both read `halted` before
either rewrites it.
"""

from __future__ import annotations

import atexit
import bisect
import contextlib
import contextvars
import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Callable, Optional, Tuple

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git import call_io_scope
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit.executor_error_halt import HALT_EXECUTOR_ERROR, HALT_PROVIDER_REFUSAL, true_stop_kind
from coordinator_core.ops.dispatch_emit.ask_contract import (
    HALT_BLOCKING_FIELD, HALT_BLOCKING_ITEMS_FIELD, HALT_HELD_ROWS_FIELD, HALT_LIVE_BREAKAGE_FIELD, HALT_PLAN_FIELD,
    HALT_JUDGE_MISSING, HALT_RAG_CORPUS_DOWN, RECORD_DIR_ROOT, RUN_DIR_ROOT, judge_missing_refire_next_action,
    record_terminal_judge_at, refire_next_action_for, stamp_run_stage_at,
    HALT_PARKED, HALT_WAITS_ON_FIELD, STOP_AFTER_KEY, STOP_AFTER_PLAN, parked_next_action, parked_waits_on_detail,
    parked_waits_on_reason, SIZED_XS_FIELD, SIZED_XS_REASON, STOP_AFTER_CLEAR, sized_xs_refire_next_action,
    HALT_CITATION_UNBACKED, HALT_DEPENDENTS_UNSTARTED, HALT_DESIGN_REVIEW, HALT_EXEC_REFUSED, HALT_MISALIGNED,
    HALT_NO_DISPATCHABLE_EXECUTOR, HALT_RESEARCH, HALT_RESEARCH_BELT, HALT_REVIEW_BLOCKED, HALT_REVIEWER_UNREADY,
    HALT_SPLIT, HALT_SCOUT_NO_SHELL_CALL, with_lineage_stop_after,
)
from coordinator_core.ops.dispatch_emit.rag_use import RESTORE_MESSAGE
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED
from coordinator_core.ops.dispatch_emit.halt_split_tree import alert_live_gem, find_split_trees
from coordinator_core.ops.dispatch_emit.halt_refire import is_exit_next_action, is_refire_next_action

HALTED_FILE = "halted.json"
STATUS_RESUMED = "resumed"
STATUS_LANDED = "landed"
STATUS_SUPERSEDED = "superseded"
SUPERSEDED_EVIDENCE_FIELD = "superseded_evidence"
PATH_DISPOSITIONS_FIELD = "path_dispositions"
DISPOSITION_LANDED = "landed"
DISPOSITION_SUPERSEDED = "superseded"
DISPOSITION_SCRATCH = "scratch-abandoned"
DISPOSITION_LOST = "lost"
STATUS_CLOSED = "closed"
HALT_RUN_BASE_FIELD = "run_base_sha"
HALT_ENGINE_FIELD = "engine_sha"
#: The box id (`box_registry.ensure_identity`) of the engine that wrote the marker; a marker without it, or with another box's, is not this box's halt.
HALT_WRITER_FIELD = "writer_box"
#: `halted.json` key holding the one command that resumes the run (`halt_pauses.resume_command_for`).
HALT_RESUME_COMMAND_FIELD = "resume_command"
SUPERSEDED_BY_REFIRE = "superseded-by-refire"
HALT_REASON_FIELD = "reason"
HALT_RUN_ARTIFACTS_FIELD = "run_artifacts"
REVISED_AT_FIELD = "revised_at"
REVISED_CONSUMED_FIELD = "revised_consumed_at"
RETRACTED_AT_FIELD = "retracted_at"
RETRACTED_REASON_FIELD = "retracted_reason"
HALT_RELEASED_FIELD = "released"
HALT_NEXT_ACTION_FIELD = "next_action"
HALT_POST_LAND_TRIPWIRE_RED = "post_land_tripwire_red"
HALT_REFUSED_PATHS_FIELD = "refused_paths"
HALT_RULING_LOCATIONS_FIELD = "ruling_locations"
#: `halted.json` key naming the fire whose terminal halt is the current record.
HALT_FIRE_FIELD = "fire_id"
#: `halted.json` key listing earlier current halts (oldest first), each a full prior record without its own history.
HALT_HISTORY_FIELD = "history"
HALT_HISTORY_MAX = 20
#: `halted.json` key holding the UTC ISO-8601 time of the record's last write.
HALTED_AT_FIELD = "halted_at"

#: On a marker of an `abandoned*` kind: the run's last own sign of life before the marker was written.
LAST_SIGNAL_FIELD = "last_signal_at"

#: Opening of the reason of a dead run that a release op ended.
RELEASED_REASON_PREFIX = "released-by-hand"
#: Halt-record field carrying the test-leg's flagged fixture edits (key `HALT_FIXTURE_EDITS_KEY` in `test-leg.json`).
HALT_FIXTURE_EDITS_FIELD = "fixture_edits"
HALT_FIXTURE_EDITS_KEY = "flagged_fixture_edits"
_SHA40 = re.compile(r"[0-9a-f]{40}")
_DATE_PREFIX = re.compile(r"(\d{4})-(\d{2})-(\d{2})")

#: The `<%Y%m%dT%H%M%S>-<hex6>` tail of a run id; without it a sibling sizing whose stem extends
#: this one's (`foo` vs `foo-slice-1`) shares the `warp-<stem>-` prefix and shadows the newest dir.
_STAMP = re.compile(r"\d{8}T\d{6}-[0-9a-f]{6}")


def _latest_note_at(record_dir: Path) -> str:
    """Newest `at` across the run's `notes.jsonl` (EM rulings, own or carried); "" when none or unreadable."""
    latest = ""
    try:
        with open(Path(record_dir) / "notes.jsonl", encoding="utf-8") as fh:
            for line in fh:
                try:
                    at = json.loads(line).get("at")
                except (ValueError, AttributeError):
                    continue
                if isinstance(at, str) and at > latest:
                    latest = at
    except OSError:
        return ""
    return latest


def _norm(sizing_rel: str) -> str:
    return PurePosixPath(sizing_rel.replace("\\", "/")).as_posix()


#: Bounded marker reads are opt-in, for an op that turns `IoIndeterminate` into its own reply
#: (`dispatch.ask_stage`). Every other op reads unbounded: those ops scan many runs' markers, and one
#: foreign marker stalled past the bound would fail the whole op (land_run and review prep failed -32603
#: on unrelated runs' halted.json, 59a3f5 and 250289, 2026-11-22).
_REBUILDING_RUN: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar("halted_rebuilding_run", default=None)


@contextlib.contextmanager
def rebuilding(run_id: str):
    """Within the block `run_id`'s script is being rebuilt with its token retired: it is not a successor that never
    launched, so no refire close naming it is voided and it is never retired in favour of its predecessor."""
    token = _REBUILDING_RUN.set(run_id)
    try:
        yield
    finally:
        _REBUILDING_RUN.reset(token)


_BOUNDED_MARKER_READS: "contextvars.ContextVar[bool]" = contextvars.ContextVar("halted_marker_reads_bounded", default=False)


class bounded_marker_reads:
    """Within this block, `halted.json` reads are bounded and raise `IoIndeterminate` on a stall."""

    __slots__ = ("_token",)

    def __enter__(self) -> None:
        self._token = _BOUNDED_MARKER_READS.set(True)

    def __exit__(self, *exc_info: object) -> None:
        _BOUNDED_MARKER_READS.reset(self._token)


def _marker_text(record_dir: Path) -> str:
    """`halted.json` text, read through the open `call_io_scope` (one read per path per scope);
    FileNotFoundError when absent. Inside `bounded_marker_reads`, `IoIndeterminate` (never an OSError)
    when the read stalls past the bound, so `_read` and `read_strict` propagate it rather than map it to
    absence. `_write` drops the cached read."""
    raw = call_io_scope.read_bytes(Path(record_dir) / HALTED_FILE, bounded=_BOUNDED_MARKER_READS.get())
    if raw is None:
        raise FileNotFoundError(HALTED_FILE)
    return raw.decode("utf-8")


SIZING_REPAIR_SOURCES = ("run.json", "manifest.json")
_SIZING_REPAIRED_STATUSES = (STATUS_HALTED, STATUS_RESUMED)


def _record_sizing(record_dir: Path) -> Optional[str]:
    """The sizing a run's own record names (`run.json`, then `manifest.json`), only when that file is present
    under the repo root; None when no source names one."""
    root = _root_of(Path(record_dir))
    for name in SIZING_REPAIR_SOURCES:
        try:
            raw = call_io_scope.read_bytes(Path(record_dir) / name)
            data = json.loads(raw.decode("utf-8")) if raw is not None else None
        except (OSError, ValueError):
            continue
        named = data.get("sizing_rel") if isinstance(data, dict) else None
        if isinstance(named, str) and named and (root is None or (root / named).is_file()):
            return _norm(named)
    return None


def _next_action_sizing(record_dir: Path, next_action: object) -> Optional[str]:
    """The sizing a halt's own `next_action` envelope names (`resume.sizing`), only when that file is present
    under the repo root; None otherwise."""
    resume = next_action.get("resume") if isinstance(next_action, dict) else None
    named = resume.get("sizing") if isinstance(resume, dict) else None
    if not isinstance(named, str) or not named:
        return None
    root = _root_of(Path(record_dir))
    return _norm(named) if root is None or (root / named).is_file() else None


def _with_sizing(record_dir: Path, data: dict, prior: Optional[dict] = None) -> dict:
    """`data` with a missing `sizing_rel` filled from `prior` (the marker already on disk), else the run's own
    record; `data` itself when it holds one, is not a halted or resumed marker, or no source names a sizing."""
    if data.get("sizing_rel") or data.get("status") not in _SIZING_REPAIRED_STATUSES:
        return data
    carried = (prior or {}).get("sizing_rel")
    named = _norm(carried) if isinstance(carried, str) and carried else _record_sizing(record_dir)
    return {**data, "sizing_rel": named} if named else data


def unrepaired_sizing_detail(record_dir: Path) -> str:
    """The sources a marker with no `sizing_rel` was checked against, for a refusal that names them."""
    names = ", ".join(("halted.json",) + SIZING_REPAIR_SOURCES)
    return f"run {Path(record_dir).name}: no present sizing is named by {names}"


def _read(record_dir: Path) -> Optional[dict]:
    """The marker, with a null `sizing_rel` repaired from the run's `run.json` or `manifest.json` (in memory; the
    next `_write` persists it)."""
    try:
        data = json.loads(_marker_text(record_dir))
    except (OSError, ValueError):
        return None
    return _with_sizing(Path(record_dir), data) if isinstance(data, dict) else None


def read_strict(record_dir: Path) -> Optional[dict]:
    """The marker, None when `halted.json` is absent; ValueError when it exists but is unreadable,
    not JSON, or not an object. For hold computations, where a corrupt marker must hold. A null `sizing_rel`
    is repaired as `_read` does."""
    try:
        data = json.loads(_marker_text(record_dir))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ValueError(f"unreadable halt marker in {record_dir}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"halt marker in {record_dir} is not an object")
    return _with_sizing(Path(record_dir), data)


def released_reason(op: str, session_id: Optional[str], prior: object = None) -> str:
    """The marker reason of a dead run ended by release op `op`, naming who released it and the reason it replaces."""
    who = f"{RELEASED_REASON_PREFIX}: {op} by session {session_id or 'unknown'}"
    return f"{who}; before: {prior}" if isinstance(prior, str) and prior else who


def abandon_is_final(kind: object, reason: object) -> bool:
    """True for an abandon somebody chose: its EM, or whoever released the dead run. The engine writes the same kind
    for a run it found dead, which is unfinished work."""
    from coordinator_core.ops.dispatch_emit import abandoned_runs
    from coordinator_core.ops.dispatch_emit.minted_run import ABANDON_REASON

    return kind == abandoned_runs.HALTED_KIND and isinstance(reason, str) and (
        reason == ABANDON_REASON or reason.startswith(RELEASED_REASON_PREFIX)
    )


def _last_signal_at(record_dir: Path) -> Optional[str]:
    """The later of the run's own stage stamps and its newest top-level record file, as an ISO stamp; None when neither
    reads. `halted.json` is the finder's file, and a stamped stage file counts by its stamps, not its mtime."""
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE, _read_json_object
    from coordinator_core.warm import live_runs

    stage = _read_json_object(record_dir / RUN_STAGE_FILE) or {}
    parsed = (live_runs._parse_ts(stage.get(key)) for key in ("last_activity_at", "started_at", "plan_started_at"))
    stamps = [p.timestamp() for p in parsed if p is not None]
    skip = {HALTED_FILE, RUN_STAGE_FILE} if stamps else {HALTED_FILE}
    try:
        with os.scandir(record_dir) as entries:
            stamps += [e.stat().st_mtime for e in entries if e.name not in skip and e.is_file()]
    except OSError:
        pass
    return datetime.fromtimestamp(max(stamps), timezone.utc).isoformat() if stamps else None


def _with_last_signal(record_dir: Path, payload: dict) -> dict:
    """`payload` with `LAST_SIGNAL_FIELD` when it is a dead-run halt; the first recorded value stands.

    trap: `halted_at` is the time of writing, so a run dead for weeks and reaped today reads as halted today."""
    kind = payload.get("halted")
    if LAST_SIGNAL_FIELD in payload or not isinstance(kind, str) or not kind.startswith("abandoned"):
        return payload
    prior = _read(record_dir) or {}
    known = prior.get(LAST_SIGNAL_FIELD) if prior.get("halted") == kind and prior.get("status") == STATUS_HALTED else None
    at = known or _last_signal_at(record_dir)
    return {**payload, LAST_SIGNAL_FIELD: at} if at else payload


def payload_is_terminal(marker: dict) -> bool:
    """True when a `halted.json` payload has a terminal status (landed, superseded, closed) or records a chosen abandon
    (`abandon_is_final`, current or in its `history`); an empty or non-dict payload is not terminal.

    A halted `abandoned` marker with another reason (a multi-ask child) is not terminal and keeps its refire."""
    if not isinstance(marker, dict):
        return False
    if marker.get("status") in (STATUS_LANDED, STATUS_SUPERSEDED, STATUS_CLOSED):
        return True
    history = marker.get(HALT_HISTORY_FIELD)
    entries = [marker, *(h for h in history if isinstance(h, dict))] if isinstance(history, list) else [marker]
    return any(abandon_is_final(e.get("halted"), e.get(HALT_REASON_FIELD)) for e in entries)


def marker_is_terminal(record_dir: Path) -> bool:
    """True when `record_dir`'s `halted.json` is terminal (`payload_is_terminal`); an absent or unreadable marker is False."""
    try:
        data = json.loads((Path(record_dir) / HALTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return payload_is_terminal(data) if isinstance(data, dict) else False


def resumed_marker_is_wedged(record_dir: Path, root: Optional[Path] = None) -> bool:
    """True when the run's stage is `halted` (a resume that never moved it) and neither a live headless fire nor a live
    owning session holds the run: its `resumed` marker contradicts the stage and nothing is running. Trap: an
    unreadable fire registry counts as a live fire, and `root` defaults to the repo root two levels above the run dir's
    `state/warp` (or `scratch/warp`) home."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.warm.live_runs import run_owner_holds

    rd = Path(record_dir)
    root = Path(root) if root is not None else rd.parents[2]
    stage = read_run_stage(root, rd.name) or {}
    if stage.get("stage") in ("staged", "executing") and not stage.get("fire_id"):
        return refire_unattached(rd, root) or self_resumed_never_fired(rd, root)
    if stage.get("stage") != "halted":
        return False
    return not fire_live(root, rd.name) and not run_owner_holds(root, rd.name)


def self_resumed_never_fired(record_dir: Path, root: Optional[Path] = None) -> bool:
    """True when a `resumed` marker has nothing behind it: the run's stage is `staged`/`executing` with no `fire_id`,
    no live fire hosts it, no run whose `resumed_from` chain reaches it launched (`_successor_launched`), and the
    marker has stood past `warp_live.MINTED_RUNNER_GRACE_SECONDS` so a refire about to fire is not read as dead.
    The run resumed itself and nothing ran. A live owning session alone is no runner, so it is not consulted. Trap:
    an unreadable fire registry or run record reads as a live fire or a launched successor (False)."""
    import time

    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    rd = Path(record_dir)
    root = Path(root) if root is not None else rd.parents[2]
    marker = _read(rd)
    if marker is None or marker.get("status") != STATUS_RESUMED:
        return False
    stage = read_run_stage(root, rd.name) or {}
    if stage.get("stage") not in ("staged", "executing") or stage.get("fire_id"):
        return False
    try:
        if time.time() - (rd / HALTED_FILE).stat().st_mtime <= warp_live.MINTED_RUNNER_GRACE_SECONDS:
            return False
    except OSError:
        return False
    if fire_live(root, rd.name):
        return False
    sizing = marker.get("sizing_rel") or _recorded_sizing(rd) or _token_sizing(root, rd.name)
    if not isinstance(sizing, str) or not sizing:
        return False
    return not _successor_launched(root, rd.name, sizing)[0]


def reconcile_terminal_fire_stage(record_dir: Path, root: Optional[Path] = None) -> bool:
    """Stamp `halted` over a `staged`/`executing` run-stage whose recorded `fire_id` names a fire that is terminal
    and while no other fire holds the run, so a dead fire's marker cannot withhold the next stage. True when it
    stamped. Trap: the death witness is the stage's own fire record read as gone (a missing, unreadable or live
    record is no witness), and an unreadable fire registry counts as a live fire, so both keep the stage as is.
    Runs under the run-stage lock; `root` defaults as in `resumed_marker_is_wedged`."""
    from coordinator_core.ops.dispatch_emit.ask_contract import _locks_run_stage, read_run_stage
    from coordinator_core.ops.dispatch_emit.halt_driver_liveness import GONE, halt_driver_state

    rd = Path(record_dir)
    root = Path(root) if root is not None else rd.parents[2]

    @_locks_run_stage()
    def _reconcile(record_path: Path) -> bool:
        stage = read_run_stage(root, rd.name) or {}
        fire_id = stage.get("fire_id")
        if stage.get("stage") not in ("staged", "executing") or not isinstance(fire_id, str) or not fire_id:
            return False
        if halt_driver_state(root, rd.name, {HALT_FIRE_FIELD: fire_id})["state"] != GONE or fire_live(root, rd.name):
            return False
        stamp_run_stage_at(record_path, "halted")
        return (read_run_stage(root, rd.name) or {}).get("stage") == "halted"

    return _reconcile(rd)


def refire_unattached(record_dir: Path, root: Optional[Path] = None) -> bool:
    """True when the run's newest `refire-launches.jsonl` line launched a refire that no fire ever attached to and
    no live owning session holds the run: the refire was refused after its door wrote. Trap: an unreadable fire
    registry counts as a live fire (False), and `root` defaults as in `resumed_marker_is_wedged`."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record
    from coordinator_core.warm.live_runs import run_owner_holds

    rd = Path(record_dir)
    root = Path(root) if root is not None else rd.parents[2]
    launcher = halt_resume_record.latest_launcher(rd)
    if launcher is None:
        return False
    return not fire_live(root, rd.name, since=launcher["launched_at"]) and not run_owner_holds(root, rd.name)


def _successor_launched(root: Path, run_id: str, sizing_rel: str) -> tuple:
    """True when a run whose `resumed_from` chain reaches `run_id` is past stage `minted` or hosted by a live fire.
    Candidates are the sizing's `warp-<stem>-*` runs and the `ask-*` runs minted after `run_id`. A successor still
    at `minted` with no fire never launched. Unreadable records read as launched (unknown holds).
    Returns `(launched, stranded)`: whether any successor launched, and the count still at `minted`, fireless and
    older than `warp_live.MINTED_RUNNER_GRACE_SECONDS`."""
    import time
    from pathlib import PurePosixPath

    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE, read_run_stage

    base = root / RECORD_DIR_ROOT
    stranded = 0
    prefix = f"warp-{PurePosixPath(_norm(sizing_rel)).stem}-"
    try:
        names = [
            e.name for e in os.scandir(base)
            if e.is_dir() and e.name != run_id and (e.name.startswith(prefix) or (e.name.startswith("ask-") and e.name > run_id))
        ]
    except OSError:
        return True, 0
    for name in names:
        try:
            if not _resumes(base, name, run_id):
                continue
            stage = (read_run_stage(root, name) or {}).get("stage")
            if stage not in (None, "minted") or fire_live(root, name):
                return True, 0
            stamped = (base / name / RUN_STAGE_FILE).stat().st_mtime
            stranded += time.time() - stamped > warp_live.MINTED_RUNNER_GRACE_SECONDS
        except (OSError, ValueError):
            return True, 0
    return False, stranded


def reconcile_phantom_resumed(record_dir: Path, root: Optional[Path] = None) -> bool:
    """Rewrite a phantom `resumed` marker `halted` with its sizing, so the run is resumable again. Phantom means the
    marker reads `resumed`, no fire hosts the run, no successor launched, and either the run's stage is still `minted`
    with no launch since the marker (`warp_live.run_has_no_runner`) or a successor it resumed stands stranded at
    `minted` past the launch grace. `sizing_rel` comes from the marker, else the run.json, manifest or token. True
    when the marker was rewritten. Never writes `requirements.md` or notes; never raises OSError."""
    from coordinator_core import warp_live

    rd = Path(record_dir)
    root = Path(root) if root is not None else rd.parents[2]
    try:
        marker = _read(rd)
        if marker is None or marker.get("status") != STATUS_RESUMED or fire_live(root, rd.name):
            return False
        sizing = marker.get("sizing_rel") or _recorded_sizing(rd) or _token_sizing(root, rd.name)
        if not isinstance(sizing, str) or not sizing:
            return False
        launched, stranded = _successor_launched(root, rd.name, sizing)
        if launched or not (stranded or warp_live.run_has_no_runner(root, rd.name)):
            return False
        mark_halted(rd, sizing, {**marker, "sizing_rel": _norm(sizing)})
    except OSError:
        return False
    return True


def _recorded_sizing(rd: Path) -> Optional[str]:
    """The `sizing_rel` the run's `run.json`, else its `manifest.json`, names; None when neither does."""
    for name in ("run.json", "manifest.json"):
        try:
            data = json.loads((rd / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rel = data.get("sizing_rel") if isinstance(data, dict) else None
        if isinstance(rel, str) and rel:
            return rel
    return None


def _token_sizing(root: Path, run_id: str) -> Optional[str]:
    """The sizing the run's token record names, else None."""
    from coordinator_core.ops.dispatch_emit import run_token

    for record in run_token.held_records(root):
        if record.get("run_id") == run_id and isinstance(record.get("sizing_rel"), str):
            return record["sizing_rel"]
    return None


def rollback_refused_refire(record_dir: Path, root: Optional[Path] = None, tool_use_id: Optional[str] = None) -> bool:
    """Undo the `resumed` flip of a refire that was refused: stamp the matching refire line `refused`, and when the
    marker reads `resumed` with no fire attached since that refire, rewrite it `halted`, stamp the run stage
    `halted` and re-index the halt. True when the marker was rolled back; False (idempotent) otherwise. Never
    raises OSError."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    rd = Path(record_dir)
    root = Path(root) if root is not None else rd.parents[2]
    try:
        launcher = halt_resume_record.latest_launcher(rd)
        halt_resume_record.mark_refire_refused(rd, tool_use_id)
        marker = _read(rd)
        if marker is None or marker.get("status") != STATUS_RESUMED:
            return False
        since = launcher["launched_at"] if launcher else None
        if fire_live(root, rd.name, since=since):
            return False
        _write(rd, {**marker, "status": STATUS_HALTED})
    except OSError:
        return False
    stamp_run_stage_at(rd, "halted")
    _index_call("add_run", rd, halted_withheld(rd), sizing_rel=marker.get("sizing_rel"))
    return True


def repair_marker(record_dir: Path, root: Optional[Path] = None) -> Optional[dict]:
    """Rewrite a halted or resumed marker whose on-disk `sizing_rel` is null with the repaired value, and a `resumed`
    marker the run stage contradicts (`resumed_marker_is_wedged`) back to `halted`; the repaired marker, or None when
    the marker is absent, unreadable, already names a sizing and agrees with the stage, or no source can repair it."""
    try:
        data = json.loads(_marker_text(record_dir))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    wedged = data.get("status") == STATUS_RESUMED and resumed_marker_is_wedged(Path(record_dir), root)
    if wedged:
        data = {**data, "status": STATUS_HALTED}
    if not data.get("sizing_rel"):
        data = _with_sizing(Path(record_dir), data)
        if not data.get("sizing_rel") and not wedged:
            return None
    elif not wedged:
        return None
    _write(Path(record_dir), data)
    if wedged:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

        rd = Path(record_dir)
        if (read_run_stage(Path(root) if root is not None else rd.parents[2], rd.name) or {}).get("stage") != "halted":
            stamp_run_stage_at(rd, "halted")
            _index_call("add_run", rd, halted_withheld(rd), sizing_rel=data.get("sizing_rel"))
    return data


UNREADABLE_HALT_RECORD = "unreadable-halt-record"


class UnreadableHaltRecord(ValueError):
    """A halt marker that exists but cannot be read; `reason` names the run dir it came from."""

    def __init__(self, run_id: str, detail: str = "") -> None:
        self.run_id = run_id
        self.reason = f"{UNREADABLE_HALT_RECORD}:{run_id}"
        super().__init__(f"{self.reason} {detail}".strip())


def read_strict_run(record_dir: Path) -> Optional[dict]:
    """`read_strict` raising `UnreadableHaltRecord` (run_id = the record dir's name) on a corrupt marker."""
    try:
        return read_strict(Path(record_dir))
    except ValueError as exc:
        raise UnreadableHaltRecord(Path(record_dir).name, str(exc)) from exc


def _read_test_leg(record_dir: Path) -> Optional[dict]:
    """The record dir's `test-leg.json` object; None when absent, unreadable or not an object.
    Read through the open `call_io_scope`; inside `bounded_marker_reads` a stall raises `IoIndeterminate`."""
    try:
        raw = call_io_scope.read_bytes(Path(record_dir) / "test-leg.json", bounded=_BOUNDED_MARKER_READS.get())
        record = json.loads(raw.decode("utf-8")) if raw is not None else None
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _fixture_edits(record_dir: Path, record: object = None) -> list:
    """The run's `test-leg.json` `flagged_fixture_edits` (a later leg changed the file of a test an earlier leg
    recorded failing); [] when the record is absent, unreadable or flags none. Advisory: never a refusal.
    `record` is the leg object the caller already read; None reads it here."""
    if record is None:
        record = _read_test_leg(record_dir)
    edits = record.get(HALT_FIXTURE_EDITS_KEY) if isinstance(record, dict) else None
    return [e for e in edits if isinstance(e, dict)] if isinstance(edits, list) else []


#: Halt-record field naming the sha256 of the staged `manifest.json` a REGISTER-ROWS-UNCLAIMED reason was judged against.
HALT_JUDGED_MANIFEST_FIELD = "judged_manifest_sha256"
#: Halt-record field listing the register rows an earlier unclaimed reason named that the current stage now claims.
HALT_UNCLAIMED_RESOLVED_FIELD = "register_rows_now_claimed"
_UNCLAIMED_IDS = re.compile(r"register row\(s\)\s*(\[[^\]]*\]|[^:;]*?)(?=\s+(?:still|omits|in register_claims)\b|[;:.]|$)")


def _unclaimed_ids_named(reason: str) -> tuple[list, Optional["re.Match"]]:
    """`(ids, match)`: the register row ids a REGISTER-ROWS-UNCLAIMED `reason` names and the span they sit in."""
    m = _UNCLAIMED_IDS.search(reason)
    if m is None:
        return [], None
    raw = m.group(1).strip()
    if raw.startswith("["):
        try:
            ids = [str(i) for i in json.loads(raw)]
        except ValueError:
            ids = []
    else:
        ids = [p.strip() for p in raw.split(",") if p.strip()]
    return ids, m


def _stage_claimed_rows(record_dir: Path, plan_rel: object) -> tuple[Optional[str], set]:
    """`(manifest_sha256, claimed ids)` of the run's current staged `manifest.json` (every row's `register_rows`) and the
    plan's `register_claims.rows`; `(None, set())` when no manifest is staged, so nothing can be judged against it."""
    try:
        raw = (Path(record_dir) / "manifest.json").read_bytes()
        manifest = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        return None, set()
    claimed: set = set()
    for row in (manifest.get("rows") if isinstance(manifest, dict) else None) or []:
        if isinstance(row, dict):
            claimed.update(str(r) for r in row.get("register_rows") or ())
    root = _root_of(Path(record_dir))
    if root is not None and isinstance(plan_rel, str) and plan_rel:
        from coordinator_core.frontmatter.primitives import split_frontmatter
        from coordinator_core.ops import requirement_register as rr

        try:
            split = split_frontmatter((root / plan_rel).read_text(encoding="utf-8"))
        except OSError:
            split = None
        if split is not None:
            claimed.update(rr.plan_claims(split.fm_text)[1])
    return hashlib.sha256(raw).hexdigest(), claimed


def _judge_unclaimed_reason(record_dir: Path, payload: dict) -> dict:
    """`payload` with a REGISTER-ROWS-UNCLAIMED reason judged against the current staged manifest and plan claims: only
    rows still unclaimed stay named; rows the stage now claims drop out (listed under `register_rows_now_claimed`), and
    when none remain the reason is the halt kind's own, never the resolved refusal. Stamps `judged_manifest_sha256`.
    A reason that is not that refusal, or a run with no staged manifest, is returned unchanged."""
    from coordinator_core.ops.dispatch_emit.ask_contract import REGISTER_ROWS_UNCLAIMED_REFUSAL

    reason = payload.get(HALT_REASON_FIELD)
    if not (isinstance(reason, str) and REGISTER_ROWS_UNCLAIMED_REFUSAL in reason):
        return payload
    ids, match = _unclaimed_ids_named(reason)
    if not ids or match is None:
        return payload
    prior = _read(Path(record_dir)) or {}
    sha, claimed = _stage_claimed_rows(record_dir, payload.get(HALT_PLAN_FIELD) or prior.get(HALT_PLAN_FIELD))
    if sha is None:
        return payload
    out = {**payload, HALT_JUDGED_MANIFEST_FIELD: sha}
    still = [i for i in ids if i not in claimed]
    if len(still) == len(ids):
        return out
    out[HALT_UNCLAIMED_RESOLVED_FIELD] = [i for i in ids if i in claimed]
    if still:
        out[HALT_REASON_FIELD] = reason[: match.start(1)] + ", ".join(still) + reason[match.end(1):]
    else:
        out[HALT_REASON_FIELD] = (
            f"{halt_reason_for(str(payload.get('halted') or ''))}; the register rows an earlier reason named as unclaimed "
            f"({', '.join(ids)}) are claimed by the current staged manifest {sha[:12]}"
        )
    return out


#: Marker fields that hold prose. `halted` is a kind other records compare by equality, and commands stay as typed.
_PROSE_FIELDS = frozenset({"reason", "detail", "evidence", "remaining"})


def _repo_relative_prose(payload: dict, root: Optional[Path]) -> dict:
    """`payload` with each `<root>/` in a prose field, in either separator, cut to the repo-relative path."""
    if root is None:
        return payload
    parts = [re.escape(p) for p in re.split(r"[\\/]+", os.fspath(root).rstrip("\\/"))]
    under_root = re.compile(r"(?<![\w.\-])" + r"[\\/]+".join(parts) + r"[\\/]+(?=[\w.])", re.IGNORECASE if os.name == "nt" else 0)

    def _walk(value: object, prose: bool) -> object:
        if isinstance(value, str):
            return under_root.sub("", value) if prose else value
        if isinstance(value, dict):
            return {k: _walk(v, k in _PROSE_FIELDS) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_walk(v, prose) for v in value]
        return value

    return _walk(payload, False)


def _same_halt(held_raw: bytes, payload: dict, computed_command: bool, *, ignore: tuple = ()) -> bool:
    """True when the marker bytes `held_raw` state the halt in `payload`, `halted_at` and `test_leg.current_head`
    aside, `resume_command` too when the writer computed it, and the fields in `ignore`."""
    if payload.get("status") != STATUS_HALTED:
        return False
    try:
        held = json.loads(held_raw.decode("utf-8"))
        new = json.loads(json.dumps(payload))
    except ValueError:
        return False
    if not isinstance(held, dict):
        return False
    for marker in (held, new):
        for field in (HALTED_AT_FIELD, *ignore):
            marker.pop(field, None)
        if computed_command:
            marker.pop(HALT_RESUME_COMMAND_FIELD, None)
        if isinstance(marker.get("test_leg"), dict):
            marker["test_leg"].pop("current_head", None)
    return held == new


#: One halt landing writes the marker twice: without `run_artifacts`, then with them again. Marker path -> `(bytes the
#: first write put down, bytes it replaced)`, so the second write can put an unchanged record back.
_ARTIFACTS_DROPPED: dict = {}
_ARTIFACTS_DROPPED_CAP = 64


def _marker_bytes(target: Path, payload: dict, computed_command: bool) -> Optional[bytes]:
    """The bytes `target` must hold for `payload`, or None when it already states this halt.

    `halted_at`, `test_leg.current_head` and a computed `resume_command` follow the call and the tip, so rewriting for
    them alone would make a rerun of a landed halt commit again. A command a caller set is a change."""
    key = os.fspath(target)
    dropped = _ARTIFACTS_DROPPED.pop(key, None)
    try:
        held = target.read_bytes()
    except OSError:
        held = None
    if held is not None:
        if _same_halt(held, payload, computed_command):
            return None
        if dropped is not None and dropped[0] == held and _same_halt(dropped[1], payload, computed_command):
            return dropped[1]
    # Set fresh, never kept: callers write `{**marker, ...}`, and a carried stamp would rank a rewrite as older.
    stamped = {**payload, HALTED_AT_FIELD: datetime.now(timezone.utc).isoformat(timespec="microseconds")}
    out = (json.dumps(stamped, indent=2) + "\n").encode("utf-8")
    if (
        held is not None
        and HALT_RUN_ARTIFACTS_FIELD not in payload
        and _same_halt(held, payload, computed_command, ignore=(HALT_RUN_ARTIFACTS_FIELD,))
    ):
        if len(_ARTIFACTS_DROPPED) >= _ARTIFACTS_DROPPED_CAP:
            _ARTIFACTS_DROPPED.clear()
        _ARTIFACTS_DROPPED[key] = (out, held)
    return out


def _write(record_dir: Path, payload: dict, *, mirror: bool = True, computed_command: bool = False) -> Path:
    """Write `halted.json`; a `halted` payload with withheld paths is mirrored to the index unless `mirror=False`.
    A halted payload's REGISTER-ROWS-UNCLAIMED reason is judged against the current staged manifest first."""
    target = record_dir / HALTED_FILE
    if not payload.get("sizing_rel"):
        payload = _with_sizing(Path(record_dir), payload, _read(Path(record_dir)))
    if payload.get("status") == STATUS_HALTED:
        payload = _with_last_signal(Path(record_dir), payload)
        payload = _judge_unclaimed_reason(Path(record_dir), payload)
        from coordinator_core.ops.dispatch_emit import test_leg_freshness

        leg = _read_test_leg(record_dir)
        payload = {**payload, "test_leg": test_leg_freshness.halt_stamp(record_dir, record=leg)}
        edits = _fixture_edits(record_dir, leg)
        if edits:
            payload = {**payload, HALT_FIXTURE_EDITS_FIELD: edits}
    payload = _repo_relative_prose(payload, _root_of(Path(record_dir)))
    from coordinator_core.ops.dispatch_emit.ask_contract import run_stage_section

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(run_stage_section(Path(record_dir)))
        except OSError:
            # A stalled admission cannot suppress durable halt evidence.
            pass
        marker_bytes = _marker_bytes(target, payload, computed_command)
        if marker_bytes is not None:
            payload = json.loads(marker_bytes)
            atomic_write_bytes(target, marker_bytes)
    call_io_scope.invalidate(path=target)
    from coordinator_core.ops.dispatch_emit import halted_withheld_index

    halted_withheld_index.forget_fresh()
    _track_lookup(Path(record_dir), payload)
    root = _root_of(Path(record_dir))
    if root is not None:
        halted_withheld_index.record_claim(root, Path(record_dir).name)
    if mirror and payload.get("status") == STATUS_HALTED and _withheld_of(payload):
        _index_call("add_run", Path(record_dir), _withheld_of(payload), sizing_rel=payload.get("sizing_rel") or None)
    return target


#: Machine-local lookup index: `<LOOKUP_INDEX_DIR>/<sha1(sizing_rel)[:16]>/<run_id>`, one empty file per run whose
#: marker is `halted` or `resumed` for that sizing. `_write` is the one writer of `halted.json`, so every transition
#: (halt, `resumed` rewrite, re-halt, landed, closed, superseded) lands here; a per-run file makes each one a single
#: atomic create or unlink, so peers never lose each other's update. The index answers "does any run hold this
#: sizing?" and which `ask-*` runs to read; supersession by a newer run is still decided from the run dir names.
LOOKUP_INDEX_DIR = ".coordinator-local/halted-run-lookup"


def _lookup_key(sizing_rel: str) -> str:
    """Keyed on the sizing's stem, so a sizing that moved between `state/sizings/` and its month subdir keeps its runs."""
    return hashlib.sha1(PurePosixPath(_norm(sizing_rel)).stem.encode("utf-8")).hexdigest()[:16]


_ROOT_OF: dict = {}  # str(record dir) -> repo root; a layout answer, stable for the process
_ROOT_OF_CAP = 8192


def _root_or_parent(record_dir: Path) -> Path:
    """`_root_of`, else the record dir's parent: a nonstandard layout never resolves against the cwd."""
    return _root_of(record_dir) or record_dir.parent


def _root_of(record_dir: Path) -> Optional[Path]:
    """The repo root of a `<root>/<RECORD_DIR_ROOT>/<run>` dir, None for any other layout. A hot per-run call of
    the claim pass: an exact-spelling string match answers without building `Path` parents."""
    key = os.fspath(record_dir)
    if key in _ROOT_OF:
        return _ROOT_OF[key]
    posix = key.replace("\\", "/").rstrip("/")
    name = posix.rsplit("/", 1)[-1]
    tail = "/" + RECORD_DIR_ROOT + "/" + name
    if posix.endswith(tail) and len(posix) > len(tail):
        root: Optional[Path] = Path(key[: len(key.rstrip("\\/")) - len(tail)])
    else:
        rd = Path(record_dir)
        try:
            root = rd.parents[len(PurePosixPath(RECORD_DIR_ROOT).parts)]
        except IndexError:
            root = None
        if root is not None and root / RECORD_DIR_ROOT / rd.name != rd:
            root = None
    if len(_ROOT_OF) >= _ROOT_OF_CAP:
        _ROOT_OF.clear()
    _ROOT_OF[key] = root
    return root


def _track_lookup(record_dir: Path, payload: dict) -> None:
    """Mirror the marker just written into the lookup index; best-effort, the marker is the truth."""
    sizing = payload.get("sizing_rel")
    root = _root_of(record_dir)
    if not isinstance(sizing, str) or not sizing or root is None or not safe_id(record_dir.name):
        return
    _put_bound(root, record_dir.name, sizing, _halt_snapshot(payload))
    _submit(_Op(
        "entry", root / LOOKUP_INDEX_DIR / _lookup_key(sizing), record_dir.name,
        present=payload.get("status") in (STATUS_HALTED, STATUS_RESUMED),
    ))


#: invariant: tracking-index writes run on one daemon writer thread, never the caller; index reads overlay the pending
#: ops (`_overlay_names`, `_pending_halt`). Under pytest ops run inline unless `_force_async`; a full queue drops the op.
_DEFER_QUEUE_MAX = 4096
_DEFER_FLUSH_AT_EXIT_SECS = 0.5
_force_async = False


class _Op:
    """One tracking-index write: `put` (bound-dir run entry, plus `halt` bytes when not None), `rm` (drop a bound-dir
    marker `.halt` and/or run entry), or `entry` (create or remove a lookup-index entry)."""

    __slots__ = ("kind", "d", "name", "halt", "present", "rm_halt", "rm_run", "seq")

    def __init__(
        self, kind: str, d: Path, name: str, *, halt: Optional[bytes] = None, present: bool = True,
        rm_halt: bool = False, rm_run: bool = False,
    ) -> None:
        self.kind, self.d, self.name = kind, os.fspath(d), name
        self.halt, self.present, self.rm_halt, self.rm_run = halt, present, rm_halt, rm_run
        self.seq = 0


_defer_lock = threading.Lock()
_defer_seq = 0
_defer_queue: "Optional[queue.Queue]" = None
#: (dir, name) -> (seq, present) / (seq, halt dict or None for removed): the not-yet-landed state of each touched file.
_pend_names: dict = {}
_pend_halt: dict = {}
_pend_dirs: dict = {}


def _deferring() -> bool:
    return _force_async or "pytest" not in sys.modules


def _mtime_ns(path: Path) -> Optional[int]:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _exec(op: _Op) -> None:
    """Land one op on disk; best-effort."""
    d = Path(op.d)
    # A `.runs` folder whose time this op moves gets a new halts-index line.
    bound = op.kind in ("put", "rm") and d.name.endswith(BOUND_DIR_SUFFIX)
    before = _mtime_ns(d) if bound else None
    try:
        if op.kind == "put":
            d.mkdir(parents=True, exist_ok=True)
            (d / op.name).touch()
            if op.halt is not None:
                atomic_write_bytes(d / (op.name + BOUND_HALT_SUFFIX), op.halt, preserve_mode=False)
        elif op.kind == "rm":
            if op.rm_halt:
                (d / (op.name + BOUND_HALT_SUFFIX)).unlink(missing_ok=True)
            if op.rm_run:
                (d / op.name).unlink(missing_ok=True)
        elif op.present:
            d.mkdir(parents=True, exist_ok=True)
            (d / op.name).touch()
        else:
            (d / op.name).unlink(missing_ok=True)
    except OSError:
        pass
    if bound and _mtime_ns(d) != before:
        from coordinator_core.ops.dispatch_emit import halts_index

        halts_index.note_folder(d.parents[len(PurePosixPath(LOOKUP_INDEX_DIR).parts)], d)


def _settle(op: _Op) -> None:
    """Drop `op`'s overlay entries unless a later op has replaced them."""
    key = (op.d, op.name)
    with _defer_lock:
        if key in _pend_names and _pend_names[key][0] == op.seq:
            del _pend_names[key]
        if key in _pend_halt and _pend_halt[key][0] == op.seq:
            del _pend_halt[key]
        n = _pend_dirs.get(op.d, 0) - 1
        if n > 0:
            _pend_dirs[op.d] = n
        else:
            _pend_dirs.pop(op.d, None)


def _defer_worker(q: "queue.Queue") -> None:
    while True:
        op = q.get()
        try:
            _exec(op)
        except Exception:
            pass
        finally:
            _settle(op)
            q.task_done()


def _submit(op: _Op) -> None:
    """Hand `op` to the writer thread, recording its pending state first so reads see it; inline when not deferring."""
    global _defer_seq, _defer_queue
    if not _deferring():
        _exec(op)
        return
    with _defer_lock:
        _defer_seq += 1
        op.seq = _defer_seq
        key = (op.d, op.name)
        if op.kind == "put":
            _pend_names[key] = (op.seq, True)
            if op.halt is not None:
                _pend_halt[key] = (op.seq, json.loads(op.halt))
        elif op.kind == "rm":
            if op.rm_run:
                _pend_names[key] = (op.seq, False)
            if op.rm_halt:
                _pend_halt[key] = (op.seq, None)
        else:
            _pend_names[key] = (op.seq, op.present)
        _pend_dirs[op.d] = _pend_dirs.get(op.d, 0) + 1
        if _defer_queue is None:
            _defer_queue = queue.Queue(maxsize=_DEFER_QUEUE_MAX)
            threading.Thread(
                target=_defer_worker, args=(_defer_queue,), daemon=True, name="halted-run-tracking-writer"
            ).start()
            atexit.register(flush_deferred, _DEFER_FLUSH_AT_EXIT_SECS)
        q = _defer_queue
    try:
        q.put_nowait(op)
    except queue.Full:
        _settle(op)


def flush_deferred(timeout: float) -> None:
    """Wait up to `timeout` seconds for queued tracking writes to land; never raises."""
    q = _defer_queue
    if q is None:
        return
    done = threading.Event()
    threading.Thread(target=lambda: (q.join(), done.set()), daemon=True).start()
    done.wait(timeout)


def _overlay_names(d: Path, names: set) -> set:
    """`names` (a listing of `d`) with the pending creates and removals applied."""
    if not _pend_names:
        return names
    key = os.fspath(d)
    with _defer_lock:
        pending = [(n, present) for (pd, n), (_, present) in _pend_names.items() if pd == key]
    for n, present in pending:
        (names.add if present else names.discard)(n)
    return names


def _pending_halt(d: Path, name: str) -> "tuple[bool, Optional[dict]]":
    """`(True, halt)` when a write of `name`'s `.halt` is pending (`halt` None when it is a removal)."""
    with _defer_lock:
        hit = _pend_halt.get((os.fspath(d), name))
    return (False, None) if hit is None else (True, hit[1])


def _dir_pending(d: Path) -> bool:
    with _defer_lock:
        return os.fspath(d) in _pend_dirs


def _indexed_runs(repo_root: Path, sizing_rel: str) -> set:
    """Run ids the lookup index holds for the sizing: one listing of its per-sizing dir, never a scan of the record root.
    Trap: an `ask-*` halt written before the index existed is absent here and is not back-filled."""
    d = Path(repo_root) / LOOKUP_INDEX_DIR / _lookup_key(sizing_rel)
    try:
        names = set(os.listdir(d))
    except OSError:
        names = set()
    return _overlay_names(d, names)


#: Bound-run index, beside the lookup dir: `<LOOKUP_INDEX_DIR>/<sha1(full normalized sizing_rel)[:16]>.runs/` holds an
#: empty `<run_id>` per run whose `run.json` or `halted.json` binds that sizing, plus `<run_id>.halt` (the marker's
#: `HALT_INDEX_FIELDS`, rewritten by every `_write`). `requirements_ledger._write_run` writes `<run_id>`, `_write` both,
#: so `bound_runs` answers from one listing. Keyed on the full path (not the stem) so the set equals the scan's.
BOUND_DIR_SUFFIX = ".runs"
BOUND_HALT_SUFFIX = ".halt"
BOUND_FILLED = ".filled"
#: `<run_id>.earlier` in a sizing's bound dir: the run lists that sizing in its `earlier_sizings`. `bound_runs` skips it.
BOUND_EARLIER_SUFFIX = ".earlier"
BOUND_EARLIER_FILLED = ".filled-earlier"
HALT_INDEX_FIELDS = (
    "status", "halted", HALT_REASON_FIELD, HALT_RUN_BASE_FIELD, HALT_NEXT_ACTION_FIELD, HALT_RELEASED_FIELD,
    REVISED_AT_FIELD, REVISED_CONSUMED_FIELD, "sha",
)


def _bound_dir(root: Path, sizing_rel: str) -> Path:
    key = hashlib.sha1(_norm(sizing_rel).encode("utf-8")).hexdigest()[:16]
    return Path(root) / LOOKUP_INDEX_DIR / (key + BOUND_DIR_SUFFIX)


def _halt_snapshot(payload: dict) -> dict:
    return {k: payload[k] for k in HALT_INDEX_FIELDS if k in payload}


def _put_bound(root: Path, run_id: str, sizing_rel: str, halt: Optional[dict]) -> None:
    """Record `run_id` as bound to `sizing_rel`, and its halt fields when `halt` is not None; best-effort, the run
    record is the truth."""
    _submit(_Op(
        "put", _bound_dir(root, sizing_rel), run_id,
        halt=None if halt is None else json.dumps(halt, sort_keys=True).encode("utf-8"),
    ))


def track_run_binding(record_dir: Path, sizing_rel: object, *, was: object = None, earlier: object = None) -> None:
    """Mirror a `run.json` write into the bound-run index; `was` is the sizing the run was bound to before a rebind,
    `earlier` its `earlier_sizings` (each gets a `<run_id>.earlier` entry, which `bound_runs` never lists)."""
    root = _root_of(Path(record_dir))
    name = Path(record_dir).name
    if root is None or not safe_id(name):
        return
    for since_file in (INDEX_SINCE_FILE, EARLIER_SINCE_FILE):
        _index_since(root, since_file, create=True)
    if isinstance(sizing_rel, str) and sizing_rel:
        _put_bound(root, name, sizing_rel, None)
    for rel in earlier if isinstance(earlier, (list, tuple)) else ():
        if isinstance(rel, str) and rel:
            _submit(_Op("put", _bound_dir(root, rel), name + BOUND_EARLIER_SUFFIX))
    if isinstance(was, str) and was and _norm(was) != _norm(sizing_rel if isinstance(sizing_rel, str) else ""):
        _unbind(root, Path(record_dir), was)


def _unbind(root: Path, record_dir: Path, old: str) -> None:
    """After a rebind away from `old`: drop the index entries of whichever record (marker, run.json) no longer binds it."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    norm = _norm(old)
    d = _bound_dir(root, old)
    marker_binds = _norm(str((_read(record_dir) or {}).get("sizing_rel") or "")) == norm
    run_binds = _norm(str((rl.read_run(record_dir) or {}).get("sizing_rel") or "")) == norm
    if not marker_binds:
        _submit(_Op("rm", d, record_dir.name, rm_halt=True, rm_run=not run_binds))


def _bound_candidate(name: str, floor: str, prefix: str) -> bool:
    """The scan's candidate predicate: `ask-<stamp>` on or after the sizing date, or `warp-<stem>-<stamp>`."""
    if name.startswith("ask-"):
        return bool(_STAMP.fullmatch(name[4:])) and name[4:12] >= floor
    return name.startswith(prefix) and bool(_STAMP.fullmatch(name[len(prefix):]))


def _backfill_bound(root: Path, sizing: str, floor: str, prefix: str) -> dict:
    """One date-floored scan of the record root for runs predating the index: write their entries and the
    `BOUND_FILLED` sentinel (only after a complete scan); returns the runs found. Runs once per sizing per machine."""
    found: dict = {}
    complete = True
    try:
        with os.scandir(Path(root) / RECORD_DIR_ROOT) as it:
            for entry in it:
                if not _bound_candidate(entry.name, floor, prefix):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                except OSError:
                    continue
                dpath = Path(entry.path)
                run_bound, marker = False, None
                try:
                    run = json.loads((dpath / "run.json").read_text(encoding="utf-8"))
                    run_bound = isinstance(run, dict) and isinstance(run.get("sizing_rel"), str) and _norm(run["sizing_rel"]) == sizing
                except (OSError, ValueError):
                    pass
                try:
                    data = json.loads((dpath / HALTED_FILE).read_text(encoding="utf-8"))
                    if isinstance(data, dict) and isinstance(data.get("sizing_rel"), str) and _norm(data["sizing_rel"]) == sizing:
                        marker = _halt_snapshot(data)
                except (OSError, ValueError):
                    pass
                if run_bound or marker is not None:
                    found[entry.name] = marker or {}
                    _put_bound(root, entry.name, sizing, marker)
    except OSError:
        complete = False
    if complete:
        try:
            d = _bound_dir(root, sizing)
            d.mkdir(parents=True, exist_ok=True)
            (d / BOUND_FILLED).touch()
        except OSError:
            pass
    return found


INDEX_SINCE_FILE = ".since"
EARLIER_SINCE_FILE = ".since-earlier"
_SINCE_CACHE: dict = {}  # (str(repo root), since file) -> the date (YYYYMMDD) that index kind began on this machine


def _index_since(root: Path, since_file: str = INDEX_SINCE_FILE, *, create: bool = False) -> str:
    """The date the bound-run index began (`<LOOKUP_INDEX_DIR>/.since`, written once with today's date; the earlier-sizing
    entry kind has its own `EARLIER_SINCE_FILE`). A sizing dated after it has no run that predates the index, so its
    first `bound_runs` call skips the back-fill scan. Only a binding write passes `create`; a lookup that finds no
    file answers today's date and writes nothing."""
    key = (os.fspath(root), since_file)
    got = _SINCE_CACHE.get(key)
    if got is not None:
        return got
    path = Path(root) / LOOKUP_INDEX_DIR / since_file
    today = time.strftime("%Y%m%d")
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    if not re.fullmatch(r"\d{8}", text):
        if not create:
            return today
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "x", encoding="utf-8") as fh:
                fh.write(today)
            text = today
        except FileExistsError:
            try:
                text = path.read_text(encoding="utf-8").strip()
            except OSError:
                text = ""
        except OSError:
            text = ""
        if not re.fullmatch(r"\d{8}", text):
            return today
    if len(_SINCE_CACHE) >= _ROOT_OF_CAP:
        _SINCE_CACHE.clear()
    _SINCE_CACHE[key] = text
    return text


def indexed_run_names(repo_root: Path, sizing_rel: str) -> list:
    """Run ids the bound-run index lists for the sizing: one listing, no back-fill and no record read. A lead only:
    it can name a run whose record is gone or halted elsewhere, and misses a run that arrived by another route."""
    d = _bound_dir(Path(repo_root), str(sizing_rel))
    try:
        names = set(os.listdir(d))
    except OSError:
        names = set()
    return sorted(
        n for n in _overlay_names(d, names)
        if not n.startswith(".") and not n.endswith((BOUND_HALT_SUFFIX, BOUND_EARLIER_SUFFIX))
    )


def bound_runs(repo_root: Path, sizing_rel: str) -> dict:
    """`{run_id: halt fields}` of every run whose `run.json` or `halted.json` binds `sizing_rel`, newest-name last, from
    one listing of the sizing's index dir plus one small read per halted run; the halt fields are `HALT_INDEX_FIELDS`
    (`{}` for a run with no marker). Same candidate set as the scan it replaces (`ask-*` on or after the sizing's
    date, `warp-<stem>-*`); an undated sizing answers `{}`. The first call for a sizing whose index was never filled
    scans the record root once to back-fill runs that predate the index; later calls never touch it.
    Trap: the index is machine-local and written only by `_write` and `requirements_ledger._write_run`; a run dir that
    arrives after the fill by any other route (git pull, hand-copied record) is not seen until its index dir is deleted."""
    root = Path(repo_root)
    sizing = _norm(str(sizing_rel))
    stem = PurePosixPath(sizing).stem
    dated = _DATE_PREFIX.match(stem)
    if dated is None:
        return {}
    floor, prefix = "".join(dated.groups()), f"warp-{stem}-"
    d = _bound_dir(root, sizing)
    try:
        names = set(os.listdir(d))
    except OSError:
        names = set()
    names = _overlay_names(d, names)
    if BOUND_FILLED not in names and floor <= _index_since(root):
        return dict(sorted(_backfill_bound(root, sizing, floor, prefix).items()))
    out: dict = {}
    for name in sorted(names):
        if name == BOUND_FILLED or name.endswith(BOUND_HALT_SUFFIX) or not _bound_candidate(name, floor, prefix):
            continue
        halt: dict = {}
        pending, pending_halt = _pending_halt(d, name)
        if pending:
            halt = pending_halt or {}
        elif (name + BOUND_HALT_SUFFIX) in names:
            try:
                got = json.loads((d / (name + BOUND_HALT_SUFFIX)).read_text(encoding="utf-8"))
                halt = got if isinstance(got, dict) else {}
            except (OSError, ValueError):
                halt = {}
        try:
            if (root / RECORD_DIR_ROOT / name).is_dir():
                out[name] = halt
        except OSError:
            continue
    return out


def _backfill_earlier(root: Path, sizing: str, tokens: set) -> list:
    """One scan of the record root for runs predating the `.earlier` entries: write an entry for each run (name holding
    one of `tokens`) whose `run.json` lists `sizing` in `earlier_sizings`, then `BOUND_EARLIER_FILLED` (only after a
    complete scan). Runs once per sizing per machine."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    found: list = []
    complete = True
    try:
        with os.scandir(Path(root) / RECORD_DIR_ROOT) as it:
            for entry in it:
                if not safe_id(entry.name) or not any(t in entry.name for t in tokens):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                    rec = rl.read_run(Path(entry.path)) or {}
                except (OSError, ValueError):
                    continue
                if any(isinstance(r, str) and _norm(r) == sizing for r in rec.get(rl.EARLIER_SIZINGS_FIELD) or ()):
                    found.append(entry.name)
                    _submit(_Op("put", _bound_dir(root, sizing), entry.name + BOUND_EARLIER_SUFFIX))
    except OSError:
        complete = False
    if complete:
        try:
            d = _bound_dir(root, sizing)
            d.mkdir(parents=True, exist_ok=True)
            (d / BOUND_EARLIER_FILLED).touch()
        except OSError:
            pass
    return sorted(found)


def earlier_runs(repo_root: Path, sizing_rel: str, tokens: set) -> Optional[list]:
    """Sorted run ids whose `run.json` lists `sizing_rel` in `earlier_sizings` (names holding one of `tokens`), from one
    listing of the sizing's bound dir; None for an undated sizing, whose caller keeps its own scan. A first call for a
    sizing dated on or before `EARLIER_SINCE_FILE`'s date and not yet filled scans the record root once.
    Trap: the entry kind is written only by `track_run_binding`, so a run written by another route is not seen until
    the sizing's bound dir is deleted; the caller re-reads each run's record, so a stale entry never adds a run."""
    root = Path(repo_root)
    sizing = _norm(str(sizing_rel))
    dated = _DATE_PREFIX.match(PurePosixPath(sizing).stem)
    if dated is None:
        return None
    d = _bound_dir(root, sizing)
    try:
        names = set(os.listdir(d))
    except OSError:
        names = set()
    names = _overlay_names(d, names)
    if BOUND_EARLIER_FILLED not in names and "".join(dated.groups()) <= _index_since(root, EARLIER_SINCE_FILE):
        return _backfill_earlier(root, sizing, tokens)
    return sorted(
        n[: -len(BOUND_EARLIER_SUFFIX)] for n in names
        if n.endswith(BOUND_EARLIER_SUFFIX) and any(t in n for t in tokens)
    )


_LISTINGS: dict = {}  # str(record root) -> (root mtime_ns, sorted subdir names)
_LISTINGS_CAP = 8
_LISTING_SETTLE_NS = 2_000_000_000


def _dir_names_with_prefix(root: Path, prefix: str) -> Optional[list]:
    """Sorted names of the subdirs of `root` that start with `prefix`; None on an unreadable root.

    The listing of a record root of 10k+ run dirs is the dominant cost of every lookup, so it is kept per
    process keyed on the root's mtime (any create, rename or removal of an entry moves it) and a prefix is
    answered by bisect. Trap: a listing is kept only once the mtime is `_LISTING_SETTLE_NS` older than now,
    so a coarse-granularity filesystem cannot hide an entry created in the same tick."""
    key = os.fspath(root)
    try:
        mtime = os.stat(key).st_mtime_ns
    except OSError:
        _LISTINGS.pop(key, None)
        return None
    held = _LISTINGS.get(key)
    if held is not None and held[0] == mtime:
        names = held[1]
    else:
        from coordinator_core.ops import warp_run_deliverable as wrd

        entries = wrd.listing(Path(key))
        if entries is None:
            return None
        names = sorted(e.name for e in entries if e.is_dir)
        if time.time_ns() - mtime >= _LISTING_SETTLE_NS:
            if len(_LISTINGS) >= _LISTINGS_CAP and key not in _LISTINGS:
                _LISTINGS.clear()
            _LISTINGS[key] = (mtime, names)
        else:
            _LISTINGS.pop(key, None)
    out = []
    for i in range(bisect.bisect_left(names, prefix), len(names)):
        if not names[i].startswith(prefix):
            break
        out.append(names[i])
    return out


def _bound_warp_names(repo_root: Path, sizing_norm: str, prefix: str) -> Optional[list]:
    """Sorted `<prefix><stamp>` names of the runs `bound_runs` holds for a dated sizing; None for an undated one, or one
    dated before the index began whose index is not filled yet. That caller lists the record root: an older run's marker
    can name the sizing at a path it has since moved from, and only its dir name still ties them."""
    dated = _DATE_PREFIX.match(PurePosixPath(sizing_norm).stem)
    if dated is None:
        return None
    root = Path(repo_root)
    if "".join(dated.groups()) <= _index_since(root) and not (_bound_dir(root, sizing_norm) / BOUND_FILLED).exists():
        return None
    return sorted(n for n in bound_runs(repo_root, sizing_norm) if n.startswith(prefix) and _STAMP.fullmatch(n[len(prefix):]))


def sizing_warp_stamps(repo_root: Path, sizing_rel: str, prefix: str) -> list:
    """Stamps of the `<prefix><stamp>` runs of `sizing_rel`: from `bound_runs` where `_bound_warp_names` answers (no
    listing of the record root), else from the cached record-root listing."""
    bound = _bound_warp_names(Path(repo_root), _norm(sizing_rel), prefix)
    if bound is not None:
        return [n[len(prefix):] for n in bound]
    return _warp_stamps(Path(repo_root) / RECORD_DIR_ROOT, prefix)


def _warp_stamps(root: Path, prefix: str) -> list:
    """Stamps of the `<prefix><stamp>` dirs under `root`, from the cached record-root listing; [] on an unreadable root."""
    names = _dir_names_with_prefix(root, prefix)
    return [n[len(prefix):] for n in names or () if _STAMP.fullmatch(n[len(prefix):])]


def refused_path_entries(record_dir: Path, refused: Optional[list]) -> list:
    """`[{path, measured, landing}]` for each refused path, in the order given, none dropped.

    An entry is a bare path or a dict carrying `path` (and optionally `measured` / `landing`); a missing
    `measured` is read from the run's `measured-rev.json` and a missing `landing` is the path's check-in blob in
    the run's checkout (hash only, no spawn). An unknown blob is None. Independent of the `reason` prose, which
    the compose side cuts at 600 chars. Never raises."""
    rd = Path(record_dir)
    root = _root_of(rd)
    blobs: dict = {}
    try:
        record = json.loads((rd / "measured-rev.json").read_text(encoding="utf-8"))
        raw = record.get("blobs") if isinstance(record, dict) else None
        blobs = raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        pass
    out, seen = [], set()
    for item in refused or ():
        entry = item if isinstance(item, dict) else {"path": item}
        path = entry.get("path")
        if not isinstance(path, str) or not path or path in seen:
            continue
        seen.add(path)
        measured, landing = entry.get("measured"), entry.get("landing")
        if measured is None:
            measured = blobs.get(path)
        if landing is None and root is not None:
            try:
                from coordinator_core.git.commit import checkin_blob_sha

                landing = checkin_blob_sha(root, path)
            except Exception:  # noqa: BLE001 -- an unreadable landing blob is recorded as None, never a failed halt
                landing = None
        out.append({
            "path": path,
            "measured": measured if isinstance(measured, str) else None,
            "landing": landing if isinstance(landing, str) else None,
        })
    return out


_KIND_REASONS = {
    "ledger-check": "the ledger check found rows unstarted or unaccounted for",
    "commit": "the run's commit step did not complete",
    HALT_PARKED: "run parked until its blockers finish or the stop-after phase is resumed",
    HALT_RAG_CORPUS_DOWN: "the project-rag corpus was unavailable; restore it and refire",
    HALT_EXECUTOR_ERROR: "a row's executor threw; a refire re-dispatches the row",
    HALT_PROVIDER_REFUSAL: "the model provider refused a row's turn; PM review decides",
    HALT_JUDGE_MISSING: "the run finished without a terminal judge verdict; refire to record one",
    HALT_REVIEWER_UNREADY: "plan-blitz returned no usable reviewer verdict; a refire can clear it",
    HALT_DEPENDENTS_UNSTARTED: "dependent rows were never started",
    HALT_NO_DISPATCHABLE_EXECUTOR: "unexecuted code rows remain and no executor leg was emitted for any of them",
    HALT_MISALIGNED: "the EM-stated size is M or below but the engine sized the work XL or XXL",
    HALT_SPLIT: "the work was split into several trees and needs a human decision",
    HALT_CITATION_UNBACKED: "the docs-checker cited a call the run's transcripts do not show",
    HALT_RESEARCH: "a research stage halted the run",
    HALT_RESEARCH_BELT: "a research-belt agent matched the run and could not do its job",
    HALT_DESIGN_REVIEW: "the design route needs the PM's recorded design approval",
    HALT_EXEC_REFUSED: "the harness refused the scout's sizing-assemble exec",
    HALT_SCOUT_NO_SHELL_CALL: "the scout made no shell call on two asks, so sizing-assemble never ran",
    HALT_REVIEW_BLOCKED: "the review gate blocked the run",
    HALT_POST_LAND_TRIPWIRE_RED: "a tripwire went red after the run landed",
    "criterion_not_met": "the plan's exit criterion was not met",
    "co_tenant_dependency": "the run depends on a co-tenant run that has not landed",
    "ledger_rows_unstarted": "ledger rows were never started",
    "fire_ended": "the fire ended before the run finished; a refire resumes the kept work",
}


def halt_reason_for(halted: str) -> str:
    """One-line meaning of halt kind `halted`; an unknown kind names the stage. Never "no reason recorded"."""
    return _KIND_REASONS.get(halted) or f"run halted at stage {halted}; the halting stage gave no detail"


#: Equal to `ask_compose.NO_RUN_TOKEN_COMMIT_REASON`; spelled here so a halt never imports `ask_compose`.
NO_RUN_TOKEN_COMMIT_REASON = "commit stage skipped: no run token"


def _reason_with_no_token_recovery(reason: object, resume_command: object) -> object:
    """`reason` with the one-call recovery appended when it is the no-run-token commit skip: that call recomposes the
    run's resume script and carries a token, and the finished rows stay credited. Any other reason is returned as is."""
    if not (isinstance(reason, str) and reason.startswith(NO_RUN_TOKEN_COMMIT_REASON)):
        return reason
    if not (isinstance(resume_command, str) and resume_command) or resume_command in reason:
        return reason
    return f"{reason}; one-call recovery that keeps the finished rows: {resume_command}, then fire the reply's script_path with its fire_args whole"


def nested_refusal_fields(halt: dict) -> dict:
    """Return the nested refusal evidence, including explicitly unknown values."""
    if not isinstance(halt.get("leg"), str) or not halt["leg"]:
        return {}
    fields = ("leg", "exit_code", "committed", "reply")
    return {key: halt[key] for key in fields if key in halt}


def _with_noted_add_writes(record_dir: Path, envelope: dict) -> dict:
    """`envelope` carrying the `add_writes` call for a needed path a run note named; unchanged on any read failure."""
    root = _root_of(record_dir)
    if root is None:
        return envelope
    try:
        from coordinator_core.ops.dispatch_emit import requirements_ledger
        from coordinator_core.ops.dispatch_emit.halt_refire import with_add_writes_route

        return with_add_writes_route(envelope, requirements_ledger.noted_paths(root, record_dir))
    except Exception:  # noqa: BLE001 -- the route hint never blocks a halt record
        return envelope


#: The reason prefix of a halt whose stage reply reached the script without a whole manifest handle.
STAGE_RELAY_GAP_PREFIX = "stage manifest relay is not whole"


def _is_stage_relay_gap(reason: object) -> bool:
    """True for a halt reason naming a stage reply relay that was not whole (its staged manifest is kept on disk)."""
    return isinstance(reason, str) and reason.startswith(STAGE_RELAY_GAP_PREFIX)


def _writer_box() -> Optional[str]:
    """This box's stable id from settings home, minted once; None when settings home is unreadable or unwritable."""
    try:
        from coordinator_core.group_em import box_registry

        return box_registry.ensure_identity()
    except Exception:  # noqa: BLE001 -- an unstamped marker is read as not-ours, never a failed halt
        return None


def write_halt_marker(
    record_dir: Path,
    *,
    halted: str,
    sizing_rel: Optional[str],
    plan_rel: Optional[str] = None,
    blocking: Optional[tuple] = None,
    run_base_sha: Optional[str] = None,
    blocking_items: Optional[list] = None,
    reason: Optional[str] = None,
    next_action: Optional[dict] = None,
    held_rows: Optional[list] = None,
    refused_paths: Optional[list] = None,
    marker_only: bool = False,
    waits_on: object = None,
    nested_refusal: Optional[dict] = None,
    ruling_locations: Optional[list] = None,
    fire_id: Optional[str] = None,
    extra: Optional[dict] = None,
    before_commit: Optional[Callable[[], None]] = None,
) -> Path:
    """Write the `halted` marker into `record_dir` (created if absent); return its path.

    `extra` fields land beside the payload's own keys and never replace one.

    `fire_id` lands as `fire_id` when given. A prior halted marker with a different `halted` cause, or a different
    known fire id, moves into the `history` list (oldest first, capped); the same fire and cause keeps the prior
    history unchanged, so a re-landed halt adds no entry.

    `ruling_locations` (a rulings-gate refusal's hits) lands as `ruling_locations` only when non-empty.

    A `parked` halt always lands `reason`, `waits_on` (blocker run ids, else `{stop_after: plan}`) and a refire
    `next_action` carrying the human text as `detail`; a given `reason` or `waits_on` is kept. Only a stage-wait
    park (blockers) is resumed by the engine: a `stop_after` park's envelope is recorded, never spooled.

    `marker_only` stops after the marker: no `run-stage.json` stamp and no resume build, so a halt of a run
    that may still be live leaves every other file of the run untouched.

    `before_commit` can veto a speculative close by raising under the same stage lock as both writes.

    A halt with no given `reason` lands `halt_reason_for(halted)`, so no marker is written reasonless.

    `plan`, the blocking key, the blocking items, the next_action, the refused paths and the base are written only when given (the base
    only when 40-hex; next_action only when `halt_refire.is_refire_next_action` or `is_exit_next_action` accepts it), so other halts' markers are unchanged.
    `refused_paths` (a landing refusal's differing paths) lands as `refused_paths: [{path, measured, landing}]`, every path kept (`refused_path_entries`).
    """
    halted = true_stop_kind(halted, reason)
    sizing_rel = sizing_rel or _next_action_sizing(Path(record_dir), next_action)
    prior = _read(Path(record_dir)) or {}
    if plan_rel is None:
        plan_rel = _bound_stage_plan(Path(record_dir))
    plan_rel, blocking, blocking_items = _carried_halt_fields(prior, sizing_rel, plan_rel, blocking, blocking_items)
    payload = {
        "status": STATUS_HALTED,
        "halted": halted,
        "sizing_rel": _norm(sizing_rel) if sizing_rel else None,
    }
    if plan_rel:
        payload[HALT_PLAN_FIELD] = _norm(plan_rel)
    if blocking is not None:
        payload[HALT_BLOCKING_FIELD] = list(blocking)
    if blocking_items is not None:
        payload[HALT_BLOCKING_ITEMS_FIELD] = list(blocking_items)
    if held_rows is not None:
        payload[HALT_HELD_ROWS_FIELD] = list(held_rows)
    if reason:
        payload[HALT_REASON_FIELD] = reason
    if ruling_locations:
        payload[HALT_RULING_LOCATIONS_FIELD] = [dict(loc) for loc in ruling_locations]
    if refused_paths:
        entries = refused_path_entries(Path(record_dir), refused_paths)
        if entries:
            payload[HALT_REFUSED_PATHS_FIELD] = entries
    accepted = next_action is not None and (is_refire_next_action(next_action) or is_exit_next_action(next_action))
    if accepted and isinstance(next_action, dict) and next_action.get("kind") == "replan":
        next_action = _with_noted_add_writes(Path(record_dir), next_action)
    if halted == HALT_PARKED:
        waits_on = waits_on if waits_on else _parked_waits_on(Path(record_dir))
        payload[HALT_WAITS_ON_FIELD] = waits_on
        if not reason:
            payload[HALT_REASON_FIELD] = parked_waits_on_reason(waits_on)
        xs_writes = _sized_xs_writes(Path(record_dir), sizing_rel) if not plan_rel and waits_on == {STOP_AFTER_KEY: STOP_AFTER_PLAN} else None
        if xs_writes is not None:
            payload[SIZED_XS_FIELD] = True
            payload[HALT_REASON_FIELD] = SIZED_XS_REASON
            if not (accepted and is_refire_next_action(next_action) and next_action.get("stop_after") == STOP_AFTER_CLEAR):
                next_action = sized_xs_refire_next_action(
                    run_id=Path(record_dir).name, sizing_rel=_norm(sizing_rel), writes=xs_writes
                )
            accepted = True
        elif not accepted and sizing_rel:
            next_action, accepted = _parked_envelope(Path(record_dir), _norm(sizing_rel), plan_rel, waits_on, next_action), True
    if HALT_REASON_FIELD not in payload:
        payload[HALT_REASON_FIELD] = halt_reason_for(halted)
    from coordinator_core.ops.dispatch_emit import em_owed_halt

    if (owed_exit := em_owed_halt.hand_off(_root_or_parent(Path(record_dir)), Path(record_dir), halted, plan_rel, sizing_rel)) is not None:
        next_action, accepted = owed_exit, True
    if not accepted and halted == HALT_RAG_CORPUS_DOWN and sizing_rel:
        next_action, accepted = refire_next_action_for(
            halted, run_id=Path(record_dir).name, sizing_rel=_norm(sizing_rel), detail=RESTORE_MESSAGE
        ), True
    if not accepted and halted == HALT_EXECUTOR_ERROR and sizing_rel:
        next_action, accepted = refire_next_action_for(
            halted, run_id=Path(record_dir).name, sizing_rel=_norm(sizing_rel), detail=str(payload[HALT_REASON_FIELD])
        ), True
    if not accepted and halted == HALT_JUDGE_MISSING and sizing_rel:
        next_action, accepted = judge_missing_refire_next_action(
            run_id=Path(record_dir).name, sizing_rel=_norm(sizing_rel)
        ), True
    if not accepted and sizing_rel and _is_stage_relay_gap(payload.get(HALT_REASON_FIELD)):
        relay_refire = refire_next_action_for(
            halted, run_id=Path(record_dir).name, sizing_rel=_norm(sizing_rel), detail=str(payload[HALT_REASON_FIELD])
        )
        if is_refire_next_action(relay_refire):
            next_action, accepted = relay_refire, True
    if not accepted and (terminal_refire := terminal_refire_next_action(halted, Path(record_dir).name, sizing_rel)):
        next_action, accepted = terminal_refire, True
    if accepted:
        if halted != HALT_PARKED:
            next_action = with_lineage_stop_after(_root_or_parent(Path(record_dir)), Path(record_dir).name, next_action)
        payload[HALT_NEXT_ACTION_FIELD] = next_action
    run_base_sha = _earliest_run_base(Path(record_dir), run_base_sha)
    if run_base_sha:
        payload[HALT_RUN_BASE_FIELD] = run_base_sha
    from coordinator_core.ops.dispatch_emit import halt_resume_record
    from coordinator_core.ops.dispatch_emit.halt_pauses import recovery_command_for

    payload[HALT_RESUME_COMMAND_FIELD] = recovery_command_for(
        _root_or_parent(Path(record_dir)), Path(record_dir).name,
        sizing_rel or _record_sizing(Path(record_dir)), plan_rel, halted=halted,
        next_action=payload.get(HALT_NEXT_ACTION_FIELD),
    )
    payload[HALT_REASON_FIELD] = _reason_with_no_token_recovery(
        payload.get(HALT_REASON_FIELD), payload[HALT_RESUME_COMMAND_FIELD]
    )

    running_engine = halt_resume_record.engine_sha()
    if running_engine is not None:
        payload[HALT_ENGINE_FIELD] = running_engine
    writer = _writer_box()
    if writer:
        payload[HALT_WRITER_FIELD] = writer
    root = _target_root(Path(record_dir))
    splits = find_split_trees(root) if root is not None else []
    if splits:
        payload[HALT_LIVE_BREAKAGE_FIELD] = splits
    if fire_id:
        payload[HALT_FIRE_FIELD] = fire_id
    history = _history_after(prior, halted, fire_id)
    if history:
        payload[HALT_HISTORY_FIELD] = history
    if nested_refusal is not None:
        payload.update(nested_refusal_fields(nested_refusal))
    elif prior.get("status") == STATUS_HALTED and prior.get("halted") == halted and not is_new_halt(prior, halted, fire_id):
        payload.update(nested_refusal_fields(prior))
    if extra:
        payload.update({k: v for k, v in extra.items() if k not in payload})
    from coordinator_core.ops.dispatch_emit.ask_contract import run_stage_section

    fresh_halt = prior.get("status") != STATUS_HALTED or is_new_halt(prior, halted, fire_id)
    with run_stage_section(Path(record_dir)) if before_commit else contextlib.nullcontext():
        if before_commit:
            before_commit()
        target = _write(Path(record_dir), payload, computed_command=True)
        if fresh_halt:
            _clear_resume_stamp(Path(record_dir))
        if before_commit and not marker_only:
            stamp_run_stage_at(Path(record_dir), "halted")
    if splits and splits != prior.get(HALT_LIVE_BREAKAGE_FIELD) and (_alert_sender_set() or own_repo(root)):
        alert_live_gem(root, Path(record_dir).name, splits)
    if marker_only:
        return target
    if not before_commit:
        stamp_run_stage_at(Path(record_dir), "halted")
    if sizing_rel:
        _schedule_resume_build(Path(record_dir))
    if fresh_halt:
        _schedule_usage_record(Path(record_dir))
    return target


def is_new_halt(prior: Optional[dict], halted: str, fire_id: Optional[str]) -> bool:
    """True when `prior` is a halted record of a different cause, or of a different known fire, than this halt."""
    if not isinstance(prior, dict) or prior.get("status") != STATUS_HALTED:
        return False
    if prior.get("halted") != halted:
        return True
    old_fire = prior.get(HALT_FIRE_FIELD)
    return bool(fire_id) and isinstance(old_fire, str) and bool(old_fire) and old_fire != fire_id


def _history_after(prior: dict, halted: str, fire_id: Optional[str]) -> list:
    """The `history` list the marker replacing `prior` carries."""
    earlier = prior.get(HALT_HISTORY_FIELD)
    history = [h for h in earlier if isinstance(h, dict)] if isinstance(earlier, list) else []
    resumed_halt = (
        prior.get("status") == STATUS_RESUMED and isinstance(prior.get("halted"), str) and bool(prior.get("halted"))
        and not payload_is_terminal(prior)
    )
    if is_new_halt(prior, halted, fire_id) or resumed_halt:
        history.append({k: v for k, v in prior.items() if k != HALT_HISTORY_FIELD})
    return history[-HALT_HISTORY_MAX:]


def _bound_stage_plan(record_dir: Path) -> Optional[str]:
    """The plan of the run's bound stage, None when it has none: a halt after that stage is a halt of that plan,
    not of the one the prior marker names."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import bounded_json_object
    from coordinator_core.ops.dispatch_emit.plan_bind_contract import BOUND_RECEIPT_FILE

    plan = (bounded_json_object(record_dir / BOUND_RECEIPT_FILE) or {}).get("plan_path")
    return plan if isinstance(plan, str) and plan else None


def _carried_halt_fields(prior: dict, sizing_rel: Optional[str], plan_rel, blocking, blocking_items) -> tuple:
    """`(plan_rel, blocking, blocking_items)` with each one the caller left None filled from `prior` when `prior` is a
    halted or resumed marker of the same sizing; a given value, the empty list included, is kept. A landed, closed,
    superseded or sizing-less prior carries nothing."""
    if prior.get("status") not in (STATUS_HALTED, STATUS_RESUMED) or not sizing_rel:
        return plan_rel, blocking, blocking_items
    prior_sizing = prior.get("sizing_rel")
    if not isinstance(prior_sizing, str) or _norm(prior_sizing) != _norm(sizing_rel):
        return plan_rel, blocking, blocking_items
    if plan_rel is None and isinstance(prior.get(HALT_PLAN_FIELD), str) and prior[HALT_PLAN_FIELD]:
        plan_rel = prior[HALT_PLAN_FIELD]
    if blocking is None and isinstance(prior.get(HALT_BLOCKING_FIELD), list):
        blocking = tuple(prior[HALT_BLOCKING_FIELD])
    if blocking_items is None and isinstance(prior.get(HALT_BLOCKING_ITEMS_FIELD), list):
        blocking_items = list(prior[HALT_BLOCKING_ITEMS_FIELD])
    return plan_rel, blocking, blocking_items


def _parked_waits_on(record_dir: Path) -> "list | dict":
    """The blockers of the run's unstarted stage-wait record, else `{stop_after: plan}`."""
    root = _target_root(record_dir)
    try:
        from coordinator_core.ops.dispatch_emit import stage_wait

        record = stage_wait.read(root, record_dir.name) if root is not None else None
        blockers = sorted({b["ref"] for b in stage_wait.typed_blockers(record)}) if record and not record.get("started") else []
    except Exception:  # noqa: BLE001 -- an unreadable wait record reads as the stop-after park
        blockers = []
    return blockers or {STOP_AFTER_KEY: STOP_AFTER_PLAN}


def _sized_xs_writes(record_dir: Path, sizing_rel: Optional[str]) -> Optional[list]:
    """The sizing's slice writes (possibly empty) when `sizing_rel` names a recorded, non-intake XS sizing; None otherwise."""
    root = _target_root(record_dir)
    if not sizing_rel or root is None:
        return None
    from coordinator_core.ops.dispatch_emit import sizing_fire
    from coordinator_core.ops.sizing_intake_contract import needs_size_stage

    try:
        sizing = sizing_fire.load_sizing(root, _norm(sizing_rel), record_dir.name)
        if needs_size_stage(sizing) or sizing_fire.resolve_arm(sizing) != sizing_fire.ARM_XS:
            return None
        return sizing_fire.slice_writes(sizing)
    except Exception:  # noqa: BLE001 -- an unreadable or unsized sizing is no XS claim: the plain park stands
        return None


def _parked_envelope(record_dir: Path, sizing_rel: str, plan_rel: Optional[str], waits_on: object, given: object) -> dict:
    """The refire envelope of a parked halt; a given string `next_action` is its detail when the envelope accepts it."""
    for detail in (given if isinstance(given, str) and given.strip() else None, parked_waits_on_detail(waits_on, plan_rel, record_dir.name)):
        if detail is None:
            continue
        envelope = refire_next_action_for(HALT_PARKED, run_id=record_dir.name, sizing_rel=sizing_rel, detail=detail)
        if is_refire_next_action(envelope):
            return envelope
    return refire_next_action_for(HALT_PARKED, run_id=record_dir.name, sizing_rel=sizing_rel, detail=parked_next_action(plan_rel))


def _earliest_run_base(record_dir: Path, given: Optional[str]) -> Optional[str]:
    """The run's first base, never a later one: the write-once run-base file, else the base this run's
    earlier halt marker recorded, else `given` (40-hex only). A re-halt's `given` is the then-HEAD, which is
    the run's own earlier halt-record commit. A base resolved without the file is written back to it when the run's scratch dir exists (never created here)."""
    root = _target_root(record_dir)
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import recorded_run_base, run_base_rel

    recorded = recorded_run_base(root, record_dir.name) if root is not None else None
    if recorded and _SHA40.fullmatch(recorded):
        return recorded
    base = halted_run_base(record_dir) or (given if given and _SHA40.fullmatch(given) else None)
    if base and root is not None:
        try:
            with open(root / run_base_rel(record_dir.name), "x", encoding="utf-8", newline="\n") as fh:
                fh.write(base + "\n")
        except OSError:
            pass
    return base


#: Test seam: a callable `(target_root, run_id)` replacing the detached spawn.
_RESUME_SPAWNER = None
#: Test seam: a callable `(script_path, args)` replacing the usage recorder's detached spawn.
_USAGE_SPAWNER = None


def _alert_sender_set() -> bool:
    """True when a test seam stands in for the live-GEM send (`halt_split_tree._ALERT_SENDER`)."""
    from coordinator_core.ops.dispatch_emit import halt_split_tree

    return halt_split_tree._ALERT_SENDER is not None


def _target_root(record_dir: Path) -> Optional[Path]:
    """The halted run's target root (`<root>/<RECORD_DIR_ROOT>/<run>`); None when the path is too shallow."""
    try:
        return Path(record_dir).parents[len(PurePosixPath(RECORD_DIR_ROOT).parts)]
    except IndexError:
        return None


#: Most `halt_resume_build` children one repo runs at once; a halt past it spawns nothing.
MAX_CONCURRENT_RESUME_BUILDS = 2
_SLOTS_DIRNAME = "halt-resume-slots"
_SLOT_LOCK = threading.Lock()
_ENROLLED_REGISTRY_PREFIXES = ("repos.", "engine.working_repos.")


def _canon(path: object) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _common_dir_key(root: object) -> Optional[str]:
    from coordinator_core.git.git_dir import resolve_git_common_dir

    try:
        common = Path(resolve_git_common_dir(Path(root)))
        return _canon(common) if common.is_dir() else None
    except Exception:  # noqa: BLE001 -- an unresolvable root is not enrolled
        return None


def _enrolled_roots() -> list:
    """The checkouts this engine acts for: its own and every `repos.*` / `engine.working_repos.*` registry path."""
    roots = [Path(__file__).resolve().parents[3]]
    try:
        from coordinator_core.machine_resolver import merged_flat_registry

        for key, value in merged_flat_registry().items():
            if key.startswith(_ENROLLED_REGISTRY_PREFIXES) and isinstance(value, str) and value:
                roots.append(Path(value))
    except Exception:  # noqa: BLE001 -- an unreadable registry leaves only the engine's own checkout enrolled
        pass
    return roots


def own_repo(root: object) -> bool:
    """True when `root` shares a git common dir with an enrolled checkout (`_enrolled_roots`).

    A scratch clone, a fixture or a copy has its own common dir, so a halt written under one is not the
    engine's to resume or to alert about. Never raises."""
    want = _common_dir_key(root)
    if want is None:
        return False
    return any(_common_dir_key(r) == want for r in _enrolled_roots())


def stamp_build_slot(slot: Path, pid: int) -> None:
    """Record the owning child's `pid` in its slot file, so a claimant holds the slot past the TTL while it lives."""
    try:
        text = Path(slot).read_text(encoding="utf-8").split()[0]
        Path(slot).write_text(f"{text} {pid}", encoding="utf-8", newline="\n")
    except (OSError, IndexError):
        pass


def is_build_slot(path: object) -> bool:
    """True when `path` is a slot file this module hands out (its parent is the slots dir)."""
    return Path(path).parent.name == _SLOTS_DIRNAME


def _slot_held(slot: Path, now: float, ttl_s: float) -> bool:
    """A slot is held while its stamped child lives; an unstamped one (child not started) holds for `ttl_s`."""
    from coordinator_core.run_scratch import pid_alive

    try:
        parts = slot.read_text(encoding="utf-8").split()
        stamped = float(parts[0])
    except (OSError, ValueError, IndexError):
        return True
    if len(parts) > 1:
        return pid_alive(parts[1])
    return now - stamped < ttl_s


def _claim_build_slot(root: Path, now: float, ttl_s: float) -> Optional[Path]:
    """Take one of `MAX_CONCURRENT_RESUME_BUILDS` slot files under `root`; None when all are held.

    A slot is created exclusively (`open("x")`, atomic on every OS) and removed by its child when it ends. A
    child stamps its pid into the slot, which stays held while that pid lives, however long the build runs; a
    slot whose child died, or that no child stamped within `ttl_s`, is taken over. Trap: two claimants taking
    over the same stale slot at the same instant can overshoot the cap by one."""
    slots = root.joinpath(*PurePosixPath(RECORD_DIR_ROOT).parts[:-1], _SLOTS_DIRNAME)
    try:
        slots.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    with _SLOT_LOCK:
        for i in range(MAX_CONCURRENT_RESUME_BUILDS):
            slot = slots / f"slot-{i}"
            try:
                with slot.open("x", encoding="utf-8", newline="\n") as fh:
                    fh.write(repr(now))
                return slot
            except FileExistsError:
                pass
            except OSError:
                return None
            if _slot_held(slot, now, ttl_s):
                continue
            try:
                slot.write_text(repr(now), encoding="utf-8", newline="\n")
                return slot
            except OSError:
                continue
    return None


def _schedule_resume_build(record_dir: Path) -> None:
    """Start `halt_resume_build` detached for the halted run at `record_dir`
    (`<root>/<RECORD_DIR_ROOT or scratch/warp>/<run>`); never raises and never waits.

    Spawns only for a root that is `own_repo`, once per run at a time (`resume.building`), and at most
    `MAX_CONCURRENT_RESUME_BUILDS` at once. `_RESUME_SPAWNER`, when set, replaces all of that. Skipped
    under pytest, so a fixture halt never starts a real process."""
    rd = Path(record_dir)
    root = _target_root(rd)
    if root is None:
        return
    try:
        if _RESUME_SPAWNER is not None:
            _RESUME_SPAWNER(root, rd.name)
            return
        if not own_repo(root):
            return
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        import time

        from coordinator_core.ops.ceremony.detached_spawn import spawn_detached
        from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

        now = time.time()
        hrr.reclaim_recompose(rd, now)
        if not hrr.claim_recompose(rd, now, hrr.RECOMPOSE_TTL_S):
            return
        slot = _claim_build_slot(root, now, hrr.RECOMPOSE_TTL_S)
        if slot is None:
            hrr.release_recompose(rd)
            return
        engine_root = Path(__file__).resolve().parents[3]
        if not spawn_detached(
            str(engine_root),
            str(Path(__file__).with_name("halt_resume_build.py")),
            [str(root), rd.name, str(slot)],
            low_priority=True,
        ):
            hrr.release_recompose(rd)
            slot.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 -- scheduling is best-effort; the marker is the truth
        pass


def _has_session_usage(record_dir: Path) -> bool:
    """True when the run's `run-stage.json` names a session with a transcript dir or a host usage ledger."""
    from coordinator_core.usage.host_usage import ledger_path
    from coordinator_core.usage.run_locate import run_sessions, session_dir_for

    return any(session_dir_for(s) is not None or ledger_path(s) is not None for s in run_sessions(record_dir))


def _schedule_usage_record(record_dir: Path) -> None:
    """Start `usage/run_record.py --halt` detached for the halted run at `record_dir`; never raises or waits.

    Only for a `<root>/<RECORD_DIR_ROOT>/<run>` dir whose sessions left usage to read, and only for an `own_repo`
    root. `_USAGE_SPAWNER`, when set, replaces the launch. Skipped under pytest."""
    try:
        root = _root_of(record_dir)
        if root is None or not _has_session_usage(record_dir):
            return
        engine_root = Path(__file__).resolve().parents[3]
        script = str(engine_root / "coordinator_core" / "usage" / "run_record.py")
        args = [record_dir.name, "--root", os.path.abspath(root), "--halt"]
        if _USAGE_SPAWNER is not None:
            _USAGE_SPAWNER(script, args)
            return
        if not own_repo(root) or os.environ.get("PYTEST_CURRENT_TEST"):
            return
        from coordinator_core.ops.ceremony.detached_spawn import spawn_detached

        spawn_detached(str(engine_root), script, args, low_priority=True)
    except Exception:  # noqa: BLE001 -- telemetry never fails a halt
        pass


def halted_run_base(record_dir: Path) -> Optional[str]:
    """The base sha the halted run recorded in its marker, else None (absent, unreadable, not 40-hex)."""
    marker = _read(Path(record_dir))
    value = marker.get(HALT_RUN_BASE_FIELD) if marker else None
    return value if isinstance(value, str) and _SHA40.fullmatch(value) else None


def halted_ask_run_for(repo_root: Path, sizing_rel: str, *, ignore_superseded: bool = False) -> Optional[str]:
    """Return the newest halted `ask-<stamp>` run naming `sizing_rel`, else None.

    Only ask dirs stamped on or after the sizing filename's YYYY-MM-DD prefix are read (None for an
    undated name), and a `warp-<stem>-*` dir stamped later supersedes the ask run unless
    `ignore_superseded` (the notes-carrying lookup, which resumes nothing).
    """
    found = _halted_asks(repo_root, sizing_rel, ignore_superseded=ignore_superseded, first_only=True)
    return found[0] if found else None


def _halted_asks(repo_root: Path, sizing_rel: str, *, ignore_superseded: bool = False, first_only: bool = False) -> list:
    """Halted `ask-<stamp>` runs naming `sizing_rel`, newest first, under `halted_ask_run_for`'s date floor and
    supersession rule; `first_only` stops at the first (the legacy single-answer read)."""
    norm = _norm(sizing_rel)
    stem = PurePosixPath(norm).stem
    dated = _DATE_PREFIX.match(stem)
    if dated is None:
        return []
    floor = "".join(dated.groups())
    root = Path(repo_root) / RECORD_DIR_ROOT
    asks = [
        name[4:] for name in _indexed_runs(repo_root, norm)
        if name.startswith("ask-") and _STAMP.fullmatch(name[4:]) and name[4:12] >= floor
    ]
    newest_warp = ""
    if asks and not ignore_superseded:
        prefix = f"warp-{stem}-"
        for stamp in sorted(sizing_warp_stamps(repo_root, norm, prefix), reverse=True):
            if stamp <= min(asks):
                break
            warp_dir = root / f"{prefix}{stamp}"
            if not _is_failed_emit_halt(warp_dir, _read(warp_dir)):
                newest_warp = stamp
                break
    found = []
    for stamp in sorted(asks, reverse=True):
        if stamp < newest_warp and not ignore_superseded:
            break
        name = f"ask-{stamp}"
        marker = _read(root / name)
        if marker and marker.get("status") == STATUS_HALTED and marker.get("sizing_rel") == norm:
            if not safe_id(name):
                break
            found.append(name)
            if first_only:
                break
    return found


def notes_predecessor(repo_root: Path, sizing_rel: str, *, exclude: Optional[str] = None) -> Optional[str]:
    """Newest prior run of `sizing_rel`, in any terminal state, that holds a live revise note, else None.

    Candidates are `warp-<stem>-<stamp>` dirs and dated `ask-<stamp>` dirs whose `halted.json` or
    `run.json` names the sizing; `exclude` (the run being composed) is skipped. Resumes nothing:
    the caller only reads its notes. A dated sizing's candidates come from `bound_runs`, no listing of the record root; an undated one scans it once. No git.
    """
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit import run_notes

    norm = _norm(sizing_rel)
    stem = PurePosixPath(norm).stem
    dated = _DATE_PREFIX.match(stem)
    floor = "".join(dated.groups()) if dated else None
    prefix = f"warp-{stem}-"
    root = Path(repo_root) / RECORD_DIR_ROOT
    found = []
    if floor is not None:
        for name in bound_runs(repo_root, norm):
            if name == exclude or not safe_id(name):
                continue
            stamp = name[len(prefix):] if name.startswith(prefix) else name[4:]
            if _STAMP.fullmatch(stamp):
                found.append((stamp, name))
    else:
        try:
            with os.scandir(root) as it:
                for entry in it:
                    name = entry.name
                    if name == exclude or not entry.is_dir() or not name.startswith(prefix):
                        continue
                    stamp = name[len(prefix):]
                    if _STAMP.fullmatch(stamp) and safe_id(name):
                        found.append((stamp, name))
        except OSError:
            return None
    for _stamp, name in sorted(found, reverse=True):
        rdir = root / name
        bound = (_read(rdir) or {}).get("sizing_rel") or (rl.read_run(rdir) or {}).get("sizing_rel")
        if not isinstance(bound, str) or _norm(bound) != norm:
            continue
        try:
            if run_notes.live(rl.carried_notes(Path(repo_root), name)):
                return name
        except ValueError:
            continue
    return None


def bound_sizing_rel(repo_root: Path, run_id: str) -> Optional[str]:
    """The sizing a run is bound to (its `halted.json`, else its `run.json`), else None. Two small reads of
    one run's record dir; `run_id` must be a safe id."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    if not safe_id(run_id):
        return None
    rdir = Path(repo_root) / RECORD_DIR_ROOT / run_id
    bound = (_read(rdir) or {}).get("sizing_rel") or (rl.read_run(rdir) or {}).get("sizing_rel")
    return _norm(bound) if isinstance(bound, str) and bound else None


def halt_referenced_sizings(root: Path) -> frozenset:
    """Repo-relative sizings (`/`-separated) named by a live (status halted) `halted.json` under `<root>/<RECORD_DIR_ROOT>`.
    A resumed, landed, superseded or closed marker names none. An unreadable marker contributes its run's
    `run.json` `sizing_rel` (fail-closed: a sweep keeps what it cannot clear). Never raises."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    named: set = set()
    try:
        with os.scandir(Path(root) / RECORD_DIR_ROOT) as it:
            dirs = [Path(e.path) for e in it if e.is_dir()]
    except OSError:
        return frozenset()
    for rdir in dirs:
        if not (rdir / HALTED_FILE).is_file():
            continue
        try:
            marker = read_strict(rdir)
        except ValueError:
            marker = None
        if marker is not None and marker.get("status") != STATUS_HALTED:
            continue
        rel = (marker or rl.read_run(rdir) or {}).get("sizing_rel")
        if isinstance(rel, str) and rel:
            named.add(_norm(rel))
    return frozenset(named)


def missing_sizing_route(root: Path, run_id: str, sizing_rel: str) -> str:
    """The refusal text for a halted run whose sizing is gone: names the sizing, says the run cannot be refired,
    re-emitted or revised, and names the recovery (a new ask that supersedes the run: `engine_ask.submit`
    `supersedes` replaces the held run and marks it superseded). Carries the run's recorded ask path when present."""
    from coordinator_core.ops.dispatch_emit import halt_pauses

    text = (
        f"sizing {_norm(sizing_rel)} is missing (not on disk, not in the sizings archive): run {run_id} cannot be "
        f"refired, re-emitted or revised. Recovery: submit a new ask linked to this run "
        f'(coordinator-invoke engine_ask.submit with the recorded ask and `supersedes: "{run_id}"`).'
    )
    try:
        record = halt_pauses._ask_record(Path(root), run_id)
    except Exception:
        record = None
    return f"{text} Recorded ask ({record[2]}): {record[0]}." if record else text


def _is_shell(run_dir: Path) -> bool:
    """A minted-only dir: no marker and a progress record that never left `minted` (or none).

    Such a dir holds no work to resume or to supersede with, so it never hides an older halt.
    """
    if (run_dir / HALTED_FILE).exists():
        return False
    try:
        stage = json.loads((run_dir / "run-stage.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return isinstance(stage, dict) and stage.get("stage") in (None, "minted")


#: Files that make a failed emit's run dir more than its own refusal: a started run, or an EM's hold or ruling on it.
_OWNED_RUN_FILES = ("run.json", "kept.json", "held.json", "notes.jsonl")


def _is_failed_emit_halt(run_dir: Path, marker: Optional[dict]) -> bool:
    """A `run_failed` halt of a run that never started: it holds no work, so it never hides an older halted run.
    One an EM held, revised or noted is not one."""
    return (
        bool(marker)
        and marker.get("status") == STATUS_HALTED
        and marker.get("halted") == "run_failed"
        and not marker.get(REVISED_AT_FIELD)
        and not any((run_dir / name).exists() for name in _OWNED_RUN_FILES)
    )


#: Prefix of the `halted` value the deferred-emit launcher records when it minted a run but could not verify its script.
MINTED_NOT_STARTED_HALT = "minted, not started"


def is_unstarted_mint_halt(run_dir: Path) -> bool:
    """A run the launcher halted as minted-not-started: the marker's `halted` names that halt and the
    progress record never left `minted` (a `halted` stamp with no `staged_at` is that same state).

    Trap: `write_halt_marker` stamps the stage `halted`, so the stage alone cannot tell a never-staged run from a
    staged one; `staged_at` is what separates them. `_is_shell` stays False for such a run; only
    `dispatch.minted_run start` admits it.
    """
    marker = _read(run_dir)
    halted = marker.get("halted") if marker else None
    if not (isinstance(halted, str) and halted.startswith((MINTED_NOT_STARTED_HALT, "minted_not_started"))):
        return False
    try:
        stage = json.loads((run_dir / "run-stage.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    return (
        isinstance(stage, dict)
        and "staged_at" not in stage
        and stage.get("stage") in (None, "minted", "halted")
    )


def halted_run_named(repo_root: Path, run_id: object, sizing_rel: str) -> Optional[str]:
    """`run_id` when it names a `warp-*` or `ask-*` run whose marker is still `halted`, else None.

    A refire carries the run id its halt recorded. A marker bound to another sizing path (the sizing moved or
    was mutated since the halt) is rebound to `sizing_rel` here, so the sizing-keyed lookups downstream resolve
    the same run. One marker read; a run that is not halted answers None and the sizing lookup stands."""
    if not isinstance(run_id, str) or not run_id.startswith(("warp-", "ask-")) or not safe_id(run_id):
        return None
    rd = Path(repo_root) / RECORD_DIR_ROOT / run_id
    marker = _read(rd)
    if marker is not None and marker.get("status") == STATUS_RESUMED:
        # An explicit name is the caller's claim the run is theirs to resume; a resumer that is gone holds nothing.
        if rehalt_if_resumer_dead(repo_root, run_id, "resumer fire ended with no terminal marker"):
            marker = _read(rd)
    if marker is None or marker.get("status") != STATUS_HALTED:
        return None
    norm = _norm(sizing_rel)
    old = marker.get("sizing_rel")
    if old != norm:
        _write(rd, {**_keeping_halt_time(rd, marker), "sizing_rel": norm})
        _index_call("add_run", rd, halted_withheld(rd), sizing_rel=norm)
        if isinstance(old, str) and old:
            try:
                (Path(repo_root) / LOOKUP_INDEX_DIR / _lookup_key(old) / run_id).unlink(missing_ok=True)
            except OSError:
                pass
            _unbind(Path(repo_root), rd, old)
    return run_id


def own_halt_named(repo_root: Path, run_id: object, sizing_rel: str) -> bool:
    """True when `run_id` is a halted run bound to a sizing of `sizing_rel`'s stem; rebinds a moved path."""
    if not isinstance(run_id, str) or not run_id.startswith(("warp-", "ask-")) or not safe_id(run_id):
        return False
    marker = _read(Path(repo_root) / RECORD_DIR_ROOT / run_id)
    bound = marker.get("sizing_rel") if marker else None
    if not isinstance(bound, str) or PurePosixPath(_norm(bound)).stem != PurePosixPath(_norm(sizing_rel)).stem:
        return False
    return halted_run_named(repo_root, run_id, sizing_rel) is not None


def still_halted_for(repo_root: Path, run_id: object, sizing_rel: str) -> bool:
    """True when `run_id` is a `halted` run of `sizing_rel`'s stem: a `warp-<stem>-` id, or an `ask-` id bound to the stem.
    One marker read, no write: a `resumed` or closed run, and a run of another sizing, answer False."""
    if not isinstance(run_id, str) or not run_id.startswith(("warp-", "ask-")) or not safe_id(run_id):
        return False
    stem = PurePosixPath(_norm(sizing_rel)).stem
    if run_id.startswith("warp-") and not run_id.startswith(f"warp-{stem}-"):
        return False
    marker = _read(Path(repo_root) / RECORD_DIR_ROOT / run_id)
    bound = marker.get("sizing_rel") if marker else None
    return (
        marker is not None and marker.get("status") == STATUS_HALTED
        and isinstance(bound, str) and PurePosixPath(_norm(bound)).stem == stem
    )


class AmbiguousHaltedRuns(ValueError):
    """Several halted runs of one sizing and none is the caller's: `candidates` names every one."""

    caller_facing_validation = True  # ipc renders the message as INVALID_PARAMS, not a bare Internal error

    def __init__(self, sizing_rel: str, candidates) -> None:
        self.candidates = tuple(candidates)
        self.reason = f"ambiguous-halted-runs:{','.join(self.candidates)}"
        super().__init__(
            f"{len(self.candidates)} halted runs of {sizing_rel}, none owned by this session: "
            f"{', '.join(self.candidates)}. Instead: pass `run_id` naming the one to resume."
        )


def _run_stamp(run_id: str) -> str:
    """The `<%Y%m%dT%H%M%S>-<hex6>` tail of a `warp-` or `ask-` run id (comparable across both prefixes)."""
    return run_id[-22:]


def _halted_candidates(repo_root: Path, sizing_rel: str) -> list:
    """Every halted run a refire of `sizing_rel` could resume: the newest `warp-<stem>-*` halt plus each
    unsuperseded halted `ask-*` run. One warp listing and the sizing's indexed ask markers, no scan."""
    warp = halted_run_for(repo_root, sizing_rel)
    return ([warp] if warp else []) + _halted_asks(repo_root, sizing_rel)


def _minted_iso(run_id: str) -> str:
    """A run id's mint stamp as `%Y-%m-%dT%H:%M:%SZ`, comparable with `revised_at`."""
    s = _run_stamp(run_id)
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}T{s[9:11]}:{s[11:13]}:{s[13:15]}Z"


def _superseded_revise(root: Path, best: str, best_at: str, ordered: list) -> bool:
    """True when another candidate was minted after `best`'s revise stamp (so it halted after it) or carries
    a later note: the revise then no longer outranks the newest halt. Mint time is the proxy for halt time;
    a run minted before the revise but halted after it is not detected."""
    return any(
        name != best and (_minted_iso(name) > best_at or _latest_note_at(root / name) > best_at)
        for name in ordered
    )


def _prefer(repo_root: Path, sizing_rel: str, candidates: list, caller_session: Optional[str]) -> str:
    """The candidate to resume among two or more: the caller's own newest run; else the latest `revised_at`
    stamp; else the newest. `AmbiguousHaltedRuns` when the caller owns none, no stamp breaks the tie and the
    candidates' emission receipts name different sessions. Receipt reads only, no spawn."""
    ordered = sorted(candidates, key=_run_stamp, reverse=True)
    owners = {name: recorded_emitter(repo_root, name) for name in ordered}
    if caller_session:
        for name in ordered:
            if owners[name] == caller_session:
                return name
    root = Path(repo_root) / RECORD_DIR_ROOT
    stamps = [(at, name) for name in ordered if (at := revised_halt(root / name))]
    if stamps:
        best_at, best = max(stamps)
        if not _superseded_revise(root, best, best_at, ordered):
            return best
    if caller_session and len({o for o in owners.values() if o}) > 1:
        raise AmbiguousHaltedRuns(_norm(sizing_rel), ordered)
    return ordered[0]


def preferred_halted_run(repo_root: Path, sizing_rel: str, *, caller_session: Optional[str] = None) -> Optional[str]:
    """`_prefer`'s answer when the sizing has two or more halted candidates, else None (the legacy
    single-halt lookups stand). For callers that resolve a warp halt and an ask halt separately."""
    candidates = _halted_candidates(repo_root, sizing_rel)
    return _prefer(repo_root, sizing_rel, candidates, caller_session) if len(candidates) > 1 else None


def halted_run_to_resume(
    repo_root: Path, sizing_rel: str, *, build: bool = True, run_id: object = None, caller_session: Optional[str] = None
) -> Optional[str]:
    """The halted run a refire of `sizing_rel` resumes, a `warp-<stem>-*` run or else an `ask-<stamp>`
    one. The submit hook and the emit body both resolve through here so their lookups cannot drift.
    With several halted runs the caller's own newest wins (`_prefer`); a `caller_session` that owns none
    and cannot be told from the rest refuses with `AmbiguousHaltedRuns`.
    A refire's `run_id` (`halted_run_named`) is tried first, so a sizing path change cannot lose the run.
    Reads only this sizing's own runs: the `warp-<stem>-*` listing and the incrementally written index entries,
    never every record dir. `build` is accepted for the hook's call and ignored: no index build exists.
    When nothing is halted, a `superseded-by-refire` close whose successor never launched is voided first
    (`void_unstarted_supersede`), so a plain refire after a failed launch resumes the prior run."""
    found = _halted_run_to_resume(repo_root, sizing_rel, run_id=run_id, caller_session=caller_session)
    if found is None and void_unstarted_supersede(repo_root, sizing_rel, run_id) is not None:
        found = _halted_run_to_resume(repo_root, sizing_rel, run_id=run_id, caller_session=caller_session)
    return found


def _halted_run_to_resume(
    repo_root: Path, sizing_rel: str, *, run_id: object = None, caller_session: Optional[str] = None
) -> Optional[str]:
    """`halted_run_to_resume` without the void of an unstarted refire's supersede."""
    if run_id is not None:
        named = halted_run_named(repo_root, run_id, sizing_rel)
        if named is not None:
            return _successor_or_self(repo_root, sizing_rel, named)
    runs = _indexed_runs(repo_root, _norm(sizing_rel))
    candidates = _halted_candidates(repo_root, sizing_rel)
    if len(candidates) > 1:
        return _successor_or_self(repo_root, sizing_rel, _prefer(repo_root, sizing_rel, candidates, caller_session))
    picked = candidates[0] if candidates else None
    return _successor_or_self(repo_root, sizing_rel, _latest_revised(repo_root, sizing_rel, runs, picked)) if picked else picked


class SupersededHaltedRun(AmbiguousHaltedRuns):
    """The halted run a refire picked has a newer successor (`resumed_from` chain) that is not itself halted."""

    def __init__(self, sizing_rel: str, picked: str, successor: str) -> None:
        self.candidates = (picked, successor)
        self.reason = f"superseded-halted-run:{picked},{successor}"
        ValueError.__init__(
            self,
            f"{picked} of {sizing_rel} was resumed by {successor}, which is not halted. "
            f"Instead: pass `run_id` naming the run to resume, or refire after {successor} halts.",
        )


def _resumes(root: Path, name: str, target: str) -> bool:
    """True when `name`'s run.json `resumed_from` chain reaches `target` (cycle-safe, `CARRIED_HOP_CAP` hops)."""
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    seen = {name}
    cur = name
    for _ in range(rl.CARRIED_HOP_CAP):
        prev = (rl.read_run(root / cur) or {}).get(rl.RESUMED_FROM_FIELD)
        if not (isinstance(prev, str) and safe_id(prev)) or prev in seen:
            return False
        if prev == target:
            return True
        seen.add(prev)
        cur = prev
    return False


def _successor_or_self(repo_root: Path, sizing_rel: str, picked: str) -> str:
    """`picked`, unless a newer run of the sizing resumed it (its `resumed_from` chain reaches `picked`): then
    the newest such successor when its marker is `halted`, else `SupersededHaltedRun` naming both.
    Successors are the `warp-<stem>-*` dirs plus the sizing's indexed `ask-*` runs. Trap: an `ask-*` successor
    that is landed, closed or superseded left the index and is not seen.
    A minted-only shell successor holds no work and is passed over. Reads only the sizing's own run dirs."""
    norm = _norm(sizing_rel)
    prefix = f"warp-{PurePosixPath(norm).stem}-"
    root = Path(repo_root) / RECORD_DIR_ROOT
    floor = _run_stamp(picked)
    names = [prefix + s for s in sizing_warp_stamps(repo_root, norm, prefix)]
    names += [n for n in _indexed_runs(repo_root, norm) if n.startswith("ask-") and _STAMP.fullmatch(n[4:])]
    for name in sorted((n for n in names if _run_stamp(n) > floor), key=_run_stamp, reverse=True):
        if not safe_id(name) or not _resumes(root, name, picked) or _is_shell(root / name):
            continue
        marker = _read(root / name)
        if marker is not None and marker.get("status") == STATUS_HALTED:
            return name
        if _retired_for(marker, picked):
            continue
        raise SupersededHaltedRun(_norm(sizing_rel), picked, name)
    return picked


def _retired_for(marker: Optional[dict], run_id: str) -> bool:
    """True when `marker` retires a never-launched shell in favour of `run_id` (`void_unstarted_supersede`): that
    shell holds no work and is no successor of the run it was minted to replace."""
    evidence = _superseded_evidence(marker, SUPERSEDED_BY_SUCCESSOR)
    return evidence is not None and evidence.get("successor") == run_id


def _superseded_evidence(marker: Optional[dict], kind: str) -> Optional[dict]:
    """The evidence dict of a `superseded` marker when its `kind` matches, else None."""
    if not marker or marker.get("status") != STATUS_SUPERSEDED:
        return None
    evidence = marker.get(SUPERSEDED_EVIDENCE_FIELD)
    return evidence if isinstance(evidence, dict) and evidence.get("kind") == kind else None


def _latest_revised(repo_root: Path, sizing_rel: str, runs: set, picked: str) -> str:
    """Among the sizing's indexed `halted` runs, the one the latest `workflow.revise` stamped (`revised_at`), else
    `picked`. A refire resumes the run whose notes.jsonl holds the ruling, never a sibling halt that lacks it.
    Only runs other than `picked` are read, so a sizing with one halt costs no extra marker read."""
    root = Path(repo_root) / RECORD_DIR_ROOT
    best_at, best = "", None
    for name in sorted(runs):
        if name == picked or not safe_id(name):
            continue
        at = revised_halt(root / name)
        if at and at >= best_at:
            best_at, best = at, name
    if best is None or best_at <= (revised_halt(root / picked) or ""):
        return picked
    # Trap: a later ruling posted on another run of this sizing (`notes.jsonl`) supersedes `best`'s;
    # without this the OLDEST halt of a lineage won (example-game-repo 06ca65: cc36f8 over 0845c4).
    if _superseded_revise(root, best, best_at, [n for n in runs if safe_id(n)]):
        return picked
    return halted_run_named(repo_root, best, sizing_rel) or picked


def halted_run_for(repo_root: Path, sizing_rel: str) -> Optional[str]:
    """Return the run id a refire of `sizing_rel` resumes, else None.

    Newest `warp-<stem>-*` dir first (run ids embed %Y%m%dT%H%M%S); a minted-only shell is skipped,
    so a newer unmarked run that got past `minted` still means the halted one was superseded. A
    `resumed` marker whose every newer dir is such a shell (the resuming run died before staging,
    e.g. its halt commit was denied) is rewritten `halted` and returned. A failed emit's halt is
    returned only when no older run is `halted`.
    """
    norm = _norm(sizing_rel)
    prefix = f"warp-{PurePosixPath(norm).stem}-"
    root = Path(repo_root) / RECORD_DIR_ROOT
    listed = _bound_warp_names(repo_root, norm, prefix)
    if listed is None:
        listed = _dir_names_with_prefix(root, prefix)
    if listed is None:
        return None
    names = [n for n in listed if _STAMP.fullmatch(n[len(prefix):])]
    skipped = 0
    failed_emit: Optional[str] = None
    for name in sorted(names, reverse=True):
        if not safe_id(name):
            return None
        if _is_shell(root / name):
            skipped += 1
            continue
        marker = _read(root / name)
        bound = marker.get("sizing_rel") if marker else None
        if not isinstance(bound, str) or PurePosixPath(_norm(bound)).stem != PurePosixPath(norm).stem:
            return failed_emit
        status = marker.get("status")
        if bound != norm and status in (STATUS_HALTED, STATUS_RESUMED):
            marker = {**_keeping_halt_time(root / name, marker), "sizing_rel": norm}
            _write(root / name, marker)
            _index_call("add_run", root / name, halted_withheld(root / name), sizing_rel=norm)
        if status == STATUS_HALTED:
            if _is_failed_emit_halt(root / name, marker):
                failed_emit = failed_emit or name
                continue
            return name
        if status == STATUS_RESUMED and skipped and failed_emit is None:
            _write(root / name, {**marker, "status": STATUS_HALTED})
            _index_call("add_run", root / name, halted_withheld(root / name), sizing_rel=norm)
            return name
        return failed_emit
    return failed_emit


#: The `rebind_blocker` reason for a recorded emitter that is no longer a live session.
EMITTER_GONE = "emitter-gone"


def recorded_emitter(repo_root: Path, run_id: str) -> Optional[str]:
    """The session id the halted run's emission receipt names, else None (no script, no receipt,
    unreadable, or no session recorded)."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import emission_receipt_path

    script = Path(repo_root) / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    try:
        receipt = json.loads(emission_receipt_path(script).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    recorded = receipt.get("session_id") if isinstance(receipt, dict) else None
    return recorded if recorded and isinstance(recorded, str) else None


def rebind_blocker(repo_root: Path, run_id: str, session_id: str) -> Optional[str]:
    """Return a reason `session_id` must not take the halted run's script path, else None.

    None when the run has no script or receipt, the receipt names `session_id` or no session, or
    the recorded session is live. `EMITTER_GONE` when the recorded session is not live. One
    receipt read, one `session_live` call, no spawn.
    """
    from coordinator_core.session.liveness import session_live

    recorded = recorded_emitter(repo_root, run_id)
    if recorded is None or recorded == session_id:
        return None
    return None if session_live(recorded) else EMITTER_GONE


def _index_call(fn: str, record_dir: Path, *args, **kwargs) -> None:
    """Mirror a marker transition into the halted-withheld index of the checkout holding `record_dir`
    (`<root>/<RECORD_DIR_ROOT>/<run>`). Best-effort: the marker write is the truth, so an index
    failure never fails the transition, but it is named on stderr. Imported lazily: the index module imports this one."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    rd = Path(record_dir)
    target = {"add_run": idx.add_run, "remove_run": idx.remove_run}[fn]
    try:
        target(rd.parents[len(PurePosixPath(RECORD_DIR_ROOT).parts)], rd.name, *args, **kwargs)
    except (OSError, ValueError, IndexError) as exc:
        print(f"halted_withheld_index.{fn} failed for {rd.name}: {type(exc).__name__}: {exc}", file=sys.stderr)


def _live_index_drop(record_dir: Path) -> None:
    """Drop the run's row from the live-run index of the checkout holding `record_dir`, so a run whose
    marker left `halted` stops refusing overlapping asks. Never raises (`index_remove` swallows)."""
    from coordinator_core.ops.dispatch_emit import live_run_writes

    rd = Path(record_dir)
    try:
        root = rd.parents[len(PurePosixPath(RECORD_DIR_ROOT).parts)]
    except IndexError:
        return
    live_run_writes.index_remove(root, rd.name)


def _withheld_prints(record_dir: Path, withheld: dict) -> dict:
    """Blob id of each withheld path as it stands in the checkout holding `record_dir`; a path that
    is absent or unreadable is left out. The same fingerprint `_record_withheld_prints` records."""
    from coordinator_core.ops.dispatch_emit.kept_work import fingerprint

    rd = Path(record_dir)
    try:
        root = rd.parents[len(PurePosixPath(RECORD_DIR_ROOT).parts)]
    except IndexError:
        return {}
    return {p: f for p in sorted(withheld) if isinstance(p, str) and (f := fingerprint(root, p)) is not None}


def record_withheld(record_dir: Path, withheld: dict) -> bool:
    """Stamp ``run_artifacts.withheld`` (``{path: reason}``) on a ``halted`` marker so a refire can
    tell product the halt left dirty on purpose from product it never touched; False and no write
    when nothing was withheld or the marker is absent or not halted."""
    marker = _read(Path(record_dir))
    if not withheld or marker is None or marker.get("status") != STATUS_HALTED:
        return False
    _write(
        Path(record_dir),
        {**_keeping_halt_time(Path(record_dir), marker),
         HALT_RUN_ARTIFACTS_FIELD: {"withheld": dict(sorted(withheld.items()))}},
        mirror=False,
    )
    _index_call(
        "add_run", record_dir, withheld,
        sizing_rel=marker.get("sizing_rel") or "", prints=_withheld_prints(record_dir, withheld), reasons=withheld,
    )
    return True


def record_tests_not_landed(record_dir: Path, tests_not_landed: dict) -> bool:
    """Stamp ``tests_not_landed`` (``{test path: reason}``) on a ``halted`` marker: run-owned tests that import
    landed product and stayed out of the landing; False and no write when none or the marker is absent or not halted."""
    marker = _read(Path(record_dir))
    if not tests_not_landed or marker is None or marker.get("status") != STATUS_HALTED:
        return False
    kept = _keeping_halt_time(Path(record_dir), marker)
    _write(Path(record_dir), {**kept, "tests_not_landed": dict(sorted(tests_not_landed.items()))}, mirror=False)
    return True


def record_resume_stage(record_dir: Path, stage: dict) -> bool:
    """Stamp ``next_action.resume.stage`` (the kept.json pointer) on a ``halted`` marker whose
    ``next_action`` is a refire envelope; False and no write otherwise."""
    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") != STATUS_HALTED:
        return False
    action = marker.get(HALT_NEXT_ACTION_FIELD)
    if not is_refire_next_action(action):
        return False
    stamped = {**action, "resume": {**action["resume"], "stage": dict(stage)}}
    _write(Path(record_dir), {**_keeping_halt_time(Path(record_dir), marker), HALT_NEXT_ACTION_FIELD: stamped})
    return True


def halted_withheld(record_dir: Path) -> dict:
    """``{path: reason}`` the halt recorded as withheld; empty when absent or malformed."""
    return _withheld_of(_read(Path(record_dir)))


def _withheld_of(marker: Optional[dict]) -> dict:
    arts = marker.get(HALT_RUN_ARTIFACTS_FIELD) if marker else None
    raw = arts.get("withheld") if isinstance(arts, dict) else None
    return {k: v for k, v in raw.items() if isinstance(k, str)} if isinstance(raw, dict) else {}


def fresh_index_entry(record_dir: Path) -> "Optional[halted_withheld_index.RunEntry]":
    """The `halted_withheld_index` entry of the run owning `record_dir` (`<root>/<RECORD_DIR_ROOT>/<run>`)
    while it is fresh against the marker (`halted_withheld_index.fresh_entry`), else None: the caller
    opens `halted.json`. None for a dir outside that layout."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    root = _root_of(record_dir)
    if root is None:
        return None
    return idx.fresh_entry(root, os.path.basename(os.fspath(record_dir).rstrip("\\/")))


def halted_withheld_strict(record_dir: Path) -> dict:
    """`halted_withheld` over the strict read: empty when the marker is absent, `UnreadableHaltRecord` when corrupt.
    A run with a fresh `halted_withheld_index` entry (`fresh_index_entry`) that recorded a reason for every
    path is answered without opening its marker, with those reasons; an entry without them reads the marker."""
    entry = fresh_index_entry(record_dir)
    if entry is not None and entry.reasons is not None and all(p in entry.reasons for p in entry.paths):
        return {p: entry.reasons[p] for p in entry.paths}
    return _withheld_of(read_strict_run(record_dir))


#: `{halt, rewritten}` epochs: a non-halt rewrite of a `halted` marker moves its mtime, and `halt` keeps when the
#: halt was written. Read by the status line (`session_runs._line_view`) while the mtime is still that rewrite's.
HALT_TIME_KEPT_FIELD = "halt_time_kept"
HALT_TIME_KEPT_SLACK_SECS = 5.0


def _keeping_halt_time(record_dir: Path, marker: dict) -> dict:
    """`marker` with `HALT_TIME_KEPT_FIELD` stamped when it is `halted`; call just before rewriting it."""
    if marker.get("status") != STATUS_HALTED:
        return marker
    try:
        written = (record_dir / HALTED_FILE).stat().st_mtime
    except OSError:
        return marker
    kept = marker.get(HALT_TIME_KEPT_FIELD)
    if isinstance(kept, dict) and abs(written - kept.get("rewritten", 0.0)) <= HALT_TIME_KEPT_SLACK_SECS:
        written = kept.get("halt", written)
    return {**marker, HALT_TIME_KEPT_FIELD: {"halt": written, "rewritten": time.time()}}


def mark_revised(record_dir: Path, at: str) -> bool:
    """Stamp `revised_at` on a `halted` or `resumed` marker; False and no write when it is absent or neither."""
    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") not in (STATUS_HALTED, STATUS_RESUMED):
        return False
    _write(Path(record_dir), {**_keeping_halt_time(Path(record_dir), marker), REVISED_AT_FIELD: at})
    return True


def revised_halt(record_dir: Path) -> Optional[str]:
    """The `revised_at` value of a `halted` marker, or of a `resumed` one whose stamp the resume never consumed
    (a revision no replayed stage reads), else None. One marker read."""
    marker = _read(Path(record_dir))
    if marker is None:
        return None
    status = marker.get("status")
    if status not in (STATUS_HALTED, STATUS_RESUMED):
        return None
    value = marker.get(REVISED_AT_FIELD)
    if not isinstance(value, str) or not value:
        return None
    if status == STATUS_RESUMED and (REVISED_CONSUMED_FIELD not in marker or marker[REVISED_CONSUMED_FIELD] == value):
        return None
    return value


def unread_revision_ids(record_dir: Path) -> list:
    """Ids of the run's notes stamped after the revision the last resume consumed, oldest first; [] when none."""
    marker = _read(Path(record_dir)) or {}
    consumed = marker.get(REVISED_CONSUMED_FIELD)
    since = consumed if isinstance(consumed, str) else ""
    from coordinator_core.ops.dispatch_emit import run_notes

    return [e["id"] for e in run_notes.live(run_notes.entries(Path(record_dir) / "notes.jsonl", "")) if e["at"] > since]


def record_released(record_dir: Path, sha: str, reason: str) -> bool:
    """Stamp ``released: {reason, sha}`` on a ``halted`` marker, leaving it ``halted`` and resumable;
    False and no write when the marker is absent or not halted."""
    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") != STATUS_HALTED:
        return False
    kept = _keeping_halt_time(Path(record_dir), marker)
    _write(Path(record_dir), {**kept, HALT_RELEASED_FIELD: {"reason": reason, "sha": sha}})
    return True


def mark_halted(record_dir: Path, sizing_rel: str, marker: Optional[dict] = None) -> None:
    """Write `marker` (or a fresh one) as `halted` and index the run under `sizing_rel`; OSError propagates."""
    record_dir = Path(record_dir)
    norm = _norm(sizing_rel)
    payload = {**marker, "status": STATUS_HALTED} if marker is not None else {"status": STATUS_HALTED, "sizing_rel": norm}
    if not payload.get(HALT_RESUME_COMMAND_FIELD):
        from coordinator_core.ops.dispatch_emit.halt_pauses import recovery_command_for

        payload[HALT_RESUME_COMMAND_FIELD] = recovery_command_for(
            _root_or_parent(record_dir), record_dir.name, payload.get("sizing_rel") or norm,
            payload.get(HALT_PLAN_FIELD), halted=payload.get("halted"),
            next_action=payload.get(HALT_NEXT_ACTION_FIELD),
        )
    _write(record_dir, payload)
    _index_call("add_run", record_dir, halted_withheld(record_dir), sizing_rel=norm)


def mark_resumed(record_dir: Path, *, keep_request: bool = False) -> bool:
    """Rewrite a `halted` marker as `resumed`; False when no halted marker is present. An open resume request is closed,
    since the run was launched or replaced; `keep_request` leaves it open for a flip that only hands the call out."""
    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") != STATUS_HALTED:
        return False
    _write(Path(record_dir), {**marker, "status": STATUS_RESUMED, REVISED_CONSUMED_FIELD: marker.get(REVISED_AT_FIELD) or ""})
    if not keep_request:
        _clear_resume_stamp(Path(record_dir))
        _drop_handout(Path(record_dir))
    _index_call("remove_run", record_dir)
    _live_index_drop(record_dir)
    return True


def mark_resumed_executing(record_dir: Path) -> bool:
    """Rewrite a `halted` marker as `resumed` for a resume that relaunches the run, and stamp the run's
    `run-stage.json` forward (`staged`, `resumed_at`, phase `executing`); False and no write when no halted
    marker is present.

    Unlike `mark_resumed` the live-run row is kept: the relaunched run executes, so it keeps refusing
    overlapping asks. The halted index drops it and a stale resume request is cleared."""
    from coordinator_core.ops.dispatch_emit.ask_contract import stamp_run_resumed_at

    rd = Path(record_dir)
    marker = _read(rd)
    if marker is None or marker.get("status") != STATUS_HALTED:
        return False
    _write(rd, {**marker, "status": STATUS_RESUMED, REVISED_CONSUMED_FIELD: marker.get(REVISED_AT_FIELD) or ""})
    _index_call("remove_run", rd)
    _clear_resume_stamp(rd)
    stamp_run_stage_at(rd, "staged")
    stamp_run_resumed_at(rd)
    return True


STALL_CLEARED_FIELD = "stall_cleared"


def mark_stall_cleared(record_dir: Path, evidence: dict) -> bool:
    """Rewrite a `halted` / `staged_stall` marker as `resumed` carrying `evidence` under `STALL_CLEARED_FIELD`
    and return the stage to `staged`; False and no write for any other marker. The run never stopped, so
    unlike `mark_resumed` its live-run row is kept."""
    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") != STATUS_HALTED or marker.get("halted") != "staged_stall":
        return False
    _write(Path(record_dir), {**marker, "status": STATUS_RESUMED, STALL_CLEARED_FIELD: evidence})
    _index_call("remove_run", record_dir)
    stamp_run_stage_at(Path(record_dir), "staged")
    return True


def mark_retracted(record_dir: Path, reason: str) -> bool:
    """Rewrite a `halted` marker as `resumed` carrying `retracted_at` / `retracted_reason`, and re-stamp the
    run `staged`; False when no halted marker is present.

    Unlike `mark_resumed` the live-run index row stays: the run's driver is live, so it must keep refusing
    overlapping asks and stay in `staged_stall.scan`'s walk. The `staged` stamp is what that scan reads (a halt
    stamps the run `halted`)."""
    from datetime import datetime, timezone

    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") != STATUS_HALTED:
        return False
    _write(Path(record_dir), {
        **marker, "status": STATUS_RESUMED, REVISED_CONSUMED_FIELD: marker.get(REVISED_AT_FIELD) or "",
        RETRACTED_AT_FIELD: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), RETRACTED_REASON_FIELD: reason,
    })
    stamp_run_stage_at(Path(record_dir), "staged")
    _index_call("remove_run", record_dir)
    return True


SUPERSEDED_BASIS_FIELD = "superseded_basis"


def supersede_abandoned_reap(record_dir: Path, basis: str) -> bool:
    """Rewrite a `halted` marker of kind `abandoned` as `resumed` carrying `basis` under `SUPERSEDED_BASIS_FIELD`:
    the reap was contradicted by a live owner. False and no write for any other marker. Like `mark_retracted`,
    the live-run row is kept (the owner is live) and the halted index drops the run."""
    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") != STATUS_HALTED or marker.get("halted") != "abandoned":
        return False
    _write(Path(record_dir), {**marker, "status": STATUS_RESUMED, SUPERSEDED_BASIS_FIELD: basis})
    _index_call("remove_run", record_dir)
    return True


HALT_FIRE_ENDED = "fire_ended"
_MAX_FIRE_RECORDS = 64


def fire_record_matches_run(record: object, run_id: str) -> bool:
    """True when a fire record targets `run_id` directly, via `emitted_root`, by workflow script basename, or as one of
    its `child_workflows` (a warp run an outer ask's fire drives in its own process)."""
    if not isinstance(record, dict) or not run_id:
        return False
    if record.get("run_id") == run_id:
        return True
    emitted = record.get("emitted_root")
    if isinstance(emitted, dict) and emitted.get("run_id") == run_id:
        return True
    want_name = f"{run_id}.workflow.mjs"
    for container in (record, emitted):
        if isinstance(container, dict):
            sp = container.get("script_path")
            if isinstance(sp, str) and sp and sp.replace("\\", "/").rsplit("/", 1)[-1] == want_name:
                return True
    children = record.get("child_workflows")
    return isinstance(children, list) and any(
        isinstance(c, str) and c.replace("\\", "/").rsplit("/", 1)[-1] == want_name for c in children
    )


def _fire_records(repo_root: Path) -> "list | bool | None":
    """The newest `_MAX_FIRE_RECORDS` readable fire records, newest first; None when the registry is absent, True when it cannot be listed. Read fresh on every call."""
    from coordinator_core.session_hub_path import hub_for_common

    try:
        registry = hub_for_common(Path(repo_root) / ".git") / "workflow-fires"
        with os.scandir(registry) as it:
            entries = sorted(
                ((e.stat().st_mtime, e.path) for e in it if e.name.endswith(".json") and e.is_file()), reverse=True
            )
    except FileNotFoundError:
        return None
    except OSError:
        return True
    out = []
    for mtime, path in entries[:_MAX_FIRE_RECORDS]:
        record = _read_fire_record(path, mtime)
        if record is not None:
            out.append(record)
    return out


_FIRE_RECORD_CACHE: dict = {}


def _read_fire_record(path: str, mtime: float) -> Optional[dict]:
    """The parsed fire record at `path`, re-read only when its mtime or size moved; the dict is shared, so a caller never mutates it. None when unreadable."""
    try:
        size = os.stat(path).st_size
    except OSError:
        return None
    key = (mtime, size)
    cached = _FIRE_RECORD_CACHE.get(path)
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        parsed = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if len(_FIRE_RECORD_CACHE) >= 4 * _MAX_FIRE_RECORDS:
        _FIRE_RECORD_CACHE.clear()
    _FIRE_RECORD_CACHE[path] = (key, parsed)
    return parsed


def fire_live(repo_root: Path, run_id: str, since: Optional[float] = None) -> bool:
    """True when a headless fire record naming `run_id` is pending or running with a live driver pid.

    `since` (epoch seconds) skips records reserved before it, so only a fire started after that moment counts;
    a record with no numeric `reserved_at` is kept (unknown). Every record is judged through
    `fire_record_attached`.
    One registry listing, at most `_MAX_FIRE_RECORDS` small reads (the listing is read once per open `call_io_scope`); a registry that cannot be read counts as
    live (unknown is never a verdict that strands a run). Never spawns."""
    from coordinator_core.git import call_io_scope

    records = call_io_scope.memo("fire-records", str(repo_root), lambda: _fire_records(repo_root))
    if records is None:
        return False
    if records is True:
        return True
    for record in records:
        if not fire_record_matches_run(record, run_id):
            continue
        if since is None:
            if fire_record_attached(record):
                return True
            continue
        reserved = record.get("reserved_at")
        if isinstance(reserved, (int, float)) and reserved < since:
            continue
        if fire_record_attached(record):
            return True
    return False


RESUME_REQUESTED_FILE = "resume-requested-at.txt"


def stamp_resume_requested(record_dir: Path) -> bool:
    """Record in `RESUME_REQUESTED_FILE` the epoch second `dispatch.resume_paused` handed out the resume
    command; False and no write when no halted marker is present. The marker stays `halted` until a fire
    started after this stamp is live (`supersede_if_resume_fire_live`). A trap: the stamp lives beside the
    marker, never in it, because rewriting `halted.json` makes the run's minted token predate the halt."""
    import time

    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") != STATUS_HALTED:
        return False
    try:
        (Path(record_dir) / RESUME_REQUESTED_FILE).write_text(repr(time.time()), encoding="ascii")
    except OSError:
        return False
    return True


def _clear_resume_stamp(record_dir: Path) -> None:
    """Drop a resume stamp left by an earlier resume; a fresh halt starts with none."""
    try:
        (Path(record_dir) / RESUME_REQUESTED_FILE).unlink()
    except OSError:
        pass


def _drop_handout(record_dir: Path) -> None:
    from coordinator_core.ops.dispatch_emit.halt_resume_record import drop_handout

    drop_handout(record_dir)


def _resume_requested_at(record_dir: Path) -> Optional[float]:
    try:
        return float((Path(record_dir) / RESUME_REQUESTED_FILE).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def _stage_stamped_since(repo_root: Path, run_id: str, since: float) -> bool:
    """True when the run's `run-stage.json` carries a non-halted stage whose `last_activity_at` is at or after
    `since` in whole seconds, the stamp's own resolution: a resumed script launched on the Workflow tool leaves no headless fire record, its stage stamp is its only proof."""
    from datetime import datetime, timezone

    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    stage = read_run_stage(Path(repo_root), run_id) or {}
    at = stage.get("last_activity_at")
    if not isinstance(at, str) or stage.get("stage") in (None, "halted"):
        return False
    try:
        return datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() >= int(since)
    except ValueError:
        return False


def supersede_if_resume_fire_live(repo_root: Path, run_id: str) -> bool:
    """Rewrite a `halted` marker as `resumed` when it carries a resume stamp and a fire reserved at or after
    that stamp is pending or running; True then. A halted marker with no stamp, or whose only live fire
    predates the stamp, is left halted (False, no write)."""
    if not isinstance(run_id, str) or not safe_id(run_id):
        return False
    rd = Path(repo_root) / RECORD_DIR_ROOT / run_id
    marker = _read(rd)
    if marker is None or marker.get("status") != STATUS_HALTED:
        return False
    stamp = _resume_requested_at(rd)
    if stamp is None or not (fire_live(repo_root, run_id, since=stamp) or _stage_stamped_since(repo_root, run_id, stamp)):
        return False
    return mark_resumed(rd)


_LEGACY_DETACHED_EMIT_REASONS = ("the detached emit of ", "emit defect: the detached emit of ")


def supersede_detached_emit_halt(
    repo_root: Path, run_id: str, fire_id: str, evidence: Optional[dict] = None,
) -> bool:
    """Rewrite a stale detached-emit `run_failed` halt as `superseded` (evidence `fire-started` naming `fire_id`) when the run's script stands; True then.

    A halt of any other kind or origin, or a run with no script, is left halted (False, no write). The origin is the marker's
    `failure_origin`, or, for a marker written before that field, a reason starting with a detached-emit prefix. No refire is written."""
    from coordinator_core.ops.dispatch_emit import emit_failure
    from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

    if not isinstance(run_id, str) or not safe_id(run_id) or not (fire_id or evidence):
        return False
    rd = Path(repo_root) / RECORD_DIR_ROOT / run_id
    marker = _read(rd)
    if marker is None or marker.get("status") != STATUS_HALTED or marker.get("halted") != emit_failure._RUN_FAILED:
        return False
    reason = marker.get(HALT_REASON_FIELD)
    detached = marker.get(emit_failure.FAILURE_ORIGIN_FIELD) == emit_failure.ORIGIN_DETACHED_EMIT or (
        isinstance(reason, str) and reason.startswith(_LEGACY_DETACHED_EMIT_REASONS)
    )
    if not detached or not (Path(repo_root) / RUN_DIR_ROOT / f"{run_id}{RUN_SCRIPT_SUFFIX}").is_file():
        return False
    if not mark_superseded(rd, marker, evidence or {"kind": "fire-started", "fire_id": fire_id}):
        return False
    _index_call("remove_run", rd)
    return True


def supersede_emit_halt_by_live_stage(repo_root: Path, run_id: str) -> bool:
    """Supersede a stale detached-emit `run_failed` halt when the run's own stage proves it was started after it:
    a non-terminal stage that reached `staged_at`, fresh `last_activity_at`, a live owner session and a held run
    token (`live_runs._live_stage` without its halted-marker test). The interactive Workflow route of
    `dispatch.minted_run start` leaves no fire record, so `stamp_run_fire` never supersedes there. True when
    it wrote; a failed read answers False."""
    try:
        from datetime import datetime, timezone

        from coordinator_core.warm import live_runs

        stage = _read_run_stage(Path(repo_root) / RECORD_DIR_ROOT / run_id)
        name = stage.get("stage") if stage else None
        if not (isinstance(name, str) and name not in live_runs._TERMINAL_STAGES | {"minted"} and stage.get("staged_at")):
            return False
        ts = live_runs._parse_ts(stage.get("last_activity_at"))
        if ts is None or ts < datetime.now(timezone.utc) - live_runs.FRESHNESS_WINDOW:
            return False
        if not live_runs._owner_live(stage.get("session_id")) or not live_runs._token_held(Path(repo_root), run_id):
            return False
        return supersede_detached_emit_halt(repo_root, run_id, "", {"kind": "stage-live", "stage": name})
    except Exception:  # noqa: BLE001 -- unproven is not superseded
        return False


def _read_run_stage(run_dir: Path) -> Optional[dict]:
    try:
        data = json.loads((run_dir / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def fire_record_attached(record: dict) -> bool:
    """True when a fire record is pending or running after `fire._refresh_record_state` reclaims stale state.

    Read-only: the refreshed copy is never written back. A record the refresh cannot judge (a running record
    with no `pid`) counts as attached, since unknown never strands a run."""
    from coordinator_core.ops.workflow_fire import fire

    if record.get("state") not in ("pending", "running"):
        return False
    try:
        fresh = fire._refresh_record_state(record)
    except (KeyError, TypeError):
        return True
    return fresh.get("state") in ("pending", "running")


def halt_is_resumable(halted: object) -> bool:
    """True only for the halt kind a workflow resume can progress (`usage_limit`); the one rule shared by
    `dispatch.run_terminality` (`resumable`) and the halt marker's recovery (`halt_recovery_is_refire`)."""
    from coordinator_core.ops.dispatch_emit.halt_refire import HALT_USAGE_LIMIT

    return halted == HALT_USAGE_LIMIT


def halt_recovery_is_refire(halted: object) -> bool:
    """True for a named halt kind `halt_is_resumable` rejects: its recovery is a refire, never `dispatch.resume_paused`.
    A marker with no kind keeps the legacy resume command."""
    return isinstance(halted, str) and bool(halted) and not halt_is_resumable(halted)


def terminal_refire_next_action(halted: object, run_id: str, sizing_rel: object) -> Optional[dict]:
    """The engine-ask refire envelope for a sized halt whose kind is not resumable (`halt_recovery_is_refire`),
    else None: its recovery is a refire, never `dispatch.resume_paused`."""
    if not halt_recovery_is_refire(halted) or not isinstance(sizing_rel, str) or not sizing_rel:
        return None
    return refire_next_action_for(halted, run_id=run_id, sizing_rel=_norm(sizing_rel), detail=halt_reason_for(halted))


def rehalt_if_resumer_dead(repo_root: Path, run_id: str, reason: str) -> bool:
    """Rewrite a `resumed` marker as `halted` (`fire_ended`) when no live fire executes the run; False and no
    write otherwise.

    `resumed` means a resumer owns the run. When that fire ended without writing a terminal marker (a
    timeout kill, a crashed runtime) nothing else flips it, and every halted-only lookup then misses the run
    and mints a fresh one over its kept work. Called by the headless executor when its fire fails, and by
    `halted_run_named` for a run whose fire died before this writer existed."""
    if not isinstance(run_id, str) or not safe_id(run_id):
        return False
    rd = Path(repo_root) / RECORD_DIR_ROOT / run_id
    marker = _read(rd)
    if marker is None or marker.get("status") != STATUS_RESUMED or fire_live(repo_root, run_id):
        return False
    sizing_rel = marker.get("sizing_rel") if isinstance(marker.get("sizing_rel"), str) else None
    earlier = {k: v for k, v in marker.items() if k != HALT_NEXT_ACTION_FIELD}
    rehalted = {**earlier, "status": STATUS_HALTED, "halted": HALT_FIRE_ENDED, HALT_REASON_FIELD: reason[:500]}
    refire = terminal_refire_next_action(HALT_FIRE_ENDED, run_id, sizing_rel)
    if refire is not None:
        rehalted[HALT_NEXT_ACTION_FIELD] = refire
        rehalted[HALT_RESUME_COMMAND_FIELD] = refire["call"]
    _write(rd, rehalted)
    _index_call("add_run", rd, halted_withheld(rd), sizing_rel=sizing_rel)
    stamp_run_stage_at(rd, "halted")
    if sizing_rel:
        _schedule_resume_build(rd)
    return True


def mark_superseded(record_dir: Path, expected: dict, evidence: dict, dispositions: Optional[dict] = None) -> bool:
    """Rewrite the marker as `superseded` with `evidence` only if it still equals `expected` (the marker the
    caller verified against); False and no write when it is absent, changed, or no longer `halted`.

    `dispositions` (path -> DISPOSITION_*), when given, is also recorded under PATH_DISPOSITIONS_FIELD."""
    marker = _read(Path(record_dir))
    if marker is None or marker != expected or marker.get("status") != STATUS_HALTED:
        return False
    updated = {**marker, "status": STATUS_SUPERSEDED, SUPERSEDED_EVIDENCE_FIELD: evidence}
    if dispositions is not None:
        updated[PATH_DISPOSITIONS_FIELD] = dispositions
    _write(Path(record_dir), updated)
    _live_index_drop(record_dir)
    _record_judge(record_dir)
    return True


def restore_superseded_halt(record_dir: Path) -> bool:
    """Rewrite a `superseded` marker as `halted`, moving its evidence under `VOIDED_SUPERSEDE_FIELD`, and index the
    run again; False and no write when the marker is absent, unreadable, names no sizing, or is not `superseded`.
    The caller proves no successor holds the run: this helper checks only the marker."""
    rd = Path(record_dir)
    marker = _read(rd)
    if marker is None or marker.get("status") != STATUS_SUPERSEDED or not isinstance(marker.get("sizing_rel"), str):
        return False
    restored = {k: v for k, v in marker.items() if k != SUPERSEDED_EVIDENCE_FIELD}
    restored.update({"status": STATUS_HALTED, VOIDED_SUPERSEDE_FIELD: marker.get(SUPERSEDED_EVIDENCE_FIELD)})
    _write(rd, restored)
    _index_call("add_run", rd, halted_withheld(rd), sizing_rel=marker["sizing_rel"])
    return True


def mark_landed(record_dir: Path, sha: str, *, without_verdict: bool = False) -> bool:
    """Rewrite a `halted` or `resumed` marker as `landed` at `sha`; False and no write for any other status.

    A `landed` marker is skipped by `halted_run_for` / `halted_ask_run_for`, so a refire no longer resumes it.
    `without_verdict` stamps `landed_without_verdict: true`; the default writes no such key.
    """
    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") not in (STATUS_HALTED, STATUS_RESUMED):
        return False
    extra = {"landed_without_verdict": True} if without_verdict else {}
    _write(Path(record_dir), {**marker, "status": STATUS_LANDED, "sha": sha, **extra})
    _index_call("remove_run", record_dir)
    _live_index_drop(record_dir)
    stamp_run_stage_at(Path(record_dir), "landed")
    _drop_handout(Path(record_dir))
    return True


#: `halted` kind of a run that ran and ended with no halt record; mirrors `commit_stage_halt.HALT_UNRECORDED_END`.
UNRECORDED_END_HALT = "run-ended-unrecorded"
#: `zero_run_cause` a test-leg verdict reports -> the `halted` kind the run's script halts with; mirrors `ask_compose`'s co-tenant halts.
CO_TENANT_HALT_BY_CAUSE = {
    "co_tenant_dependency": "co_tenant_dependency",
    "co-tenant-wait": "co_tenant_wait",
    "co_tenant_cycle": "co_tenant_cycle",
}
_CAUSE_EVIDENCE_FILES = ("overlay-verdict.json", "test-leg.json")


def _unrecorded_halt_kind(record_dir: Path) -> tuple[str, str]:
    """(halted kind, reason) for a ran run with no marker: a co-tenant `zero_run_cause` in the run's test-leg
    verdicts names that halt, else `UNRECORDED_END_HALT`."""
    for name in _CAUSE_EVIDENCE_FILES:
        try:
            doc = json.loads((record_dir / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        kind = CO_TENANT_HALT_BY_CAUSE.get(doc.get("zero_run_cause")) if isinstance(doc, dict) else None
        if kind:
            return kind, f"the test leg ran no tests: {doc['zero_run_cause']}; the run ended with no halt record"
    return UNRECORDED_END_HALT, "run ended with no halt record (a halt whose commit stage could not record it, e.g. no run token)"


def unrecorded_halt(repo_root: Path, run_id: str, record_dir: Path) -> Optional[dict]:
    """The halt a run that ran but ended with no marker would be recorded under: `{halted, reason, sizing_rel}`, else None. Writes nothing.

    A run ran when its `run-stage.json` left `minted`; one at `minted`, `landed` or with no stage file never
    ran or already closed, and a present marker is never overwritten.
    """
    record_dir = Path(record_dir)
    if (record_dir / HALTED_FILE).exists():
        return None
    try:
        stage = json.loads((record_dir / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(stage, dict) or stage.get("stage") in (None, "minted", "landed"):
        return None
    kind, reason = _unrecorded_halt_kind(record_dir)
    return {"halted": kind, "reason": reason, "sizing_rel": bound_sizing_rel(repo_root, run_id)}


def record_unrecorded_halt(record_dir: Path, halt: dict) -> bool:
    """Write the `halted` marker for an `unrecorded_halt` result; False when the write failed. `_write` alone: no resume build."""
    try:
        _write(Path(record_dir), {"status": STATUS_HALTED, "halted": halt["halted"], "sizing_rel": halt["sizing_rel"], "reason": halt["reason"]})
    except OSError:
        return False
    return True


def reopen_red(record_dir: Path, sha: str, reds: list) -> Path:
    """Reopen a run whose post-land tripwire re-run went red: a `landed` or absent marker becomes `halted` /
    `HALT_POST_LAND_TRIPWIRE_RED` at `sha` carrying `reds`; any other status is kept and only gains `reds`.

    Returns the marker path; never raises (a failed write leaves the marker as it was). A reopened marker with a
    `sizing_rel` re-enters the lookup and halted-withheld indexes, so the owner's next fire of that sizing resumes it.
    Not `write_halt_marker`: that schedules a resume build.
    """
    rd = Path(record_dir)
    target = rd / HALTED_FILE
    try:
        marker = _read(rd) or {}
        if marker.get("status") in (None, STATUS_LANDED):
            earlier = {k: v for k, v in marker.items() if k not in (HALT_REASON_FIELD, HALT_NEXT_ACTION_FIELD)}
            payload = {**earlier, "status": STATUS_HALTED, "halted": HALT_POST_LAND_TRIPWIRE_RED, "sha": sha, "reds": list(reds),
                       HALT_REASON_FIELD: halt_reason_for(HALT_POST_LAND_TRIPWIRE_RED)}
        else:
            payload = {**_keeping_halt_time(rd, marker), "reds": list(reds)}
        _write(rd, payload)
        if payload["status"] == STATUS_HALTED:
            sizing = payload.get("sizing_rel")
            if isinstance(sizing, str) and sizing:
                _index_call("add_run", rd, halted_withheld(rd), sizing_rel=sizing)
            stamp_run_stage_at(rd, "halted")
    except Exception:  # noqa: BLE001 -- the caller is a detached post-step with no one to catch
        pass
    return target


def mark_closed(record_dir: Path, reason: str, at: str) -> bool:
    """Rewrite a `halted` or `resumed` marker as `closed` with `{reason, at}`: a terminal end for a
    halt that will never land (nothing withheld, owner gone). False and no write for any other status."""
    marker = _read(Path(record_dir))
    if not reason or marker is None or marker.get("status") not in (STATUS_HALTED, STATUS_RESUMED):
        return False
    _write(Path(record_dir), {**marker, "status": STATUS_CLOSED, "closed": {"reason": reason, "at": at}})
    _index_call("remove_run", record_dir)
    _live_index_drop(record_dir)
    _record_judge(record_dir)
    return True


def ran_under_engine(record_dir: Path) -> Optional[str]:
    """The engine sha the halt marker stamped (40-hex), else None (absent, unreadable, unstamped).

    Trap: never falls back to `resume.json`; every recompose restamps its `engine_sha` with the current
    engine, so a run resumed after a swap would read as current."""
    marker = _read(Path(record_dir))
    value = marker.get(HALT_ENGINE_FIELD) if marker else None
    return value if isinstance(value, str) and _SHA40.fullmatch(value) else None


def mark_superseded_by_refire(
    record_dir: Path, *, prior_engine: Optional[str], engine: Optional[str], at: str, successor: Optional[str] = None,
) -> bool:
    """Rewrite a `halted` or `resumed` marker as `superseded` with evidence kind `superseded-by-refire`: a
    fresh refire closes the prior run and credits none of its kept chunks. False and no write for any other
    status (landed, closed, superseded) or an absent marker.

    The run keeps its `halted_withheld_index` entry: a superseded run's withheld paths stay attributed to it
    until a successor lands (`co_tenant_owner.peer_hunk_runs`).

    The evidence records `prior_status` (the status overwritten) and, when known, the `successor` run id; a
    caller that mints the successor after this call stamps it with `stamp_refire_successor`. The pair lets
    `void_unstarted_supersede` undo the close when the successor's script never launched."""
    marker = _read(Path(record_dir))
    if marker is None or marker.get("status") not in (STATUS_HALTED, STATUS_RESUMED):
        return False
    evidence = {
        "kind": SUPERSEDED_BY_REFIRE, "prior_engine": prior_engine, "engine": engine, "at": at, "kept_credit": False,
        "prior_status": marker["status"],
    }
    if successor:
        evidence["successor"] = successor
    _write(Path(record_dir), {**marker, "status": STATUS_SUPERSEDED, SUPERSEDED_EVIDENCE_FIELD: evidence})
    _live_index_drop(record_dir)
    _record_judge(record_dir)
    return True


def _refire_evidence(marker: Optional[dict]) -> Optional[dict]:
    """The `superseded-by-refire` evidence of a `superseded` marker, else None."""
    return _superseded_evidence(marker, SUPERSEDED_BY_REFIRE)


def stamp_refire_successor(record_dir: Path, successor: str) -> bool:
    """Name `successor` in a `superseded-by-refire` marker that has none yet; False and no write for any other
    marker, an unsafe id, or a marker already naming a successor."""
    marker = _read(Path(record_dir))
    evidence = _refire_evidence(marker)
    if evidence is None or evidence.get("successor") or not isinstance(successor, str) or not safe_id(successor):
        return False
    _write(Path(record_dir), {**marker, SUPERSEDED_EVIDENCE_FIELD: {**evidence, "successor": successor}})
    return True


VOIDED_SUPERSEDE_FIELD = "voided_supersede"
_VOID_SCAN_CAP = 3


def _staged(record_dir: Path) -> bool:
    """True when the run's `run-stage.json` carries `staged_at`; unreadable or absent reads False."""
    try:
        stage = json.loads((record_dir / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(stage, dict) and "staged_at" in stage


def _void_successorless_refire_supersede(
    root: Path, name: str, rd: Path, marker: dict, evidence: dict, bound: dict,
) -> bool:
    """Restore staged run `name` whose `superseded-by-refire` close stamped no successor (the refire closed it
    onto its own reserved id). Voided only when no run of the sizing newer than `name` is halted, resumed or
    landed, or resumes `name`: such a run holds the work. There is no successor to retire."""
    if not _staged(rd):
        return False
    stamp = _run_stamp(name)
    for other, halt in bound.items():
        if other == name or _run_stamp(other) <= stamp:
            continue
        if (halt or {}).get("status") in (STATUS_HALTED, STATUS_RESUMED, STATUS_LANDED) or _resumes(root / RECORD_DIR_ROOT, other, name):
            return False
    restored = {k: v for k, v in marker.items() if k != SUPERSEDED_EVIDENCE_FIELD}
    restored.update({"status": STATUS_HALTED, VOIDED_SUPERSEDE_FIELD: evidence})
    _write(rd, restored)
    _index_call("add_run", rd, halted_withheld(rd), sizing_rel=marker["sizing_rel"])
    return True


def _void_refire_supersede(root: Path, name: str, bound: dict) -> bool:
    """Restore run `name` when its `superseded-by-refire` close names a successor whose script never launched.

    The marker returns to `halted` (a `resumed` prior returns to `halted` too: the resumer it had was closed
    by the refire), the evidence moves under `VOIDED_SUPERSEDE_FIELD`, and the never-started successor is
    retired so it is not read as the run's successor. Skipped when a halted or resumed run other than the
    successor is newer than `name`: that run, not this one, is the refire's target."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import successor_never_started

    rd = root / RECORD_DIR_ROOT / name
    marker = _read(rd)
    evidence = _refire_evidence(marker)
    successor = evidence.get("successor") if evidence else None
    if (
        evidence is None or evidence.get("prior_status") not in (STATUS_HALTED, STATUS_RESUMED)
        or not isinstance(marker.get("sizing_rel"), str)
    ):
        return False
    if successor is None:
        return _void_successorless_refire_supersede(root, name, rd, marker, evidence, bound)
    if not isinstance(successor, str) or not safe_id(successor) or successor == name:
        return False
    if successor == _REBUILDING_RUN.get():
        return False
    stamp = _run_stamp(name)
    if any(
        other != successor and _run_stamp(other) > stamp and (halt or {}).get("status") in (STATUS_HALTED, STATUS_RESUMED)
        for other, halt in bound.items()
    ):
        return False
    if not successor_never_started(root, successor):
        return False
    try:
        from coordinator_core.ops.dispatch_emit import run_token

        run_token.consume(root, successor)  # the never-launched successor's token would read it live
    except (OSError, ValueError):
        return False  # a live token keeps the successor reading live: leave the close in place
    restored = {k: v for k, v in marker.items() if k != SUPERSEDED_EVIDENCE_FIELD}
    restored.update({"status": STATUS_HALTED, VOIDED_SUPERSEDE_FIELD: evidence})
    _write(rd, restored)
    _index_call("add_run", rd, halted_withheld(rd), sizing_rel=marker["sizing_rel"])
    from datetime import datetime, timezone

    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir as run_record_dir

    srd = run_record_dir(root, successor)  # a minted run's record can sit under the scratch tree
    if not mark_shell_superseded(srd, successor=name, sizing_rel=marker["sizing_rel"], at=at):
        held = _read(srd)
        if held is not None and held.get("status") == STATUS_HALTED:  # a minted-not-started halt
            mark_superseded(
                srd, held, {"kind": SUPERSEDED_BY_SUCCESSOR, "successor": name, "at": at, "kept_credit": False},
            )
    return True


def void_unstarted_supersede(repo_root: Path, sizing_rel: str, run_id: object = None) -> Optional[str]:
    """Undo the newest `superseded-by-refire` close of `sizing_rel` whose successor never launched; the run id
    restored to `halted`, else None. `run_id`, when it names a run, is tried first. Reads the sizing's bound-run
    listing and at most `_VOID_SCAN_CAP` superseded markers; no git, no subprocess."""
    root = Path(repo_root)
    names = []
    if isinstance(run_id, str) and run_id.startswith(("warp-", "ask-")) and safe_id(run_id):
        names.append(run_id)
    bound_dir = _bound_dir(root, _norm(str(sizing_rel)))
    if not names and not (bound_dir.is_dir() or _dir_pending(bound_dir)):
        # Trap: bound_runs back-fills by scanning every record dir; a superseded close is always written through
        # _write, which fills the bound dir, so its absence means there is nothing to void and the scan is waste.
        return None
    bound = bound_runs(root, sizing_rel)
    superseded = sorted(
        (n for n, halt in bound.items() if n not in names and (halt or {}).get("status") == STATUS_SUPERSEDED),
        key=_run_stamp, reverse=True,
    )
    for name in names + superseded[:_VOID_SCAN_CAP]:
        if _void_refire_supersede(root, name, bound):
            return name
    return None


def revive_unstarted_supersede(repo_root: Path, run_id: str) -> bool:
    """True when `run_id` was `superseded-by-refire` onto a successor whose script never launched and is now
    restored to `halted`, so a start of it is not refused as past minted. Voids only `run_id`, never a sibling
    close; False and no write for any other marker. One marker read, plus the sizing's bound-run listing
    when the marker is a refire close; no git, no subprocess."""
    root = Path(repo_root)
    if not safe_id(run_id) or _refire_evidence(_read(root / RECORD_DIR_ROOT / run_id)) is None:
        return False
    sizing_rel = bound_sizing_rel(root, run_id)
    return bool(sizing_rel) and _void_refire_supersede(root, run_id, bound_runs(root, sizing_rel))


SUPERSEDED_BY_SUCCESSOR = "superseded-by-successor"


def mark_shell_superseded(record_dir: Path, *, successor: str, sizing_rel: str, at: str) -> bool:
    """Retire a minted-only shell whose sizing a `successor` run id took over: write a `superseded` marker
    (evidence kind `superseded-by-successor`, `superseded_by` the successor) and stamp the run-stage `halted`,
    so the minted reaper (`_stale_at_minted`) never halts it abandoned. False and no write when a marker
    already exists or the run-stage record reads past `minted` (a shell only)."""
    rd = Path(record_dir)
    if (rd / HALTED_FILE).exists() or not safe_id(successor):
        return False
    try:
        stage = json.loads((rd / "run-stage.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(stage, dict) or stage.get("stage") not in (None, "minted"):
        return False
    _write(rd, {
        "status": STATUS_SUPERSEDED,
        "halted": rd.name,
        "sizing_rel": _norm(sizing_rel),
        SUPERSEDED_EVIDENCE_FIELD: {"kind": SUPERSEDED_BY_SUCCESSOR, "successor": successor, "at": at, "kept_credit": False},
        PATH_DISPOSITIONS_FIELD: {},
        "superseded_by": successor,
    })
    _live_index_drop(rd)
    stamp_run_stage_at(rd, "halted")
    _record_judge(rd)
    return True


def _record_judge(record_dir: Path) -> None:
    """Record that no judge ran on a run closed or superseded without a verdict; best-effort."""
    try:
        record_terminal_judge_at(Path(record_dir))
    except (ValueError, OSError):
        pass


def mark_predecessors_landed(repo_root: Path, run_id: str, sha: str) -> list:
    """Stamp each `resumed` predecessor of `run_id` (its run.json `resumed_from` chain) landed at `sha`.

    Returns the run ids stamped. A predecessor not `resumed` (already landed, or halted again) is left
    alone; the walk is cycle-safe and capped at `CARRIED_HOP_CAP` hops. Never raises on a bad link.
    """
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    root = Path(repo_root)
    stamped: list = []
    visited = {run_id}
    cur = run_id
    for _ in range(rl.CARRIED_HOP_CAP):
        try:
            prev = (rl.read_run(record_dir(root, cur)) or {}).get(rl.RESUMED_FROM_FIELD)
            if not (isinstance(prev, str) and safe_id(prev)) or prev in visited:
                break
            marker = _read(record_dir(root, prev))
            if marker is not None and marker.get("status") == STATUS_RESUMED and mark_landed(record_dir(root, prev), sha):
                stamped.append(prev)
        except (OSError, ValueError):
            break
        visited.add(prev)
        cur = prev
    return stamped


_NAMED_RUN_PREFIXES = ("warp-", "ask-")


def named_halt_sizing(root: Path, named_id: str, call=None) -> "tuple[Optional[str], Optional[str]]":
    """(sizing_rel, refusal) for an ask-form submit naming `named_id`: the sizing its halt marker records,
    read once, else a refusal naming the id. A non-prefixed or unsafe id reads no marker. A `resumed` marker
    passes: the resume route re-halts it when its resumer is dead. Never rebinds the marker.

    `call(key, fn)` runs each disk read; a caller with a deadline passes one that may return `STALLED`."""
    from coordinator_core.ops.dispatch_emit.halt_resume_record import STALLED

    run = call if call is not None else (lambda _key, fn: fn())
    if not named_id.startswith(_NAMED_RUN_PREFIXES) or not safe_id(named_id):
        return None, f"resume_run_id {named_id} is not a warp or ask run id. Next: drop it, or name the halted run."
    try:
        from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

        rd = record_dir(root, named_id)
        marker = run(("named-halt", str(root), named_id), lambda: read_strict_run(rd))
    except UnreadableHaltRecord:
        return None, f"Run {named_id} has an unreadable halt marker. Next: resume it with its `sizing`."
    except (OSError, ValueError):
        return None, f"Run {named_id} has no readable record. Next: drop resume_run_id, or name the halted run."
    if marker is STALLED:
        return None, f"The halt-marker read of run {named_id} outran its budget. Next: submit again."
    if not isinstance(marker, dict) or marker.get("status") not in (STATUS_HALTED, STATUS_RESUMED):
        return None, f"Run {named_id} is not halted. Next: drop resume_run_id, or name the halted run."
    if marker.get("status") == STATUS_RESUMED:
        try:
            live = run(("named-resumer", str(root), named_id), lambda: fire_live(root, named_id))
        except (OSError, ValueError):
            live = True
        if live is STALLED:
            return None, f"The resumer check of run {named_id} outran its budget. Next: submit again."
        if live:
            return None, f"Run {named_id} is resumed and its resumer is still live. Next: wait for its completion, or revise it in place."
    sizing_rel = marker.get("sizing_rel")
    if not isinstance(sizing_rel, str) or not sizing_rel.strip():
        return None, f"Run {named_id} records no sizing. Next: resume it with its `sizing`."
    return sizing_rel.strip(), None


def named_effective_stop_after(rd: Path, call_value: object) -> Optional[str]:
    """The stop-after a submit naming the run at `rd` runs under: the call's own value (the EM's clear), else
    `plan` when the run or an ancestor in its lineage holds a live stop-after marker, else None. The one
    derivation the hook echo and the op preflight share."""
    from coordinator_core.ops.dispatch_emit.ask_contract import lineage_stop_after

    if call_value == STOP_AFTER_CLEAR:
        return None
    if isinstance(call_value, str) and call_value:
        return call_value
    return lineage_stop_after(_root_or_parent(rd), rd.name)
