"""coordinator_core.bash_guards.guard_heavy_command_admission -- PreToolUse (Bash|PowerShell)
hard-deny: a heavy command is admitted by caller identity and measured box capacity only.

What this guard is, in four points (DoE tripwire A-BOX-CAP-COUNTS-COMMANDS-NOT-AGENTS, DoE 4289b1712):
  1. It never counts dispatched agents. An idle agent costs the box nothing; a cap on agents
     throttles the fleet and leaves the box-killers running.
  2. It keys on the command's class and the calling session's process tree, both measured.
  3. Heavy: typecheck (any tsc, a second one per session included), builds, unscoped test
     tiers, any vitest run whose workers are not capped, watch modes, `pnpm -r` and other
     every-workspace runs, UE launches, reindexes.
  4. A caller's claim of need never admits. No justification, priority or "light" field is read.

An agent's plain python run (`runs_python_only`) skips every leg below: it is logged, never denied.
A command carrying a pytest argv never takes that branch: `_test_run_admission.test_run_verdict`
decides it (identity, scope, ceiling), a deny returns through `_deny_text`, an allow is logged.

Legs, in order, each denying once (no hold, sleep or retry):
  identity     the main thread, or an agent_type exactly on heavy_command_allowlist.txt that a
               workflow did not spawn (read off where the agent's own transcript lives); a
               UE build or editor launch (build-plugin.ps1, UnrealBuildTool, RunUAT, UnrealEditor,
               through any shell the launch guard reads) is refused to every dispatched agent,
               listed types included, and the main thread's class for it is never widened; a
               coordinator:executor running only one-shot `tsc --noEmit` is admitted here and
               bounded by the one-typecheck-per-session rule
  box-hold     every heavy class, scoped tests included: a live Group EM box hold set by another
               session denies; the holder is admitted; an absent, expired or malformed record admits
  ram-floor    available RAM minus the reserve of every still-unattributed lease stays at or
               above the machine-local floor; scoped test runs skip it
  session-cap  the session's live heavy descendants (heavy launch) or background-shell
               descendants (non-heavy background launch) stay under the machine-local caps

A light, foreground command stops after classification and imports nothing else. Every
threshold is machine-local config (heavy_admission.*) seeded by setup; an absent or malformed
key is untrusted and denies. No caller-supplied field (justification, priority, light flag)
is read. The COORDINATOR_ALLOW_HEAVY_* keys are operator pre-launch overrides and every bypass
is logged. The lease is written only after every leg has passed.

Spawn-free: it calls no git, and every process fact comes from in-process host reads. The
file-cache trim belongs to the group-em memory governor, which fires it at a higher available-RAM
threshold than this guard's floor; a guard-side trim on the hook path would only duplicate it.
"""

from __future__ import annotations

import os
import sys
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from coordinator_core.bash_guards._heavy_admission_contract import (
    ADVISORY_WORKER_RSS,
    GUARD_NAME,
    KEY_FREE_RAM_FLOOR_MB,
    KEY_LEASE_RESERVE_MB,
    KEY_SESSION_BACKGROUND_CAP,
    KEY_SESSION_HEAVY_CAP,
    KEY_VITEST_MAX_WORKERS,
    KEY_WORKER_RSS_CEILING_MB,
    LEG_BOX_HOLD,
    LEG_IDENTITY,
    LEG_RAM_FLOOR,
    LEG_SESSION_CAP,
    ORPHAN_CLAIM_WINDOW_S,
    OVERRIDE_KEYS,
    HeavyClass,
    LeaseRecord,
)
from coordinator_core.bash_guards._heavy_command_class import classify, runs_python_only
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

CLASS = "hard-deny"
MATCHERS = COMMAND_TOOL_NAMES
GENERATES: List[str] = []

_LOG_CMD_CHARS = 120
_SETUP_REMEDY = "The box owner runs scripts/setup.py"
_RETRY_READING = "Retry once the host reading recovers"


# --------------------------------------------------------------------------- seams
# Module-level so tests substitute each reader without touching the host.

def _read_config() -> Mapping[str, Any]:
    from coordinator_core import machine_resolver

    return machine_resolver.merged_flat_registry()


_UNRESOLVED_RUN = "unresolved"


def _logged_run(payload: Mapping[str, Any]) -> Optional[str]:
    """The workflow run a logged verifier call belongs to, or None. A subagent's payload names its
    parent session's transcript, so the run is found the way the identity leg finds it, not by
    parsing the path alone. Only verifier rows are resolved: they are what the flip gate counts,
    and an unlisted caller never pays for the lookup."""
    if not payload.get("agent_id") or payload.get("agent_type") not in _VERIFIER_TYPES:
        return None
    return next(iter(_workflow_runs_of(payload)), None)


