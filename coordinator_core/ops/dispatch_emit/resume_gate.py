"""Resume gate: the checks a refire of a halted run passes before it resumes that run, and the takeover log.

A run that is cancelled, superseded or closed is refused; a run whose recorded owners (run-stage.json
`session_id`, `submitter_session_id`, `driver_session_ids`, `adopted_from`: the submitting session and the
headless child it launched count as one owner; a record stamped before `submitter_session_id` existed adds the
session its emission receipt names) do not include the caller is refused unless the caller names a takeover
reason, unless every recorded current driver is proven dead on this box (`driver_verdict`): that takes the
run over and logs the evidence. A run with no recorded driver is never refused. Marker, record and stat
reads only, no spawn.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import SUBMITTER_FIELD, read_run_baton, read_run_stage
from coordinator_core.ops.dispatch_emit.halted_hold_release import supersession_reason

TAKEOVER_LOG = "takeover.jsonl"

REFUSE_CANCELLED = "resume-cancelled"
REFUSE_SUPERSEDED = "resume-superseded"
REFUSE_CLOSED = "resume-closed"
REFUSE_FOREIGN_DRIVER = "resume-foreign-driver"
REFUSE_BATON_UNRESOLVED = "resume-baton-unresolved"
REFUSE_RUN_TOKEN_IN_FLIGHT = "run-token-in-flight"
REFUSE_RUN_TOKEN_UNREADABLE = "run-token-unreadable"
BATON_CHAIN_MAX = 8
BOOT_MARGIN_S = 120
_PROCESS_GONE_BASES = ("stable-pid", "harness-registry-superseded", "host-gone")
TERMINAL_RECEIPT_BASIS = "terminal-receipt-pid-gone"
TERMINAL_FIRE_BASIS = "terminal-prior-fire"
ENGINE_PLACEHOLDER_BASIS = "engine-placeholder"
ENGINE_PLACEHOLDER_SESSIONS = frozenset({"pending-oracle", "stranded-wait", "unlanded-ask"})


def is_engine_placeholder(sid: object) -> bool:
    """True when `sid` is one of the engine labels a spool refire records as a run's driver; they name no session."""
    return isinstance(sid, str) and sid in ENGINE_PLACEHOLDER_SESSIONS


