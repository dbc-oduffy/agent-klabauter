"""
coordinator_core.ops.group_em_enter — JSON-RPC "groupem.enter".

Purpose: the single composed, warm entry op for the Group EM mode. It fires
the read pass (`group_em.read_pass.build_candidate_roster`, itself layered
over the already-live `session.peer_roster` read rather than a second
harness enumeration), the send pass
(`group_em.send_pass.build_send_digest`), the nomination claim
(`group_em.nomination.claim`), and the peer-set baseline diff
(`group_em.baseline.diff_and_persist`) in one call, replacing the
hand-run three-script entry the `group-em` skill document describes today.
Ported per `docs/plans/2026-08-30-group-em-entry-fires-one-warm-op.md`
chunk C5 — the reference registration convention is
`coordinator_core/ops/session_peer_roster.py`, followed exactly here.

Self-registration: importing this module calls
register_op("groupem.enter", _group_em_enter) as a side-effect. Registered
in `coordinator_core/ops/__init__.py`'s `_EAGER_OP_MODULES`,
`coordinator_core/ops/_registry_map.py`'s `OP_MODULE_MAP`,
`coordinator_core/op_scopes.py` (scope "none" -- same resolution story as
`session.peer_roster`: the harness peer registry is machine-global, not
per-worktree), and `coordinator_core/authz/classification.py` (MUTATING --
see that module's comment on this entry for the reason).

Returns exactly one payload (`standing` is `build_standing`'s shape, present on refusal too):
    {"as_of": "<iso>", "nomination": {...}, "standing": {...}, "roster": [...], "roster_excluded": [...],
     "roster_considered": int, "digest": {...}, "baseline": {...}, "teammates": {...},
     "watch_liveness": {...}}

`as_of` is the ONE clock struck before any leg runs (`time.time()`, formatted like
`group_em.idle_report.build_report`'s own `as_of` -- same key name, same
`%Y-%m-%dT%H:%M:%SZ` helper, no second timestamp spelling invented here). Every leg
that accepts a caller-supplied clock (`watch_heartbeat.read_liveness`'s `now_epoch`)
is passed this exact value, so the composite payload reports against one instant
rather than however many clocks its legs would otherwise read independently. It is
written to `result` before the first leg runs and survives every leg's own
degrade-never-raise failure, including a refused Group-EM (see PAYLOAD SHAPE ON
REFUSAL below) -- a failing leg takes its own key down, never `as_of`.

`roster` IS NOT THE PEER POPULATION, AND THE PAYLOAD MUST SAY SO. It is
`build_candidate_roster`'s output: the peers marked `candidate` UNION those
marked `unclassifiable`, which on a busy repo is a small fraction of the
sessions this op enumerated (measured 2026-09-01: 11 peers enumerated, 2 in
`roster`). A consumer holding `roster` alone cannot tell "classified eleven
peers, two are interesting" from "there are two peers in this repo" -- and
`len(roster) == 0` reads identically to "the fleet is quiet" and to "the
enumeration returned nobody". `roster_considered` carries the ENUMERATED
count -- the denominator `roster` is a numerator of -- so the same
looked-versus-found distinction this op already draws between an ABSENT and
an EMPTY roster (§ PAYLOAD SHAPE ON REFUSAL) also holds WITHIN a roster that
ran. Reported top-level beside `roster`, never inside it: a roster leg that
raised still leaves the enumeration count answerable, and that is exactly
the tick on which "did anything look at the fleet" matters most.

`roster_excluded` (chunk C1) is the strict complement: the peers
`group_em.read_pass.build_roster` classified but `build_candidate_roster`'s
admission predicate (`read_pass.is_admitted` -- one definition, never
copied into this module) dropped -- not `candidate`, not `unclassifiable`,
not `contradicted`. `contradicted` peers stay INSIDE `roster`, not here (the
C4 close made `contradicted` an inclusion signal). `roster` and
`roster_excluded` are derived from ONE shared `build_roster` call
(`_run_roster_and_excluded`), never two independent classification passes --
a peer that was weighed and dropped is now distinguishable, in the payload
itself, from one this op never enumerated at all. Same looked-versus-found
register as `roster_considered` above: `len(roster) + len(roster_excluded)
== roster_considered` on the success path, for a fixed enumeration. Each
excluded entry keeps the reader/tail `reason` `classify_peer` already
attached to it -- never a generic string. Omitted (not `None`) on a refused
Group-EM, same as `roster` (§ PAYLOAD SHAPE ON REFUSAL). On a raised shared
`build_roster` call, both `roster` and `roster_excluded` are written `None`,
each with its own `_error` sibling carrying the same error text
(`roster_error` / `roster_excluded_error`) -- the shared-call failure, not
two independent leg failures.

DEGRADE, NEVER RAISE. Each leg's own exception is caught HERE (not inside
the leg module, which is untouched) and reported as `null` for that key
plus a `<key>_error` sibling string, via the shared `_leg` write helper
(overengineering review finding 9: the four legs used to repeat this
result-write by hand). FOUR independent legs, not five and not
two: nomination stands alone; teammates stands alone (it reads the
CALLER's own subagent dispatch records, nothing this op enumerated);
baseline consumes the peer ENUMERATION; only digest consumes the roster
leg's output. So a raising roster leg cascades
to digest ALONE -- digest goes `null` carrying `"roster-leg-failed"` rather
than its own exception text, while nomination and baseline still populate.
A failing ENUMERATION is the wider blast radius: it takes roster and
baseline together, and digest after roster.

  Corrected 2026-08-30. This paragraph previously said digest AND baseline
  both cascade from the roster, which was true of the code as written and
  wrong as a design. Baseline was being fed the classified roster, so
  `exited` meant "stopped being a paused candidate" -- a peer that resumed
  work, or that the classifier simply failed to reach a verdict on, was
  reported as having left. Baseline now diffs the enumeration directly.

This mirrors
`session.peer_roster`'s own degrade-not-raise discipline (that op relies on
`peer_roster.build_roster`'s internal degrade; this op applies the same
per-leg degrade at this composition layer, with the roster dependency named
above rather than four fully isolated legs). A reader adding a further leg
expecting the same isolation nomination and teammates get should not: it
inherits whatever the roster chain does.

ORDER IS LOAD-BEARING: Group-EM, then roster, then digest. A REFUSED Group-EM -- `claimed`
false in the nomination verdict -- stops the op BEFORE the roster leg is built, not
merely before the digest. `send_pass.build_send_digest` arms each emitted peer's
cooldown as it emits, so a session with no standing to hold the Group-EM building one
anyway would burn an hour of throttle state on peers it had no right to offer, silently
degrading the legitimate holder's next digest. An AUTO-REPLACED Group-EM (see below) is
NOT a refusal -- `claimed` is true, so roster/digest/baseline all run normally.

FIVE NOMINATION OUTCOMES, TWO OF THEM REFUSALS. `nomination.claim` (see that module's
own docstring for the full table) returns one of:
    1. fresh claim (no prior record)                        -> claimed=True
    2. re-entry by the current holder                        -> claimed=True, already_held=True
    3. LIVE incumbent                                         -> claimed=False, REFUSAL
    4. incumbent with POSITIVE evidence of death
       (`live_reason: "pid_not_running"`)                     -> claimed=True, AUTO-REPLACE,
                                                                  `replaced_holder` populated
    5. incumbent with only ABSENCE of registry evidence
       (`live_reason: "no_registry_record"`)                  -> claimed=False, REFUSAL
Only 3 and 5 stop this op before the roster leg. Case 4 claims and proceeds -- a record
whose session is PROVABLY gone (not merely unaccounted for) takes nothing from anyone,
and refusing it forever would fire on essentially every invocation after the first
(a dead-but-unreaped record is this mode's steady state). The replacement is reported
LOUDLY via `nomination["replaced_holder"]`, never folded into `superseded_incumbent`.

PAYLOAD SHAPE ON REFUSAL -- ABSENT KEYS, NOT NULL VALUES. On a refused Group-EM (cases 3
and 5 above), `roster` and `digest` (and `baseline`, which itself consumes the roster)
are OMITTED from the returned dict entirely, and so is `teammates` -- `"roster" not in result`, never
`result["roster"] is None`. This is deliberate and load-bearing for the consumer, not a
cosmetic choice: an EMPTY roster (`[]`) is a live fact -- "I looked, nobody is there" --
while an ABSENT roster means "I had no standing to look, do not reason about peers from
this." Collapsing the two into "falsy" would tell a session "no peers need you" when
this op never looked. No `roster_error` / `roster_excluded_error` / `digest_error` /
`baseline_error` sibling is written on this path either, for the same reason the
value key itself is omitted -- the
per-leg degrade convention (`_leg`, below) is for a leg that RAN and failed, not one
that never ran.

NOMINATION FIELDS ARE PASSED THROUGH VERBATIM, NEVER COLLAPSED. `already_held`, the
nested `superseded_incumbent.live_reason` (one of `"live"`, `"no_registry_record"`,
`"pid_not_running"`), and `replaced_holder` are the only way a consumer distinguishes,
from the payload alone, all five cases above -- a boolean `claimed` alone cannot
express them. This op adds no new names for these fields and re-derives nothing:
`result["nomination"]` is exactly `nomination.claim()`'s return value, unmodified.

Negative-spec:
    - Never auto-supersedes a Group-EM. `nomination.claim`'s verdict --
      including a live OR dead `superseded_incumbent`, its `already_held`
      flag, and its `live_reason` -- is passed through verbatim; this op
      never claims over anyone, never lets a caller pass a supersede flag
      on its own initiative, and never reduces any of those fields to a
      bool or renames them.
    - Never builds the roster or digest on a refused Group-EM, and never
      reports them as present-but-null. See "PAYLOAD SHAPE ON REFUSAL"
      above -- a refusal is direction-class and reaches the human via the
      passed-through `superseded_incumbent`, never retried or swallowed
      here, and never disguised as an empty/absent-but-keyed result.
    - Carries no gate or ruling obligation: the digest is stripped of
      `gate_declaration_required`, and a refusal names no PM decision.
    - Never re-arms the watch it reports on, and never dispatches a watcher.
      `watch_liveness` is read-only like every other leg; the remedy it
      carries is a command for the EM to run, never one this op runs.
    - Never dispatches the teammates it asserts. The `teammates` leg is a
      read-only presence ASSERTION (`group_em.teammates.presence`): the
      engine cannot spawn an agent on the session's behalf, so a missing
      warm assistant or fleet watcher is REPORTED every tick and never
      remediated here. It is also never inferred from a clock -- see that
      module's negative-spec.
    - Never re-enumerates the harness. The roster/roster_excluded legs are
      built over one shared `group_em.read_pass.build_roster` call, which
      itself only reads `claude agents --json` / the receiver-state reader --
      no second enumeration is added at this layer.
    - Never re-spells the admission predicate. `roster_excluded` is the
      strict complement of `roster` against `read_pass.is_admitted` -- read
      from that one definition, never copied or re-derived in this module.
    - No fallback beyond the one named per-leg degrade above -- a failing
      leg is reported null-plus-reason, never guessed at or retried.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

from coordinator_core.ipc import register_op
from coordinator_core.group_em import baseline as group_em_baseline
from coordinator_core.group_em import box_registry as group_em_box_registry
from coordinator_core.group_em import box_transport as group_em_box_transport
from coordinator_core.group_em import human_entry as group_em_human_entry
from coordinator_core.group_em import nomination as group_em_nomination
from coordinator_core.group_em import read_pass as group_em_read_pass
from coordinator_core.group_em import send_pass as group_em_send_pass
from coordinator_core.group_em import teammates as group_em_teammates
from coordinator_core.group_em import watch_heartbeat as group_em_watch_heartbeat
from coordinator_core.hooks.support import next_move_ledger
from coordinator_core.session import machinery_paths
from coordinator_core.session.claimed_write import append_claimed_line


#: Exit code `group-em-enter.py` returns for a refusal with reason GROUP-EM-NOT-HUMAN-ENTERED.
EXIT_NOT_HUMAN_ENTERED = 8


def _str_param(params: Any, key: str) -> Optional[str]:
    value = params.get(key) if isinstance(params, dict) else None
    return value if isinstance(value, str) and value else None


class _Refused(str):
    """Error text of a claim refused for missing entry evidence (maps to exit 8)."""


def _refusal(result: dict[str, Any], caller_session_id: str, message: str) -> dict[str, Any]:
    result["nomination"] = None
    result["refusal"] = group_em_human_entry.REFUSAL
    result["exit_code"] = EXIT_NOT_HUMAN_ENTERED
    result["reason"] = message
    result["message"] = message
    result["standing"] = {
        "claimed": False,
        "message": message,
        "session_id": caller_session_id,
        "record": None,
        "source": "engine",
        "refusal": group_em_human_entry.REFUSAL,
    }
    return result


def _leg_error(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _leg(result: dict[str, Any], key: str, outcome: tuple[Any, Optional[str]]) -> None:
    value, error = outcome
    result[key] = value
    if error is not None:
        result[f"{key}_error"] = error


def _resolved_peer_name(params: Any, caller_session_id: Optional[str]) -> Optional[str]:
    """Explicit `peer_name`, else the Grok router's name for this session when that name is non-empty."""
    given = _str_param(params, "peer_name")
    if given:
        return given
    if not caller_session_id:
        return None
    try:
        from coordinator_core.tui_status.fields import resolve_name
        resolved = resolve_name("grok", [caller_session_id])
    except Exception:  # noqa: BLE001 -- a name lookup must not fail the claim
        return None
    return resolved if isinstance(resolved, str) and resolved else None