def _workflow_runs_of(payload: Mapping[str, Any]) -> List[str]:
    """The workflow run that spawned this subagent: [] for an Agent-tool dispatch, [run_id] for a
    workflow spawn, [_UNRESOLVED_RUN] when its transcript is in neither place (fails closed).

    The harness keeps an Agent-tool dispatch's transcript at
    <session>/subagents/agent-<id>.jsonl and a workflow agent's at
    <session>/subagents/workflows/<run_id>/agent-<id>.jsonl, so this is a per-agent fact that a
    finished run cannot leave stale. Direct stats plus one listing of the session's few run dirs.
    """
    transcript = payload.get("transcript_path")
    agent_id = payload.get("agent_id")
    if not isinstance(transcript, str) or not transcript or not isinstance(agent_id, str):
        return [_UNRESOLVED_RUN]
    if not agent_id or any(c in agent_id for c in ("/", "\\", "\0")) or ".." in agent_id:
        return [_UNRESOLVED_RUN]
    parts = transcript.replace("\\", "/").split("/")
    if "subagents" in parts:
        below = parts[parts.index("subagents") + 1:]
        if below[:1] == ["workflows"] and len(below) > 1:
            return [below[1]]
        return []
    stem = os.path.splitext(os.path.basename(transcript))[0]
    subagents = os.path.join(os.path.dirname(transcript), stem, "subagents")
    name = "agent-%s.jsonl" % agent_id
    if os.path.isfile(os.path.join(subagents, name)):
        return []
    workflows = os.path.join(subagents, "workflows")
    try:
        runs = os.listdir(workflows)
    except OSError:
        runs = []
    hits = [r for r in runs if os.path.isfile(os.path.join(workflows, r, name))]
    return hits or [_UNRESOLVED_RUN]


def _primitives():
    from coordinator_core.bash_guards._host_probe import HostPrimitives

    return HostPrimitives


def _read_available():
    from coordinator_core.bash_guards._host_probe import read_available_mb

    return read_available_mb()


def _working_set_mb(pid: int) -> Optional[int]:
    from coordinator_core.bash_guards._host_probe import working_set_mb

    return working_set_mb(pid)


def _deny_log_path() -> Path:
    from coordinator_core._settings_home import settings_home

    return settings_home() / "heavy-admission" / "would-deny.jsonl"


MAX_DENY_LOG_BYTES = 1_000_000
_DENY_LOG_LOCK_TIMEOUT = 0.05


def _append_log(record: Dict[str, Any]) -> None:
    """Append a JSON line and retain one rotated generation."""
    import json
    from coordinator_core.locked_write import LockTimeout, held_lock

    try:
        path = _deny_log_path()
        line = json.dumps(record, sort_keys=True) + "\n"
        path.parent.mkdir(parents=True, exist_ok=True)
        with held_lock(path, timeout=_DENY_LOG_LOCK_TIMEOUT, holder_label="heavy-admission-log"):
            try:
                size = path.stat().st_size
            except FileNotFoundError:
                size = 0
            if size and size + len(line.encode("utf-8")) > MAX_DENY_LOG_BYTES:
                path.replace(path.with_name(path.name + ".1"))
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
    except (OSError, TypeError, ValueError, LockTimeout) as exc:
        print("%s: failed to write would-deny log: %s" % (GUARD_NAME, exc), file=sys.stderr)


# --------------------------------------------------------------------------- helpers

def _positive_int(config: Mapping[str, Any], key: str) -> Optional[int]:
    raw = config.get(key)
    if isinstance(raw, bool):
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _bypassed(leg: str, payload: Dict[str, Any], command: str) -> bool:
    """True when the operator's pre-launch key for `leg` is set; the bypass is logged."""
    from coordinator_core.bash_guards._rewrite_support import _override

    key = OVERRIDE_KEYS[leg]
    if not _override(key, payload=payload):
        return False
    _log_bypass(leg, key, payload, command)
    return True


def _find_git_root(cwd: Any) -> Optional[str]:
    if not isinstance(cwd, str) or not cwd:
        return None
    cur = os.path.abspath(cwd)
    while True:
        if os.path.exists(os.path.join(cur, ".git")):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _log_bypass(leg: str, key: str, payload: Dict[str, Any], command: str) -> None:
    """Append one audit line to the session's overrides.log; a failed write is reported, never raised."""
    try:
        from coordinator_core.bash_guards._override_log_path import _override_log_path

        session_id = payload.get("session_id")
        sid = session_id if isinstance(session_id, str) and session_id else None
        git_root = _find_git_root(payload.get("cwd") or os.getcwd())
        if git_root is None:
            return
        path = _override_log_path(git_root, sid)
        if path is None:
            return
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(
                "%s | %s | %s | %s | %s\n"
                % (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    sid or "no-session",
                    key,
                    leg,
                    command[:_LOG_CMD_CHARS].replace("\n", " "),
                )
            )
    except OSError as exc:
        print("%s: failed to write override audit log: %s" % (GUARD_NAME, exc), file=sys.stderr)


