"""Open fire records and exact-session observations of known runs."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from pathlib import Path

from coordinator_core.ops._path_guard import safe_id

_TERMINAL_STAGES = frozenset({"landed", "halted"})


@dataclass(frozen=True)
class SessionRun:
    """One run-stage observation, including a terminal stage when recorded."""

    run_id: str
    stage: str
    terminal_outcome: str | None = None
    fire_id: str | None = None
    exit_code: int | None = None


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


def _project_fire(registry: Path, record: dict, stage: dict) -> SessionRun:
    fire_id = record["fire_id"]
    run_id, state = record["run_id"], record["state"]
    exit_code = record.get("exit_code")
    exit_code = exit_code if type(exit_code) is int else None
    outcome = record.get("outcome")
    if state == "exited" and (outcome == "failed" or exit_code not in (None, 0)):
        terminal = "parked" if _parked_after_plan(record) else "failed"
        return SessionRun(run_id, state, terminal, fire_id, exit_code)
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


def open_runs_for_session(repo_root: Path, session_id: str) -> list[dict]:
    """Fires `session_id` submitted whose run has not reached `landed` or `halted`.

    Each dict: `{fire_id, run_id, stage, fire_state}`; `stage` is None when the run has no readable
    run-stage (an absent stage counts as open). A record with no `run_id` is open only while its
    fire has not exited. No git spawn, no sleep.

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
        fire_state = record.get("state")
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