class ResumeRefused(ValueError):
    """A resume the gate refuses; `reason` is one of the `REFUSE_*` codes, `str(exc)` the agent-facing text."""

    def __init__(self, reason: str, message: str, holder_session: Optional[str] = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.holder_session = holder_session


def run_in_flight_refusal(exc: BaseException) -> ResumeRefused:
    """The typed `run-token-in-flight` refusal for a `run_token.RunInFlight`, naming the holder session."""
    run_id = getattr(exc, "run_id", "")
    holder = getattr(exc, "holder_session", None)
    return ResumeRefused(
        REFUSE_RUN_TOKEN_IN_FLIGHT,
        f"Run {run_id} is held by a live launcher (session {holder}); a second launcher of the same run id "
        "is not started and nothing is minted. Wait for its completion notification.",
        holder_session=holder if isinstance(holder, str) else None,
    )


def token_unreadable_refusal(exc: BaseException) -> ResumeRefused:
    """The typed `run-token-unreadable` refusal for a `run_token.TokenUnreadable`: a live launcher may hold the run, so
    nothing starts on it, not even without a token."""
    return ResumeRefused(REFUSE_RUN_TOKEN_UNREADABLE, str(exc))


def takeover_reason(args: object) -> Optional[str]:
    """The non-empty `takeover.reason` text of a refire's `args`, else None."""
    take = args.get("takeover") if isinstance(args, dict) else None
    text = take.get("reason") if isinstance(take, dict) else None
    return text.strip() if isinstance(text, str) and text.strip() else None


def _owners(stage: dict, root: Optional[Path] = None, run_id: Optional[str] = None) -> set:
    """Every session a run-stage record names as an owner: `session_id`, `submitter_session_id`,
    `driver_session_ids` and `adopted_from`. A legacy record (no `submitter_session_id`) with `root` and
    `run_id` also counts the session its emission receipt names, the one that submitted it."""
    out = {stage.get("session_id"), stage.get(SUBMITTER_FIELD)}
    if not stage.get(SUBMITTER_FIELD) and root is not None and run_id:
        out.add(halted_run.recorded_emitter(Path(root), run_id))
    for key in ("driver_session_ids", "adopted_from"):
        val = stage.get(key)
        out.update(val if isinstance(val, list) else ())
    return {s for s in out if isinstance(s, str) and s}


def _boot_epoch() -> Optional[float]:
    """This box's last boot as epoch seconds, else None when it cannot be read."""
    try:
        import psutil

        return float(psutil.boot_time())
    except Exception:
        return None


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _transcript_mtime(sid: str) -> Optional[float]:
    """Newest mtime of this box's `<projects>/*/<sid>.jsonl`, else None; stat only, never a read."""
    from coordinator_core.usage.run_locate import projects_root

    if Path(sid).name != sid:
        return None
    newest = None
    try:
        for path in projects_root().glob(f"*/{sid}.jsonl"):
            mtime = path.stat().st_mtime
            newest = mtime if newest is None or mtime > newest else newest
    except OSError:
        return None
    return newest


def _last_activity(root: Path, sid: str) -> Optional[float]:
    """Newest activity this box holds for `sid`: its session record (`last_activity`, newest file) or its
    transcript. None when the box holds none."""
    from coordinator_core.session import core, liveness

    stamps = []
    sdir = core.session_dir(sid, str(root))
    if sdir and Path(sdir).is_dir():
        stamps += [core.iso_to_epoch(core.read_meta_field(sdir, "last_activity")),
                   liveness._dir_recency_fallback_epoch(sdir)]
    stamps.append(_transcript_mtime(sid) or 0)
    newest = max(stamps, default=0)
    return float(newest) if newest > 0 else None


def _process_evidence(root: Path, sid: str) -> dict:
    from coordinator_core.session import core

    sdir = core.session_dir(sid, str(root))
    out = {}
    for key in ("stable_pid", "stable_pid_start_epoch", "stable_pid_lstart"):
        value = core.read_meta_field(sdir, key) if sdir else ""
        if value:
            out[key] = value
    return out


def _matches_driver_session(root: Path, sid: str, record: dict, pid: int) -> bool:
    if sid in (record.get("caller_session_id"), record.get("usage_owner_session_id")):
        return False
    if sid == record["fire_id"]:
        return True
    if sid != record.get("driver_session_id"):
        return False
    evidence = _process_evidence(root, sid)
    birth = record.get("pid_birth")
    if evidence.get("stable_pid") != str(pid) or type(birth) not in (int, float):
        return False
    try:
        return abs(float(evidence["stable_pid_start_epoch"]) - birth) <= 0.000001
    except (KeyError, TypeError, ValueError):
        return False


def _terminal_receipt_evidence(root: Path, sid: str, run_id: str) -> dict | None:
    from coordinator_core.ops.dispatch_emit.staged_stall import fire_records_for_run
    from coordinator_core.ops.workflow_fire.fire import _pid_alive

    fires = fire_records_for_run(root, run_id)
    if not fires:
        return None
    record_path, record = fires[0]
    fire_id, pid = record.get("fire_id"), record.get("pid")
    if (record.get("executor") != "headless" or record.get("state") != "exited"
            or record.get("run_id") != run_id or not isinstance(fire_id, str) or not safe_id(fire_id)
            or record_path.stem != fire_id or type(pid) is not int or pid <= 0
            or not _matches_driver_session(root, sid, record, pid)):
        return None
    relative_receipt = Path("headless") / fire_id / "process.json"
    path = record_path.parent / relative_receipt
    if record.get("driver_receipt_path") != str(path):
        return None
    try:
        if path.resolve(strict=True) != record_path.parent.resolve(strict=True) / relative_receipt:
            return None
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(receipt, dict) or type(receipt.get("pid")) is not int or receipt["pid"] != pid
            or type(receipt.get("exit_code")) is not int or _pid_alive(pid)):
        return None
    return {"receipt": str(path), "pid": pid, "exit_code": receipt["exit_code"]}