def _run_nomination(
    repo_root: str,
    caller_session_id: str,
    note: Optional[str] = None,
    operator: Optional[str] = None,
    prompt_id: Optional[str] = None,
    entry_kind: Optional[str] = None,
    peer_name: Optional[str] = None,
) -> tuple[Optional[dict], Optional[str]]:
    """The nomination leg's outcome. A claim-time `NotHumanEnteredError` comes back as a
    `_Refused` error text (an evidence refusal, not an engine fault); any other exception
    degrades to its plain error string."""
    kwargs: dict[str, Any] = {"note": note, "nominated_by": operator, "prompt_id": prompt_id}
    if entry_kind is not None:
        kwargs["entry_kind"] = entry_kind
    if peer_name:
        kwargs["peer_name"] = peer_name
    try:
        return group_em_nomination.claim(repo_root, caller_session_id, **kwargs), None
    except group_em_nomination.NotHumanEnteredError as exc:
        return None, _Refused(str(exc))
    except Exception as exc:  # noqa: BLE001 -- degrade-never-raise per module docstring
        return None, _leg_error(exc)


def _run_roster_and_excluded(
    repo_root: str, caller_session_id: str, agents: Optional[list] = None
) -> tuple[Optional[list], Optional[list], Optional[str]]:
    if agents is None:
        return None, None, "enumeration-leg-failed"
    try:
        classified = group_em_read_pass.build_roster(
            repo_root, agents=agents, caller_session_id_value=caller_session_id
        )
    except Exception as exc:  # noqa: BLE001
        error = _leg_error(exc)
        return None, None, error
    admitted = [verdict for verdict in classified if group_em_read_pass.is_admitted(verdict)]
    excluded = [verdict for verdict in classified if not group_em_read_pass.is_admitted(verdict)]
    return admitted, excluded, None


