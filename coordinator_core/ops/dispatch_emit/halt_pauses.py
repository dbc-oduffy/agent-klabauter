"""coordinator_core.ops.dispatch_emit.halt_pauses -- the unresolved halted runs, listed and resumable by run id.

`open_pauses(root)` lists every run whose `halted.json` status is `halted`; `render_pauses` is the block the
SessionStart and Stop legs print; `resume_command_for` is the one command that resumes a run. Ops:
`dispatch.paused_runs` (read) and `dispatch.resume_paused {run_id}`, which composes the run's resume script
and returns its path for the EM to launch.

Negative-spec:
  - `dispatch.resume_paused` never launches a workflow and never rewrites the marker's status.
  - A run whose marker is unreadable is listed (kind `unreadable-halt-record`), never dropped: a corrupt
    marker must keep surfacing.
  - Not `coordinator_core.warm.paused_runs`, the publish-swap paused-workflow store.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import NamedTuple, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ipc import register_op
from coordinator_core.ops._path_guard import safe_id
from coordinator_core.ops.dispatch_emit import halt_resume_build, halt_resume_record, halted_run, halted_withheld_index
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PLAN_FIELD, RECORD_DIR_ROOT, record_dir
from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

PAUSED_RUNS_OP = "dispatch.paused_runs"
RESUME_PAUSED_OP = "dispatch.resume_paused"
HEADER = "PAUSED RUNS (resume each):"
UNREADABLE_KIND = "unreadable-halt-record"
UNKNOWN_KIND = "unknown"
_FIRE_ID = re.compile(r"[0-9a-f]{32}")


class Pause(NamedTuple):
    """One unresolved halted run: its resume command is the stamped one, else `resume_command_for(run_id)`."""

    run_id: str
    halt_kind: str
    sizing_rel: Optional[str]
    resume_command: str
    halted_at: str


class QuotaWait(NamedTuple):
    """Launcher-owned quota wait and its optional verified clearance."""

    owner: str
    cause: str
    evidence: str
    witness: Optional[dict]


def quota_wait(root: Path, run_id: str, fire_id: object, *, marked: bool = False,
               refresh: bool = False) -> Optional[QuotaWait]:
    """Read the bound workflow-fire receipt. Only a correlated recovery record clears its refusal."""
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    try:
        path = fire._record_path(fire._registry_dir(str(root)), fire_id) if (
            isinstance(fire_id, str) and _FIRE_ID.fullmatch(fire_id)
        ) else None
        if path is None:
            row = None
        else:
            with path.open("rb") as receipt:
                raw = receipt.read(128 * 1024 + 1)
            row = json.loads(raw) if len(raw) <= 128 * 1024 else None
        repo = row.get("repo_root") if isinstance(row, dict) else None
        bound = (
            isinstance(repo, str) and Path(repo).resolve() == root.resolve()
            and row.get("fire_id") == fire_id and row.get("run_id") == run_id
            and (read_run_stage(root, run_id) or {}).get("fire_id") == fire_id
        )
    except (OSError, RuntimeError, ValueError):
        bound = False
    if bound and refresh:
        row = fire.refresh_bound_quota(path, row)
    refusal = row.get("quota_limit") if bound else None
    refusal_id = refusal.get("id") if isinstance(refusal, dict) else None
    if not fire._quota_id(refusal_id) or refusal.get("status") != "rejected":
        if not bound and _native_handoff_attached(root, run_id):
            evidence = (record_dir(root, run_id) / halted_run.HALTED_FILE).as_posix()
            return QuotaWait("native workflow handoff", "run handed to the EM's Workflow tool", evidence, None)
        if not marked:
            return None
        evidence = (record_dir(root, run_id) / halted_run.HALTED_FILE).as_posix()
        return QuotaWait("workflow-fire launcher", "quota clearance unverified", evidence, None)

    evidence = path.as_posix()
    pid = row.get("pid")
    exited = (row.get("executor") != "headless" and row.get("state") == "exited"
              and type(row.get("exit_code")) is int)
    gone = not exited and type(pid) is int and pid > 0 and not fire._pid_alive(pid)
    if row.get("execution_started") is not True or not (exited or gone):
        return QuotaWait(f"workflow-fire {fire_id}", "driver release unverified", evidence, None)
    cleared = row.get("quota_clear")
    clear_id = cleared.get("id") if isinstance(cleared, dict) else None
    scope, provider = refusal.get("scope"), refusal.get("provider")
    binding = {"repo_root": repo, "fire_id": fire_id, "scope": scope, "provider": provider}
    if (not fire._quota_id(scope) or provider not in ("claude", "codex")
            or not fire._quota_id(clear_id) or cleared.get("status") != "cleared"
            or cleared.get("refusal_id") != refusal_id
            or any(refusal.get(key) != value or cleared.get(key) != value for key, value in binding.items())):
        return QuotaWait("workflow-fire launcher", "quota clearance unverified", evidence, None)
    blocked = _quota_recovery_blocker(root, run_id)
    if blocked:
        return blocked
    witness = {"kind": "quota_clear", "ref": fire_id, "id": clear_id, "refusal_id": refusal_id, "scope": scope}
    return QuotaWait("workflow-fire launcher", "quota cleared", evidence, witness)


def _native_handoff_attached(root: Path, run_id: str) -> bool:
    from coordinator_core.ops.dispatch_emit import staged_stall

    return staged_stall.native_handoff_attached(root, run_id)


def _quota_recovery_blocker(root: Path, run_id: str) -> Optional[QuotaWait]:
    """Recheck independent wait predicates when minting or draining a quota recovery."""
    from coordinator_core.ops.dispatch_emit import stage_wait, unlanded_ask

    wait = stage_wait.read(root, run_id)
    if wait:
        blockers = stage_wait.recovery_blockers(wait)
        if blockers and not stage_wait.recovery_witness(root, run_id, blockers):
            return QuotaWait("dispatch", "stage wait still blocked", str(record_dir(root, run_id)), None)
    sizing = unlanded_ask._read_json(record_dir(root, run_id) / "run.json").get("sizing_rel")
    if isinstance(sizing, str) and (root / sizing).resolve().is_relative_to(root.resolve()):
        plan = (unlanded_ask._sizing_info(root, sizing) or {}).get("plan")
        if plan and not (root / plan).resolve().is_relative_to(root.resolve()):
            return QuotaWait("dispatch", "plan binding unverified", str(root / sizing), None)
        gates = unlanded_ask._gate_entries(root, plan)
        if gates:
            owners = ", ".join(dict.fromkeys(gate.split(": ", 1)[0] for gate in gates))
            return QuotaWait(owners, "; ".join(gates), str(root / plan), None)
    return None


def halt_clearance(root: Path, run_id: str, kind: Optional[str]) -> Optional[dict]:
    """Return the current durable evidence for a typed non-quota halt."""
    from coordinator_core.ops.dispatch_emit import pause_resume
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED

    if kind is None:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
        from coordinator_core.session import liveness

        stage = read_run_stage(root, run_id) or {}
        if stage.get("stage") == STATUS_HALTED and not stage.get("fire_id"):
            return {"kind": "run_ended", "ref": run_id}
        session = stage.get("session_id")
        if stage.get("stage") not in (None, "complete", "landed") and not stage.get("fire_id") and isinstance(session, str):
            live, basis = liveness.session_live_with_basis(session, cwd=str(root))
            if live is False and basis in ("stable-pid", "harness-registry-superseded", "host-gone", "terminal-receipt"):
                return {"kind": "host_gone", "ref": run_id, "session_id": session, "basis": basis}
        return None
    if kind != "review_blocked" and (kind not in CAUSE_CLEARED or kind == "usage_limit"):
        return None
    try:
        marker = halted_run.read_strict(record_dir(root, run_id))
    except ValueError:
        return None
    if not marker or marker.get("status") != STATUS_HALTED:
        return None
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import review_blocked_kind

    marker_kind = marker.get("halted")
    current_kind = review_blocked_kind(marker) if marker_kind == "review_blocked" else marker_kind
    if kind not in (current_kind, marker_kind):
        return None
    predicate = CAUSE_CLEARED.get(current_kind)
    if not predicate:
        return None
    if predicate == "human-answer-recorded":
        revision = marker.get(halted_run.REVISED_AT_FIELD)
        if isinstance(revision, str) and revision and revision != marker.get(halted_run.REVISED_CONSUMED_FIELD):
            return {"kind": "halt_revised", "ref": run_id, "revision": revision}
        return None
    if predicate == "retest-green" and pause_resume.retest_due(root, marker, time.time()):
        # The queue re-derives this witness before it launches, so it names the halt and never the moving HEAD.
        return {"kind": "retest_due", "ref": run_id, "halted_at": marker[halted_run.HALTED_AT_FIELD]}
    head = pause_resume.git_state.head_sha(root)
    if not head:
        return None
    if predicate == "retest-green":
        try:
            leg = json.loads((record_dir(root, run_id) / pause_resume.TEST_LEG_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if (not isinstance(leg, dict) or leg.get("status") not in ("pass", "pass-with-skips")
                or leg.get("tests_failed") != 0 or type(leg.get("tests_run")) is not int
                or leg["tests_run"] <= 0 or leg.get("head_sha") != head):
            return None
    elif not marker.get(halted_run.HALT_RUN_BASE_FIELD) or marker[halted_run.HALT_RUN_BASE_FIELD] == head:
        return None
    elif predicate == "co-tenant-gone":
        refused = marker.get(halted_run.HALT_REFUSED_PATHS_FIELD)
        paths = [row.get("path") if isinstance(row, dict) else row for row in refused] if isinstance(refused, list) else []
        if not pause_resume.wait_released(root, run_id, paths):
            return None
    return {"kind": predicate.replace("-", "_"), "ref": run_id, "sha": head}


def resume_command_for(run_id: str) -> str:
    """The single command that resumes the halted run `run_id` (composes the script; the EM launches it)."""
    return f"coordinator-invoke {RESUME_PAUSED_OP} '{json.dumps({'run_id': run_id}, separators=(',', ':'))}'"


SUBMIT_OP = "engine_ask.submit"
UNSIZED_HEAD = "unsized halt"
_ASK_RECORDS = (("relayed-ask.md", "relayed"), ("ask.md", "pm"))


def _shell_json(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":")).replace("'", "'\\''")


def _ask_record(root: Path, run_id: str) -> Optional[tuple]:
    """`(repo-relative record path, ask text, source, sha256)` of the run's recorded ask, else None."""
    import hashlib

    for name, source in _ASK_RECORDS:
        try:
            raw = (record_dir(root, run_id) / name).read_bytes()
            text = raw.decode("utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if text:
            return f"{RECORD_DIR_ROOT}/{run_id}/{name}", text, source, hashlib.sha256(raw).hexdigest()
    return None


def _read_stage(root: Path, run_id: str) -> dict:
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    return read_run_stage(root, run_id) or {}


def _fire_and_worker(stage: dict) -> tuple:
    fire, worker = stage.get("fire_id"), stage.get("session_id")
    return (fire if isinstance(fire, str) and fire else None, worker if isinstance(worker, str) and worker else None)


def unsized_recovery_for(root, run_id: str, plan_rel: Optional[str] = None) -> str:
    """The advisory line for a halted run with no sizing: `resume_paused` cannot run, so it names a fresh
    `engine_ask.submit` carrying the run's recorded ask (source, sender, record path and sha256) and
    the approved plan to name in it when one exists. Advisory only: it resubmits nothing."""
    base = Path(root)
    stage = _read_stage(base, run_id)
    fire, worker = _fire_and_worker(stage)
    from coordinator_core.ops.dispatch_emit.failed_fire_halt import submitter_of

    sender = submitter_of(base, run_id) or stage.get("submitter_session_id") or "unrecorded"
    parts = [
        f"{UNSIZED_HEAD}: run {run_id} has no sizing, so it cannot be resumed. Advisory only, nothing "
        f"is resubmitted automatically; a resubmit needs fresh authorization from the original authority."
    ]
    if fire or worker:
        parts.append(f"fire_id={fire or 'unrecorded'} worker={worker or 'unrecorded'}.")
    if isinstance(plan_rel, str) and plan_rel:
        parts.append(
            f"Approved plan exists: {plan_rel}. Name it in the resubmitted ask; `bind_plan` takes a minted-only run."
        )
    record = _ask_record(base, run_id)
    if record is None:
        parts.append(f"No ask record under {RECORD_DIR_ROOT}/{run_id}/ ({', '.join(n for n, _ in _ASK_RECORDS)}): "
                     f"resubmit the original ask with coordinator-invoke {SUBMIT_OP} from its author.")
    else:
        rel, text, source, digest = record
        parts.append(
            f"Original ask provenance: source={source} sender={sender} record={rel} sha256={digest}. "
            f"Fresh submit: coordinator-invoke {SUBMIT_OP} '{_shell_json({'ask': text, 'ask_source': source})}'"
        )
    return " ".join(parts)


def recovery_command_for(
    root, run_id: str, sizing_rel: object, plan_rel: Optional[str] = None, halted: object = None,
    next_action: object = None,
) -> str:
    """The one sizing-aware recovery line shared by the halt writer and `_pause_of`: `resume_command_for` when the
    run holds a sizing and its halt kind is resumable, else `unsized_recovery_for`; never `resume_paused` for an
    unsized run, nor for a halt `halted_run.halt_recovery_is_refire` routes to a refire (the verdict
    `dispatch.run_terminality` gives): that is the marker's own `next_action` call when it names one, else the
    kind's refire. A research run's exit `next_action` call is its recovery, sized or not."""
    from coordinator_core.ops.dispatch_emit.returned_halt import research_run_id

    if research_run_id(run_id) and isinstance(next_action, dict) and next_action.get("kind") == "exit":
        call = next_action.get("call")
        if isinstance(call, str) and call.strip():
            return call
    if isinstance(sizing_rel, str) and sizing_rel:
        if _sizing_missing(root, sizing_rel):
            return halted_run.missing_sizing_route(Path(root), run_id, sizing_rel)
        if halted_run.halt_recovery_is_refire(halted) and isinstance(next_action, dict):
            call = next_action.get("call")
            if next_action.get("kind") in ("refire", "replan", "exit") and isinstance(call, str) and call.strip():
                return call
        refire = halted_run.terminal_refire_next_action(halted, run_id, sizing_rel)
        if refire is not None:
            return refire["call"]
        return resume_command_for(run_id)
    return unsized_recovery_for(root, run_id, plan_rel)


def _sizing_missing(root, sizing_rel: str) -> bool:
    """True when the halt's bound sizing is on disk nowhere and in no archive (so no re-emit route can work)."""
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

    base = os.fspath(root)

    def missing() -> bool:
        if _archived_in_month_folder(base, sizing_rel):
            return False
        return rl.sizing_is_missing(Path(root), sizing_rel)

    return call_io_scope.memo("halt-pauses-sizing-missing", f"{base}\0{sizing_rel}", missing)


def _archived_in_month_folder(base: str, sizing_rel: str) -> bool:
    """True when `archive/sizings/<YYYY-MM>/<file name>` is a file, the month taken from the name's date prefix: one stat."""
    from coordinator_core.ops.fleet.archive_sizings import _derive_yyyy_mm

    name = sizing_rel.replace("\\", "/").rsplit("/", 1)[-1]
    month = _derive_yyyy_mm(name)
    return month is not None and os.path.isfile(os.path.join(base, "archive", "sizings", month, name))


def repair_hint_for(run_id: str) -> str:
    """The line listed for a run whose halt marker is unreadable: resume refuses until the marker is repaired."""
    return f"halt marker unreadable: repair or remove {RECORD_DIR_ROOT}/{run_id}/{halted_run.HALTED_FILE}, then resume"


def _iso(at_ns: int) -> str:
    if not at_ns:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at_ns / 1_000_000_000))