def _own_fire(record_path: Path, record: dict) -> bool:
    """True when `record` is the fire this process runs in: its pid is this process or an ancestor, or the
    fire token in the environment matches the digest stamped on its script's emission receipt. Never raises
    on an unreadable receipt: that is "not own"."""
    import psutil

    pid = record.get("pid")
    if type(pid) is int and pid > 0:
        me = psutil.Process()
        if pid in {me.pid, *(p.pid for p in me.parents())}:
            return True
    try:
        from coordinator_core.ops.workflow_fire.receipt import FIRE_TOKEN_ENV, fire_token_matches

        script = record.get("script_path")
        if isinstance(script, str) and script and os.environ.get(FIRE_TOKEN_ENV):
            receipt = json.loads(Path(script + ".emitted.json").read_text(encoding="utf-8"))
            fire = receipt.get("fire") if isinstance(receipt, dict) else None
            return (isinstance(fire, dict) and fire.get("fire_id") == record.get("fire_id")
                    and fire_token_matches(receipt, os.environ))
    except (OSError, ValueError):
        pass
    return False


def _terminal_fire_evidence(root: Path, run_id: str) -> dict | None:
    """`{fire_id, pid, exit_code}` when, ignoring the caller's own in-flight fire, the newest fire record of
    `run_id` is exited with a dead pid and no other record is running or pending; else None."""
    from coordinator_core.ops.dispatch_emit.staged_stall import fire_records_for_run
    from coordinator_core.ops.workflow_fire.fire import _pid_alive

    others = [(p, r) for p, r in fire_records_for_run(root, run_id) if not _own_fire(p, r)]
    if not others or any(r.get("state") in ("running", "pending") for _, r in others):
        return None
    path, record = others[0]
    pid = record.get("pid")
    if (record.get("state") != "exited" or not isinstance(record.get("fire_id"), str)
            or type(pid) is not int or pid <= 0 or _pid_alive(pid)):
        return None
    return {"fire_id": record["fire_id"], "pid": pid, "exit_code": record.get("exit_code")}


def driver_verdict(root: Path, sid: str, run_id: str | None = None) -> dict:
    """Is `sid`, a recorded driver, proven dead on this box? `{session, live, basis, dead, evidence}`.

    Dead only on local evidence: `stable-pid`, `harness-registry-superseded`, or a dead host-session host
    identity (`host-gone`); or a matching terminal headless-driver receipt with a dead PID;
    or no process or registry record behind a not-live verdict and the
    newest activity this box holds for the session predates its last boot by `BOOT_MARGIN_S`. A live
    verdict, an absent local record, basis `unknown` without boot evidence or any read error is not dead."""
    from coordinator_core.session import liveness

    out = {"session": sid, "live": None, "basis": "unknown", "dead": False, "evidence": {}}
    try:
        live, basis = liveness.session_live_with_basis(sid, str(root))
        out.update(live=live, basis=basis)
        if live:
            return out
        if basis in _PROCESS_GONE_BASES:
            out.update(dead=True, evidence=_process_evidence(root, sid))
            return out
        from coordinator_core.session import host_session_registry

        if host_session_registry.lookup(sid) is not None:
            out.update(live=True, basis="host-session-registry")
            return out
        if run_id:
            receipt = _terminal_receipt_evidence(Path(root), sid, run_id)
            if receipt is not None:
                out.update(dead=True, basis=TERMINAL_RECEIPT_BASIS, evidence=receipt)
                return out
            fired = _terminal_fire_evidence(Path(root), run_id)
            if fired is not None:
                out.update(dead=True, basis=TERMINAL_FIRE_BASIS, evidence=fired)
                return out
        boot, last = _boot_epoch(), _last_activity(root, sid)
        if boot is not None and last is not None and last < boot - BOOT_MARGIN_S:
            out.update(dead=True, evidence={
                "last_activity": _iso(last), "boot_time": _iso(boot), "margin_s": BOOT_MARGIN_S})
    except Exception:
        out["dead"] = False
    return out


def _refuse_foreign(run_id: str, verdict: dict) -> ResumeRefused:
    state = "is live" if verdict["live"] else "could not be proven dead on this box"
    return ResumeRefused(
        REFUSE_FOREIGN_DRIVER,
        f"Run {run_id} is driven by session {verdict['session']}, which {state} (liveness basis "
        f"{verdict['basis']}). Pass `args.takeover: {{reason: \"<why>\"}}` to take it over, "
        "or fire the sizing fresh (`args.fresh: true`).",
    )


