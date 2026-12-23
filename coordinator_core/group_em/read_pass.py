"""Enumerate and classify this repo's live peer sessions for the Group EM read pass.

PURPOSE. This is the in-plane port of the Group EM read pass: it lists the
other sessions running against this repo, classifies each with agent-klabauter's own
`coordinator_core.session.receiver_state.read_receiver_state` reader where a
stored record exists, falls back to the live in-engine peer roster's status
plus a bounded transcript-tail read otherwise, and returns a bounded
candidate roster for a human to look at. Ported from the coordinator-content-repo sibling
repo's `coordinator/skills/group-em/read_pass.py` (read-only source, never
imported from; resolve via the machine-local repo registry, not a hardcoded
path) per `docs/plans/2026-08-30-group-em-entry-fires-one-warm-op.md` chunk
C1, layered over the already-live `session.peer_roster` read (chunk C6) in
place of a second `claude agents --json` enumeration. The one required
behaviour change from the source: the reader leg no longer imports
`coordinator.lib.receiver_state_reader` (a cross-plane import into
Coordinator-content-repo) — it calls agent-klabauter's own `read_receiver_state(sid, cwd)` instead.

ENUMERATION SOURCE (chunk C6). `fetch_live_agents` used to spawn `claude
agents --json` as a child process on every call — measured 856-1536ms wall,
one interpreter start, on the Group EM entry path (over the 500ms brightline
by 2-3x on its own). It now calls
`coordinator_core.session.peer_roster.build_roster(repo_root=...)`, which
reads `harness_registry.snapshot()` in-process: zero subprocesses, ~42ms
wall. `build_roster` already filters to sessions whose `cwd` is within
`repo_root` and already marks `is_self` -- `enumerate_repo_peers` no longer
re-does either check by hand over raw agent dicts; it only applies the
caller-exclusion this module still owns (`exclude_session_id`), so the
caller never appears in its own roster even when `is_self` resolution is
`"unresolved"`. `PeerRow.status` carries the same raw `busy`/`idle`
vocabulary the classification ladder below branches on --
`harness_registry.RegistryRecord.status` is parsed as a display-only,
string-or-None passthrough of the harness's own record file, the same
source `claude agents --json` itself reads, never re-derived or translated
here. A `build_roster` failure degrades to `[]` (its own documented
contract), never a subprocess fallback -- reintroducing the spawn to cover a
registry-read failure would restore the exact cost this chunk removes.

READER SHAPE DIFFERENCE (the substance of this port). The source's reader
returns a dict with an explicit `verdict` of `"UNAVAILABLE"` when it has no
record for a peer, distinguishing "checked, nothing there" from "checked,
found PAUSED/PRODUCING/UNKNOWN". Agent-Klabauter's `read_receiver_state` instead
returns `None` for that same "nothing there" case (absent, unreadable, or
malformed record) and a raw stored record — `{"verdict": ..., "reason": ...,
...}`, with `verdict` always a bare `"PAUSED"` / `"PRODUCING"` / `"UNKNOWN"`
tag (never a compound "PAUSED:turn-ended" spelling) — otherwise. This module
maps `None` to the fallback leg identically to how the source mapped
`UNAVAILABLE` to it: the two are the same outcome under different spellings,
not a behaviour change. Agent-Klabauter's reader also takes no `now` parameter;
nothing in the classification ladder read that value.

NEGATIVE SPEC -- what this module deliberately does NOT do:

- **No shouldn't-be adjudication.** The output is a read-only candidate list.
  Nothing here judges whether a paused peer "should" have kept moving.
- **No send, no nudge, no write to any peer's state.** This module only reads
  the live peer roster, the receiver-state reader, and (bounded) transcript
  tails. Auto-send/nudge is a separate module (`send_pass`, not this one).
- **No CPU-delta leg.** No CPU-band signal is read or used anywhere in this
  module.
- **No dependence on `state`/`waitingFor`.** Neither field is read anywhere
  in this module's classification path.
- **No caching or batching of the enumeration read.** `fetch_live_agents`
  re-invokes `peer_roster.build_roster` on every call.
- **The caller never appears in its own roster.** `enumerate_repo_peers`
  drops the caller's own `sessionId` before classification runs.
- **No whole-transcript reads.** The fallback leg's tail read goes through
  `receiver_state.reduce_transcript_tail`, which seeks from the end and
  reads a bounded byte window -- never the full file.

CLASSIFICATION LADDER:

- The reader is tried first, per peer. Only when it has no record for THIS
  peer (`read_receiver_state` returns `None`) does the fallback leg run at
  all -- deliberately per-peer, not gated once on any repo-wide check.
- A reader `PAUSED` verdict is cross-checked against this same read pass's
  own live `peer_roster.build_roster` status for the peer: `status == "busy"`
  contradicts it, so the peer is reported (state `PAUSED`, reason
  `live-busy-contradicts-paused`) but never a candidate.
- A reader `PAUSED` verdict is ALSO cross-checked on the `idle` side, against
  the reader record's own `stamped_at` write time
  (state/audits/2026-08-30-group-em-cooldown-vs-candidacy-window.md's
  observed failure: a peer offered mid-turn on a ~3.5-minute-stale PAUSED
  snapshot while the harness read `idle` -- `live_status == "busy"` alone
  never catches this). If the snapshot is older than
  `STALE_SNAPSHOT_SECONDS` -- or its age cannot be established at all, e.g. a
  missing/unparseable `stamped_at` -- the peer is reported (state `PAUSED`,
  reason `stale-snapshot-unresolved`/`stale-snapshot-contradicts-paused`) but
  never a candidate. FAIL CLOSED: an indeterminate staleness is treated the
  same as a stale one, never the same as a fresh one. `STALE_SNAPSHOT_SECONDS`
  is pinned at the measured **p50 (108s)** turn-ended dwell from the cooldown
  audit above, not p75/p90 -- the audit's own observed failure was ~210s
  stale, which sits ABOVE p50 but BELOW p75 (274s); a p75+ threshold would
  have missed the exact case this guard exists to close.
- `busy` on the fallback leg is mapped straight to `STATE_PRODUCING`, never a
  candidate -- no transcript read needed.
- `idle` is NOT terminal on the fallback leg: `receiver_state.reduce_transcript_tail`
  + `receiver_state.classify` are called on the peer's own transcript, and the
  returned `Verdict` is mapped onto this module's `{state, reason}` spelling
  (`classify_fallback_status`). `STATE_PAUSED` is the only candidate outcome on
  this leg; `STATE_PRODUCING` and `STATE_UNKNOWN` are not.
- Any other harness status string classifies straight to `STATE_UNKNOWN`.
- A reader `PRODUCING` verdict is cross-checked against its own `stamped_at`
  using the SAME evidence the idle-side PAUSED guard above already reads --
  `_transcript_moved_since` -- never a second comparison and never against
  `now` (defect 4, state/dispatch-briefs/2026-08-31-the-group-em-tick-
  carries-standing-obligations/C7.md): `write_receiver_state` has exactly one
  writer (the Stop hook), so a session that stops taking turns leaves this
  verdict frozen forever with nothing to refresh it. If the peer's own
  transcript has grown since `stamped_at`, the frozen PRODUCING verdict no
  longer describes the peer and resolves to `STATE_UNKNOWN` -- NEVER
  `STATE_PAUSED` (a stale PRODUCING is "could not classify", not "guessed
  idle"). Because plain `STATE_UNKNOWN` rows are invisible to
  `build_candidate_roster`, this case is additionally marked
  `unclassifiable: True` and surfaced in the roster payload (reason
  `stale-producing-unresolved`) rather than silently dropped -- the exact gap
  that left a stopped peer invisible to the Group EM for over an hour.

CLASSIFIER COLLAPSE (overengineering review finding 1, 2026-08-30): this
module used to carry its own second bounded transcript reader and classifier
(`transcript_path_for` + `read_transcript_tail` + `classify_transcript_tail`,
a 40-line/64KB window, a three-case hardcoded type check) duplicating
`receiver_state.reduce_transcript_tail` + `receiver_state.classify`, which
were already public, in-plane, and strictly more capable: a 64-line/256KB
window, and an open-vocabulary ALLOW-LIST (walk past any unrecognised line
type, including `atis-latch`) rather than a closed set of type checks. The
KNOWN-GAP `atis-latch` blindness this module used to carry (a peer's real
last-substantive line pushed out of the narrower 40-line window by a burst of
`atis-latch` control lines, `state/audits/2026-08-30-group-em-classifier-
blindness.md` § 2-3) is closed by this collapse, not worked around: the wider
window is what recovers the real line, since both classifiers already walk
past an unrecognised type rather than stopping on it. Deleted with it: the
duplicated `stop_reason`-on-`end_turn` case this module's own commit c78a4570
had hand-copied from `receiver_state.py`'s ladder step 4 instead of calling
it -- the fallback leg now gets that case (and `away`/`asking-human`/
`tool-unanswered`, which the local copy never had at all) for free from the
shared ladder.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from coordinator_core import timestamps
from coordinator_core.group_em import box_registry
from coordinator_core.group_em import human_entry
from coordinator_core.group_em import remote_identity
from coordinator_core.group_em import remote_roster
from coordinator_core.session import peer_roster
from coordinator_core.session.receiver_state import activity_epoch_from_reduced
from coordinator_core.session.receiver_state import parse_iso_timestamp
from coordinator_core.session.receiver_state import classify as receiver_state_classify
from coordinator_core.session.receiver_state import read_receiver_state
from coordinator_core.session.receiver_state import reduce_transcript_tail

#: The peer is actively producing -- either the harness reports it executing
#: (`EXECUTING_STATUSES`), or an `idle` peer whose transcript tail shows live
#: conversational activity.
STATE_PRODUCING = "PRODUCING"

#: Harness statuses that each assert the same fact: this session is executing
#: right now. `busy` is the general one; `shell` is the narrower claim that the
#: session is inside a shell call, and it reaches this module ONLY from the
#: registry -- `claude agents --json` collapses it into `busy`, so a reader
#: sampling that surface cannot see the arm is missing.
#:
#: Measured 2026-09-02 on this box: 5 of 28 live sessions sat in `shell`,
#: including two of three agent-klabauter peers, and every one of them fell
#: through to `unrecognized-status:shell` -> `STATE_UNKNOWN`. Plain UNKNOWN
#: rows are invisible to the parked derivation, so ~18% of the fleet was in a
#: status the ladder had no rung for -- not misclassified, unclassifiable.
#:
#: The under-read is safe in one direction only (an executing peer is never
#: falsely reported parked) and that is exactly why it survived: the sensor
#: looked healthy while it had stopped answering for a fifth of its input.
EXECUTING_STATUSES = frozenset({"busy", "shell"})

STATE_PAUSED = "PAUSED"

STATE_UNKNOWN = "UNKNOWN"

STALE_SNAPSHOT_SECONDS = 108

_PATH_SEP_RE = re.compile(r"[/\\:]")


def _parse_iso_stamp(value: Any) -> Optional[datetime]:
    parsed = parse_iso_timestamp(value)
    return parsed


def _staleness_seconds(stamped_at: Any, now: Optional[datetime]) -> Optional[float]:
    """Seconds between `stamped_at` and `now`, or `None` when undeterminable.

    `None` covers: unparseable/missing `stamped_at`, or a negative delta
    (clock skew / a stamp claiming to be from the future) -- neither is
    trustworthy staleness evidence, so both fail closed to "unknown" rather
    than "fresh". Callers treat `None` the same as "stale" (see
    `STALE_SNAPSHOT_SECONDS`'s docstring) -- never the same as "known fresh".
    """
    stamp_dt = _parse_iso_stamp(stamped_at)
    if stamp_dt is None:
        return None
    reference = now if now is not None else datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    delta = (reference - stamp_dt).total_seconds()
    if delta < 0:
        return None
    return delta


def caller_session_id(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    if env is None:
        from coordinator_core.session import core
        from coordinator_core.session.caller_env import effective_caller_env

        return effective_caller_env().get("CLAUDE_CODE_SESSION_ID") or core.attributable_session_id() or None
    return env.get("CLAUDE_CODE_SESSION_ID")


def fetch_live_agents(
    repo_root: str,
    *,
    raise_on_failure: bool = False,
    raise_on_empty_snapshot: bool = False,
    box_wide: bool = False,
) -> list[dict[str, Any]]:
    rows = peer_roster.build_roster(
        repo_root=repo_root,
        box_wide=box_wide,
        raise_on_failure=raise_on_failure,
        raise_on_empty_snapshot=raise_on_empty_snapshot,
    )
    agents = []
    for row in rows:
        agent = {
            "sessionId": row.session_id,
            "status": row.status,
            "cwd": row.cwd,
            "name": row.name,
            "role": row.role,
        }
        running = getattr(row, "running_seconds", None)
        if running is not None:
            agent["runningSeconds"] = running
        agents.append(agent)
    return agents


def box_wide_sessions() -> list[dict[str, Any]]:
    """The box-wide live roster as `PeerRow` dicts, refusing an unreadable or empty snapshot (raises).

    One build serves a tick's publish and its poll: pass the result as `sessions=` to
    `remote_roster.publish_due` and `live_peers`.
    """
    import dataclasses

    return [
        dataclasses.asdict(row)
        for row in peer_roster.build_roster(
            box_wide=True, raise_on_failure=True, raise_on_empty_snapshot=True
        )
    ]


def _cwd_within_repo(cwd: Optional[str], repo_root: str) -> bool:
    """True when ``cwd`` is ``repo_root`` or beneath it, compared on realpath-normalised paths."""
    if not cwd:
        return False

    def norm(path: str) -> str:
        return os.path.normcase(os.path.normpath(os.path.realpath(path)))

    norm_cwd, norm_root = norm(cwd), norm(repo_root)
    return norm_cwd == norm_root or norm_cwd.startswith(norm_root + os.sep)


def agents_from_sessions(
    sessions: Iterable[Mapping[str, Any]], repo_root: str, box_wide: bool = False
) -> list[dict[str, Any]]:
    """`fetch_live_agents`' row shape from already-built box-wide rows, repo-filtered by the same cwd predicate as `peer_roster` unless `box_wide`."""
    agents = []
    for row in sessions:
        if not (box_wide or _cwd_within_repo(row.get("cwd"), repo_root)):
            continue
        agent = {
            "sessionId": row.get("session_id"),
            "status": row.get("status"),
            "cwd": row.get("cwd"),
            "name": row.get("name"),
        }
        if row.get("running_seconds") is not None:
            agent["runningSeconds"] = row["running_seconds"]
        for field in ("role", "parentSessionId"):
            if row.get(field):
                agent[field] = row[field]
        agents.append(agent)
    return agents


def read_remote_snapshot(directory: Optional[Path] = None) -> dict[str, dict[str, Any]]:
    """``remote_roster.read_snapshot`` over the primary ``state/group-em``; ``{}`` on any failure.

    File reads only, never a spawn. ``{}`` is not "no remote boxes": a caller diffing
    sessions across ticks must treat a box absent from the result as unreadable.
    """
    try:
        base = Path(directory) if directory is not None else box_registry._group_em_dir()
        return remote_roster.read_snapshot(base)
    except Exception:
        return {}


def unreachable_boxes(snapshot: Mapping[str, Mapping[str, Any]]) -> frozenset:
    """Box ids whose snapshot is present but not ``reachable``."""
    return frozenset(box for box, entry in snapshot.items() if not entry.get("reachable"))


def ended_keys(snapshot: Mapping[str, Mapping[str, Any]]) -> frozenset:
    """Peer keys each reachable box of ``snapshot`` lists in its own ``ended`` entries.

    The owning box's positive end signal; an unreachable box contributes none and a malformed
    entry is skipped.
    """
    return _ended_key_set(snapshot, headless_only=False)


def ended_worker_keys(snapshot: Mapping[str, Mapping[str, Any]]) -> frozenset:
    """The subset of ``ended_keys`` whose owning box marked the departed session ``headless``.

    A worker's departure is not a GONE event; the mark is the owning box's own transcript
    evidence, so no transcript is read here.
    """
    return _ended_key_set(snapshot, headless_only=True)


def _ended_key_set(snapshot: Mapping[str, Mapping[str, Any]], headless_only: bool) -> frozenset:
    keys = set()
    for box_id, entry in snapshot.items():
        if not entry.get("reachable"):
            continue
        for ended in entry.get("ended") or []:
            if not isinstance(ended, Mapping):
                continue
            if headless_only and ended.get("headless") is not True:
                continue
            try:
                keys.add(remote_identity.peer_key(box_id, ended.get("session_id")))
            except ValueError:
                continue
    return frozenset(keys)


def _box_labelled_name(name: Any, box_id: str) -> Optional[str]:
    """``name@box_id`` for a non-empty string name, else ``None``."""
    if isinstance(name, str) and name:
        return f"{name}@{box_id}"
    return None


def remote_peer_rows(snapshot: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One roster row per session in every reachable box of ``snapshot``.

    Rows share the local row shape (``sessionId``/``status``/``cwd``/``name``) plus
    ``box_id``, ``peerKey``, ``address``, ``remote: True`` and ``nameAtBox``
    (``name@box_id``, ``None`` when nameless; the bare ``name`` is unchanged); a session
    without a usable id is skipped.
    """
    rows: list[dict[str, Any]] = []
    for box_id, entry in snapshot.items():
        if not entry.get("reachable"):
            continue
        for session in entry.get("sessions") or []:
            if not remote_roster.is_top_level_row(session):
                continue
            sid = session.get("session_id")
            try:
                key = remote_identity.peer_key(box_id, sid)
            except ValueError:
                continue
            row = {
                "sessionId": sid,
                "status": session.get("status"),
                "cwd": session.get("cwd"),
                "name": session.get("name"),
                "nameAtBox": _box_labelled_name(session.get("name"), box_id),
                "address": session.get("address"),
                "box_id": box_id,
                "peerKey": key,
                "remote": True,
            }
            if session.get("role"):
                row["role"] = session["role"]
            if session.get("headless") is True:
                row["headless"] = True
            rows.append(row)
    return rows


def live_peers(
    repo_root: str,
    exclude_session_ids: Iterable[Optional[str]] = (),
    box_wide: bool = False,
    include_remote: bool = True,
    snapshot: Optional[Mapping[str, Mapping[str, Any]]] = None,
    sessions: Optional[Iterable[Mapping[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """The live roster both `watch` and `idle_report` enumerate peers from.

    Refuses an unreadable or empty snapshot (raises) so one bad read is never
    a fleet of departed peers. Eval-sandbox children are dropped; each
    `exclude_session_ids` entry is removed by exact session id.

    Every row carries `box_id`, `nameAtBox` and `peerKey` (`<box_id>:<session_id>`): local rows
    the local box id, remote rows (`include_remote`, from `snapshot` or a fresh
    `read_remote_snapshot()`) their own box id and `remote: True`. The local-registry
    refusals above guard the local read only; an unreachable remote box contributes no
    rows, and a caller diffing ticks must hold its sessions (see `unreachable_boxes`).

    `sessions` is the caller's already-built `box_wide_sessions()` rows, used in place of a
    roster build (never refetched); the refusals above were the caller's at build time.
    """
    if sessions is not None:
        agents = agents_from_sessions(sessions, repo_root, box_wide)
    else:
        agents = fetch_live_agents(
            repo_root,
            raise_on_failure=True,
            raise_on_empty_snapshot=True,
            **({"box_wide": True} if box_wide else {}),
        )
    local_id = box_registry.local_box_id()
    agents = [
        dict(agent, box_id=local_id, nameAtBox=_box_labelled_name(agent.get("name"), local_id))
        for agent in agents
        if remote_roster.is_top_level_row(agent)
    ]
    for agent in agents:
        sid = agent.get("sessionId")
        if isinstance(sid, str) and sid:
            agent["peerKey"] = remote_identity.peer_key(local_id, sid)
    if include_remote:
        agents = agents + remote_peer_rows(
            snapshot if snapshot is not None else read_remote_snapshot()
        )
    peers = [
        a for a in agents if not is_eval_sandbox_peer(a) and not is_headless_worker_peer(a)
    ]
    for session_id in exclude_session_ids:
        if session_id is not None:
            peers = enumerate_repo_peers(peers, session_id)
    return peers


_EVAL_SANDBOX_DIR_RE = re.compile(r"^w-[0-9a-f]{12}$")


def is_eval_sandbox_peer(agent: Mapping[str, Any]) -> bool:
    """True for a headless `claude -p` child of an experiments eval cell.

    Recognised from the row's own `cwd`: any path component (either
    separator, any case) shaped `w-<12 hex>` is the cell's sandbox dir. Such a
    child is not a peer -- it never parks for a Group-EM and its name suffix
    flips while its session id stays.
    """
    cwd = agent.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        return False
    return any(
        _EVAL_SANDBOX_DIR_RE.match(part.lower()) for part in re.split(r"[/\\]", cwd)
    )


_HEADLESS_VERDICTS: dict[str, bool] = {}


def is_headless_worker_peer(
    agent: Any,
    projects_root: Optional[Path] = None,
    codex_root: Optional[Path] = None,
) -> bool:
    """True when the local session's first transcript entry records a non-interactive launch.

    ``agent`` is a roster row or a bare/box-prefixed session id. True only for an entry with no
    ``contradiction`` whose ``entrypoint`` is a non-empty string other than ``cli`` (``sdk-cli``,
    ``codex:...``). A local row whose own record carries a worker role (``remote_roster.NON_SESSION_ROLES``)
    or a ``parentSessionId`` is a worker without a transcript read. A remote row is a worker only when its
    publishing box marked it ``headless``. A missing or
    unreadable transcript, a ``None`` entrypoint or a contradiction is False: a row is dropped on positive headless evidence only. Only a definite
    verdict is cached by session id; a missing transcript is re-read on the next call.
    """
    local_id = box_registry.local_box_id()
    if isinstance(agent, Mapping):
        row_box = agent.get("box_id")
        if isinstance(row_box, str) and row_box and row_box != local_id:
            return agent.get("headless") is True
        if agent.get("role") in remote_roster.NON_SESSION_ROLES or agent.get("parentSessionId"):
            return True
        raw = agent.get("sessionId")
    else:
        raw = agent
    if not isinstance(raw, str) or not raw:
        return False
    box, session_id = remote_identity.parse_key(raw, local_id)
    if box != local_id or not session_id:
        return False
    cached = _HEADLESS_VERDICTS.get(session_id)
    if cached is not None:
        return cached
    try:
        entry = human_entry.earliest_cwd_entry(session_id, projects_root, codex_root)
    except Exception:
        return False
    if not entry or entry.get("contradiction"):
        return False
    entrypoint = entry.get("entrypoint")
    if not isinstance(entrypoint, str) or not entrypoint:
        return False
    verdict = entrypoint != "cli"
    _HEADLESS_VERDICTS[session_id] = verdict
    return verdict


def enumerate_repo_peers(
    agents: list[dict[str, Any]],
    exclude_session_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    peers = []
    for agent in agents:
        session_id = agent.get("sessionId")
        if exclude_session_id is not None and session_id == exclude_session_id:
            continue
        peers.append(agent)
    return peers


def _transcript_path_for(session_id: str, cwd: str) -> str:
    projects_root = os.path.join(os.path.expanduser("~"), ".claude", "projects")
    encoded_cwd = _PATH_SEP_RE.sub("-", cwd)
    return os.path.join(projects_root, encoded_cwd, f"{session_id}.jsonl")


def _transcript_mtime_epoch(session_id: str, cwd: str) -> Optional[float]:
    """When this peer last wrote to its transcript, as an epoch float.

    The one place that turns a session id into a transcript mtime -- which is
    NOT this module's activity clock. Review:
    coordinator:overengineering-reviewer -- this docstring used to argue its
    shape from "two callers want that number for DIFFERENT questions", and
    both of those callers were rerouted through
    `transcript_activity_epoch` by the change that demoted mtime. What
    remains is one number with one job: the upper bound
    `transcript_activity_epoch` falls back to when no record in the tail
    carries a timestamp. Not evidence of activity, and never promoted to it.

    NEGATIVE SPEC: `None` means the mtime could not be established (absent or
    unreadable transcript), and it must never be read as "has not moved" or
    as an age of zero. Absence of evidence is not evidence of stillness --
    every caller here fails toward leaving its existing verdict standing.
    """
    try:
        return os.path.getmtime(_transcript_path_for(session_id, cwd))
    except OSError:
        return None


def transcript_activity_epoch(session_id: str, cwd: str) -> tuple[Optional[float], bool]:
    reduced, _unparseable, _cap = reduce_transcript_tail(_transcript_path_for(session_id, cwd))
    epoch = activity_epoch_from_reduced(reduced)
    if epoch is not None:
        return epoch, True
    return _transcript_mtime_epoch(session_id, cwd), False


def _transcript_moved_since(
    session_id: str, cwd: str, stamp_dt: Optional[datetime]
) -> Optional[bool]:
    """Has this peer written to its transcript since `stamp_dt`?

    The evidence question behind the idle-side stale-snapshot guard: an old
    snapshot is only misleading if the peer ACTED after it was written. A
    parked session's snapshot ages without the session moving; a mid-turn
    session's transcript keeps growing. Comparing the two separates the case
    the guard exists to catch from the case it was accidentally suppressing.

    Returns True (moved since), False (has not moved), or None when that
    cannot be established -- an unreadable/absent transcript, an unparseable
    stamp, or a transcript whose tail carries no timestamped record and whose
    mtime has run PAST the stamp. That last case used to answer True from file
    mtime, which is not an activity clock (`transcript_activity_epoch`): a
    bookkeeping rewrite moved mtime past the stamp and this reported "the peer
    acted" for a peer that had done nothing, suppressing exactly the candidate
    the guard was reinstating. An untrusted mtime that has NOT passed the
    stamp still answers False -- see the one-directional-bias note at that
    branch. `None` is never read as "has not moved": the caller
    leaves the age verdict standing, so this can only ever REINSTATE a
    candidate on positive evidence of stillness, never admit one on the
    absence of evidence.
    """
    if stamp_dt is None:
        return None
    activity_epoch, trusted = transcript_activity_epoch(session_id, cwd)
    if activity_epoch is None:
        return None
    if trusted:
        return activity_epoch > stamp_dt.timestamp()
    # The untrusted (mtime) fallback
    # is barred from answering "moved", never from answering "has not moved".
    # The bias is ONE-DIRECTIONAL: a bookkeeping rewrite can only push mtime
    # forward, and any real write is at or before it, so `mtime <= stamp`
    # bounds the peer's true last activity at or before the stamp too -- real
    # evidence of stillness, and the reinstatement case a blanket `None` here
    # silently gave up. Only the forward direction is unsafe, because that is
    # the one a rewrite can manufacture.
    if activity_epoch <= stamp_dt.timestamp():
        return False
    return None


def classify_fallback_status(
    status: Any,
    reduced_lines: Optional[list] = None,
    *,
    now_epoch: Optional[float] = None,
    transcript_activity_epoch: Optional[float] = None,
) -> tuple[str, str]:
    """Map a raw harness `status` string (plus, for `idle`, the peer's already-reduced
    transcript tail) to the fallback ladder's `(state, reason)`.

    The `idle` arm calls `receiver_state.classify` directly on `reduced_lines`
    (a list of `receiver_state._ReducedLine`, from `receiver_state.reduce_transcript_tail`)
    rather than carrying a second classifier -- see the module docstring's CLASSIFIER
    COLLAPSE note. `delegation_evidence` is always passed `False`: this module has no
    delegation signal to offer and none of its own negative spec (no CPU-delta leg, no
    `state`/`waitingFor` dependence) changes by declining to guess one.

    The two fall-through arms are distinct facts and are reported as such. A
    falsy `status` is ABSENT -- normal for a session too new to have written
    `receiver-state.json` -- and reads `status-absent`. A non-empty value with
    no arm is genuinely unrecognized and reads `unrecognized-status:<value>`,
    naming the value so the next reader knows which arm is missing rather than
    re-deriving it from a transcript.
    """
    if status in EXECUTING_STATUSES:
        return STATE_PRODUCING, f"status-{status}"
    if status == "idle":
        verdict = receiver_state_classify(
            reduced_lines or [],
            now_epoch=now_epoch if now_epoch is not None else datetime.now(timezone.utc).timestamp(),
            transcript_activity_epoch=transcript_activity_epoch,
            delegation_evidence=False,
        )
        if verdict.verdict == "PRODUCING":
            return STATE_PRODUCING, f"tail-{verdict.reason}"
        if verdict.verdict == "PAUSED":
            return STATE_PAUSED, f"tail-{verdict.reason}"
        return STATE_UNKNOWN, "tail-unresolved"
    if not status:
        return STATE_UNKNOWN, "status-absent"
    return STATE_UNKNOWN, f"unrecognized-status:{status}"


def _classify_remote(peer: dict[str, Any], session_id: str) -> dict[str, Any]:
    """A remote row's verdict from its snapshot status alone: its transcript is on another box.

    Executing statuses read PRODUCING. `idle` stays UNKNOWN and never a candidate: the
    local ladder separates a parked `idle` from a mid-turn one by the transcript tail,
    which a remote row cannot offer, and the harness `idle` alone is the unreliable
    signal that ladder exists to cross-check.
    """
    status = peer.get("status")
    if status in EXECUTING_STATUSES:
        state, reason = STATE_PRODUCING, f"remote-status-{status}"
    elif status == "idle":
        state, reason = STATE_UNKNOWN, "remote-status-idle-unverified"
    elif not status:
        state, reason = STATE_UNKNOWN, "status-absent"
    else:
        state, reason = STATE_UNKNOWN, f"unrecognized-status:{status}"
    return {
        "session_id": session_id,
        "source": "remote",
        "state": state,
        "reason": reason,
        "candidate": False,
        "unclassifiable": False,
        "contradicted": False,
        "cwd": peer.get("cwd"),
        "box_id": peer.get("box_id"),
        "peerKey": peer.get("peerKey"),
    }


def classify_peer(
    repo_root: str,
    peer: dict[str, Any],
    now: Optional[datetime] = None,
    read_tail: Optional[Callable[[str, str], list]] = None,
) -> dict[str, Any]:
    """One peer in, one verdict out -- the preference check itself.

    Calls the receiver-state reader first. Only when that reader has no
    stored record for THIS peer (`read_receiver_state` returns `None` --
    the in-plane equivalent of the source's `UNAVAILABLE` verdict) does this
    fall back to the `peer_roster.build_roster` status leg -- deliberately
    per-peer, not gated once on any repo-wide check.

    `now` is not passed to `read_receiver_state` -- the raw stored-record
    reader takes no staleness parameter -- but IS used by this function
    itself (test-injection point) to evaluate the reader record's own
    `stamped_at` against `STALE_SNAPSHOT_SECONDS` on the `idle` cross-check
    below (module docstring's mid-turn/idle-side note). `None` (the default)
    resolves to `datetime.now(timezone.utc)` at evaluation time.

    A peer with no `sessionId` at all cannot be keyed against either the
    reader or a transcript, and is `UNKNOWN` rather than reaching either.

    `read_tail` is the fallback leg's test-injection seam: `(session_id, cwd) ->
    reduced_lines`, standing in for `receiver_state.reduce_transcript_tail`
    (module docstring's CLASSIFIER COLLAPSE note) without touching disk in a
    test.
    """
    session_id = peer.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        return {
            "session_id": session_id,
            "source": "fallback",
            "state": STATE_UNKNOWN,
            "reason": "no-session-id",
            "candidate": False,
            "unclassifiable": False,
            "contradicted": False,
            "cwd": peer.get("cwd"),
        }

    if peer.get("remote"):
        return _classify_remote(peer, session_id)

    reader_record = read_receiver_state(session_id, repo_root)
    if reader_record is not None:
        reader_verdict = reader_record.get("verdict")
        reader_reason = reader_record.get("reason")
        live_status = peer.get("status")

        live_busy_contradicts = (
            reader_verdict == STATE_PAUSED and live_status in EXECUTING_STATUSES
        )

        # Idle-side close (defect B): a stale PAUSED snapshot with harness
        # `idle` is exactly the failure mode `live_busy_contradicts` cannot
        # see -- the audit's peer 30342983 was mid-turn while the harness read
        # `idle`, so live status is NOT trustworthy corroboration here.
        # Staleness is measured against the reader record's OWN write time
        # (`stamped_at`) -- never a status field -- and an indeterminate
        # staleness fails CLOSED (never a candidate), same as an
        # over-threshold one. See `STALE_SNAPSHOT_SECONDS`'s docstring for the
        # p50 pin.
        #
        # AGE ALONE IS NOT THE QUESTION (2026-08-30). Age was standing in for
        # "has this peer done anything since the snapshot?", and it answers
        # that question wrongly in one direction: `receiver-state.json` is
        # written by the peer's Stop hook at turn end, so a genuinely PARKED
        # peer's snapshot does nothing but age. Past 108s every such peer was
        # disqualified permanently, and the longer one sat stuck the more
        # certain the roster was to hide it -- measured live on this box, the
        # roster oscillated 0 -> 3 -> 0 across consecutive ticks and read
        # empty while five peers sat idle, one blocked for hours on a gate
        # only the Group EM could clear.
        #
        # The transcript answers it directly. A peer that has written nothing
        # since its snapshot has not moved, however old the snapshot is; a
        # peer whose transcript is NEWER than its snapshot has acted since,
        # which is the mid-turn case defect B exists to catch and catches it
        # on evidence rather than on elapsed time. Fail-closed is preserved
        # end to end: an unreadable transcript mtime leaves the age verdict
        # standing, and an unresolvable `stamped_at` is still never a
        # candidate.
        staleness = None
        stale_idle_contradicts = False
        if reader_verdict == STATE_PAUSED and live_status == "idle":
            staleness = _staleness_seconds(reader_record.get("stamped_at"), now)
            stale_idle_contradicts = staleness is None or staleness > STALE_SNAPSHOT_SECONDS
            if stale_idle_contradicts and staleness is not None:
                stamp_dt = _parse_iso_stamp(reader_record.get("stamped_at"))
                moved = _transcript_moved_since(
                    session_id, peer.get("cwd") or repo_root, stamp_dt
                )
                if moved is False:
                    stale_idle_contradicts = False

        contradicted = live_busy_contradicts or stale_idle_contradicts
        if live_busy_contradicts:
            reason = "live-busy-contradicts-paused"
        elif stale_idle_contradicts:
            reason = (
                "stale-snapshot-unresolved"
                if staleness is None
                else "stale-snapshot-contradicts-paused"
            )
        else:
            reason = reader_reason

        # Defect 4 close: a frozen PRODUCING verdict (typically the step-7
        # delegation override, `classify`'s "delegated (overrides ...)"
        # reason) is never rewritten once the session stops taking turns --
        # `write_receiver_state` has exactly one writer, the Stop hook, and a
        # stopped session never fires it again. Freshness is knowable from
        # the SAME evidence bd96b64b already reads for the idle-side PAUSED
        # guard above (`_transcript_moved_since`: has the peer's own
        # transcript grown since `stamped_at`?) -- reused verbatim, not a
        # second comparison, and never against `now` (a clock threshold is
        # exactly what bd96b64b replaced). A transcript that kept moving
        # after the verdict was frozen is positive evidence the frozen
        # PRODUCING snapshot no longer describes the peer's current state.
        #
        # NEGATIVE SPEC: this must resolve to UNKNOWN, never PAUSED -- a
        # stale PRODUCING is "could not classify", not "guessed idle". And
        # UNKNOWN alone is invisible to `build_candidate_roster` (only
        # `candidate: True` rows survive), so this is surfaced as an
        # explicit `unclassifiable: True` row instead of a silent drop --
        # the Group EM is told "no verdict, and why" rather than nothing.
        if reader_verdict == STATE_PRODUCING:
            stamp_dt = _parse_iso_stamp(reader_record.get("stamped_at"))
            moved = _transcript_moved_since(
                session_id, peer.get("cwd") or repo_root, stamp_dt
            )
            if moved is True:
                return {
                    "session_id": session_id,
                    "source": "reader",
                    "state": STATE_UNKNOWN,
                    "reason": (
                        "stale-producing-unresolved (frozen "
                        f"{reader_reason!r} at stamped_at="
                        f"{timestamps.with_age(reader_record.get('stamped_at'))}"
                        ", transcript "
                        "active since)"
                    ),
                    "candidate": False,
                    "unclassifiable": True,
                    "contradicted": False,
                    "cwd": peer.get("cwd"),
                }

        return {
            "session_id": session_id,
            "source": "reader",
            "state": reader_verdict,
            "reason": reason,
            "candidate": reader_verdict == STATE_PAUSED and not contradicted,
            "unclassifiable": False,
            "contradicted": contradicted,
            "cwd": peer.get("cwd"),
        }

    status = peer.get("status")
    reduced_lines: list = []
    activity_epoch: Optional[float] = None
    if status == "idle":
        cwd = peer.get("cwd") or repo_root
        if read_tail is not None:
            reduced_lines = read_tail(session_id, cwd)
        else:
            transcript_path = _transcript_path_for(session_id, cwd)
            reduced_lines, _any_unparseable, _cap_reached = reduce_transcript_tail(transcript_path)
        activity_epoch = activity_epoch_from_reduced(list(reduced_lines or []))
        if activity_epoch is None and read_tail is None:
            activity_epoch = _transcript_mtime_epoch(session_id, cwd)

    now_epoch = (now if now is not None else datetime.now(timezone.utc)).timestamp()
    state, reason = classify_fallback_status(
        status,
        reduced_lines,
        now_epoch=now_epoch,
        transcript_activity_epoch=activity_epoch,
    )

    return {
        "session_id": session_id,
        "source": "fallback",
        "state": state,
        "reason": reason,
        "candidate": state == STATE_PAUSED,
        "unclassifiable": False,
        "contradicted": False,
        "cwd": peer.get("cwd"),
        "activity_epoch": activity_epoch,
    }


def build_roster(
    repo_root: str,
    agents: Optional[list[dict[str, Any]]] = None,
    caller_session_id_value: Optional[str] = None,
    now: Optional[datetime] = None,
    read_tail: Optional[Callable[[str, str], list[str]]] = None,
) -> list[dict[str, Any]]:
    """The FULL classified peer population for `repo_root` -- every peer this
    pass enumerated, with its verdict, admitted or not.

    THE NAME IS A CROSS-PLANE CONTRACT, not a convenience alias. The doctrine
    plane's `coordinator/skills/group-em/SKILL.md` specifies
    `build_roster(repo_root)` for the classified population and
    `build_candidate_roster(repo_root)` for the paused-only shortlist, and its
    Send-pass section specifies that the digest runs over THIS function's full
    population, explicitly not the shortlist. `group-em-enter.py` calls it by
    that name. Until now the engine exported only the shortlist, so the call
    raised `AttributeError` and entry's leg-level degradation rendered it as
    `Roster: 0 peer(s), 0 candidate(s)` -- reported on two repos the same day,
    each with four live peers.

    An empty list here means "enumerated, nobody present". It must never be
    how a raised leg looks: a caller that cannot tell those apart is the
    silent-zero this roster exists to remove (SKILL.md § Send pass -- a digest
    of 0 says "quiet fleet" and "nobody was ever enumerated" identically).
    """
    if agents is None:
        agents = fetch_live_agents(repo_root)
    if caller_session_id_value is None:
        caller_session_id_value = caller_session_id()

    peers = enumerate_repo_peers(agents, caller_session_id_value)
    return [
        classify_peer(repo_root, peer, now=now, read_tail=read_tail) for peer in peers
    ]


def is_admitted(verdict: Mapping[str, Any]) -> bool:
    return bool(verdict["candidate"] or verdict.get("unclassifiable") or verdict.get("contradicted"))


def build_candidate_roster(
    repo_root: str,
    agents: Optional[list[dict[str, Any]]] = None,
    caller_session_id_value: Optional[str] = None,
    now: Optional[datetime] = None,
    read_tail: Optional[Callable[[str, str], list[str]]] = None,
) -> list[dict[str, Any]]:
    """Present the bounded candidate population, plus any peer this pass
    could not classify at all.

    Read-only end to end: enumerates via `fetch_live_agents` (or the injected
    `agents`, for tests), classifies each surviving peer, and returns the
    verdicts marked `candidate` UNION the verdicts marked `unclassifiable`
    UNION the verdicts marked `contradicted` (defect 4: a stale, frozen
    PRODUCING reader verdict -- see `classify_peer`'s reader leg; C4,
    state/dispatch-briefs/2026-09-01-the-crowns-standing-surfaces-report-
    themselves/C4.md: a `PAUSED` verdict the live status or transcript
    contradicts). A plain `STATE_PRODUCING` or `STATE_UNKNOWN` peer that
    classify_peer could NOT further distinguish is still never included
    here, and the three rows are never folded into each other -- callers
    branch on `candidate` to decide nudge eligibility, on `unclassifiable`
    to decide whether "no row for this peer" would have been a silent drop
    rather than a genuine all-clear, and on `contradicted` so `send_pass`
    can report an upstream exclusion instead of it vanishing with no trace.
    This is a candidate list for a human to adjudicate, not a filtered
    verdict about who "shouldn't" be paused.
    """
    verdicts = build_roster(
        repo_root,
        agents=agents,
        caller_session_id_value=caller_session_id_value,
        now=now,
        read_tail=read_tail,
    )
    return [verdict for verdict in verdicts if is_admitted(verdict)]
