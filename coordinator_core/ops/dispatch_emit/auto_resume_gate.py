"""What must hold before the engine starts a halted run by itself; every automatic resume path asks here.

- `held`: the checkout's `automatic-recovery.hold`, or the run's own `held.json`. Unreadable counts as held.
- `too_old`: the run's work stopped before this box switched automatic resume on (`since`); nothing starts it, and
  `unlanded_ask._tell_backlog` names it to its owner in one list.
- `moved`: the run's sizing or plan no longer has the bytes its halt recorded; its owner is told and nothing starts it.
- `unlanded_ask.sizing_overtaken`: another run of the same sizing landed or is live; its owner is told and nothing starts it.
- `landed`: a fire of the run landed all of its work and then ended as failed; its owner is told and nothing starts it.
- `admit`: the box has the free memory for one more run now, booked through `capacity_admit`.

An owner's own resume or re-ask never comes through here. Stat and JSON reads only: no git, no subprocess."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import HOLD_MARKER_PARTS, automatic_recovery_held

#: `<settings home>/machine-local/auto-resume-since.json`, `{"since": "<ISO 8601 UTC>"}`: the moment this box switched
#: automatic resume on. external-constraint: the Rust engine reads and writes the same file.
SINCE_PARTS = ("machine-local", "auto-resume-since.json")
#: The moment last read, under the file's stat: a quiet idle tick opens no file.
_SINCE_READ: dict = {}
#: Work that stopped earlier is not even listed.
LISTED_SINCE = datetime(2026, 12, 24, tzinfo=timezone.utc).timestamp()
#: Seconds after the switch-on before the list goes out: the drains first turn down what was already owed.
LIST_AFTER_S = 600.0

OLD_CAUSE = "halted-before-auto-resume"
MOVED_CAUSE = "plan-moved-since-halt"
OVERTAKEN_CAUSE = "sizing-done-by-another-run"
LANDED_CAUSE = "landed-then-marked-failed"
REFUSED_CAUSE = "workflow-refused"
LOGIN_CAUSE = "driver-login-required"
#: What the owner reads for each cause that names a run and never starts it.
OWNER_TEXT = {
    LOGIN_CAUSE: "the driver needs a login before another start",
    REFUSED_CAUSE: "the original Workflow was refused, so it needs an explicit start",
    OLD_CAUSE: "its work stopped before the engine's automatic resume began, so the engine does not restart it",
    OVERTAKEN_CAUSE: "another run of the same sizing landed or is live, so the engine does not restart it",
    LANDED_CAUSE: "it landed its work before it was marked failed, so the engine does not restart it",
    MOVED_CAUSE: "its sizing or plan changed after it halted, so the engine does not restart it",
}
#: Clearances that are themselves an edit of the run, its plan or its oracle: the changed bytes are the reason to resume.
_CLEARED_BY_EDIT = frozenset({"halt_revised", "external_gate_cleared", "oracle_closed"})

JOB_TYPE = "auto-resume"
#: Booked for one resumed run until `job_peaks` has a measured peak: its host, workers and their test runs.
DECLARED_RAM_MB = 4096.0
#: Seconds before a start refused for memory asks again.
MEMORY_RETRY_S = 60.0

#: Kinds (by prefix) of the halts a sweep writes long after the work stopped: their halt time says when the sweep looked, not when the run ended.
_FOUND_DEAD = ("minted", "abandoned", "orphaned", "died_mid_stage")
_CHAIN_MAX = 16
#: Seconds between a sweep's halt time and the stage stamp of the same write.
_HALT_STAMP_S = 5.0


def held(root: Path, *run_ids: Optional[str]) -> Optional[str]:
    """What holds an automatic start in `root` for any of `run_ids`, else None."""
    from coordinator_core.ops.dispatch_emit import run_hold

    if automatic_recovery_held(root):
        return "/".join(HOLD_MARKER_PARTS)
    return next((f"{run_id}/held.json" for run_id in run_ids if run_id and run_hold.blocks_launch(root, run_id)), None)


def _epoch(stamp: object) -> Optional[float]:
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _id_epoch(run_id: str) -> Optional[float]:
    from coordinator_core.ops.dispatch_emit import halted_run

    stamp = halted_run._run_stamp(run_id)
    try:
        return datetime.strptime(str(stamp)[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


#: Set only by `auto_resume_preview`, on a box that has not switched on yet: `since` then answers it and writes nothing.
assumed_since: Optional[float] = None


def since() -> Optional[float]:
    """The moment this box switched automatic resume on, written by the first caller and never moved. None when it can be
    neither read nor written: then nothing is started."""
    from coordinator_core._settings_home import settings_home
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.locked_write import held_lock

    if assumed_since is not None:
        return assumed_since
    try:
        path = settings_home().joinpath(*SINCE_PARTS)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with held_lock(path, timeout=2.0):
                if not path.exists():
                    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
                    atomic_write_bytes(path, json.dumps({"since": stamp}).encode("utf-8"), preserve_mode=False)
        st = path.stat()
        sig = (str(path), st.st_mtime_ns, st.st_size)
        if _SINCE_READ.get("sig") != sig:
            _SINCE_READ.update(at=_epoch(json.loads(path.read_text(encoding="utf-8"))["since"]), sig=sig)
        return _SINCE_READ["at"]
    except Exception:  # noqa: BLE001 -- without the moment no run can be shown to be newer than it
        return None


def list_due(now: float) -> bool:
    """True once the list of runs from before the switch-on may go out."""
    moment = since()
    return moment is not None and now >= moment + LIST_AFTER_S


def _last_ran(stage: dict, halted: Optional[float]) -> Optional[float]:
    """The last stamp a found-dead run left while executing.

    trap: the sweep's halt stamps `last_activity_at` too, so at or after *halted* that one says nothing of the run, unless
    the run was started again over the halt: then it lies well past it."""
    last = _epoch(stage.get("last_activity_at"))
    if last is None or halted is None or abs(last - halted) > _HALT_STAMP_S:
        return last
    starts = [_epoch(stage.get(key)) for key in ("wall_started_at", "staged_at", "resumed_at", "plan_started_at")]
    return max((t for t in starts if t is not None and t < halted), default=None)


def _engine_made(root: Path, run_id: str) -> bool:
    """True when the engine itself made `run_id` to resume another run: its stage or its submission says so."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, _read_json_object, read_run_stage
    from coordinator_core.ops.dispatch_emit.resume_gate import ENGINE_PLACEHOLDER_SESSIONS

    if (read_run_stage(root, run_id) or {}).get("session_id") in ENGINE_PLACEHOLDER_SESSIONS:
        return True
    submission = _read_json_object(root / RUN_DIR_ROOT / run_id / "submission.json") or {}
    return submission.get("session_id") in ENGINE_PLACEHOLDER_SESSIONS or (
        bool(submission.get("tool_use_id")) and warp_live._harness_call_id(submission) is None)


