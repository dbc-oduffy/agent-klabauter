"""Open fire records and exact-session observations of known runs."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from pathlib import Path
from typing import Iterator

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.workflow_fire.intended_stop import INTENDED_STOP_OUTCOMES

_TERMINAL_STAGES = frozenset({"landed", "halted"})


@dataclass(frozen=True)
class SessionRun:
    """One run-stage observation, including a terminal stage when recorded."""

    run_id: str
    stage: str
    terminal_outcome: str | None = None
    fire_id: str | None = None
    exit_code: int | None = None
    next_action: str | None = None
    freshness: str | None = None


def fire_outcome(record: dict) -> str | None:
    """`failed`, `clean` or `unknown` for an exited fire record; None while it has not exited.

    An intended stop (`parked`, `handed_over`, `waiting_for_answer`) reads as itself; any other recorded outcome, `chained` and `not_landed` included, reads as `unknown`."""
    if record.get("state") != "exited":
        return None
    code = record.get("exit_code")
    code = code if type(code) is int else None
    outcome = record.get("outcome")
    if outcome == "failed" or code not in (None, 0):
        return "failed"
    return outcome if outcome in ("clean", "unknown", *INTENDED_STOP_OUTCOMES) else "unknown"


# invariant: the signature is every record's (name, mtime_ns, size), so a replace inside one directory timestamp tick still invalidates.
_FIRE_INDEX: dict[str, tuple[tuple, "_RegistryScan"]] = {}
_FIRE_INDEX_MAX = 8

UNIQUE = "unique"
AMBIGUOUS = "ambiguous"
UNAVAILABLE = "unavailable"
STAGE_BINDING = "stage_binding"
SOLE_RECORD = "sole_record"


@dataclass(frozen=True)
class FireOwnership:
    """Typed owner of one run id: `unique` (fire_id and record set), `ambiguous` or `unavailable` (never a pick)."""

    run_id: str
    status: str
    fire_id: str | None = None
    record: dict | None = None
    candidates: tuple[str, ...] = ()
    reason: str | None = None
    basis: str | None = None

    def as_reply(self) -> dict:
        """Wire fields naming a non-unique outcome; empty for a unique one."""
        if self.status == UNIQUE:
            return {}
        reply: dict = {"ownership": self.status, "ownership_reason": self.reason}
        if self.candidates:
            reply["candidates"] = list(self.candidates)
        return reply


@dataclass(frozen=True)
class _RegistryScan:
    by_run: dict[str, tuple[tuple[str, dict], ...]]
    unreadable: dict[str, str | None]

    def unreadable_for(self, run_id: str) -> int:
        """Unreadable records that may be `run_id`'s: every one the owner index does not give to another run."""
        return sum(1 for owner in self.unreadable.values() if owner is None or owner == run_id)


def _index_owners(registry: Path, stems: set[str]) -> dict[str, str]:
    """fire id -> run id from owner-index entries, for `stems` only; a nomination, never a binding."""
    found: dict[str, str] = {}
    try:
        for session in (registry / "owners").iterdir():
            if not session.is_dir() or session.is_symlink():
                continue
            for lane in session.iterdir():
                if not lane.is_dir() or lane.is_symlink():
                    continue
                for stem in stems - found.keys():
                    try:
                        named = json.loads((lane / stem).read_text(encoding="utf-8")).get("run_id")
                    except (OSError, ValueError, AttributeError):
                        continue
                    if isinstance(named, str) and named:
                        found[stem] = named
    except OSError:
        pass
    return found


def _registry_signature(registry: Path) -> tuple:
    entries = []
    with os.scandir(registry) as scan:
        for entry in scan:
            if entry.name.endswith(".json"):
                info = entry.stat()
                entries.append((entry.name, info.st_mtime_ns, info.st_size))
    return (registry.stat().st_mtime_ns, tuple(sorted(entries)))


def _scan_registry(repo_root: Path | str | None) -> tuple[_RegistryScan | None, str | None]:
    """Cached read of every record in the registry, grouped by run id; (None, reason) when it cannot be read."""
    from coordinator_core.ops.workflow_fire import fire

    try:
        registry = fire._registry_dir(None if repo_root is None else str(repo_root))
        mtime = _registry_signature(registry)
    except (OSError, RuntimeError) as exc:
        return None, f"fire registry unreadable: {exc}"
    cached = _FIRE_INDEX.get(str(registry))
    if cached is not None and cached[0] == mtime:
        return cached[1], None
    grouped: dict[str, list[tuple[str, dict]]] = {}
    unreadable_stems: set[str] = set()
    for path in registry.glob("*.json"):
        try:
            record = fire._read_record(path)
        except UnicodeError:
            record = None
        if record is None:
            unreadable_stems.add(path.stem)
            continue
        run_id = record.get("run_id") if isinstance(record, dict) else None
        if not isinstance(run_id, str) or not run_id:
            continue
        fire_id = record.get("fire_id")
        grouped.setdefault(run_id, []).append((fire_id if isinstance(fire_id, str) and fire_id else path.stem, record))
    owners = _index_owners(registry, unreadable_stems) if unreadable_stems else {}
    scan = _RegistryScan({run_id: tuple(sorted(rows, key=lambda row: row[0])) for run_id, rows in grouped.items()},
                         {stem: owners.get(stem) for stem in unreadable_stems})
    _FIRE_INDEX.pop(str(registry), None)
    _FIRE_INDEX[str(registry)] = (mtime, scan)
    while len(_FIRE_INDEX) > _FIRE_INDEX_MAX:
        del _FIRE_INDEX[next(iter(_FIRE_INDEX))]
    return scan, None


