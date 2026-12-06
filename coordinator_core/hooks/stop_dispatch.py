"""
coordinator_core.hooks.stop_dispatch — Stop-event fan-in, ten folded legs plus two producers (legs numbered below).

Purpose: warm-engine composition for coordinator-content-repo's `stop-dispatch.py`, the
single `Stop` hooks.json registration that currently pays one interpreter
start (measured 53.1ms of process time, see the plan's own § Problem) to run
its fan-in of folded scripts every Stop, fleet-wide. This module is the
engine-side op that registration can eventually point at (per this plan's
own exit criterion — the `type`/`url` edit itself is DoE's, not ours).

`stop-dispatch.py`'s own `REGISTRY` carries nine `StopGuard` entries; all
but the retired Kira verdict guard are composed. A further leg, `guard_terminal_review`, is
composed here ahead of DoE's own registration
(docs/plans/2026-09-26-terminal-review-gate-mechanical.md, chunk C2) — its
DoE-side `StopGuard` row lands separately (that plan's chunk C3). Disposition
per leg:

  1. `runtime_tripwire_em_check` — CONSUMED, not re-derived. C6 already
     built `hooks.runtime_tripwire_em_check` (`coordinator_core/hooks/
     runtime_tripwire_em_check.py`) for the PostToolUse(Agent) registration.
     Its handler body is NOT event-gated for the three legs it ported
     (subagent-detect, push-failure check, hooks.json-staleness check) — see
     that module's own "COVERAGE ESTABLISHED FIRST" docstring section — so
     the exact same handler is correct for the Stop leg too, matching
     `stop-dispatch.py`'s own `_pre_em_check` reusing the identical script.
     Called here via `_handler({"payload": payload})`, mirroring the
     in-process composition pattern that module's own docstring already
     uses for `git.push_failure_verdict`.

  2. `watchdog_undischarged_next_move` — CONSUMED, not re-derived. C4's
     `hooks.watchdog_undischarged_next_move` already dispatches on payload
     shape: a truthy `tool_name` routes to the PostToolUse(Skill|Agent) leg,
     a payload carrying `transcript_path` (a Stop payload's own shape, no
     `tool_name`) routes to `_handle_stop` — the Stop leg is already built.
     Called here via the same `_handler({"payload": payload})` shape.

  3. `guard_manufactured_blocker` — COMPOSED by importing its `_handler`
     (`coordinator_core/hooks/guard_manufactured_blocker.py`), placed after
     `watchdog_undischarged_next_move` as DoE's REGISTRY places it. Its deny
     folds into the aggregate deny; its per-session
     fired marker bounds a replayed Stop payload to one deny. A guard that
     cannot run allows and says so (DR-402).

  5. `stop_em_report_altitude` — COMPOSED via a thin `@register_op` wrapper.
     `coordinator_core/hooks/em_report_altitude.py` already carries the
     full detector logic behind a bare `op(payload) -> dict | None`
     function; its own docstring states plainly it carries no `@register_op`
     handler because Stop events are not routed through the IPC daemon path
     for its ORIGINAL (DoE stdin/stderr shim) transport. That module is
     outside this chunk's `writes:` scope, so the registration wrapper lives
     HERE instead of inside it — `_stop_em_report_altitude_handler` below
     imports and calls `em_report_altitude.op` unchanged.

  6. `nudge_harness_directive_dispatch` — same shape as (5): library `op()`
     exists, no handler, module out of this chunk's `writes:` scope. Wrapped
     here as `hooks.nudge_harness_directive_dispatch`.

  7. `nudge_unrouted_sizing` — same shape as (5)/(6). Wrapped here as
     `hooks.nudge_unrouted_sizing`.

  8. `receiver_state_sensor` — CONSUMED. Already a registered op
     (`hooks.receiver_state_sensor`, `coordinator_core/hooks/
     receiver_state_sensor.py`). The source script's own comment names it a
     PRODUCER: always exits 0 with empty stdout, so it cannot change this
     fan-in's aggregate verdict — composed for its write side-effect only,
     its return value is not folded into the aggregate.

  10. `group_em_park_spool` — COMPOSED last, after `receiver_state_sensor`
     (it reads the state that sensor writes). A PRODUCER like leg 8: its
     return value is not folded.

  9. `guard_terminal_review` — COMPOSED, its own registered op
     (`hooks.guard_terminal_review`, `coordinator_core/hooks/
     guard_terminal_review.py`). Refuses the EM's own Stop when this
     session's code-diff commits are not covered by a reviewer receipt, a
     reviewer window, or a valid `Inline-Review:` trailer — see that
     module's own docstring for the three credit arms. Its handler already
     returns the `deny()` / `post_advisory()` / `no_advisory()` shapes, so it
     composes into the fold below.

  12. `guard_drive_root_new_dir` — PORTED from DoE's `guard-drive-root-new-dir.py`
     (no agent-klabauter body existed): a new top-level directory on a drive root since
     the baseline blocks the Stop. Composed after `guard_terminal_review`.

  11. `workflow_stall_resume` — COMPOSED, a foldable Stop leg
     (`_workflow_stall_stop_handler` below). A stalled workflow run in this
     session's resolved records blocks the Stop with the exact resume call
     (`postuse_advisory_dispatch.workflow_stall_resume_text`); a chained Stop
     (`stop_hook_active`) downgrades to an advisory so a session that cannot
     resume is never looped. Silent on a subagent stop (payload `agent_id`).

  13. `pm_directive_unmapped` — COMPOSED, advisory only, never a deny
     (`_pm_directive_unmapped_handler`): one line per PM directive of this
     session with no task, plan row or disposition
     (`ops.pm_directive_map.unmapped_directives`). Silent on a subagent stop.

  14. `research_drafting` — COMPOSED after the folded legs (not in `_FOLDED_LEGS`),
     advisory only: the turn made >= READ_THRESHOLD research reads, or its final
     assistant text drafts a research or plan sequence, with no engine-ask or
     research run fired this turn -> `nudge_em_research_scoping` nudge, once per turn.

AGGREGATION CONTRACT: mirrors `stop-dispatch.py`'s own CONCATENATE-ALL
(never first-fires-wins) — every foldable leg above (all but the producers #8, #10) runs
regardless of whether an earlier leg already produced a block/advisory; one
leg raising is isolated to that leg alone (fail-open for it specifically,
matching the source script's own per-guard `try/except BaseException`).
Return-shape normalisation (`_extract_advisory`) reads every leg's own
`hooks._envelope`-shaped or flat `{"message": str}`-shaped return uniformly:
a `deny()` shape (`permissionDecision: "deny"`) is a BLOCK; anything else
carrying text is an ADVISORY; `no_advisory()`/`None`/no text is silent. If
any leg blocks, the aggregate is `deny("Stop", <joined block reasons>)`;
otherwise, if any leg has advisory text, the aggregate is
`post_advisory(<joined advisory text>)`; otherwise `no_advisory()`. Transport
mapping (this aggregate dict back onto stderr+exit2 / stdout+exit0 for a
DoE-side Stop hook) is explicitly not this chunk's job — see the plan's own
exit criterion ("a one-line type/url edit in a repo we do not own").

`params` reaches this op in either shape a `hooks.*` handler receives —
wrapped as `params["payload"]` by both engine doors, flat by the cold chain;
`_envelope.payload_of` reads both. Every input comes from that payload —
never from `os.environ` or this process's own `cwd`/session, matching every
other payload-cwd-resolving `hooks.*` op in this family.

Spec: docs/plans/2026-08-31-six-hook-scripts-become-engine-ops.md, chunk C3
Dispatch brief: state/dispatch-briefs/2026-08-31-six-hook-scripts-become-engine-ops/C3.md
DoE source: coordinator/hooks/scripts/stop-dispatch.py
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Mapping, Optional

from coordinator_core._settings_home import settings_home
from coordinator_core.block_discharge import record_fire
from coordinator_core.git.git_dir import resolve_git_common_dir
from coordinator_core.git.repo_root import show_toplevel
from coordinator_core._hook_envelope import event_advisory
from coordinator_core.hooks._envelope import deny, no_advisory, payload_of, post_advisory
from coordinator_core.hooks.em_report_altitude import op as _em_report_altitude_op
from coordinator_core.hooks.group_em_park_spool import _handler as _group_em_park_spool_handler
from coordinator_core.hooks.guard_manufactured_blocker import _handler as _guard_manufactured_blocker_handler
from coordinator_core.hooks.guard_terminal_review import (
    _guard_terminal_review_handler,
)
from coordinator_core.hooks.nudge_harness_directive_dispatch import (
    op as _nudge_harness_directive_dispatch_op,
)
from coordinator_core.hooks.nudge_unrouted_sizing import op as _nudge_unrouted_sizing_op
from coordinator_core.hooks.postuse_advisory_dispatch import workflow_stall_resume_text
from coordinator_core.hooks.receiver_state_sensor import _handler as _receiver_state_sensor_handler
from coordinator_core.hooks.runtime_tripwire_em_check import _handler as _runtime_tripwire_em_check_handler
from coordinator_core.hooks.watchdog_undischarged_next_move import _handler as _watchdog_undischarged_next_move_handler
from coordinator_core.ipc import register_op
from coordinator_core.write_guards._drive_root import (
    configured_drive_roots,
    is_checkout_or_link,
    override_active,
)


def _wrap_flat_op(op_fn) -> dict:
    """Call a flat `op(payload) -> dict | None` function and normalise its
    return to a hooks._envelope-shaped dict for uniform aggregation below.
    These three library ops are NON-BLOCKING BY CONSTRUCTION (see each
    module's own docstring) — their `{"message": str}` return is always an
    advisory, never a block."""
    def _handler(params: dict, repo_root=None) -> dict:
        try:
            payload = params.get("payload")
            if not isinstance(payload, Mapping):
                payload = {}
            result = op_fn(dict(payload))
        except Exception:
            return no_advisory()
        if not isinstance(result, dict):
            return no_advisory()
        message = result.get("message")
        if not isinstance(message, str) or not message:
            return no_advisory()
        return post_advisory(message)
    return _handler


# These three keys had no
# registration, dispatch site, or cross-module caller (grepped across
# agent-klabauter and coordinator-content-repo); DoE's own hook shims import
# `coordinator_core.hooks.<module>.op` directly and never go through
# `_REGISTRY`. @register_op removed from all three; the plain functions
# the fan-in below actually calls are unchanged.
_stop_em_report_altitude_handler = _wrap_flat_op(_em_report_altitude_op)
_nudge_harness_directive_dispatch_handler = _wrap_flat_op(
    _nudge_harness_directive_dispatch_op
)
_nudge_unrouted_sizing_handler = _wrap_flat_op(_nudge_unrouted_sizing_op)


def _workflow_stall_stop_handler(params: dict, repo_root=None) -> dict:
    """Block a top-level Stop on a stalled workflow run, once per stop chain."""
    payload = payload_of(params)
    if payload.get("agent_id"):
        return no_advisory()
    session_id = payload.get("session_id")
    transcript_path = payload.get("transcript_path")
    if not isinstance(session_id, str) or not session_id:
        return no_advisory()
    text = workflow_stall_resume_text(
        session_id, transcript_path if isinstance(transcript_path, str) else "", time.time()
    )
    if not text:
        return no_advisory()
    if payload.get("stop_hook_active"):
        return post_advisory(text)
    return deny("Stop", text)


@register_op("hooks.workflow_stall_stop")
def _workflow_stall_stop_op(params: dict, repo_root=None) -> dict:
    """Standalone Stop leg: params {"payload": {session_id, transcript_path,
    stop_hook_active, agent_id?}} (or the same keys flat); returns a deny
    envelope, an advisory envelope (chained Stop), or no_advisory()."""
    params = payload_of(params)
    return _workflow_stall_stop_handler(params, repo_root)


def _deferred_release_stop_handler(params: dict, repo_root=None) -> dict:
    """Release this session's deferred post-commit claims at a top-level Stop.

    One listdir when nothing is pending; never denies, never raises."""
    payload = payload_of(params)
    if payload.get("agent_id"):
        return no_advisory()
    session_id = payload.get("session_id")
    raw_cwd = payload.get("cwd")
    if not isinstance(session_id, str) or not session_id:
        return no_advisory()
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else os.getcwd()
    try:
        from coordinator_core.session import deferred_release

        if deferred_release.has_pending(session_id, cwd):
            deferred_release.drain(session_id, cwd)
    except Exception:
        pass
    return no_advisory()


def _pm_directive_unmapped_handler(params: dict, repo_root=None) -> dict:
    """Advisory listing each PM directive of this session with no task, plan row or
    disposition, one line per directive with its turn. Never denies; silent on a
    subagent stop and on any failure."""
    payload = payload_of(params)
    if payload.get("agent_id"):
        return no_advisory()
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return no_advisory()
    raw_cwd = payload.get("cwd")
    try:
        from coordinator_core.ops import pm_directive_map as _pdm
        entries = _pdm.unmapped_directives(
            session_id, raw_cwd if isinstance(raw_cwd, str) and raw_cwd else None)
    except Exception:
        return no_advisory()
    if not entries:
        return no_advisory()
    cap, maxn = _pdm.DIRECTIVE_LINE_CAP, _pdm.DIRECTIVE_LINES_MAX
    lines = ["Unmapped PM directives (no task, plan row or disposition) -- map or dispose each:"]
    lines += [f"- UNMAPPED PM directive (turn {e['turn']}): {str(e['text'])[:cap]}"
              for e in entries[:maxn]]
    if len(entries) > maxn:
        lines.append(f"- +{len(entries) - maxn} more unmapped PM directives (baton.pm_directive_unmapped)")
    return post_advisory("\n".join(lines))


_DRIVE_GUARD = "guard-drive-root-new-dir"
_DRIVE_TRIPWIRE = "SCRATCH-AT-A-DRIVE-ROOT-IS-LITTER"
_TRANSCRIPT_TAIL_BYTES = 400_000


def _drive_baseline_path() -> Path:
    env = os.environ.get("COORDINATOR_DRIVE_ROOT_BASELINE")
    return Path(env) if env else settings_home() / "state" / "drive-root-baseline.json"


def _fixed_drive_roots() -> list:
    """Anchors of every fixed local drive (never removable, network or optical); [] off Windows."""
    if os.name != "nt":
        return []
    try:
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        roots = []
        for i in range(26):
            if mask & (1 << i):
                root = f"{chr(65 + i)}:\\"
                if ctypes.windll.kernel32.GetDriveTypeW(root) == 3:
                    roots.append(root)
        return roots
    except Exception:
        return []


def _drive_roots(cwd: str, repo_root: Optional[str]) -> list:
    configured = configured_drive_roots()
    if configured:
        return list(configured)
    anchors: list = _fixed_drive_roots()
    for p in (cwd, repo_root, str(Path.home())):
        if p:
            anchor = Path(p).anchor
            if anchor and anchor.upper() not in (a.upper() for a in anchors):
                anchors.append(anchor)
    return anchors


def _top_level_dir_names(root: str) -> set:
    try:
        with os.scandir(root) as it:
            return {e.name for e in it if e.is_dir(follow_symlinks=False)}
    except OSError:
        return set()


def _creating_command(transcript_path: str, name: str) -> Optional[str]:
    """Last Bash/PowerShell command in the transcript tail that names `name`."""
    try:
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as fh:
            if size > _TRANSCRIPT_TAIL_BYTES:
                fh.seek(size - _TRANSCRIPT_TAIL_BYTES)
            tail = fh.read().decode("utf-8", "replace")
    except (OSError, TypeError):
        return None
    found = None
    for line in tail.splitlines():
        if name not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        msg = entry.get("message") if isinstance(entry, dict) else None
        for block in (msg.get("content") if isinstance(msg, dict) else None) or []:
            if (isinstance(block, dict) and block.get("type") == "tool_use"
                    and block.get("name") in ("Bash", "PowerShell")):
                command = (block.get("input") or {}).get("command")
                if isinstance(command, str) and name in command:
                    found = command
    return found


def _guard_drive_root_new_dir_handler(params: dict, repo_root=None) -> dict:
    """Block a Stop when a NEW top-level directory appeared on a drive root since
    the last baseline (a stray from code the PreToolUse guards never see).
    A root seen first is seeded silently; a checkout or link is absorbed;
    COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR=1 absorbs without firing."""
    payload = payload_of(params)
    if payload.get("stop_hook_active"):
        return no_advisory()
    try:
        raw_cwd = payload.get("cwd")
        cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else os.getcwd()
        git_root = show_toplevel(cwd)
        baseline_path = _drive_baseline_path()
        try:
            data = json.loads(baseline_path.read_text(encoding="utf-8"))
            baseline = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            baseline = {}
        new: list = []
        changed = False
        for root in _drive_roots(cwd, git_root):
            current = _top_level_dir_names(root)
            if not current:
                continue
            known = baseline.get(root)
            if not isinstance(known, list):
                baseline[root] = sorted(current)
                changed = True
                continue
            known_set = set(known)
            new.extend((root, n) for n in sorted(current - known_set)
                       if not is_checkout_or_link(os.path.join(root, n)))
            if current != known_set:
                baseline[root] = sorted(current)
                changed = True
        if changed:
            baseline_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = baseline_path.with_name(baseline_path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(baseline, indent=1, sort_keys=True), encoding="utf-8")
            os.replace(tmp, baseline_path)
    except Exception:
        return no_advisory()
    if not new or override_active(payload):
        return no_advisory()

    session_id = payload.get("session_id") or "unknown-session"
    anchor_repo = git_root or cwd
    created_here = True
    lines = [f"[guard] {_DRIVE_GUARD}: new top-level director{'y' if len(new) == 1 else 'ies'} "
             f"on a drive root since the last check (session {session_id}):"]
    for root, name in new:
        command = _creating_command(payload.get("transcript_path") or "", name)
        created_here = created_here and bool(command)
        lines.append(f"  {os.path.join(root, name)}" + (
            f"  <- command: {command[:300]}" if command
            else "  <- no command in this session's transcript names it "
                 "(another session, or code such as a test resolving a bare '/path')"))
    scratch = "Scratch lives in <repo>/scratch/ and tests write only under tmp_path. "
    if created_here:
        lines.append(f"{scratch}Find the writer, fix it, then remove the directory. "
                     f"Tripwire: {_DRIVE_TRIPWIRE}.")
    else:
        lines.append(f"{scratch}Not every directory above was created by a command in this "
                     f"session: identify the writer and tell them; deleting is the writer's "
                     f"call, never yours. Tripwire: {_DRIVE_TRIPWIRE}.")
    reason = "\n".join(lines) + "\n"
    try:
        nonce = record_fire(anchor_repo, session_id, _DRIVE_GUARD, reason)
    except Exception:
        nonce = None
    if nonce:
        reason += (f"Recorded as {nonce}. When you have acted on this, run:\n"
                   f'  block-discharge record --nonce {nonce} --action "<what you did>" '
                   f'--repo-root "{anchor_repo}"\n')
    else:
        reason += "Could not record this fire (engine unresolvable or write failed).\n"
    return deny("Stop", reason)


_DRAFT_SUBJECT = re.compile(r"\b(?:research|plan)\b", re.IGNORECASE)
_DRAFT_STEP = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+\S", re.MULTILINE)
_DRAFT_MIN_STEPS = 3


def _last_assistant_text(transcript_path: str) -> str:
    """Text blocks of the final assistant record in the transcript tail; "" when none."""
    from coordinator_core.hooks import nudge_em_research_scoping as scoping

    size = os.stat(transcript_path).st_size
    with open(transcript_path, "rb") as fh:
        fh.seek(max(0, size - scoping.TAIL_CAP))
        data = fh.read()
    last = ""
    for raw in data.splitlines():
        if b'"assistant"' not in raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "assistant":
            continue
        content = (rec.get("message") or {}).get("content")
        text = "\n".join(
            str(b.get("text") or "")
            for b in (content if isinstance(content, list) else ())
            if isinstance(b, dict) and b.get("type") == "text"
        )
        if text.strip():
            last = text
    return last


def _drafts_research_sequence(text: str) -> bool:
    return bool(_DRAFT_SUBJECT.search(text)) and len(_DRAFT_STEP.findall(text)) >= _DRAFT_MIN_STEPS


def _research_drafting_stop_handler(params: dict, repo_root=None) -> dict:
    """Advisory when this turn made READ_THRESHOLD or more research reads, or its final
    assistant text drafts a research or plan sequence (a research/plan mention plus a
    numbered or bulleted run of steps), and no engine-ask or research run fired this turn.
    Once per turn via the shared sentinel; reads only the transcript tail.
    Never denies; silent on a chained or subagent Stop and on any failure."""
    try:
        from coordinator_core.hooks import nudge_em_research_scoping as scoping
        from coordinator_core.hooks._payload import field

        payload = payload_of(params)
        if payload.get("agent_id") or payload.get("stop_hook_active"):
            return no_advisory()
        env = payload.get("env")
        env = env if isinstance(env, dict) else {}
        if (env.get(scoping._KILL_SWITCH) or os.environ.get(scoping._KILL_SWITCH)) == "1":
            return no_advisory()
        sid = field(payload, "session_id")
        transcript = field(payload, "transcript_path")
        if not sid or not transcript:
            return no_advisory()
        reads, fired, key, ask = scoping._scan_turn(transcript)
        if fired:
            return no_advisory()
        if reads < scoping.READ_THRESHOLD and not _drafts_research_sequence(
            _last_assistant_text(transcript)
        ):
            return no_advisory()
        sentinel = scoping._sentinel_path(sid)
        if scoping._already_signalled(sentinel, key):
            return no_advisory()
        scoping.mark_signalled(sentinel, key)
        return post_advisory(scoping.nudge_text(ask))
    except Exception:
        return no_advisory()


def _paused_runs_stop_handler(params: dict, repo_root=None) -> dict:
    """Advisory naming every unresolved paused run and its resume command; never a deny.

    Repeats on every top-level Stop until the run is resumed (no dedupe window); silent on a subagent stop
    and when no pause is open.
    """
    payload = payload_of(params)
    if payload.get("agent_id"):
        return no_advisory()
    from coordinator_core.hooks.sessionstart_dispatch import _repo_root_of, paused_runs_block

    cwd = payload.get("cwd")
    root = _repo_root_of(cwd if isinstance(cwd, str) and cwd else None)
    if root is None:
        return no_advisory()
    text = paused_runs_block(root)
    return post_advisory(text) if text else no_advisory()


# Folded guard legs in fan-in order; handlers resolve at call time so a test
# can substitute one. The two producers run after the fold and are not listed.
_FOLDED_LEGS = (
    ("runtime_tripwire_em_check", lambda p: _runtime_tripwire_em_check_handler(p)),
    ("watchdog_undischarged_next_move", lambda p: _watchdog_undischarged_next_move_handler(p)),
    ("guard_manufactured_blocker", lambda p: _guard_manufactured_blocker_handler(p)),
    ("guard_terminal_review", lambda p: _guard_terminal_review_handler(p)),
    ("guard_drive_root_new_dir", lambda p: _guard_drive_root_new_dir_handler(p)),
    ("stop_em_report_altitude", lambda p: _stop_em_report_altitude_handler(p)),
    ("nudge_harness_directive_dispatch", lambda p: _nudge_harness_directive_dispatch_handler(p)),
    ("nudge_unrouted_sizing", lambda p: _nudge_unrouted_sizing_handler(p)),
    ("workflow_stall_resume", lambda p: _workflow_stall_stop_handler(p)),
    ("deferred_release_drain", lambda p: _deferred_release_stop_handler(p)),
    ("pm_directive_unmapped", lambda p: _pm_directive_unmapped_handler(p)),
    ("paused_runs", lambda p: _paused_runs_stop_handler(p)),
)
PRODUCER_LEG_NAMES = ("receiver_state_sensor", "group_em_park_spool")


# ---------------------------------------------------------------------------
# Aggregation: normalise every leg's own return shape uniformly, then
# CONCATENATE-ALL per the source dispatcher's own contract (see module
# docstring "AGGREGATION CONTRACT").
# ---------------------------------------------------------------------------


def _extract_advisory(result) -> "tuple[bool, Optional[str]]":
    """Return (is_block, text) from any hooks.* envelope-shaped or flat
    {"message": str}-shaped return used by this fan-in's composed legs.

    A `deny()` shape (`permissionDecision: "deny"`) is a BLOCK; any other
    shape carrying non-empty text (`additionalContext`, or a flat
    `message`) is an ADVISORY; `no_advisory()` / `None` / no text is silent.
    """
    if not isinstance(result, dict):
        return False, None
    if result.get("decision") == "block":
        reason = result.get("reason")
        return True, reason if isinstance(reason, str) and reason else None
    hso = result.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if hso.get("permissionDecision") == "deny":
            reason = hso.get("permissionDecisionReason")
            return True, reason if isinstance(reason, str) and reason else None
        text = hso.get("additionalContext")
        return False, text if isinstance(text, str) and text else None
    # A warn-level Stop advisory arrives as a top-level systemMessage.
    message = result.get("message") or result.get("systemMessage")
    if isinstance(message, str) and message:
        return False, message
    return False, None


@register_op("hooks.stop_dispatch")
async def _handler(params: dict, repo_root=None) -> dict:
    """Stop fan-in: compose the ten legs and aggregate CONCATENATE-ALL, per
    module docstring.

    `repo_root` (the framework-supplied handler argument) is unused — every
    composed leg resolves its own repo root from `params["payload"]["cwd"]`,
    matching every other payload-cwd-resolving `hooks.*` op in this family.
    One leg raising is isolated to that leg alone (fail-open for it
    specifically); this handler itself never raises.
    """
    payload = payload_of(params)
    leg_params = {"payload": payload}

    block_reasons: list = []
    advisories: list = []

    for _name, leg in _FOLDED_LEGS:
        try:
            result = leg(leg_params)
        except Exception:
            continue
        is_block, text = _extract_advisory(result)
        if is_block:
            block_reasons.append(text or "<no reason given>")
        elif text:
            advisories.append(text)

    try:
        is_block, text = _extract_advisory(_research_drafting_stop_handler(leg_params))
        if text and not is_block:
            advisories.append(text)
    except Exception:
        pass

    # receiver_state_sensor — PRODUCER only (see module docstring item 8):
    # composed for its write side-effect; its return is never folded into
    # this aggregate's verdict. It is "common_dir"-scoped, so under normal
    # IPC dispatch its `repo_root` handler arg is `git_common_dir(request_
    # repo)` (ipc.py::resolve_op_repo_key) — resolved here explicitly from
    # the SAME payload["cwd"] every other leg above already reads, since
    # this in-process call bypasses that resolution. Never the ambient
    # process cwd: leaving `repo_root` at its own default here previously
    # wrote a `sess-1` entry into THIS repo's own `.coordinator-local/coordinator-sessions/`
    # from a `tmp_path`-rooted test payload (caught by
    # coordinator_core/conftest.py's live-session-hub litter guard).
    try:
        cwd = payload.get("cwd")
        common_dir = None
        if isinstance(cwd, str) and cwd:
            git_root = show_toplevel(cwd)
            if git_root:
                common_dir = resolve_git_common_dir(git_root)
        sensor_params = {
            "session_id": payload.get("session_id") or "",
            "transcript_path": payload.get("transcript_path") or "",
            "delegation_evidence": "false",
        }
        await _receiver_state_sensor_handler(sensor_params, repo_root=common_dir)
    except Exception:
        pass

    try:
        _group_em_park_spool_handler(leg_params)
    except Exception:
        pass

    if block_reasons:
        return deny("Stop", "\n\n".join(block_reasons))
    if advisories:
        return event_advisory("Stop", "\n\n".join(advisories))
    return no_advisory()