def _pause_of(root: Path, run_id: str, entry) -> Optional[Pause]:
    rd = root / RECORD_DIR_ROOT / run_id
    at_ns = getattr(entry, "at_ns", 0)
    if not at_ns:
        try:
            at_ns = (rd / halted_run.HALTED_FILE).stat().st_mtime_ns
        except OSError:
            at_ns = 0
    halted_at = _iso(at_ns)
    try:
        marker = halted_run.read_strict(rd)
    except ValueError:
        return Pause(run_id, UNREADABLE_KIND, getattr(entry, "sizing_rel", None), repair_hint_for(run_id), halted_at)
    if marker is None or marker.get("status") != STATUS_HALTED:
        return None
    kind = marker.get("halted")
    sizing = marker.get("sizing_rel") or getattr(entry, "sizing_rel", None)
    stamped = marker.get("resume_command")
    sizing = sizing if isinstance(sizing, str) and sizing else None
    plan = marker.get(HALT_PLAN_FIELD)
    marker_sized = isinstance(marker.get("sizing_rel"), str) and bool(marker["sizing_rel"])
    custom = isinstance(stamped, str) and stamped and RESUME_PAUSED_OP not in stamped and not stamped.startswith(UNSIZED_HEAD)
    if not marker_sized and not custom:
        sizing = None
        command = unsized_recovery_for(root, run_id, plan if isinstance(plan, str) else None)
    elif marker_sized and _sizing_missing(root, marker["sizing_rel"]):
        command = halted_run.missing_sizing_route(root, run_id, marker["sizing_rel"])
    elif halted_run.halt_recovery_is_refire(kind) and (not (isinstance(stamped, str) and stamped) or RESUME_PAUSED_OP in stamped):
        command = recovery_command_for(root, run_id, marker["sizing_rel"], plan if isinstance(plan, str) else None,
                                       halted=kind, next_action=marker.get("next_action"))
    else:
        command = stamped if isinstance(stamped, str) and stamped else resume_command_for(run_id)
    return Pause(
        run_id,
        kind if isinstance(kind, str) and kind else UNKNOWN_KIND,
        sizing,
        command,
        halted_at,
    )