def _deny_text(leg: str, fact: str, *members: Any, legacy: str, blocked: bool = True) -> Any:
    from coordinator_core._hook_envelope import _stamp
    from coordinator_core.bash_guards._rewrite_support import _deny_record

    head = "BLOCKED " if blocked else ""
    return _deny_record(
        GUARD_NAME,
        "%s%s (%s leg): %s." % (head, GUARD_NAME, leg, fact),
        members,
        em_text=_stamp("%s%s (%s leg): %s. %s." % (head, GUARD_NAME, leg, fact, legacy)),
    )


def _retry(template: str, what_to_adapt: str = "the timing") -> Any:
    from coordinator_core.guard_messages.alternative_record import AdaptableOffer

    return AdaptableOffer(template=template, what_to_adapt=what_to_adapt)


def _route(report_what: str, authorize_what: str) -> Any:
    from coordinator_core.guard_messages.alternative_record import EscalationRoute

    return EscalationRoute(report_what=report_what, authorize_what=authorize_what)


def _setup_route() -> Any:
    return _route("the unconfigured heavy_admission keys", "the box owner running scripts/setup.py")


def _payload_pid(payload: Mapping[str, Any]) -> Optional[int]:
    raw = payload.get("pid")
    if isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _env_pid() -> Optional[int]:
    """CLAUDE_PID: the warm server binds the door's own pid here for the length of one request
    (warm/entry_seam._environ_identity_borrow) and pops it when the door sent none; a cold hook
    process inherits the harness's. Either one's ancestry reaches the session's claude."""
    raw = os.environ.get("CLAUDE_PID", "")
    return int(raw) if raw.isdigit() else None


def _pid_and_source(payload: Mapping[str, Any]) -> Tuple[int, str]:
    pid = _payload_pid(payload)
    if pid is not None:
        return pid, "payload"
    pid = _env_pid()
    if pid is not None:
        return pid, "caller-env"
    # TRAP: in the warm server this is the server itself, which no session owns; it anchors
    # nothing, so the session-cap leg skips and logs instead of denying.
    return os.getpid(), "guard-process"


def _caller_pid(payload: Mapping[str, Any]) -> int:
    return _pid_and_source(payload)[0]


def _record(
    payload: Mapping[str, Any],
    command: str,
    cls,
    kind: str,
    reason: str,
    anchor=None,
    census=None,
) -> Dict[str, Any]:
    """The would-deny log line. pid_source and the census names are what the morning review
    needs to tell a real deny from a mis-anchored or MCP-inflated one."""
    return {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "kind": kind,
        "reason": reason,
        "command": command[:_LOG_CMD_CHARS].replace("\n", " "),
        "heavy_class": cls.heavy_class.value if cls.heavy_class is not None else None,
        "scoped": cls.scoped,
        "background": cls.background,
        "session_id": payload.get("session_id"),
        "agent_id": payload.get("agent_id"),
        "agent_type": payload.get("agent_type"),
        "workflow_run": _logged_run(payload),
        "cwd": payload.get("cwd"),
        "caller_pid": _caller_pid(payload),
        "pid_source": _pid_and_source(payload)[1],
        "anchor_pid": anchor.pid if anchor is not None else None,
        "census_heavy": sorted(r.name for r in census.heavy) if census is not None else None,
        "census_shells": len(census.shells) if census is not None else None,
    }


def _deny_reason(record: Any) -> str:
    return record.em_text or record.summary


def _flag_runaway_workers(config, payload, command, cls, anchor, census, rows) -> None:
    """Advisory only: log each heavy command whose whole process tree holds more than the ceiling.

    `rows` is the one process-table snapshot the session-cap leg took; each pid is read once
    across all trees, and an unreadable member is counted in the reason, never summed as 0.
    """
    ceiling = _positive_int(config, KEY_WORKER_RSS_CEILING_MB)
    if ceiling is None or census is None or not rows:
        return
    from coordinator_core.bash_guards import _session_census as census_mod

    anchor_pid = anchor.pid if anchor is not None else None
    children = census_mod._children(rows)
    seen: set = set()
    for root in census_mod.heavy_roots(census.heavy, rows, anchor_pid):
        total = members = unreadable = 0
        for member in census_mod._subtree(root, children):
            if member.pid in seen:
                continue
            seen.add(member.pid)
            mb = _working_set_mb(member.pid)
            if mb is None:
                unreadable += 1
                continue
            members += 1
            total += mb
        if total > ceiling:
            _append_log(
                _record(
                    payload, command, cls, ADVISORY_WORKER_RSS,
                    "root pid %d (%s) tree of %d processes holds %d MB, ceiling %d MB; %d unreadable"
                    % (root.pid, root.name, members, total, ceiling, unreadable),
                    anchor, census,
                )
            )