def _stage_binding(repo_root: Path | str | None, run_id: str) -> tuple[str | None, float | None]:
    """The fire id the run's own stage record names and the epoch its current generation began; (None, None) when unbound.

    The stage record is authoritative for this run because `stamp_run_fire` writes `fire_id` into it from the fire
    that reserved this run id (headless reservation and the native spawn), and a re-armed run wall drops it
    (`write_run_stage_at`). A pointer surviving from an earlier generation is caught by the caller: the generation
    began at `wall_started_at` (else `started_at`), and a fire born before it is not this generation's."""
    if repo_root is None:
        return None, None
    from coordinator_core.ops.dispatch_emit.ask_contract import WALL_START_FIELD, read_run_stage

    stage = read_run_stage(Path(repo_root), run_id)
    bound = stage.get("fire_id") if stage else None
    if not isinstance(bound, str) or not bound:
        return None, None
    return bound, _epoch(stage.get(WALL_START_FIELD)) or _epoch(stage.get("started_at"))


def _ownership(repo_root: Path | str | None, run_id: str, scan: _RegistryScan) -> FireOwnership:
    rows = scan.by_run.get(run_id, ())
    candidates = tuple(fire_id for fire_id, _ in rows)
    unreadable = scan.unreadable_for(run_id)
    if not rows:
        reason = "no fire record names this run"
        if unreadable:
            reason += f" ({unreadable} registry record(s) could not be read)"
        return FireOwnership(run_id, UNAVAILABLE, reason=reason)
    if len(rows) > 1 or unreadable:
        bound, generation_start = _stage_binding(repo_root, run_id)
        if bound is not None and candidates.count(bound) == 1:
            fire_id, record = next(row for row in rows if row[0] == bound)
            born = _epoch(record.get("started_at"))
            if generation_start is not None and (born is None or born < generation_start):
                return FireOwnership(run_id, UNAVAILABLE, candidates=candidates,
                                     reason=f"the stage binding names fire {fire_id}, which predates this run generation")
            return FireOwnership(run_id, UNIQUE, fire_id, dict(record), candidates, basis=STAGE_BINDING)
    if len(rows) > 1:
        return FireOwnership(run_id, AMBIGUOUS, candidates=candidates,
                             reason=f"{len(rows)} fire records name this run and no stage binding selects one")
    if unreadable:
        return FireOwnership(run_id, UNAVAILABLE, candidates=candidates,
                             reason=f"{unreadable} registry record(s) could not be read, so a unique owner is unproven")
    fire_id, record = rows[0]
    return FireOwnership(run_id, UNIQUE, fire_id, dict(record), candidates, basis=SOLE_RECORD)


def resolve_run_fire(repo_root: Path | str | None, run_id: str) -> FireOwnership:
    """Typed owner of `run_id`: the run stage's own fire binding when it names a record of the run, else the only record.

    Several records without a binding is `ambiguous`; no record, an unreadable registry or unreadable records beside a
    lone match is `unavailable`. Never the newest of many. Read-only."""
    scan, reason = _scan_registry(repo_root)
    if scan is None:
        return FireOwnership(run_id, UNAVAILABLE, reason=reason)
    return _ownership(repo_root, run_id, scan)


def fire_record_of_run(repo_root: Path | str | None, run_id: str, fire_id: str) -> dict | None:
    """The registry record of ``fire_id`` when it names ``run_id``, else None. Read-only; never picks among fires."""
    scan, _ = _scan_registry(repo_root)
    for candidate, record in (scan.by_run.get(run_id, ()) if scan is not None else ()):
        if candidate == fire_id:
            return dict(record)
    return None


def fire_records_by_run(repo_root: Path) -> dict[str, FireOwnership]:
    """Typed owner of every run id the registry names; empty when the registry is unreadable.

    A run with several records and no stage binding is `ambiguous`, never its newest record."""
    scan, _ = _scan_registry(repo_root)
    if scan is None:
        return {}
    return {run_id: _ownership(repo_root, run_id, scan) for run_id in scan.by_run}


def session_run_status(
    repo_root: Path, session_id: str, run_id: str, *, include_phase: bool = False,
    generation: str | None = None, observed_at: float | None = None, allow_unfired: bool = False,
) -> SessionRun | None:
    """Read a known run, scoped to the current fire if a registration generation is supplied."""
    from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_stage

    if not session_id or not run_id:
        return None
    if generation is not None and not allow_unfired:
        return scoped_session_run_status(repo_root, session_id, generation, observed_at, only_run_id=run_id)
    record = read_run_stage(repo_root, run_id)
    if not record or record.get(SUBMITTER_FIELD, record.get("session_id")) != session_id:
        return None
    if generation is not None and record.get("registration_generation", generation) != generation:
        return None
    return _run_stage(run_id, record, include_phase=include_phase)


def _run_stage(run_id: str, record: dict, *, include_phase: bool) -> SessionRun | None:
    from coordinator_core.ops.dispatch_emit.ask_contract import PHASE_FIELD, RUN_PHASES, RUN_STAGES

    stage = record.get("stage")
    if not isinstance(stage, str) or stage not in RUN_STAGES:
        return None
    phase = record.get(PHASE_FIELD)
    if include_phase and stage == "staged" and isinstance(phase, str) and phase in RUN_PHASES:
        return SessionRun(run_id, phase)
    return SessionRun(run_id, stage, stage if stage in _TERMINAL_STAGES else None)


