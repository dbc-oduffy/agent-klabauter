"""coordinator_core.group_em.watch -- the standing watch (chunk C2, plan
`docs/plans/2026-08-31-the-group-em-tick-carries-standing-obligations.md`).

PURPOSE. A naked-Python (3.11+) runnable the Group EM session arms once with
the harness `Monitor` tool. Once armed it runs for the life of the session
(`persistent: true`, replacing `notify_when_idle` rather than re-arming it --
see the C2 dispatch brief's "HOW WITHOUT OPERATOR MEMORY IS ACTUALLY
DISCHARGED" section) and emits one stdout line per PARKED transition. Each
stdout line becomes a `Monitor` notification, so the filter IS the contract:
this module emits only what the Group EM would act on.

WHY THIS EXISTS. `/group-em` fires `groupem.enter` once and stops -- nothing
re-fires without the operator remembering to look again, the exact shape the
north star names as unfinished work. This module is the artifact that
discharges "the EM does not have to remember": armed once, it never decays,
because it never disarms (a `Monitor` runs until `TaskStop` or session end;
nothing here re-arms it, because nothing here needs to).

SOURCE OF TRUTH: `coordinator_core.session.harness_registry.snapshot()` via
`read_pass.fetch_live_agents` -> `peer_roster.build_roster` -- an in-process,
zero-subprocess read (measured 4.6ms for 25 `sessions/*.json` records; see
this module's own `_measure_snapshot_ms`, which re-measures at arm time
rather than trusting that number cold). Never `claude agents --json`
(measured 820ms plus one process spawn for the same answer).

PARKED IS DERIVED, NEVER READ OFF REGISTRY `status`. This module reuses
`read_pass.classify_peer` verbatim as the parked predicate -- the full
reader-then-fallback ladder, including the reader's stale-snapshot and
stale-PRODUCING cross-checks, and the fallback leg's `receiver_state.classify`
tail-type consult (an `assistant`+`tool_use` or `user`+`tool_result` tail is
NOT parked, however long idle; only an `assistant`+`text` tail can be). This
module adds no second classifier and no elapsed-time predicate of its own --
see `docs/wiki` and the C2 brief for why neither `busy/idle` alone nor
transcript-idleness alone is sufficient, and why raising a threshold only
trades one false-positive class for a worse miss.

TRANSITIONS, the pure function this module's tests centre on:
  - not-parked -> parked (peer known on the PRIOR tick, unparked, now parked)
    => emit a PARKED line.
  - parked -> parked        => emit nothing (the firehose that gets a
    `Monitor` auto-stopped, silently returning the mode to no watch at all).
  - a peer absent from the PRIOR tick (a spawn) that already reads parked on
    its first sighting => emit nothing. `transitions` declines it by
    requiring membership in BOTH snapshots.
  - a peer present on the PRIOR tick and absent now => emit a GONE line
    (`gone`, the second pure function, added 2026-09-01 -- see below).

GONE IS THE EVENT A ROSTER CANNOT REPORT ABOUT ITSELF. Until 2026-09-01 an
exit emitted nothing here, deferred to `baseline.diff_and_persist`'s
`exited` list -- which is real, and is reached from `ops/group_em_enter`
only: the once-per-`/group-em` entry op, never the standing watch's tick
path. So on the surface that ticks, a session's disappearance was detected
by exactly one mechanism: failing to send to it. Measured twice on
2026-09-01 in this repo -- `agent-klabauter-c7` was listed by `ListAgents`
and refused a `SendMessage` seconds later, and `agent-klabauter-3e` vanished
mid-workstream with nothing announced -- both costing a peer a lost message
rather than a roster row. A crown's roster silently retains peers that no
longer exist, and the honest failure only arrives for whoever happens to be
sending.

Unlike PARKED, GONE is terminal and self-limiting: the session id leaves
`cur_parked` the tick it is reported and is absent from the NEXT tick's
prior map, so it can never repeat for the same disappearance. It therefore
takes no cooldown gate -- the send cooldown suppresses an OFFER to nudge a
stopped peer, and there is nothing to nudge.

WHAT GONE DOES NOT CLAIM. Absence from this roster is absence from
`build_roster(repo_root=...)` -- a registry row this repo's cwd filter
kept. A session that ended, one that `/cd`'d out of the repo, and one whose
record was rewritten all read identical here, so the line says "absent from
this repo's roster", never "the session is dead". The one thing it does
assert is the actionable half: that name will not resolve for a send.

A local harness session last seen at most 60 s old, with no name or only a derived one and no
transcript activity past 60 s of age, leaves without a GONE line.

A BROKEN READ MUST NOT REPORT THE WHOLE FLEET GONE. `fetch_live_agents`
degrades an unreadable registry to `[]`, which a differ reads as a
simultaneous mass exit -- the single worst false positive this line can
produce, and it fires exactly when the box is least healthy. `_current_agents`
therefore reads with `raise_on_failure=True` AND `raise_on_empty_snapshot=True`:
a failed registry read raises, becomes a POLL-ERROR line, and leaves the prior
map unwritten, so the next tick diffs against the last GOOD roster rather than
against a hole.

THE SECOND FLAG IS THE ONE THAT FIRES; why it and not `raise_on_failure`
alone: `peer_roster.EmptySnapshotError`, the fact's home.

AND A BLIND TICK MUST NOT STAMP A HEARTBEAT -- the same defect one level up,
and the more dangerous half: a failed read published as a coverage figure
says "all well" and retires the suspicion that would otherwise have caught
it. Full incident (`example-game-workbench-repo-95`, 22 minutes, `peers: 0` while
`ListAgents` showed 36): `peer_roster.EmptySnapshotError`.

THE STRUCTURE THAT PREVENTS IT IS LOAD-BEARING AND MUST NOT BE TIDIED. In
both entry points the `watch_heartbeat.stamp` call sits INSIDE the `try`
that `poll_once` raises out of, so a tick that could not read stamps nothing
at all: the record ages, and `--status` answers STALE rather than a
confident zero. That placement predates this note and was accidental; it is
now intent. Do not hoist the stamp out of the try, do not add an
`except`-branch stamp, and do not stamp a "degraded" tick with a zero count
-- each of those turns a blind tick back into a published coverage figure.
Pinned by `test_a_blind_tick_stamps_no_heartbeat_and_keeps_the_last_good_prior`,
which asserts both halves: no record written, and the carried prior map
still holding the last GOOD roster.

THE WATCH MUST NOT RE-FLAG AN ANSWERED PEER. Before emitting, this module
checks `send_pass`'s own per-peer offer cooldown (`read_send_log` +
`_cooldown_remaining`, the SAME clock `build_send_digest` arms on every
offer) and stays silent while it is armed -- not a second mechanism, not an
operator-maintained mute list for answered peers (which would drift the moment
a peer's situation changed): a peer answered on either path is answered on both,
and the cooldown expires on its own. The one exception is known NOISE lines
(a box powered off on purpose, a recurring transport row): `watch_ignore`
holds operator-added entries, each with a reason and a mandatory expiry
(capped at seven days), that only `--until-event` consults before a line ends
its wait. An entry lapses on its own, so it cannot drift into a standing mute
list; `--once` and the held loop emit unfiltered.

CONCURRENT `--once` WAKES ARE NOT LOCKED. `load_prev_parked`/`save_prev_parked`
are two separate unlocked I/O ops; `watch_heartbeat.write_atomic`'s
temp-then-`os.replace` only makes each individual write atomic, not the
read-modify-write pair across them. Two `--once` ticks racing against the
same `repo_root` can both load the same stale prior map, both independently
compute the same transition, and both emit the same PARKED line before
either send suppresses it -- `_cooldown_active` reads `send_pass`'s offer
log, written only once an offer is actually sent, not by this module on
line emission. Last writer of `save_prev_parked` wins and silently discards
the other tick's map update, but that content is re-derivable next tick, so
this is a duplicate notification, never a wrong `poll_once` decision. No
lockfile is added here; the dedup burden is named explicitly as the
Group-EM's send-cooldown's job, not this module's writer's.
(Review: coordinator:code-reviewer.a04f2c7f6c502b313, P2.)

SATURATION: every poll form (`--once`, `--until-event`, the held loop) judges this box and every
fleet-snapshot box through `_saturation_tick` and emits one `SATURATION box=...` line, naming the
heaviest processes with session@repo, when a box's busy streak reaches `box.saturation_ticks`. The
tick makes no ssh call for it, and the line stops nothing. A fired line for the local Windows box also
carries a `storm:` segment from `proc_storm.sample`, which holds that tick for its window.

PROCESS-LOAD: on Windows, both tick forms check one `process_load` workload unit, or one part of it,
an hour per box through `_process_load_tick` and emit `PROCESS-LOAD RED` or
`PROCESS-LOAD UNMEASURED` on a change.

THE PARKED LINE STATES WHAT WAS OBSERVED AND ASKS -- IT NEVER ASSERTS. A
verdict here can never buy certainty (a peer that ended its turn awaiting its
own long-running async work looks identical, on every available signal, to
one that is genuinely stuck), so the line carries its evidence -- the
verdict reason, the reader snapshot's age (when available), and the
peer's own transcript idle time (when available) -- each named, and frames
the whole thing as observation, not conclusion. An unreadable age or idle
time is rendered `unknown`, never invented and never promoted to evidence of
parking.

OBLIGATION NAMES, not a count (`obligations.for_peer`, chunk C1). `None`
(no ledger) is annotated literally `no ledger` -- absence of evidence is not
evidence the peer is fine, the precise error this plan's Problem section
records. `[]` (a ledger with nothing currently owed) is annotated `none`.
Otherwise each record's `obligation_id` (falling back to `next_action`, then
a bare `"obligation"` placeholder) is joined, comma-separated.

COVERAGE: a poll that raises emits a `POLL-ERROR` line and continues --
never dies silently. A watcher that exits without a trace is
indistinguishable from a quiet repo, the exact false-green class this plan's
predecessor session was caught by repeatedly.

DO NOT ADD A THIRD TRANSCRIPT-CLOCK SITE. `read_pass.transcript_activity_epoch`
is the one place a session id becomes a last-activity instant; this module
calls it and does not add its own `getmtime`.

NEGATIVE SPEC -- what this module deliberately does not do:

- No re-arming step, no cron, no second entry point. The watcher is armed
  once, by the session, with the harness `Monitor` tool -- nothing in this
  module fires itself, and nothing here tells a future session to remember
  to arm it (that prose instruction is the defect this chunk replaces).
- No CPU-delta leg, no `state`/`waitingFor` read, no shouldn't-be
  adjudication -- same negative spec `read_pass`/`send_pass` already carry.
- No send, no nudge, no write to any peer's state. This module only reads
  the registry, the receiver-state reader, transcript tails, the ledger, and
  the send log's cooldown. It writes exactly two things: stdout, and this
  repo's own `state/group-em-watch.json` presence stamp (`watch_heartbeat`)
  -- a record ABOUT the watch, addressed to no peer, never a peer's state.
- No per-peer entry point beyond `main`'s own loop; `transitions` and `gone`
  are pure functions over two already-computed maps, never over raw agents.
- No liveness probe, no send, and no `harness_registry.status` read behind
  GONE. The absence itself is the whole signal; `status` is banned as a
  liveness input by ratified ruling (`session/harness_registry.py`) and
  nothing here consults it.
- No mass-arrival (spawn) sibling to GONE -- `transitions` requires
  membership in both maps and `gone` only reads `prev`, so there is nothing
  to guard rather than a guard that was skipped. A spawn/NEW line added here
  inherits the empty-snapshot problem in the opposite sign and must set the
  same refusals `_current_agents` sets.

FOLDED FROM coordinator-content-repo, NOT PORTED AS A SEPARATE MODULE (W2-C1,
`docs/plans/2026-09-18-doe-holds-no-scripts.md`): `coordinator/hooks/scripts/_watch_module.py`
resolved `watch_heartbeat` by `sys.path`-inserted file path (its own docstring: "not an importable
package name ... resolved by file path") because the DoE-plane skills directory it lived beside
carries a hyphen. That whole resolution workaround has no reason to exist here -- `watch_heartbeat`
is already an ordinary importable sibling in this package. Its verdict-rendering surface
(`resolve_watch_module`, `vacant_verdict`, `age_phrase`, `render_verdict_line`, `render_watch_line`)
duplicates, wholesale, what `watch_heartbeat.read_liveness` + `watch_heartbeat.human_verdict`
already compute in-process in this repo -- including the four-verdict ladder (armed/stale/absent,
plus `vacant`'s DoE-only case, which this repo's `read_liveness` deliberately dropped for lack of a
caller; see that function's own docstring) and the age-phrase rendering (`timestamps.age_phrase`).
Porting a second renderer that reimplements an already-present one is the duplication this module's
own fold instruction names, not a gap to fill: there is nothing left in `_watch_module.py` that
this repo does not already have, so no `_watch_module.py` file is created here. A future caller
needing the DoE-plane hook's exact fail-open `render_watch_line(repo_root) -> Optional[str]` shape
should call `watch_heartbeat.read_liveness` + `watch_heartbeat.human_verdict` directly rather than
reintroducing the by-path resolver this note retires.
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import functools
import io
import json
import os
import re
import sys
import time
import threading
import traceback
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional, TextIO

from coordinator_core.group_em import box_load
from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.group_em import box_registry
from coordinator_core.group_em import remote_identity
from coordinator_core.group_em import remote_roster
from coordinator_core.group_em import idle_report
from coordinator_core.group_em import low_disk
from coordinator_core.group_em import obligations
from coordinator_core import memo_corpus
from coordinator_core.group_em import read_pass
from coordinator_core.group_em import repo_root_arg
from coordinator_core.group_em import send_pass
from coordinator_core.group_em import session_registry
from coordinator_core.group_em import watch_heartbeat
from coordinator_core.group_em import watch_ignore
from coordinator_core.group_em import watch_spool
from coordinator_core.session.receiver_state import read_receiver_state

#: Keep the watcher's own duty cycle far under the load norm's 200ms-needs-
#: a-fix line: the poll interval is 1000x the MEASURED `snapshot()` cost
#: (arm-time, this box), so the watcher spends well under 0.1% of wall time
#: reading the registry. Floored at 5s so a near-zero measured cost (the
#: registry read is a handful of small JSON files) never tightens the loop
#: toward a busy-poll -- 5s is itself well inside the load norm for a
#: zero-subprocess, in-process read. `main` prints the resulting interval on
#: `ARMED`, never a chosen round number standing alone.
_POLL_INTERVAL_FLOOR_SECONDS = 5.0
_POLL_INTERVAL_MEASURED_MULTIPLIER = 1000.0

_POLL_INTERVAL_CEILING_SECONDS = 300.0

_COOLDOWN_SECONDS = send_pass.DEFAULT_COOLDOWN_SECONDS

_INBOX_FRONTMATTER_HEAD_LINES = 14

_INBOX_OPEN_STATUS = "open"


def _inbox_frontmatter_status(path: str) -> Optional[str]:
    """The `status:` value from a memo's frontmatter head, or `None`.

    Reads only the first `_INBOX_FRONTMATTER_HEAD_LINES` lines -- a full
    parse is not needed for one scalar key, and this repo's own memos never
    put `status:` past line 5. `None` on any read failure or absent key:
    an unreadable memo is not an open one, but it is also not silently
    dropped from `total_count` -- the caller counts the file either way.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for i, line in enumerate(fh):
                if i >= _INBOX_FRONTMATTER_HEAD_LINES:
                    break
                stripped = line.strip()
                if stripped.startswith("status:"):
                    return stripped[len("status:"):].strip().strip("'\"")
    except (OSError, UnicodeDecodeError):
        return None
    return None


def _inbox_counts(repo_root: str) -> tuple[int, int, float]:
    taken_at_epoch = time.time()
    corpus_root = memo_corpus.memo_corpus_root(str(repo_root))
    inbox_dir = os.path.join(corpus_root, "inbox")
    total_count = 0
    open_count = 0
    try:
        with os.scandir(inbox_dir) as it:
            entries = [e.path for e in it if e.is_file() and e.name.endswith(".md")]
    except OSError:
        return 0, 0, taken_at_epoch
    total_count = len(entries)
    for entry_path in entries:
        if _inbox_frontmatter_status(entry_path) == _INBOX_OPEN_STATUS:
            open_count += 1
    return open_count, total_count, taken_at_epoch


def _inbox_line(open_count: int, total_count: int, taken_at_epoch: float) -> str:
    population = f"inbox memos open, of {total_count} total"
    return (
        f"INBOX {open_count} ({population}) "
        f"counts_struck_at={watch_heartbeat.iso_instant(taken_at_epoch)}"
    )


#: Reserved `peer_notes` key carrying the last tick's goal-board flag set (`{"flags": ["<flag> <id>", ...]}`),
#: so the set rides the same carried record as `parked_sig` and survives a watch restart.
_GOAL_BOARD_NOTE_KEY = "goal-board"


def _goal_board_flags(now: datetime) -> Optional[list[str]]:
    """The board's current drift flags as `"<flag> <id>"`, read-only; `None` when no board can be read.

    Never writes: `goal_board.refresh` is the board's only writer. An absent, unreadable or
    schema-invalid board is `None`, which the caller treats as "no news", never as "all clear".
    """
    from coordinator_core.group_em import gem_home, goal_board

    try:
        board = json.loads(goal_board.board_path().read_text(encoding="utf-8"))
        if goal_board.validate(board):
            return None
        return [f"{f['flag']} {f['id']}" for f in goal_board.compute_flags(board, now)]
    except (OSError, ValueError, TypeError, KeyError, gem_home.HomeRefused):
        return None


def _goal_board_drift(
    now: datetime, prev_names: Optional[Mapping[str, Any]], emit: Callable[[str], None]
) -> Optional[dict[str, Any]]:
    """Emit `DRIFT goal-board <flag> <id>` for each flag absent from the prior tick's set; return the note to carry."""
    prior_note = (prev_names or {}).get(_GOAL_BOARD_NOTE_KEY)
    current = _goal_board_flags(now)
    if current is None:
        return prior_note if isinstance(prior_note, dict) else None
    prior = set((prior_note or {}).get("flags") or [])
    for key in current:
        if key not in prior:
            emit(f"DRIFT goal-board {key}")
    return {"flags": current}


def _low_disk_tick(now_epoch: float, emit: Callable[[str], None], caller_session_id: str) -> None:
    """Emit a claimed low-disk line here and send it to every other live session. Never raises."""
    try:
        alert = low_disk.check(now_epoch)
        if alert is None:
            return
        try:
            emit(alert.line)
        finally:
            low_disk.fan_out(alert, source="group-em-watch", exclude=frozenset({caller_session_id}))
    except Exception:
        return


_PARKED_STATE_RELATIVE_PATH = os.path.join("state", "group-em-watch-parked.json")

_CRON_FLOOR_INTERVAL_SECONDS = 23 * 60.0

#: `watch_heartbeat._STAMP_FORMAT`, matched deliberately: a reader comparing a
#: GONE line's `last_seen` against the heartbeat record's `last_tick_at`
#: should not have to reconcile two renderings of the same instant.
_GONE_STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

