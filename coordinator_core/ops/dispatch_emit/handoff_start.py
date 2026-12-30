"""Arbitrate a first launch under the run-stage lock. Never hold it across a spawn."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

RECOVERY = "never-launched.json"
READY = "native-handoff.json"
RETRY_SECONDS = 60


def recovery(rd: Path) -> dict:
    try:
        data = json.loads((rd / RECOVERY).read_bytes())
        if isinstance(data, dict):
            return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        pass
    return {"starting": "unknown"}


def busy(state: dict) -> bool:
    return bool(state.get("starting") or state.get("fired"))


def driver(stage: dict) -> bool:
    return bool(stage.get("driver_session_ids") or stage.get("fire_id"))


def _handed_over(root: Path, run_id: str, rd: Path, stage: dict) -> bool:
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT

    if (rd / READY).exists() or (root / RUN_DIR_ROOT / run_id / "submission.json").exists():
        return True
    # A delivery can precede a failed stage lock. It counts only for excluding competing manual starts.
    owner = stage.get("submitter_session_id") or stage.get("session_id")
    return bool(owner and _previous_delivery(run_id, owner))


def _unlaunched(root: Path, run_id: str, stage: dict, owner: str, previous=()) -> bool:
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import staged_stall, stage_wait

    if stage.get("stage") != "minted" or any(stage.get(key) for key in (
        "fire_id", "phase", "plan_started_at", "warp_run", "staged_at",
    )):
        return False
    if any(sid != owner and sid not in previous for sid in stage.get("driver_session_ids") or ()):
        return False
    if stage_wait.read(root, run_id) is not None or warp_live._holds_ended_marker(root, run_id):
        return False
    sub = warp_live._read_json(warp_live._submission_path(root, run_id)) or {}
    return not (
        warp_live._has_launch(sub, warp_live._launch_dirs(None))
        or staged_stall.fire_progress_epoch(root, run_id) is not None
        or staged_stall.fire_records_for_run(root, run_id)
    )


def _dead(state: dict) -> bool:
    from coordinator_core.warm.owner_liveness import owner_alive

    return (state.get("starting") == "recovery"
            and owner_alive(pid=state.get("pid"), pid_birth=state.get("pid_birth")).state == "dead")


def _host_record(owner: str) -> dict:
    from coordinator_core.session import host_session_registry

    if not owner:
        return {}
    try:
        row = host_session_registry.lookup(owner) or host_session_registry.lookup_claude(owner)
    except (OSError, ValueError):
        return {}
    if not row or row.get("session_id") != owner:
        return {}
    pid, birth = row.get("pid"), row.get("start_epoch")
    if type(pid) is int and pid > 0 and type(birth) in (int, float) and birth > 0:
        return {"owner_pid": pid, "owner_birth": birth}
    return {}


def _owner_state(state: dict) -> str:
    from coordinator_core.warm.owner_liveness import owner_alive

    owner = state.get("owner")
    if not owner:
        return "unknown"
    pid, birth = state.get("owner_pid"), state.get("owner_birth")
    if type(pid) is int and pid > 0 and type(birth) in (float, int) and birth > 0:
        verdict = owner_alive(pid=pid, pid_birth=birth)
        if verdict.state == "live":
            return "live"
        if verdict.state == "dead":
            # A session may already have resumed on a different process.
            if _host_record(owner) or owner_alive(session_id=owner).state == "live":
                return "live"
            return "dead"
    return "live" if owner_alive(session_id=owner).state == "live" else "unknown"


def _may_retry(state: dict, caller: str | None) -> bool:
    from coordinator_core.session.agent_role import explicit_worker_marker, role_for_caller
    from coordinator_core.session.caller_env import effective_caller_env

    env = effective_caller_env()
    if not caller or explicit_worker_marker(env):
        return False
    if caller == state.get("owner"):
        return True
    return _owner_state(state) == "dead" and role_for_caller(env, caller) == "em"


def start_taken(root: Path, run_id: str) -> str | None:
    from coordinator_core.ops.dispatch_emit import ask_contract
    from coordinator_core.session.core import carried_session_id

    rd = ask_contract.record_dir(root, run_id)
    stage = ask_contract.read_run_stage(root, run_id) or {}
    if stage.get("stage") != "minted":
        return None
    state = recovery(rd)
    if state.get("starting") == "unknown":
        return f"Start of {run_id} is uncertain. Check its fire records before retrying."
    if not busy(state) and not (driver(stage) and _handed_over(root, run_id, rd, stage)):
        return None
    owner = state.get("owner")
    if not state.get("fired") and owner and (
        state.get("starting") == "owner" or _dead(state)
    ):
        at = state.get("claimed_at")
        if type(at) in (float, int) and at > 0:
            if time.time() - at < RETRY_SECONDS:
                return f"Start of {run_id} was just claimed. Check again after {RETRY_SECONDS} seconds."
            if _may_retry(state, carried_session_id()) and _unlaunched(
                root, run_id, stage, owner, state.get("previous_owners", ()),
            ):
                return None
    return f"A driver already took the start of {run_id}. Follow that run."


def direct_grant(root: Path, run_id: str, owner: str, script: str, payload: dict) -> bool:
    """A direct Workflow answer can be lost after this point. Reserve it before returning the input."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import ask_contract, run_hold

    rd = ask_contract.record_dir(root, run_id)
    with ask_contract.run_stage_section(rd):
        stage = ask_contract.read_run_stage(root, run_id) or {}
        if ((stage.get("submitter_session_id") or stage.get("session_id")) != owner
                or busy(recovery(rd)) or driver(stage) or run_hold.blocks_launch(root, run_id)
                or not _unlaunched(root, run_id, stage, owner)):
            return False
        path = warp_live._submission_path(root, run_id)
        if not path.exists():
            warp_live.record_submission(
                root, run_id, session_id=owner, script_path=script, sizing_rel=None,
                transcript_path=payload.get("transcript_path"), tool_use_id=payload.get("tool_use_id"),
            )
        else:
            sub = warp_live._read_json(path) or {}
            if sub.get("session_id") != owner or sub.get("stage_only"):
                return False
        record_owner(root, run_id, owner, direct=True)
        return True