def _epoch(value: object) -> float | None:
    if type(value) in (int, float) and isfinite(value):
        return value
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.timestamp() if stamp.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _planning_activity(phase: object, label: object) -> str | None:
    if isinstance(phase, str) and phase.casefold() == "plan" and isinstance(label, str):
        activity = label.partition(":")[0]
        if activity in ("pre-planning", "research-leg", "plan-author"):
            return activity
    return None


def journal_phase_event(event: dict) -> str | None:
    if event.get("type") == "event":
        if event.get("event") == "phase":
            return _display_phase(event.get("phase"))
        if event.get("event") == "agent-start":
            return _planning_activity(event.get("phase"), event.get("label"))
    if event.get("type") == "agent" and isinstance(options := event.get("options"), dict):
        phase = _display_phase(options.get("phase"))
        if phase is not None:
            label = event.get("label")
            if not isinstance(label, str):
                label = options.get("label")
            return _planning_activity(phase, label) or phase
    return None


def _journal_phase(registry: Path, fire_id: str) -> str | None:
    path = registry / "headless" / fire_id / "journal.jsonl"
    try:
        with path.open("rb") as journal:
            end = journal.seek(0, 2)
            for tail_limit in (4 * 1024, 128 * 1024):
                journal.seek(max(0, end - tail_limit - 1))
                tail = journal.read(min(end, tail_limit + 1))
                if end > tail_limit:
                    tail = tail.partition(b"\n")[2]
                phase = _phase_from_tail(tail)
                if phase is not None or end <= tail_limit:
                    return phase
    except OSError:
        return None
    return None


def _phase_from_tail(tail: bytes) -> str | None:
    for line in reversed(tail.splitlines()):
        if b'"phase"' not in line and b'"agent"' not in line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(event, dict):
            continue
        phase = journal_phase_event(event)
        if phase is not None:
            return phase
        if event.get("type") == "agent":
            label = event.get("label")
            options = event.get("options")
            if not isinstance(label, str) and isinstance(options, dict):
                label = options.get("label")
            if isinstance(label, str):
                prefix = label.partition(":")[0]
                return prefix if prefix in ("review", "plan-author") else "executing"
    return None


def _display_phase(value: object) -> str | None:
    if not isinstance(value, str) or not value.isprintable():
        return None
    phase = value.strip()
    if not 0 < len(phase) <= 40:
        return None
    canonical = phase.casefold()
    return canonical if canonical in ("review", "plan-author", "executing") else phase


def scoped_session_run_status(
    repo_root: Path, session_id: str, generation: str, observed_at: float | None, *,
    bound_run_id: str | None = None, bound_fire_id: str | None = None, only_run_id: str | None = None,
) -> SessionRun | None:
    """Recover the current owned fire in this repo, preferring active runs over finished runs."""
    from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_stage
    from coordinator_core.ops.workflow_fire import fire

    try:
        registry = fire._registry_dir(str(repo_root))
    except (OSError, RuntimeError):
        return None
    if bound_run_id:
        stage = read_run_stage(repo_root, bound_run_id) or {}
        fire_id = bound_fire_id
        if (fire_id is None and stage.get(SUBMITTER_FIELD, stage.get("session_id")) == session_id
                and stage.get("registration_generation") == generation
                and stage.get("stage") in ("minted", "staged")):
            fire_id = stage.get("fire_id")
        if isinstance(fire_id, str) and safe_id(fire_id):
            record = fire._read_record(fire._record_path(registry, fire_id))
            if (_owned_fire(record, fire_id, session_id) and record.get("run_id") == bound_run_id
                    and record.get("registration_generation", generation) == generation):
                record = _observe_headless_state(record)
                if record.get("state") in ("pending", "running"):
                    return _project_fire(registry, record, stage)

    remembered_run = only_run_id or bound_run_id
    if remembered_run:
        record = _recover_admitted_fire(repo_root, registry, session_id, generation, remembered_run)
        if record is not None:
            stage = read_run_stage(repo_root, remembered_run) or {}
            return _project_fire(registry, record, stage)

    from coordinator_core.ops.workflow_fire import fire_owner_index

    candidates = None
    if os.name == "nt":
        from coordinator_core.ops.workflow_fire import ntfs_receipt_owners

        candidates = ntfs_receipt_owners.candidates(registry, session_id)
    elif fire_owner_index.ready_for_read(registry):
        ids = fire_owner_index.list_owner_fires(registry, session_id, generation)
        if ids is not None:
            candidates = (fire._record_path(registry, fire_id) for fire_id in ids)
    if candidates is None:
        candidates = registry.glob("*.json")
    latest: dict[str, tuple[tuple[float, str], dict, dict]] = {}
    stages: dict[tuple[Path, str], dict] = {}
    for path in candidates:
        try:
            record = fire._read_record(path)
        except UnicodeError:
            continue
        if not safe_id(path.stem) or not _owned_fire(record, path.stem, session_id):
            continue
        run_id = record.get("run_id")
        if not isinstance(run_id, str) or not safe_id(run_id) or record.get("state") not in ("pending", "running", "exited"):
            continue
        if only_run_id is not None and run_id != only_run_id:
            continue
        started = _epoch(record.get("started_at")) or _epoch(record.get("reserved_at"))
        key = (started or 0, path.stem)
        if run_id in latest and latest[run_id][0] >= key:
            continue
        fire_root = record.get("repo_root")
        root = Path(fire_root) if isinstance(fire_root, str) and Path(fire_root).is_absolute() else repo_root
        if root != repo_root and root.resolve() != repo_root.resolve():
            continue
        stage_key = (root, run_id)
        if stage_key not in stages:
            stages[stage_key] = read_run_stage(root, run_id) or {}
        stage = stages[stage_key]
        submitter = stage.get(SUBMITTER_FIELD, stage.get("session_id"))
        if submitter and submitter != session_id:
            continue
        token_source = record
        if "registration_generation" not in record and stage.get("fire_id") == path.stem:
            token_source = stage
        if "registration_generation" in token_source and token_source["registration_generation"] != generation:
            continue
        if "registration_generation" not in token_source:
            # Legacy timestamps have second precision. Ambiguous overlap cannot prove ownership.
            original = _epoch(stage.get("started_at"))
            if observed_at is None or started is None or original is None or min(started, original) < int(observed_at) + 1:
                continue
        latest[run_id] = (key, record, stage)

    if not latest:
        return None
    fallback = max(latest.values(), key=lambda item: item[0])
    active = sorted((item for item in latest.values() if item[1]["state"] != "exited"),
                    key=lambda item: item[0], reverse=True)
    for key, record, stage in active:
        record = _observe_headless_state(record)
        if record["state"] != "exited":
            return _project_fire(registry, record, stage)
        if key == fallback[0]:
            fallback = (key, record, stage)
    _, record, stage = fallback
    return _project_fire(registry, record, stage)