# --------------------------------------------------------------------------- legs

_EXECUTOR_TYPE = "coordinator:executor"
ADMITTED_VERIFIER = "admitted-verifier"
# Group EM ruling 2026-10-10: an execute run's own test phase and terminal judge verify inside
# the workflow; they get test-tier and typecheck only, never builds, UE, watch modes or an
# uncapped vitest/jest. Being inside a workflow run admits nothing by itself.
_VERIFIER_TYPES = frozenset({"coordinator:test-runner", "coordinator:exit-criterion-judge"})


def _identity_leg(payload: Dict[str, Any], command: str, heavy_name: str, cls) -> Any:
    from coordinator_core.bash_guards._heavy_identity import identity_verdict, load_allowlist

    allowlist = load_allowlist()
    listed = bool(payload.get("agent_id")) and payload.get("agent_type") in allowlist
    if payload.get("agent_id") and cls.heavy_class is HeavyClass.UE:
        # A UE build or editor run is a Group EM slot leg: no listed type is admitted to it.
        return _deny_text(
            LEG_IDENTITY,
            "%s: a dispatched agent never launches an Unreal build or editor" % heavy_name,
            _route("the run as a needs_slot leg", "the Group EM launching it in the slot"),
            legacy="The Group EM runs it in the slot",
        )
    verdict = identity_verdict(
        payload,
        allowlist=allowlist,
        workflow_runs=_workflow_runs_of(payload) if listed else (),
    )
    if verdict.allowed:
        return None
    # Group EM ruling 2026-10-10: an executor verifies its own chunk with `tsc --noEmit`; the
    # session-cap leg's one-typecheck rule still bounds it.
    if payload.get("agent_type") == _EXECUTOR_TYPE and payload.get("agent_id") and cls.noemit_tsc:
        return None
    verifier = payload.get("agent_type") in _VERIFIER_TYPES or (
        payload.get("agent_type") == _EXECUTOR_TYPE and cls.heavy_class is HeavyClass.TEST_TIER
    )
    if verifier and payload.get("agent_id") and cls.bounded_verify:
        # Logged so a run's verifier traffic is attributable: a clean run shows admits, not silence.
        _append_log(_record(payload, command, cls, ADMITTED_VERIFIER, verdict.reason))
        return None
    return _deny_text(
        LEG_IDENTITY,
        "%s: %s" % (heavy_name, verdict.reason),
        _route("the heavy command", "the EM or coordinator:test-runner running it"),
        legacy="The EM or coordinator:test-runner runs it",
    )


def _read_box_hold():
    from coordinator_core.group_em import box_hold

    return box_hold.read_hold()


PYTHON_ADMITTED = "python-admitted"

def _python_admitted(payload: Mapping[str, Any], command: str, cls, reason: str = "python run admitted") -> Any:
    """An agent's plain python run is never denied: it is logged. Memory admission for it is the
    START/END protocol's."""
    _append_log(_record(payload, command, cls, PYTHON_ADMITTED, reason))
    return None


def _pytest_argvs(command: str) -> List[List[str]]:
    """Every argv in `command` that runs pytest as its command; empty when none or unparseable."""
    from coordinator_core.bash_guards._heavy_command_class import _flat_argvs, _pytest_args

    try:
        return [a for a in _flat_argvs(command) if _pytest_args(a) is not None]
    except Exception as exc:  # noqa: BLE001 -- an unparseable command admits, and says so
        print("test-run-admission advisory: command unparseable (%s)" % type(exc).__name__, file=sys.stderr)
        return []


def _test_run_envelope(verdict) -> Any:
    return _deny_text(
        verdict.leg,
        verdict.fact,
        _route("the test run", verdict.remedy),
        legacy="Alternative: %s" % verdict.remedy,
    )


def _is_workflow_agent(payload: Mapping[str, Any]) -> bool:
    return bool(payload.get("agent_id")) and bool(_workflow_runs_of(payload))