def _run_roster_considered(
    agents: Optional[list], caller_session_id: str
) -> tuple[Optional[int], Optional[str]]:
    """How many peers the roster leg CLASSIFIED, as opposed to how many it kept.

    Re-runs `enumerate_repo_peers` over the enumeration this op already
    fetched -- a list filter over dicts in memory, no second registry read and
    no second classification pass -- because the count must survive a roster
    leg that raised. Sharing the roster leg's own return value would tie the
    denominator to the numerator's success and lose the count on exactly the
    tick where "did this op look at the fleet at all" is the open question.
    """
    if agents is None:
        return None, "enumeration-leg-failed"
    try:
        return len(group_em_read_pass.enumerate_repo_peers(agents, caller_session_id)), None
    except Exception as exc:  # noqa: BLE001
        return None, _leg_error(exc)


def _run_digest(
    repo_root: str, roster: Optional[list], caller_session_id: str
) -> tuple[Optional[dict], Optional[str]]:
    if roster is None:
        return None, "roster-leg-failed"
    # An idle peer never Stops again to fold its own obligations-inbound rows, and an idle
    # peer with an undischarged obligation is the row this digest exists to raise. Fails
    # open: an unfolded intake degrades ranking, never entry.
    try:
        next_move_ledger.drain_all_intakes(repo_root)
    except Exception:  # noqa: BLE001
        pass
    try:
        digest = group_em_send_pass.build_send_digest(repo_root, roster, caller_session_id)
    except Exception as exc:  # noqa: BLE001
        return None, _leg_error(exc)
    if isinstance(digest, dict):
        digest.pop("gate_declaration_required", None)
    return digest, None