def record_owner(root: Path, run_id: str, caller: str, *, direct: bool = False, initial: bool = False) -> dict | None:
    """Record grants under run_stage_section, including ones without a driver id."""
    from coordinator_core.atomic_replace import atomic_write_bytes
    from coordinator_core.ops.dispatch_emit import ask_contract

    rd = ask_contract.record_dir(root, run_id)
    stage = ask_contract.read_run_stage(root, run_id) or {}
    if stage.get("stage") == "minted" and (initial or _handed_over(root, run_id, rd, stage)):
        owner = caller or stage.get("submitter_session_id") or stage.get("session_id")
        state = recovery(rd)
        if state.get("owner") and state["owner"] != owner:
            state.setdefault("previous_owners", []).append(state["owner"])
        for key in ("notified_at", "owner_pid", "owner_birth"):
            state.pop(key, None)
        state.update(starting="owner", claimed_at=time.time(), owner=owner, **_host_record(owner))
        if direct:
            state["direct_owner"] = owner
        if initial:
            state["initial_owner"] = owner
        from coordinator_core.ask_spool import handoff_watch
        from coordinator_core.ops.dispatch_emit import emit_failure

        if direct:
            # invariant: the direct grant commits last, after its reminder can survive a lost hook reply.
            handoff_watch.watch_owner(root, run_id, stage, state)
        atomic_write_bytes(rd / RECOVERY, json.dumps(state).encode("utf-8"), preserve_mode=False)
        if direct:
            return state
        try:
            handoff_watch.watch_owner(root, run_id, stage, state)
        except (OSError, ValueError, RuntimeError) as exc:
            emit_failure.log_housekeeping(root, __file__, f"Cannot watch grant of {run_id}: {type(exc).__name__}")
        return state
    return None


def recovery_claim(state: dict, stage: dict, now: float) -> dict:
    from coordinator_core.ask_spool.record import pid_create_time

    pid = os.getpid()
    owner = stage.get("submitter_session_id") or stage.get("session_id")
    return dict(state, starting="recovery", pid=pid, pid_birth=pid_create_time(pid),
                owner=owner, claimed_at=now, **_host_record(owner))