def _made_before(root: Path, run_id: str, moment: float) -> Optional[str]:
    """The run that `run_id` resumes when the engine made it by itself before *moment*, else None.

    trap: a box resumed old requests with no age limit until its switch-on; one of those that failed just after it looks new."""
    from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object, record_dir

    made = _id_epoch(run_id)
    if made is None or made >= moment or not _engine_made(root, run_id):
        return None
    parent = (_read_json_object(record_dir(root, run_id) / "run.json") or {}).get("resumed_from")
    return parent if isinstance(parent, str) and parent and parent != run_id else None


def stopped_at(root: Path, run_id: str) -> Optional[float]:
    """When the work behind `run_id` stopped: its halt time, else its last stamp while executing, else the time in its
    id; None when none can be read.

    trap: a run that was minted and never ran, or that a sweep found dead, is as old as the run it was to continue, so its `resumed_from` chain is
    followed; the sweep's fresh halt would make weeks-old work look new after every failed start."""
    from coordinator_core.ops.dispatch_emit import halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object, read_run_stage, record_dir

    found: Optional[float] = None
    seen: set = set()
    current: object = run_id
    while isinstance(current, str) and current and current not in seen and len(seen) < _CHAIN_MAX:
        seen.add(current)
        try:
            rd = record_dir(root, current)
        except ValueError:
            break
        marker = halted_run._read(rd) or {}
        found_dead = str(marker.get("halted") or "").startswith(_FOUND_DEAD)
        own = _epoch(marker.get(halted_run.HALTED_AT_FIELD))
        stage = read_run_stage(root, current) or {}
        ran = _last_ran(stage, own) if found_dead and stage.get("phase") else None
        found = ran or (_id_epoch(current) or own if found_dead else own or _id_epoch(current)) or found
        if ran or not found_dead:
            break
        current = (_read_json_object(rd / "run.json") or {}).get("resumed_from")
    return found


def _waits(root: Path, run_id: str) -> bool:
    """True for a run that stands behind another one: a wait record, and no halt or one it was resumed from before it waited."""
    from coordinator_core.ops.dispatch_emit import halted_run, stage_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    try:
        marker = halted_run.read_strict(record_dir(root, run_id)) or {}
        wait = stage_wait.read(root, run_id) or {}
        if wait.get("run_id") != run_id or marker.get("status", "resumed") != "resumed":
            return False
        return not marker or float(wait["parked_at"]) > (_epoch(marker.get(halted_run.HALTED_AT_FIELD)) or float("inf"))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def too_old(root: Path, run_id: str, witness: object = None) -> bool:
    """True when the work behind `run_id` stopped before `since`, or when either time cannot be read. A revision its owner
    made after that moment is the owner's own call to resume.

    trap: every run that waits while the switch-on is installed is older than it; for those `LISTED_SINCE` is the limit."""
    moment = since()
    if moment is None:
        return True
    if moment > LISTED_SINCE and _waits(root, run_id):
        moment = LISTED_SINCE
    if isinstance(witness, dict) and witness.get("kind") == "halt_revised" and (_epoch(witness.get("revision")) or 0.0) >= moment:
        return False
    for _ in range(_CHAIN_MAX):
        stopped = stopped_at(root, run_id)
        if stopped is None or stopped < moment:
            return True
        run_id = _made_before(root, run_id, moment)
        if run_id is None:
            return False
    return True