def _run_baseline(
    repo_root: str, agents: Optional[list], caller_session_id: str
) -> tuple[Optional[dict], Optional[str]]:
    """Diff the ENUMERATED PEER SET -- never the candidate roster.

    The population this leg tracks is "every eligible peer session on this box", not
    "the peers currently eligible to be nudged". Feeding it the roster (as
    this leg did until 2026-08-30) makes `exited` mean "stopped being a
    paused candidate", so a peer that merely resumed work is reported as
    having left, and a peer the reader failed to classify this tick is
    reported as having left twice over. Both were observed: the roster
    oscillated 0 -> 3 -> 0 across three ticks while only ONE of the three
    sessions had actually gone away.

    `state` carries the live harness status, so a busy -> idle transition
    lands in the diff's `changed` list. That transition is the signal a Group
    EM is watching for; deriving `state` from the roster's paused-verdict
    instead made it unobservable.
    """
    if agents is None:
        return None, "enumeration-leg-failed"
    try:
        repo_key = group_em_nomination.repo_key(repo_root)
        peers = group_em_read_pass.enumerate_repo_peers(agents, caller_session_id)
        current_peers = {
            peer["sessionId"]: {"state": peer.get("status"), "reason": None}
            for peer in peers
            if isinstance(peer.get("sessionId"), str)
        }
        return (
            group_em_baseline.diff_and_persist(
                current_peers,
                repo_key=repo_key,
                session_id=caller_session_id,
                repo_root=Path(repo_root),
            ),
            None,
        )
    except Exception as exc:  # noqa: BLE001
        return None, _leg_error(exc)