def _snapshot_halted(path: str) -> bool:
    try:
        with open(path, encoding="utf-8") as fh:
            snap = json.load(fh)
    except (OSError, ValueError):
        return False
    return isinstance(snap, dict) and snap.get("status") == STATUS_HALTED


def _snapshot_halted_runs(base: Path) -> set:
    """Run ids whose bound-run halt snapshot says `halted`.

    invariant: the withheld index drops a halt with no withheld path and no staged footprint, which is
    most halts; `halted_run._write` writes the snapshot for every marker, so this listing is the one that
    cannot miss a halt written since the snapshot index existed."""
    root = os.path.join(os.fspath(base), halted_run.LOOKUP_INDEX_DIR)
    suffix = halted_run.BOUND_HALT_SUFFIX
    found: set = set()
    try:
        groups = [g for g in os.listdir(root) if g.endswith(halted_run.BOUND_DIR_SUFFIX)]
    except OSError:
        return found
    for group in groups:
        try:
            names = os.listdir(os.path.join(root, group))
        except OSError:
            continue
        for name in names:
            if name.endswith(suffix) and _snapshot_halted(os.path.join(root, group, name)):
                found.add(name[: -len(suffix)])
    return found


def open_pauses(root) -> list[Pause]:
    """Every run under `root` whose marker status is `halted`, oldest first. Candidates are the withheld
    index plus the halt snapshots; the marker decides. A run id that is not a safe path segment is skipped."""
    base = Path(root)
    candidates = dict(halted_withheld_index.entries(base))
    for run_id in _snapshot_halted_runs(base):
        candidates.setdefault(run_id, None)
    found = []
    for run_id, entry in candidates.items():
        if not safe_id(run_id):
            continue
        pause = _pause_of(base, run_id, entry)
        if pause is not None and _advertised_route_accepted(base, pause):
            found.append(pause)
    return sorted(found, key=lambda p: (p.halted_at, p.run_id))


def _advertised_route_accepted(base: Path, pause: Pause) -> bool:
    """True unless `pause` advertises `dispatch.resume_paused` and `resume_gate_refusal` refuses it. A row whose
    advertised action is another route (the unsized, missing-sizing and unreadable-marker guidance) stays listed."""
    if RESUME_PAUSED_OP not in pause.resume_command:
        return True
    return resume_gate_refusal(base, pause.run_id) is None


def _never_fired_launchers(base: Path) -> dict:
    """`{run_id: launcher_id}` for each run whose parked `refire-pending.json` launcher was launched more than
    `warp_live.UNLAUNCHED_GRACE_SECONDS` ago, was not refused, and has no fire registered since. Read only."""
    from coordinator_core import warp_live

    now = time.time()
    found: dict = {}
    try:
        names = [e.name for e in os.scandir(base / RECORD_DIR_ROOT) if e.is_dir()]
    except OSError:
        return found
    for run_id in names:
        rd = base / RECORD_DIR_ROOT / run_id
        if not os.path.exists(rd / halt_resume_record.REFIRE_PENDING_FILE) or not safe_id(run_id):
            continue
        pending = halt_resume_record._read_pending(rd)
        launcher = halt_resume_record.latest_launcher(rd)
        if pending is None or pending.get("refused") is True or launcher is None:
            continue
        if now - launcher["launched_at"] <= warp_live.UNLAUNCHED_GRACE_SECONDS:
            continue
        if halted_run.fire_live(base, run_id, since=launcher["launched_at"]):
            continue
        found[run_id] = Path(launcher["script_path"]).name.split(".")[0] or Path(launcher["script_path"]).name
    return found


def render_pauses(rows) -> str:
    """The `PAUSED RUNS (resume each):` block, one `<run_id> [<halt_kind>] <resume_command>` line per run;
    empty string when there are none."""
    rows = list(rows)
    if not rows:
        return ""
    return "\n".join([HEADER, *(f"{r.run_id} [{r.halt_kind}] {r.resume_command}" for r in rows)])


def _err(message: str) -> dict:
    return {"exit_code": 1, "applied": False, "error": message}


def _root_of(repo_root) -> Path:
    base = Path(repo_root)
    # trap: the op's `common_dir` scope hands the handler `<repo>/.git`; run records live under the worktree root.
    return base.parent if base.name == ".git" else base