def check_terminal_markers(root: Path, run_id: str) -> None:
    """Raise `ResumeRefused` when `run_id`'s marker records it cancelled, closed or superseded; marker reads
    only, no stage read."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    rd = record_dir(Path(root), run_id)
    marker = halted_run._read(rd) or {}
    fresh = "Fire the sizing fresh (`args.fresh: true`)."
    if marker.get("status") == halted_run.STATUS_HALTED and marker.get("halted") == "cancelled":
        raise ResumeRefused(REFUSE_CANCELLED, f"Run {run_id} was cancelled. {fresh}")
    if marker.get("status") == halted_run.STATUS_CLOSED:
        raise ResumeRefused(REFUSE_CLOSED, f"Run {run_id} is closed. {fresh}")
    if marker.get("status") == halted_run.STATUS_SUPERSEDED or supersession_reason(Path(root), run_id):
        raise ResumeRefused(REFUSE_SUPERSEDED, f"Run {run_id} is superseded. {fresh}")


def check_resume(root: Path, run_id: str, caller_session: Optional[str], takeover: Optional[str]) -> Optional[str]:
    """Refuse a resume of `run_id` or return the prior driver session when the caller takes the run over.

    Raises `ResumeRefused` for a cancelled, superseded or closed run, and for a driver other than
    `caller_session` that is not proven dead when `takeover` is empty. Returns the prior driver session id
    only for a takeover (the caller then calls `record_takeover`); None otherwise."""
    return resolve_resume(root, run_id, caller_session, takeover)[0]


def resolve_resume(
    root: Path, run_id: str, caller_session: Optional[str], takeover: Optional[str]
) -> "tuple[Optional[str], Optional[dict]]":
    """`check_resume`'s verdict plus, for an automatic takeover (no `takeover` reason, every current driver
    proven dead by `driver_verdict`), `{reason, liveness_basis, evidence, other_dead_drivers}`; else None."""
    check_terminal_markers(root, run_id)
    stage = read_run_stage(Path(root), run_id) or {}
    driver = stage.get("session_id")
    if not isinstance(driver, str) or not driver or not caller_session or caller_session in _owners(stage, Path(root), run_id):
        return None, None
    if takeover:
        return driver, None
    ancestor = _ancestor_takeover(Path(root), run_id, caller_session, driver)
    if ancestor is not None:
        return driver, {
            "reason": f"inherited parent takeover from {ancestor['run_id']}",
            "liveness_basis": "inherited-parent-takeover",
            "evidence": {"parent": ancestor["run_id"], "from_session": ancestor.get("from_session"),
                         "reason": ancestor.get("reason")},
        }
    if _pickup_claim(Path(root), run_id, caller_session) and not _live_fire(Path(root), run_id):
        baton = read_run_baton(Path(root), run_id)
        return driver, {
            "reason": "pickup: caller claimed the run's baton",
            "liveness_basis": "pickup-claim",
            "evidence": {"baton": baton, "claimed_by": caller_session},
        }
    adopted = stage.get("adopted_from")
    lost = {s for s in adopted if isinstance(s, str)} if isinstance(adopted, list) else set()
    others = sorted(s for s in _owners(stage, Path(root), run_id) - lost - {driver} if not is_engine_placeholder(s))
    placeholder_driver = is_engine_placeholder(driver)
    verdicts = [driver_verdict(Path(root), sid, run_id) for sid in ([] if placeholder_driver else [driver]) + others]
    for verdict in verdicts:
        if not verdict["dead"]:
            raise _refuse_foreign(run_id, verdict)
    if placeholder_driver:
        auto = {
            "reason": f"automatic takeover: engine placeholder driver {driver}",
            "liveness_basis": ENGINE_PLACEHOLDER_BASIS, "evidence": {"placeholder": driver},
        }
        if verdicts:
            auto["other_dead_drivers"] = [
                {"session": v["session"], "liveness_basis": v["basis"], "evidence": v["evidence"]} for v in verdicts]
        return driver, auto
    head = verdicts[0]
    auto = {
        "reason": f"automatic takeover: driver {driver} proven dead (liveness basis {head['basis']})",
        "liveness_basis": head["basis"], "evidence": head["evidence"],
    }
    if len(verdicts) > 1:
        auto["other_dead_drivers"] = [
            {"session": v["session"], "liveness_basis": v["basis"], "evidence": v["evidence"]} for v in verdicts[1:]]
    return driver, auto


def _pickup_claim(root: Path, run_id: str, caller_session: str) -> bool:
    """True when the run's resolved baton carries `claimed_by` equal to `caller_session`; any read error is False."""
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter

    try:
        recorded = read_run_baton(Path(root), run_id)
        resolved = resolve_baton_record(Path(root), recorded) if recorded else None
        if resolved is None:
            return False
        split = split_frontmatter((Path(root) / resolved).read_text(encoding="utf-8", errors="replace"))
        holder = read_fm_field_unquoted(split.fm_text, "claimed_by") if split is not None else None
    except Exception:
        return False
    return isinstance(holder, str) and bool(holder.strip()) and holder.strip() == caller_session