def _run_teammates(
    repo_root: str, caller_session_id: Optional[str], box_sessions: Optional[list[dict]] = None
) -> tuple[Optional[dict], Optional[str]]:
    """Assert the Group-EM's STANDING TEAMMATE obligation -- see
    `group_em.teammates` for the evidence rule (a dispatch record, never a
    clock) and for why the fleet watcher is reported ahead of the assistant.

    TOP-LEVEL, NOT INSIDE `digest`. This carries the same shape as
    a standing per-tick obligation the EM cannot discharge by ignoring --
    but it is a property of the
    SESSION, not of the send pass, and it must remain visible on a tick whose
    digest leg failed. Folding it into `build_send_digest`'s return would
    make the one obligation that says "you are running this mode with no
    watcher" disappear exactly when something else has already gone wrong.
    """
    try:
        return group_em_teammates.presence(repo_root, caller_session_id, box_sessions), None
    except Exception as exc:  # noqa: BLE001
        return None, _leg_error(exc)


def _run_watch_liveness(repo_root: str, now_epoch: float):
    """Is the fleet watch actually TICKING -- not merely dispatched.

    THE TEAMMATES LEG CANNOT ANSWER THIS, and extending it to try would break
    its own evidence rule. `teammates.presence` answers "did this session
    dispatch a watcher" off a dispatch record and refuses a clock on purpose.
    A watcher that was dispatched correctly and whose subprocess never started
    satisfies that leg completely and watches nothing: measured 2026-09-01 in
    example-game-workbench-repo, where the mandated `python -m` arm form raised
    `ModuleNotFoundError` from a repo that cannot import the engine, the agent
    returned instead of blocking, and `ListAgents` read `idle` for thirteen
    minutes while seven peers talked past it. An idle watcher and a quiet fleet
    emit identically.

    Until this leg existed the remedy was prose -- the `fleet-watch` agent body
    telling the agent to report a failed start -- and prose lost. This is the
    artifact that discharges it: every Group-EM tick reads the watch's own
    heartbeat and reports `absent`/`stale` with the re-arm command,
    so a dead watcher is a line the EM reads rather than a silence it
    misreads as coverage.

    FRESHNESS ONLY -- `read_liveness` no longer offers a holder-registry join
    at all (overengineering-reviewer finding #1: the join it used to carry
    had no production caller, this one included). The record's holder is the
    GROUP-EM, never the teammate process (see `watch_heartbeat`'s own WHO THE
    HOLDER IS), so from the Group-EM's own tick that join would only ask
    whether the caller exists, or false-negative on an enumeration that
    happens not to list self. A watcher that exited stops stamping and reads
    `stale` on the next tick anyway, which is the same finding by better
    evidence.
    """
    try:
        return group_em_watch_heartbeat.read_liveness(repo_root, now_epoch), None
    except Exception as exc:  # noqa: BLE001
        return None, _leg_error(exc)


#: Entry-tick cadence: the cron floor `group_em.watch` declares for a single-tick wake.
_ENTRY_INTERVAL_SECONDS = 23 * 60.0


def _stamp_entry_heartbeat(
    repo_root: str, caller_session_id: str, digest: Optional[dict], now_epoch: float
) -> Optional[str]:
    """Stamp the watch heartbeat for a CLAIMED entry; None on success or skip, else the error.

    A record already held by this session is left alone: its own watch writes it, and an
    entry stamp would overwrite a delegate's live `writer_session_id`/`tick_source`.
    Declinations are the digest's `suppressed` rows. One small atomic write, no spawn.
    """
    try:
        held = group_em_watch_heartbeat.read_liveness(repo_root, now_epoch)
        if held.get("holder_session_id") == caller_session_id:
            return None
        suppressed = (digest or {}).get("suppressed") or []
        declinations = [
            {"session_id": row.get("session_id"), "gate": row.get("why"), "reason": row.get("reason")}
            for row in suppressed
            if isinstance(row, dict)
        ]
        stamped = group_em_watch_heartbeat.stamp(
            repo_root,
            caller_session_id,
            declinations,
            _ENTRY_INTERVAL_SECONDS,
            subscribed_peers=0,
            now_epoch=now_epoch,
            tick_source="entry",
            writer_session_id=caller_session_id,
        )
    except Exception as exc:  # noqa: BLE001
        return _leg_error(exc)
    return None if stamped else "stamp-not-written"