def _box_hold_leg(payload: Mapping[str, Any]) -> Any:
    try:
        hold = _read_box_hold()
    except Exception as exc:
        # A workflow-spawned agent that cannot read the grant record stops; it never proceeds uncapped.
        if not _is_workflow_agent(payload):
            raise
        return _deny_text(
            LEG_BOX_HOLD,
            "the box-hold record is unreadable (%s)" % type(exc).__name__,
            _retry("retry the command", "the timing, once the record is readable"),
            _route("the command as an owed gate (gate-blocker: guard-denied)", "running it once the record reads"),
            legacy="Report the command as an owed gate (gate-blocker: guard-denied) and continue",
        )
    if hold is None or hold.set_by_session == payload.get("session_id"):
        return None
    expires = time.strftime("%H:%M:%SZ", time.gmtime(hold.expires_at))
    return _deny_text(
        LEG_BOX_HOLD,
        "the box is held by %s until %s: %s" % (hold.set_by_session, expires, hold.reason),
        _retry("wait for expiry or the holder's clear"),
        _route(
            "the command as an owed gate (gate-blocker: guard-denied), inside a workflow row "
            "or terminal test",
            "running it once the hold clears",
        ),
        legacy="Wait for expiry or the holder's clear; inside a workflow row or terminal test, "
        "report the command as an owed gate (gate-blocker: guard-denied) and continue",
    )


def _requester_session(payload: Mapping[str, Any], primitives) -> Optional[Tuple[int, int]]:
    """(pid, ctime) of the requesting session's anchor, or None when it cannot be resolved."""
    from coordinator_core.bash_guards import _session_census as census_mod

    rows = primitives.snapshot()
    if rows is None:
        return None
    anchor = census_mod.resolve_anchor({"pid": _caller_pid(payload)}, primitives, snapshot=rows)
    return (anchor.pid, anchor.ctime) if anchor is not None else None


def _ram_leg(config: Mapping[str, Any], primitives, payload: Mapping[str, Any]) -> Any:
    from coordinator_core.bash_guards import _heavy_lease_store as leases

    floor = _positive_int(config, KEY_FREE_RAM_FLOOR_MB)
    reserve = _positive_int(config, KEY_LEASE_RESERVE_MB)
    if floor is None or reserve is None:
        return _deny_text(
            LEG_RAM_FLOOR,
            "heavy_admission RAM keys unconfigured",
            _setup_route(),
            legacy=_SETUP_REMEDY,
        )
    reading = _read_available()
    if not reading.trusted or reading.avail_mb is None:
        return _deny_text(
            LEG_RAM_FLOOR,
            "available RAM is unreadable or untrusted (%s)" % reading.source,
            _retry("retry the command", "the timing, once the host reading recovers"),
            legacy=_RETRY_READING,
        )
    leases.reap(primitives)
    reserved = leases.unattributed_count() * reserve
    effective = reading.avail_mb - reserved
    if effective >= floor:
        return None
    if reading.avail_mb >= floor:
        # Unattributed lease reservations are a scheduling hint; raw available memory decides.
        _append_log({
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "kind": "ram-floor-advisory",
            "reason": "%d MB available clears floor %d MB; %d MB reserved by unattributed leases"
            % (reading.avail_mb, floor, reserved),
            "session_id": payload.get("session_id"),
            "agent_type": payload.get("agent_type"),
        })
        return None
    own = _requester_session(payload, primitives)
    if own is not None:
        _release_finished_own(own, primitives)
        reserved = leases.unattributed_count(exclude_session=own) * reserve
        if reading.avail_mb - reserved >= floor:
            return None
    held = leases.holders()
    return _deny_text(
        LEG_RAM_FLOOR,
        "%d MB available, %d MB reserved by unattributed leases, floor %d MB; holders: %s"
        % (reading.avail_mb, reserved, floor, "; ".join(held) if held else "none"),
        _retry("wait for a holder to finish, then retry"),
        legacy="Wait for a holder to finish, then retry",
        blocked=False,
    )


def _release_finished_own(own: Tuple[int, int], primitives) -> None:
    """Free the requesting session's leases whose command has exited, before the RAM leg denies."""
    from coordinator_core.bash_guards import _heavy_lease_store as leases
    from coordinator_core.bash_guards import _session_census as census_mod

    rows = primitives.snapshot()
    if rows is None:
        return
    leases.release_finished(own[0], own[1], rows, census_mod.orphan_trees(rows, 0))


def _chain_pids(by_pid: Mapping[int, Any], start: int, anchor_pid: int) -> set:
    """The caller's own wrapper chain, caller pid up to the session anchor."""
    chain = set()
    node = by_pid.get(start)
    while node is not None and node.pid != anchor_pid and node.pid not in chain:
        chain.add(node.pid)
        node = by_pid.get(node.ppid)
    return chain


def _second_typecheck(anchor, primitives) -> List[int]:
    """Holder pids of the session's live, attributed typecheck leases."""
    from coordinator_core.bash_guards import _heavy_lease_store as leases

    leases.reap(primitives)
    return [
        r.holder_pid
        for r in leases.live_leases()
        if r.heavy_class == HeavyClass.TYPECHECK.value
        and r.session_pid == anchor.pid
        and r.session_ctime == anchor.ctime
        and (r.holder_pid, r.holder_ctime) != (r.session_pid, r.session_ctime)
    ]


