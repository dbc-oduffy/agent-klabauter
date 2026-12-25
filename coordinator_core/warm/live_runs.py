"""Detect live mid-stage Workflow runs across registered repos, so a warm-pair handover can hold, then refuse, for them.

Pure file reads: globs each registered repo's state/warp/*/run-stage.json; spawns nothing.
"""

from __future__ import annotations

from coordinator_core.timestamps import with_age as _with_age

import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

from coordinator_core.session import record_homes

# How long a handover waits for mid-stage runs to end before it refuses, and how often it re-reads.
HOLD_BOUND_S = 120.0
HOLD_POLL_S = 2.0

# A run-stage.json whose last_activity_at is older than this is abandoned, not live.
FRESHNESS_WINDOW = timedelta(minutes=30)

# `landed` is terminal too (orphan_adopt agrees): a hand-landed run left at `landed` with fresh
# activity otherwise blocks every warm stop for 30 minutes.
_TERMINAL_STAGES = frozenset({"halted", "complete", "landed"})


@dataclass(frozen=True)
class LiveRun:
    repo: str
    run_id: str
    stage: str
    last_activity_at: str


def _parse_ts(raw: object) -> Optional[datetime]:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _registered_repos() -> Mapping[str, str]:
    from coordinator_core.ops.fleet._memo_resolver import read_registry_repos

    try:
        return read_registry_repos()
    except Exception:
        # Fails open: an unreadable registry means no live run is reported, so the stop proceeds.
        return {}