def _standing_message(nomination: dict, session_id: str) -> str:
    holder = nomination.get("holder") or session_id
    displaced = nomination.get("displaced_holder")
    if not nomination.get("claimed"):
        named = nomination.get("holder")
        if isinstance(named, str) and named:
            holder = named
        else:
            holder = ""
        if nomination.get("entry_status") == "pending":
            who = holder or "unknown"
            return f"incumbent {who} holds; entry proof pending, not displaced (retry after your prompt)"
        if holder:
            return f"nomination refused: held by {holder}"
        return "nomination refused: claim returned unclaimed"
    if nomination.get("already_held"):
        return f"{holder} already holds Group EM here (refreshed)"
    if displaced and nomination.get("displaced_holder_live"):
        return (
            f"took Group EM from {displaced} -- that session is still running and does not "
            "know yet; tell it"
        )
    if displaced:
        return f"replaced lapsed nomination {displaced} with {holder} (prior holder was not live)"
    return f"nominated {holder} as Group EM"


def build_standing(nomination: Optional[dict], session_id: Optional[str], error: Optional[str]) -> dict:
    """The `standing` payload leg: ``{claimed, message, session_id, record, source}`` plus
    ``displaced_holder``/``displaced_holder_live`` when a takeover happened. `record` is the
    nomination verdict verbatim. `group-em-autofire.py` reads `claimed` and `message`."""
    nom = nomination if isinstance(nomination, dict) else {}
    claimed = bool(nom.get("claimed"))
    standing: dict[str, Any] = {
        "claimed": claimed,
        "message": _standing_message(nom, session_id or "") if nom else f"nomination unavailable: {error}",
        "session_id": nom.get("holder") or session_id,
        "record": nomination,
        "source": "engine",
    }
    if nom.get("displaced_holder"):
        standing["displaced_holder"] = nom["displaced_holder"]
        standing["displaced_holder_live"] = bool(nom.get("displaced_holder_live"))
    return standing


RELEASE_NOTICE_OUTCOME = "release_notice"

_remote_send_threads: list[threading.Thread] = []


def _release_text(holder: str, box_id: str) -> str:
    return (
        f"Group EM standing moved to {holder} on box {box_id}. "
        "Release your watch: stop your fleet-watch tick and stand down."
    )


def _release_rows(nomination: dict) -> list[dict]:
    """Live displaced sessions owed the notice: `displaced`, then each `displaced_others` row."""
    rows: list[dict] = []
    seen: set[tuple] = set()
    candidates = [nomination.get("displaced")] + list(nomination.get("displaced_others") or [])
    for row in candidates:
        if not isinstance(row, dict) or row.get("live") is not True:
            continue
        sid = row.get("session_id")
        if not machinery_paths.safe_session_id(sid) or sid == nomination.get("holder"):
            continue
        key = (row.get("box_id"), sid)
        if key not in seen:
            seen.add(key)
            rows.append(row)
    return rows


def _append_send_log(repo_root: str, caller_session_id: str, record: dict) -> None:
    path = group_em_send_pass.send_log_path(repo_root, caller_session_id)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        append_claimed_line(path, (json.dumps(record, sort_keys=True) + "\n").encode("utf-8"))
    except OSError:
        pass


def _remote_send_outcome(box: dict, sid: str, text: str, caller_session_id: str, local_box: str) -> dict:
    outcome = group_em_box_transport.send_outcome(
        box, sid, text, from_session=caller_session_id, from_box=local_box
    )
    if outcome["enqueued"]:
        return {"status": "delivered"}
    return {"status": "owed", "reason": outcome.get("reason") or "not_sent"}


def _queue_remote_release(
    repo_root: str, caller_session_id: str, box: dict, sid: str, text: str, local_box: str
) -> None:
    def _run() -> None:
        outcome = _remote_send_outcome(box, sid, text, caller_session_id, local_box)
        _append_send_log(
            repo_root,
            caller_session_id,
            {
                "outcome": RELEASE_NOTICE_OUTCOME,
                "to_session": sid,
                "box_id": box.get("box_id"),
                "at": time.time(),
                **outcome,
            },
        )

    thread = threading.Thread(target=_run, name="release-notice-send", daemon=False)
    _remote_send_threads[:] = [t for t in _remote_send_threads if t.is_alive()]
    _remote_send_threads.append(thread)
    thread.start()