def _cap_leg(
    config: Mapping[str, Any],
    payload: Dict[str, Any],
    primitives,
    *,
    heavy: bool,
    background: bool,
    typecheck: bool = False,
    snapshot_out: Optional[List[Any]] = None,
    warn_out: Optional[List[str]] = None,
) -> Tuple[Optional[Any], Optional[Any], Optional[Any], int]:
    """Returns (deny_record_or_None, anchor_or_None, census_or_None, launch_ctime).
    The background-shell cap never denies: it appends an advisory to `warn_out`. Only live shells
    that are direct children of this session's anchor are counted.
    The one process-table snapshot is appended to `snapshot_out` for the worker-RSS advisory."""
    from coordinator_core.bash_guards import _session_census as census_mod

    # A heavy launch is gated by the heavy-command cap and the memory admit; the shell count
    # applies only to a non-heavy background launch.
    background = background and not heavy
    heavy_cap = _positive_int(config, KEY_SESSION_HEAVY_CAP)
    bg_cap = _positive_int(config, KEY_SESSION_BACKGROUND_CAP)
    if (heavy and heavy_cap is None) or (background and bg_cap is None):
        return (
            _deny_text(
                LEG_SESSION_CAP,
                "heavy_admission session cap unconfigured",
                _setup_route(),
                legacy=_SETUP_REMEDY,
            ),
            None,
            None,
            0,
        )
    rows = primitives.snapshot()
    if rows is None:
        return (
            _deny_text(
                LEG_SESSION_CAP,
                "the process table is unreadable",
                _retry("retry the command", "the timing, once the host reading recovers"),
                legacy=_RETRY_READING,
            ),
            None,
            None,
            0,
        )
    if snapshot_out is not None:
        snapshot_out.append(rows)
    caller, source = _pid_and_source(payload)
    if source == "guard-process":
        # invariant: no caller identity reached the guard, so no session can be charged; an
        # identity-plumbing gap never denies the session's work (check() logs it).
        return None, None, None, 0
    anchor = census_mod.resolve_anchor({"pid": caller}, primitives, snapshot=rows)
    if anchor is None and not heavy:
        return None, None, None, 0
    if anchor is None:
        return (
            _deny_text(
                LEG_SESSION_CAP,
                "no session anchor found above pid %d" % caller,
                _retry("launch from inside a Claude, Codex, Grok, Muse, or Vibe session", "the launching session"),
                legacy="Launch from inside a Claude, Codex, Grok, Muse, or Vibe session",
            ),
            None,
            None,
            0,
        )
    by_pid = {r.pid: r for r in rows}
    chain = _chain_pids(by_pid, caller, anchor.pid)
    launch = by_pid[caller].ctime if caller in by_pid else 0
    census = census_mod.session_census(anchor, primitives, snapshot=rows, exclude_pids=chain)
    if census is not None:
        census = _fold_claimed(census, rows, anchor, chain)
    if census is None:
        return (
            _deny_text(
                LEG_SESSION_CAP,
                "the process table is unreadable",
                _retry("retry the command", "the timing, once the host reading recovers"),
                legacy=_RETRY_READING,
            ),
            None,
            None,
            0,
        )
    _attribute_open(census, rows, anchor)
    running = _second_typecheck(anchor, primitives) if typecheck else []
    if running:
        return (
            _deny_text(
                LEG_SESSION_CAP,
                "session already runs a typecheck: pids %s" % ", ".join(str(p) for p in running),
                _retry("wait for it to finish"),
                legacy="Wait for it to finish",
            ),
            anchor,
            census,
            launch,
        )
    commands = (
        census_mod.live_heavy_commands(census_mod.heavy_roots(census.heavy, rows, anchor.pid), primitives)
        if heavy
        else ()
    )
    if heavy and len(commands) >= heavy_cap and warn_out is not None:
        pids = ", ".join(str(r.pid) for r in commands)
        warn_out.append(
            "Advisory: this session holds %d live heavy commands (cap %d): pids %s. "
            "Let one finish if the box feels loaded." % (len(commands), heavy_cap, pids)
        )
    # The snapshot can carry shells that exited after it was taken; revalidate only on the
    # would-deny path so an admit costs nothing extra.
    live_shells = (
        [r for r in census.shells if primitives.alive(r.pid, r.ctime)]
        if background and len(census.shells) >= bg_cap
        else ()
    )
    if background and len(live_shells) >= bg_cap and warn_out is not None:
        pids = ", ".join(str(r.pid) for r in live_shells)
        warn_out.append(
            "Advisory: this session holds %d live background shells (cap %d): pids %s. "
            "Stop an idle shell if the box feels loaded." % (len(live_shells), bg_cap, pids)
        )
    return None, anchor, census, launch