def _refire_spool_facts(base: Path) -> tuple:
    """`(indeterminate, children)` from the spool: predecessor run ids a `recovery_event` entry names whose header
    carries `fire_indeterminate`, and `{predecessor: child_run_id}` for each such entry whose header names a minted run."""
    from coordinator_core.ask_spool import record as spool

    found: set = set()
    children: dict = {}
    directory = spool.spool_dir(str(base))
    try:
        names = os.listdir(directory)
    except OSError:
        return found, children
    for name in names:
        if not name.endswith((spool.PENDING_SUFFIX, spool.CLAIMED_SUFFIX, spool.MINTED_SUFFIX)):
            continue
        try:
            header, payload = spool.read_entry(os.path.join(directory, name))
            args = (json.loads(payload).get("tool_input") or {}).get("args") or {}
        except (OSError, ValueError, AttributeError):
            continue
        predecessor = args.get("resume_run_id") if header.get("recovery_event") else None
        if not isinstance(predecessor, str):
            continue
        if header.get("fire_indeterminate"):
            found.add(predecessor)
        child = header.get("run_id")
        if isinstance(child, str) and child != predecessor and safe_id(child):
            children[predecessor] = child
    return found, children


_RECOVERY_ROW_CACHE: dict = {}


def _recovery_rows(base: Path) -> dict:
    """`{predecessor run id: [(withdrawn, mtime, header)]}` of every recovery entry in the spool, live or ended. An
    entry is parsed again only when its mtime moved."""
    from coordinator_core.ask_spool import record as spool

    directory = spool.spool_dir(str(base))
    try:
        names = os.listdir(directory)
    except OSError:
        return {}
    cache: dict = {}
    rows: dict = {}
    for name in names:
        withdrawn = name.endswith(spool.WITHDRAWN_SUFFIX)
        if not withdrawn and not name.endswith((spool.MINTED_SUFFIX, spool.PENDING_SUFFIX, spool.CLAIMED_SUFFIX)):
            continue
        path = os.path.join(directory, name)
        try:
            mtime_ns = os.stat(path).st_mtime_ns
        except OSError:
            continue
        held = _RECOVERY_ROW_CACHE.get(directory, {}).get(path)
        if held is None or held[0] != mtime_ns:
            try:
                header, payload = spool.read_entry(path)
                args = (json.loads(payload).get("tool_input") or {}).get("args") or {}
                predecessor = args.get("resume_run_id") if header.get("recovery_event") else None
            except (OSError, ValueError, AttributeError):
                continue
            held = (mtime_ns, predecessor, header if isinstance(predecessor, str) else None)
        cache[path] = held
        if isinstance(held[1], str):
            rows.setdefault(held[1], []).append((withdrawn, mtime_ns / 1e9, held[2]))
    _RECOVERY_ROW_CACHE[directory] = cache
    return rows


def withdrawn_refire(base: Path, run_id: str, since: float, rows: Optional[dict] = None) -> Optional[str]:
    """The terminal text of the newest recovery entry for predecessor `run_id` ended at or after `since` (the ledger's
    `last_refire_at`): `.withdrawn`, or `.minted` with `recovery_retired` and never fired. None while any recovery
    entry for it is live, and when none ended. `rows` is one `_recovery_rows` read shared by a caller's loop, which then
    also answers for the live entries."""
    newest, found = since, None
    for withdrawn, mtime, header in (_recovery_rows(base) if rows is None else rows).get(run_id, ()):
        if mtime < since:
            continue
        retired = header.get("recovery_retired")
        if not withdrawn and (header.get("fired") or not retired):
            return None
        at = header.get("withdrawn_at") if withdrawn else header.get("minted_at") or header.get("spooled_at")
        if not isinstance(at, (int, float)) or at < newest:
            continue
        newest = at
        if not withdrawn:
            found = f"refire ended before it started ({retired}); run {header.get('run_id')} will not start from it"
            continue
        error = header.get("last_error")
        found = (
            f"refire withdrawn by {header.get('withdrawn_by') or 'engine'} ({header.get('withdraw_reason') or 'no reason recorded'})"
            + (f"; last error {error}" if error else "") + "; no successor will start from it"
        )
    return found


def _child_fire_cause(base: Path, child: str) -> Optional[str]:
    """`"child run <id> fire <fire_id> <outcome>"` for the newest fire record naming `child`; None when it has none."""
    from coordinator_core.ops.dispatch_emit.staged_stall import fire_records_for_run

    for _, record in fire_records_for_run(base, child):
        fire_id, outcome = record.get("fire_id"), record.get("outcome")
        if isinstance(fire_id, str) and safe_id(fire_id):
            return f"child run {child} fire {fire_id} exited {outcome if isinstance(outcome, str) and outcome else 'unrecorded'}"
    return None


def _stale_refires(base: Path, state) -> dict:
    """`{run_id: cause}` for each run whose queued auto-refire outlived `SUCCESSOR_DEADLINE_S` while it is still the
    newest published run of its sizing and holds no active `run.hold`; malformed entries are skipped."""
    from coordinator_core.ops.dispatch_emit import run_hold
    from coordinator_core.ops.dispatch_emit.unlanded_ask import SUCCESSOR_DEADLINE_S, _hold_state

    sizings = state.get("sizings") if isinstance(state, dict) else None
    if not isinstance(sizings, dict):
        return {}
    now = time.time()
    due: dict = {}
    causes: dict = {}
    rows: Optional[dict] = None
    for sstate in sizings.values():
        if not isinstance(sstate, dict):
            continue
        published = sstate.get("published")
        run = published[0] if isinstance(published, list) and published else None
        if not isinstance(run, str) or not safe_id(run):
            continue
        try:
            queued_at = float(sstate.get("last_refire_at") or 0.0)
            attempt = int(sstate.get("attempts") or 0)
        except (TypeError, ValueError):
            continue
        if not queued_at:
            continue
        if _hold_state(base, run).kind == run_hold.ACTIVE:
            continue
        if rows is None:
            rows = _recovery_rows(base)
        withdrawn = withdrawn_refire(base, run, queued_at, rows)
        if withdrawn:
            causes[run] = f"refire-withdrawn: queued auto-refire attempt {attempt} {withdrawn} after {int(now - queued_at)}s"
            continue
        if now - queued_at < SUCCESSOR_DEADLINE_S:
            continue
        due[run] = (attempt, int(now - queued_at))
    if not due:
        return causes
    indeterminate, children = _refire_spool_facts(base)
    for run, (attempt, age) in due.items():
        if run in indeterminate:
            what = "fire indeterminate"
        else:
            what = (_child_fire_cause(base, children[run]) if run in children else None) or "produced no successor fire id"
        causes[run] = f"failed-refire: queued auto-refire attempt {attempt} {what} after {age}s"
    return causes


def _unclearable_retired(base: Path) -> dict:
    """`{predecessor run id: cause}` for each recovery entry the drain retired as unclearable and never fired, keeping its ask visible
    as undelivered work. A predecessor whose later recovery entry is still live is left out."""
    from coordinator_core.ask_spool.notice import UNCLEARABLE_RETIRED

    found: dict = {}
    for run, entries in _recovery_rows(base).items():
        retired = [
            (mtime, header) for withdrawn, mtime, header in entries
            if not withdrawn and not header.get("fired") and header.get("recovery_retired") in UNCLEARABLE_RETIRED
        ]
        if not retired or not safe_id(run):
            continue
        newest, header = max(retired, key=lambda row: row[0])
        if any(
            mtime > newest and not withdrawn and (live.get("fired") or not live.get("recovery_retired"))
            for withdrawn, mtime, live in entries
        ):
            continue
        found[run] = (
            f"recovery-retired: {header['recovery_retired']}; run {header.get('run_id') or run} will not start from its queued recovery"
        )
    return found