def _live_fire(root: Path, run_id: str) -> bool:
    """True when another fire of `run_id` is running or pending with a live pid. invariant: fails closed, so a
    running or pending record whose pid is missing or not a positive int counts as live, as does a read error."""
    from coordinator_core.ops.dispatch_emit.staged_stall import fire_records_for_run
    from coordinator_core.ops.workflow_fire.fire import _pid_alive

    try:
        for path, record in fire_records_for_run(Path(root), run_id):
            if record.get("state") not in ("running", "pending") or _own_fire(path, record):
                continue
            pid = record.get("pid")
            if type(pid) is not int or pid <= 0 or _pid_alive(pid):
                return True
    except Exception:
        return True
    return False


def _ancestor_takeover(root: Path, run_id: str, caller_session: str, driver: Optional[str] = None) -> Optional[dict]:
    """The nearest takeover-log row (plus `run_id` of the ancestor holding it) that hands an ancestor of
    `run_id` to `caller_session` (and, when `driver` is given, away from that same driver), walking the `LINEAGE_KEYS` links in run.json (depth `BATON_CHAIN_MAX`,
    cycle-safe); None when none does or any read fails."""
    from coordinator_core.ops.dispatch_emit.ask_contract import LINEAGE_KEYS, record_dir
    from coordinator_core.ops.dispatch_emit.requirements_ledger import read_run

    try:
        seen = {run_id}
        frontier = [run_id]
        for _ in range(BATON_CHAIN_MAX):
            nxt: list = []
            for rid in frontier:
                run = read_run(record_dir(root, rid)) or {}
                for key in LINEAGE_KEYS:
                    parent = run.get(key)
                    if not isinstance(parent, str) or not parent or parent in seen or not safe_id(parent):
                        continue
                    seen.add(parent)
                    nxt.append(parent)
                    log = record_dir(root, parent) / TAKEOVER_LOG
                    if not log.is_file():
                        continue
                    for line in reversed(log.read_text(encoding="utf-8").splitlines()):
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("to_session") == caller_session and (
                                driver is None or row.get("from_session") == driver):
                            return {**row, "run_id": parent}
            if not nxt:
                return None
            frontier = nxt
    except (OSError, ValueError, TypeError):
        return None
    return None


def takeover_recorded(rd: Path) -> bool:
    """True when `rd` (a run's record dir) holds a takeover log row."""
    return (Path(rd) / TAKEOVER_LOG).is_file()


