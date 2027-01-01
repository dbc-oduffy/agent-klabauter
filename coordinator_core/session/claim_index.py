"""
coordinator_core.session.claim_index — the reverse claim index: path ->
claimant session id(s).

Plan: docs/plans/2026-08-08-claim-index-the-commit-gate-never-had.md, chunk
C1. That plan's Problem section is the full warrant for this module's
existence — the excised sink-side ownership gate (``de27716``, ``b56f3f3``)
re-derived path->claimant on every call by walking every claimant's log,
which cost 13.91s on a 918-live-claim tree and blew the 30s dispatch budget
on a ONE-FILE pathspec. This module inverts that: the claim substrate is
small (measured on this tree, pre-cutover dialect: 1012 ``touched.txt``
files, 9040 T/R event lines, 1255 distinct claimed paths — a dated
measurement of the old corpus, kept as-is rather than restated in the
current dialect) and cheap to read in full (measured full rebuild: 37.9ms,
no git subprocess spawns), so a derived reverse index turns a per-call
O(claims) scan into an O(len(paths)) dict lookup.

SOURCE OF TRUTH stays the existing per-claimant logs — this module is a
derived cache, never a second authority. It never writes to the touch
record. ``lookup()`` is served from the per-path sink index (see INDEX
PERSISTENCE); ``rebuild()``, ``commit_set`` and ``classify_paths`` need the
whole corpus and stay full walks, with an in-memory-only result.

SUBSTRATE FORMAT — the touch record (``touch-record.jsonl``, DR-254's
successor dialect; see the NEGATIVE SPEC below for the retirement of the
older ``touched.txt`` dialect this paragraph used to describe) is a
CURRENT-CLAIM record, append-only, last-event-wins across TWO event verbs
sharing one file: ``T <iso8601> <repo-relative-path>`` (claim) and ``R
<iso8601> <repo-relative-path>`` (release, written by
``coordinator_core.session.scope.release_committed_claims`` and its sibling
write-side release path). Both verbs land in the SAME file, at BOTH
``<sessions-dir>/<sid>/touch-record.jsonl`` (one per session) AND
``<sessions-dir>/.agents/<agent-id>/touch-record.jsonl`` (one per dispatched
agent, back-pointed to its owning session via a same-directory
``em-session-id.txt`` whose first line is that session's id — an agent's
claims are attributed to ITS OWNER session in this index, never to the
agent id, because that is the identity C2's gate compares the calling
session against).

NEGATIVE SPEC — last-EVENT-wins, not last-T-wins. A reader that parses only
``T`` lines would assert a session still holds a path it legitimately
released: ``T`` then ``R`` must resolve UNCLAIMED, and ``T`` then ``R`` then
a re-``T`` must resolve CLAIMED to the re-claimant. This module tracks the
last verb seen per path, per claimant file, in file order (the log is
append-only, so file order already IS chronological order — no timestamp
comparison across files is needed or performed).

NO LOCK. Concurrent-reader-safe by construction rather than by mutual
exclusion: each claimant's touch record is read as a single
line-oriented blob, and a reader that catches a writer mid-write discards
only the (possibly torn) trailing line rather than attempting to repair it
— see ``_read_lines_discard_torn_tail``. Re-adding the ceremony lock to
serialize this is explicitly out of scope (PM ruling 2026-08-07;
``ceremony_lock.py`` is a dead no-op shim with no automated recovery) —
see the plan's Anti-scope.

INDEX PERSISTENCE. ``lookup()`` reads a per-path index of sink names that
``touch_record`` owns and writes (``claim_index_dir``, ``note_claim_in_index``):
one stream per normalized path listing every sink that has recorded an event
for it, and one list per claimant session naming its sinks. It sits BESIDE the
sessions dir, so no session walk or reap sees it, and carries a version in its
directory name. An earlier ``<sessions-dir>/.index/claims.idx`` was deleted
because its writer outlived its only reader; every file here has a reader in
``lookup()``, and a derived file is never trusted without the proof below.
The index is a superset of the truth, never a second authority: a stream names
sinks, and ``lookup()`` answers only from those sinks' own folds.

BUILD. A missing, unstamped, version-mismatched or unreadable index is built
ONCE by a full ``_walk`` (``_begin_index`` creates the directory BEFORE the
walk, ``_finish_index`` writes the streams after it, and the ``COMPLETE``
stamp goes last and only for a complete walk). That walk's own result answers
the call that triggered it.

STALENESS RULE — THE FRESHNESS PROOF. Appends cannot be observed through a
directory or file mtime probe (C1b measured this), so freshness is not probed;
it is constructed. Every adder of a claim goes through ``touch_record.
append_event``, which appends the sink line first and then the index entry. A
build creates the index directory before it walks, so every sink line either
predates the walk (the walk reads it) or follows the directory (the adder
indexes it). A failed index append removes ``COMPLETE``, which makes the next
lookup rebuild. So a NEGATIVE never comes from state that missed an append.
Removals (release, rotation, compaction, reap) only leave an entry that no
longer holds, and verification against the sink's own fold drops it. The
residual is a writer that bypasses ``append_event``; none exists (the census
at the S2 verdict), and a new one is a defect.

The 500ms hard process-time cap (``REBUILD_PROCESS_TIME_CAP_SECS``) is
UNCHANGED and, together with an I/O error surfaced while READING a
directory or file the walk actually reached (as opposed to that path
genuinely not existing — see ``_enumerate_claim_sinks`` /
``_agent_owner_sid``), is the module's ONLY degradation path: if a
rebuild exceeds the cap mid-walk, or hits an unreadable claim source, it
marks the resulting ``_IndexState`` incomplete rather than silently
treating the gap as "no claims", and every path the caller asked about
that the walk could not resolve comes back from ``lookup()`` as
``UNANSWERABLE``, a marker distinct from "unclaimed" (the caller, C2,
applies its own fail-closed policy to that marker; this module never
guesses on its behalf). A genuinely-absent directory (``FileNotFoundError``)
is not a degradation — it legitimately means "no claims here yet".

POSITIVE/NEGATIVE ASYMMETRY (binding rule). A POSITIVE (claimed) answer can
only cause an over-refusal, which is safe, and is verified against the sink's
own fold anyway. A NEGATIVE (unclaimed) answer is the only one that authorizes
a write, so it may only come from an index whose every adder has indexed its
append (the freshness proof above): never from a probe, a timestamp or a stamp
that merely looks recent. Any doubt about the index (no stamp, unreadable
file, missing claimant list) is a rebuild, never a negative.

AC10b — DOCUMENTED RESIDUAL, NOT FIXED HERE. A forged ``session_id`` that
names the ACTUAL live holder of a target path defeats this whole layer: it
gets the identical verdict the real holder would, because there is no
in-op secret to check — ``session_dir()`` is a bare string join over
repo-readable directory names, and any check this module could perform
reads the same filesystem an attacker already reads. This raises the bar
from "invoke the op" to "enumerate peer session dirs and impersonate the
specific holder," which is real, but it is not closed by this module or by
C2, and is not tested as a pass/fail criterion.

RECENCY-OF-EDIT WARN — TIMESTAMP CARRIED, NOT NEW I/O (C1d,
``state/audits/2026-08-13-edit-recency-spike.md``). ``_last_verb_per_path``
now carries ``(verb, timestamp)`` instead of a bare verb, ``rebuild()``
threads it into ``_IndexState.edit_ts`` (path -> {claimant_sid:
last_T_timestamp}), and ``lookup()`` re-keys it onto ``_LookupResult.
edit_ts`` for its caller — the timestamp was already being parsed off every
touch record line and discarded one line before it reached a consumer;
carrying it adds zero I/O (same files, same walk, same parse), so the
37.9ms rebuild budget is unaffected. The stamp is the FIRST edit of a
claimant's current claim run, not its latest (``scope.touch()`` dedups by
returning early once a path's last event is already ``T``) — DR-296 (PM
ruling) is to read it AS-IS: no repair, no re-stamp-in-place, no second
field. ``coordinator_core/ops/ceremony/scoped_git_commit.py``'s
``_warn_recent_edits`` was the sole consumer, logging a WARN and never
gating on what it reads here -- that module and consumer are deleted
(``40ff424f5`` removed the hard-deny gate it warned alongside, 2026-08-13;
``e96b7601`` removed ``_warn_recent_edits`` itself, 2026-08-19, on latency
grounds). No consumer reads ``edit_ts`` today.

NO GIT SUBPROCESS SPAWNS. Every read in this module is a plain file read —
that is the entire performance premise. The only exception is resolving the
sessions-dir path itself when a caller does not supply one explicitly (via
``coordinator_core.session.core.sessions_dir``, cached there); tests always
pass ``sessions_dir`` explicitly and never touch a real git repo.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import shutil
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Dict, List, Optional, Sequence, Set

from coordinator_core.session import core, touch_record
from coordinator_core.session.path_dialect import canonicalize_relative_path

#: C4 (AC18) — re-keyed from a wall-clock cap to a PROCESS-TIME cap. The
#: original ``time.monotonic()`` deadline fires under ordinary machine load
#: (50-70 concurrent sessions is this repo's load norm, not the peak — see
#: CLAUDE.md § Load norm) even when THIS rebuild's own CPU cost is trivial —
#: a wall-clock cap conflates "this walk is slow" with "the box is busy",
#: and this repo's own rule is that wall clock measures peer load, never
#: cost. ``time.process_time()`` only advances while this process is
#: actually executing, so a scheduler-preempted rebuild on a loaded box no
#: longer degrades to UNANSWERABLE purely because of contention it did not
#: cause. Renamed 2026-08-27 (docs/problems/2026-08-27-the-touched-record-
#: workstream-leaves-one-lever-and-nine-tails.md, Item 3) from
#: ``REBUILD_WALL_CLOCK_CAP_SECS`` — that name asserted the opposite of what
#: this constant is read against; the CODE was already correct (see AC18
#: above), only the name lied. Do NOT reinstate C0's 541.48ms / 50-peers-x-
#: 5000-lines figure as this cap's justification: that width was retired
#: 2026-08-27 on measurement (the live corpus is 270 claimants at a median
#: of 5 events, and the 541ms was a capped call timing this very cap). The
#: cap exists for an unbounded corpus, not for that number.
REBUILD_PROCESS_TIME_CAP_SECS = 0.5
# Wall bound of one walk: process_time never advances while a read blocks, so it alone cannot stop a stalled walk.
REBUILD_WALL_CAP_SECS = 0.4

UNANSWERABLE = "__UNANSWERABLE__"

#: ABORT-CAUSE CARRIER (C1, docs/plans/2026-08-11-claim-index-abort-cause-and-
#: cli-blindness.md). Plain string constants on ``_IndexState.abort_cause`` /
#: ``_LookupResult.abort_cause``, not an ``enum.Enum``. Chosen over an enum
#: because every existing consumer of this module treats ``_LookupResult``
#: as ``UNANSWERABLE``-flavored dict-plus-``complete`` (a plain str/bool
#: pair, per that class's own docstring) and a CLI (``session-claim-cli``)
#: is the only other reader added by this plan chunk — it just needs a
#: printable token, not a type to branch on. A plain module-level string
#: constant is import-free for that CLI (no ``from claim_index import
#: AbortCause`` enum dependency) and trivially ``==``-comparable in a test
#: without an import of the enum member. ``None`` means "not aborted" —
#: distinct from any of the three string causes below, so
#: ``abort_cause is None`` doubles as the completeness check without
#: re-reading ``.complete``.
ABORT_CAUSE_EMPTY_BASE = "empty_base"
ABORT_CAUSE_CAP_EXCEEDED = "cap_exceeded"
ABORT_CAUSE_IO_ERROR = "io_error"

_AGENTS_SUBDIR = ".agents"
#: C4 — the substrate this module walks flips from the bash-dialect
#: ``touched.txt`` to C3's self-describing record. AC7: this module reads
#: the SAME seam ``scope.compute_scope`` reads (``touch_record``'s family +
#: decode primitives), with no independent path-construction or line-dialect
#: parsing of its own left in this file.
#:
#: NEGATIVE SPEC — what a path's ABSENCE from this index does NOT mean
#: (2026-08-26, ``state/audits/2026-08-26-touch-ledger-coverage-and-the-
#: published-dialect-split.md``). Absence is NOT evidence that no session
#: authored the path. This module reads ONE dialect, and since the compat
#: union came out (2026-08-26) so does every claim reader in this package —
#: a pre-cutover ``touched.txt`` is no longer a claim surface anywhere,
#: having been drained (``legacy_touch_corpus_migrate``, verified by both
#: ``legacy_touch_corpus_drain_check`` and the content-level
#: ``legacy_touch_corpus_straggler_check``) with no writer left that can
#: recreate one. ``bash_guards/dispatch_checks.py`` keeps its own union; it
#: is an advisory guard, not a claim authority. Two live classes of
#: authored-but-absent path remain: any file written by a shell redirect,
#: heredoc, or spawned third-party CLI, which no writer observes at all;
#: and — whenever the mirror is percolated with a reader ahead of its
#: writer — every Edit/Write-authored path in the fleet. That second class
#: was live for hours on 2026-08-26 and produced a fully-populated
#: ``complete: True`` answer while omitting the caller's own work. Do NOT
#: read a missing entry as "unclaimed"; read it as "this index cannot say".
#:
#: AC7, 2026-08-27: the filename is no longer spelled here. It is
#: ``touch_record.RECORD_FILENAME``, and the sink is built by
#: ``touch_record.sink_path``. The negative spec above is what this name
#: still carries; the literal it used to hold belongs to the record module.
_TOUCHED_FILENAME = touch_record.RECORD_FILENAME


def _has_claim_surface(sink_path: str) -> bool:
    return bool(touch_record.discover_family(sink_path))


def _normalize_key(path: str) -> str:
    return canonicalize_relative_path(path)


def normalize_key(path: str) -> str:
    """The key under which ``lookup`` results and ``held_by`` list ``path``."""
    return _normalize_key(path)


class _LookupResult(dict):
    """``dict`` subclass returned by ``lookup()`` — identical in every
    respect to a plain ``{path: [claimant, ...]}`` dict for every consumer
    that predates C10 (equality via ``==`` against a bare dict, ``.get()``,
    ``in``, iteration all behave exactly as a bare dict would, since
    ``dict.__eq__`` compares contents regardless of subclass), plus one
    extra attribute, ``complete``.

    C10 (docs/plans/2026-08-08-claim-index-the-commit-gate-never-had.md, the
    fail-OPEN closed alongside that plan): ``_check_claim_conflicts`` in
    ``coordinator_core/ops/ceremony/scoped_git_commit.py`` needed to know
    whether the walk behind THIS call's answers was complete, to refuse a
    path whose only resolved claimant is the caller itself when the walk
    that produced that positive answer aborted before it could have reached
    a live peer's claim. That gate and module are deleted (``40ff424f5``,
    2026-08-13, PM ruling); no live consumer reads ``.complete`` today. A
    dict subclass carries that one extra bit without
    changing ``lookup()``'s call signature or return shape — deliberately,
    to keep the single pinned call site (``coordinator_core/hooks/tests/
    test_c4_ownership_inherited_at_dispatch_tripwires.py``,
    ``TestClaimIndexLookupCallSitesDoNotWiden``) matching the literal
    ``claim_index.lookup(`` form it censuses, and to avoid a second
    ``rebuild()`` pass (this module's binding cost-class negative spec —
    see module docstring).

    ``complete`` mirrors this call's own ``rebuild()``'s
    ``_IndexState.complete`` — False iff the walk that produced this dict's
    answers was aborted by the wall-clock cap or hit an unreadable claim
    source (see module docstring's degradation-path section), or the
    sessions dir itself could not be resolved. A caller that never reads
    ``.complete`` (every consumer before C10) observes no behavior change.

    ``abort_cause`` (C1) mirrors ``_IndexState.abort_cause`` — one of
    ``ABORT_CAUSE_EMPTY_BASE`` / ``ABORT_CAUSE_CAP_EXCEEDED`` /
    ``ABORT_CAUSE_IO_ERROR`` when ``complete`` is False, else ``None``. A
    consumer that never reads it (every consumer before this chunk,
    including C10) observes no behavior change — it is an additional
    attribute, never a change to ``complete`` or to the ``claimants``
    membership contract (``UNANSWERABLE in claimants`` is untouched).

    ``edit_ts`` (C1d) maps each requested path (caller's ORIGINAL string,
    same keying as the ``claimants`` mapping itself) -> ``{claimant_sid:
    last_T_timestamp}`` for that path's currently-claiming sessions —
    a straight passthrough of ``_IndexState.edit_ts`` re-keyed onto the
    caller's original path strings, added so ``scoped_git_commit.py``'s
    recency-of-EDIT warn (AC1d) can read timestamps off the SAME rebuild
    this call already performed, without a second ``rebuild()`` pass. A
    consumer that never reads it (every consumer before C1d) observes no
    behavior change.

    ``recorded_name`` (C2, docs/plans/2026-09-01-the-claim-record-carries-
    the-name.md) maps each requested path (caller's ORIGINAL string, same
    keying as ``claimants``/``edit_ts``) -> ``{claimant_sid: name}`` — a
    straight passthrough of ``_IndexState.recorded_name`` re-keyed onto the
    caller's original path strings, added so ``session-claim-cli.py``'s
    ``who-claims-path`` can render a claimant's PROVENANCE name off the SAME
    rebuild this call already performed, without a second ``rebuild()``
    pass. See ``_IndexState.recorded_name``'s own docstring for what this
    name is and is not: a name claimed at write time, never a live address,
    and never re-resolved by this module. A consumer that never reads it
    (every consumer before C2) observes no behavior change.

    ``recorded_kind`` is the same shape and the same passthrough for
    ``TouchEvent.kind`` -- whether the claimant WROTE the path or merely
    READ it. Deliberately mirrors ``recorded_name`` rather than inventing a
    second convention: same keying, same populate-on-TOUCH/pop-on-RELEASE
    lifecycle, same "absent means unprovable, never false" posture. A
    claimant whose line predates the kind axis is simply absent from this
    mapping.

    ``held_by`` maps each claimant sid that appears in any returned path's
    claimant list (``UNANSWERABLE`` excluded) -> the sorted normalized index
    keys that sid currently holds with a non-read kind (absent kind counts
    as write), drawn from the SAME rebuild as ``complete``. A sid whose
    claims were all released contributes nothing. An incomplete rebuild
    populates what it saw; read ``.complete``.
    """

    complete: bool = True
    _held_by: Optional[Dict[str, List[str]]] = None
    _held_by_thunk = None
    abort_cause: Optional[str] = None
    edit_ts: Dict[str, Dict[str, datetime]] = None  # type: ignore[assignment]
    recorded_name: Dict[str, Dict[str, str]] = None  # type: ignore[assignment]
    #: path (caller's original string) -> ``{claimant_sid: [source, ...]}``: ``None`` is the
    #: session's own record, a string a dispatched agent's directory name. Attribution only.
    agent_claims: Dict[str, Dict[str, List[Optional[str]]]] = None  # type: ignore[assignment]
    recorded_kind: Dict[str, Dict[str, str]] = None  # type: ignore[assignment]

    @property
    def held_by(self) -> Optional[Dict[str, List[str]]]:
        """Folded on first read: a caller that never reads it does not pay for folding every sink of
        every claimant found. A fold that cannot be completed sets ``complete`` False."""
        thunk = self._held_by_thunk
        if thunk is not None:
            # Cleared only after the fold lands: a concurrent reader must not see a
            # cleared thunk with ``_held_by`` still unset.
            self._held_by = thunk(self)
            self._held_by_thunk = None
        return self._held_by

    @held_by.setter
    def held_by(self, value: Optional[Dict[str, List[str]]]) -> None:
        self._held_by_thunk = None
        self._held_by = value


@dataclasses.dataclass
class _IndexState:
    """In-memory-only reverse index snapshot.

    ``claims`` maps repo-relative path -> sorted list of claimant session
    ids currently holding it (last-event-wins). ``complete`` is False iff
    the walk that produced this snapshot was aborted by the wall-clock cap
    OR could not fully enumerate a directory it was able to reach (e.g. a
    permission error, as opposed to that directory genuinely not existing)
    — callers must never treat an absent path in an incomplete snapshot as
    "unclaimed".

    ``abort_cause`` (C1) is one of ``ABORT_CAUSE_EMPTY_BASE`` /
    ``ABORT_CAUSE_CAP_EXCEEDED`` / ``ABORT_CAUSE_IO_ERROR`` when
    ``complete`` is False, else ``None``. When more than one cause is
    technically true of a single walk (e.g. an I/O error during enumeration
    followed by the cap also expiring in the walk that follows), the FIRST
    cause encountered in walk order wins — this module never overwrites an
    already-set ``abort_cause``.

    ``edit_ts`` (C1d) maps path -> ``{claimant_sid: last_T_timestamp}`` for
    every claimant CURRENTLY holding a ``T`` claim on that path (mirrors
    ``claims`` but carries the timestamp of each claimant's last-recorded
    edit event instead of just membership). That stamp is the FIRST edit of
    the claimant's current claim run, not its latest — DR-296 (PM ruling,
    see ``lookup()``'s docstring) reads it AS-IS regardless; a session
    editing one path for two hours carries a two-hour-old stamp here, by
    design. A claimant with no parseable timestamp on its last ``T`` event
    (legacy/malformed line) is absent from this mapping even though it is
    still present in ``claims``.

    ``recorded_name`` (C2, docs/plans/2026-09-01-the-claim-record-carries-
    the-name.md) maps path -> ``{claimant_sid: name}`` for every claimant
    CURRENTLY holding a ``T`` claim on that path — the SAME per-file,
    per-path last-verb-wins fold ``claims``/``edit_ts`` already apply,
    mirroring ``edit_ts``'s own shape and lifecycle byte for byte
    (populated on TOUCH, popped on RELEASE). The name is the WRITER's own
    ``harness_registry.RegistryRecord.name`` as stamped by
    ``touch_record.append_event`` at claim time (``TouchEvent.name``) — an
    identity CLAIMED AT WRITE TIME, not a live address: the session that
    recorded it may have since exited, re-pointed its session id, or had
    its name reassigned to a different peer. A claimant with no recorded
    name (a legacy line predating this field, or a foreign-sid replay per
    ``append_event``'s own docstring) is absent from this mapping even
    though it is still present in ``claims`` — same absence convention as
    ``edit_ts``. This module performs NO liveness check and NO
    re-resolution of its own; a caller wanting a live address must consult
    ``harness_registry.lookup(sid)`` itself and treat that as a SEPARATE,
    live rung, never as confirmation that this recorded name still holds.

    ``agent_claims`` (C2, docs/plans/2026-08-27-safe-commit-offer-excludes-
    a-live-agent.md) maps path -> ``{claimant_sid: [source, ...]}`` — the
    SOURCE(s) currently contributing that sid's membership in ``claims`` for
    that path. A source is either ``None`` (the claimant session's OWN
    ``touch-record.jsonl`` directly claims this path) or a dispatched
    agent's directory name (that agent claimed it on the session's behalf).
    Both are tracked in the SAME per-file, per-path last-verb-wins fold
    ``claims``/``edit_ts`` already use: an ``R`` release removes exactly the
    ONE source (``None`` or one agent id) that file's release names, never
    the whole sid — a session with two live agents, one of which releases,
    still shows the other agent's source here. A sid present in ``claims``
    but ABSENT from this mapping never happens (every ``claims`` membership
    has at least one source); a sid whose ONLY source is a non-``None``
    agent id (``None not in agent_claims[path][sid]``) holds that path
    SOLELY through a dispatched agent's own touch record — the session's own
    log has not (yet, or ever) claimed it directly. ``commit_set`` reads
    this to keep such a path out of ``mine`` (see its own docstring);
    ``agent_claims`` performs no liveness check of its own — it is pure
    attribution, not a verdict.
    """

    claims: Dict[str, List[str]]
    complete: bool
    abort_cause: Optional[str] = None
    edit_ts: Dict[str, Dict[str, datetime]] = dataclasses.field(default_factory=dict)
    recorded_name: Dict[str, Dict[str, str]] = dataclasses.field(default_factory=dict)

    #: path -> {claimant_sid: kind}, populated on TOUCH and popped on RELEASE
    #: exactly as ``recorded_name`` above. The value is ``TouchEvent.kind``
    #: (``touch_record.KIND_WRITE`` / ``KIND_READ``); a claimant whose line
    #: carries no kind -- every line written before 2026-09-20, and any channel
    #: that cannot tell -- is ABSENT here rather than defaulted, because a
    #: guessed kind is worse than a visible unknown. Consumers deciding whether
    #: a hold blocks must route through ``touch_record.kind_blocks_a_peer_commit``
    #: rather than comparing to ``KIND_READ`` themselves, so absent keeps
    #: meaning "blocks" in exactly one place.
    recorded_kind: Dict[str, Dict[str, str]] = dataclasses.field(default_factory=dict)
    agent_claims: Dict[str, Dict[str, List[Optional[str]]]] = dataclasses.field(
        default_factory=dict
    )
    #: path -> claimant sid -> the kind that claimant currently holds the path
    #: with, folded across all of that claimant's sinks: ``w`` if any sink holds
    #: a write, else ``None`` if any is kind-less, else ``r``. Unlike
    #: ``recorded_kind`` it keeps a ``None`` entry, so a kind-less hold is
    #: distinguishable from an absent one.
    held_kind: Dict[str, Dict[str, Optional[str]]] = dataclasses.field(default_factory=dict)


class _ClaimRead(tuple):
    """``(claims, content_read_ok)`` that also carries ``held_kind``, so the
    two-element unpacking every caller and test seam uses keeps working."""

    held_kind: Dict[str, Optional[str]]


def _read_stream_claims(sink_path: str) -> tuple:
    claims, held, degraded, _reasons = touch_record.read_stream_claims_and_held_kind(
        sink_path
    )
    read = _ClaimRead((claims, not degraded))
    read.held_kind = held
    return read


def _agent_owner_sid(agent_dir_path: str) -> tuple:
    """First line of ``<agent_dir_path>/em-session-id.txt`` — the session
    id that owns this agent's fan-out claims. Returns ``(sid, complete)``:
    ``sid`` is ``""`` when the back-pointer is missing or unreadable,
    ``complete`` is False iff the back-pointer could not be read for a
    reason OTHER than it genuinely not existing (e.g. a permission error)
    — Review: coordinator:code-reviewer P1, an I/O error reading a claim
    file must surface as UNANSWERABLE, not silently collapse to "no
    claims". An agent dir with no resolvable owner contributes no claims
    to the index (its ``touched.txt``, if any, is simply skipped by
    ``rebuild()``)."""
    return touch_record.agent_owner_sid(agent_dir_path)


def _enumerate_claim_sinks(
    base: str, live_only_out: "Optional[Set[str]]" = None, wall_deadline: "Optional[float]" = None
) -> tuple:
    """``(pairs, complete)`` of every claimant sink under ``base``. ``live_only_out``, when given,
    collects the sinks listed as a live file with no rotated generation."""
    pairs: List[tuple] = []
    complete = True

    def _expired() -> bool:
        return wall_deadline is not None and time.monotonic() > wall_deadline

    def _scandir_sorted(path):
        nonlocal complete
        try:
            return sorted(os.scandir(path), key=lambda e: e.name)
        except FileNotFoundError:
            return []
        except OSError:
            complete = False
            return []

    for entry in _scandir_sorted(base):
        if _expired():
            return pairs, False
        if entry.name == _AGENTS_SUBDIR:
            continue
        try:
            is_dir = entry.is_dir()
        except OSError:
            continue
        if not is_dir:
            continue
        touched_path = os.path.join(entry.path, _TOUCHED_FILENAME)
        has_surface, has_pointer, live_only = touch_record.dir_claim_listing(entry.path)
        if live_only and live_only_out is not None:
            live_only_out.add(touched_path)
        if has_surface:
            # A Workflow-spawned agent's own session dir carries the
            # dispatching session's back-pointer: its claims are that
            # session's, attributed as an agent source.
            owner_sid, owner_complete = (
                _agent_owner_sid(entry.path) if has_pointer else ("", True)
            )
            if not owner_complete:
                complete = False
            if owner_sid and owner_sid != entry.name:
                pairs.append((touched_path, owner_sid, entry.name))
            else:
                pairs.append((touched_path, entry.name, None))

    agents_base = os.path.join(base, _AGENTS_SUBDIR)
    for agent_entry in _scandir_sorted(agents_base):
        if _expired():
            return pairs, False
        try:
            is_dir = agent_entry.is_dir()
        except OSError:
            continue
        if not is_dir:
            continue
        owner_sid, owner_complete = _agent_owner_sid(agent_entry.path)
        if not owner_complete:
            complete = False
        if not owner_sid:
            continue
        touched_path = os.path.join(agent_entry.path, _TOUCHED_FILENAME)
        has_surface, _pointer, live_only = touch_record.dir_claim_listing(agent_entry.path)
        if live_only and live_only_out is not None:
            live_only_out.add(touched_path)
        if has_surface:
            pairs.append((touched_path, owner_sid, agent_entry.name))

    return pairs, complete


def _resolve_base(sessions_dir: Optional[str], cwd: Optional[str]) -> str:
    if sessions_dir is not None:
        return sessions_dir
    return core.sessions_dir(cwd)


_NO_HELD = object()


def _merge_held_kind(current, new: Optional[str]) -> Optional[str]:
    """Fold two held kinds of one claimant on one path: write beats kind-less
    beats read."""
    if current is _NO_HELD:
        return new
    if touch_record.KIND_WRITE in (current, new):
        return touch_record.KIND_WRITE
    if current is None or new is None:
        return None
    return touch_record.KIND_READ


def rebuild(sessions_dir: Optional[str] = None, cwd: Optional[str] = None) -> _IndexState:
    """Full walk over every claimant's ``touch-record.jsonl`` — the ONLY O(claims)
    operation in this module. Resolves last-event-wins per path per
    claimant file (see ``_last_verb_per_path``), aggregates across every
    session-dir and agent-dir claimant, and returns the resulting
    in-memory ``_IndexState`` — nothing is persisted to disk (see module
    docstring, INDEX PERSISTENCE — REMOVED, NOT JUST UNUSED).

    Aborts (setting ``complete=False`` on the returned/persisted state) if
    the walk exceeds ``REBUILD_PROCESS_TIME_CAP_SECS`` — the paths a caller
    asked about that this walk had not yet reached come back from
    ``lookup()`` as ``UNANSWERABLE``, never silently "unclaimed".

    ``sessions_dir``, when given explicitly, is read as-is with no git
    subprocess spawn — this is how tests point the walk at a synthetic
    ``tmp_path`` fixture instead of a real repo. When omitted, resolves via
    ``core.sessions_dir(cwd)`` (which may spawn ``git`` once, cached there).
    """
    base = _resolve_base(sessions_dir, cwd)
    if not base:
        state = _IndexState(claims={}, complete=False, abort_cause=ABORT_CAUSE_EMPTY_BASE)
        return state
    return _walk(base)


def _fold_rows(folded: List[tuple]) -> tuple:
    """Fold ``(event, path, claimant_sid, agent_id, stream_held)`` rows to ``(claims, edit_ts,
    recorded_name, recorded_kind, held_kind, agent_claims)``, all keyed by path then claimant."""
    claims: Dict[str, set] = {}
    edit_ts: Dict[str, Dict[str, datetime]] = {}
    recorded_name: Dict[str, Dict[str, str]] = {}
    recorded_kind: Dict[str, Dict[str, str]] = {}
    held_kind: Dict[str, Dict[str, Optional[str]]] = {}
    agent_claims: Dict[str, Dict[str, Set[Optional[str]]]] = {}
    # Latest ts wins per (path, sid) across all of a sid's streams. At equal ts a
    # TOUCH folds after a RELEASE (touch_record's cross-stream tie rule: a false
    # "released" lets a commit through); enumeration order breaks only same-verb ties.
    folded.sort(
        key=lambda row: (row[0].timestamp, row[0].verb == touch_record.VERB_TOUCH)
    )
    for event, path, claimant_sid, agent_id, stream_held in folded:
        if event.verb == touch_record.VERB_TOUCH:
            claims.setdefault(path, set()).add(claimant_sid)
            agent_claims.setdefault(path, {}).setdefault(claimant_sid, set()).add(
                agent_id
            )
            if event.timestamp > 0:
                edit_ts.setdefault(path, {})[claimant_sid] = datetime.fromtimestamp(
                    event.timestamp, tz=timezone.utc
                )
            if event.name:
                recorded_name.setdefault(path, {})[claimant_sid] = event.name
            if event.kind:
                recorded_kind.setdefault(path, {})[claimant_sid] = event.kind
            if path in stream_held:
                per_sid = held_kind.setdefault(path, {})
                per_sid[claimant_sid] = _merge_held_kind(
                    per_sid.get(claimant_sid, _NO_HELD), stream_held[path]
                )
        else:
            claims.get(path, set()).discard(claimant_sid)
            edit_ts.get(path, {}).pop(claimant_sid, None)
            recorded_name.get(path, {}).pop(claimant_sid, None)
            recorded_kind.get(path, {}).pop(claimant_sid, None)
            held_kind.get(path, {}).pop(claimant_sid, None)
            sid_sources = agent_claims.get(path, {}).get(claimant_sid)
            if sid_sources is not None:
                sid_sources.discard(agent_id)
    return claims, edit_ts, recorded_name, recorded_kind, held_kind, agent_claims


def _walk(base: str, on_sink=None) -> _IndexState:
    """``rebuild``'s walk over a resolved sessions dir. ``on_sink(sink_path, claimant_sid,
    stream_claims)`` sees every sink read cleanly, for the index build."""
    process_deadline = time.process_time() + REBUILD_PROCESS_TIME_CAP_SECS
    wall_deadline = time.monotonic() + REBUILD_WALL_CAP_SECS
    live_only: Set[str] = set()
    touched_pairs, complete = _enumerate_claim_sinks(base, live_only, wall_deadline)
    abort_cause: Optional[str] = None
    if not complete:
        abort_cause = ABORT_CAUSE_CAP_EXCEEDED if time.monotonic() > wall_deadline else ABORT_CAUSE_IO_ERROR
    folded: List[tuple] = []

    for sink in live_only:
        touch_record.hint_live_only(sink)
    try:
        for touched_path, claimant_sid, agent_id in touched_pairs:
            if time.process_time() > process_deadline or time.monotonic() > wall_deadline:
                complete = False
                if abort_cause is None:
                    abort_cause = ABORT_CAUSE_CAP_EXCEEDED
                break
            read = _read_stream_claims(touched_path)
            stream_claims, content_read_ok = read
            stream_held = getattr(read, "held_kind", {})
            if not content_read_ok:
                complete = False
                if abort_cause is None:
                    abort_cause = ABORT_CAUSE_IO_ERROR
                continue
            if on_sink is not None:
                on_sink(touched_path, claimant_sid, stream_claims)
            for path, event in stream_claims.items():
                folded.append((event, path, claimant_sid, agent_id, stream_held))
    finally:
        touch_record.clear_live_only_hints(live_only)

    claims, edit_ts, recorded_name, recorded_kind, held_kind, agent_claims = _fold_rows(
        folded
    )
    result_claims = {path: sorted(sids) for path, sids in claims.items() if sids}
    result_edit_ts = {
        path: dict(sids_ts) for path, sids_ts in edit_ts.items() if sids_ts
    }
    result_recorded_name = {
        path: dict(sids_names) for path, sids_names in recorded_name.items() if sids_names
    }
    result_recorded_kind = {
        path: dict(sids_kinds) for path, sids_kinds in recorded_kind.items() if sids_kinds
    }
    result_agent_claims: Dict[str, Dict[str, List[Optional[str]]]] = {}
    for path, sid_sources in agent_claims.items():
        filtered = {
            sid: sorted(sources, key=lambda s: (s is not None, s or ""))
            for sid, sources in sid_sources.items()
            if sources
        }
        if filtered:
            result_agent_claims[path] = filtered
    return _IndexState(
        claims=result_claims,
        complete=complete,
        abort_cause=abort_cause,
        edit_ts=result_edit_ts,
        recorded_name=result_recorded_name,
        recorded_kind=result_recorded_kind,
        agent_claims=result_agent_claims,
        held_kind={p: dict(k) for p, k in held_kind.items() if k},
    )


def lookup(
    paths, sessions_dir: Optional[str] = None, cwd: Optional[str] = None
) -> "_LookupResult":
    """``{path: [claimant_session_id, ...]}`` for every path in ``paths``.

    Served from the per-path sink index (see module docstring): the work is
    proportional to the requested paths and the claimants found, never to
    the number of sinks. A missing, incomplete or unreadable index is built
    once from a full walk (``_walk``) and that walk answers the call.

    A path with no live claimant resolves to ``[]``. A path this call could
    not resolve (unresolvable sessions dir, or an aborted rebuild that
    never reached it) resolves to ``[UNANSWERABLE]`` — check membership via
    ``UNANSWERABLE in claimants``, never index-0, since a resolved-unclaimed
    path is ``[]`` and indexing it raises.

    Every ``paths`` entry is normalized via ``_normalize_key`` (same
    separator-normalize + ``posixpath.normpath`` dialect ``touched.txt``
    keys are parsed into, see that function's docstring) before it is
    compared against the index — a backslashed caller pathspec (routine on
    Windows, this repo's first-class platform) against forward-slashed
    index keys must not silently miss and read as "unclaimed", which is
    what authorizes a write. The RETURNED dict is keyed on each entry's
    ORIGINAL, caller-supplied string (not the normalized form), so a caller
    that built ``paths`` from its own pathspec and looks results back up by
    that same original string (e.g. ``_warn_recent_edits`` in
    ``coordinator_core/ops/ceremony/scoped_git_commit.py``, C1d's
    recency-of-EDIT warn) still finds its key. Two distinct original
    strings that normalize to the same key both
    receive that key's claimant list.

    Returns a ``_LookupResult`` — a ``dict`` subclass that also carries a
    ``.complete`` bool mirroring this call's own rebuild's completeness
    (C10; see that class's docstring). Every pre-C10 consumer that only
    ever used this return value as a plain dict is unaffected.
    """
    base = _resolve_base(sessions_dir, cwd)
    if not base:
        result = _LookupResult((path, [UNANSWERABLE]) for path in paths)
        result.complete = False
        result.abort_cause = ABORT_CAUSE_EMPTY_BASE
        result.edit_ts = {}
        result.recorded_name = {}
        result.recorded_kind = {}
        result.agent_claims = {}
        result.held_by = {}
        return result

    paths = list(paths)
    served = _lookup_from_index(base, paths)
    if served is not None:
        return served

    state = _build_or_walk(base)

    held = _held_from_maps(
        {sid for path in paths for sid in state.claims.get(_normalize_key(path), ())},
        state.claims,
        state.held_kind,
    )
    return _assemble(
        paths,
        state.claims,
        state.edit_ts,
        state.recorded_name,
        state.recorded_kind,
        state.complete,
        state.abort_cause,
        held,
        state.agent_claims,
    )


def _assemble(
    paths,
    claims,
    edit_ts,
    recorded_name,
    recorded_kind,
    complete: bool,
    abort_cause: Optional[str],
    held_by,
    agent_claims=None,
) -> "_LookupResult":
    result = _LookupResult()
    result_edit_ts: Dict[str, Dict[str, datetime]] = {}
    result_recorded_name: Dict[str, Dict[str, str]] = {}
    result_recorded_kind: Dict[str, Dict[str, str]] = {}
    result_agent_claims: Dict[str, Dict[str, List[Optional[str]]]] = {}
    for path in paths:
        normalized = _normalize_key(path)
        path_agent_claims = (agent_claims or {}).get(normalized)
        if path_agent_claims:
            result_agent_claims[path] = {sid: list(src) for sid, src in path_agent_claims.items()}
        claimants = claims.get(normalized)
        if claimants:
            result[path] = list(claimants)
        elif not complete:
            result[path] = [UNANSWERABLE]
        else:
            result[path] = []
        path_edit_ts = edit_ts.get(normalized)
        if path_edit_ts:
            result_edit_ts[path] = dict(path_edit_ts)
        path_recorded_name = recorded_name.get(normalized)
        if path_recorded_name:
            result_recorded_name[path] = dict(path_recorded_name)
        path_recorded_kind = recorded_kind.get(normalized)
        if path_recorded_kind:
            result_recorded_kind[path] = dict(path_recorded_kind)
    result.complete = complete
    result.abort_cause = abort_cause
    result.edit_ts = result_edit_ts
    result.recorded_name = result_recorded_name
    result.recorded_kind = result_recorded_kind
    result.agent_claims = result_agent_claims
    result.held_by = held_by
    return result


def _held_from_maps(wanted, claims, held_kind) -> Dict[str, List[str]]:
    """``{sid: sorted paths}`` each wanted sid holds with a non-read kind."""
    held: Dict[str, List[str]] = {}
    if wanted:
        for key, sids in claims.items():
            kinds = held_kind.get(key, {})
            for sid in sids:
                if sid in wanted and kinds.get(sid) != touch_record.KIND_READ:
                    held.setdefault(sid, []).append(key)
        for keys in held.values():
            keys.sort()
    return held


#: index file -> ((size, mtime_ns), names). Index files are append-only and a build removes them, so
#: an unchanged signature means unchanged content; an unchanged file costs one stat, not a read.
_INDEX_NAMES_CACHE: Dict[str, tuple] = {}
_INDEX_NAMES_CACHE_MAX = 8192


def _read_index_names(file_path: str) -> Optional[Set[str]]:
    """Sink names listed in an index file; ``None`` when the file does not exist."""
    try:
        st = os.stat(file_path)
    except FileNotFoundError:
        _INDEX_NAMES_CACHE.pop(file_path, None)
        return None
    signature = (st.st_size, st.st_mtime_ns)
    cached = _INDEX_NAMES_CACHE.get(file_path)
    if cached is not None and cached[0] == signature:
        return set(cached[1])
    try:
        with open(file_path, "rb") as fh:
            raw_bytes = fh.read()
    except FileNotFoundError:
        _INDEX_NAMES_CACHE.pop(file_path, None)
        return None
    names = {line.strip() for line in raw_bytes.decode("utf-8").splitlines() if line.strip()}
    # Kept only when no append landed between the stat and the read.
    if len(raw_bytes) == st.st_size:
        if len(_INDEX_NAMES_CACHE) >= _INDEX_NAMES_CACHE_MAX:
            _INDEX_NAMES_CACHE.clear()
        _INDEX_NAMES_CACHE[file_path] = (signature, frozenset(names))
    return names


def agent_sink_ids(base: str, paths: Iterable[str]) -> Optional[Set[str]]:
    """Ids of the ``.agents/<id>/`` sinks holding any event, released ones included, for any of
    ``paths``; a superset of the writers. ``None`` when the index cannot answer: absent, not
    complete, unreadable, or rebuilt during the reads. Never builds the index."""
    index_dir = touch_record.claim_index_dir(base)
    complete = os.path.join(index_dir, touch_record.CLAIM_INDEX_COMPLETE)

    def _stamp() -> Optional[str]:
        return _read_build_token(index_dir) if os.path.isfile(complete) else None

    before = _stamp()
    if before is None:
        return None
    out: Set[str] = set()
    try:
        for key in {_normalize_key(path) for path in paths}:
            for name in _read_index_names(touch_record.claim_index_file(index_dir, "p", key)) or ():
                parts = name.split("/")
                if len(parts) == 3 and parts[0] == _AGENTS_SUBDIR:
                    out.add(parts[1])
    except (OSError, ValueError):
        return None
    return out if _stamp() == before else None


def _lookup_from_index(base: str, paths: List[str]) -> "Optional[_LookupResult]":
    """Answer ``paths`` from the per-path sink index, or ``None`` when the index is absent, not
    complete or unreadable (the caller then builds it).

    Each positive is verified against its sink's own fold, so a stale entry (a release, rotation,
    compaction or reaped sink) is dropped; a negative holds because every adder indexes its sink in
    the same helper that appends the claim. ``held_by`` folds only the found claimants' sinks.
    """
    index_dir = touch_record.claim_index_dir(base)
    if not os.path.isfile(os.path.join(index_dir, touch_record.CLAIM_INDEX_COMPLETE)):
        return None
    state = {
        "complete": True,
        "cause": None,
        "deadline": time.process_time() + REBUILD_PROCESS_TIME_CAP_SECS,
    }

    def _degrade(cause: str) -> None:
        state["complete"] = False
        if state["cause"] is None:
            state["cause"] = cause

    folds: Dict[str, Optional[tuple]] = {}

    def _fold_sink(name: str) -> Optional[tuple]:
        """``(claimant_sid, agent_id, claims, held_kind)`` for a sink, or ``None`` when it has no
        owner, cannot be read or the time cap passed."""
        if name in folds:
            return folds[name]
        folds[name] = None
        if time.process_time() > state["deadline"]:
            _degrade(ABORT_CAUSE_CAP_EXCEEDED)
            return None
        owner, conclusive = touch_record.attribute_sink(base, name, _agent_owner_sid)
        if not conclusive:
            _degrade(ABORT_CAUSE_IO_ERROR)
        if owner is None:
            return None
        with _single_flight(os.path.join(base, *name.split("/"))):
            read = _read_stream_claims(os.path.join(base, *name.split("/")))
        stream_claims, content_read_ok = read
        if not content_read_ok:
            _degrade(ABORT_CAUSE_IO_ERROR)
            return None
        folds[name] = (owner[0], owner[1], stream_claims, getattr(read, "held_kind", {}))
        return folds[name]

    keys = {_normalize_key(path) for path in paths}
    rows: List[tuple] = []
    try:
        for key in keys:
            if time.process_time() > state["deadline"]:
                _degrade(ABORT_CAUSE_CAP_EXCEEDED)
                break
            names = _read_index_names(
                touch_record.claim_index_file(index_dir, "p", key)
            )
            for name in sorted(names or ()):
                folded = _fold_sink(name)
                if folded is None:
                    continue
                sid, agent_id, stream_claims, stream_held = folded
                event = stream_claims.get(key)
                if event is not None:
                    rows.append((event, key, sid, agent_id, stream_held))
        claims, edit_ts, recorded_name, recorded_kind, _held, agent_claims = _fold_rows(rows)
        found = {path: sorted(sids) for path, sids in claims.items() if sids}
        wanted = {sid for sids in found.values() for sid in sids}
    except OSError:
        return None

    def _fold_held(result: "_LookupResult") -> Dict[str, List[str]]:
        state["deadline"] = time.process_time() + REBUILD_PROCESS_TIME_CAP_SECS
        was_complete = state["complete"]
        try:
            held_rows: List[tuple] = []
            for sid in sorted(wanted):
                names = _read_index_names(touch_record.claim_index_file(index_dir, "s", sid))
                if names is None:
                    raise FileNotFoundError(sid)
                names.update(
                    name
                    for name, folded in folds.items()
                    if folded is not None and folded[0] == sid
                )
                for name in sorted(names):
                    folded = _fold_sink(name)
                    if folded is None or folded[0] != sid:
                        continue
                    _sid, agent_id, stream_claims, stream_held = folded
                    for path, event in stream_claims.items():
                        held_rows.append((event, path, sid, agent_id, stream_held))
            held_claims, _e, _n, _k, held_kinds, _a = _fold_rows(held_rows)
        except OSError:
            walked = _walk(base)
            if not walked.complete:
                result.complete = False
                result.abort_cause = result.abort_cause or walked.abort_cause
            return _held_from_maps(wanted, walked.claims, walked.held_kind)
        if was_complete and not state["complete"]:
            result.complete = False
            result.abort_cause = state["cause"]
        return _held_from_maps(wanted, held_claims, held_kinds)

    result = _assemble(
        paths,
        found,
        {p: v for p, v in edit_ts.items() if v},
        {p: v for p, v in recorded_name.items() if v},
        {p: v for p, v in recorded_kind.items() if v},
        state["complete"],
        state["cause"],
        None,
        {p: {sid: sorted(src, key=lambda x: (x is not None, x or "")) for sid, src in v.items() if src}
         for p, v in agent_claims.items()},
    )
    if wanted:
        result._held_by_thunk = _fold_held
    else:
        result.held_by = {}
    return result


_FLIGHTS: Dict[str, list] = {}
_FLIGHTS_GUARD = threading.Lock()


@contextlib.contextmanager
def _single_flight(key: str):
    """Serialize concurrent folds of one sink: the second thread waits, then reads the first's fold
    from the fold cache instead of reading the file again."""
    with _FLIGHTS_GUARD:
        entry = _FLIGHTS.setdefault(key, [threading.Lock(), 0])
        entry[1] += 1
    try:
        with entry[0]:
            yield
    finally:
        with _FLIGHTS_GUARD:
            entry[1] -= 1
            if entry[1] == 0:
                _FLIGHTS.pop(key, None)


#: Longest a lookup waits for the background index build before it answers from its own walk.
#: TRAP: past it the lookup walks a second time while the build's walk still runs, so a sessions dir
#: whose walk exceeds this pays the walk twice on a cold lookup.
INDEX_BUILD_WAIT_SECS = 0.15

_BUILDS: Dict[str, "_BuildFlight"] = {}
_BUILDS_GUARD = threading.Lock()


class _BuildFlight:
    """One in-flight background index build: ``state`` is its walk's result once ``done`` is set."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.state: "Optional[_IndexState]" = None


def _run_build(flight: "_BuildFlight", base: str, index_dir: str) -> None:
    sink_names: Dict[str, Set[str]] = {}
    sid_sinks: Dict[str, Set[str]] = {}

    def _note_sink(sink_path, claimant_sid, stream_claims) -> None:
        layout = touch_record.sink_layout(sink_path)
        if layout is None:
            return
        sid_sinks.setdefault(claimant_sid, set()).add(layout[1])
        for key in stream_claims:
            sink_names.setdefault(key, set()).add(layout[1])

    try:
        building = _begin_index(base, index_dir)
        state = _walk(base, _note_sink if building else None)
        if building:
            _finish_index(base, index_dir, state, sink_names, sid_sinks, building)
        flight.state = state
    except Exception as exc:  # noqa: BLE001 -- the caller's own walk answers; the next lookup retries
        print(f"claim-index build of {index_dir} failed: {exc!r}", file=sys.stderr)
    finally:
        with _BUILDS_GUARD:
            _BUILDS.pop(index_dir, None)
        flight.done.set()


def _build_or_walk(base: str) -> "_IndexState":
    """Answer a lookup the index could not serve. The index build runs single-flight on a daemon
    thread, so a stalled index-directory write never holds the caller; the caller takes the build's
    walk when it finishes within ``INDEX_BUILD_WAIT_SECS`` and otherwise walks for itself."""
    index_dir = touch_record.claim_index_dir(base)
    flight = _BuildFlight()
    with _BUILDS_GUARD:
        started = index_dir not in _BUILDS
        if started:
            _BUILDS[index_dir] = flight
    if started:
        try:
            threading.Thread(
                target=_run_build, args=(flight, base, index_dir), name="claim-index-build", daemon=True
            ).start()
        except RuntimeError:
            with _BUILDS_GUARD:
                _BUILDS.pop(index_dir, None)
        else:
            if flight.done.wait(INDEX_BUILD_WAIT_SECS) and flight.state is not None:
                return flight.state
    return _walk(base, None)


def _begin_index(base: str, index_dir: str) -> Optional[str]:
    """Open a build over ``index_dir`` and create its stream directories BEFORE the build's walk, so
    any claim appended after the walk read its sink finds the directory and indexes itself. Returns
    this build's token (also written to ``BUILDING``) or ``None``; a concurrent build overwrites the
    token, which ``_finish_index`` checks before it stamps.

    The previous directory is renamed aside (O(1)), never deleted here: a delete walks every stream
    file and stalled the calling op past 30s under load, and ``_sweep_retired`` removes it off the
    caller's wait. A rename that fails (a reader holds a handle inside the directory) never fails the
    build: it proceeds over the live directory with only ``COMPLETE`` removed. Entries an earlier build
    left stay, which is sound because the index is a superset of the truth and every positive is
    verified against its sink's own fold."""
    if not os.path.isdir(base):
        return None
    touch_record.forget_indexed()
    token = uuid.uuid4().hex
    try:
        try:
            os.replace(index_dir, f"{index_dir}{_RETIRED_MARK}{token}")
            _spawn_sweep(index_dir)
        except FileNotFoundError:
            pass
        except OSError:
            with contextlib.suppress(FileNotFoundError):
                os.remove(os.path.join(index_dir, touch_record.CLAIM_INDEX_COMPLETE))
        os.makedirs(os.path.join(index_dir, "p"), exist_ok=True)
        os.makedirs(os.path.join(index_dir, "s"), exist_ok=True)
        with open(os.path.join(index_dir, _BUILD_TOKEN_FILE), "w", encoding="utf-8") as fh:
            fh.write(token)
    except OSError:
        return None
    return token


def _finish_index(
    base: str,
    index_dir: str,
    state: "_IndexState",
    sink_names: Dict[str, Set[str]],
    sid_sinks: Dict[str, Set[str]],
    token: str,
) -> None:
    """Write the streams the build's walk collected and, only when that walk was complete and every
    write landed and no concurrent build reset the directory meanwhile (``token``), the ``COMPLETE``
    stamp. Failure leaves no stamp, so the next lookup builds again."""
    if not state.complete:
        return
    try:
        unowned = _unowned_agent_sinks(base)
        if unowned is None:
            return
        for name, stream_claims in unowned:
            for key in stream_claims:
                sink_names.setdefault(key, set()).add(name)
        for key, names in sink_names.items():
            touch_record.append_index_names(
                touch_record.claim_index_file(index_dir, "p", key), names
            )
        for sid, names in sid_sinks.items():
            touch_record.append_index_names(
                touch_record.claim_index_file(index_dir, "s", sid), names
            )
        if _read_build_token(index_dir) != token:
            return
        touch_record.append_index_names(
            os.path.join(index_dir, touch_record.CLAIM_INDEX_COMPLETE),
            {f"v{touch_record.CLAIM_INDEX_VERSION}"},
        )
    except OSError:
        touch_record.invalidate_claim_index(index_dir)


_BUILD_TOKEN_FILE = "BUILDING"

_RETIRED_MARK = ".retired-"
_SWEEP_GUARD = threading.Lock()


def _sweep_retired(index_dir: str) -> None:
    """Remove the directories ``_begin_index`` renamed aside. Best effort; one sweep at a time per
    process, and a directory another process is already deleting is skipped."""
    if not _SWEEP_GUARD.acquire(blocking=False):
        return
    try:
        parent = os.path.dirname(index_dir)
        prefix = os.path.basename(index_dir) + _RETIRED_MARK
        for entry in os.listdir(parent):
            if entry.startswith(prefix):
                shutil.rmtree(os.path.join(parent, entry), ignore_errors=True)
    except Exception as exc:  # noqa: BLE001 -- best-effort cleanup; the next retirement retries
        print(f"claim-index sweep of {index_dir} retired dirs failed: {exc!r}", file=sys.stderr)
    finally:
        _SWEEP_GUARD.release()


def _spawn_sweep(index_dir: str) -> None:
    """Run ``_sweep_retired`` on a daemon thread so no caller waits on the delete."""
    threading.Thread(
        target=_sweep_retired, args=(index_dir,), name="claim-index-sweep", daemon=True
    ).start()


def _read_build_token(index_dir: str) -> Optional[str]:
    try:
        with open(os.path.join(index_dir, _BUILD_TOKEN_FILE), "r", encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def _unowned_agent_sinks(base: str) -> "Optional[List[tuple]]":
    """``(sink name, claims)`` for agent sinks whose back-pointer is absent: the walk skips them, but
    the back-pointer can appear later, and the index must already hold what they recorded. ``None``
    when one cannot be read."""
    out: List[tuple] = []
    agents_base = os.path.join(base, _AGENTS_SUBDIR)
    try:
        entries = sorted(os.scandir(agents_base), key=lambda e: e.name)
    except FileNotFoundError:
        return out
    except OSError:
        return None
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        owner_sid, conclusive = _agent_owner_sid(entry.path)
        if not conclusive:
            return None
        if owner_sid:
            continue
        sink = os.path.join(entry.path, _TOUCHED_FILENAME)
        if not _has_claim_surface(sink):
            continue
        stream_claims, content_read_ok = _read_stream_claims(sink)
        if not content_read_ok:
            return None
        out.append((f"{_AGENTS_SUBDIR}/{entry.name}/{_TOUCHED_FILENAME}", stream_claims))
    return out


@dataclasses.dataclass
class CommitSet:
    """What one session is responsible for committing right now.

    ``paths`` is the answer: repo-relative paths this session currently holds
    a ``T`` claim on and NO other session does. Sorted, so a caller rendering
    it twice gets the same order.

    ``contested`` is every path this session holds that a peer ALSO holds. It
    is deliberately NOT in ``paths`` -- a peer's path is not yours, so it is
    not offered -- but it is named here so a caller can tell the operator WHY
    something they edited is missing, rather than leaving them to wonder. That
    distinction is the whole job: the answer exists to remove doubt, and a
    silent omission reintroduces it.

    ``peers`` is every path this session does NOT hold that at least one
    other session does. It is NOT part of the "what belongs to me" answer and
    a caller rendering that answer should ignore it; it exists because a
    caller classifying an ARBITRARY path -- a dirty-tree sweep deciding what
    it may touch -- needs to tell "a peer owns this" from "nobody has claimed
    this", and those two are indistinguishable from ``paths`` and
    ``contested`` alone. Sized by the claim ledger, not by the tree: ~405
    entries on this repo, 2026-08-21. Keep it OUT of anything that crosses
    the op wire (~72KB as JSON at that size) -- in-process consumers only.

    ``complete`` mirrors ``_IndexState.complete``. False means the walk behind
    this answer was aborted or could not fully enumerate, so ``paths`` may be
    SHORT and both ``contested`` and ``peers`` may under-report. A caller must
    say so rather than presenting a partial answer as the answer;
    ``abort_cause`` names why.

    ``in_flight_agent_claims`` (C2, docs/plans/2026-08-27-safe-commit-offer-
    excludes-a-live-agent.md) is every path this session holds with NO peer
    contesting it, whose ONLY source (see ``_IndexState.agent_claims``) is a
    dispatched agent's own touch record -- this session's OWN
    ``touch-record.jsonl`` has not directly claimed it. It is what the
    Problem this plan chunk exists for was found by: a path a live in-flight
    agent had JUST written, committed by the same session before that
    agent's own claim was ever released back. It is deliberately NOT in
    ``paths`` -- an agent-only claim is not yet unambiguously this session's
    to commit -- but it is NOT ``contested`` either, since no PEER session
    holds it; a caller folding it into either bucket misreports why a path
    it edited is absent. Keyed path -> the agent id(s) currently attributed.
    THIS FIELD PERFORMS NO LIVENESS CHECK: an entry here may belong to an
    agent that finished and simply hasn't released yet, or one still
    running -- ``commit_set`` reports attribution only; a caller deciding
    whether to commit anyway must resolve liveness itself (C3). Expected
    small (bounded by concurrent in-flight agents, not by the claim ledger
    like ``peers``) but apply the same judgment as ``peers`` about crossing
    the op wire before assuming that holds at scale.

    ``read_only`` is every path held by this session alone whose held kind is
    ``r`` (read, never written). It is NOT in ``paths`` -- nothing there is
    this session's to commit -- but is named so the omission is visible.
    Sorted. A kind-less hold, or any hold that was ever a write, stays in ``paths``.
    """

    paths: List[str]
    contested: Dict[str, List[str]]
    complete: bool
    abort_cause: Optional[str] = None
    peers: Dict[str, List[str]] = dataclasses.field(default_factory=dict)
    in_flight_agent_claims: Dict[str, List[str]] = dataclasses.field(default_factory=dict)
    read_only: List[str] = dataclasses.field(default_factory=list)


def commit_set(
    session_id: str,
    sessions_dir: Optional[str] = None,
    cwd: Optional[str] = None,
) -> CommitSet:
    """Answer "what belongs to me to commit?" for ``session_id``. NO git spawns.

    This is a pure projection of :func:`rebuild`'s existing reverse index --
    it enumerates nothing of its own and spawns no subprocess, so its cost is
    exactly one index rebuild (measured 96.5ms best-of-3 over 41 touched.txt
    files / 2487 T/R lines on a loaded box, zero ``subprocess.run`` calls).
    The mechanism it replaces cost 73 processes and 5,609ms of CPU per call.

    NEGATIVE SPEC -- dirtiness is not part of this answer, by PM ruling
    (2026-08-21). "What belongs to me" and "what is dirty" are two different
    questions and must not be fused: a path claimed here that no longer
    differs from HEAD simply produces an empty commit, which
    ``ceremony.scoped_git_commit`` reports as ``empty-commit-set`` and which
    lands nothing. That is harmless. Paying a git spawn to pre-empt a harmless
    no-op is precisely the trade that justified the mechanism this replaces --
    do not reintroduce it here, however cheap the single call looks.

    Agent fan-out needs no special handling: :func:`rebuild` already resolves
    ``.agents/<aid>/em-session-id.txt`` back-pointers to the owning session, so
    a path an agent touched on this session's behalf is already claimed BY this
    session in the index.

    ``complete`` attests that the WALK finished (no cap, no IO abort) — never
    that the answer covers everything the session wrote. See
    ``_TOUCHED_FILENAME``'s negative spec for the three live classes of
    authored-but-absent path. A caller that reports "these are your files"
    off a ``complete=True`` answer is overstating what this returns.

    Last-event-wins is likewise already applied (``_last_verb_per_path``): a
    path this session touched and then RELEASED is absent from ``claims``, so
    it is absent here. Committing a path releases its claim, which is why this
    answers "still outstanding" rather than "ever touched" -- and why it is not
    a history query.

    C2 (docs/plans/2026-08-27-safe-commit-offer-excludes-a-live-agent.md): a
    path claimed on this session's behalf SOLELY through a dispatched
    agent's own touch record (``state.agent_claims`` has no ``None`` source
    for this sid on this path -- the session's own log never claimed it
    directly) is excluded from ``mine`` and returned instead in
    ``in_flight_agent_claims``. This function performs NO liveness check of
    its own and spawns nothing -- it reports attribution, exactly as
    ``peers``/``contested`` do; a caller deciding whether an in-flight agent
    claim is safe to commit anyway resolves that separately (C3).
    """
    state = rebuild(sessions_dir=sessions_dir, cwd=cwd)
    mine: List[str] = []
    read_only: List[str] = []
    contested: Dict[str, List[str]] = {}
    peer_only: Dict[str, List[str]] = {}
    in_flight_agent_claims: Dict[str, List[str]] = {}
    for path, claimants in state.claims.items():
        others = [c for c in claimants if c != session_id]
        if session_id not in claimants:
            if others:
                peer_only[path] = others
            continue
        if others:
            contested[path] = others
            continue
        sources = state.agent_claims.get(path, {}).get(session_id, [])
        if sources and None not in sources:
            in_flight_agent_claims[path] = [s for s in sources if s is not None]
        elif state.held_kind.get(path, {}).get(session_id) == touch_record.KIND_READ:
            read_only.append(path)
        else:
            mine.append(path)
    mine.sort()
    read_only.sort()
    return CommitSet(
        paths=mine,
        read_only=read_only,
        contested=contested,
        complete=state.complete,
        abort_cause=state.abort_cause,
        peers=peer_only,
        in_flight_agent_claims=in_flight_agent_claims,
    )


OWNERSHIP_MINE = "mine"
OWNERSHIP_PEER = "peer"
OWNERSHIP_UNCLAIMED = "unclaimed"
OWNERSHIP_UNANSWERABLE = "unanswerable"


@dataclasses.dataclass
class PathOwnership:
    """One path's answer to "may this session commit it?".

    ``verdict`` is one of the four ``OWNERSHIP_*`` constants. ``peers`` names
    every OTHER claimant found, and is populated ONLY on ``OWNERSHIP_PEER``
    -- a refusal that cannot name who it is protecting is the refusal an
    operator overrides.
    """

    verdict: str
    peers: List[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class OwnershipAnswer:
    """:func:`classify_paths`'s return -- ``by_path`` keyed by the CALLER's
    own path strings (not the normalized keys), so a caller can look its
    pathspec back up without re-normalizing.

    ``complete``/``abort_cause`` mirror :class:`_IndexState`'s, and are
    already folded into the per-path verdicts: an incomplete walk cannot
    return ``OWNERSHIP_UNCLAIMED`` or ``OWNERSHIP_MINE`` for any path, so a
    caller that ignores these two fields still cannot fail open. They are
    carried for narration.
    """

    by_path: Dict[str, PathOwnership]
    complete: bool
    abort_cause: Optional[str] = None


def classify_paths(
    session_id: str,
    paths: Sequence[str],
    sessions_dir: Optional[str] = None,
    cwd: Optional[str] = None,
) -> OwnershipAnswer:
    """Answer "who holds each of these paths?" for ``session_id``. NO git spawns.

    The sibling of :func:`commit_set`, and the same pure projection of
    :func:`rebuild`'s reverse index: ``commit_set`` answers the open question
    ("what is mine?"), this answers the closed one ("is THIS path mine?") for
    a pathspec a caller already has in hand. One index rebuild, no
    enumeration of its own, no subprocess. Both exist because a gate handed a
    pathspec cannot use ``commit_set``'s answer as a membership test: a path
    NOBODY has claimed is absent from ``paths`` for the same reason a peer's
    path is, and collapsing those two into one "not yours" is what makes an
    ownership refusal unreadable.

    FAIL-CLOSED, in two directions, and neither is negotiable:

      - An INCOMPLETE walk (:data:`ABORT_CAUSE_CAP_EXCEEDED`,
        :data:`ABORT_CAUSE_IO_ERROR`, :data:`ABORT_CAUSE_EMPTY_BASE`) can
        still return :data:`OWNERSHIP_PEER` -- a peer claim this walk DID
        reach is a fact the abort does not undo -- but never
        :data:`OWNERSHIP_MINE` or :data:`OWNERSHIP_UNCLAIMED`, which are both
        claims about what the walk did NOT find. A walk that stopped early
        found nothing it did not reach. This is C10's fail-open, closed here
        by construction instead of by a caller remembering to read
        ``complete``.

      - A peer claim denies whether or not that peer is still LIVE. This is a
        deliberate narrowing versus the mechanism killed at ``e927d9463``,
        which pruned a dead peer's claim -- but only in combination with a
        git dirty read, gating the prune on the path being clean as well as
        the holder dead. Dirtiness is out of this answer by PM ruling
        (2026-08-21, see :func:`commit_set`), so the paired half of that gate
        is gone, and honouring only the liveness half would prune a dead
        peer's claim on a path still carrying their in-flight edit -- the
        exact work-loss this gate exists to prevent. Strictly more
        conservative than what it replaces, never less; a stale claim is the
        reaper's job, and the refusal names the holder so it can be done
        deliberately.

    A foreign claimant holding only a READ never yields
    :data:`OWNERSHIP_PEER`; a write or kind-less (unknown) hold does, per
    ``touch_record.kind_blocks_a_peer_commit``.

    Agent fan-out and last-event-wins need no handling here for the same
    reason they need none in :func:`commit_set` -- ``rebuild`` has already
    applied both.
    """
    state = rebuild(sessions_dir=sessions_dir, cwd=cwd)
    by_path: Dict[str, PathOwnership] = {}
    for path in paths:
        claimants = state.claims.get(_normalize_key(path)) or []
        held = state.held_kind.get(_normalize_key(path), {})
        peers = [
            c
            for c in claimants
            if c != session_id and touch_record.kind_blocks_a_peer_commit(held.get(c))
        ]
        if peers:
            by_path[path] = PathOwnership(verdict=OWNERSHIP_PEER, peers=list(peers))
        elif not state.complete:
            by_path[path] = PathOwnership(verdict=OWNERSHIP_UNANSWERABLE)
        elif session_id in claimants:
            by_path[path] = PathOwnership(verdict=OWNERSHIP_MINE)
        else:
            by_path[path] = PathOwnership(verdict=OWNERSHIP_UNCLAIMED)
    return OwnershipAnswer(
        by_path=by_path,
        complete=state.complete,
        abort_cause=state.abort_cause,
    )