def _never_woken(base: Path, run_id: str, memo: dict) -> bool:
    """True when *run_id* is superseded (`supersession_reason`) or its run-stage reads landed/complete (its scope
    landed by owner commit): neither is offered for wake. Read only; an unreadable record is not closed."""
    if run_id not in memo:
        from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
        from coordinator_core.ops.dispatch_emit.halted_hold_release import supersession_reason

        try:
            stage = (read_run_stage(base, run_id) or {}).get("stage")
            memo[run_id] = supersession_reason(base, run_id) is not None or stage in ("landed", "complete")
        except (OSError, ValueError):  # unreadable stage record: not closed, listed as before
            memo[run_id] = False
    return memo[run_id]


def paused_runs(root) -> dict:
    """`_paused_runs` with each file and archive lookup read once for the call."""
    from coordinator_core.git import call_io_scope

    with call_io_scope.call_io_scope():
        return _paused_runs(root)


def _paused_runs(root) -> dict:
    """Return active waits with their owner, cause and evidence path. A superseded run and a run whose scope
    landed by owner commit are omitted from `pauses`, never offered for wake."""
    from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED
    from coordinator_core.ops.dispatch_emit.unlanded_ask import _spooled
    from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import STATE_DIR, STATE_FILE

    base = Path(root)
    try:
        state = json.loads((base / STATE_DIR / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    entries = state.get("notified", {}) if isinstance(state, dict) else {}
    settled = state.get("settled") if isinstance(state, dict) else None
    inactive = set(settled) if isinstance(settled, dict) else set()
    waits = {}
    _, _, queued = _spooled(base, include_minted=True)
    for entry in entries.values() if isinstance(entries, dict) else ():
        run = entry.get("run") if isinstance(entry, dict) else None
        if not isinstance(run, str) or not safe_id(run):
            continue
        if entry.get("cause") == "refired":
            queued.add(run)
        if isinstance(entry.get("status"), dict):
            waits[run] = entry["status"]
    stale = _stale_refires(base, state)
    queued -= stale.keys()
    rows = {}
    closed: dict = {}
    for pause in open_pauses(base):
        run = pause.run_id
        if run in queued or run in inactive or _never_woken(base, run, closed):
            continue
        cause = CAUSE_CLEARED.get(pause.halt_kind, pause.halt_kind)
        if pause.halt_kind == "usage_limit":
            cause = "quota clearance unverified"
        fire, worker = _fire_and_worker(_read_stage(base, run))
        rows[run] = {
            **pause._asdict(), "cause": cause,
            **({"fire_id": fire} if fire else {}), **({"worker": worker} if worker else {}),
            "owner": "workflow-fire launcher" if pause.halt_kind == "usage_limit" else "dispatch",
            "evidence": (record_dir(base, run) / halted_run.HALTED_FILE).as_posix(),
        }
    for run, launcher_id in _never_fired_launchers(base).items():
        if run in queued or run in inactive or _never_woken(base, run, closed):
            continue
        note = f"launcher_never_fired {launcher_id}"
        if run in rows:
            rows[run]["note"] = note
        elif resume_gate_refusal(base, run) is None:
            marker = halted_run.read_strict(record_dir(base, run)) or {}
            rows[run] = {
                "run_id": run, "halt_kind": "launcher_never_fired", "sizing_rel": marker.get("sizing_rel"),
                "resume_command": resume_command_for(run), "halted_at": "", "cause": "launcher_never_fired",
                "note": note, "owner": "dispatch", "evidence": (record_dir(base, run) / halt_resume_record.REFIRE_PENDING_FILE).as_posix(),
            }
    for run, details in waits.items():
        if run not in queued and run not in inactive and not _never_woken(base, run, closed):
            rows[run] = {
                "run_id": run, "halted_at": "", "resume_command": resume_command_for(run),
                **rows.get(run, {}), **details,
            }
    for run, cause in _unclearable_retired(base).items():
        if run in stale or _never_woken(base, run, closed):
            continue
        marker = record_dir(base, run) / halted_run.HALTED_FILE
        rows[run] = {
            "run_id": run, "halted_at": "", "resume_command": resume_command_for(run), "owner": "dispatch",
            "evidence": (marker if marker.exists() else record_dir(base, run)).as_posix(),
            **rows.get(run, {}), "cause": cause,
        }
    for run, cause in stale.items():
        if run in inactive or _never_woken(base, run, closed):
            continue
        marker = record_dir(base, run) / halted_run.HALTED_FILE
        rows[run] = {
            "run_id": run, "halted_at": "", "resume_command": resume_command_for(run), "owner": "dispatch",
            "evidence": (marker if marker.exists() else record_dir(base, run)).as_posix(),
            **rows.get(run, {}), "cause": cause,
        }
    pauses = sorted(rows.values(), key=lambda row: (row["halted_at"], row["run_id"]))
    return {"exit_code": 0, "applied": False, "count": len(pauses), "pauses": pauses}


def _working_call_tail(base: Path, run_id: str) -> str:
    """`; the working call is: <abandon command>` from `run_exit.working_exit`; empty when the oracle names no exit or
    names this op's own resume (a `resumed` run it declines to restore, which only a live fire or owner contradicts)."""
    from coordinator_core.ops.dispatch_emit.run_exit import CALL_ABANDON, working_exit

    exit_ = working_exit(base, run_id)
    if exit_["call"] != CALL_ABANDON:
        return ""
    return f"; the working call is: {exit_['command']}"


def _dead_owner_fire(base: Path, run_id: str) -> Optional[dict]:
    """The settled fire record of *run_id*'s dead headless owner, else None.

    Fail-closed: None when any fire of the run is still live or exited clean, when the run shows landed products,
    or when no headless fire settles as `DEAD_OWNER_BASIS` (a stored settle, or a live-looking record whose owner pid is gone)."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt
    from coordinator_core.ops.workflow_fire import fire, notify

    try:
        records = [r for r in fire._list_records(fire._registry_dir(str(base))) if r.get("run_id") == run_id]
    except RuntimeError:
        return None
    dead: list = []
    for record in records:
        settled = notify._refresh_headless(record) if record.get("executor") == "headless" else record
        if settled.get("state") in ("pending", "running") or settled.get("outcome") == "clean":
            return None
        if settled.get("executor") == "headless" and settled.get("outcome_basis") == notify.DEAD_OWNER_BASIS:
            dead.append(settled)
    if not dead or failed_fire_halt._run_has_landed_products(base, run_id):
        return None
    latest = max(dead, key=lambda r: (str(r.get("started_at") or ""), r.get("reserved_at") or 0, str(r.get("fire_id"))))
    cause = latest.get("owner_death_cause")
    if not (isinstance(cause, dict) and cause.get("text")):
        latest = {**latest, "owner_death_cause": notify.owner_death_cause(latest)}
    return {**latest, "repo_root": str(base), "run_id": run_id, "outcome": "failed"}


def _owner_lost_halt(base: Path, run_id: str) -> Optional[dict]:
    """The run's halted marker, written through `failed_fire_halt.halt_unlanded_fire` when its headless owner died
    before a terminal checkpoint and the run has no marker; None when it did not die so or the halt was skipped
    (landed, superseded, live, parked). The marker is left for the normal halt commit; this op never launches."""
    from coordinator_core.ops.dispatch_emit import failed_fire_halt

    try:
        record = _dead_owner_fire(base, run_id)
        if record is None:
            return None
        failed_fire_halt.halt_unlanded_fire(record)
        return halted_run.read_strict(record_dir(base, run_id))
    except (ValueError, OSError):
        return None


def _restored_to_halted(base: Path, run_id: str, marker: dict) -> dict:
    """`marker` rewritten to `halted` when it carries a halt kind, is not `resumed` (`repair_marker` owns that shape),
    is not executing, and a resume script composes from it (`run_exit.working_exit` reads resume); its superseded
    evidence is dropped. Any other marker returns as read."""
    from coordinator_core.ops.dispatch_emit.run_exit import CALL_RESUME, working_exit

    if not marker.get("halted") or marker.get("status") == halted_run.STATUS_RESUMED:
        return marker
    if working_exit(base, run_id)["call"] != CALL_RESUME:
        return marker
    restored = {key: value for key, value in marker.items() if key != halted_run.SUPERSEDED_EVIDENCE_FIELD}
    restored["status"] = STATUS_HALTED
    halted_run._write(record_dir(base, run_id), restored)
    return restored


def _resumer_session_id(session_id: object) -> str:
    """The calling session: `session_id` when a non-empty string, else the carried or resolved one; `""` when none."""
    from coordinator_core.session.core import carried_session_id, in_warm_served_request, resolve_session_id

    if isinstance(session_id, str) and session_id:
        return session_id
    return carried_session_id() or ("" if in_warm_served_request() else resolve_session_id())


def _record_resumer_as_driver(base: Path, run_id: str, session_id: object) -> str:
    """Append the resuming session (`session_id`, else the carried or resolved one) to the run's
    `driver_session_ids`; returns that session id, `""` when none resolved. An absent run-stage record or a
    failed write records nothing."""
    from coordinator_core.ops.dispatch_emit.ask_contract import record_driver_session_at

    sid = _resumer_session_id(session_id)
    if not sid:
        return ""
    try:
        record_driver_session_at(record_dir(base, run_id), sid)
    except (ValueError, OSError):
        pass
    return sid


def _rehalt_dead_resumer(base: Path, run_id: str, marker: dict) -> bool:
    """True when `marker` is `resumed`, the run-stage names a fire that is not landed, and neither a live fire nor a
    live owner holds the run, so `halted_run.rehalt_if_resumer_dead` rewrote it `halted`. A live or unknown owner, an
    unreadable stage or an unreadable fire registry leaves the marker as read. Writes: call it from `resume_paused` only."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage
    from coordinator_core.warm.live_runs import run_owner_holds

    if marker.get("status") != halted_run.STATUS_RESUMED:
        return False
    stage = read_run_stage(base, run_id) or {}
    fire = stage.get("fire_id")
    if not (isinstance(fire, str) and fire) or stage.get("stage") in ("landed", "complete"):
        return False
    try:
        if halted_run.fire_live(base, run_id) or run_owner_holds(base, run_id):
            return False
        return halted_run.rehalt_if_resumer_dead(base, run_id, f"resumer fire {fire} ended with no live owner; re-halted by resume_paused")
    except (ValueError, OSError):
        return False


def resume_gate_refusal(base, run_id: object, params: Optional[dict] = None) -> Optional[str]:
    """The refusal `resume_paused` returns before it composes anything, or None when it would go on: the run id is
    a safe segment, the marker is readable and `halted` (a `resumed` marker `repair_marker` would rewrite counts as
    halted), it names a sizing, a caller-named `fire_id`/`worker` in `params` matches, and the run is a `warp-*` or
    `ask-*` run. Read-only: no repair, restore or rebind is written, so `open_pauses` and `paused_runs` ask it freely."""
    base = Path(base)
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return f"{RESUME_PAUSED_OP}: run_id {run_id!r} is not a single safe path segment"
    rd = record_dir(base, run_id)
    try:
        marker = halted_run.read_strict(rd)
    except ValueError as exc:
        return f"{RESUME_PAUSED_OP}: {UNREADABLE_KIND}: {exc}"
    if marker is not None and marker.get("status") == halted_run.STATUS_RESUMED and halted_run.resumed_marker_is_wedged(rd, base):
        marker = {**marker, "status": STATUS_HALTED}
    if marker is None or marker.get("status") != STATUS_HALTED:
        return (
            f"{RESUME_PAUSED_OP}: run {run_id} has no halted marker (already resumed, landed or superseded)"
            f"{_working_call_tail(base, run_id)}"
        )
    sizing = marker.get("sizing_rel")
    if not isinstance(sizing, str) or not sizing:
        return (
            f"{RESUME_PAUSED_OP}: run {run_id}'s halted marker names no sizing "
            f"({halted_run.unrepaired_sizing_detail(rd)}){_working_call_tail(base, run_id)}"
        )
    refused = _identity_refusal(base, run_id, params or {})
    if refused:
        return refused
    if not run_id.startswith(("warp-", "ask-")):
        return f"{RESUME_PAUSED_OP}: run {run_id} is not halted"
    return None


def resume_paused(params: dict, root) -> dict:
    """Resolve the halted run `params["run_id"]` and return `{run_id, script_path, fire_args}` naming its composed
    `resume-script.workflow.mjs` and the launch args (`repoRoot`, and `runToken` once the run holds a live
    escrowed token, carried or minted here so the resumed commit stage runs); a typed refusal (`exit_code` 1,
    `error`) when the run is not halted or the script cannot be composed."""
    base = Path(root)
    run_id = params.get("run_id")
    if not isinstance(run_id, str) or not run_id or not safe_id(run_id):
        return _err(f"{RESUME_PAUSED_OP}: run_id {run_id!r} is not a single safe path segment")
    try:
        halted_run.repair_marker(record_dir(base, run_id))
        marker = halted_run.read_strict(record_dir(base, run_id))
    except ValueError as exc:
        return _err(f"{RESUME_PAUSED_OP}: {UNREADABLE_KIND}: {exc}")
    if marker is not None and _rehalt_dead_resumer(base, run_id, marker):
        marker = halted_run.read_strict(record_dir(base, run_id))
    if marker is None:
        marker = _owner_lost_halt(base, run_id)
    if marker is not None and marker.get("status") != STATUS_HALTED:
        marker = _restored_to_halted(base, run_id, marker)
    refused = resume_gate_refusal(base, run_id, params)
    if refused:
        return _err(refused)
    sizing = (halted_run.read_strict(record_dir(base, run_id)) or {}).get("sizing_rel")
    if halted_run.halted_run_named(base, run_id, sizing) != run_id:  # rebinds a moved sizing; the gate read the same decision
        return _err(f"{RESUME_PAUSED_OP}: run {run_id} is not halted")
    reconciled = None
    checkout = params.get("reconcile_checkout")
    if checkout:
        from coordinator_core.ops.dispatch_emit import halted_record_deferred, upstream_behind

        isolated = upstream_behind.isolated_checkout_of(base, run_id)
        named = os.path.normcase(os.path.realpath(str(checkout)))
        if named != os.path.normcase(os.path.realpath(base)) and (isolated is None or named != os.path.normcase(os.path.realpath(isolated))):
            return _err(f"{RESUME_PAUSED_OP}: run {run_id}: reconcile_checkout {checkout} is not the run's recorded isolated checkout ({isolated}); refused")
        reconciled = upstream_behind.reconcile_in_checkout(Path(str(checkout)), base)
        if not reconciled.get("reconciled"):
            return _err(f"{RESUME_PAUSED_OP}: run {run_id}: reconcile in {checkout} refused ({reconciled.get('refused')}): {reconciled.get('error')}")
        reconciled["records"] = halted_record_deferred.flush(base, base / ".git", run_id)
    deferred_records = None
    if not checkout:
        from coordinator_core.ops.dispatch_emit import halted_record_deferred

        if halted_record_deferred.pending(base, run_id) is not None:
            deferred_records = halted_record_deferred.flush(base, base / ".git", run_id)
    caller = _resumer_session_id(params.get("session_id"))
    before = _stage_identity(base, run_id, caller)
    files_before = _snapshot_record_files(record_dir(base, run_id))
    journaled = _journaled_provider_hash(base, run_id)
    adopted = False
    while True:
        text, reason = halt_resume_build.recompose_script(base, run_id)
        if text is None:
            if notice := halt_resume_build.retry_notice(reason):
                return {**_err(f"{RESUME_PAUSED_OP}: run {run_id}: {notice}"), "retryable": True}
            return _err(
                f"{RESUME_PAUSED_OP}: cannot compose the resume script for {run_id}: {reason}. Clear that cause, "
                f"then rerun `{resume_command_for(run_id)}` to recompose it."
            )
        after = _stage_identity(base, run_id, caller)
        changed = _identity_changes(before, after)
        if changed and not adopted and _is_own_adopt(before, after, caller):
            adopted, before = True, after
            continue
        break
    if changed:
        _restore_record_files(record_dir(base, run_id), files_before)
        return _err(
            f"{RESUME_PAUSED_OP}: run {run_id}: indeterminate: run-stage changed between reads "
            f"(changed: {', '.join(changed)}); nothing is resumed, no script or token was kept. Rerun "
            f"`{resume_command_for(run_id)}` once the run stage settles."
        )
    script = record_dir(base, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE
    if not script.is_file():
        return _err(f"{RESUME_PAUSED_OP}: composed the script for {run_id} but {script.name} is not on disk")
    from coordinator_core.ops.dispatch_emit import minted_run, requirements_ledger as ledger, run_token

    try:
        takeover = ledger.route_takeover_available(base, run_id)
    except ledger.RoutingUnresolved as exc:
        return _err(f"{RESUME_PAUSED_OP}: {exc}")
    resumer = _record_resumer_as_driver(base, run_id, params.get("session_id"))
    fire_args = {"repoRoot": base.as_posix()}
    try:
        token = _carried_token(base, run_id, sizing, resumer)
    except run_token.TokenUnreadable as exc:
        _restore_record_files(record_dir(base, run_id), files_before)
        return _err(f"{RESUME_PAUSED_OP}: run {run_id}: {exc}")
    if not token:
        _restore_record_files(record_dir(base, run_id), files_before)
        return _err(
            f"{RESUME_PAUSED_OP}: run {run_id}: no run token could be bound, so the resume script would "
            f"refuse at step 0; nothing is resumed"
        )
    fire_args["runToken"] = token
    from coordinator_core.ops.dispatch_emit import run_write_prints

    run_write_prints.register_resumed(base, run_id, resumer)
    reply = {"exit_code": 0, "applied": False, "run_id": run_id, "script_path": str(script), "fire_args": fire_args}
    reply.update({key: value for key, value in (("fire_id", after["fire_id"]), ("worker", after["worker"])) if value})
    if reconciled is not None:
        reply["reconciled"] = reconciled
    if deferred_records is not None:
        reply["records"] = deferred_records
    from coordinator_core.ops.dispatch_emit import run_park_rows

    held = run_park_rows.read_chain(base, run_id)
    if held:
        reply["parked_rows"] = [{"row": row, "reason": why} for row, why in sorted(held.items())]
    minted_run.attach_fire_params(reply, base, run_id, fire_args, takeover=takeover)
    route = ({"native": False, "no_native_path": "ownership takeover"} if takeover and resumer
             else _native_resume_fields(str(script), fire_args, run_id))
    if route.get("native") and journaled != halt_resume_record.provider_prompt_sha256():
        return _err(
            f"{RESUME_PAUSED_OP}: run {run_id}'s journaled provider calls were composed under an older or unrecorded provider "
            f"prompt, and the native resume route replays that journal. Recompose on a fresh fire instead: "
            f"launch the script at {script} through the headless runner (the fresh-fire route), not the native "
            f"`Workflow(...)` call."
        )
    halted_run.stamp_resume_requested(record_dir(base, run_id))
    if (halted_run.read_strict(record_dir(base, run_id)) or {}).get("halted") == "wall_timeout":
        halted_run.mark_resumed(record_dir(base, run_id), keep_request=True)  # a wall halt refuses the script's first stamp until resumed
    return halt_resume_record.hand_out({**reply, **route}, record_dir(base, run_id), resumer)


_IDENTITY_FIELDS = ("fire_id", "worker", "stage", "run_stage_sha256")
# trap: every tool call of the submitting session, the resume call included, re-stamps this heartbeat.
_HEARTBEAT_FIELDS = frozenset({"last_activity_at"})
_RESTORE_SKIP = frozenset({"run-stage.json", halted_run.HALTED_FILE})


def _is_own_adopt(before: dict, after: dict, caller: str) -> bool:
    """True when the only change between the reads is `session_id` moving to the calling session: same fire, the
    stage still `halted`, and every other field of the record (`adopt_sha256`) unchanged."""
    return bool(
        caller and before["valid"] and after["valid"] and before["worker"] != caller and after["worker"] == caller
        and before["fire_id"] == after["fire_id"] and before["stage"] == after["stage"] == "halted"
        and before["adopt_sha256"] == after["adopt_sha256"]
    )


def _stage_identity(base: Path, run_id: str, caller: str = "") -> dict:
    """One read of the run-stage file as `fire_id`, `worker`, `stage` and `run_stage_sha256` (None each when the
    file is absent), plus `valid`: False when the file exists but is unreadable or not a JSON object. `caller`'s own
    id is left out of `driver_session_ids` before hashing; another session's id still changes the hash.
    `adopt_sha256` is the same hash with `session_id` also left out."""
    import hashlib

    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_STAGE_FILE

    path = record_dir(base, run_id) / RUN_STAGE_FILE
    empty = {"fire_id": None, "worker": None, "stage": None, "run_stage_sha256": None, "adopt_sha256": None, "valid": True}
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return empty
    except OSError:
        return {**empty, "run_stage_sha256": "unreadable", "valid": False}
    digest = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {**empty, "run_stage_sha256": digest, "valid": False}
    if not isinstance(data, dict):
        return {**empty, "run_stage_sha256": digest, "valid": False}
    stable = {k: v for k, v in data.items() if k not in _HEARTBEAT_FIELDS}
    if caller and isinstance(stable.get("driver_session_ids"), list):
        drivers = [s for s in stable["driver_session_ids"] if s != caller]
        if drivers:
            stable["driver_session_ids"] = drivers
        else:
            del stable["driver_session_ids"]
    digest = hashlib.sha256(json.dumps(stable, sort_keys=True).encode("utf-8")).hexdigest()
    adopt = hashlib.sha256(json.dumps({k: v for k, v in stable.items() if k != "session_id"}, sort_keys=True).encode("utf-8")).hexdigest()
    fire, worker = _fire_and_worker(data)
    stage = data.get("stage")
    return {"fire_id": fire, "worker": worker, "stage": stage if isinstance(stage, str) else None,
            "run_stage_sha256": digest, "adopt_sha256": adopt, "valid": True}


def _identity_changes(before: dict, after: dict) -> list:
    """Names of the identity fields that differ between the two reads; an unreadable or malformed post-read, or a
    post-read file that vanished after a valid pre-read, is reported as `run-stage unavailable`."""
    if not after["valid"] or (before["valid"] and before["run_stage_sha256"] and not after["run_stage_sha256"]):
        return ["run-stage unavailable", *(k for k in _IDENTITY_FIELDS if before[k] != after[k])]
    return [key for key in _IDENTITY_FIELDS if before[key] != after[key]]


_SNAPSHOT_FILE_CAP = 8 * 1024 * 1024
_SNAPSHOT_TOTAL_CAP = 64 * 1024 * 1024
_UNSNAPSHOTTED = object()


def _snapshot_record_files(rd: Path) -> dict:
    """`{relative posix path: bytes}` for every file under `rd` a recompose may rewrite, plus its directories under
    the key `None`; the run-stage and halt marker, which other writers own, are left out. A file over the per-file
    cap, or past the total cap, is recorded as present but unsnapshotted: a restore neither rewrites nor deletes it."""
    files: dict = {}
    dirs: set = set()
    held = 0
    if rd.is_dir():
        for path in sorted(rd.rglob("*")):
            rel = path.relative_to(rd).as_posix()
            try:
                if path.is_dir():
                    dirs.add(rel)
                elif rel not in _RESTORE_SKIP:
                    size = path.stat().st_size
                    if size > _SNAPSHOT_FILE_CAP or held + size > _SNAPSHOT_TOTAL_CAP:
                        files[rel] = _UNSNAPSHOTTED
                        continue
                    files[rel] = path.read_bytes()
                    held += size
            except OSError:
                continue
    files[None] = dirs
    return files


def _restore_record_files(rd: Path, snapshot: dict) -> None:
    """Return `rd` to `snapshot`: rewrite changed files, delete files and directories created since, best effort."""
    dirs = snapshot.get(None, set())
    if rd.is_dir():
        for path in sorted(rd.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            rel = path.relative_to(rd).as_posix()
            try:
                if path.is_dir():
                    if rel not in dirs:
                        path.rmdir()
                elif rel not in _RESTORE_SKIP and rel not in snapshot:
                    path.unlink()
            except OSError:
                continue
    for rel, data in snapshot.items():
        if rel is None or data is _UNSNAPSHOTTED:
            continue
        target = rd / rel
        try:
            if not target.is_file() or target.read_bytes() != data:
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(target, data)
        except OSError:
            continue


def _identity_refusal(base: Path, run_id: str, params: dict) -> Optional[str]:
    """Refusal text when a caller-named `fire_id` or `worker` does not match the halt record's run stage (named by
    field), or is indeterminate (record absent, or the stage is not `halted`, so the evidence is still changing);
    None when none is named or all match."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    expected = {key: params.get(key) for key in ("fire_id", "worker") if params.get(key) is not None}
    if not expected:
        return None
    stage = read_run_stage(base, run_id)
    fire, worker = _fire_and_worker(stage or {})
    actual = {"fire_id": fire, "worker": worker}
    missing = [key for key in expected if actual[key] is None]
    if stage is None or missing:
        names = ", ".join(missing or expected)
        return (f"{RESUME_PAUSED_OP}: indeterminate for run {run_id}: the halt record's run-stage names no {names}; "
                f"nothing is resumed until it does")
    for key, value in expected.items():
        if value != actual[key]:
            return (f"{RESUME_PAUSED_OP}: refused for run {run_id}: {key} {value!r} does not match the halt record's "
                    f"{key} {actual[key]!r}")
    if stage.get("stage") != STATUS_HALTED:
        return (f"{RESUME_PAUSED_OP}: indeterminate for run {run_id}: run-stage is {stage.get('stage')!r}, not "
                f"{STATUS_HALTED!r}, so the native evidence is still changing; nothing is resumed")
    return None


JOURNAL_PROVIDER_PIN_FILE = "journal-provider-pin.json"


def _journaled_provider_hash(base: Path, run_id: str) -> Optional[str]:
    """`provider_prompt_sha256` the run's journal was composed under: the first value a `resume_paused` call observed
    in the resume record, pinned to `JOURNAL_PROVIDER_PIN_FILE` and returned on every later call; None when the
    record was absent, unreadable or predates the key.

    Trap: `recompose_script` rewrites the resume record with the current hash, so a later call reading the record
    alone would see the current hash and take the native route over a stale journal."""
    rd = record_dir(base, run_id)
    pin = rd / JOURNAL_PROVIDER_PIN_FILE
    try:
        pinned = json.loads(pin.read_text(encoding="utf-8"))
        if isinstance(pinned, dict) and "hash" in pinned:
            value = pinned["hash"]
            return value if isinstance(value, str) and value else None
    except (OSError, ValueError):
        pass
    try:
        record = halt_resume_record.read(rd, halt_resume_record.JSON_READ_DEADLINE_MS)
    except (OSError, ValueError):  # an unreadable record reads as unrecorded, which the native route refuses
        record = None
    fingerprint = record.get("fingerprint") if isinstance(record, dict) else None
    stored = fingerprint.get("provider_prompt_sha256") if isinstance(fingerprint, dict) else None
    value = stored if isinstance(stored, str) and stored else None
    try:
        rd.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(pin, json.dumps({"hash": value}).encode("utf-8"))
    except OSError:
        pass  # unpinned, the next call re-reads the record
    return value


def _native_resume_fields(script_path: str, fire_args: dict, run_id: str) -> dict:
    """The resume route for the caller's host: `native: true` with the `Workflow(...)` call a Claude EM runs in its
    visible Workflow tool, else `no_native_path: <host>` naming why the resume stays on the headless runner."""
    from coordinator_core.ops.workflow_fire import native_route
    from coordinator_core.session.caller_env import effective_caller_env

    route = native_route.resolve(effective_caller_env())
    if route.kind == native_route.NATIVE:
        return {"native": True, "native_call": native_route.native_call(script_path, fire_args, run_id)}
    return {"native": False, native_route.NO_NATIVE_PATH: route.host or native_route.UNRESOLVED_HOST}


def _carried_token(base: Path, run_id: str, sizing_rel: str, resumer: str = "") -> Optional[str]:
    """The run's live escrowed token, else one minted (carrying the prior record's digests) and escrowed;
    None when no token can be written, which leaves the resumed run to refuse its commit stage. Raises
    `run_token.TokenUnreadable`, nothing changed, when the token record stalls.

    Trap: the composed script reads its token only from `args.runToken`, so the caller must launch it with
    the returned `fire_args`; the escrow alone never reaches it. An escrow whose live record names a session
    other than `resumer` is dropped so the re-mint binds `resumer`, never the prior session."""
    from coordinator_core.ops.dispatch_emit import run_token

    script_rel = (record_dir(base, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).relative_to(base).as_posix()
    with run_token._patient():
        live = run_token._read_rec(base, run_id) or {}
    bound = live.get("session_id")
    if resumer and isinstance(bound, str) and bound and bound != resumer:
        run_token._unlink_both(base, run_id, escrow=True)
    return run_token.bind_resume_token(base, run_id, script_rel, session_id=resumer or None, sizing_rel=sizing_rel)


@register_op(PAUSED_RUNS_OP)
def _paused_runs_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.paused_runs" handler: `paused_runs` over the repo root; read-only, no params."""
    if repo_root is None:
        return _err(f"{PAUSED_RUNS_OP}: repo_root is required")
    return paused_runs(_root_of(repo_root))


@register_op(RESUME_PAUSED_OP)
def _resume_paused_handler(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "dispatch.resume_paused" handler: `resume_paused` over the repo root; composes, never launches."""
    if repo_root is None:
        return _err(f"{RESUME_PAUSED_OP}: repo_root is required")
    return resume_paused(params, _root_of(repo_root))