#: How long a "GONE already reported" tombstone outlives its session's last
#: departure in the carried peer notes; bounds the persisted record's growth.
_GONE_TOMBSTONE_TTL_SECONDS = remote_roster.ENDED_TTL_S

#: A local session that lived no longer than this and registered no name leaves without a GONE line.
_SHORT_LIVED_SESSION_S = 60.0


def _roster_kwargs(box_wide: bool) -> dict[str, bool]:
    return {"box_wide": True} if box_wide else {}


def _peer_repo_root(peer: dict[str, Any], default: str, box_wide: bool) -> str:
    """The repo holding this peer's receiver-state and ledger.

    Box-wide, a peer's own state lives in ITS repo, not the watch's: walk up
    from its cwd to the first `.git` entry (no spawn). Repo-scoped, every peer
    is under `default` already.
    """
    cwd = peer.get("cwd")
    if peer.get("remote") or not box_wide or not isinstance(cwd, str) or not cwd:
        return default
    here = os.path.abspath(cwd)
    while True:
        if os.path.exists(os.path.join(here, ".git")):
            return here
        parent = os.path.dirname(here)
        if parent == here:
            return default
        here = parent


_refresh_thread: Optional[threading.Thread] = None


def kick_remote_refresh(directory: Any = None) -> Optional[threading.Thread]:
    """Start `remote_roster.refresh` on a daemon thread when `refresh_due` says so; never on the tick.

    One refresh at a time: a still-running thread is returned instead of a second start.
    Nothing raises into the caller, and a `remote_roster` without both functions is a no-op.
    """
    global _refresh_thread
    due, refresh = (getattr(remote_roster, n, None) for n in ("refresh_due", "refresh"))
    if not callable(due) or not callable(refresh):
        return None
    if _refresh_thread is not None and _refresh_thread.is_alive():
        return _refresh_thread
    base = directory if directory is not None else box_registry._group_em_dir()

    def _run() -> None:
        try:
            if due(base):
                refresh(base)
        except Exception:
            pass

    _refresh_thread = threading.Thread(target=_run, name="remote-roster-refresh", daemon=True)
    _refresh_thread.start()
    return _refresh_thread


_NETWORK_HOLDER_MIN_GAP_S = 30.0
_NETWORK_HOLDER_FRESH_S = 120.0
_network_holder_thread: Optional[threading.Thread] = None
_network_holder_last_kick: Optional[float] = None
_network_holder_seen: Optional[tuple] = None


def _reset_network_holder() -> None:
    global _network_holder_thread, _network_holder_last_kick, _network_holder_seen
    _network_holder_thread = None
    _network_holder_last_kick = None
    _network_holder_seen = None


def kick_network_holder(repo_root: str, now: Optional[float] = None) -> Optional[threading.Thread]:
    """Resolve the network Group EM through `nomination.who_fleet` on a daemon thread; never on the tick.

    One resolution at a time, and none within `_NETWORK_HOLDER_MIN_GAP_S` of the last start, so the
    ssh fan-out stays inside box_transport's per-box rate window. Never raises.
    """
    global _network_holder_thread, _network_holder_last_kick, _network_holder_seen
    if _network_holder_thread is not None and _network_holder_thread.is_alive():
        return _network_holder_thread
    stamp = time.monotonic() if now is None else now
    if _network_holder_last_kick is not None and stamp - _network_holder_last_kick < _NETWORK_HOLDER_MIN_GAP_S:
        return None
    _network_holder_last_kick = stamp

    def _run() -> None:
        global _network_holder_seen
        try:
            from coordinator_core.group_em import nomination

            row = nomination.who_fleet(repo_root)
            _network_holder_seen = (row, time.monotonic() if now is None else stamp)
        except Exception:
            pass

    _network_holder_thread = threading.Thread(target=_run, name="network-holder-resolve", daemon=True)
    _network_holder_thread.start()
    return _network_holder_thread


def take_network_holder(now: Optional[float] = None) -> Optional[dict]:
    """The last resolved network holder row when it is under `_NETWORK_HOLDER_FRESH_S` old, else None."""
    seen = _network_holder_seen
    if seen is None or not isinstance(seen[0], dict):
        return None
    at = time.monotonic() if now is None else now
    return seen[0] if at - seen[1] <= _NETWORK_HOLDER_FRESH_S else None


def _local_box_id() -> Optional[str]:
    try:
        return box_registry.local_box_id()
    except Exception:
        return None


def _stand_down_own_holder(repo_root: str, group_em_session_id: str) -> None:
    """Remove this watch's own holder session's nomination; another session's record is refused by `stand_down`."""
    try:
        from coordinator_core.group_em import nomination

        nomination.stand_down(repo_root, group_em_session_id)
    except Exception:
        pass


_admission_drain_thread: Optional[threading.Thread] = None


def kick_admission_drain(directory: Any = None) -> Optional[threading.Thread]:
    """Start `admission_drain.drain_managed` on a daemon thread, one at a time; never on the tick, never raises."""
    global _admission_drain_thread
    if _admission_drain_thread is not None and _admission_drain_thread.is_alive():
        return _admission_drain_thread

    def _run() -> None:
        try:
            from coordinator_core.group_em import admission_drain

            admission_drain.drain_managed(directory)
        except Exception:
            pass

    _admission_drain_thread = threading.Thread(target=_run, name="admission-drain", daemon=True)
    _admission_drain_thread.start()
    return _admission_drain_thread


def _measure_snapshot_ms(repo_root: str, box_wide: bool = False) -> tuple[float, list]:
    started = time.monotonic()
    agents = read_pass.fetch_live_agents(repo_root, **_roster_kwargs(box_wide))
    elapsed_ms = (time.monotonic() - started) * 1000.0
    return elapsed_ms, list(agents)


def _holder_name(agents: list, session_id: Optional[str]) -> Optional[str]:
    if not session_id:
        return None
    for agent in agents:
        if isinstance(agent, dict) and agent.get("sessionId") == session_id:
            name = agent.get("name")
            return name if isinstance(name, str) and name else None
    return None


def _poll_interval_seconds(snapshot_ms: float) -> float:
    derived = (snapshot_ms / 1000.0) * _POLL_INTERVAL_MEASURED_MULTIPLIER
    bounded = max(_POLL_INTERVAL_FLOOR_SECONDS, derived)
    return min(_POLL_INTERVAL_CEILING_SECONDS, bounded)


def _current_agents(
    repo_root: str,
    caller_session_id: Optional[str],
    group_em_session_id: Optional[str] = None,
    box_wide: bool = False,
    snapshot: Optional[Mapping[str, Mapping[str, Any]]] = None,
    sessions: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """This tick's repo-filtered (or, `box_wide`, whole-box) peer set, with the watch's own side excluded.

    `snapshot` is the tick's one `read_pass.read_remote_snapshot()`: remote boxes' rows
    are merged from it so the rows and the reachability the GONE guard reads agree.
    `sessions` is the tick's one `read_pass.box_wide_sessions()`; the local roster is not rebuilt.

    Sourced from `read_pass.fetch_live_agents` (-> `peer_roster.build_roster`,
    already case-folded `cwd` containment -- see that module's `_normalize_path`)
    and `read_pass.enumerate_repo_peers` (exclusion by session id, never by
    name). No second enumeration and no second cwd filter is built here.

    TWO IDS, BECAUSE THE WATCH CAN BE HELD BY A TEAMMATE. When a Group-EM
    dispatches a watcher rather than holding the poller in its own session,
    the roster must drop BOTH: the watcher (a session sitting in a `Monitor`
    poll presents exactly like a parked peer, so a single-id exclusion has it
    flagging itself) and the Group-EM (which is the recipient of every line this
    watch emits -- reporting the Group-EM to the Group-EM is noise by construction).
    `enumerate_repo_peers` excludes one id per call, so it is called twice
    rather than gaining a second parameter it does not otherwise need.

    READ WITH BOTH REFUSALS SET, and they are load-bearing for GONE --
    module docstring's "A BROKEN READ MUST NOT REPORT THE WHOLE FLEET GONE".
    The default degrade answers `[]` for an unreadable registry, which is
    indistinguishable from an empty repo to everything downstream; a differ
    turns that one bad read into a line per peer.

    `raise_on_empty_snapshot` is the one that actually fires; both refusals
    set, why the second is the one that fires: `peer_roster.EmptySnapshotError`.
    """
    exclude = [caller_session_id]
    if group_em_session_id is not None and group_em_session_id != caller_session_id:
        exclude.append(group_em_session_id)
    extra = {} if sessions is None else {"sessions": sessions}
    peers = read_pass.live_peers(repo_root, exclude, box_wide, snapshot=snapshot, **extra)
    return [peer for peer in peers if _is_em_row(peer)]


def _is_em_row(row: Mapping[str, Any]) -> bool:
    """True only for a roster row whose ``role`` is ``em``; a missing or other role is never an EM, so it never raises PARKED or GONE."""
    return row.get("role") == "em"


def _watch_key(peer: Mapping[str, Any], local_id: str) -> Optional[str]:
    """The key a peer is diffed under: the bare session id on the local box, `<box_id>:<session_id>` elsewhere.

    The bare form is `remote_identity.parse_key`'s local spelling, so prior maps written
    before cross-box identity existed already read as local.
    """
    session_id = peer.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        return None
    box_id = peer.get("box_id")
    if not box_id or box_id == local_id:
        return session_id
    key = peer.get("peerKey")
    key = key if isinstance(key, str) and key else remote_identity.peer_key(box_id, session_id)
    parsed_box, parsed_session = remote_identity.parse_key(key, local_id)
    return parsed_session if parsed_box == local_id else key


def _canonical_keys(prior: Optional[Mapping[str, Any]], local_id: str) -> dict[str, Any]:
    """`prior` re-keyed so a local box's sessions are bare ids whichever spelling was persisted."""
    out: dict[str, Any] = {}
    for key, value in (prior or {}).items():
        box_id, session_id = remote_identity.parse_key(key, local_id)
        out[session_id if box_id == local_id else key] = value
    return out


#: Session-id prefix `unimatrix-peer-router` gives a Codex subprocess peer.
_TRANSIENT_CODEX_PREFIX = "peer-codex-"


#: Engine-worker addresses minted by the host-session registry.
_ENGINE_WORKER_ADDRESS = re.compile(
    r"[a-z0-9][a-z0-9-]*-codex-[a-z0-9][a-z0-9-]*-(?:[1-9][0-9]*|[a-z0-9]{3})"
    r"|[a-z0-9][a-z0-9-]*-(?:agy|grok|mistral|muse)-[a-z0-9][a-z0-9-]*-[1-9][0-9]*"
    r"|[a-z0-9][a-z0-9-]*-muse-[0-9]{2,19}-[a-z0-9][a-z0-9-]*"
)


def _is_transient_worker_peer(key: str, local_id: str) -> bool:
    """True for a short-lived engine worker (router Codex peer or minted codex/agy/grok/mistral/muse address): its departure is not a GONE event.

    The roster row the watch reads carries no vendor field, so the marker is the id shape.
    """
    session_id = remote_identity.parse_key(key, local_id)[1]
    return session_id.startswith(_TRANSIENT_CODEX_PREFIX) or _ENGINE_WORKER_ADDRESS.fullmatch(session_id) is not None


#: Roster-row fields that mark a worker; carried in the prior note so a later departure can be read as a worker's.
_WORKER_MARKER_FIELDS = ("role", "parentSessionId", "headless")


def _is_local_worker_key(key: str, local_id: str, prior: Mapping[str, Any]) -> bool:
    """True for a key whose departure is a worker's, not a peer EM's.

    A prior note carrying ``headless`` (a remote box's own transcript evidence), a local
    transcript recording a non-interactive entrypoint, or a local worker role or parent marker
    is positive evidence; an unmarked remote key keeps the `ended` path and an unmarked key
    with no transcript stays a peer.
    """
    box, session_id = remote_identity.parse_key(key, local_id)
    if prior.get("headless") is True:
        return True
    if box != local_id:
        return False
    if prior.get("role") in remote_roster.NON_SESSION_ROLES or prior.get("parentSessionId"):
        return True
    return read_pass.is_headless_worker_peer(session_id)


def _box_of(key: str, local_id: str) -> str:
    return remote_identity.parse_key(key, local_id)[0]


def _is_transport_key(key: str, local_id: str, note: Optional[Mapping[str, Any]] = None) -> bool:
    """True for a key `remote_roster.is_transport_face` refuses, read from the key's id and its prior note's name and transport flag; never a session."""
    face = {"sessionId": remote_identity.parse_key(key, local_id)[1]}
    if isinstance(note, Mapping):
        face.update({field: note.get(field) for field in ("name", "transport")})
    return remote_roster.is_transport_face(face)


_TICK_REGISTRY: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "group_em_watch_tick_registry", default=None
)