def _recover_admitted_fire(repo_root: Path, registry: Path, session_id: str, generation: str, run_id: str) -> dict | None:
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.emission_receipt import read_script_admission
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.ops.workflow_fire.receipt import read_host_fire

    token = run_token.live_record(repo_root, run_id)
    if token is None or token.get("session_id") != session_id or not isinstance(token.get("script_path"), str):
        return None
    try:
        binding = read_script_admission(repo_root, token["script_path"])
        if binding is None:
            return None
        script, admission = binding
        fire_id = admission.get("fire_id") if isinstance(admission, dict) else None
        host = None
        if fire_id is None:
            host = read_host_fire(repo_root, script)
            if host and host.get("minted_at") == token.get("minted_at"):
                fire_id = host.get("fire_id")
        if not isinstance(fire_id, str) or not safe_id(fire_id):
            return None
        record = fire._read_record(fire._record_path(registry, fire_id))
        if (not _owned_fire(record, fire_id, session_id) or record.get("run_id") != run_id
                or record.get("registration_generation") != generation
                or record.get("state") not in ("pending", "running")
                or not isinstance(record.get("repo_root"), str) or not Path(record["repo_root"]).is_absolute()
                or Path(record["repo_root"]).resolve() != repo_root.resolve()):
            return None
        source = record
        if host:
            source = record.get("emitted_root")
            if (not isinstance(source, dict) or source.get("run_id") != run_id
                    or source.get("caller_session_id") != session_id
                    or not isinstance(host.get("script_sha256"), str)
                    or source.get("script_sha256") != host["script_sha256"]):
                return None
        if not isinstance(source.get("script_path"), str) or Path(source["script_path"]).resolve() != script:
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    observed = _observe_headless_state(record)
    return observed if observed.get("state") in ("pending", "running") else None


def _owned_fire(record: dict | None, fire_id: str, session_id: str) -> bool:
    return (isinstance(record, dict) and record.get("executor") == "headless"
            and record.get("caller_session_id") == session_id and record.get("fire_id") == fire_id)


def _observe_headless_state(record: dict) -> dict:
    if record.get("state") != "running" or not isinstance(record.get("pid"), int):
        return record
    from coordinator_core.ops.workflow_fire.notify import _refresh_headless

    return _refresh_headless(record)


def _parked_after_plan(record: dict) -> bool:
    error = record.get("error")
    prefix = "RuntimeError: engine wake digest halted: "
    if not isinstance(error, str) or not error.startswith(prefix + "parked after plan:"):
        return False
    root = record.get("repo_root")
    if not isinstance(root, str) or not Path(root).is_absolute() or not safe_id(record["run_id"]):
        return False
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, HALT_WAITS_ON_FIELD, STOP_AFTER_KEY, STOP_AFTER_PLAN, record_dir

    marker = halted_run._read(record_dir(Path(root), record["run_id"])) or {}
    return (marker.get("status") == "halted" and marker.get("halted") == HALT_PARKED
            and marker.get(HALT_WAITS_ON_FIELD) == {STOP_AFTER_KEY: STOP_AFTER_PLAN}
            and marker.get("reason") == error.removeprefix(prefix))


OWNER_REFRESH_FILE = "owner-refresh.json"
OWNER_REFRESH_FAILED = "refresh_failed"