def _shell_cap_warning(text: str) -> Any:
    """An advisory record: the dispatcher crash-denies a raw dict from an unpinned guard."""
    from coordinator_core.guard_messages.alternative_record import AlternativeRecord

    return AlternativeRecord(
        verdict_kind="advisory",
        guard_name=GUARD_NAME,
        summary=text,
        members=(_retry("TaskStop on an idle background shell", "which shell to stop"),),
    )


# Executable stems among argv[0..1] of a tree's lead process that mark it as the launch of a
# lease's class; a class absent here accepts any tree (nothing to verify against). An unreadable
# command line is not ours: a foreign pid is never claimed on no evidence.
_CLASS_TOKENS = {
    "typecheck": ("tsc", "typecheck"),
    "build": ("build", "next", "vite", "cargo", "rustc", "dotnet", "pnpm", "npm", "make"),
    "test_tier": ("pytest", "vitest", "jest", "test"),
    "reindex": ("index",),
}


def _tree_fits_lease(tree, lease) -> bool:
    """False when the tree's lead command line names nothing of the lease's class: a foreign
    session's detached job that merely started inside the claim window is not this lease's command."""
    from coordinator_core.bash_guards import _session_census as census_mod

    tokens = _CLASS_TOKENS.get(lease.heavy_class)
    if tokens is None:
        return True
    lead = min(tree.heavy, key=lambda p: p.ctime)
    line = census_mod.command_line(lead.pid)
    if not line:
        return False
    exe, arg, *_ = [*line.replace('"', " ").replace("'", " ").split(), "", ""]
    return any(_argv_stem(w) in tokens for w in (exe, arg))


def _argv_stem(arg: str) -> str:
    """Lowercased basename of one argv word without its extension: `C:/x/pnpm.cjs` -> `pnpm`."""
    base = arg.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base.rsplit(".", 1)[0] if "." in base else base


def _fold_claimed(census, rows, anchor, chain):
    """census with the session's claimed orphan commands added to heavy.

    Open leases first claim the orphan trees created after their launch marks; then every tree
    a lease of this session holds counts once.
    """
    from dataclasses import replace

    from coordinator_core.bash_guards import _heavy_lease_store as leases
    from coordinator_core.bash_guards import _session_census as census_mod
    from coordinator_core.bash_guards._host_probe import ctime_units_per_second

    since = leases.oldest_open_launch()
    if since is not None:
        trees = census_mod.orphan_trees(rows, since)
        if trees:
            leases.claim_orphans(
                trees, ORPHAN_CLAIM_WINDOW_S * ctime_units_per_second(), accepts=_tree_fits_lease
            )
    session = (anchor.pid, anchor.ctime)
    roots = {
        (r.holder_pid, r.holder_ctime)
        for r in leases.live_leases()
        if (r.session_pid, r.session_ctime) == session and (r.holder_pid, r.holder_ctime) != session
    }
    have = {r.pid for r in census.heavy}
    extra = [r for r in census_mod.claimed_heavy(rows, roots) if r.pid not in have and r.pid not in chain]
    return replace(census, heavy=tuple(census.heavy) + tuple(extra)) if extra else census


def _attribute_open(census, rows, anchor) -> None:
    """Bind the session's open leases to the command trees they launched, before any count reads
    them, so a running typecheck is seen by the one-typecheck rule."""
    from coordinator_core.bash_guards import _heavy_lease_store as leases
    from coordinator_core.bash_guards import _session_census as census_mod

    if census.heavy:
        roots = census_mod.heavy_roots(census.heavy, rows, anchor.pid)
        leases.attribute(anchor.pid, anchor.ctime, census_mod.command_trees(roots, rows))


def _write_lease(heavy_name: str, anchor, launch_ctime: int = 0) -> None:
    from coordinator_core.bash_guards import _heavy_lease_store as leases

    leases.write_lease(
        LeaseRecord(
            holder_pid=anchor.pid,
            holder_ctime=anchor.ctime,
            session_pid=anchor.pid,
            session_ctime=anchor.ctime,
            heavy_class=heavy_name,
            admitted_at=time.time(),
            launch_ctime=launch_ctime,
        )
    )


def release_session_leases(payload: Mapping[str, Any], holder_pid: Optional[int] = None) -> int:
    """Release verb: delete the calling session's heavy leases (only holder_pid's when given) and
    return the count; 0 when the session anchor cannot be resolved. Other sessions' leases stay."""
    from coordinator_core.bash_guards import _heavy_lease_store as leases
    from coordinator_core.bash_guards import _session_census as census_mod

    primitives = _primitives()
    rows = primitives.snapshot()
    if rows is None:
        return 0
    anchor = census_mod.resolve_anchor({"pid": _caller_pid(payload)}, primitives, snapshot=rows)
    if anchor is None:
        return 0
    return leases.release(anchor.pid, anchor.ctime, holder_pid)