def _read_stage(rec: Path) -> Optional[dict]:
    try:
        data = json.loads(rec.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _stage_records(warp_dir: Path) -> list[Path]:
    """warp_dir/*/run-stage.json via one scandir; a missing warp dir yields none."""
    try:
        entries = list(os.scandir(warp_dir))
    except FileNotFoundError:
        return []
    return [Path(e.path) / "run-stage.json" for e in entries]


_WARP_DIR_RE = re.compile(r"^warp-(?P<stem>.+)-(?P<ts>\d{8}T\d{6})-[0-9a-f]{6}$")


def _superseded(rec: Path, data: dict, warp_starts: Mapping[str, list[tuple[str, str]]]) -> bool:
    """True when a later warp run of this run's sizing exists: an ask's minted marker once its warp run
    started, or a run a refire replaced. That later run's own record decides whether the work is live.
    Names come from the scandir already taken; only this run's run.json is read."""
    try:
        sizing = json.loads((rec.parent / "run.json").read_text(encoding="utf-8")).get("sizing_rel")
    except (OSError, ValueError, AttributeError):
        return False
    started = _parse_ts(data.get("started_at"))
    if not isinstance(sizing, str) or not sizing or started is None:
        return False
    mine = started.strftime("%Y%m%dT%H%M%S")
    return any(ts > mine and name != rec.parent.name for ts, name in warp_starts.get(Path(sizing).stem, ()))


def _owner_live(session_id: object, memo: Optional[dict] = None) -> bool:
    """True when `session_id` names a session that is live now; absent, unsafe or unreadable is False.

    `memo` caches the verdict per session_id for one find_live_runs call.
    """
    if not isinstance(session_id, str) or not session_id or session_id != Path(session_id).name:
        return False
    if memo is not None and session_id in memo:
        return memo[session_id]
    from coordinator_core.session import host_session_registry
    from coordinator_core.session.liveness import session_live

    try:
        gone = bool(host_session_registry.host_gone(session_id))
    except Exception:
        gone = False
    try:
        live = False if gone else bool(session_live(session_id))
    except Exception:
        live = False
    if memo is not None:
        memo[session_id] = live
    return live


def owner_live(session_id: object, memo: Optional[dict] = None) -> bool:
    """Public name of `_owner_live` for cross-module callers; resolves `_owner_live` at call time."""
    return _owner_live(session_id, memo)


def _token_held(repo_root: Path, run_id: str) -> bool:
    """True when the run holds a live run token or a claimed one (mid terminal-commit); pathlib reads only.

    An unreadable token store (OSError) reads as held, so a live run is not dropped from the handover
    log on a transient read failure; a malformed record reads as not held."""
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        return any(r.get("run_id") == run_id for r in run_token.held_records(repo_root))
    except OSError:
        return True
    except (ValueError, KeyError, TypeError):
        return False


def _live_stage(
    data: dict,
    cutoff: datetime,
    owner_memo: Optional[dict] = None,
    *,
    repo_root: Path,
    run_id: str,
    require_token: bool = True,
    held_ids: Optional[set[str]] = None,
) -> Optional[str]:
    """The run's stage when it is live under the shared predicate, else None.

    Liveness rests on the run's own `last_activity_at` stamp and a live owner; a workflow journal
    that merely names the run id is not evidence, since a journal embeds the ids it launched.
    A run holding no run token (live or claimed) is hand-landed or abandoned, not live.
    """
    stage = data.get("stage")
    if not isinstance(stage, str) or not stage or stage in _TERMINAL_STAGES:
        return None
    ts = _parse_ts(data.get("last_activity_at"))
    if ts is None or ts < cutoff or not _owner_live(data.get("session_id"), owner_memo):
        return None
    if require_token and not (run_id in held_ids if held_ids is not None else _token_held(repo_root, run_id)):
        return None
    if _record_terminal(repo_root, run_id, stage):
        return None
    return stage


def _never_started(repo_root: Path, run_id: str) -> bool:
    """True when a minted run's token is past the runner grace and nothing shows a runner: no
    submitted call or transcript, no launch record. Unlike `warp_live.runner_unproven`, a token
    missing its session or script (a Workflow that returned at once) still reads unproven.
    Records only; any read failure answers False."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        if warp_live.runner_unproven(repo_root, run_id):
            return True
        record = next((r for r in run_token.held_records(repo_root) if r.get("run_id") == run_id), None)
        if record is None or run_token.is_unreadable(record):
            return False
        if time.time() - float(record["minted_at"]) <= warp_live.MINTED_RUNNER_GRACE_SECONDS:
            return False
        submission = warp_live._read_json(warp_live._submission_path(repo_root, run_id)) or {}
        if submission.get("tool_use_id") or submission.get("transcript_path"):
            return False
        session_id = submission.get("session_id") or record.get("session_id")
        script = submission.get("script_path") or record.get("script_path")
        if isinstance(session_id, str) and session_id and isinstance(script, str) and script:
            return not warp_live._own_launch_ids(
                session_id, script, warp_live._launch_dirs(None), None, float(record["minted_at"])
            )
        return True
    except Exception:
        return False


def _rearmed_unlaunched(repo_root: Path, run_id: str, data: dict) -> bool:
    """True when the run's newest activity is the engine's own re-arm and nothing launched it since.

    trap: a re-arm stamps `staged`, `resumed_at` and `last_activity_at` before any launch, so a recovery
    that is then voided or never fired reads as fresh work. Proof needs all of: no activity after
    `resumed_at`, the runner grace passed, a parked `refire-pending.json` launch whose id is the engine's
    recovery key and not a harness call, no live fire, no launch record since. Records only; any read
    failure answers False."""
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import halt_resume_record

    try:
        resumed, active = _parse_ts(data.get("resumed_at")), _parse_ts(data.get("last_activity_at"))
        if resumed is None or active is None or active > resumed:
            return False
        if time.time() - resumed.timestamp() <= warp_live.MINTED_RUNNER_GRACE_SECONDS:
            return False
        home = Path(record_homes.home_dir(str(repo_root), "warp")) / run_id
        pending = warp_live._read_json(home / halt_resume_record.REFIRE_PENDING_FILE)
        if not pending or not pending.get("tool_use_id") or warp_live._harness_call_id(pending) is not None:
            return False
        if warp_live._fire_hosts_run(Path(repo_root), run_id):
            return False
        session_id, script = data.get("session_id"), pending.get("script_path")
        if not (isinstance(session_id, str) and session_id and isinstance(script, str) and script):
            return False
        return not warp_live._own_launch_ids(
            session_id, script, warp_live._launch_dirs(None), None, resumed.timestamp()
        )
    except Exception:  # noqa: BLE001 - an unreadable record is unknown, never unlaunched
        return False


def _record_terminal(repo_root: Path, run_id: str, stage: str) -> bool:
    """True when the run dir shows the run ended or never started, whatever `run-stage.json` reads.

    An ended `halted.json` (halted, landed, superseded, closed; not resumed) ends it, whichever
    stage a halt path left behind; a minted run with no runner after the grace never started.
    Pure file reads.
    """
    from coordinator_core import warp_live

    if warp_live._holds_ended_marker(repo_root, run_id) or _ended_marker_in_a_home(repo_root, run_id):
        return True
    return stage == "minted" and _never_started(repo_root, run_id)


def _ended_marker_in_a_home(repo_root: Path, run_id: str) -> bool:
    """True when an ended `halted.json` sits in either record home of the run, `state/warp` or `scratch/warp`.

    `warp_live._holds_ended_marker` reads the one dir `record_dir` selects; a halt that wrote its marker
    to the other home (the run's briefs in scratch, its stage record in state) would otherwise go unseen."""
    from coordinator_core import warp_live

    if run_id != Path(run_id).name:
        return False
    homes = (record_homes.home_dir(str(repo_root), "warp"), str(Path(repo_root) / warp_live.RUN_DIR_ROOT))
    for base in homes:
        marker = warp_live._read_json(Path(base) / run_id / warp_live._HALTED_FILE)
        if marker and marker.get("status") in warp_live._ENDED_STATUSES:
            return True
    return False


def _owner_session_provably_dead(session_id: object) -> bool:
    """True only when the session registry holds a binding for `session_id` whose host process is gone.

    An absent, unsafe or unreadable record, or a session another host owns, is not proof: False."""
    if not isinstance(session_id, str) or not session_id or session_id != Path(session_id).name:
        return False
    from coordinator_core.session import host_session_registry

    try:
        return bool(host_session_registry.host_gone(session_id))
    except Exception:  # noqa: BLE001 - an unreadable registry is unknown, never dead
        return False


def run_is_live(
    repo_root: Path,
    run_id: str,
    *,
    now: Optional[datetime] = None,
    window: timedelta = FRESHNESS_WINDOW,
) -> bool:
    """True when the run's stage is not halted/complete, its owning session is live, its own `last_activity_at` is inside `window`, and it holds a run token.

    Unreadable or missing records are not live.
    """
    repo_root = Path(repo_root)
    data = _read_stage(Path(record_homes.home_dir(str(repo_root), "warp")) / run_id / "run-stage.json")
    if data is None:
        return False
    cutoff = (now or datetime.now(timezone.utc)) - window
    return _live_stage(data, cutoff, repo_root=repo_root, run_id=run_id) is not None


def run_workflow_ended(repo_root: Path, run_id: str) -> bool:
    """True when the run has a readable `run-stage.json` and `run_is_live` rejects it: its workflow
    is no longer executing (stale activity, dead owner, no token). A missing or unreadable stage
    record answers False (unknown is not ended)."""
    repo_root = Path(repo_root)
    rec = Path(record_homes.home_dir(str(repo_root), "warp")) / run_id / "run-stage.json"
    if _read_stage(rec) is None:
        return False
    return not run_is_live(repo_root, run_id)


def run_stage_live(
    repo_root: Path,
    run_id: str,
    *,
    now: Optional[datetime] = None,
    window: timedelta = FRESHNESS_WINDOW,
) -> bool:
    """run_is_live without the run-token test: stage, live owner and fresh activity only.

    The reaper's bar: a mid-stage run between ops holds no active token and must not be reaped.
    """
    repo_root = Path(repo_root)
    data = _read_stage(Path(record_homes.home_dir(str(repo_root), "warp")) / run_id / "run-stage.json")
    if data is None:
        return False
    cutoff = (now or datetime.now(timezone.utc)) - window
    return _live_stage(data, cutoff, repo_root=repo_root, run_id=run_id, require_token=False) is not None


def run_owner_holds(repo_root: Path, run_id: str) -> bool:
    """True when the run's stage is non-terminal and its owning session is live, whatever the age
    of `last_activity_at`. A long stage (an executor, a review) stamps nothing for its whole length,
    so freshness alone reads a live run as abandoned. This is the reaper's bar, which is stricter
    than `run_stage_live` (no freshness window), because reaping a live run is not undone by a refire."""
    return run_owner_basis(repo_root, run_id) is not None


def run_holds_paths(repo_root: Path, run_id: str) -> tuple[bool, str]:
    """`(held, basis)`: whether the run still claims its stage-dirt paths.

    A terminal `halted.json` outranks `run-stage.json`; a terminal or never-started stage releases; a
    positively dead owner releases. A live or unknown owner, an unreadable stage, or any error holds:
    doubt is never dead. File reads plus one `owner_alive` judgement (a process-table read, shared inside
    `owner_liveness.process_table_batch()`)."""
    try:
        from coordinator_core import warp_live

        root = Path(repo_root)
        if warp_live.run_is_over(root, run_id):
            return False, "halted-marker"
        data = _read_stage(Path(record_homes.home_dir(str(root), "warp")) / run_id / "run-stage.json")
        if data is None:
            return True, "unreadable"
        stage = data.get("stage")
        if not isinstance(stage, str) or not stage:
            return True, "unreadable"
        if stage in _TERMINAL_STAGES:
            return False, "terminal-stage"
        if _record_terminal(root, run_id, stage) or _minted_without_fire_past_grace(root, run_id, stage, data):
            return False, "never-started"
        state, basis = _owner_state(root, run_id, data)
        if state == "dead":
            return False, "owner-dead"
        if state == "live":
            return True, basis
        return True, "owner-unknown"
    except Exception:  # noqa: BLE001 - doubt holds
        return True, "error"


def run_owner_basis(repo_root: Path, run_id: str) -> Optional[str]:
    """The basis naming why `run_owner_holds` is True for the run (`pid+birth`, `descendant`, `heartbeat`,
    `transcript-fresh`, `session`), else None. One owner judgement: the basis and
    the hold come from the same read."""
    data = _read_stage(Path(record_homes.home_dir(str(Path(repo_root)), "warp")) / run_id / "run-stage.json")
    if data is None:
        return None
    stage = data.get("stage")
    if not isinstance(stage, str) or not stage or stage in _TERMINAL_STAGES:
        return None
    if _minted_without_fire_past_grace(Path(repo_root), run_id, stage, data):
        return None
    state, basis = _owner_state(Path(repo_root), run_id, data)
    return basis if state == "live" else None


def _owner_inputs(repo_root: Path, run_id: str) -> tuple[list[dict], Optional[str]]:
    """`(pid_records, transcript_path)` for a run: the pending/running fire records naming it that carry a
    numeric pid, and the transcript the run's submission recorded. Records only; a read failure yields none."""
    from coordinator_core import warp_live
    from coordinator_core.git import call_io_scope
    from coordinator_core.ops.dispatch_emit import halted_run

    fires: list[dict] = []
    try:
        records = call_io_scope.memo("fire-records", str(repo_root), lambda: halted_run._fire_records(repo_root))
        if isinstance(records, list):
            fires = [
                r for r in records
                if r.get("state") in ("pending", "running") and type(r.get("pid")) is int
                and halted_run.fire_record_matches_run(r, run_id)
            ]
    except Exception:  # noqa: BLE001 - an unreadable registry adds no witness
        fires = []
    transcript = (warp_live._read_json(warp_live._submission_path(repo_root, run_id)) or {}).get("transcript_path")
    return fires, transcript if isinstance(transcript, str) and transcript else None


def _owner_state(repo_root: Path, run_id: str, data: dict) -> tuple[str, str]:
    """`(state, basis)`, state `live`, `dead` or `unknown`, for the owner of a non-terminal run, through `owner_alive`.

    The recorded fire pid/birth and the submission transcript are judged first; a live signal wins, then a
    positive process-gone witness (`dead`), and an unjudged owner falls back to the session registry."""
    from coordinator_core.warm.owner_liveness import owner_alive

    recorded = _recorded_owner_state(repo_root, run_id)
    if recorded is not None:
        return recorded
    session = owner_alive(session_id=data.get("session_id"))
    return session.state, session.basis


def _recorded_owner_state(repo_root: Path, run_id: str) -> Optional[tuple[str, str]]:
    """`(state, basis)` from the recorded fire pid/birth and submission transcript alone, `live` or `dead`
    on a verdict, else None. Never reads the session registry (a cold read of it costs seconds)."""
    from coordinator_core.warm.owner_liveness import owner_alive

    try:
        fires, transcript = _owner_inputs(repo_root, run_id)
        verdicts = [
            owner_alive(
                pid=f.get("pid"), pid_birth=f.get("pid_birth"), heartbeat_paths=(f.get("log_path"),),
                transcript_path=transcript,
            )
            for f in fires
        ] or [owner_alive(transcript_path=transcript)]
    except Exception:  # noqa: BLE001 - an unreadable signal is unknown, never dead
        verdicts = []
    for wanted in ("live", "dead"):
        hit = next((v for v in verdicts if v.state == wanted), None)
        if hit is not None:
            return wanted, hit.basis
    return None


def _minted_without_fire_past_grace(repo_root: Path, run_id: str, stage: str, data: dict) -> bool:
    """True when the run is still at stage `minted`, no fire is registered for it, and it was minted more than
    `warp_live.MINTED_RUNNER_GRACE_SECONDS` ago: a live owner session alone is no runner, so such a run holds
    no stage-wait slot. Minted time is the held token's `minted_at`, else the stage file's mtime. Records only;
    a read failure answers False (unknown holds)."""
    if stage != "minted" or "plan_started_at" in data:
        return False
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import run_token

    try:
        if warp_live._fire_hosts_run(repo_root, run_id):
            return False
        record = next((r for r in run_token.held_records(repo_root) if r.get("run_id") == run_id), None)
        if record is not None:
            minted_at = float(record["minted_at"])
        else:
            minted_at = (Path(record_homes.home_dir(str(repo_root), "warp")) / run_id / "run-stage.json").stat().st_mtime
        return time.time() - minted_at > warp_live.MINTED_RUNNER_GRACE_SECONDS
    except Exception:
        return False


def find_live_runs(
    repos: Optional[Mapping[str, str]] = None,
    *,
    now: Optional[datetime] = None,
    window: timedelta = FRESHNESS_WINDOW,
    require_token: bool = True,
    skip_superseded: bool = False,
) -> list[LiveRun]:
    """Return runs `run_is_live` accepts: not halted/complete, owner session live, own stage activity inside the window, run token held.

    `require_token=False` is the `run_stage_live` bar: stage, owner and freshness only.
    `skip_superseded` drops a run whose sizing has a later warp run (`_superseded`). `repos` maps
    registry key to repo root (default: the registry). Unreadable repos or records are skipped.
    Result is sorted by repo then run_id.
    """
    if repos is None:
        repos = _registered_repos()
    cutoff = (now or datetime.now(timezone.utc)) - window
    found: list[LiveRun] = []
    owner_memo: dict = {}
    seen_roots: set[str] = set()
    for key, root in repos.items():
        try:
            root_key = os.path.normcase(str(Path(root).resolve()))
            if root_key in seen_roots:
                continue
            seen_roots.add(root_key)
            records = _stage_records(Path(record_homes.home_dir(str(root), "warp")))
        except OSError:
            continue
        name = key[len("repos."):] if key.startswith("repos.") else key
        warp_starts: dict = {}
        if skip_superseded:
            for rec in records:
                m = _WARP_DIR_RE.match(rec.parent.name)
                if m:
                    warp_starts.setdefault(m["stem"], []).append((m["ts"], rec.parent.name))
        held_ids: Optional[set[str]] = None
        if require_token:
            from coordinator_core.ops.dispatch_emit import run_token

            try:
                held_ids = {
                    r["run_id"]
                    for r in run_token.held_records(Path(root))
                    if isinstance(r, dict) and isinstance(r.get("run_id"), str)
                }
            except OSError:
                held_ids = None
            except (ValueError, KeyError, TypeError):
                held_ids = set()
        for rec in records:
            if held_ids is not None and rec.parent.name not in held_ids:
                continue
            data = _read_stage(rec)
            if data is None:
                continue
            stage = _live_stage(
                data, cutoff, owner_memo, repo_root=Path(root), run_id=rec.parent.name,
                require_token=require_token, held_ids=held_ids,
            )
            if stage is None or (skip_superseded and _superseded(rec, data, warp_starts)):
                continue
            found.append(LiveRun(name, rec.parent.name, stage, str(data.get("last_activity_at") or "")))
    found.sort(key=lambda r: (r.repo, r.run_id))
    return found


@dataclass(frozen=True)
class SessionRun:
    repo: str
    run_id: str
    stage: str
    session_id: str
    basis: str


# Owner signals that show execution now.
_ACTIVE_BASES = frozenset({"pid+birth", "descendant", "heartbeat", "transcript-fresh"})


def find_session_driven_runs(
    repos: Optional[Mapping[str, str]] = None,
    *,
    now: Optional[datetime] = None,
    window: timedelta = FRESHNESS_WINDOW,
) -> list[SessionRun]:
    """Runs a Claude session drives through the Workflow tool right now, which a roll must not swap under.

    A run counts when it holds a run token (minted at emit, spent at its terminal commit), its stage is
    not terminal, no ended `halted.json` marker and no later warp run of its sizing supersedes it, and its
    owner is not shown dead: stage activity inside `window`, or an executing signal (recorded fire pid,
    heartbeat or fresh transcript) for a long stage that stamps nothing. A `halted.json` in either record
    home (`state/warp`, `scratch/warp`) ends it. The session registry is read only for a run that reaches the
    fresh-activity branch with no owner signal, and only a `host_gone` verdict excludes it. A run halted at an EM row, parked, landed or
    finished holds no token or reads terminal, so it never counts. Records only: one token listing per
    repo, then reads for the token-holding runs alone. Sorted by repo, run_id.
    """
    from coordinator_core.ops.dispatch_emit import run_token
    from coordinator_core.warm.owner_liveness import process_table_batch

    if repos is None:
        repos = _registered_repos()
    cutoff = (now or datetime.now(timezone.utc)) - window
    found: list[SessionRun] = []
    seen_roots: set[str] = set()
    with process_table_batch():
        for key, root in repos.items():
            try:
                root_key = os.path.normcase(str(Path(root).resolve()))
                if root_key in seen_roots:
                    continue
                seen_roots.add(root_key)
                held = {r["run_id"] for r in run_token.held_records(Path(root)) if isinstance(r.get("run_id"), str)}
                warp_dir = Path(record_homes.home_dir(str(root), "warp"))
            except (OSError, KeyError, TypeError, ValueError):
                continue
            name = key[len("repos."):] if key.startswith("repos.") else key
            warp_starts: Optional[dict] = None
            for run_id in sorted(held):
                if run_id != Path(run_id).name:
                    continue
                rec = warp_dir / run_id / "run-stage.json"
                data = _read_stage(rec)
                stage = data.get("stage") if data else None
                if not isinstance(stage, str) or not stage or stage in _TERMINAL_STAGES:
                    continue
                if _record_terminal(Path(root), run_id, stage) or _rearmed_unlaunched(Path(root), run_id, data):
                    continue
                if warp_starts is None:
                    warp_starts = {}
                    try:
                        with os.scandir(warp_dir) as entries:
                            names = [e.name for e in entries]
                    except OSError:
                        names = []
                    for sibling in names:
                        m = _WARP_DIR_RE.match(sibling)
                        if m:
                            warp_starts.setdefault(m["stem"], []).append((m["ts"], sibling))
                if _superseded(rec, data, warp_starts):
                    continue
                state, basis = _recorded_owner_state(Path(root), run_id) or ("unknown", "no-signal")
                ts = _parse_ts(data.get("last_activity_at"))
                if ts is not None and ts >= cutoff and state == "unknown":
                    if _owner_session_provably_dead(data.get("session_id")):
                        continue
                    basis = "fresh-activity"
                elif not (state == "live" and basis in _ACTIVE_BASES):
                    continue
                found.append(SessionRun(name, run_id, stage, str(data.get("session_id") or ""), basis))
    found.sort(key=lambda r: (r.repo, r.run_id))
    return found


def format_session_runs(runs: list[SessionRun]) -> str:
    """One clause per run: repo, run id and its owner session."""
    return "; ".join(f"{r.repo} {r.run_id} (owner session {r.session_id or 'unknown'}, {r.stage})" for r in runs)


def format_refusal(runs: list[LiveRun], held_s: float = 0.0) -> str:
    """The refusal text for a warm-pair handover held up by mid-stage runs: one line per run, id and repo."""
    lines = [
        f"  {r.repo} {r.run_id} stage={r.stage} last_activity={_with_age(r.last_activity_at)}"
        for r in runs
    ]
    return (
        f"warm handover refused: {len(runs)} run(s) mid-stage after holding {held_s:.0f}s; "
        "a staged run's next leg is an engine op, so the server is not stopped under it:\n"
        + "\n".join(lines)
    )


def _poll_runs(
    in_flight: Optional[Callable[[LiveRun], bool]],
    bound_s: Optional[float],
    poll_s: Optional[float],
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> tuple[list[LiveRun], float]:
    """Poll token-holding live runs until none remain (after the `in_flight` filter, when given) or the bound lapses."""
    bound = HOLD_BOUND_S if bound_s is None else bound_s
    poll = HOLD_POLL_S if poll_s is None else poll_s
    start = monotonic()
    while True:
        runs = find_live_runs(require_token=True, skip_superseded=True)
        if in_flight is not None:
            runs = [r for r in runs if in_flight(r)]
        held = monotonic() - start
        if not runs or held >= bound:
            return runs, held
        sleep(min(poll, max(bound - held, 0.0)))


def drain_for_handover(
    engine_root: Path,
    *,
    in_flight: Optional[Callable[[LiveRun], bool]] = None,
    bound_s: Optional[float] = None,
    poll_s: Optional[float] = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[list[LiveRun], float]:
    """Wait up to `bound_s` for the legs in flight under token-holding runs to finish; return (still in flight, seconds held).

    The caller holds `breadcrumb.hold_handover_pending(engine_root)` across drain, stop and swap, so
    the supervisor parks new ops (`supervisor._park_while_handover_pending`); this asserts the hold
    and never opens or releases it (RuntimeError when absent). A staged run between legs holds the
    token but has no leg in flight and does not block: `in_flight(run)` answers whether a leg is
    running now. `None` uses `engine_legs_in_flight(engine_root)`, which the server cannot attribute
    to one run, so any leg in flight holds every token-holding run. Empty result: the handover may
    stop the server; non-empty: the bound lapsed and the caller refuses with `format_refusal`.
    Reads only (loopback status asks); spawns nothing.
    """
    from coordinator_core.warm import breadcrumb

    if not breadcrumb.handover_pending_held(engine_root):
        raise RuntimeError("drain_for_handover requires the caller to hold breadcrumb.hold_handover_pending")
    if in_flight is None:
        in_flight = lambda _run: engine_legs_in_flight(engine_root)  # noqa: E731
    return _poll_runs(in_flight, bound_s, poll_s, sleep, monotonic)


def engine_legs_in_flight(engine_root: Path) -> bool:
    """True when the engine root's op-dispatching supervisor or front door has a request in flight.

    An unreachable-but-live server (count unknown) reads True: a stop must never race a leg it
    could not see. No recorded live server reads False.
    """
    from coordinator_core.warm import front_door, supervisor

    for count in (supervisor.in_flight_count(engine_root), front_door.in_flight_count(engine_root)):
        if count is None or count > 0:
            return True
    return False


def hold_for_mid_stage_runs(
    *,
    bound_s: Optional[float] = None,
    poll_s: Optional[float] = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[list[LiveRun], float]:
    """Wait up to `bound_s` for every registered repo's mid-stage runs (own included) to end.

    A run holds the handover only with a held run token and no later warp run of its sizing: every
    engine run mints one at emit and keeps it until its terminal commit, so a tokenless non-terminal
    stage is a halted, refired or hand-landed predecessor (2026-11-04: staged/"resumed" phantoms
    refused two publishes for their whole 30-minute freshness window).

    Returns (runs still mid-stage, seconds held): the runs empty means the handover may stop the
    server; non-empty means the bound lapsed and the caller refuses with `format_refusal`. Reads
    only; spawns nothing. Waits on every token-holding run, leg in flight or not; the publish and percolate handovers use `drain_for_handover`.
    """
    return _poll_runs(None, bound_s, poll_s, sleep, monotonic)