def _per_tick_registry(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Scope one registry read to one call of `fn`.

    invariant: the rows live only for the call, so a pid is judged against this tick's registry and never an
    earlier tick's; `pid_alive` still probes the process on every lookup.
    """

    @functools.wraps(fn)
    def scoped(*args: Any, **kwargs: Any) -> Any:
        token = _TICK_REGISTRY.set({})
        try:
            return fn(*args, **kwargs)
        finally:
            _TICK_REGISTRY.reset(token)

    return scoped


def _registry_row(session_id: str) -> Optional[Any]:
    """The registry row for `session_id`: read once per tick inside `poll_once`, per call outside one."""
    held = _TICK_REGISTRY.get()
    if held is None:
        return session_registry.find_registry_row(session_id)
    if "rows" not in held:
        rows: dict[str, Any] = {}
        try:
            for row in session_registry.read_rows():
                rows.setdefault(row.session_id, row)
        except Exception:  # noqa: BLE001
            pass
        held["rows"] = rows
    return held["rows"].get(session_id)


def _pid_proven_dead(session_id: str) -> bool:
    """True only when a registry row names this session and its pid is not running; no row is doubt, not death."""
    try:
        row = _registry_row(session_id)
    except Exception:  # noqa: BLE001
        return False
    return row is not None and not session_registry.pid_alive(row.pid)


def _session_ended(session_id: str) -> bool:
    """True only when `session.host_session_registry` stamped this session ended (unregister); never raises."""
    try:
        from coordinator_core.session import host_session_registry

        return bool(host_session_registry.is_ended(session_id))
    except Exception:  # noqa: BLE001
        return False


def _rehome_dead_session(
    repo_root: str,
    session_id: str,
    group_em_session_id: str,
    local_id: str,
    emit: Callable[[str], None],
    prior_blocked: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    """Re-home a positively-dead session's runs to a live owner and tell that owner; never raises.

    Fires only on a positive witness (`_pid_proven_dead` or `_session_ended`); absence alone does nothing.
    Returns `(swept, blocked_sig)`: swept is True when the witness held and the sweep moved a run or had none
    to move (the caller tombstones it), False when the witness is absent or every run failed to move, so a
    later tick retries. `blocked_sig` names the current refusal reasons (None when nothing is blocked); a
    `REHOME-BLOCKED` line is emitted only when it differs from `prior_blocked`, so a persistent refusal is
    said once. Emits one `REHOMED run=<id> from=<sid> to=<owner> sha=<sha>` line and one inbox line to the
    new owner per run (`REHOME-NOTICE-FAILED` when that inbox line could not be sent). Never fires the refire.
    """
    try:
        if not (_pid_proven_dead(session_id) or _session_ended(session_id)):
            return False, prior_blocked
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import dead_owner_rehome
        from coordinator_core.session.liveness import live_session_ids

        live = sorted(live_session_ids(cwd=str(repo_root)) - {session_id, group_em_session_id})
        reply = dead_owner_rehome.rehome_dead_owner_runs(
            Path(repo_root), session_id, candidates=[group_em_session_id, *live]
        )
        for entry in reply.get("rehomed") or []:
            emit(f"REHOMED run={entry['run_id']} from={entry['from']} to={entry['to']} sha={entry['sha']}")
            try:
                from coordinator_core.group_em import box_send

                action = json.dumps(entry.get("next_action"), separators=(",", ":"), sort_keys=True)
                box_send.send(
                    local_id,
                    entry["to"],
                    f"REHOMED run={entry['run_id']} from={entry['from']} sha={entry['sha']} "
                    f"resume_stage={entry.get('resume_stage')} next_action={action}",
                    from_session=group_em_session_id,
                )
            except Exception as exc:  # noqa: BLE001 -- a failed notice never hides the REHOMED line
                emit(
                    f"REHOME-NOTICE-FAILED run={entry['run_id']} to={entry['to']} "
                    f"error={type(exc).__name__}"
                )
        if reply.get("reason") == "owner-not-dead":
            return False, prior_blocked
        failed = reply.get("failed") or []
        lines: list[str] = []
        if reply.get("reason") == "no-live-owner" and not reply.get("rehomed"):
            lines.append(f"REHOME-BLOCKED from={session_id} reason=no-live-owner")
        else:
            for item in failed:
                lines.append(
                    f"REHOME-BLOCKED from={session_id} run={item.get('run_id')} reason={item.get('reason')}"
                )
        sig = "\n".join(lines) or None
        if sig != prior_blocked:
            for line in lines:
                emit(line)
        return bool(reply.get("rehomed")) or not failed, sig
    except Exception:  # noqa: BLE001 -- the tick outlives a re-home failure
        return False, prior_blocked


def _local_read_loss(
    prev: Mapping[str, Any],
    cur: Mapping[str, Any],
    local_id: str,
    prev_names: Optional[Mapping[str, Any]] = None,
    exempt: Iterable[str] = (),
) -> tuple[frozenset, frozenset]:
    """`(carry, dead)`: prior local keys to hold, and those a dead registry pid proves ended, when none is in `cur`.

    invariant: two or more prior local keys all absent in one tick is a blind read, never a fleet ending together.
    """
    local = [
        key
        for key in prev
        if _box_of(key, local_id) == local_id
        and key not in exempt
        and not _is_transient_worker_peer(key, local_id)
        and not ((prev_names or {}).get(key) or {}).get("gone_reported")
    ]
    if not local or any(key in cur for key in local):
        return frozenset(), frozenset()
    dead = frozenset(key for key in local if _pid_proven_dead(remote_identity.parse_key(key, local_id)[1]))
    carry = frozenset(local) - dead if len(local) >= 2 else frozenset()
    return carry, dead


def _held_boxes(
    prev: Mapping[str, Any], snapshot: Mapping[str, Mapping[str, Any]], local_id: str
) -> frozenset:
    """Remote boxes holding a prior session whose snapshot is unreadable this tick or missing.

    A box that cannot be read says nothing about its sessions, so the differ must not
    read their absence as departure.
    """
    held = set(read_pass.unreachable_boxes(snapshot))
    for key in prev:
        box_id = _box_of(key, local_id)
        if box_id != local_id and box_id not in snapshot:
            held.add(box_id)
    return frozenset(held)


def _classify_all(
    repo_root: str,
    agents: Iterable[dict[str, Any]],
    now: Optional[datetime] = None,
    box_wide: bool = False,
    local_id: Optional[str] = None,
) -> dict[str, dict[str, Any]]:
    local_id = local_id if local_id is not None else box_registry.local_box_id()
    verdicts: dict[str, dict[str, Any]] = {}
    for peer in agents:
        key = _watch_key(peer, local_id)
        if key is None:
            continue
        verdicts[key] = read_pass.classify_peer(
            _peer_repo_root(peer, repo_root, box_wide), peer, now=now
        )
    return verdicts


def transitions(prev: dict[str, bool], cur: dict[str, bool]) -> list[str]:
    return sorted(
        session_id
        for session_id, parked_now in cur.items()
        if parked_now and session_id in prev and not prev[session_id]
    )


def gone(
    prev: dict[str, bool],
    cur: dict[str, bool],
    held_boxes: frozenset = frozenset(),
    local_id: Optional[str] = None,
) -> list[str]:
    """Keys in `prev` and not `cur`, except sessions of a box in `held_boxes` (its read was broken this tick)."""
    if held_boxes and local_id is None:
        local_id = box_registry.local_box_id()
    return sorted(
        key
        for key in prev
        if key not in cur and not (held_boxes and _box_of(key, local_id) in held_boxes)
    )


def link_state_dir(home: Optional[str] = None) -> str:
    """Directory of per-far-alias link-state records written by `coordinator/bin/unimatrix-roster.py`.

    Each `<alias>.json` holds {"alias", "state": "up"|"down"|"unresolved", "since", "reason"}.
    """
    if home is None:
        from coordinator_core._settings_home import settings_home

        home = str(settings_home())
    return os.path.join(home, "unimatrix", "link-state")


def read_link_states(home: Optional[str] = None) -> dict[str, dict[str, str]]:
    """`{alias: {"state", "reason"}}` for every readable record; missing or corrupt ones are skipped."""
    out: dict[str, dict[str, str]] = {}
    try:
        with os.scandir(link_state_dir(home)) as it:
            entries = [e.path for e in it if e.name.endswith(".json") and e.is_file()]
    except OSError:
        return out
    for path in entries:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                rec = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(rec, dict) or rec.get("state") not in ("up", "down", "unresolved"):
            continue
        alias = rec.get("alias")
        if not isinstance(alias, str) or not alias:
            alias = os.path.basename(path)[: -len(".json")]
        reason = rec.get("reason")
        out[alias] = {"state": rec["state"], "reason": reason if isinstance(reason, str) else ""}
    return out


def link_transitions(
    prev: Optional[Mapping[str, str]], cur: Mapping[str, str]
) -> list[tuple[str, str]]:
    """`(alias, new_state)` for each alias whose state differs from `prev`, sorted by alias.

    `prev=None` is the first tick: an already-down link is reported once, an up one is not.
    An alias absent from `prev` on a later tick is treated as `up`, so its first `down` fires.
    """
    out: list[tuple[str, str]] = []
    for alias in sorted(cur):
        before = "up" if prev is None or alias not in prev else prev[alias]
        if cur[alias] != before:
            out.append((alias, cur[alias]))
    return out


_LINK_PENDING_PREFIX = "~pending:"


def signed_members(home: Optional[str] = None) -> Optional[list[dict]]:
    """Members of the stored membership snapshot once `unimatrix-membership` has verified it; None when none is.

    Verified means `verified.json` names the snapshot's epoch and is no older than the snapshot and its
    signature, so a snapshot replaced after the last verify reads as unverified. Never raises.
    """
    if home is None:
        from coordinator_core._settings_home import settings_home

        home = str(settings_home())
    d = os.path.join(home, "unimatrix", "membership")
    paths = [os.path.join(d, n) for n in ("snapshot.json", "snapshot.sig", "verified.json")]
    try:
        with open(paths[0], "r", encoding="utf-8") as fh:
            snap = json.load(fh)
        with open(paths[2], "r", encoding="utf-8") as fh:
            verified = json.load(fh)
        fresh = os.path.getmtime(paths[2]) >= max(os.path.getmtime(paths[0]), os.path.getmtime(paths[1]))
        members = snap.get("members")
        if not fresh or verified.get("epoch") != snap.get("epoch") or not isinstance(members, list):
            return None
        return [m for m in members if isinstance(m, dict)]
    except (OSError, ValueError, AttributeError):
        return None


def _is_member(alias: str, members: list[dict]) -> bool:
    """True when `alias` (`user@host`) names a member by its host, or by its box id (the host's first label)."""
    def fold(s: str) -> str:
        return s.lower().replace("-", "").replace("_", "")

    host = alias.rpartition("@")[2].lower()
    label = fold(host.split(".")[0])
    for m in members:
        m_host = str(m.get("host") or "").lower()
        if host == m_host or label in (fold(m_host.split(".")[0]), fold(str(m.get("box") or ""))):
            return True
    return False


def _admission_note(alias: str, members: Optional[list[dict]], first: bool) -> str:
    """'' for a member; else why the G-EM must look: the box is linked but not admitted by the signed snapshot.

    With no verified snapshot only a box's first record is flagged: every transition would otherwise carry it."""
    if members is None:
        return "no signed membership snapshot is stored" if first else ""
    return "" if _is_member(alias, members) else "not in the signed membership snapshot"


def link_tick(
    prev: Optional[Mapping[str, str]],
    emit: Callable[[str], None],
    home: Optional[str] = None,
) -> Optional[dict[str, str]]:
    """Emit one LINK-DOWN/LINK-UNRESOLVED/LINK-UP line per confirmed link-state change; return the carried map.

    A change fires only once its new state is read on 2 consecutive ticks; a one-tick
    blip emits nothing. The returned map holds committed `{alias: state}` plus
    `~pending:<alias>` entries for a change seen once. A LINK-UP for a box the signed membership
    snapshot does not admit names that, and such a box's first `up` record gets one line of its own,
    so the G-EM learns of an unadmitted box coming up. Never raises. An unreadable
    state dir returns `prev` unchanged so the next tick diffs against the last good read.
    """
    try:
        records = read_link_states(home)
        cur = {alias: rec["state"] for alias, rec in records.items()}
        committed: dict[str, str] = {}
        pending: dict[str, str] = {}
        for key, state in (prev or {}).items():
            if key.startswith(_LINK_PENDING_PREFIX):
                pending[key[len(_LINK_PENDING_PREFIX):]] = state
            else:
                committed[key] = state
        member_memo: list = []

        def note(alias: str, first: bool = False) -> str:
            if not member_memo:
                member_memo.append(signed_members(home))
            return _admission_note(alias, member_memo[0], first)

        first_up = [a for a, s in sorted(cur.items()) if s == "up" and prev is not None
                    and a not in committed and a not in pending]
        for alias, state in link_transitions(committed if prev is not None else None, cur):
            if pending.get(alias) == state:
                parts = [records[alias]["reason"], note(alias) if state == "up" else ""]
                text = "; ".join(p for p in parts if p)
                emit(f"LINK-{state.upper()} {alias}" + (f": {text}" if text else ""))
                committed[alias] = state
                pending.pop(alias, None)
            else:
                pending[alias] = state
        for alias in first_up:  # a far box's first record: only a non-member is worth a line
            why = note(alias, first=True)
            if why:
                emit(f"LINK-UP {alias}: first link; {why}")
        for alias, state in cur.items():
            if state == committed.get(alias, "up"):
                committed[alias] = state
                pending.pop(alias, None)
        out = dict(committed)
        for alias, state in pending.items():
            out[_LINK_PENDING_PREFIX + alias] = state
        return out
    except Exception:
        return None if prev is None else dict(prev)


def _obligation_summary(repo_root: str, session_id: str) -> str:
    records = obligations.for_peer(repo_root, session_id)
    if records is None:
        return "no ledger"
    if not records:
        return "none"
    names = []
    for record in records:
        name = record.get("obligation_id") or record.get("next_action") or "obligation"
        names.append(str(name))
    return ",".join(names)


def _stamped_age_seconds(repo_root: str, session_id: str, now: datetime) -> Optional[float]:
    record = read_receiver_state(session_id, repo_root)
    if record is None:
        return None
    return read_pass._staleness_seconds(record.get("stamped_at"), now)


def _transcript_idle_seconds(
    repo_root: str,
    session_id: str,
    cwd: Optional[str],
    now: datetime,
    activity_epoch: Optional[float] = None,
) -> Optional[float]:
    """Seconds since this peer last MOVED, or `None` if that is unreadable.

    Calls `read_pass.transcript_activity_epoch` -- the one place a session id
    becomes a last-activity instant, extracted for exactly this reuse (module
    docstring). No second transcript-clock site is added here.

    This number appears on the PARKED line as the peer's own evidence, so it
    must be the activity clock and not file mtime: mtime runs ahead precisely
    when a peer is parked (see that function), which would print a stalled
    peer as freshly active on the one surface a reader uses to overturn the
    verdict. An untrusted (mtime-fallback) reading is still reported -- it is
    an upper bound on idleness, so it can only ever UNDERSTATE how stuck a
    peer is, never manufacture a stall that is not there.

    `activity_epoch` is the value `classify_peer` already derived for this peer
    this tick, threaded through on the verdict. Review:
    coordinator:code-reviewer (P2) -- re-deriving it here read the same
    transcript a second time in the same tick, which the module docstring's
    single-site note did not prevent (it is one site, called twice). `None`
    means nobody has read it yet (the reader leg, which reduces no tail), and
    only then is a read paid here -- a first read, not a second.
    """
    if activity_epoch is None:
        activity_epoch, _trusted = read_pass.transcript_activity_epoch(
            session_id, cwd or repo_root
        )
    if activity_epoch is None:
        return None
    return now.timestamp() - activity_epoch


#: Characters read after the `_NAMED_REASON` match to say what a named wait is ON.
_WAIT_WINDOW_CHARS = 80


@functools.lru_cache(maxsize=1)
def _gate_holder_re() -> "re.Pattern[str]":
    """Gate-holder pattern over the words after a named wait.

    Any hit makes the line WAITING: the peer ended its turn on a gate only the
    Group EM or the PM opens, which is never a ledger obligation, so
    `obligations=none` on that line is not "nothing owed". The Group EM handle is
    `<doctrine repo>-<letter?><digits>`; the repo name is resolved at runtime
    because the publish scrub rewrites any literal of it, and the handle
    alternative is dropped when no doctrine repo resolves.
    """
    alternatives = ["group[- ]?em", r"\bslot\b", r"\bgo\b", r"\bruling\b"]
    from coordinator_core._fleet_names import doctrine_repo_name

    name = doctrine_repo_name()
    if name:
        alternatives.insert(1, r"\b" + re.escape(name.casefold()) + r"-[a-z]?\d+\b")
    return re.compile("(?i:" + "|".join(alternatives) + r")|\bPM\b")


def _waiting_on(session_id: str, cwd: str) -> tuple[str, bool]:
    """`(waiting_on, names_a_gate)` from the peer's last assistant turn.

    `unknown` when the transcript cannot be read, `none` when its last turn
    names no wait. One bounded tail read, paid only on a PARKED transition.
    """
    raw, readable = idle_report._tail_text(read_pass._transcript_path_for(session_id, cwd))
    if not readable:
        return "unknown", False
    said = idle_report._assistant_text(raw)
    match = idle_report.named_reason(said[-1]) if said else None
    if match is None:
        return "none", False
    phrase = said[-1][match.start():match.end() + _WAIT_WINDOW_CHARS]
    phrase = phrase.replace('"', "'").strip()
    return phrase, bool(_gate_holder_re().search(phrase, match.end() - match.start()))


#: The `next=` field of a PARKED/WAITING line: the action for the line's reader.
_REMEDY_GATED = "answer the gate it names"
_REMEDY_UNRELATED_BLOCKER = (
    "tell it to continue work not behind this wait and raise the wait as an ask"
)
_REMEDY_UNNAMED = "ask what it is waiting on"


def _fmt_seconds(value: Optional[float]) -> str:
    if value is None:
        return "unknown"
    return f"{value:.0f}s"


def _cooldown_active(
    repo_root: str,
    caller_session_id: str,
    peer_session_id: str,
    now: float,
) -> bool:
    log = send_pass.read_send_log(repo_root, caller_session_id)
    key = send_pass.offer_key(caller_session_id, peer_session_id)
    remaining = send_pass._cooldown_remaining(log, key, now, _COOLDOWN_SECONDS)
    return remaining > 0


#: A peer in SendMessage contact with the Group EM this recently is not news when it parks.
RECENT_CONTACT_SECONDS = 15 * 60.0


def _sendmessage_stamps(raw: str, needle: Optional[str]) -> list[float]:
    stamps: list[float] = []
    for line in raw.split("\n"):
        if '"SendMessage"' not in line:
            continue
        if needle is not None and needle not in line:
            continue
        for stamp in idle_report._TIMESTAMP.findall(line):
            try:
                stamps.append(
                    datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                )
            except ValueError:
                continue
    return stamps


def _recent_contact(
    repo_root: str,
    group_em_session_id: str,
    group_em_name: Optional[str],
    peer_session_id: str,
    peer_name: Optional[str],
    peer_cwd: str,
    now_epoch: float,
    window_seconds: float = RECENT_CONTACT_SECONDS,
) -> bool:
    """True when a `SendMessage` passed between the peer and the Group EM within the window.

    Two bounded tail reads, paid only on a PARKED transition. Unreadable
    transcripts or an unnamed counterparty answer False: a line is never
    dropped on missing evidence.
    """
    cutoff = now_epoch - window_seconds
    if peer_name:
        raw, ok = idle_report._tail_text(
            read_pass._transcript_path_for(group_em_session_id, repo_root)
        )
        if ok and any(t >= cutoff for t in _sendmessage_stamps(raw, peer_name)):
            return True
    if group_em_name:
        raw, ok = idle_report._tail_text(
            read_pass._transcript_path_for(peer_session_id, peer_cwd)
        )
        if ok and any(t >= cutoff for t in _sendmessage_stamps(raw, group_em_name)):
            return True
    return False


def _parked_line(
    repo_root: str,
    session_id: str,
    verdict: dict[str, Any],
    cwd: Optional[str],
    now: datetime,
    name: Optional[str] = None,
    remote: bool = False,
) -> str:
    """Compose one PARKED line -- observed evidence, framed as evidence.

    `remote`: `session_id` is a `<box_id>:<session_id>` key and every local read (receiver
    state, transcript, ledger) is skipped, since those files are on another box.

    `caller_session_id` was accepted but never
    read in this body (Pyright: reportUnusedVariable-adjacent, unused param);
    the caller never needed the callee to see its own id here. Removed rather
    than kept for signature parity nobody was relying on.

    `name` IS PROVENANCE, NOT AN ADDRESS, and the line says so. A reader
    cannot act on a session uuid -- `SendMessage` takes a name -- so a line
    carrying only the uuid asks the Group-EM to go resolve one, and the resolve
    is a second read of a registry this tick already held. The name goes on.

    IDENTIFY-BY-SID, ADDRESS-BY-RESOLVED-NAME (the same convention
    `coordinator-safe-commit.py`'s holder refusal states, per DoE ruling 6 on
    `2026-09-11-coordinator-content-repo-em-rulings-owed-bundle.md`): the sid is the stable
    identifier this line is ABOUT, and the name is the address resolved from
    the registry at the moment this line was composed, not a permanently
    stable claim either way -- a session can be renamed, and a sid this line
    printed can stop resolving by the time it is read. So the line must NOT
    tell the reader to re-resolve from the printed sid as though that were a
    check that always succeeds: by the time it would matter -- the peer has
    gone or been re-pointed -- the sid is exactly as likely to have stopped
    resolving as the name is to be stale. `verify before sending` is the
    honest qualifier; `re-resolve from this id` is not
    (`coordinator-content-repo docs/wiki/session-facade.md`, amended 2b6df17e6c, via
    agent-klabauter-a9).
    """
    reason = verdict.get("reason")
    if remote:
        stamped_age = transcript_idle = None
        obligations_summary = "unknown"
        waiting_on, gated = "unknown", False
    else:
        stamped_age = _stamped_age_seconds(repo_root, session_id, now)
        transcript_idle = _transcript_idle_seconds(
            repo_root, session_id, cwd, now, activity_epoch=verdict.get("activity_epoch")
        )
        obligations_summary = _obligation_summary(repo_root, session_id)
        waiting_on, gated = _waiting_on(session_id, cwd or repo_root)
    who = f"{name} [{session_id}]" if name else str(session_id)
    if gated:
        remedy = _REMEDY_GATED
    elif waiting_on in ("none", "unknown"):
        remedy = _REMEDY_UNNAMED
    else:
        remedy = _REMEDY_UNRELATED_BLOCKER
    return (
        f"{'WAITING' if gated else 'PARKED'} session={who} reason={reason} "
        f"waiting_on=\"{waiting_on}\" "
        f"next=\"{remedy}\" "
        f"at={watch_heartbeat.iso_instant(now.timestamp())} "
        f"stamped_age={_fmt_seconds(stamped_age)} "
        f"transcript_idle={_fmt_seconds(transcript_idle)} "
        f"obligations={obligations_summary} "
        f"(observed, not asserted -- overturn if wrong; "
        f"the name is how it was known this tick, verify before sending)"
    )


_PARK_SIG_RE = re.compile(r'waiting_on="(.*?)" next="(.*?)" at=')


def _park_signature(line: str) -> Optional[str]:
    """`waiting_on` + `next` of a composed PARKED/WAITING line, or None.

    Read off the composed line so the signature can never drift from what the
    reader was shown.
    """
    m = _PARK_SIG_RE.search(line)
    return f"{m.group(1)}|{m.group(2)}" if m else None


def _displacement_line(record: dict, now: datetime) -> str:
    """One DISPLACED line: a successor took this repo's watch record.

    ITEM 1, the memo's gated ask. `main`'s held loop emits this and exits
    the moment its own `stamp()` is declined by a record whose HOLDER is no
    longer this watch's own (`watch_heartbeat.displacement_record`) --
    never on a same-holder writer or `tick_source` mismatch, which is the
    same crown's other instrument declining, not a displacement (see that
    function's own docstring and `is_fresh_and_foreign`'s HOLDER-OR-WRITER
    note). Before this, the displaced watch's `stamp()` kept declining
    silently and the loop polled on forever: E2 in the memo's reproduction
    (`A/A/monitor/4 prior=B`, `B arm+90s REFUSED`) -- the orphan retakes the
    record once the successor's own lease lapses and refuses the live
    successor from then on.
    """
    holder_name = record.get("holder_name")
    holder_session_id = record.get("holder_session_id")
    if holder_name and holder_session_id:
        who = f"{holder_name} [{holder_session_id}]"
    else:
        who = str(holder_session_id or holder_name or "an unknown holder")
    if record.get("box_id"):
        who += f" on box {record['box_id']}"
    return (
        f"DISPLACED now_held_by={who} as_of={watch_heartbeat.iso_instant(now.timestamp())} "
        "(this watch's record now names a different holder -- a successor entered and "
        "took over the crown; exiting rather than polling on toward retaking an expired "
        "lease and refusing the live successor)"
    )


def _gone_line(
    session_id: str,
    watched_repo: str,
    now: datetime,
    name: Optional[str] = None,
    last_seen_epoch: Optional[float] = None,
) -> str:
    """Compose one GONE line: what was observed, and the one thing it implies.

    THE NAME IS THE POINT OF THIS LINE, and it is the one field a reader
    cannot recover afterwards. `SendMessage` takes a name; the roster row
    that held it is gone by the time this fires, so a line carrying only the
    uuid tells a Group-EM that SOMETHING left and leaves it unable to say
    what -- which is materially no better than the silence this replaces.
    The name comes off the prior tick's own carried record (`prev_names`),
    never a re-resolve: re-resolving a departed session is guaranteed to
    fail exactly here.

    `last_seen` is the prior tick's stamp, so the reader can tell a peer
    that left seconds ago from one a long-stalled watch is only now
    reporting. `unknown` when the prior record predates this field --
    absence, never an invented `now`, which would read as a fresh exit.

    The line asserts exactly one thing, deliberately: that the name will not
    resolve. Everything else it states is an observation, because a session
    that ended, one that moved out of the repo, and one whose record was
    rewritten are indistinguishable from here (module docstring).
    """
    who = f"{name} [{session_id}]" if name else str(session_id)
    if last_seen_epoch is None:
        seen = "last_seen=unknown"
    else:
        gap = now.timestamp() - last_seen_epoch
        seen = (
            f"last_seen={datetime.fromtimestamp(last_seen_epoch, timezone.utc).strftime(_GONE_STAMP_FORMAT)}"
            f" gap={_fmt_seconds(gap)}"
        )
    return (
        f"GONE session={who} {seen} "
        f"(absent from {watched_repo}'s roster this tick -- ended, or moved out of the repo; "
        f"drop it from the roster, do not send)"
    )


def _short_lived_unregistered(session_id: str, note: Mapping[str, Any]) -> bool:
    """True when a young session's prior `note` shows no registered name and no activity past its first 60 s; no `born` is False."""
    born = note.get("born")
    if not isinstance(born, (int, float)):
        return False
    if note.get("name") and note.get("name_source") != "derived":
        return False
    epoch = read_pass.transcript_activity_epoch(session_id, str(note.get("cwd") or ""))[0]
    return epoch is None or epoch <= born + _SHORT_LIVED_SESSION_S


class WatchCallerUnresolvedError(RuntimeError):
    """Raised when no caller session id was passed and none resolves from the harness or session registry."""


class WatchAlreadyHeldError(RuntimeError):
    """Raised by `main` when arming would create a second live watcher.

    DISTINCT FROM C1 (`watch_heartbeat.stamp`'s own fresh-and-foreign
    decline), deliberately: that guard stops a WRITE from clobbering a
    newer record once two watches are already both running. This guard
    stops the SECOND ARM from ever starting -- the case C1 alone cannot
    reach, because two armed watchers just keep declining each other's
    writes forever instead of one of them never existing. Same predicate
    (`watch_heartbeat.is_fresh_and_foreign`), two call sites, per that
    function's own docstring.

    `cross-repo/inbox/2026-08-31-coordinator-content-repo-em-watch-arm-refusal-yes-please.md`
    accepts this repo's own proposal: half a handover -- crown and watcher
    both armed, each believing the other holds it -- is their doctrine's
    worse-than-neither case. Landing this is what lets the sibling repo
    delete the operator-remembers prose in `coordinator/skills/group-em/SKILL.md`
    and `coordinator/agents/fleet-watch.md`, written there as an explicit
    stopgap ("that prose retires the day arming refuses").
    """


def _refuse_if_already_armed(
    repo_root: str,
    holder_session_id: str,
    writer_session_id: str,
    now_epoch: Optional[float] = None,
) -> None:
    now_epoch = time.time() if now_epoch is None else now_epoch
    record = watch_heartbeat._read_record(watch_heartbeat.watch_path(repo_root))
    if not watch_heartbeat.is_fresh_and_foreign(
        record, now_epoch, holder_session_id, writer_session_id
    ):
        return
    holder = (record or {}).get("holder_name") or (record or {}).get(
        "holder_session_id"
    ) or "an unknown holder"
    raise WatchAlreadyHeldError(
        f"a watch is already armed for this repo, held by {holder} -- "
        "refusing to arm a second one (it would silently start a half "
        "handover: two watchers, each believing the other holds it)"
    )


def _declination(session_id: str, gate: str, reason: str) -> dict[str, Any]:
    """`session_id` is the diff key: a bare id locally, `<box_id>:<session_id>` for a remote peer."""
    return {"session_id": session_id, "name": None, "gate": gate, "reason": reason}


@_per_tick_registry
def poll_once(
    repo_root: str,
    caller_session_id: str,
    prev_parked: dict[str, bool],
    now: Optional[datetime] = None,
    emit: Callable[[str], None] = print,
    group_em_session_id: Optional[str] = None,
    prev_names: Optional[dict[str, dict[str, Any]]] = None,
    prev_inbox_open: Optional[int] = None,
    box_wide: bool = False,
    sessions: Optional[list[dict[str, Any]]] = None,
) -> tuple[dict[str, bool], list[dict[str, Any]], dict[str, dict[str, Any]], int]:
    """One poll: classify, diff against `prev_parked`, emit PARKED and GONE lines.

    `sessions` is the caller's already-built `read_pass.box_wide_sessions()`: the local roster
    is read from it, never rebuilt.

    Returns `(parked_map, declinations, peer_notes, inbox_open)`: this tick's
    `{session_id: parked_bool}` -- the caller's new `prev_parked` -- this
    tick's declination rows, `{session_id: {"name", "last_seen"}}` for
    every peer seen, which is what the NEXT tick's GONE lines are named
    from (plus `{"gone_reported", "gone_at"}` tombstone-only rows for departed
    sessions, kept `_GONE_TOMBSTONE_TTL_SECONDS`), and this tick's inbox open count -- the caller's new
    `prev_inbox_open`. RAISES on an unreadable registry (`_current_agents`),
    which `main`'s loop and `tick_once` both turn into a POLL-ERROR line;
    every other failure mode stays a plain computation the caller can drive
    without a live registry.

    `prev_inbox_open` is the previous tick's inbox open count -- `None` is
    the honest first-tick answer (no prior to compare against), and an
    INBOX line is emitted ONLY when the count RISES over a known prior,
    same transition discipline as PARKED (module docstring): a tick that
    re-reports the same or a falling depth is the firehose that gets a
    `Monitor` auto-stopped.

    `prev_names` is the previous tick's `peer_notes`, and it is only ever
    read for peers that have LEFT -- a departed session's name cannot be
    resolved any other way. `None` is the honest first-tick answer and
    renders those lines without a name rather than inventing one.

    `group_em_session_id` is the session whose OFFER LOG suppresses lines, which
    is not necessarily the process running this poll -- see `main`. It
    defaults to `caller_session_id`, the case where the Group-EM holds the watch
    itself.

    A `DRIFT goal-board <flag> <id>` line is emitted per goal-board flag absent from the prior
    tick's set, which rides in `peer_notes["goal-board"]` (see `_goal_board_drift`).

    The declination rows carry the `{session_id, name, gate, reason}` shape the
    heartbeat record wants: one row per peer this tick looked at and did NOT
    emit a line for, with the gate that stopped it -- which is what lets a
    reader tell "looked, nothing to do" apart from "did not look".

    These were an out-parameter
    on the argument that no caller had to unpack a tuple, which was already
    false (the same change added `group_em_session_id` and rewrote the call site).
    A function whose product is split between a return value and a mutated
    argument is harder to read for a compatibility that was never bought. Not
    taken from the same finding: collapsing the per-peer rows to one aggregate.
    The sibling writer this record is read by stamps a row per peer with these
    exact gates, and a reader joining the two sources should not have to know
    which producer wrote the tick.
    """
    now = now if now is not None else datetime.now(timezone.utc)
    now_epoch = now.timestamp()

    if group_em_session_id is None:
        group_em_session_id = caller_session_id

    local_id = box_registry.local_box_id()
    snapshot = read_pass.read_remote_snapshot()
    prev_parked = _canonical_keys(prev_parked, local_id)
    prev_names = _canonical_keys(prev_names, local_id) if prev_names is not None else None
    prev_parked = {
        k: v for k, v in prev_parked.items() if not _is_transport_key(k, local_id, (prev_names or {}).get(k))
    }
    if prev_names is not None:
        prev_names = {k: v for k, v in prev_names.items() if not _is_transport_key(k, local_id, v)}
    if prev_names is not None:
        non_em = {k for k, v in prev_names.items() if isinstance(v, Mapping) and not v.get("gone_reported") and v.get("role") not in (None, "em")}
        prev_parked = {k: v for k, v in prev_parked.items() if k not in non_em}
        prev_names = {k: v for k, v in prev_names.items() if k not in non_em}
    held = _held_boxes(prev_parked, snapshot, local_id)
    ended = read_pass.ended_keys(snapshot)
    ended_workers = read_pass.ended_worker_keys(snapshot)

    agents = _current_agents(
        repo_root,
        caller_session_id,
        group_em_session_id,
        box_wide=box_wide,
        snapshot=snapshot,
        **({} if sessions is None else {"sessions": sessions}),
    )
    agents_by_id = {}
    for a in agents:
        key = _watch_key(a, local_id)
        if key is not None:
            agents_by_id[key] = a
    verdicts = _classify_all(repo_root, agents, now=now, box_wide=box_wide, local_id=local_id)
    cur_parked = {sid: bool(v.get("candidate")) for sid, v in verdicts.items()}
    peer_notes = {
        sid: {
            "name": agents_by_id.get(sid, {}).get("name"),
            "last_seen": now_epoch,
            **{f: agents_by_id[sid][f] for f in _WORKER_MARKER_FIELDS if agents_by_id.get(sid, {}).get(f)},
        }
        for sid in cur_parked
    }
    for sid, note in peer_notes.items():
        peer = agents_by_id.get(sid, {})
        running = peer.get("runningSeconds")
        if (
            _box_of(sid, local_id) != local_id
            or not isinstance(running, (int, float))
            or running > _SHORT_LIVED_SESSION_S
        ):
            continue
        row = _registry_row(sid)
        if row is not None and row.path is not None:
            note.update(born=now_epoch - running, cwd=peer.get("cwd"), name_source=row.name_source)
    # A box whose snapshot could not be read this tick says nothing about its sessions:
    # carry each at its prior value so the differ sees no departure and the next
    # tick diffs against the last good read of that box.
    blind_carry, proven_dead = _local_read_loss(
        prev_parked, cur_parked, local_id, prev_names, (caller_session_id, group_em_session_id)
    )
    for key, parked_before in prev_parked.items():
        if key not in cur_parked and (_box_of(key, local_id) in held or key in blind_carry):
            carried = (prev_names or {}).get(key)
            if key in blind_carry:
                since = (carried or {}).get("carry_since")
                if not isinstance(since, (int, float)):
                    since = now_epoch
                if now_epoch - since >= _GONE_TOMBSTONE_TTL_SECONDS:
                    continue
                carried = {**(carried or {}), "carry_since": since}
            cur_parked[key] = parked_before
            if carried is not None:
                peer_notes[key] = dict(carried)
    # A re-park on an unchanged waiting_on+next is a handled park, not news. The
    # last EMITTED signature rides in peer_notes across unparked ticks so a park
    # cycle on the same wait stays quiet; any change re-emits.
    for sid in peer_notes:
        prior_sig = ((prev_names or {}).get(sid) or {}).get("parked_sig")
        if isinstance(prior_sig, str):
            peer_notes[sid]["parked_sig"] = prior_sig
    # GONE fires once per session id: a tombstone rides in peer_notes so a
    # session that re-enters under a new name and leaves again stays quiet.
    for sid, note in (prev_names or {}).items():
        if not note.get("gone_reported"):
            continue
        gone_at = note.get("gone_at")
        if sid in peer_notes:
            peer_notes[sid]["gone_reported"] = True
            peer_notes[sid]["gone_at"] = gone_at
        elif isinstance(gone_at, (int, float)) and now_epoch - gone_at < _GONE_TOMBSTONE_TTL_SECONDS:
            peer_notes[sid] = {"gone_reported": True, "gone_at": gone_at}
        for rehome_key in ("rehome_swept", "rehome_blocked"):
            if rehome_key in note and sid in peer_notes:
                peer_notes[sid][rehome_key] = note[rehome_key]

    watched_repo = (
        "the box"
        if box_wide
        else os.path.basename(os.path.abspath(str(repo_root))) or str(repo_root)
    )
    live_names = {a.get("name") for a in agents_by_id.values() if a.get("name")}
    rehome_swept: set[str] = set()
    rehome_blocked: dict[str, str] = {}

    def _sweep(session_id: str, prior: Mapping[str, Any]) -> None:
        if _box_of(session_id, local_id) != local_id or prior.get("rehome_swept"):
            return
        swept, blocked_sig = _rehome_dead_session(
            repo_root,
            remote_identity.parse_key(session_id, local_id)[1],
            group_em_session_id,
            local_id,
            emit,
            prior_blocked=prior.get("rehome_blocked"),
        )
        if swept:
            rehome_swept.add(session_id)
        elif blocked_sig:
            rehome_blocked[session_id] = blocked_sig

    gone_now = gone(prev_parked, cur_parked, held, local_id)
    for session_id in gone_now:
        if session_id in (caller_session_id, group_em_session_id):
            continue
        prior = (prev_names or {}).get(session_id) or {}
        _sweep(session_id, prior)
        if _is_transient_worker_peer(session_id, local_id):
            continue
        if session_id in ended_workers or _is_local_worker_key(session_id, local_id, prior):
            continue
        if prior.get("gone_reported"):
            continue
        if _box_of(session_id, local_id) != local_id:
            if session_id not in ended:
                first_absent = prior.get("first_absent_at")
                if not isinstance(first_absent, (int, float)):
                    first_absent = now_epoch
                if now_epoch - first_absent < _GONE_TOMBSTONE_TTL_SECONDS:
                    cur_parked[session_id] = prev_parked[session_id]
                    peer_notes[session_id] = {**prior, "first_absent_at": first_absent}
                continue
        elif not prior.get("absent_ticks") and session_id not in proven_dead:
            # First absent tick: carry the session so a one-tick blip is silent;
            # GONE fires only when it is absent on the next tick too.
            cur_parked[session_id] = prev_parked[session_id]
            peer_notes[session_id] = {**prior, "absent_ticks": 1}
            continue
        peer_notes.setdefault(session_id, {"gone_reported": True, "gone_at": now_epoch})
        if _box_of(session_id, local_id) == local_id and _short_lived_unregistered(session_id, prior):
            continue
        last_seen = prior.get("last_seen")
        emit(
            _gone_line(
                session_id,
                watched_repo,
                now,
                name=None if prior.get("name") in live_names else prior.get("name"),
                last_seen_epoch=last_seen if isinstance(last_seen, (int, float)) else None,
            )
        )

    # A tombstoned sid whose death witness arrived after its GONE tick stays un-swept: re-check only its witness.
    for session_id, note in (prev_names or {}).items():
        if (
            isinstance(note, Mapping)
            and note.get("gone_reported")
            and not note.get("rehome_swept")
            and session_id not in gone_now
            and session_id not in cur_parked
            and session_id in peer_notes
            and session_id not in (caller_session_id, group_em_session_id)
        ):
            _sweep(session_id, note)

    for session_id in rehome_swept:
        peer_notes[session_id] = {
            **(peer_notes.get(session_id) or {}),
            "rehome_swept": True,
        }
    for session_id, sig in rehome_blocked.items():
        peer_notes[session_id] = {
            **((prev_names or {}).get(session_id) or {}),
            **(peer_notes.get(session_id) or {}),
            "rehome_blocked": sig,
        }

    declinations: list[dict[str, Any]] = []
    transitioned = transitions(prev_parked, cur_parked)
    for session_id in transitioned:
        if _cooldown_active(repo_root, group_em_session_id, session_id, now_epoch):
            declinations.append(
                _declination(session_id, "cooldown", "answered-within-cooldown")
            )
            continue
        peer = agents_by_id.get(session_id, {})
        is_remote = bool(peer.get("remote"))
        if not is_remote and _recent_contact(
            repo_root,
            group_em_session_id,
            _holder_name(agents, group_em_session_id),
            session_id,
            peer.get("name"),
            peer.get("cwd") or repo_root,
            now_epoch,
        ):
            declinations.append(
                _declination(session_id, "recent-contact", "sendmessage-within-window")
            )
            continue
        line = _parked_line(
            _peer_repo_root(peer, repo_root, box_wide),
            session_id,
            verdicts[session_id],
            peer.get("cwd"),
            now,
            name=peer.get("name"),
            remote=is_remote,
        )
        sig = _park_signature(line)
        if sig is not None and sig == peer_notes.get(session_id, {}).get("parked_sig"):
            declinations.append(
                _declination(session_id, "unchanged-park", "same-waiting_on-and-next")
            )
            continue
        if sig is not None and session_id in peer_notes:
            peer_notes[session_id]["parked_sig"] = sig
        emit(line)

    transitioned_set = set(transitioned)
    for session_id, verdict in verdicts.items():
        if session_id in transitioned_set:
            continue
        declinations.append(
            _declination(
                session_id, "not-a-candidate", str(verdict.get("reason") or "not-parked")
            )
        )

    cur_inbox_open, inbox_total, inbox_taken_at = _inbox_counts(repo_root)
    if prev_inbox_open is not None and cur_inbox_open > prev_inbox_open:
        emit(_inbox_line(cur_inbox_open, inbox_total, inbox_taken_at))

    board_note = _goal_board_drift(now, prev_names, emit)
    if board_note is not None:
        peer_notes[_GOAL_BOARD_NOTE_KEY] = board_note

    _low_disk_tick(now_epoch, emit, caller_session_id)

    return cur_parked, declinations, peer_notes, cur_inbox_open


def parked_state_path(repo_root: str) -> str:
    return os.path.join(repo_root, _PARKED_STATE_RELATIVE_PATH)


def load_prev_parked(repo_root: str) -> dict[str, bool]:
    payload = _load_prev_record(repo_root)
    parked = payload.get("parked")
    if not isinstance(parked, dict):
        return {}
    return {
        str(sid): bool(value)
        for sid, value in parked.items()
        if isinstance(sid, str)
    }


def load_prev_peers(repo_root: str) -> dict[str, dict[str, Any]]:
    payload = _load_prev_record(repo_root)
    peers = payload.get("peers")
    if not isinstance(peers, dict):
        return {}
    return {
        str(sid): note
        for sid, note in peers.items()
        if isinstance(sid, str) and isinstance(note, dict)
    }


def _load_prev_record(repo_root: str) -> dict[str, Any]:
    try:
        with open(parked_state_path(repo_root), "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_prev_parked(
    repo_root: str,
    parked: dict[str, bool],
    peers: Optional[dict[str, dict[str, Any]]] = None,
    load: Optional[dict[str, Any]] = None,
    memory: Optional[dict[str, Any]] = None,
    links: Optional[dict[str, str]] = None,
    orphans: Optional[dict[str, bool]] = None,
    balance: Optional[dict[str, Any]] = None,
) -> bool:
    payload: dict[str, Any] = {"parked": dict(parked)}
    if balance is not None:
        payload["balance"] = dict(balance)
    if orphans is not None:
        payload["orphans"] = dict(orphans)
    if links is not None:
        payload["links"] = dict(links)
    if memory is not None:
        payload["memory"] = dict(memory)
    if peers is not None:
        payload["peers"] = dict(peers)
    if load is not None:
        payload["load"] = dict(load)
    return watch_heartbeat.write_atomic(parked_state_path(repo_root), payload)


def _resolve_caller_and_gem_ids(
    caller_session_id: Optional[str], group_em_session_id: Optional[str]
) -> tuple[str, str]:
    """`main` and `tick_once` share this defaulting exactly: an unset caller
    id resolves off the harness's own `CLAUDE_CODE_SESSION_ID`
    (`read_pass.caller_session_id()`), never guessed from roster shape; an
    unset Group-EM id defaults to the caller's own -- see each entry point's
    own docstring for why the two are a separate question at all.

    An unset caller id that resolves nowhere raises `WatchCallerUnresolvedError`:
    the heartbeat stamp refuses an empty writer id, so an empty string would
    only defer the refusal to a bare, unnamed error. An explicitly passed id,
    empty included, is taken as given.
    """
    if caller_session_id is None:
        caller_session_id = read_pass.caller_session_id()
        if not caller_session_id:
            raise WatchCallerUnresolvedError(
                "group-em-watch: no caller session id resolvable (harness session id and the "
                "session registry both empty); pass --caller-session-id"
            )
    if group_em_session_id is None:
        group_em_session_id = caller_session_id
    return caller_session_id, group_em_session_id


def _emit_for(stream: TextIO) -> Callable[[str], None]:

    def emit(line: str) -> None:
        print(line, file=stream, flush=True)

    return emit


def _poll_error_line() -> str:
    """The `POLL-ERROR <one-line traceback>` both entry points report from
    the current exception -- `limit=1`, collapsed to one line so a broken
    stream cannot make reporting the error fail worse than the error itself.
    """
    return "POLL-ERROR " + traceback.format_exc(limit=1).strip().replace("\n", " | ")


def _prune_spool(repo_root: str) -> None:
    """Age-bound the spool now that this tick has classified off the live registry.

    BOTH TICK PATHS PRUNE, and that is the whole answer to "who bounds the
    spool": `tick_once` (the `--once` wake) and `main`'s held loop alike. A
    repo whose watch is a healthy held `Monitor` and whose cron never fires
    would otherwise spool into a file nothing ever shortened -- and at the
    volume the sibling plane's producer actually writes (`PAUSED:turn-ended`,
    one record per turn end per session) that is unbounded growth presenting
    as a perfectly healthy watch. `poll_once` still classifies off the live
    registry every tick with no debounce (`watch_spool` module docstring,
    "THE SPOOL IS A DOORBELL"); this call is pure housekeeping, unrelated to
    that classify. It is no longer a blind truncate: `watch_spool.prune`
    keeps a `_RETENTION_WINDOW_SECONDS` window so the sibling DoE plane's
    `coordinator:fleet-watch` reader -- which polls this file and triages it
    -- cannot see it emptied between its own polls (`watch_spool` module
    docstring, "RETENTION IS AGE-BOUNDED").

    NEVER RAISES, and the `except` below is what makes that true rather than
    inherited. `watch_spool.prune` catches the I/O classes it names and
    returns False, which covers the failures anyone predicted; it does not
    promise the ones nobody did. This runs inside `main`'s held loop, where an
    uncaught exception does not cost a tick -- it ends the watch process, and a
    watch that died while housekeeping reads from outside exactly like a quiet
    fleet. A spool that could not be pruned costs disk space, never
    correctness. Same posture as `watch_heartbeat.stamp`: a failed housekeeping
    write must not be able to end a working watch.
    """
    try:
        watch_spool.prune(repo_root)
    except Exception:
        pass


_SATURATION_SAMPLE_S = 120.0


def _saturation_gap_s(tick_interval_seconds: float) -> float:
    """Longest gap between counted samples that still continues a streak: the sample TTL, or two ticks."""
    from coordinator_core.group_em.capacity_record import TTL_S

    return max(TTL_S, 2.0 * float(tick_interval_seconds))


def _saturation_local_row(prev_cpu: Any, home: Any, now: float) -> tuple[dict, dict]:
    """``(row, cpu_state)``: this box's saturation row in `saturated_boxes`' shape, spawn-free."""
    from coordinator_core.group_em import fleet_live, gpu_sample

    busy, cpu_state = box_load.cpu_busy_pct(prev_cpu)
    row = {
        "box_id": box_registry.local_box_id(home),
        "alias": fleet_live.box_alias(None),
        "stale": False,
        "local": True,
        "sampled_at": now,
        "os": gpu_sample.host_system(),
        "cpu_pct": busy,
        "load5": box_load.read_load5(),
        "cores": box_load.core_count(),
    }
    return row, cpu_state


def _saturation_local_top(row: dict) -> list:
    if row.get("os") == "Windows":
        from coordinator_core.group_em import capacity_probe

        return capacity_probe._top_cpu()
    return box_load.top_attributed()


def _saturation_storm() -> Any:
    """The local Windows storm sample, or False when it could not be measured."""
    try:
        from coordinator_core.group_em import proc_storm

        result = proc_storm.sample()
        return False if result is None else result
    except Exception:
        return False


def _saturation_tick(
    prev: Any,
    emit: Callable[[str], None],
    now: Optional[float] = None,
    max_gap_s: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Judge every box's CPU saturation and emit one `SATURATION` line per box whose streak just completed.

    Rows are this box's own sample plus `capacity_record.saturated_boxes` (the fleet snapshot the watch
    keeps warm), so a remote box needs no watch of its own. Returns `{"boxes", "cpu"}` to persist, and
    `prev` unchanged on any failure. Spawns nothing; the local top processes are read only on fire
    (one `ps` on POSIX). Never raises: a load probe must not fail a wake."""
    try:
        from coordinator_core._settings_home import settings_home
        from coordinator_core.group_em import capacity_record, cpu_saturation, fleet_live

        clock = time.time() if now is None else now
        home = settings_home()
        old = prev if isinstance(prev, dict) else {}
        local, cpu_state = _saturation_local_row(old.get("cpu"), home, clock)
        local_names = {
            box_registry.fold_box_id(n) for n in (local["box_id"], local["alias"]) if isinstance(n, str) and n
        }
        rows = [local] + [
            r
            for r in capacity_record.saturated_boxes(home, local["box_id"], clock)
            if not {box_registry.fold_box_id(str(r.get("box_id") or "")), box_registry.fold_box_id(str(r.get("alias") or ""))}
            & local_names
        ]
        limits = cpu_saturation.thresholds()
        boxes, fired = cpu_saturation.advance_boxes(
            old.get("boxes"),
            rows,
            limits["busy_pct"],
            limits["ticks"],
            capacity_record.TTL_S if max_gap_s is None else max_gap_s,
        )
        for row in fired:
            is_local = row.get("box_id") == local["box_id"]
            # Sample before the top-process read, so that read's own load stays out of the window.
            storm = _saturation_storm() if is_local and row.get("os") == "Windows" else None
            top = _saturation_local_top(row) if is_local else row.get("top_cpu")
            emit(
                cpu_saturation.saturation_line(
                    str(row.get("alias") or row.get("box_id")),
                    row.get("busy"),
                    limits["ticks"],
                    top,
                    row.get("load5"),
                    row.get("cores"),
                    storm=storm,
                )
            )
        return {"boxes": boxes, "cpu": cpu_state}
    except Exception:
        return prev if isinstance(prev, dict) else None


_PROCESS_LOAD_INTERVAL_S = 3600.0
_PROCESS_LOAD_TIMEOUT_S = 30.0
#: Share of that join a command may run; the rest builds the unit and ends the job.
_PROCESS_LOAD_HANG_SHARE = 0.8
#: Process time per run above which one command of a unit is slow.
_PROCESS_LOAD_BAR_S = 0.5
#: Cadence of a slow or unmeasurable part, and of the repeated UNMEASURED line.
_PROCESS_LOAD_SLOW_S = 86400.0


def _process_load_is_windows() -> bool:
    return os.name == "nt"


def _process_load_state_path() -> str:
    """`<budget file>.state.json` under an overriding budget, else one file under the settings home."""
    override = os.environ.get("COORDINATOR_PROCESS_LOAD_BUDGET")
    if override:
        return f"{override}.state.json"
    from coordinator_core._settings_home import settings_home

    return os.path.join(str(settings_home()), "group-em", "process-load.json")


def _process_load_save(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write_bytes(path, json.dumps(state, sort_keys=True).encode("utf-8"))


def _process_load_check(
    process_load: Any, unit: str, budget: Optional[dict], part: int, seen: list
) -> dict:
    """`check()` for one command of a unit on a daemon thread; a hang or a raise reads as unmeasured.

    `part` is the command's index (0 when the unit no longer has that many), so the parts' process
    counts sum to the unit's. `seen` receives the unit's whole command count. The command's limit
    ends a hang before the join gives up, so its spent CPU is reported.
    """
    from coordinator_core.benchmarks import process_load_workload

    box: list = []

    @contextlib.contextmanager
    def units_from(names: Any) -> Any:
        with process_load_workload.units(names, isolated=True) as built:
            seen.extend(len(u.commands) for u in built)
            yield [dataclasses.replace(u, commands=limited(u.commands)) for u in built]

    def limited(commands: tuple) -> tuple:
        chosen = commands[part:part + 1] or commands[:1]
        share = _PROCESS_LOAD_TIMEOUT_S * _PROCESS_LOAD_HANG_SHARE / max(1, len(chosen))
        return tuple(dataclasses.replace(c, timeout_s=min(c.timeout_s, share)) for c in chosen)

    def run() -> None:
        try:
            box.append(process_load.check(names=[unit], budget=budget, units_from=units_from))
        except Exception as exc:
            box.append({"verdict": "unmeasured", "reason": type(exc).__name__})

    worker = threading.Thread(target=run, name="group-em-process-load", daemon=True)
    worker.start()
    worker.join(_PROCESS_LOAD_TIMEOUT_S)
    if box:
        return box[0]
    return {"verdict": "unmeasured", "reason": f"{unit} check timed out",
            "process_s": _PROCESS_LOAD_TIMEOUT_S}


def _process_load_resting(record: dict, part: int, clock: float) -> bool:
    """True for a command over the bar twice running and read within the last day."""
    hits = record.get("hits") or []
    ran = record.get("ran") or []
    return part < len(hits) and hits[part] >= 2 and 0 <= clock - ran[part] < _PROCESS_LOAD_SLOW_S


def _process_load_due(record: dict, clock: float) -> list:
    """The unit's parts that may run now; empty when the unit is to be skipped."""
    if record.get("fails", 0) >= 2 and 0 <= clock - record.get("tried", 0.0) < _PROCESS_LOAD_SLOW_S:
        return []
    parts = max(1, int(record.get("commands", 0)))
    return [p for p in range(parts) if not _process_load_resting(record, p, clock)]


def _process_load_sized(values: Any, size: int, fill: Any) -> list:
    values = list(values or [])[:size]
    return values + [fill] * (size - len(values))


def _process_load_overdue(unit: str, record: dict, clock: float) -> Optional[str]:
    """The daily UNMEASURED line for a unit with no count for a day, marking it said; else None."""
    since = record.get("since")
    if since is None or clock - record.get("said", since) < _PROCESS_LOAD_SLOW_S:
        return None
    record["said"] = clock
    return (f"PROCESS-LOAD UNMEASURED {unit} no count for {(clock - since) / 3600:.0f} h: "
            f"{record.get('reason')}")


def _process_load_tick(emit: Callable[[str], None], now: Optional[float] = None) -> None:
    """Check one workload unit's process count against its budget, hourly per box.

    A unit is read one command an hour on consecutive hours and the summed count is judged; a
    multi-command unit turns red on two cycles in a row over budget. A command over
    `_PROCESS_LOAD_BAR_S` per run on two consecutive readings, or a unit unmeasured twice running, is
    re-read once a day, its last count standing in between. No unit leaves the rotation.

    The hour is claimed without a lock, so two watches ticking at the same moment can both check.

    Emits `PROCESS-LOAD RED` when a unit turns red and `PROCESS-LOAD UNMEASURED` when the check stops
    being able to measure, repeated daily for each unit that has had no count for a day. The state is
    claimed before the check runs. Silent off Windows. Never raises.
    """
    try:
        if not _process_load_is_windows():
            return
        from coordinator_core.benchmarks import process_load, process_load_workload

        clock = time.time() if now is None else now
        path = _process_load_state_path()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        if 0 <= clock - float(state.get("checked_at", float("-inf"))) < _PROCESS_LOAD_INTERVAL_S:
            return
        budget = process_load.load_budget()
        stamp = json.dumps(budget, sort_keys=True)
        units = state.get("units") if state.get("budget") == stamp else None
        units = dict(units or {})
        names = list(process_load_workload.CHEAP_UNITS)
        start = int(state.get("next", 0))
        order = [names[(start + i) % len(names)] for i in range(len(names))]
        unit = next((n for n in order if _process_load_due(units.get(n, {}), clock)), None)
        lines = [_process_load_overdue(n, held, clock) for n, held in units.items() if n != unit]
        lines = [line for line in lines if line]
        state.update(checked_at=clock, budget=stamp, units=units)
        if unit is not None:
            state["next"] = (names.index(unit) + 1) % len(names)
        _process_load_save(path, state)
        if unit is None:
            for line in lines:
                emit(line)
            return

        record = dict(units.get(unit, {}))
        due = _process_load_due(record, clock)
        part = next((p for p in due if p >= int(record.get("part", 0))), due[0])
        seen: list = []
        result = _process_load_check(process_load, unit, budget, part, seen)
        commands = seen[0] if seen else int(record.get("commands", 0))
        changed = "commands" in record and record["commands"] != commands
        if changed:
            record.update(counts=[], hits=[], ran=[])
        parts = max(1, commands)
        if part >= parts:
            part = 0
        counts = _process_load_sized(record.get("counts"), parts, None)
        hits = _process_load_sized(record.get("hits"), parts, 0)
        ran = _process_load_sized(record.get("ran"), parts, 0.0)
        reading = (result.get("units") or {}).get(unit) or {}
        limit = (((budget or {}).get("windows") or {}).get("units") or {}).get(unit)
        cost = float(result.get("process_s") or 0.0) / max(1, int(result.get("runs") or 1))
        hits[part] = hits[part] + 1 if cost > _PROCESS_LOAD_BAR_S else 0
        ran[part] = clock
        record.update(hits=hits, ran=ran, tried=clock)
        if seen:
            record["commands"] = commands
        pending = False
        if "processes" in reading and limit is not None:
            record.update(unmeasured=False, fails=0)
            state["unmeasured"] = None
            counts[part] = reading["processes"]
            later = [p for p in range(part + 1, parts) if not _process_load_resting(record, p, clock)]
            total = None
            if changed and parts > 1:
                record["part"] = 0
                pending = True
            elif later:
                record["part"] = later[0]
                pending = True
            else:
                record["part"] = 0
                if all(c is not None for c in counts):
                    total = sum(counts)
            if total is not None:
                over = total > limit
                if parts == 1:
                    red = unit in (result.get("red") or [])
                else:
                    red = over and bool(record.get("over_once") or record.get("red"))
                if red and not record.get("red"):
                    lines.append(f"PROCESS-LOAD RED {unit} processes={total} budget={limit}")
                record.update(red=red, over_once=over)
                record.pop("since", None)
                record.pop("said", None)
        else:
            reason = result.get("reason") or reading.get("unmeasured") or "no budget"
            record.setdefault("since", clock)
            record["reason"] = reason
            # The per-unit flag stops a unit that stays unmeasured repeating after another measures.
            if not state.get("unmeasured") and not record.get("unmeasured"):
                lines.append(f"PROCESS-LOAD UNMEASURED {reason}")
                record["said"] = clock
            else:
                lines += [line for line in [_process_load_overdue(unit, record, clock)] if line]
            counts[part] = None
            # The same command is read next, so its second failure slows the unit.
            record.update(unmeasured=True, part=part, fails=record.get("fails", 0) + 1)
            state["unmeasured"] = reason
        record["counts"] = counts
        if pending:
            state["next"] = names.index(unit)
        units[unit] = record
        _process_load_save(path, state)
        for line in lines:
            emit(line)
    except Exception:  # noqa: BLE001 - a tick never dies on this check
        return


def _saturation_between_ticks(repo_root: str, tick_interval_seconds: float) -> list[str]:
    """One mid-wait saturation sample for `until_event`: refresh the fleet snapshot off-thread, judge,
    write back only the record's `load` key. Returns the lines fired; never raises."""
    try:
        kick_fleet_refresh()
        buffer = io.StringIO()
        state = _saturation_tick(
            _load_prev_record(repo_root).get("load"),
            _emit_for(buffer),
            None,
            _saturation_gap_s(tick_interval_seconds),
        )
        if state is not None:
            # Re-read: a fired sample takes seconds, and a concurrent wake may have written meanwhile.
            record = _load_prev_record(repo_root)
            record["load"] = state
            watch_heartbeat.write_atomic(parked_state_path(repo_root), record)
        return [line for line in buffer.getvalue().splitlines() if line.strip()]
    except Exception:
        return []


def _read_memory():
    from coordinator_core.bash_guards._host_probe import read_available_mb

    return read_available_mb()


def _memory_floor_mb() -> Optional[int]:
    """The machine-local RAM floor the admission guard denies under, or None when unconfigured."""
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards._heavy_admission_contract import KEY_FREE_RAM_FLOOR_MB

    try:
        value = int(machine_resolver.merged_flat_registry().get(KEY_FREE_RAM_FLOOR_MB))
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _process_census():
    from coordinator_core.bash_guards._host_probe import HostPrimitives

    return HostPrimitives.snapshot()


def _host_primitives():
    from coordinator_core.bash_guards._host_probe import HostPrimitives

    return HostPrimitives


def _reap_orphans() -> list:
    """PIDs `orphan_reap.reap` terminated (grep/find aged >= 30 min under a dead parent); [] when it cannot run."""
    from coordinator_core.bash_guards._host_probe import HostPrimitives
    from coordinator_core.box_memory import orphan_reap

    return list(orphan_reap.reap(HostPrimitives) or [])


_CENSUS_UNREAD = object()
_EPOCH_MATCH_S = 2


def _ctime_epoch_s(ctime: int) -> Optional[int]:
    """`ProcRow.ctime` as Unix epoch seconds; None where the unit is not wall-clock (Linux ticks since boot)."""
    from coordinator_core.bash_guards._host_probe import ctime_units_per_second
    from coordinator_core.box_memory.pressure import _FILETIME_EPOCH_OFFSET_S

    if sys.platform == "win32":
        return int(ctime / ctime_units_per_second()) - _FILETIME_EPOCH_OFFSET_S
    if sys.platform == "darwin":
        return int(ctime / ctime_units_per_second())
    return None


def _session_for_claude(repo_root: str, claude_pid: int, claude_ctime: int) -> Optional[str]:
    """The live session id whose `meta.json` `stable_pid` and start epoch match this claude, else None.

    Archived sessions share a claude pid across resume, so only live (non-dot) directories are scanned.
    """
    epoch = _ctime_epoch_s(claude_ctime)
    if epoch is None:
        return None
    from coordinator_core.session import core

    root = core.sessions_dir(repo_root)
    if not root or not os.path.isdir(root):
        return None
    for name in os.listdir(root):
        if name.startswith("."):
            continue
        try:
            with open(os.path.join(root, name, "meta.json"), "r", encoding="utf-8") as fh:
                meta = json.load(fh)
            if int(meta.get("stable_pid") or 0) != claude_pid:
                continue
            if abs(int(meta.get("stable_pid_start_epoch") or 0) - epoch) <= _EPOCH_MATCH_S:
                return name
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return None


def _orphan_line(hit: dict, owner: Optional[str]) -> str:
    cmd = " ".join(str(hit.get("cmdline") or "").split())[:200]
    cpu = hit.get("cpu_s")
    mins = f"{cpu / 60.0:.1f}" if isinstance(cpu, (int, float)) else "?"
    return (
        f"ORPHAN possibly-orphaned stdin python pid={hit.get('pid')} cmdline={cmd!r} "
        f"cpu_min={mins} action={hit.get('action')} owner={owner or 'unresolved'}"
    )


def _stdin_python_tick(
    repo_root: str, emit: Callable[[str], None], census: Any
) -> Optional[dict[str, bool]]:
    """Run `orphan_reap.reap_stdin_python` over this tick's census; one `ORPHAN` line and, when the
    owning session resolves, one inbox line per not-yet-reported hit. Returns the (pid, ctime) record to
    persist, pruned to the processes still in the census, or None when the class could not run.

    Reads no second census and spawns nothing. Never raises.
    """
    try:
        if not census:
            return None
        from coordinator_core.box_memory import orphan_reap

        prev = _load_prev_record(repo_root).get("orphans")
        prev = prev if isinstance(prev, dict) else {}
        live = {f"{r.pid}:{r.ctime}" for r in census}
        record = {k: v for k, v in prev.items() if k in live}
        for hit in orphan_reap.reap_stdin_python(census, _host_primitives()):
            key = f"{hit['pid']}:{hit['ctime']}"
            record[key] = True
            if key in prev:
                continue
            owner = None
            try:
                claude = hit.get("session")
                if claude:
                    owner = _session_for_claude(repo_root, claude["claude_pid"], claude["claude_ctime"])
            except Exception:
                owner = None
            line = _orphan_line(hit, owner)
            emit(line)
            if owner:
                try:
                    from coordinator_core.group_em import box_send

                    box_send.send(box_registry.local_box_id(), owner, line)
                except Exception:
                    pass
        _waiting_shell_lines(emit, census, record)
        return record
    except Exception:
        return None


_WAITING_SHELL_REPEAT_S = 86400.0


def _shell_facts(pid: int) -> tuple:
    """`(cpu seconds, folder, command)` of `pid`, "?" for each that cannot be read."""
    import psutil

    facts = []
    for read in (
        lambda p: round(sum(p.cpu_times()[:2])), lambda p: p.cwd(), lambda p: " ".join(" ".join(p.cmdline()).split()),
    ):
        try:
            facts.append(read(psutil.Process(pid)))
        except (psutil.Error, OSError):
            facts.append("?")
    return tuple(facts)


def _waiting_shell_lines(emit: Callable[[str], None], census: Any, record: dict) -> None:
    """One `WAITING-SHELL` line a day per shell `orphan_reap.waiting_shells` finds; `record` keeps when.
    Ends none, and sends the line nowhere: a command line can hold a secret, so it stays in this output. Never raises."""
    try:
        _emit_waiting_shells(emit, census, record)
    except Exception:
        pass


def _emit_waiting_shells(emit: Callable[[str], None], census: Any, record: dict) -> None:
    from coordinator_core.bash_guards._host_probe import ctime_units_per_second
    from coordinator_core.box_memory import orphan_reap, pressure

    clock, now = time.time(), pressure.now_ctime()
    for row, parent in orphan_reap.waiting_shells(census, now):
        key = f"{row.pid}:{row.ctime}"
        told = record.get(key)
        if isinstance(told, float) and 0 <= clock - told < _WAITING_SHELL_REPEAT_S:
            continue
        record[key] = float(clock)
        cpu, folder, command = _shell_facts(row.pid)
        hours = (now - row.ctime) / ctime_units_per_second() / 3600
        emit(
            f"WAITING-SHELL pid={row.pid} age_h={hours:.0f} cpu_s={cpu} parent={parent} folder={ascii(folder)} "
            f"command_end={ascii(command[-80:])}: no working child in this sample. A live session may still wait for "
            "it: ask before ending it."
        )


def _held_runs_tick(repo_root: str, emit: Callable[[str], None]) -> None:
    """One `HELD <run_id> by <holder> until <release>` line per run whose record dir holds `held.json`.

    One glob over the warp home, one open per hit; no git, no spawn. Never raises.
    """
    try:
        import glob
        from pathlib import Path

        from coordinator_core.ops.dispatch_emit import run_hold
        from coordinator_core.session import record_homes

        pattern = os.path.join(glob.escape(record_homes.home_dir(repo_root, "warp")), "*", run_hold.HELD_FILE)
        for path in sorted(glob.glob(pattern)):
            run_dir = Path(path).parent
            hold = run_hold.read_hold(run_dir)
            if hold is not None:
                emit(f"HELD {run_dir.name} by {hold.holder_session} until {hold.release_condition}")
    except Exception:
        return


def _memory_tick(
    repo_root: str, emit: Callable[[str], None], census: Any = _CENSUS_UNREAD
) -> Optional[dict[str, bool]]:
    """Emit `MEMORY` lines on a pressure TRANSITION (low available RAM, grep storm), each naming its
    remedy; reap dead-parent grep/find while either holds. Returns the flags to persist, or None.

    The watch reports and reaps; it never trims (the trim needs elevation and sits at the guard).
    One in-process memory read and one process-table read, no spawn. Never raises.
    """
    from coordinator_core.box_memory import pressure

    try:
        prev = _load_prev_record(repo_root).get("memory")
        prev = prev if isinstance(prev, dict) else {}
        was_low, was_storm = bool(prev.get("low")), bool(prev.get("storm"))

        reading = _read_memory()
        floor = _memory_floor_mb()
        verdict = pressure.classify(reading, floor) if floor else pressure.UNKNOWN
        low = was_low if verdict == pressure.UNKNOWN else verdict == pressure.LOW

        if census is _CENSUS_UNREAD:
            census = _process_census()
        count = pressure.storm_count(census, _host_primitives()) if census is not None else None
        storming = was_storm if count is None else count >= pressure.DEFAULT_STORM_THRESHOLD

        if low and not was_low:
            line = (
                f"MEMORY low-memory avail={reading.avail_mb}MB floor={floor}MB "
                f"remedy: {pressure.remedy_text(pressure.KIND_LOW_MEMORY)}"
            )
            if storming:
                line += f"; {pressure.remedy_text(pressure.KIND_GREP_STORM)}"
            emit(line)
        if storming and not was_storm:
            emit(
                f"MEMORY grep-storm count={count} threshold={pressure.DEFAULT_STORM_THRESHOLD} "
                f"remedy: {pressure.remedy_text(pressure.KIND_GREP_STORM)}"
            )
        if low or storming:
            try:
                reaped = _reap_orphans()
            except Exception:
                reaped = []
            if reaped:
                emit("MEMORY reaped orphaned grep/find pids=" + ",".join(str(p) for p in reaped))
        return {"low": low, "storm": storming}
    except Exception:
        return None


def _job_ram_mb(pids: list) -> Optional[float]:
    """Measured peak working set (MiB) summed over the live ``pids``; None when none can be read."""
    try:
        import psutil
    except ImportError:
        return None
    total, seen = 0, False
    for pid in pids:
        try:
            info = psutil.Process(int(pid)).memory_info()
        except (psutil.Error, OSError, ValueError, TypeError):
            continue
        total += getattr(info, "peak_wset", None) or info.rss
        seen = True
    return round(total / (1024 * 1024), 1) if seen else None


def _capacity_jobs(vram_by_pid: dict) -> list:
    """One job row per open admission run: measured RAM and VRAM of its pids, never a made-up zero."""
    from coordinator_core.group_em import admission_post

    records = _open_run_records(str(admission_post.admission_path())) or []
    jobs = []
    for rec in records:
        if rec.get("drained_from"):
            continue
        pids = rec.get("pids") if isinstance(rec.get("pids"), list) else []
        vram = [vram_by_pid[p] for p in pids if p in vram_by_pid]
        cores = rec.get("cores")
        jobs.append(
            {
                "run": rec.get("run"),
                "job_type": rec.get("job_type") or rec.get("run"),
                "session_id": rec.get("session_id"),
                "peak_ram_mb": _job_ram_mb(pids),
                "peak_vram_mib": sum(vram) if vram else None,
                "cores": cores if isinstance(cores, int) and cores >= 1 else None,
            }
        )
    return jobs


def _capacity_sample() -> dict:
    """This box's measured resources: RAM, cores, load, GPU and the open runs' peaks. No spawn."""
    from coordinator_core.group_em import gpu_sample
    from coordinator_core.telemetry import host_sampler

    try:
        from coordinator_core.bash_guards import _heavy_command_class as hcc

        physical = hcc._load_box_memory_host().physical_cores()
    except Exception:
        physical = os.cpu_count() or 1
    avail, total = host_sampler.avail_mb()
    cpu_load = host_sampler.read_load().get("cpu_load")
    reading = gpu_sample.sample()
    sample = {
        "os": gpu_sample.host_system(),
        "arch": gpu_sample.host_arch(),
        "cores_physical": physical,
        "cores_logical": os.cpu_count(),
        "load_pct": None if cpu_load is None else round(cpu_load * 100.0, 1),
        "ram_total_mb": total,
        "ram_avail_mb": avail,
        "jobs": _capacity_jobs(reading.get("vram_by_pid") or {}),
    }
    if "gpus" in reading:
        sample["gpus"] = reading["gpus"]
    else:
        sample["gpu_unavailable"] = reading.get("gpu_unavailable")
    return sample


def capacity_tick() -> bool:
    """Stamp this box's capacity record; False when the read or write failed. Never raises."""
    from coordinator_core.group_em import capacity_record

    try:
        return capacity_record.stamp(_capacity_sample())
    except Exception:
        return False


_FLEET_REFRESH_AFTER_S = 60.0
_fleet_thread: Optional[threading.Thread] = None


def _fleet_snapshot_due(now: Optional[float] = None) -> bool:
    """True when no snapshot row exists or the freshest row is older than `_FLEET_REFRESH_AFTER_S`."""
    from coordinator_core.group_em import fleet_live

    rows = fleet_live.read_live_snapshot(_FLEET_REFRESH_AFTER_S, now)
    ages = [r["age_s"] for r in rows if isinstance(r.get("age_s"), (int, float))]
    return not ages or min(ages) > _FLEET_REFRESH_AFTER_S


def kick_fleet_refresh() -> Optional[threading.Thread]:
    """Start `fleet_live.gather` on a daemon thread when the live snapshot is over 60s old; never on the tick.

    One at a time in this process, and one per box across processes: a non-blocking lock beside the
    snapshot is skipped when held, so concurrent watchers never fan out ssh twice. Never raises.
    """
    global _fleet_thread
    try:
        from coordinator_core.group_em import fleet_live
        from coordinator_core.group_em.atomic_record import holder_lock

        if _fleet_thread is not None and _fleet_thread.is_alive():
            return _fleet_thread
        if not _fleet_snapshot_due():
            return None
        lock_base = fleet_live.live_snapshot_path().with_name("fleet-refresh")

        def _run() -> None:
            try:
                with holder_lock(lock_base, timeout=0.0):
                    if _fleet_snapshot_due():
                        fleet_live.gather(refresh=True)
            except Exception:  # noqa: BLE001 - LockTimeout (peer refreshing) and any gather failure alike
                pass

        _fleet_thread = threading.Thread(target=_run, name="fleet-live-refresh", daemon=True)
        _fleet_thread.start()
        return _fleet_thread
    except Exception:
        return None


def _await_fleet_refresh() -> None:
    """Kick the fleet refresh and wait for it, bounded by the time one silent box can hold it: the snapshot is
    written once, at its end, and without it a relaunched watch finds only rows too old to judge."""
    try:
        from coordinator_core.group_em import fleet_live

        refresh = kick_fleet_refresh()
        if refresh is not None:
            refresh.join(fleet_live.GATHER_MAX_S)
    except Exception:
        pass


def _balance_rows(now: float) -> tuple[list, dict[str, list], dict[str, list], dict[str, str]]:
    """``(rows, waits_by_box, grants_by_box, alias_by_box)`` for `fleet_balance.scan`.

    Rows are the persisted fleet snapshot with this box's row overlaid by the capacity record the
    tick just stamped. A heterogeneous local row older than `FRESH_S` is left as read (stale), since
    a fresh load beside stale per-class free cores would misread the P-cores.
    """
    from coordinator_core._settings_home import settings_home
    from coordinator_core.group_em import capacity_admit, capacity_record, fleet_balance, fleet_live

    home = settings_home()
    local = box_registry.local_box_id(home)
    rows = [dict(r) for r in fleet_live.read_live_snapshot(fleet_balance.FRESH_S, now)]
    rec = capacity_record.read({"box_id": local, "root": home}, now)
    ts = rec.get("ts")
    if isinstance(ts, (int, float)) and not isinstance(ts, bool) and not rec.get("stale"):
        base = next((r for r in rows if r.get("box") == local), None)
        base_age = base.get("age_s") if base else None
        hetero_stale = (
            base is not None
            and isinstance(base.get("free_cores_by_class"), dict)
            and not (isinstance(base_age, (int, float)) and base_age <= fleet_balance.FRESH_S)
        )
        newer = base is None or not isinstance(base.get("sampled_at"), (int, float)) or base["sampled_at"] < ts
        if newer and not hetero_stale:
            fresh = {
                "state": "ok",
                "sampled_at": ts,
                "cpu_pct": rec.get("load_pct"),
                "ram_free_mb": rec.get("ram_avail_mb"),
            }
            try:
                fresh["growth"] = fleet_live.local_growth(rec.get("gpus"), now)
                if not (base or {}).get("ability"):
                    fresh["ability"] = fleet_live.local_ability(rec.get("gpus"))
            except Exception:
                pass
            if isinstance(rec.get("gpus"), list):
                fresh["gpus"] = rec["gpus"]
            if isinstance(rec.get("jobs"), list):
                fresh["jobs"] = rec["jobs"]
            merged = {**(base or {"box": local, "alias": local}), **{k: v for k, v in fresh.items() if v is not None}}
            if merged.get("cores") is None:
                merged["cores"] = rec.get("cores_logical")
            merged.pop("age_s", None)
            merged.pop("stale", None)
            rows = [merged if r is base else r for r in rows] if base is not None else rows + [merged]
    waits = capacity_admit.read_waits(home, now)
    grants: dict[str, list] = {}
    for held in capacity_admit.read_held(rec, home, now):
        grants.setdefault(str(held.get("box_id") or local), []).append(held)
    aliases = {str(r["box"]): str(r.get("alias") or r["box"]) for r in rows if isinstance(r.get("box"), str)}
    return rows, ({local: waits} if waits else {}), grants, aliases


def _balance_record(value: Any) -> tuple[dict[str, float], dict[str, dict[str, Any]]]:
    """``(dwell, emitted)`` from a persisted balance record; a flat old-shape ``{box: since}`` is all dwell."""
    if not isinstance(value, dict):
        return {}, {}
    raw_dwell = value["dwell"] if isinstance(value.get("dwell"), dict) else value
    raw_emitted = value.get("emitted") if isinstance(value.get("dwell"), dict) else None
    dwell = {
        str(k): float(v) for k, v in raw_dwell.items() if isinstance(v, (int, float)) and not isinstance(v, bool)
    }
    emitted: dict[str, dict[str, Any]] = {}
    if isinstance(raw_emitted, dict):
        for box, mark in raw_emitted.items():
            if isinstance(mark, dict):
                emitted[str(box)] = {}
    return dwell, emitted


def _balance_seen(value: Any) -> Optional[dict[str, float]]:
    """``{box: last observed idle epoch}`` from a persisted balance record; None for an old-shape record
    that carries none (no gap check then)."""
    raw = value.get("seen") if isinstance(value, dict) else None
    if not isinstance(raw, dict):
        return None
    return {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _room_tick(rows: list, emit: Callable[[str], None], prior: Any, now: float) -> dict[str, Any]:
    """Emit `BOX-ROOM` once per episode of a box with room for queued work; return the clock to persist.

    ``prior`` and the return are ``{dwell, seen, emitted: [box]}``, ``{}`` when no box has such room.
    """
    from coordinator_core.group_em import box_room

    prior = prior if isinstance(prior, dict) else {}
    queued = box_room.queued_work(None, now)
    held = box_room.foreign_held(None, now) if queued else {}
    alerts, dwell, seen = box_room.scan_room(rows, queued, prior.get("dwell"), prior.get("seen"), now, held)
    old = prior.get("emitted")
    # A restarted clock is a new episode.
    emitted = {b for b in (old if isinstance(old, list) else []) if dwell.get(b, now) != now}
    for alert in alerts:
        if alert["box"] in emitted:
            continue
        emitted.add(alert["box"])
        card = "" if alert["vram_mib"] is None else f", {box_room._gb(alert['vram_mib'])} card"
        need = "" if alert["need_known"] else " (need unmeasured)"
        emit(
            f"BOX-ROOM {alert['alias']} room {box_room._gb(alert['ram_mb'])} RAM{card} for"
            f" {int(alert['room_s'] // 60)}m while {alert['run']}{need} is queued"
            " -- place it now or name the checked conflict"
        )
    return {"dwell": dwell, "seen": seen, "emitted": sorted(emitted)} if dwell else {}


def _box_room_lines() -> list[str]:
    """One line per box from the persisted snapshot (`box_room.box_lines`); starts nothing, never raises."""
    try:
        from coordinator_core.group_em import box_room, job_peaks

        now = time.time()
        return box_room.box_lines(_balance_rows(now)[0], box_room.foreign_held(None, now), job_peaks._load(job_peaks._path()), now)
    except Exception:
        return []


def _balance_tick(
    repo_root: str,
    emit: Callable[[str], None],
    prior_balance: Any,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Emit `IDLE-BOX` once per idle episode and `BOX-ROOM` (`_room_tick`); return the balance record
    ``{dwell, emitted}``, with ``seen`` and ``room`` when set, to persist.

    A box idle 15+ minutes while another box has work is announced once; a changed idle minute count or
    busy-box list never re-announces it. A box that stops idling drops its marker, so its next episode
    announces afresh. Advisory, never a refusal path; spawns
    nothing. Any failure returns the prior record unchanged; never raises into the tick.
    """
    try:
        prior_dwell, prior_emitted = _balance_record(prior_balance)
    except Exception:
        prior_dwell, prior_emitted = {}, {}
    prior_seen = _balance_seen(prior_balance) if isinstance(prior_balance, dict) else None
    prior_room = prior_balance.get("room") if isinstance(prior_balance, dict) else None
    prior_room = prior_room if isinstance(prior_room, dict) else {}
    fallback = {
        "dwell": prior_dwell, "emitted": prior_emitted, **({"seen": prior_seen} if prior_seen else {}),
        **({"room": prior_room} if prior_room else {}),
    }
    try:
        from coordinator_core.group_em import fleet_balance

        clock = time.time() if now is None else now
        rows, waits, grants, aliases = _balance_rows(clock)
        alerts, dwell, unmeasured, seen = fleet_balance.scan_measured(
            rows, waits, grants, prior_dwell, clock, seen=prior_seen if prior_seen is not None else {}
        )
        emitted = {box: mark for box, mark in prior_emitted.items() if box in dwell}
        for box in unmeasured:
            emitted.pop(box, None)
            emit(
                f"UNMEASURED {aliases.get(box, box)} idle state -- no fresh sample or a tick gap;"
                " no IDLE-BOX verdict"
            )
        for alert in alerts:
            box = alert["idle_box"]
            name = aliases.get(box, box)
            names = [aliases.get(b, b) for b in alert["busy_boxes"]]
            names = [n for n in names if n.lower() != name.lower()]
            if not names:
                continue
            if box in emitted:
                continue
            emitted[box] = {}
            work = ",".join(names)
            emit(
                f"IDLE-BOX {name} idle {int(alert['idle_s'] // 60)}m while work on {work}"
                " -- route via groupem.fleet_book"
            )
        try:
            room = _room_tick(rows, emit, prior_room, clock)
        except Exception:
            room = prior_room
        return {
            "dwell": dwell, "emitted": emitted, **({"seen": seen} if seen else {}), **({"room": room} if room else {})
        }
    except Exception:
        return fallback


def tick_once(
    repo_root: str,
    caller_session_id: Optional[str] = None,
    group_em_session_id: Optional[str] = None,
    stream: Optional[TextIO] = None,
    tick_interval_seconds: float = _CRON_FLOOR_INTERVAL_SECONDS,
    now: Optional[datetime] = None,
    box_wide: bool = False,
) -> int:
    """One wake: poll once against the carried prior map, then exit.

    THE POINT OF THIS ENTRY IS THAT NOTHING IS HELD. `main` is a watch only
    while its process lives, and a process that never started, exited, or
    returned instead of blocking presents from outside exactly like a quiet
    fleet -- the failure `cross-repo/inbox/2026-09-01-example-game-repo-em-group-em-fleet-watch-wake-on-session-state.md`
    reproduces. A wake that carries its state on disk and exits has no held
    thing to lapse: the next caller -- the Group-EM's cron floor, or any
    session-state-transition wake wired above this line -- supplies the
    liveness, and the heartbeat record says which clock last fired.

    NOT A SECOND WATCHER. Every judgement here is `poll_once`'s, unchanged:
    same parked predicate, same cooldown gate, same line format. The only
    thing this adds is where `prev_parked` comes from and goes.

    `tick_interval_seconds` is the CALLER's cadence, not a measurement --
    it sets the staleness deadline the HEARTBEAT record promises (`--status`),
    unrelated to the carried parked map, which is never aged out (see
    `load_prev_parked`).

    Returns a process exit code: 0 for a tick that ran, 1 for one that raised
    (reported as a POLL-ERROR line first). A failed wake exits LOUD -- there
    is no loop left to carry on into, and a silent zero here would rebuild the
    exact indistinguishability this entry exists to remove.
    """
    caller_session_id, group_em_session_id = _resolve_caller_and_gem_ids(
        caller_session_id, group_em_session_id
    )
    out = sys.stdout if stream is None else stream
    emit = _emit_for(out)

    prev_parked = load_prev_parked(repo_root)

    # ONE instant for the whole tick, captured before the classify and reused
    # for the heartbeat stamp below -- `poll_once` would otherwise take its
    # own. Not threaded into `_prune_spool`: `watch_spool.prune` takes its
    # own `now_epoch` default and is a lazy, hysteresis-gated housekeeping
    # call, not a per-tick drain against this instant (`watch_spool` module
    # docstring, "LAZY, WITH HYSTERESIS").
    tick_now = now if now is not None else datetime.now(timezone.utc)

    try:
        sessions = read_pass.box_wide_sessions()
        remote_roster.publish_due(sessions=sessions)
        # `prev_inbox_open=None`: a single-tick wake carries no memory
        # across wakes (same posture as `prev_parked` in the module
        # docstring's CONCURRENT WAKES note) and there is no on-disk carry
        # for this count today, so every `tick_once` wake is a first tick
        # for the inbox line -- it never fires here, only on `main`'s held
        # loop, which is the surface a rise is worth a line on.
        cur_parked, declinations, peer_notes, _cur_inbox_open = poll_once(
            repo_root,
            caller_session_id,
            prev_parked,
            now=tick_now,
            emit=emit,
            group_em_session_id=group_em_session_id,
            prev_names=load_prev_peers(repo_root),
            box_wide=box_wide,
            sessions=sessions,
        )
    except Exception:
        try:
            emit(_poll_error_line())
        except Exception:
            pass
        return 1

    # Emit happens
    # inside `poll_once`, above, strictly BEFORE this persist step, and that
    # ordering is deliberate, not incidental. Work both failure directions:
    # if persistence raised AFTER a successful emit, the current order
    # leaves the departed peer in the OLD prior map, so the next tick reports
    # it again (a DUPLICATE line); the reviewer's suggested reorder
    # (persist-then-emit) would instead retire the peer from the map before
    # any line was ever printed, so a persistence failure at that point loses
    # the departure SILENTLY -- the exact "fleet went quiet and nobody said
    # so" failure this module exists to remove. A duplicate GONE is noise a
    # reader can discard; a dropped one is not. Kept as emit-then-persist on
    # that basis (accepted risk: `watch_heartbeat.write_atomic`, the thing
    # `save_prev_parked`/`stamp` bottom out in, is contractually non-raising
    # today; see `test_gone_emits_even_when_persistence_raises` below, which
    # pins that emission does not depend on persistence succeeding).
    load_state = _saturation_tick(
        _load_prev_record(repo_root).get("load"),
        emit,
        tick_now.timestamp(),
        _saturation_gap_s(tick_interval_seconds),
    )
    _process_load_tick(emit, tick_now.timestamp())
    try:
        census = _process_census()
    except Exception:
        census = None
    memory_state = _memory_tick(repo_root, emit, census)
    orphan_state = _stdin_python_tick(repo_root, emit, census)
    _held_runs_tick(repo_root, emit)
    capacity_tick()
    balance_state = _balance_tick(
        repo_root,
        emit,
        _load_prev_record(repo_root).get("balance"),
        now=tick_now.timestamp(),
    )
    prior_links = _load_prev_record(repo_root).get("links")
    link_state = link_tick(prior_links if isinstance(prior_links, dict) else None, emit)
    save_prev_parked(
        repo_root,
        cur_parked,
        peers=peer_notes,
        load=load_state,
        memory=memory_state,
        links=link_state,
        orphans=orphan_state,
        balance=balance_state,
    )
    watch_heartbeat.stamp(
        repo_root,
        holder_session_id=group_em_session_id or "",
        declinations=declinations,
        interval_seconds=tick_interval_seconds,
        tick_source="cron",
        subscribed_peers=len(cur_parked),
        writer_session_id=caller_session_id,
    )
    _stamp_box_heartbeat()
    _prune_spool(repo_root)
    return 0


def until_event(
    repo_root: str,
    caller_session_id: Optional[str] = None,
    group_em_session_id: Optional[str] = None,
    stream: Optional[TextIO] = None,
    tick_interval_seconds: float = _CRON_FLOOR_INTERVAL_SECONDS,
    box_wide: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_iterations: Optional[int] = None,
    batch_seconds: float = 0.0,
) -> int:
    """Poll with `tick_once` every `tick_interval_seconds`; exit 0 after the first tick that emits a line.

    `batch_seconds` > 0 is the persistent mode: after the first emitting tick
    the loop keeps polling until that much sleep has elapsed, then emits every
    collected line in one batch and exits -- one relaunch turn for a burst, no
    line dropped.

    Every line `tick_once` can emit (PARKED, WAITING, GONE, SATURATION, POLL-ERROR) is
    actionable, so "emitted anything" is the exit condition. State is loaded and
    saved per tick exactly as `--once` does, so a restart re-emits nothing, and
    the heartbeat is stamped "cron" with this cadence as its deadline. A
    POLL-ERROR tick is an event, not a failure of this wrapper: exit 0.
    `max_iterations` bounds the loop for tests; exhausting it exits 0 silently.
    An exit with events ends with one line per box (`_box_room_lines`); they are no event themselves.
    """
    out = sys.stdout if stream is None else stream
    iterations = 0
    collected: list[str] = []
    waited = 0.0
    while max_iterations is None or iterations < max_iterations:
        buffer = io.StringIO()
        try:
            kick_remote_refresh()
            kick_admission_drain()
        except Exception:
            pass
        _await_fleet_refresh()
        tick_once(
            repo_root,
            caller_session_id=caller_session_id,
            group_em_session_id=group_em_session_id,
            stream=buffer,
            tick_interval_seconds=tick_interval_seconds,
            box_wide=box_wide,
        )
        collected.extend(
            watch_ignore.filter_lines(line for line in buffer.getvalue().splitlines() if line.strip())
        )
        iterations += 1
        if collected and (batch_seconds <= 0 or waited >= batch_seconds):
            break
        if max_iterations is not None and iterations >= max_iterations:
            break
        step = (
            min(tick_interval_seconds, batch_seconds - waited)
            if collected
            else tick_interval_seconds
        )
        remaining, done = step, False
        while remaining > 0:
            chunk = min(_SATURATION_SAMPLE_S, remaining)
            sleep_fn(chunk)
            remaining -= chunk
            if collected:
                waited += chunk
            if remaining > 0:
                collected.extend(
                    watch_ignore.filter_lines(_saturation_between_ticks(repo_root, tick_interval_seconds))
                )
                if collected and (batch_seconds <= 0 or waited >= batch_seconds):
                    done = True
                    break
        if done:
            break
    emit = _emit_for(out)
    for line in collected + (_box_room_lines() if collected else []):
        emit(line)
    return 0


def main(
    repo_root: str,
    caller_session_id: Optional[str] = None,
    stream: Optional[TextIO] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_iterations: Optional[int] = None,
    group_em_session_id: Optional[str] = None,
    now_epoch: Optional[float] = None,
    box_wide: bool = False,
) -> None:
    """Arm the watch: print `ARMED`, then poll forever (or `max_iterations`
    times, for tests), emitting one line per PARKED transition and one per
    peer that has left the roster since the previous tick.

    REFUSES FIRST, before any read or write of its own, when a FRESH FOREIGN
    holder already holds this repo's watch (`WatchAlreadyHeldError`) -- see
    `_refuse_if_already_armed`. `now_epoch` is exposed only for that check's
    determinism in tests; every other clock read in this function is the
    real one.

    `caller_session_id` defaults to `read_pass.caller_session_id()` (the
    harness's own `CLAUDE_CODE_SESSION_ID`) -- never guessed from roster
    shape. Coverage: any exception raised inside one poll iteration is
    caught here, reported as a `POLL-ERROR` line, and the loop continues --
    a poll that raises must never silently end the watch (module docstring).

    `group_em_session_id` IS A SEPARATE ID ON PURPOSE, and defaults to
    `caller_session_id`. Two different questions were being answered by one
    value: which session to leave out of the watched roster (this process),
    and whose offer log already answered a peer (the Group-EM). They are the
    same session only when the Group-EM holds the poller itself. A Group-EM that
    dispatches a teammate to hold the watch must pass its OWN id here --
    otherwise the watcher reads an empty send log, every offer the Group-EM
    already made stops suppressing a line, and one stopped peer gets nudged
    twice. Passed explicitly rather than inferred: a dispatched process's
    `CLAUDE_CODE_SESSION_ID` is the harness's to define, and a watch that is
    wrong about who answered a peer is worse than one that must be told.

    Each poll also stamps `state/group-em-watch.json` via `watch_heartbeat`
    -- the presence record other sessions read. Arming this watch is
    supposed to REPLACE hand-ticking, and until it stamped, doing the right
    thing made the fleet's watch-presence surface report no watch at all.

    TEARS ITSELF DOWN ON DISPLACEMENT (item 1, the memo's gated ask). When a
    tick's own `stamp()` is declined because a SUCCESSOR now holds this
    repo's record (`watch_heartbeat.displacement_record`), this loop emits
    one `DISPLACED` line and returns -- it does not keep polling toward
    retaking the record once the successor's own lease lapses, which is the
    E2 defect the memo reproduces (an orphan stamping every tick while the
    live successor reads `REFUSED`). A same-holder writer or `tick_source`
    mismatch is NOT a displacement and stays the pre-existing quiet decline
    (see `displacement_record`'s own docstring).
    """
    caller_session_id, group_em_session_id = _resolve_caller_and_gem_ids(
        caller_session_id, group_em_session_id
    )
    _refuse_if_already_armed(
        repo_root, group_em_session_id, caller_session_id, now_epoch=now_epoch
    )

    # LATE-BOUND, deliberately. `stream: TextIO = sys.stdout` freezes whatever
    # stdout was at IMPORT time, so anything that replaces it afterwards -- a
    # harness wrapping the stream, a test capturing it -- is written past rather
    # than to. For a process whose entire product is its stdout lines, a stream
    # captured before the caller existed is the wrong one by default.
    out = sys.stdout if stream is None else stream
    emit = _emit_for(out)

    snapshot_ms, agents = _measure_snapshot_ms(repo_root, box_wide=box_wide)
    peer_count = len(agents)
    # SAME EXCLUSION AS `_current_agents`, applied to the enumeration already in
    # hand -- no second registry read. This is the number the heartbeat's
    # `subscribed_peers` reports a few lines down (`stamp(subscribed_peers=
    # len(cur_parked))`); printing it here too means a reader comparing the two
    # never has to re-derive the caller-inclusion rule to explain an
    # apparent off-by-one between them.
    excluding_caller = read_pass.enumerate_repo_peers(
        [
            a
            for a in agents
            if not read_pass.is_eval_sandbox_peer(a) and not read_pass.is_headless_worker_peer(a)
        ],
        caller_session_id,
    )
    if group_em_session_id is not None and group_em_session_id != caller_session_id:
        excluding_caller = read_pass.enumerate_repo_peers(
            excluding_caller, group_em_session_id
        )
    peer_count_excluding_caller = len(excluding_caller)
    holder_name = _holder_name(agents, group_em_session_id)
    interval = _poll_interval_seconds(snapshot_ms)
    resolved_root = os.path.abspath(str(repo_root))
    watched_repo = os.path.basename(resolved_root) or str(repo_root)
    # THE RESOLVED PATH GOES ON THE LINE, not just the derived name -- the
    # name alone survives a mangled root and reads healthy anyway; full
    # incident: `repo_root_arg`'s module docstring. `_cli` refuses that root
    # outright; this is the second line of defence for callers that reach
    # `main` without passing through it.
    #
    # This
    # comment used to retell the incident (mangled path, publish-mirror
    # consequence) at full length, the third of four full retellings across
    # this diff. Reduced to a pointer.
    # ROSTER NAME AND STRUCK INSTANT, beside the count. `peer_count` includes
    # this caller (see `_current_agents`'s docstring -- this measurement runs
    # BEFORE the watcher excludes itself), which is the opposite population
    # from the heartbeat's `subscribed_peers` (caller excluded). Naming both
    # here, plus the instant this enumeration was taken, is what lets a reader
    # tell a real fleet change from a gap inferred between two differently-
    # defined lines (module's C5 note).
    armed_struck_epoch = time.time() if now_epoch is None else now_epoch
    armed_struck_at = watch_heartbeat.iso_instant(armed_struck_epoch)
    emit(
        f"ARMED peer_count={peer_count} {'box-wide' if box_wide else watched_repo} peers at {resolved_root}, "
        f"snapshot={snapshot_ms:.1f}ms, interval={interval:.1f}s, "
        f"roster=(peers seen including this caller), "
        f"peer_count_excluding_caller={peer_count_excluding_caller} "
        f"(matches subscribed_peers below), as_of={armed_struck_at}"
    )

    prev_parked: dict[str, bool] = {}
    prev_names: dict[str, dict[str, Any]] = {}
    prev_inbox_open: Optional[int] = None
    prev_links: Optional[dict[str, str]] = None
    prev_load: Optional[dict[str, Any]] = None
    iterations = 0
    _reset_network_holder()
    while max_iterations is None or iterations < max_iterations:
        declinations: list = []
        tick_now = datetime.now(timezone.utc)
        try:
            kick_remote_refresh()
            kick_admission_drain()
            kick_fleet_refresh()
            cur_parked, declinations, peer_notes, cur_inbox_open = poll_once(
                repo_root,
                caller_session_id,
                prev_parked,
                now=tick_now,
                emit=emit,
                group_em_session_id=group_em_session_id,
                prev_names=prev_names,
                prev_inbox_open=prev_inbox_open,
                box_wide=box_wide,
            )
            prev_links = link_tick(prev_links, emit)
            prev_load = _saturation_tick(prev_load, emit, None, _saturation_gap_s(interval))
            _process_load_tick(emit)
            stamped = watch_heartbeat.stamp(
                repo_root,
                holder_session_id=group_em_session_id or "",
                declinations=declinations,
                interval_seconds=interval,
                # THE PEERS THIS TICK ACTUALLY LOOKED AT, never the default 1.
                # A watch subscribed to one peer and a watch covering the whole
                # repo were indistinguishable from every artifact on disk:
                # measured 2026-09-01 by the Group-EM of this repo, whose record
                # read `subscribed_peers: 1` against a live population of 10-18.
                # A coverage figure nobody writes is a coverage figure nobody
                # can question.
                subscribed_peers=len(cur_parked),
                holder_name=holder_name,
                writer_session_id=caller_session_id,
            )
            _stamp_box_heartbeat()
            if not stamped:
                # ITEM 1 (the memo's gated ask): DISPLACED-WATCH TEARDOWN.
                # A same-holder writer or `tick_source` mismatch is the same
                # crown's other instrument declining and stays a quiet
                # decline (`displacement_record` returns `None` for both) --
                # this only fires on a HOLDER mismatch, the E1/E2 shape the
                # memo reproduces: a successor entered and took the record,
                # and this watch is no longer the one to keep polling it.
                displaced_by = watch_heartbeat.displacement_record(
                    repo_root, group_em_session_id or "", caller_session_id
                )
                if displaced_by is not None:
                    emit(_displacement_line(displaced_by, tick_now))
                    return
            if group_em_session_id:
                kick_network_holder(repo_root)
                held = take_network_holder()
                if held is not None:
                    displaced_by = watch_heartbeat.displacement_record(
                        repo_root,
                        group_em_session_id,
                        caller_session_id,
                        network_holder=held,
                        local_box_id=_local_box_id(),
                    )
                    if displaced_by is not None:
                        _stand_down_own_holder(repo_root, group_em_session_id)
                        emit(_displacement_line(displaced_by, tick_now))
                        return
            _prune_spool(repo_root)
            prev_parked = cur_parked
            prev_names = peer_notes
            prev_inbox_open = cur_inbox_open
        except Exception:
            # Reporting
            # an error must never be able to fail worse than the error itself.
            # A broken stream at the moment a poll raises would otherwise
            # propagate out of `main` uncaught, ending the watch silently --
            # exactly the "indistinguishable from a quiet repo" failure this
            # module's COVERAGE contract exists to prevent.
            #
            # This
            # catches `stamp`'s `ValueError` on an invalid `tick_source`
            # identically to a genuine I/O miss, printing both as the same
            # POLL-ERROR line. That collapse is deliberate for now: both call
            # sites pass a fixed, valid literal (`"cron"`/the loop's own
            # constant), so the ValueError branch is dead code today, a
            # caller bug rather than an environmental failure. Revisit if
            # `tick_source` ever becomes caller-controlled.
            try:
                emit(_poll_error_line())
            except Exception:
                pass
        iterations += 1
        if max_iterations is not None and iterations >= max_iterations:
            break
        sleep_fn(interval)


REMOTE_ADMISSION_TAIL_BYTES = 65536


def _open_runs(admission_file: str) -> Optional[list]:
    """START lines with no later END for the same (session_id, run), from a bounded tail; None if unreadable."""
    records = _open_run_records(admission_file)
    return None if records is None else [(r.get("session_id"), r.get("run")) for r in records]


def _open_run_records(admission_file: str) -> Optional[list]:
    """The open START records themselves (same bounded tail as `_open_runs`); None if unreadable."""
    try:
        with open(admission_file, "rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            start = max(0, size - REMOTE_ADMISSION_TAIL_BYTES)
            fh.seek(start)
            raw = fh.read()
    except OSError:
        return None
    lines = raw.split(b"\n")
    if start > 0:
        lines = lines[1:]
    open_runs: dict = {}
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        key = (rec.get("session_id"), rec.get("run"))
        if rec.get("phase") == "START":
            open_runs[key] = rec
        elif rec.get("phase") == "END":
            open_runs.pop(key, None)
    return list(open_runs.values())


def _stamp_box_heartbeat() -> None:
    """Write this box's heartbeat each tick: `remote_box_rows` on every other box reads it as this box's liveness.

    Trap: before this, only tests stamped it, so every box read every other as unreachable."""
    from coordinator_core.group_em import box_heartbeat

    box_heartbeat.stamp()


def _settings_home_path() -> Optional[str]:
    """This box's settings home, the root every registry row names for its box; None when unresolvable."""
    try:
        from coordinator_core._settings_home import settings_home

        return str(settings_home())
    except Exception:  # noqa: BLE001 -- the status line never raises
        return None


def _resolved(root: object) -> Optional[str]:
    """Case-folded absolute form of a registry root for same-path comparison; None for a non-path."""
    if not isinstance(root, str) or not root:
        return None
    return os.path.normcase(os.path.abspath(os.path.expanduser(root)))


def _not_read_here(box: dict) -> dict:
    return {"box_id": box.get("box_id"), "session_id": None, "run": None, "live": None, "reachable": None,
            "via_transport": box["transport"].get("kind") or "remote"}


def remote_box_rows(directory=None) -> list:
    """Per registered non-local box: its heartbeat liveness and open runs (START without END, last 64 KiB).

    Rows are {box_id, session_id, run, live, reachable}; a box with no open run yields one row with
    session_id/run None. ``reachable`` is False when its heartbeat record cannot be read, and None, with
    ``via_transport``, for a box reached only over a transport: no one asked it here, so read None as neither
    yes nor no. Never raises,
    and never feeds `_current_agents`: an unreachable box must not report peers gone.
    """
    from pathlib import Path

    from coordinator_core import host_facts
    from coordinator_core.group_em import box_heartbeat

    rows: list = []
    try:
        boxes = box_registry.read_boxes(directory)
        local = box_registry.local_box_id()
    except Exception:
        return rows
    home = _resolved(_settings_home_path())
    host = host_facts.node().split(".")[0].lower()
    for box in boxes:
        box_id = box.get("box_id")
        if box_id in (box_registry.LOCAL_BOX_ID, local):
            continue
        if home is not None and _resolved(box.get("root")) == home:
            # trap: reading a row rooted here would report a far box through this box's own heartbeat.
            if box_registry.same_box(box_id, host):
                continue
            if isinstance(box.get("transport"), dict):
                rows.append(_not_read_here(box))
            else:
                rows.append({"box_id": box_id, "session_id": None, "run": None, "live": False,
                             "reachable": False, "misregistered": True})
            continue
        try:
            beat = box_heartbeat.read(box)
            reachable = beat.get("age_s") is not None
            admission = Path(box["root"]) / "state" / "group-em" / "box" / "admission.jsonl"
            runs = _open_runs(str(admission)) if reachable else None
        except Exception:
            beat, reachable, runs = {"live": False}, False, None
        live = bool(beat.get("live"))
        if not reachable and isinstance(box.get("transport"), dict):
            rows.append(_not_read_here(box))
            continue
        if not reachable or not runs:
            rows.append(
                {"box_id": box_id, "session_id": None, "run": None, "live": live, "reachable": reachable}
            )
            continue
        for session_id, run in runs:
            rows.append(
                {"box_id": box_id, "session_id": session_id, "run": run, "live": live, "reachable": True}
            )
    return rows


def box_census(repo_root: str, liveness: dict) -> Optional[dict]:
    """Live sessions on the whole box, by repo, against what the watch subscribes.

    Reads `<claude config>/sessions/*.json` (the census assert-em-role counts);
    None when unreadable. The holder is excluded. A watch subscribes only its
    own repo, so everything outside it is unwatched.
    """
    from pathlib import Path

    from coordinator_core.hooks.assert_em_role import _resolve_claude_config_dir

    try:
        config_dir = _resolve_claude_config_dir()
        sessions_dir = config_dir / "sessions" if config_dir else None
        if sessions_dir is None or not sessions_dir.is_dir():
            return None
        holder = liveness.get("holder_session_id")
        here = Path(repo_root).resolve()
        total = 0
        in_repo = 0
        others: dict[str, int] = {}
        for entry in sessions_dir.glob("*.json"):
            try:
                record = json.loads(entry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict) or (holder and record.get("sessionId") == holder):
                continue
            total += 1
            raw = record.get("cwd")
            top = None
            if isinstance(raw, str) and raw:
                cwd = Path(raw).resolve()
                for directory in (cwd, *cwd.parents):
                    if directory == here or (directory / ".git").exists():
                        top = directory
                        break
            if top == here:
                in_repo += 1
            else:
                name = top.name if top else "unknown"
                others[name] = others.get(name, 0) + 1
        subscribed = liveness.get("subscribed_peers") or 0
        census = {
            "live": total,
            "repo_live": in_repo,
            "repo_subscribed": subscribed,
            "other_repos": others,
            "unwatched": max(total - subscribed, 0),
        }
    except Exception:
        return None
    remote = remote_box_rows()
    if remote:
        census["remote_boxes"] = remote
    return census


def box_line(census: Optional[dict]) -> str:
    """One status line putting the box population beside the repo's."""
    if census is None:
        return "  Box population: unreadable -- unwatched sessions unknown."
    others = census["other_repos"]
    line = (
        f"  Subscribed {census['repo_subscribed']}/{census['repo_live']} in this repo; "
        f"box: {census['live']} live sessions ({sum(others.values())} in "
        f"{len(others)} other repos), {census['unwatched']} unwatched."
    )
    by_box: dict = {}
    for row in census.get("remote_boxes") or []:
        by_box.setdefault(row["box_id"], []).append(row)
    for box_id, rows in by_box.items():
        if rows[0].get("misregistered"):
            line += f"\n  box {box_id}: MISREGISTERED (registry root is this box's settings home)"
            continue
        if rows[0].get("via_transport"):
            line += (
                f"\n  box {box_id}: registered via {rows[0]['via_transport']} transport "
                "(heartbeat not readable from this box)"
            )
            continue
        if not rows[0].get("reachable", True):
            line += f"\n  box {box_id}: unreachable"
            continue
        runs = [r for r in rows if r.get("session_id") or r.get("run")]
        state = "live" if rows[0].get("live") else "stale"
        detail = "; ".join(f"{r.get('session_id')} {r.get('run')}" for r in runs) or "no open runs"
        line += f"\n  box {box_id}: {state}, {len(runs)} open run(s): {detail}"
    return line


def _ignore_cli(args: Any) -> int:
    """Manage the `--until-event` ignore record: add, then clear, then list; exit 0, 2 on a bad entry."""
    try:
        for kind, values in (
            (watch_ignore.KIND_PATTERN, args.ignore_pattern),
            (watch_ignore.KIND_BOX, args.ignore_box),
        ):
            for value in values:
                watch_ignore.add_ignore(
                    kind, value, args.ignore_reason, ttl_s=args.ignore_ttl_seconds
                )
    except ValueError as exc:
        print(f"group-em-watch: {exc}", file=sys.stderr)
        return 2
    if args.ignore_clear is not None:
        removed = watch_ignore.clear_ignores(args.ignore_clear or None)
        print(f"cleared {removed} ignore entr{'y' if removed == 1 else 'ies'}")
    if args.ignore_list or args.ignore_pattern or args.ignore_box:
        entries = watch_ignore.read_ignores()
        if not entries:
            print("no live ignore entries")
        for e in entries:
            left = int(e.expires_at - time.time())
            print(f"{e.kind} {e.value!r} expires in {left}s: {e.reason}")
    return 0


def _cli(argv: "list[str] | None" = None) -> int:
    """Command-line entrypoint, so the watch can actually be ARMED.

    THIS IS NOT OPTIONAL PLUMBING -- it is what makes this module the thing the
    plan says it is. C2 describes a runnable the Group EM arms once with the
    harness `Monitor` tool, and `Monitor` takes a COMMAND. A module exposing only
    an importable `main()` cannot be named in one, so the standing watch shipped
    unarmable: every test green, the mechanism inert. C10's executor found this
    from the other side (its advisory had no launcher to compose a command from)
    and correctly reported it rather than widening its own scope to fix it.

    Same defect class this repo already took once on the sibling plane --
    cross-repo/inbox/2026-08-30-coordinator-content-repo-em-workflow-watch-command-is-unrunnable-outside-the-engine.md.
    A watch you cannot spell on a command line is a watch nobody runs.

    Arm it with:
        group-em-watch --repo-root <path>

    That is the settings-home launcher (`coordinator/bin/group-em-watch.py`),
    which resolves the engine wherever it is installed. The `python -m` spelling
    below works only from a cwd whose interpreter can already import
    `coordinator_core` -- which the repos this watch is armed FOR generally
    cannot, and the failure is a `ModuleNotFoundError` the arming agent reports
    as nothing at all:
        python -m coordinator_core.group_em.watch --repo-root <path>

    When a dispatched teammate holds the watch rather than the Group-EM itself,
    the Group-EM's own id goes on too, or its offers stop suppressing lines:
        python -m coordinator_core.group_em.watch --repo-root <path>             --group-em-session-id <the Group-EM's session id>
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m coordinator_core.group_em.watch",
        description=(
            "Standing Group EM watch: emit one line per peer in this repo entering a "
            "parked state, and one per peer that has left the roster, until the session "
            "ends or the Monitor is stopped."
        ),
    )
    parser.add_argument(
        "--repo-root",
        required=True,
        help="Repository root to watch. Taken as an argument, never derived from cwd -- "
             "the watch runs under a harness tool whose working directory is not ours.",
    )
    parser.add_argument(
        "--caller-session-id",
        default=None,
        help="Session arming the watch. Defaults to the harness's own session id; "
             "never guessed from roster shape.",
    )
    parser.add_argument(
        "--group-em-session-id",
        dest="group_em_session_id",
        default=None,
        help="The Group-EM's session id, when a dispatched teammate holds the watch instead of "
             "the Group-EM itself. Defaults to --caller-session-id. This is the id whose offer "
             "cooldown suppresses lines and whose name goes on the heartbeat record -- pass it "
             "whenever the watching process is not the Group-EM, or the same stopped peer gets "
             "nudged twice.",
    )
    parser.add_argument(
        "--crown-session-id",
        dest="group_em_session_id",
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--scope",
        choices=("box", "repo"),
        default="box",
        help="Which peers to watch: every live session on the box (default -- Group EM "
             "standing is box-wide) or only those under --repo-root. State files "
             "(heartbeat, parked map) stay under --repo-root either way.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Answer 'is a watch alive for this repo?' in plain words and exit, watching "
             "nothing. Exit 0 alive, 1 not running, 2 unknown (no watch ever armed, an "
             "unreadable record, or a fresh record whose writing process cannot be "
             "confirmed running) -- unknown is never reported as healthy.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="With --status: emit liveness plus the box population as one JSON object.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run ONE tick against the carried parked map and exit, instead of holding a poll "
             "loop. This is the form a cron floor -- or any session-state wake -- fires: nothing "
             "is held between wakes, so nothing can silently lapse. Stamps the heartbeat with "
             "tick_source=cron.",
    )
    parser.add_argument(
        "--until-event",
        dest="until_event",
        action="store_true",
        help="Poll every --tick-interval-seconds like --once (state loaded and saved per tick, "
             "tick_source=cron) and exit 0 right after the first tick that emits a PARKED, "
             "WAITING, GONE, SATURATION or POLL-ERROR line. A wait over 120s is sampled for "
             "SATURATION every 120s. Run it as a background command; it wakes the "
             "caller once on exit.",
    )
    parser.add_argument(
        "--tick-interval-seconds",
        type=float,
        default=_CRON_FLOOR_INTERVAL_SECONDS,
        help="With --once or --until-event: the cadence, which sets the staleness deadline the heartbeat "
             f"promises. Defaults to the group-em entry sequence's own cron floor "
             f"({_CRON_FLOOR_INTERVAL_SECONDS/60:.0f} minutes). Ignored without --once or "
             "--until-event, where the interval is measured at arm time.",
    )
    parser.add_argument(
        "--batch-seconds",
        type=float,
        default=0.0,
        help="With --until-event: after the first emitting tick keep polling this many seconds, "
             "then exit once with every collected line (persistent mode: one relaunch per burst).",
    )
    parser.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="Stop after N poll iterations instead of running until the session ends. "
             "For probes and tests; omit for a real arm.",
    )
    parser.add_argument(
        "--ignore-pattern",
        action="append",
        default=[],
        metavar="REGEX",
        help="Add an ignore entry: --until-event drops any line matching this case-insensitive "
             "regex before it counts as an event. Pair with --ignore-reason; expires after "
             "--ignore-ttl-seconds. Manages the record and exits; watches nothing.",
    )
    parser.add_argument(
        "--ignore-box",
        action="append",
        default=[],
        metavar="BOX",
        help="Add an ignore entry: --until-event drops any line naming this box (whole token, "
             "case-insensitive), e.g. one powered off on purpose. Same reason/expiry flags.",
    )
    parser.add_argument(
        "--ignore-reason",
        default="",
        help="With --ignore-pattern/--ignore-box: why the line is noise.",
    )
    parser.add_argument(
        "--ignore-ttl-seconds",
        type=float,
        default=watch_ignore.DEFAULT_IGNORE_TTL_S,
        help="With --ignore-pattern/--ignore-box: lifetime of the entry (default 8h, capped at 7d).",
    )
    parser.add_argument(
        "--ignore-list",
        action="store_true",
        help="List the live ignore entries and exit.",
    )
    parser.add_argument(
        "--ignore-clear",
        nargs="?",
        const="",
        default=None,
        metavar="VALUE",
        help="Remove the ignore entry with this pattern or box name, or every entry when no "
             "value is given, and exit.",
    )
    args = parser.parse_args(argv)

    if args.ignore_pattern or args.ignore_box or args.ignore_list or args.ignore_clear is not None:
        return _ignore_cli(args)

    try:
        args.repo_root = repo_root_arg.resolve_repo_root_arg(args.repo_root)
    except repo_root_arg.RepoRootArgError as exc:
        print(f"group-em-watch: {exc}", file=sys.stderr)
        return 2

    if args.status:
        liveness = watch_heartbeat.read_liveness(args.repo_root)
        census = box_census(args.repo_root, liveness)
        if args.json:
            print(json.dumps({"liveness": liveness, "box": census, "boxes": _box_room_lines()}, default=str))
        else:
            print(watch_heartbeat.human_verdict(liveness))
            print(box_line(census))
            for line in _box_room_lines():
                print(f"  {line}")
        if liveness["verdict"] == watch_heartbeat.VERDICT_ARMED:
            # ITEM 2 (`--status` false-alive with no process check). A fresh
            # deadline is STALENESS evidence only -- it says the record's
            # writer kept its own promise, never that the process behind it
            # is still there. `process_confirmed_alive` is the single-machine
            # PID witness (never used for item 1's cross-machine holder
            # question -- see that function's own docstring); anything short
            # of a confirmed-alive answer must not report ALIVE on
            # arithmetic alone.
            # A "cron" stamp (--once / --until-event) is written by a process
            # that exits between ticks; its pid can never be confirmed, so the
            # deadline alone is the verdict.
            if liveness.get("tick_source") == "cron":
                return 0
            if watch_heartbeat.process_confirmed_alive(liveness) is not True:
                print(
                    "  (the record is fresh, but the process that wrote it "
                    "cannot be confirmed running -- reporting UNKNOWN rather "
                    "than ALIVE)"
                )
                return 2
            return 0
        return 1 if liveness["verdict"] == watch_heartbeat.VERDICT_STALE else 2

    if args.caller_session_id is None:
        try:
            _resolve_caller_and_gem_ids(None, None)
        except WatchCallerUnresolvedError as exc:
            print(exc, file=sys.stderr)
            return 2

    if args.until_event:
        try:
            return until_event(
                args.repo_root,
                caller_session_id=args.caller_session_id,
                group_em_session_id=args.group_em_session_id,
                tick_interval_seconds=args.tick_interval_seconds,
                box_wide=args.scope == "box",
                max_iterations=args.max_iterations,
                batch_seconds=args.batch_seconds,
            )
        except KeyboardInterrupt:
            return 0

    if args.once:
        _await_fleet_refresh()
        code = tick_once(
            args.repo_root,
            caller_session_id=args.caller_session_id,
            group_em_session_id=args.group_em_session_id,
            tick_interval_seconds=args.tick_interval_seconds,
            box_wide=args.scope == "box",
        )
        for line in _box_room_lines():
            print(line)
        return code

    try:
        main(
            args.repo_root,
            caller_session_id=args.caller_session_id,
            max_iterations=args.max_iterations,
            group_em_session_id=args.group_em_session_id,
            box_wide=args.scope == "box",
        )
    except KeyboardInterrupt:
        return 0
    except WatchAlreadyHeldError as exc:
        # NON-ZERO AND NAMED, never a silent no-op: an arm that quietly does
        # nothing is indistinguishable from an arm that worked, the exact
        # defect class this refusal exists to remove.
        print(f"group-em-watch: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via _cli in tests
    raise SystemExit(_cli())