# --------------------------------------------------------------------------- entry

def check(
    payload: Dict[str, Any],
    resolve_wiki_citation: Optional[Callable[[str], str]] = None,
) -> Any:
    """None (allow) or the hard-deny record. Every deny, and every crash, is appended to the
    would-deny log whatever the guard's level. `resolve_wiki_citation` is accepted for the
    chain's call signature and unused."""
    del resolve_wiki_citation
    if not isinstance(payload, dict) or payload.get("tool_name") not in MATCHERS:
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str) or not command.strip():
        return None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    dispatched = bool(payload.get("agent_id"))
    cls = classify(command, tool_input, cwd, dispatched=dispatched)
    if cls.heavy_class is None and not cls.background and not cls.scoped:
        return None

    config = None
    # Any heavy command naming vitest re-classifies with the cap: a capped scoped vitest segment
    # beside a `tsc --noEmit` must not hold the executor carve-out shut.
    if cls.heavy_class is not None and ("vitest" in command.lower() or "jest" in command.lower()):
        config = _read_config()
        cls = classify(command, tool_input, cwd, _positive_int(config, KEY_VITEST_MAX_WORKERS), dispatched=dispatched)
        if cls.heavy_class is None and not cls.background and not cls.scoped:
            return None

    try:
        return _admit(payload, command, cls, config)
    except Exception as exc:
        _append_log(_record(payload, command, cls, "crash", "%s: %s" % (type(exc).__name__, exc)))
        raise


def _admit(payload: Dict[str, Any], command: str, cls, config) -> Any:
    heavy = cls.heavy_class is not None
    heavy_name = cls.heavy_class.value if heavy else "background"

    snapshot: List[Any] = []

    def denied(leg: str, envelope, anchor=None, census=None):
        _append_log(_record(payload, command, cls, leg, _deny_reason(envelope), anchor, census))
        if census is not None:
            _flag_runaway_workers(config, payload, command, cls, anchor, census, snapshot[0] if snapshot else ())
        return envelope

    if payload.get("agent_id"):
        pytest_argvs = _pytest_argvs(command)
        if pytest_argvs:
            from coordinator_core.bash_guards._test_run_admission import test_run_verdict

            verdict = test_run_verdict(payload, pytest_argvs, payload.get("cwd") or os.getcwd(), is_subagent=True)
            if not verdict.allowed:
                return denied(verdict.leg, _test_run_envelope(verdict))
            if runs_python_only(command, payload.get("tool_input"), payload.get("cwd")):
                return _python_admitted(payload, command, cls, "test run admitted")
        elif runs_python_only(command, payload.get("tool_input"), payload.get("cwd")):
            return _python_admitted(payload, command, cls)

    if heavy and not _bypassed(LEG_IDENTITY, payload, command):
        envelope = _identity_leg(payload, command, heavy_name, cls)
        if envelope is not None:
            return denied(LEG_IDENTITY, envelope)

    if (heavy or cls.scoped) and not _bypassed(LEG_BOX_HOLD, payload, command):
        envelope = _box_hold_leg(payload)
        if envelope is not None:
            return denied(LEG_BOX_HOLD, envelope)
    if not heavy and cls.scoped and not cls.background:
        return None

    if config is None:
        config = _read_config()
    primitives = _primitives()

    if heavy and not _bypassed(LEG_RAM_FLOOR, payload, command):
        envelope = _ram_leg(config, primitives, payload)
        if envelope is not None:
            return denied(LEG_RAM_FLOOR, envelope)

    anchor = census = None
    launch = 0
    warnings: List[str] = []
    if not _bypassed(LEG_SESSION_CAP, payload, command):
        envelope, anchor, census, launch = _cap_leg(
            config, payload, primitives, heavy=heavy, background=cls.background,
            typecheck=cls.heavy_class is HeavyClass.TYPECHECK, snapshot_out=snapshot,
            warn_out=warnings,
        )
        if envelope is not None:
            return denied(LEG_SESSION_CAP, envelope, anchor, census)
        if anchor is None and _pid_and_source(payload)[1] == "guard-process":
            _append_log(_record(payload, command, cls, "session-cap-unattributed",
                                "session cap unchecked: no caller pid reached the guard"))

    if heavy and snapshot:
        _flag_runaway_workers(config, payload, command, cls, anchor, census, snapshot[0])
    if heavy and anchor is not None:
        _write_lease(heavy_name, anchor, launch)
    if warnings:
        _append_log(_record(payload, command, cls, "session-cap-warn", warnings[0], anchor, census))
        return _shell_cap_warning(warnings[0])
    return None
