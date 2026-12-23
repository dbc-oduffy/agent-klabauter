"""
coordinator_core.session.reachability — live UUID -> SendMessage-address resolver.

Purpose: work-state artifacts record their owner as a session UUID in one of
several conventions (`claimed_by`, `authoring_session`, `created_by_session`,
`agent_sessions` entries, `state/subagent-share/<id>/` directory names).
`SendMessage`/`ListAgents` address a peer by name, `f"{name} [{ref}]"`. Nothing
in the tree mapped one onto the other until this module. Builds a live answer
per call over `coordinator_core.session.harness_registry.snapshot()` — never a
published or cached-to-disk registry (Anti-scope,
`state/handoffs/2026-08-13-session-owner-reachability-registry.md`).

Spec backlink: `state/handoffs/2026-08-13-session-owner-reachability-registry.md`
§ 1, verified against `state/audits/2026-08-13-session-live-vs-listagents-oracle.md`
§ "The join".

Derivation rules (independently verified 5/5 against a live `ListAgents`
capture, per the handoff):

    ref  = sha256(("session:" + messagingSocketPath).encode()).hexdigest()[:6],
           lengthened one hex char at a time (max 12) while it shares a
           prefix with any OTHER live candidate's own 12-hex-truncated hash.
    name = slug(basename(cwd)) + "-" + one-random-byte-hex (opaque; this
           module never attempts to derive, validate, or reverse the suffix).
    address = f"{name} [{ref}]" UNCONDITIONALLY for a non-self candidate --
           the harness requires the ref-qualified form for a cross-session
           `SendMessage` target regardless of whether the bare name collides
           with another live candidate's name (measured live 2026-08-13: a
           uniquely-named peer's bare name was refused by the harness, which
           demanded the ref-qualified form to confirm the target). Collision
           still governs how LONG the ref is (see `_widen_ref`), never
           whether it is present.

Caller-side recovery note: a live cross-repo test (peer session, 2026-08-13)
observed that when a `SendMessage` to a bare name is refused, the harness's
refusal text hands back the correct ref-qualified form for a retry. This
module does not read, parse, or retry on that text -- it is an affordance
for the calling consumer, not a contract to pattern-match.

Four outcomes, distinguishable by the caller as structured data — collapsing
them is the defect this module exists to close:

    "own_session"   — the input resolves to the CALLING session's own record,
                       via the per-request carried identity
                       (`_canonical_self_sid()`) when one exists, or,
                       failing that, EITHER of two legacy independent
                       signals: `harness_registry.self_record()` (pid-keyed),
                       or `CLAUDE_CODE_MESSAGING_SOCKET` matching the record's
                       `messaging_socket_path` as an opaque string (second
                       legacy signal; exists because the pid resolver can
                       decline for a correct pid -- measured live
                       2026-08-13, `env-miss:name-mismatch` with `CLAUDE_PID`
                       correctly set -- see `resolve_address`'s own
                       docstring). Never mislabelled `not_reachable`; a
                       session cannot `SendMessage` itself via this address
                       form regardless.
    "reachable"      — exactly one live record matches; `address` is set.
    "not_reachable"  — no ADDRESS can be built for the input. NEVER a
                       fallback guess. `reason` names which of the five
                       distinct facts produced it (see `NotReachableReason`
                       below); collapsing them reports "no such session"
                       for a session that is demonstrably live and busy.
    "ambiguous"      — the input's own `sessionId` maps to more than one
                       registry record; `candidates` lists every match's own
                       resolved address, and the caller must not pick. Kept
                       as a distinguishable contract arm even though no input
                       reaching this function today can produce it -- see
                       `resolve_address`'s own docstring for why.

The harness's messaging inbox is a RUNTIME capability, not a given
(measured live 2026-08-14, Claude Code 2.1.232, Windows, 44/44
`<claude-config>/sessions/*.json` records). `messagingSocketPath` is
written into a session record from `CLAUDE_CODE_MESSAGING_SOCKET`, and
that env var is set at exactly one place in the harness: a SUCCESSFUL
`startCrossSessionInbox()` bind, which the harness itself skips when its
cross-session-messaging gate is off (`"[uds-messaging] Skipped:
cross-session messaging gate off"`). With the gate off, no record on the
box carries the field at all. That is not a renamed key and not a drifted
parser -- the harness's OWN peer enumeration filters its session records
on the same field (`.filter(r => r.sock && r.sock !== self)`), so when it
is absent everywhere the harness lists ZERO local peers and refuses every
`SendMessage` to one, whatever address a caller supplies. There is
therefore no address to compute, and no key to correct: the field's
absence IS the capability's absence, and this module reports that rather
than manufacturing an address string the harness would reject.

The gate's DEFAULT is a remote GrowthBook flag (telemetry name
`agents_cross_session_inbox`) -- re-verified 2026-08-15 against Claude
Code 2.1.233 (`~/.local/share/claude/versions/2.1.233`; see
`coordinator_core.session.harness_registry`'s module docstring for the
full measurement, including a LATE-BIND path where a mid-session
GrowthBook refresh can turn messaging ON for an already-running session).

It is NOT remote-only, and an earlier revision of this docstring was
wrong to say there is no local workaround: from bundle 2.1.232 the gate
predicate short-circuits `true` on the `CLAUDE_CODE_HARBOR_KITE`
environment variable ahead of both the platform check and the GrowthBook
read, and `coordinator/bin/claude-author.py` sets it for every session it
launches. Nothing in THIS module can pin or force the gate -- that is a
launch-time concern, not a resolver concern -- but a caller reading a
`not_reachable` from here must not conclude the switch is out of the
fleet's hands. Ownership detail lives in `harness_registry`'s module
docstring; why that launcher default reached no interactive session on
Windows is answered in
`state/audits/2026-08-15-why-the-harbor-kite-default-binds-nothing.md`.

2.1.233 also stamps every record with `peerProtocol: <int>` (measured
2026-08-15: 42/42 records, all `peerProtocol: 1`, 0/42 carrying
`messaging_socket_path` -- same gate-off signature as 2026-08-14's
44/44). This module does NOT read `peerProtocol` and `messaging_
available()` below MUST NOT be changed to key on it: the harness's own
FleetView peer listing uses `peerProtocol` (plus liveness, plus a 24h
recency window) to decide peer VISIBILITY, a materially looser question
than the DELIVERABILITY question this module answers -- a peer can be
a `peerProtocol` of 1 or more and listed while still having no `messaging_socket_
path` and thus no address `SendMessage` could actually reach (that is
precisely today's box-wide state). `messaging_available()` stays scoped
to `messaging_socket_path` on purpose.

    → `messaging_available()`, and the `NotReachableReason` vocabulary.

Negative-spec:
    - `messaging_socket_path` is never SUBSTITUTED when absent. No
      `sessionId`, `pid`, `cwd`, or record-file path is hashed in its
      place to produce a stand-in `ref`: the harness hashes its own live
      socket path and nothing else, so any substitute yields a
      confidently-wrong address -- the exact shape the spec's Anti-scope
      forbids ("a confident wrong address is worse than no address: it
      injects into an unrelated session's context and the intended
      recipient never learns anything was sent").
    - No cross-call snapshot, cache, or file is written. `harness_registry.
      snapshot()` performs its own single fresh directory scan per call
      (see that module) — this module reads it exactly once per
      `resolve_address()` call and holds no state between calls.
    - Never falls back to the refuted first-two-hex-digits heuristic, or any
      other guess, when a record is missing `name`/`messaging_socket_path` —
      that degrades to `not_reachable`, same as a registry miss.
    - Never treats `session_live()`/liveness as an input. Reachability here
      is "has a live harness registry record with a usable address", a
      distinct question from process liveness (handoff § 2) — this module
      does not import `coordinator_core.session.liveness`.
    - Never mutates or reads `~/.claude/teams/` — measured strictly worse
      than the registry as a reachability oracle (audit § "May NOT rely on").
    - The `CLAUDE_CODE_MESSAGING_SOCKET` self-signal never matches on a
      `None == None` coincidence: an absent/empty env var and a record
      whose `messaging_socket_path` is `None` are each treated as
      non-matching in their own right, before the comparison runs -- a
      match here would silently classify an arbitrary peer as the caller,
      strictly worse than the `self_record()` decline this signal exists
      to cover.
    - An `ambiguous` candidate that itself lacks a usable name/socket carries
      `address=None`, never the raw session id -- printing `.address`
      unconditionally must never emit a bare UUID as though it were a real
      `SendMessage` address (Review: code-reviewer -- P3, "confidently wrong
      address" shape the spec's Anti-scope forbids).
    - `fallback_channel` is never guessed toward `FallbackChannel.PEER_NOTICE`
      on an unconfirmed target location -- an absent/null `cwd`, or a
      `cwd` this call cannot prove is inside its own working tree, resolves
      to `FallbackChannel.CROSS_REPO_MEMO` instead, same as a confirmed
      different repo. `peer_notice.send`'s delivery is same-working-tree
      only, so a wrong `PEER_NOTICE` sends the reader down a channel that
      structurally cannot deliver -- worse than the collapsed-reason defect
      this addition exists to close, because it reads as actionable
      (`cross-repo/inbox/2026-08-15-example-retrieval-repo-em-peer-session-messaging-
      unavailable.md`'s EM Response).
    - `fallback_channel` is set ONLY for `NotReachableReason.
      MESSAGING_UNAVAILABLE` -- never for `NO_OWNER_ID`, `NO_LIVE_RECORD`,
      `PEER_INBOX_ABSENT`, or `NO_PEER_NAME`. Those four have no channel
      remedy (a different peer, or nothing at all, not a different
      transport), and giving them one would suggest a fix that does not
      apply.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field

from coordinator_core.session import harness_registry
from coordinator_core import request_cwd

_SOCKET_ENV_VAR = "CLAUDE_CODE_MESSAGING_SOCKET"

_REF_MIN_LEN = 6
_REF_MAX_LEN = 12


class NotReachableReason:
    """The `not_reachable` arm's five distinct causes, named.

    A caller that prints "not reachable" without one of these tells a
    reader "there is no such session" for a session that may be live,
    busy, and simply unaddressable because the harness's messaging inbox
    is not bound. Each constant states a different fact about a different
    subject, and no two are interchangeable:

        NO_OWNER_ID          — the caller passed an empty/falsy id. Says
                               nothing about the registry, which is not
                               read on that path.
        NO_LIVE_RECORD       — the id has no live registry record. The
                               original, exact meaning of "not reachable".
        MESSAGING_UNAVAILABLE— the id HAS a live record, and NO record in
                               the whole registry carries a messaging
                               socket: the harness's cross-session inbox
                               is unbound box-wide, so no peer has an
                               address, this one included. A property of
                               the HARNESS, not of the target session.
        PEER_INBOX_ABSENT    — the id has a live record with no messaging
                               socket while other records have one: peer
                               messaging works here, but this session
                               never registered an inbox. A property of
                               the TARGET, not of the harness.
        NO_PEER_NAME         — the id has a live record WITH a messaging
                               socket but no harness-rendered `name`, so
                               the `f"{name} [{ref}]"` form has no name
                               half to build from. The pre-existing
                               missing-`name` degrade (module docstring's
                               "never falls back to the refuted
                               first-two-hex-digits heuristic"), now
                               named instead of silent.

    Split rather than merged because the remedies differ and a caller
    surfacing the wrong one sends its reader somewhere useless: the
    harness-wide arm is not fixed by picking a different peer, and the
    per-peer arm is not fixed by anything about the harness.
    """

    NO_OWNER_ID = "no-owner-id"
    NO_LIVE_RECORD = "no-live-record"
    MESSAGING_UNAVAILABLE = "peer-messaging-unavailable"
    PEER_INBOX_ABSENT = "peer-inbox-absent"
    NO_PEER_NAME = "no-peer-name"


class FallbackChannel:
    """The two surviving channels once `SendMessage` itself is unreachable,
    named for the field `ResolveResult.fallback_channel` carries.

    Populated ONLY alongside `NotReachableReason.MESSAGING_UNAVAILABLE` --
    the harness-wide arm, never a per-peer one (see `ResolveResult.
    fallback_channel`'s own docstring for why). Repo-conditional by
    construction, per `cross-repo/inbox/2026-08-15-example-retrieval-repo-em-peer-
    session-messaging-unavailable.md`'s EM Response: a flat pointer is
    wrong for roughly half its readers, since `peer_notice.send` delivery
    is same-working-tree only (`docs/reference/peer-notice-channel.md`
    § "Delivery is same-working-tree only").

        PEER_NOTICE       — the target's `cwd` is within THIS call's own
                             working tree. `peer_notice.send` can reach it.
        CROSS_REPO_MEMO    — the target's `cwd` is confirmed outside this
                             working tree, OR could not be confirmed at all
                             (absent/null `cwd`, or no live record for the
                             target). `peer_notice.send` cannot be trusted
                             here -- sending a same-working-tree-only
                             pointer to an unconfirmed or cross-repo target
                             is the exact failure this module exists to
                             avoid (a confidently-wrong channel is worse
                             than none: it reads as actionable and is not).
                             `coordinator/bin/cross-repo-memo` is the one
                             channel that does not need to know where the
                             target lives.
    """

    PEER_NOTICE = "peer_notice.send"
    CROSS_REPO_MEMO = "cross-repo-memo"


@dataclass(frozen=True)
class Candidate:

    session_id: str
    name: str
    ref: str | None
    address: str | None


@dataclass(frozen=True)
class ResolveResult:
    """The resolver's structured answer -- `outcome` is the caller's switch.

    `session_id`/`address` are populated only for "own_session"/"reachable".
    `candidates` is populated only for "ambiguous", one entry per matching
    live session id, each carrying its own already-resolved address (or
    `None` if that candidate itself lacks a usable name/socket -- the
    `Candidate.address` slot is `None` for that entry, never the raw
    session id, so a caller printing `.address` unconditionally never
    prints a bare UUID as though it were a real `SendMessage` address).

    `reason` is populated ONLY on the "not_reachable" arm, always, with
    one of `NotReachableReason`'s five constants -- it is `None` on every
    other outcome, where the outcome itself is the whole answer. Additive
    with a `None` default: an existing caller switching on `outcome`
    alone is unaffected, and one that wants to say WHY reads this instead
    of re-deriving it from a second registry read it does not have.

    `fallback_channel` is populated ONLY when `reason ==
    NotReachableReason.MESSAGING_UNAVAILABLE` -- the harness-wide arm,
    the one whose remedy is "use a different channel" rather than "pick a
    different peer" (module docstring, `NotReachableReason`'s own
    docstring). `None` on every other `not_reachable` reason (a per-peer
    arm has no channel remedy -- see `FallbackChannel`) and on every
    non-`not_reachable` outcome. One of `FallbackChannel`'s two constants
    when set, never a guessed or asserted-safe default when the target's
    repo location could not be confirmed -- see `FallbackChannel.
    CROSS_REPO_MEMO`'s own docstring for why an unconfirmed `cwd` resolves
    to the memo channel rather than being left `None` or defaulting to
    `peer_notice.send`.
    """

    outcome: str
    session_id: str | None = None
    address: str | None = None
    candidates: list[Candidate] = field(default_factory=list)
    reason: str | None = None
    fallback_channel: str | None = None


def _codex_unimatrix_address(record: harness_registry.HostSessionRegistryRecord) -> str | None:
    if record.provider == "codex" and record.unimatrix_ready and record.unimatrix_address == record.name:
        return record.unimatrix_address or None
    return None


def messaging_available(snapshot: dict) -> bool:
    """Whether the snapshot has a native messaging socket or a verified Codex alias.

    Mirrors the harness's own local-peer enumeration, which filters its
    session records on the socket field (`r.sock && r.sock !== self`)
    before probing each socket: a registry in which no record carries one
    yields an EMPTY peer list from the harness itself, so every address
    this module could compute would be refused. False is therefore a fact
    about the harness's capability, not about any session's liveness --
    every record in the snapshot may be a live, busy process.

    Takes the snapshot as an argument rather than reading one: `resolve_
    address` already holds the single fresh scan its own contract pins
    (one `harness_registry.snapshot()` per call), and a second scan here
    would both break that count and give a torn view across the two
    reads.

    Negative-spec: this is NOT a liveness signal and NOT a per-peer
    reachability test. A `True` return says only that an address form
    exists to be computed; the harness still probes the socket and lazily
    unlinks unreachable records, so a resolved address remains a
    candidate, never a delivery guarantee (spec § 3, "Record presence is
    not reachability").

    Negative-spec, 2.1.233: do NOT key this on `peerProtocol` (the field
    the harness's own FleetView listing filters on for peer VISIBILITY).
    Visibility and DELIVERABILITY are different predicates on this harness
    version -- measured 2026-08-15, every record on this box carried
    `peerProtocol: 1` while 0/42 carried `messaging_socket_path` -- so a
    peer can be listed and still be unaddressable. The native harness
    predicate continues to use `messaging_socket_path`.

    A `False` return does NOT say whether anything asked the harness to open
    the gate. That question is `coordinator_core.session.messaging_gate.
    classify()`, a separate self-scoped read of the calling session's own
    environment -- kept out of this predicate deliberately: box-level
    deliverability and this session's own request are different facts, and
    folding either into the other is the collapse that module exists to undo.
    """
    return any(record.messaging_socket_path or (
        isinstance(record, harness_registry.HostSessionRegistryRecord) and _codex_unimatrix_address(record)
    ) for record in snapshot.values())


def _normalize_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.realpath(path)))


def _same_working_tree(target_cwd: str | None, this_repo_root: str) -> bool:
    """True only if `target_cwd` is confirmed to be `this_repo_root` or a
    subdirectory of it -- never a guess.

    A falsy `target_cwd` (absent/null on the registry record) returns
    `False`, not an exception and not an optimistic `True`: an unconfirmed
    location must resolve to the CROSS_REPO_MEMO fallback (see
    `FallbackChannel.CROSS_REPO_MEMO`'s docstring), the same safe default a
    confirmed-different-repo location gets, since `peer_notice.send`'s
    same-working-tree-only delivery makes a wrong `True` here strictly
    worse than a wrong `False`.
    """
    if not target_cwd:
        return False
    norm_target = _normalize_path(target_cwd)
    norm_root = _normalize_path(this_repo_root)
    return norm_target == norm_root or norm_target.startswith(norm_root + os.sep)


def _fallback_channel_for(sid: str, snapshot: dict, this_repo_root: str) -> str:
    """The `FallbackChannel` remedy for `sid`'s `MESSAGING_UNAVAILABLE`
    classification -- called only from that one branch of `resolve_address`.

    `this_repo_root` names THIS call's own working tree, not the target's --
    a peer's `SendMessage` unreachability is resolved against where the
    CALLER can act, which is the working tree `peer_notice.send` would need
    to write into. `snapshot.get(sid)` re-reads the same record `_not_
    reachable_reason` already inspected for `sid` (no second registry scan --
    both draw from the one `harness_registry.snapshot()` `resolve_address`
    already holds).
    """
    record = snapshot.get(sid)
    target_cwd = record.cwd if record is not None else None
    if _same_working_tree(target_cwd, this_repo_root):
        return FallbackChannel.PEER_NOTICE
    return FallbackChannel.CROSS_REPO_MEMO


def _not_reachable_reason(sid: str, snapshot: dict) -> str:
    """Classify WHY `sid` has no address, into one of
    `NotReachableReason`'s registry-derived four.

    Never called for a falsy owner id -- that path returns
    `NO_OWNER_ID` without reading a snapshot at all, since a caller's own
    empty input is not evidence about the registry.
    """
    record = snapshot.get(sid)
    if record is None:
        return NotReachableReason.NO_LIVE_RECORD
    if not record.messaging_socket_path:
        if not messaging_available(snapshot):
            return NotReachableReason.MESSAGING_UNAVAILABLE
        return NotReachableReason.PEER_INBOX_ABSENT
    return NotReachableReason.NO_PEER_NAME


def _full_hash12(messaging_socket_path: str) -> str:
    digest = hashlib.sha256(("session:" + messaging_socket_path).encode("utf-8"))
    return digest.hexdigest()[:_REF_MAX_LEN]


def _widen_ref(full12: str, other_full12s: list[str]) -> str:
    """Lengthen `full12`'s prefix from 6 to 12 hex chars until it no longer
    shares a prefix with any OTHER candidate's own full 12-hex hash.

    Mirrors the harness's own collision-widening loop exactly (handoff § 1) --
    do not hardcode a length of 6.

    Negative-spec: two candidates whose `messaging_socket_path` is byte-
    identical hash identically at every length, so this loop returns the
    full 12-hex prefix for BOTH -- non-unique, by construction, since there
    is no length at which they diverge. Documented as a stated PRECONDITION
    violation, not handled: each live session carries its own distinct
    socket, so two genuinely distinct live sockets can never reach this
    branch; a misconfigured pair sharing one socket string is out of scope
    and gets no speculative recovery logic here (Review: code-reviewer --
    P2, degenerate-input awareness only).
    """
    for length in range(_REF_MIN_LEN, _REF_MAX_LEN + 1):
        candidate_ref = full12[:length]
        if not any(other[:length] == candidate_ref for other in other_full12s):
            return candidate_ref
    return full12[:_REF_MAX_LEN]


def _resolve_one(sid: str, snapshot: dict) -> Candidate | None:
    record = snapshot.get(sid)
    if isinstance(record, harness_registry.HostSessionRegistryRecord) and record.provider == "codex":
        address = _codex_unimatrix_address(record)
        if address:
            return Candidate(session_id=sid, name=address, ref=None, address=address)
        return None
    if record is None or not record.name or not record.messaging_socket_path:
        return None

    full12 = _full_hash12(record.messaging_socket_path)
    other_full12s = [
        _full_hash12(other.messaging_socket_path)
        for other_sid, other in snapshot.items()
        if other_sid != sid and other.messaging_socket_path
    ]
    ref = _widen_ref(full12, other_full12s)

    address = f"{record.name} [{ref}]"

    return Candidate(session_id=sid, name=record.name, ref=ref, address=address)


def resolve_candidates(snapshot: dict) -> list[Candidate]:
    """Resolve every live session in `snapshot` to its own `Candidate`.

    A public seam over `_resolve_one` for callers that need EVERY live
    session's own resolved address, not one owner id's match set (the
    `resolve_address()` question) -- built for
    `coordinator_core.session.peer_roster`
    (`state/handoffs/2026-08-13-live-peer-roster.md` § 2). `resolve_address`
    itself is unchanged by this addition and does not call it.

    Ref-widening is computed by `_resolve_one` over the WHOLE `snapshot`
    passed in here -- never a filtered subset -- so a caller that filters
    the RETURNED list (e.g. by `cwd`) after this call gets the same
    ref/address every unfiltered caller would see for that session.
    Filtering `snapshot` itself before calling this function would silently
    change other sessions' refs and is a caller error, not a supported
    input shape.

    Native harness records require a name and socket path. Codex records
    require a verified Unimatrix alias. Unaddressable records are omitted.
    """
    candidates: list[Candidate] = []
    for sid in snapshot:
        candidate = _resolve_one(sid, snapshot)
        if candidate is not None:
            candidates.append(candidate)
    return candidates


def _matching_session_ids(owner_id: str, snapshot: dict) -> list[str]:
    if owner_id in snapshot:
        return [owner_id]
    return []


def _socket_env_self_match(sid: str, snapshot: dict) -> bool:
    """True if `CLAUDE_CODE_MESSAGING_SOCKET` exactly equals `sid`'s own
    `messaging_socket_path` -- the second, independent self-signal.

    Exists because `harness_registry.self_record()` can decline for a
    session whose `CLAUDE_PID` IS correctly set: measured live
    2026-08-13, `_resolve_claude_pid_from_env()` returned
    `env-miss:name-mismatch` for a verified-correct pid, which silently
    degraded `resolve_address`'s `own_session` arm into `reachable` and
    handed the caller their own address as if it were a peer's (state/
    handoffs/2026-08-13-session-owner-reachability-registry.md § 1). The
    harness's own exclusion mechanism keys on this socket path, not the
    pid, so it is an independent oracle rather than a re-derivation of
    the same signal.

    Compared as an OPAQUE STRING ONLY -- no path normalisation, no
    symlink resolution, no `stat`, no POSIX assumption (Windows is
    first-class here). An empty/missing env var or a `None` record
    socket never match each other: a bare `None == None` compare would
    classify an arbitrary peer as the caller, which is a worse defect
    than the one this closes, so both sides are required to be a
    non-empty string before comparison.
    """
    env_socket = os.environ.get(_SOCKET_ENV_VAR)
    if not env_socket:
        return False
    record = snapshot.get(sid)
    if record is None or not record.messaging_socket_path:
        return False
    return env_socket == record.messaging_socket_path


def _canonical_self_sid() -> str | None:
    """The per-request carried identity, when this call is running inside a
    warm-served request -- the highest-precedence self signal for exactly
    that case, and a no-op (`None`) everywhere else, including cold.

    `self_record()` is pid-keyed off THIS PROCESS's `CLAUDE_PID` env var.
    Inside a warm-served request that process is the server that was
    spawned once, not the session currently being served, so every request
    the process ever serves resolves to the SAME (wrong) self -- the
    spawner (`state/bug-backlog/2026-08-30-self-record-decides-self-inside-
    the-warm-door-3c91d0af7e42.yaml`). `session.core.carried_session_id()`
    reads the per-request tier-0 binding instead, which names the actual
    caller regardless of which process is serving the request.

    Deliberately scoped to `core.in_warm_served_request()` ONLY -- never
    `session.core.attributable_session_id()`'s cold branch. On cold,
    `self_record()` already answers correctly (its own process IS the
    caller's own environment there), so a second, independent read of the
    same class of env var would only reintroduce this module's existing
    signals as a redundant copy -- and would let whichever session-id env
    var happens to be ambient in a caller's OWN cold process (`session.core.
    SESSION_ENV_PRECEDENCE`) override the two signals every existing
    `self_record()`-based caller already assumes are untouched by them.

    Returns `None`, never `""`, when unresolved -- callers `or`-chain this
    straight into the existing `self_record()`/`_socket_env_self_match`
    fallback rather than adding a second falsy check.
    """
    from coordinator_core.session import core as _session_core

    if not _session_core.in_warm_served_request():
        return None
    return _session_core.carried_session_id() or None


def resolve_advisory_address(session_id: str | None) -> str:
    if not session_id:
        return ""
    result = resolve_address(session_id)
    if result.outcome == "reachable" and result.address:
        return result.address
    if result.outcome == "own_session":
        return "<this session>"
    return ""


def resolve_addresses_bulk(session_ids: list[str]) -> dict[str, str]:
    snapshot = harness_registry.snapshot()
    return _resolve_addresses_bulk_from_snapshot(session_ids, snapshot)


def _resolve_addresses_bulk_from_snapshot(session_ids: list[str], snapshot: dict) -> dict[str, str]:
    self_sid = _canonical_self_sid()
    legacy_self_signals = self_sid is None
    if legacy_self_signals:
        self_info = harness_registry.self_record()
        self_sid = self_info[0] if self_info is not None else None
    live_candidates = {c.session_id: c for c in resolve_candidates(snapshot)}

    result: dict[str, str] = {}
    for sid in session_ids:
        if not sid:
            continue
        if sid == self_sid or (legacy_self_signals and _socket_env_self_match(sid, snapshot)):
            result[sid] = "<this session>"
            continue
        candidate = live_candidates.get(sid)
        result[sid] = candidate.address if candidate is not None and candidate.address else ""
    return result


def resolve_addresses_bulk_with_availability(
    session_ids: list[str], snapshot: dict | None = None
) -> tuple[dict[str, str], bool]:
    """`resolve_addresses_bulk`'s address dict, paired with `messaging_
    available(snapshot)` off the SAME snapshot read -- one scan answers both
    "what is each id's address" and "is there any address to be had at all".

    `snapshot`, when given, is ONE ALREADY-TAKEN `harness_registry.snapshot()`
    read the caller hoisted above its own loop, and both halves of the pair
    are computed off it rather than off a fresh scan. This is the PUBLIC
    entry point for that case: `coordinator_core.session.work_state.
    _resolve_send_message_addresses` previously reached
    `_resolve_addresses_bulk_from_snapshot` (private) directly and paired it
    with its own `messaging_available` call, so a rename or re-sign of that
    private helper would have degraded every held row's
    `send_message_address` across the fleet rather than surfacing (Review:
    staff-eng, Finding 6). One public overload, one call site, one snapshot.

    Built for a caller that renders `""` (this specific peer has no
    address) and box-wide messaging-unavailable (no peer on this box can
    have one) as two DIFFERENT facts -- `resolve_addresses_bulk` alone
    collapses both into `""`, which is exactly the defect named in
    `cross-repo/inbox/2026-08-15-example-retrieval-repo-em-peer-messaging-gate-off-vs-
    proven-round-trip.md` § "Smaller, concrete: the empty-string rendering":
    an empty `send_message_address` reads as "resolved to nothing" when the
    true fact is "the harness's cross-session inbox is unbound box-wide,
    same as `messaging_available()` already reports on the peer-roster
    surface".

    Negative-spec: a `False` availability flag does NOT mean every entry in
    the returned dict is `""` -- a `"<this session>"` self-match is
    unaffected by box-wide availability (a session always resolves itself).
    It DOES mean every OTHER falsy entry is falsy for the box-wide reason,
    not a per-peer one, which is exactly the distinction the caller needs to
    render `send_message_address` as `None` + a named reason instead of the
    ambiguous `""`.
    """
    if snapshot is None:
        snapshot = harness_registry.snapshot()
    addresses = _resolve_addresses_bulk_from_snapshot(session_ids, snapshot)
    return addresses, messaging_available(snapshot)


def _not_reachable_result(sid: str, snapshot: dict, this_repo_root: str) -> ResolveResult:
    reason = _not_reachable_reason(sid, snapshot)
    fallback_channel = (
        _fallback_channel_for(sid, snapshot, this_repo_root)
        if reason == NotReachableReason.MESSAGING_UNAVAILABLE
        else None
    )
    return ResolveResult(
        outcome="not_reachable", reason=reason, fallback_channel=fallback_channel
    )


def resolve_address(owner_id: str, this_repo_root: str | None = None) -> ResolveResult:
    """Resolve `owner_id` (a full session UUID) to its live `SendMessage`
    address.

    Queries `harness_registry.snapshot()` exactly once -- a single fresh
    directory scan, per that module's own single-scan contract -- and
    persists nothing beyond this call's return value.

    Self-classification checks `_canonical_self_sid()` first -- the
    per-request identity, when one is carried, is authoritative and short-
    circuits the two legacy signals below entirely (see its own docstring
    for why: a warm-served request's `self_record()` otherwise resolves to
    the server's spawner, not the caller being served). Only when it
    returns `None` do the legacy TWO independent signals apply, either
    firing sufficient for `own_session`:

      1. `harness_registry.self_record()` -- the primary, pid-keyed signal.
      2. `CLAUDE_CODE_MESSAGING_SOCKET` compared, as an opaque string,
         against the matched record's `messaging_socket_path` -- a second
         signal because signal 1 can decline for a correct pid (measured
         live: `_resolve_claude_pid_from_env()` -> `env-miss:name-mismatch`
         with `CLAUDE_PID` correctly set). See `_socket_env_self_match`.

    `this_repo_root` names THIS call's own working tree, used ONLY to
    classify `fallback_channel` when `reason == MESSAGING_UNAVAILABLE`
    (see `FallbackChannel`). Defaults to `os.getcwd()` when omitted,
    mirroring `peer_roster.build_roster`'s own default -- pass a caller's
    resolved git root (e.g. the JSON-RPC dispatch's own per-call
    `repo_root`) when one is already in hand, since it is a steadier
    signal than a raw `cwd` that may sit in a subdirectory.

    Every "not_reachable" return carries a `reason` from
    `NotReachableReason` -- there is no unexplained arm. The one this
    fleet hits today is `MESSAGING_UNAVAILABLE`: the harness's
    cross-session inbox gate is off, so no record carries a
    `messaging_socket_path`, no peer has an address, and the harness's own
    peer list is empty (module docstring, § runtime capability). A caller
    must not read that as "no such session" -- the target may be live and
    busy; nothing on this box can address it. That arm's `ResolveResult`
    also carries `fallback_channel`, repo-conditional per `FallbackChannel`'s
    own docstring -- the other four reasons never set it (their remedy is
    not a channel switch).

    Negative-spec: an absent/empty env var, or a record with
    `messaging_socket_path is None`, never contributes a match on signal 2
    -- guarded explicitly so two different sessions can never compare
    equal via a `None == None` coincidence.

    Negative-spec, `ambiguous`: `_matching_session_ids` matches `owner_id`
    against `harness_registry.snapshot()`'s dict exactly, and that dict is
    `sessionId`-keyed -- an exact-match lookup against it can therefore
    yield at most ONE candidate. `harness_registry.snapshot()`'s own
    docstring states that if two files in the registry directory carry the
    same `sessionId`, "the later one in `Path.glob`'s OS-dependent
    iteration order wins (last writer wins, order unspecified)" -- i.e. it
    de-duplicates at parse time, before this function ever sees the
    result. So no input reaching `resolve_address` today can produce
    `ambiguous`: it is retained as a deliberate contract arm, not dead
    code awaiting a sweep, because a future non-deduplicating read path
    (a raw multi-record scan bypassing `snapshot()`'s last-writer-wins
    collapse) would make it live again, and callers already switch on it.
    A short-prefix input that used to trigger it now resolves to
    `not_reachable` instead, since no live session id will equal a short
    string outright.
    """
    if not owner_id:
        return ResolveResult(
            outcome="not_reachable", reason=NotReachableReason.NO_OWNER_ID
        )

    root = this_repo_root if this_repo_root else request_cwd.current()

    snapshot = harness_registry.snapshot()

    self_sid = _canonical_self_sid()
    legacy_self_signals = self_sid is None
    if legacy_self_signals:
        self_info = harness_registry.self_record()
        self_sid = self_info[0] if self_info is not None else None

    matches = _matching_session_ids(owner_id, snapshot)

    if not matches:
        return _not_reachable_result(owner_id, snapshot, root)

    if len(matches) == 1 and (
        matches[0] == self_sid
        or (legacy_self_signals and _socket_env_self_match(matches[0], snapshot))
    ):
        return ResolveResult(outcome="own_session", session_id=matches[0])

    if len(matches) > 1:
        candidates = [
            _resolve_one(sid, snapshot) or Candidate(sid, "", "", None)
            for sid in sorted(matches)
        ]
        return ResolveResult(outcome="ambiguous", candidates=candidates)

    sid = matches[0]
    candidate = _resolve_one(sid, snapshot)
    if candidate is None:
        return _not_reachable_result(sid, snapshot, root)

    return ResolveResult(outcome="reachable", session_id=sid, address=candidate.address)