def notice_at(state: dict, wait: int) -> float | None:
    at = state.get("claimed_at")
    if state.get("notified_at") or state.get("fired") or type(at) not in (float, int):
        return None
    if state.get("starting") == "owner":
        return at + wait
    if _dead(state) or state.get("starting") == "unknown":
        return at
    return None


def _previous_delivery(run_id: str, owner: str) -> bool:
    from coordinator_core.agent_pipe import notice_ledger, roster
    from coordinator_core.ops.workflow_fire.notify import FROM_IDENTITY

    def sent(target: str) -> bool:
        for subject in (f"{run_id}.writing", run_id):
            try:
                outcomes = notice_ledger._read(notice_ledger._path(subject, FROM_IDENTITY, target))
                if any(isinstance(row, dict) and row.get("state") == notice_ledger.DELIVERED
                       for row in outcomes.values()):
                    return True
            except (OSError, ValueError):
                continue
        return False

    if sent(owner):
        return True
    try:
        return any(name != owner and isinstance(row, dict) and row.get("id") == owner
                   and row.get("kind") == "claude" and sent(name) for name, row in roster.list().items())
    except (OSError, ValueError, RuntimeError):
        return False


def _send(root: Path, run_id: str, target: str, key: str, text: str) -> bool:
    from coordinator_core.agent_pipe import notice_ledger, roster
    from coordinator_core.ask_spool import drain, notice
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.ops.workflow_fire import native_route

    direct = recovery(record_dir(root, run_id)).get("direct_owner") == target
    with roster.workflow_recipient(target if direct or _previous_delivery(run_id, target) else None):
        address = next((name for name, row in roster.list().items() if row.get("id") == target), target)
        if (roster.resolve(address) or {}).get("id") == target:
            delivery = notice_ledger.deliver(f"{run_id}.{key}", native_route.FROM_IDENTITY, address, text)
            return delivery.status in drain._HANDOFF_DELIVERED
    return notice.append_unstarted_notice(str(root), target, run_id)


def notify(root: Path, run_id: str, owner: str | None, key: str, text: str, *, liveness=None) -> bool:
    from coordinator_core.ask_spool import drain

    status = liveness or _owner_state({"owner": owner})
    targets = [owner] if owner and status != "dead" else []
    if status != "live" and (gem := drain._gem_session()) and gem not in targets:
        targets.append(gem)
    delivered = [_send(root, run_id, sid, key, text) for sid in targets]
    return bool(delivered) and all(delivered)


def remind(root: Path, run_id: str, now: float, wait: int) -> bool:
    """A lost grant is a notice, never a second automatic start."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit import ask_contract, auto_resume_gate
    from coordinator_core.ops.workflow_fire.native_route import minted_start_command

    rd = ask_contract.record_dir(root, run_id)
    first = recovery(rd)
    if not busy(first):
        return False
    due = notice_at(first, wait)
    if due is None or due > now:
        return True
    with ask_contract.run_stage_section(rd):
        stage = ask_contract.read_run_stage(root, run_id) or {}
        owner = first.get("owner")
        if (first != recovery(rd) or auto_resume_gate.held(root, run_id)
                or auto_resume_gate.barred(root, run_id)
                or not _unlaunched(root, run_id, stage, owner, first.get("previous_owners", ()))):
            return True
        status = _owner_state(first)
        if first["starting"] == "unknown":
            text = f"Run {run_id} has an uncertain start. Check its fire records before trying again."
        else:
            who = "Any main session" if status == "dead" else "Only its owner"
            text = (f"Run {run_id} has no recorded launch. {who} can retry with "
                    f"{minted_start_command(run_id)} after {RETRY_SECONDS} seconds from the first claim.")
    if notify(root, run_id, owner, f"claim-{first['claimed_at']}", text, liveness=status):
        with ask_contract.run_stage_section(rd):
            if recovery(rd) == first:
                drain._write_json_file(rd / RECOVERY, dict(first, notified_at=now))
    return True