def record_takeover(rd: Path, from_session: str, to_session: str, reason: str, auto: Optional[dict] = None) -> None:
    """Append `{at, from_session, to_session, reason}` to the run dir's takeover log; an automatic takeover
    (`auto` from `resolve_resume`) adds `automatic: true`, `liveness_basis`, `evidence` and any
    `other_dead_drivers`."""
    row = {
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "from_session": from_session, "to_session": to_session, "reason": reason,
    }
    if auto:
        row.update({k: v for k, v in auto.items() if k != "reason"}, automatic=True)
    with open(Path(rd) / TAKEOVER_LOG, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _continued_into_rel(root: Path, rel: str) -> Optional[str]:
    """Repo-relative path of the record `rel`'s `continued_into` names, or None when it names nothing that resolves."""
    from coordinator_core.frontmatter.primitives import read_fm_field_unquoted, split_frontmatter
    from coordinator_core.ops.dispatch_emit.run_baton_cascade import resolve_run_baton
    from coordinator_core.ops.handoff_stamp import _resolve_continued_into
    from coordinator_core.ops.resolve_swept_baton import _find_first_match

    try:
        split = split_frontmatter((root / rel).read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    value = read_fm_field_unquoted(split.fm_text, "continued_into") if split is not None else None
    value = value.strip().replace("\\", "/") if isinstance(value, str) else ""
    if not value or value in ("null", "~") or not _resolve_continued_into(root, value):
        return None
    state = resolve_run_baton(root, value)
    if state is not None:
        return state.rel
    hit = _find_first_match(root, value.rsplit("/", 1)[-1])
    return hit.relative_to(root).as_posix() if hit is not None else None


def resolve_baton_record(root: Path, rel: str) -> Optional[str]:
    """The live-or-terminal record at the end of `rel`'s `continued_into` chain, else None when `rel` resolves nowhere."""
    from coordinator_core.ops.dispatch_emit.run_baton_cascade import resolve_run_baton

    root = Path(root)
    state = resolve_run_baton(root, rel)
    if state is None:
        return None
    seen = {state.rel}
    for _ in range(BATON_CHAIN_MAX):
        nxt = _continued_into_rel(root, state.rel)
        successor = resolve_run_baton(root, nxt) if nxt else None
        if successor is None or successor.rel in seen:
            break
        state = successor
        seen.add(state.rel)
    return state.rel


def _rebind_baton(root: Path, run_id: str) -> None:
    """Point the run's recorded baton at its live-or-terminal record; refuse when it resolves nowhere or the rewrite fails."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_baton, write_run_baton

    recorded = read_run_baton(root, run_id)
    if recorded is None:
        return
    resolved = resolve_baton_record(root, recorded)
    if resolved is None:
        raise ResumeRefused(
            REFUSE_BATON_UNRESOLVED,
            f"Run {run_id}'s baton {recorded} resolves to no live or archived record. "
            "Fire the sizing fresh (`args.fresh: true`); that drops the run's kept work (landed rows and kept chunks).",
        )
    if resolved != recorded:
        try:
            write_run_baton(root, run_id, resolved)
        except (OSError, ValueError) as exc:
            raise ResumeRefused(
                REFUSE_BATON_UNRESOLVED,
                f"Run {run_id}'s baton {recorded} could not be rebound to {resolved} ({exc}). "
                "Fire the sizing fresh (`args.fresh: true`); that drops the run's kept work (landed rows and kept chunks).",
            ) from exc


def gate_resume(
    root: Path, run_id: str, caller_session: Optional[str], args: object, sizing_rel: Optional[str],
    *, defer_custody: bool = False,
) -> None:
    """The one gate every resume of `run_id` under its existing id passes: `check_resume`, then, on a takeover,
    the log row and a live escrowed run token for the caller. `args` is the refire's `args` or the op's params
    (`takeover.reason` read from either). Raises `ResumeRefused`; a log or token write failure never blocks.
    With `defer_custody` only the terminal-marker checks run: no stage read, no takeover log, no token; the
    launcher's own gate checks the owner."""
    if defer_custody:
        check_terminal_markers(root, run_id)
        return
    reason = takeover_reason(args)
    prior, auto = resolve_resume(root, run_id, caller_session, reason)
    reason = reason or (auto or {}).get("reason")
    if not (prior and reason and caller_session):
        return
    _rebind_baton(Path(root), run_id)
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

    try:
        record_takeover(record_dir(Path(root), run_id), prior, caller_session, reason, auto)
        if run_token.escrowed(Path(root), run_id) is None:
            from coordinator_core.ops.dispatch_emit.run_token_retire import mint_retiring_terminal_holder

            token = mint_retiring_terminal_holder(
                Path(root), run_id, f"{RUN_DIR_ROOT}/{run_id}.workflow.mjs", caller_session=caller_session, params=args,
                session_id=caller_session, sizing_rel=sizing_rel, carry_prior=True,
            )
            run_token.escrow(Path(root), run_id, token)
    except run_token.RunInFlight as exc:
        raise run_in_flight_refusal(exc) from exc
    except run_token.TokenUnreadable as exc:
        raise token_unreadable_refusal(exc) from exc
    except (OSError, ValueError):
        pass