def _deliver_release_notice(
    repo_root: str, caller_session_id: str, row: dict, local_box: str, boxes: list[dict]
) -> dict:
    sid = row["session_id"]
    box_id = row.get("box_id") or local_box
    text = _release_text(caller_session_id, local_box)
    if box_id == local_box:
        from coordinator_core.ops import group_em_box_federation

        reply = group_em_box_federation._groupem_box_send(
            {"local": True, "to_session": sid, "text": text}
        )
        if isinstance(reply, dict) and reply.get("sent") is True:
            return {"session_id": sid, "box_id": box_id, "status": "delivered", "handoff": reply.get("handoff")}
        reason = (reply or {}).get("reason") or (reply or {}).get("error") or "not_sent"
        return {"session_id": sid, "box_id": box_id, "status": "owed", "reason": reason}
    box = next((b for b in boxes if b.get("box_id") == box_id), None)
    if box is None:
        return {"session_id": sid, "box_id": box_id, "status": "owed", "reason": "unknown_box"}
    _queue_remote_release(repo_root, caller_session_id, box, sid, text, local_box)
    return {"session_id": sid, "box_id": box_id, "status": "queued"}


def _release_notices(repo_root: str, caller_session_id: str, nomination: dict, standing: dict) -> None:
    """Deliver the release-watch notice to every live displaced session and report each beside
    `displaced_holder`; a remote send is queued off the reply path, never awaited."""
    if not isinstance(nomination, dict) or not nomination.get("claimed") or nomination.get("already_held"):
        return
    try:
        rows = _release_rows(nomination)
        if not rows:
            return
        local_box = group_em_box_registry.local_box_id()
        boxes = group_em_box_registry.read_boxes()
        notices = [
            _deliver_release_notice(repo_root, caller_session_id, row, local_box, boxes) for row in rows
        ]
    except Exception as exc:  # noqa: BLE001 -- degrade-never-raise per module docstring
        standing["release_notice_error"] = _leg_error(exc)
        return
    primary = nomination.get("displaced") or {}
    first = [n for n in notices if n["session_id"] == primary.get("session_id")]
    if first:
        standing["displaced_holder_notice"] = first[0]
    others = [n for n in notices if not first or n is not first[0]]
    if others:
        standing["displaced_others_notices"] = others