def _owner_refresh_failed(registry: Path, fire_id: str) -> bool:
    try:
        marker = json.loads((registry / "headless" / fire_id / OWNER_REFRESH_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(marker, dict) and marker.get("state") == OWNER_REFRESH_FAILED


def _project_fire(registry: Path, record: dict, stage: dict) -> SessionRun:
    fire_id = record["fire_id"]
    run_id, state = record["run_id"], record["state"]
    exit_code = record.get("exit_code")
    exit_code = exit_code if type(exit_code) is int else None
    outcome = record.get("outcome")
    if state == "exited" and (outcome == "failed" or exit_code not in (None, 0)):
        terminal = "parked" if _parked_after_plan(record) else "failed"
        return SessionRun(run_id, state, terminal, fire_id, exit_code)
    if state == "running" and _owner_refresh_failed(registry, fire_id):
        return SessionRun(run_id, OWNER_REFRESH_FAILED, fire_id=fire_id)
    if stage.get("fire_id") == fire_id:
        current = _run_stage(run_id, stage, include_phase=True)
        if current is not None and (state != "exited" or current.terminal_outcome is not None):
            if state == "running" and current.stage in ("minted", "staged"):
                phase = _journal_phase(registry, fire_id)
                if phase is not None:
                    return SessionRun(run_id, phase, fire_id=fire_id)
            return SessionRun(run_id, current.stage, current.terminal_outcome, fire_id, exit_code)
    if state == "exited":
        return SessionRun(run_id, state, outcome if outcome in ("clean", "unknown") else "unknown", fire_id, exit_code)
    phase = _journal_phase(registry, fire_id) if state == "running" else None
    return SessionRun(run_id, phase or state, fire_id=fire_id)


def read_run_ownership(script_path: "str | None", record_session_id: str) -> dict:
    """Ownership proof for a run, from one read of `<script_path>.emitted.json`. Never raises.

    Keys: `emitting_session_id` (the receipt's `session_id`, else `record_session_id`),
    `record_session_id`, `sizing_path` ("unknown" when no receipt or key), `pm_turn` (None when
    absent), `ask_rows` (list) and `sidecar_found`. A receipt `session_id` that differs from
    `record_session_id` is returned as-is, so a caller can name both.
    """
    ownership = {"emitting_session_id": record_session_id, "record_session_id": record_session_id,
                 "sizing_path": "unknown", "pm_turn": None, "ask_rows": [], "sidecar_found": False}
    try:
        if not isinstance(script_path, str) or not script_path:
            return ownership
        receipt = json.loads(Path(script_path + ".emitted.json").read_text(encoding="utf-8"))
        if not isinstance(receipt, dict):
            return ownership
        ownership["sidecar_found"] = True
        emitter = receipt.get("session_id")
        if isinstance(emitter, str) and emitter:
            ownership["emitting_session_id"] = emitter
        sizing = receipt.get("sizing_path")
        if isinstance(sizing, str) and sizing:
            ownership["sizing_path"] = sizing
        serves = receipt.get("serves")
        if isinstance(serves, dict):
            rows = serves.get("ask_rows")
            if isinstance(rows, list):
                ownership["ask_rows"] = [row for row in rows if isinstance(row, str) and row]
            turn = serves.get("pm_turn")
            if turn is not None and not isinstance(turn, bool) and isinstance(turn, (int, str)):
                ownership["pm_turn"] = turn
    except Exception:  # noqa: BLE001 -- ownership proof is advisory; a bad receipt reads as absent
        pass
    return ownership


def _read_tail(transcript_path: str) -> str:
    from coordinator_core.workflow_watch.tail import TailReader

    return TailReader(transcript_path, seek_to_tail=True).poll() or ""


def _task_gone_in_tail(transcript_path: str, task_id: str, text: "str | None" = None) -> bool:
    """True when the tail holds the harness's `No task found with ID: <task_id>`. Never raises."""
    try:
        text = _read_tail(transcript_path) if text is None else text
    except Exception:  # noqa: BLE001
        return False
    return f"No task found with ID: {task_id}" in (text or "")


def _task_finished_in_tail(transcript_path: str, task_id: str, text: "str | None" = None) -> bool:
    """True when the tail holds a `<task-notification>` for `task_id` with a terminal status
    (completed, failed, killed). Never raises."""
    try:
        text = _read_tail(transcript_path) if text is None else text
    except Exception:  # noqa: BLE001
        return False
    pattern = (r"<task-id>" + re.escape(task_id)
               + r"</task-id>.{0,300}?<status>(?:completed|failed|killed)</status>")
    return re.search(pattern, text or "", re.DOTALL) is not None


def _task_paused_in_tail(transcript_path: str, task_id: str, text: "str | None" = None) -> bool:
    """True when one tail line holds `task_id` and `not running, status: paused`. Never raises."""
    try:
        text = _read_tail(transcript_path) if text is None else text
    except Exception:  # noqa: BLE001
        return False
    return any(task_id in line and "not running, status: paused" in line
               for line in (text or "").splitlines())


def _superseded_by_live_run(record: dict, records: list, now: float) -> bool:
    """True when a newer record of the same args has a journal that is not stalled. Same args
    alone match when they name a `sizing`; otherwise scriptPath must match too."""
    from coordinator_core.workflow_watch import stall

    fired_at = record.get("fired_at")
    for other in records:
        other_fired = other.get("fired_at")
        if (other is record or other.get("pending")
                or not isinstance(other_fired, (int, float)) or other_fired <= fired_at
                or other.get("task_id") == record.get("task_id")):
            continue
        args = record.get("args")
        same_sizing = isinstance(args, dict) and isinstance(args.get("sizing"), str) and bool(args["sizing"])
        same_run = other.get("args") == args and (
            same_sizing or other.get("scriptPath") == record.get("scriptPath"))
        other_dir = other.get("transcript_dir")
        if not same_run or not isinstance(other_dir, str):
            continue
        journal = os.path.join(other_dir, "journal.jsonl")
        if os.path.isfile(journal) and stall.scan_for_stall(journal, now) is None:
            return True
    return False


def classify_workflow_run(
    record: dict, records: list, tail_text: "str | None", transcript_path: str, now: float,
    *, marker_present: bool, horizon: bool = True,
) -> "str | None":
    """Classify one Workflow run record: "in_flight", "stalled", "abandoned", or None.

    None means finished, paused, superseded, past the stall horizon (when `horizon`) or an
    unusable record. `marker_present` is the caller's stopped-marker fact: a marker with the
    task gone from the tail stays "abandoned" (the op still lists it); a marker otherwise is None.
    Pure: never touches markers or records, spawns nothing, never raises.
    """
    try:
        from coordinator_core.workflow_watch import stall

        task_id = record.get("task_id")
        transcript_dir = record.get("transcript_dir")
        fired_at = record.get("fired_at")
        if (record.get("pending") or not isinstance(record.get("run_id"), str)
                or not isinstance(task_id, str) or not isinstance(transcript_dir, str)
                or not isinstance(fired_at, (int, float))):
            return None
        if horizon and now - fired_at > stall.STALL_HORIZON_SECONDS:
            return None
        gone = bool(transcript_path) and _task_gone_in_tail(transcript_path, task_id, tail_text)
        if marker_present:
            return "abandoned" if gone else None
        if tail_text is not None and _task_finished_in_tail(transcript_path, task_id, tail_text):
            return None
        stalled = stall.scan_for_stall(os.path.join(transcript_dir, "journal.jsonl"), now)
        if stalled is None:
            return "in_flight"
        if transcript_path and _task_paused_in_tail(transcript_path, task_id, tail_text):
            return None
        if _superseded_by_live_run(record, records, now):
            return None
        return "abandoned" if gone else "stalled"
    except Exception:  # noqa: BLE001
        return None


def _observed_fire_state(record: dict) -> "str | None":
    """The fire's state as `workflow.fire_status` would report it, without persisting anything.

    A headless record whose owner died before a terminal checkpoint reads `exited` here, as
    `notify.refresh_record` would stamp it; any other record keeps its stored state. Never raises.
    """
    state = record.get("state")
    if record.get("executor") != "headless":
        return state
    try:
        from coordinator_core.ops.workflow_fire.notify import _refresh_headless

        return _refresh_headless(record).get("state", state)
    except Exception:  # noqa: BLE001 -- an unprobeable owner keeps the stored state
        return state


def open_runs_for_session(repo_root: Path, session_id: str) -> list[dict]:
    """Fires `session_id` submitted whose run has not reached `landed` or `halted`.

    Each dict: `{fire_id, run_id, stage, fire_state}`; `stage` is None when the run has no readable
    run-stage (an absent stage counts as open). A record with no `run_id` is open only while its
    fire has not exited. No git spawn, no sleep.

    `fire_state` is observed (a headless fire whose owner died reads `exited`); the `minted`
    skip still reads the stored `outcome == "failed"`, so a dead-owner minted fire stays listed.

    Known limit: only headless-executor fire records carry `caller_session_id`; the claude-backend
    record does not, so this sees headless fires only -- the path every codex/agy/grok EM fire takes.
    """
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.ops.workflow_fire import fire

    if not session_id:
        return []
    open_runs: list[dict] = []
    for record in fire._list_records(fire._registry_dir(str(repo_root))):
        if record.get("caller_session_id") != session_id:
            continue
        run_id = record.get("run_id") or None
        fire_state = _observed_fire_state(record)
        stage_name = None
        if run_id:
            stage = read_run_stage(Path(repo_root), run_id)
            value = stage.get("stage") if stage else None
            stage_name = value if isinstance(value, str) else None
            if stage_name in _TERMINAL_STAGES:
                continue
            # The size worker can die before the run leaves minted. The fire is
            # already exited failed; fire_wait cannot finish it.
            if stage_name == "minted" and fire_state == "exited" and record.get("outcome") == "failed":
                continue
        elif fire_state == "exited":
            continue
        open_runs.append({"fire_id": record.get("fire_id"), "run_id": run_id,
                          "stage": stage_name, "fire_state": fire_state})
    return open_runs


# invariant: every line-read helper below is read-only and never imports `ask_contract` or `run_token` (tens of ms on
# Windows); the status line calls them on each draw.
# invariant: equals warp_live.UNLAUNCHED_GRACE_SECONDS, which is too costly to import per draw.
_UNLAUNCHED_SECONDS = 15 * 60
# invariant: with "halted", equals warp_live._ENDED_STATUSES.
_ENDED_MARKERS = ("landed", "superseded", "closed")
_REFIRE_TAIL_BYTES = 65536
# invariant: equals halted_run.HALT_TIME_KEPT_SLACK_SECS; that module is too costly to import per draw.
_HALT_KEPT_SLACK_SECONDS = 5.0


def _json_dict(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _token_path(home: Path, run_id: str, *, claimed: bool) -> Path:
    from coordinator_core.ops.dispatch_emit import engine_record_home as erh

    return erh._under(home / erh._DIR, run_id, claimed, False, False, False, False)


def _stage_of(directory: Path) -> dict:
    from coordinator_core.ops.dispatch_emit.run_record_dir import RUN_STAGE_FILE

    return _json_dict(directory / RUN_STAGE_FILE)


def _session_tokens(repo_root: Path, session_id: str) -> list[tuple[str, float]]:
    """(run id, minted_at) of the session's unspent run tokens, each found through the pointer file.

    Never `run_pointers.held`: its first read in a process lists the token dirs and rewrites the file."""
    from coordinator_core.ops.dispatch_emit import run_pointers

    path = run_pointers.pointer_path(repo_root)
    entries = run_pointers._read_file(path) if path is not None else None
    pointed = [
        (state, run_id, minted)
        for state in ("live", "claimed")
        for run_id, fields in ((entries or {}).get(state) or {}).items()
        if fields.get("session_id") == session_id and safe_id(run_id)
        and (minted := _epoch(fields.get("minted_at"))) is not None
    ]
    if not pointed:
        return []
    from coordinator_core.ops.dispatch_emit.engine_record_home import TTL_SECONDS

    found = []
    for state, run_id, minted in pointed:
        if datetime.now().timestamp() - minted > TTL_SECONDS:
            continue
        if _token_path(path.parent, run_id, claimed=state == "claimed").is_file():
            found.append((run_id, minted))
    return found


def _last_logged_refire(directory: Path) -> dict:
    """The newest unrefused `refire-launches.jsonl` line, which outlives the parked file once a fire binds it."""
    try:
        with open(directory / "refire-launches.jsonl", "rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - _REFIRE_TAIL_BYTES))
            lines = handle.read().splitlines()
    except OSError:
        return {}
    for line in reversed(lines):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("refused") is not True:
            return value
    return {}


def _launch_proof(repo_root: Path, run_id: str) -> tuple[float, dict, dict]:
    """(latest epoch a launch of this run was submitted, submission record, newest refire line).

    The refire line is the parked one when present, else the last logged one; a refused launch is no proof."""
    from coordinator_core.ops.dispatch_emit.run_record_dir import RUN_DIR_ROOT, _record_dir

    submission = _json_dict(repo_root / RUN_DIR_ROOT / run_id / "submission.json")
    directory = _record_dir(repo_root, run_id)
    refire = _json_dict(directory / "refire-pending.json")
    if refire.get("refused") is True:
        refire = {}
    refire = refire or _last_logged_refire(directory)
    stamps = (_epoch(submission.get("submitted_at")), _epoch(refire.get("launched_at")))
    return max((s for s in stamps if s is not None), default=0.0), submission, refire


def ended_note_path(session_id: str, run_id: str) -> Path:
    """Where a session hook records that the task running `run_id` ended; holds that launch's `fired_at`."""
    from coordinator_core._settings_home import settings_home

    return settings_home() / "session-status" / session_id / "ended-runs" / run_id


def _delivered_by_later_run(repo_root: Path, run_id: str, since: float) -> bool:
    """True when the run's sizing is resolved by another run that started at or after `since` and landed.

    An ask run's own stage stays `staged` after its warp run delivers the work."""
    from coordinator_core.ops.dispatch_emit.run_record_dir import _record_dir
    from coordinator_core.session.record_homes import home_rel

    rel = _json_dict(_record_dir(repo_root, run_id) / "run.json").get("sizing_rel")
    if not isinstance(rel, str) or not rel.startswith(home_rel("sizings") + "/") or ".." in rel:
        return False
    try:
        text = (repo_root / rel).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return False
    found = re.search(r'^resolution:\n(?:[ \t]+.*\n)*?[ \t]+run_id:[ \t]*"?([^"\s]+)', text, re.MULTILINE)
    successor = found[1].removesuffix(".workflow") if found else ""
    if successor == run_id or not safe_id(successor):
        return False
    stage = _stage_of(_record_dir(repo_root, successor))
    started = _epoch(str(stage.get("started_at")).replace("Z", "+00:00"))
    # Stamps carry whole seconds.
    return stage.get("stage") == "landed" and started is not None and started >= int(since)


def _resumed_at(directory: Path, stage: dict) -> float:
    """Epoch of the run's `dispatch.resume_paused` resume (`resumed_live.json`), else 0.

    That op stamps it when it hands out the script, before any launch: past the unlaunched grace it counts only
    with a later stage stamp or leg binding."""
    resumed = _epoch(_json_dict(directory / "resumed_live.json").get("resumed_at")) or 0.0
    if not resumed or datetime.now().timestamp() - resumed <= _UNLAUNCHED_SECONDS:
        return resumed
    active = _epoch(str(stage.get("last_activity_at")).replace("Z", "+00:00")) or 0.0
    try:
        active = max(active, (directory / "agent_runs.json").stat().st_mtime)
    except OSError:
        pass
    # trap: the handout itself writes run-stage in the same second, so only a later stamp proves a start.
    return resumed if active >= resumed + 1 else 0.0


def _line_view(repo_root: Path, session_id: str, run_id: str, minted: float) -> tuple[float, SessionRun] | None:
    """(last start or resume, the run) while the records show it live, else None."""
    from coordinator_core.ops.dispatch_emit.run_record_dir import PHASE_FIELD, _record_dir

    directory = _record_dir(repo_root, run_id)
    launched, submission, _ = _launch_proof(repo_root, run_id)
    stage = _stage_of(directory)
    marker_path = directory / "halted.json"
    marker = _json_dict(marker_path)
    halted_at = 0.0
    if marker.get("status") in _ENDED_MARKERS:
        return None
    halted = marker.get("status") == "halted"
    # trap: a `resumed` marker is rewritten by later revisions, so only a `halted` one dates a halt.
    if halted:
        try:
            halted_at = marker_path.stat().st_mtime
        except OSError:
            return None
        # trap: a revise rewrites the marker of a live resumed run; its mtime then dates the revise.
        kept = marker.get("halt_time_kept")
        if isinstance(kept, dict) and abs(halted_at - (_epoch(kept.get("rewritten")) or 0.0)) <= _HALT_KEPT_SLACK_SECONDS:
            halted_at = _epoch(kept.get("halt")) or halted_at
    resumed = _resumed_at(directory, stage)
    if stage.get("stage") == "landed":
        return None
    if halted:
        # trap: the halt's own bookkeeping stamps run-stage after the marker, so a stage stamp proves no resume.
        if max(launched, resumed) <= halted_at:
            return None
    elif stage.get("stage") == "halted" and not (marker.get("status") == "resumed" and resumed):
        return None
    if stage.get("stage") in (None, "minted") and "plan_started_at" not in stage and not submission \
            and datetime.now().timestamp() - minted > _UNLAUNCHED_SECONDS:
        return None
    try:
        ended = float(ended_note_path(session_id, run_id).read_text(encoding="ascii"))
    except (OSError, ValueError):
        ended = None
    if ended is not None and ended >= int(max(launched, halted_at)):
        return None
    if run_id.startswith("ask-") and _delivered_by_later_run(repo_root, run_id, max(minted, launched)):
        return None
    name = stage.get("stage")
    name = name if name in ("minted", "staged") else "staged" if name else "minted"
    phase = stage.get(PHASE_FIELD)
    if name == "staged" and isinstance(phase, str) and phase:
        name = phase
    return max(minted, launched, resumed), SessionRun(run_id, name)


def line_run(workspace: Path, session_id: str) -> SessionRun | None:
    """The session's live run in the repo holding `workspace`, the last started or resumed when several; else None.

    Reads records by exact path: no token is spent, nothing is written and no directory is listed."""
    if not session_id or not safe_id(session_id):
        return None
    workspace = Path(workspace)
    repo_root = next((p for p in (workspace, *workspace.parents) if (p / ".git").exists()), None)
    if repo_root is None:
        return None
    tokens = _session_tokens(repo_root, session_id)
    if not tokens:
        return None
    from coordinator_core._settings_home import settings_home

    session_end = _epoch(_json_dict(settings_home() / "host-sessions" / "claude" / f"{session_id}.json").get("ended_at"))
    views = [
        view for run_id, minted in tokens
        if (session_end is None or session_end < minted)
        and (view := _line_view(repo_root, session_id, run_id, minted)) is not None
    ]
    return max(views, key=lambda v: v[0])[1] if views else None


def _runs_launching(repo_root: Path, session_id: str, script: str) -> Iterator[str]:
    """Run ids of the session's unspent runs whose script is the Workflow `script` launched.

    `repo_root` may be any path inside the repo."""
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    script = Path(script).as_posix()
    repo_root = Path(repo_root)
    repo_root = next((p for p in (repo_root, *repo_root.parents) if (p / ".git").exists()), repo_root)
    for run_id, _ in _session_tokens(repo_root, session_id):
        _, submission, refire = _launch_proof(repo_root, run_id)
        # A redeemed token's record sits under the claimed path.
        token = (_json_dict(run_token._record_path(repo_root, run_id))
                 or _json_dict(run_token._record_path(repo_root, run_id, claimed=True)))
        # trap: `dispatch.resume_paused` hands out this script and no record names its path.
        composed = (record_dir(repo_root, run_id) / "resume-script.workflow.mjs").as_posix()
        for candidate in (token.get("script_path"), submission.get("script_path"), refire.get("script_path"), composed):
            if not isinstance(candidate, str) or not candidate:
                continue
            candidate = Path(candidate).as_posix()
            if script == candidate or script.endswith("/" + candidate):
                yield run_id
                break


def note_task_ended(repo_root: Path, session_id: str, task_id: str) -> None:
    """For a session hook that saw `task_id` end: record the end against each of the session's runs whose
    script that task launched. Writes only under the settings home; never raises."""
    try:
        from coordinator_core import launch_records
        from coordinator_core.temp_layout import managed_tempdir

        if not safe_id(session_id) or not safe_id(task_id):
            return
        launch = _json_dict(Path(launch_records.session_dir(str(managed_tempdir()), session_id)) / f"{task_id}.json")
        script, fired = launch.get("scriptPath"), _epoch(launch.get("fired_at"))
        if not isinstance(script, str) or fired is None:
            return
        for run_id in _runs_launching(repo_root, session_id, script):
            note = ended_note_path(session_id, run_id)
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text(repr(fired), encoding="ascii")
    except Exception:  # noqa: BLE001 -- a hook must not fail on the note
        return


def note_task_started(repo_root: Path, session_id: str, script: str) -> dict[str, str]:
    """For a session hook that saw a Workflow launch or resume of `script`: drop the ended note of each of the
    session's runs on that script, returning the dropped text by run id. Writes only under the settings home;
    never raises."""
    dropped: dict[str, str] = {}
    try:
        if not safe_id(session_id):
            return dropped
        for run_id in _runs_launching(repo_root, session_id, script):
            note = ended_note_path(session_id, run_id)
            try:
                dropped[run_id] = note.read_text(encoding="ascii")
            except (OSError, ValueError):
                continue
            note.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 -- a hook must not fail on the note
        pass
    return dropped


def restore_ended_notes(session_id: str, dropped: dict) -> None:
    """Put back the ended notes `note_task_started` dropped for a launch that was then refused. Writes only
    under the settings home; never raises."""
    try:
        if not safe_id(session_id):
            return
        for run_id, text in dropped.items():
            if safe_id(run_id):
                note = ended_note_path(session_id, run_id)
                note.parent.mkdir(parents=True, exist_ok=True)
                note.write_text(str(text), encoding="ascii")
    except Exception:  # noqa: BLE001 -- a hook must not fail on the note
        return