def moved(root: Path, run_id: str, witness: object = None) -> bool:
    """True when the plan or sizing named by `run_id`'s `resume.json` differs from the hashes stored there at the halt.

    False without such a record (nothing was composed, so a resume reads the files as they are), and for a `witness`
    that an edit cleared."""
    from coordinator_core.ops.dispatch_emit import halt_resume_record, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import _read_json_object, record_dir

    if isinstance(witness, dict) and witness.get("kind") in _CLEARED_BY_EDIT:
        return False
    try:
        rd = record_dir(root, run_id)
    except ValueError:
        return False
    kept = _read_json_object(rd / halt_resume_record.RESUME_FILE) or {}
    stored = kept.get("fingerprint")
    if not isinstance(stored, dict) or "plan_sha256" not in stored or "sizing_sha256" not in stored:
        return False
    sizing = (halted_run._read(rd) or {}).get("sizing_rel")
    now = halt_resume_record.fingerprint_of(root, kept.get("resume_plan_rel"), sizing, None)
    return any(stored[key] != now[key] for key in ("plan_sha256", "sizing_sha256"))


def landed(root: Path, run_id: str) -> Optional[str]:
    """The sha at which a fire of `run_id` landed all of its work, whatever its end was recorded as, else None."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt, staged_stall

    found = (
        failed_fire_halt.landed_whole(record) for _, record in staged_stall.fire_records_for_run(root, run_id)
        if run_id in (record.get("run_id"), (record.get("emitted_root") or {}).get("run_id"))
    )
    return next((sha for sha in found if sha), None)


def barred(root: Path, run_id: str, witness: object = None) -> Optional[str]:
    """The `OWNER_TEXT` cause for which the engine must not start `run_id` at all, else None."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halted_run, unlanded_ask
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    if too_old(root, run_id, witness):
        return OLD_CAUSE
    if landed(root, run_id):
        return LANDED_CAUSE
    marker = halted_run._read(record_dir(root, run_id)) or {}
    if marker.get("status") == halted_run.STATUS_HALTED and marker.get("halted") == LOGIN_CAUSE:
        return LOGIN_CAUSE
    if warp_live.workflow_refused(root, run_id):
        return REFUSED_CAUSE
    if unlanded_ask.sizing_overtaken(root, run_id):
        return OVERTAKEN_CAUSE
    return MOVED_CAUSE if moved(root, run_id, witness) else None


def admit(run_id: str) -> Optional[str]:
    """Book the memory for one resumed run; None when booked, else why not. A box that cannot be measured never starts one."""
    from coordinator_core.group_em import box_registry, capacity_admit, job_peaks
    from coordinator_core.testing.suite_admission import _live_free_ram_mb

    try:
        free = _live_free_ram_mb()
        if free is None:
            return "free memory cannot be read"
        reply = capacity_admit.admit(
            f"{JOB_TYPE}:{run_id}", JOB_TYPE, {"box_id": box_registry.local_box_id(None), "ram_avail_mb": free},
            job_peaks.peak(JOB_TYPE), declared={"ram_mb": DECLARED_RAM_MB},
        )
    except Exception as exc:  # noqa: BLE001 - a failed admission is a shortage, never a grant
        return f"memory admission failed: {type(exc).__name__}"
    if reply.get("grant") is True and reply.get("recorded") is not False:
        return None
    row = next(iter(reply.get("short") or []), {})
    return f"memory: needs {row.get('need')} MB, free {row.get('free')} MB" if row.get("need") else "memory admission not recorded"


def bind(run_id: object, pid: int, born: Optional[float]) -> None:
    """Tie what `admit` booked for *run_id*, if anything, to its worker: it then counts exactly as long as that lives. Never raises."""
    from coordinator_core.group_em import capacity_admit

    if isinstance(run_id, str) and run_id:
        capacity_admit.record_progress(f"{JOB_TYPE}:{run_id}", pid=pid, pid_started_at=born)


def release(run_id: str) -> None:
    """Give back what `admit` booked, for a start that did not happen; unreleased it counts for `UNSEEN_GRANT_S`. Never raises."""
    from coordinator_core.group_em import capacity_admit

    capacity_admit.record_progress(f"{JOB_TYPE}:{run_id}", done=True)