@register_op("groupem.enter")
def _group_em_enter(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC "groupem.enter" handler.

    Params:
        repo_root (str, optional) -- the repo whose peer set is entered.
            Defaults to the CALLING process's own `os.getcwd()` when
            omitted, matching `session.peer_roster`'s own convention.
        note, operator (str, optional) -- recorded on the nomination (`note`, `nominated_by`).
        peer_name (str, optional) -- stored on the holder record. When absent or empty,
            `resolve_name("grok", [caller_session_id])` supplies a non-empty name.
        prompt_id (str, required unless entry_evidence is home-start) -- the
            UserPromptExpansion payload's `prompt_id`; without it the op refuses (exit 8).
            Verified at read time against the transcript `promptId`.
        entry_evidence (str, optional) -- "home-start", in place of prompt_id: the session's own
            transcript start must lie inside the group-em home. Any other value, or both proofs
            together, refuses (exit 8), as does a claim-time refutation from the transcript.
        caller_session_id (str, optional) -- defaults to
            `read_pass.caller_session_id()` (the `CLAUDE_CODE_SESSION_ID`
            env var) when omitted.

    Returns:
        {"as_of": "<iso>", "nomination": {...} | None, "roster": [...] | None,
         "roster_excluded": [...] | None, "roster_considered": int | None,
         "digest": {...} | None, "baseline": {...} | None,
         "teammates": {...} | None, "watch_liveness": {...} | None}
    `as_of` is the single clock struck before any leg runs -- see module docstring.
    `roster_considered` is how many peers the roster leg classified, of which
    `roster` is the kept subset -- see module docstring for why the count is
    top-level and why a consumer cannot read `len(roster)` as a population.
    `roster_excluded` is that same classified population's strict complement
    against `roster` -- see module docstring's `roster_excluded` paragraph.
    `teammates` carries `dispatch_required` plus per-agent `present` flags
    for the Group-EM's two standing teammates (fleet watcher first, then the
    assistant) -- an obligation that is a property of the SESSION rather
    than of one send. Like the
    other post-Group-EM legs it is OMITTED on a refused Group-EM: a session with
    no standing to hold the Group-EM owes no teammates.
    `watch_liveness` answers the OTHER half of the same obligation: whether the
    watch is ticking, read off the heartbeat record's own self-set deadline
    rather than off a dispatch record. Reported beside `teammates`, never
    folded into it -- a watcher that was dispatched and died satisfies that leg
    and fails this one, which is precisely the case the pair exists to catch.
    A failed leg (one that RAN and raised) is `None` with a `"<key>_error"`
    sibling string carrying the reason; the other legs still populate (see
    module docstring). On a REFUSED Group-EM, `roster`/`digest`/`baseline` are
    OMITTED from the dict entirely -- a leg that never ran is absent, not
    `None` -- see module docstring § PAYLOAD SHAPE ON REFUSAL.
    `nomination["already_held"]` and `nomination["superseded_incumbent"]
    ["live_reason"]` are passed through from `nomination.claim()` verbatim.

    Scope "none" (op_scopes.py): the engine-injected `repo_root` kwarg is
    never resolved/injected for a "none"-scoped op -- the `repo_root` WIRE
    PARAM above (read from `params`) is the only way a caller narrows the
    target, matching `session.peer_roster`'s own convention exactly.
    """
    override = params.get("repo_root") if isinstance(params, dict) else None
    target_root = override if isinstance(override, str) and override else os.getcwd()

    sid_override = params.get("caller_session_id") if isinstance(params, dict) else None
    caller_session_id: Optional[str] = (
        sid_override if isinstance(sid_override, str) and sid_override else None
    )
    if caller_session_id is None:
        caller_session_id = group_em_read_pass.caller_session_id()

    result: dict[str, Any] = {}

    now_epoch = time.time()
    result["as_of"] = group_em_watch_heartbeat.iso_instant(now_epoch)

    prompt_id = _str_param(params, "prompt_id")
    entry_evidence = _str_param(params, "entry_evidence")
    # Exactly one proof: a prompt_id, or entry_evidence "home-start".
    one_proof = (prompt_id is None) != (entry_evidence is None)
    if caller_session_id and not (
        one_proof
        and entry_evidence in (None, group_em_human_entry.HOME_START)
        and group_em_human_entry.valid_session_id(caller_session_id)
    ):
        return _refusal(result, caller_session_id, group_em_human_entry.REFUSAL_MESSAGE)

    nomination_outcome = (
        _run_nomination(
            target_root, caller_session_id, _str_param(params, "note"), _str_param(params, "operator"),
            prompt_id, entry_evidence, _resolved_peer_name(params, caller_session_id),
        )
        if caller_session_id
        else (None, "no-caller-session-id")
    )
    if isinstance(nomination_outcome[1], _Refused):
        return _refusal(result, caller_session_id, str(nomination_outcome[1]))
    _leg(result, "nomination", nomination_outcome)
    nomination_value = nomination_outcome[0]

    # ORDER IS LOAD-BEARING: Group-EM, then roster, then digest. A REFUSED Group-EM --
    # `claimed` false, whether the incumbent is live or dead -- stops here, before the
    # roster leg even runs, not just before the digest. `send_pass.build_send_digest`
    # arms each emitted peer's cooldown as it emits; a session with no standing to hold
    # the Group-EM must not burn that throttle state on peers it had no right to offer.
    # Roster and digest are reported ABSENT with a reason, distinguishable from "ran and
    # found nothing" -- never an empty list, never a partially-built digest.
    group_em_refused = isinstance(nomination_value, dict) and nomination_value.get("claimed") is False
    result["standing"] = build_standing(nomination_value, caller_session_id, nomination_outcome[1])

    if group_em_refused:
        return result

    if caller_session_id:
        _release_notices(target_root, caller_session_id, nomination_value, result["standing"])

    try:
        box_sessions: Optional[list] = group_em_read_pass.fetch_live_agents(
            Path(target_root), box_wide=True, raise_on_failure=True, raise_on_empty_snapshot=True
        )
    except Exception:  # noqa: BLE001
        box_sessions = None

    agents = None if box_sessions is None else [
        row for row in box_sessions
        if not group_em_read_pass.is_eval_sandbox_peer(row)
        and not (
            row.get("provider") == "codex"
            and (
                row.get("role") == "subagent"
                or row.get("parentSessionId")
                or not machinery_paths.safe_session_id(row.get("sessionId"))
            )
        )
    ]

    roster, roster_excluded, roster_error = _run_roster_and_excluded(
        target_root, caller_session_id, agents
    )
    result["roster"] = roster
    result["roster_excluded"] = roster_excluded
    if roster_error is not None:
        result["roster_error"] = roster_error
        result["roster_excluded_error"] = roster_error

    _leg(result, "roster_considered", _run_roster_considered(agents, caller_session_id))

    _leg(result, "digest", _run_digest(target_root, roster, caller_session_id))

    _leg(result, "teammates", _run_teammates(target_root, caller_session_id, box_sessions))

    if caller_session_id:
        stamp_error = _stamp_entry_heartbeat(
            target_root, caller_session_id, result.get("digest"), now_epoch
        )
        if stamp_error is not None:
            result["heartbeat_error"] = stamp_error

    _leg(result, "watch_liveness", _run_watch_liveness(target_root, now_epoch))

    _leg(
        result,
        "baseline",
        _run_baseline(target_root, agents, caller_session_id)
        if caller_session_id
        else (None, "no-caller-session-id"),
    )

    return result
