"""The oracle for fleet watching: peers, idle ages, liveness, verdicts, nudge context.

THIS MODULE IS THE ONLY SANCTIONED WAY A WATCHER READS FLEET STATE. A watcher
that opens a transcript by hand has failed, not been diligent: every judgement
the watch makes is encoded here so it cannot drift per wake, cannot be argued
with, and does not need re-teaching after a restart. If the watcher needs a
fact this does not emit, that is a defect in this module -- never a licence to
go and look.

Run it:

    python -m coordinator_core.group_em.idle_report --repo-root <root> --group-em-session-id <sid>
    python -m coordinator_core.group_em.idle_report --repo-root <root> --group-em-session-id <sid> --peer <sid-or-prefix>

`--repo-root` names the repo to report ON; it does not make that repo importable. `python -m`
resolves `coordinator_core` off cwd/PYTHONPATH, so this command must be run with cwd (or
PYTHONPATH) at the engine root -- the tree where `coordinator_core` actually lives -- never at
the repo passed as `--repo-root`. Run from a Group-EM's own repo (e.g. a coordinator-content-repo checkout)
this fails `ModuleNotFoundError: No module named 'coordinator_core'`; the identical command run
from the engine root succeeds. The error text gives no hint that cwd is the variable -- a
Group-EM cannot tell "the engine is gone" from "wrong cwd" from the failure alone.

THE CONSUMER OWNS THE OUTPUT SHAPE, and it is written down on their side, in
the coordinator-content-repo sibling repo: `coordinator/docs/wiki/fleet-watch-idle-report-contract.md`,
read by `coordinator/agents/fleet-watch.md`. The verdict vocabulary, the
per-peer field names, the `push` trigger, the `UNADDRESSABLE` disposition and
the summary line are all theirs. Changing any of them here silently changes
their doctrine, so a change goes with a cross-repo memo, not alone.

WHY EACH JUDGEMENT IS SHAPED THE WAY IT IS -- each was learned the hard way,
and each is cheap to undo by accident:

- **The content clock is the MAX `timestamp` across the tail, never the last
  line.** Transcript records are NOT monotonic in timestamp; a late-flushed or
  sidechain record puts an older stamp last, and reading the last line reports
  a moving session as stalled.

- **Records with no `timestamp` are skipped, not counted as unreadable.**
  `last-prompt`, `ai-title`, `mode` and `permission-mode` records legitimately
  carry no stamp. Treating them as a parse failure condemns healthy files.

- **mtime is reported ONLY to expose divergence, and never enters a verdict.**
  A gap between mtime and the content clock means something touched the file
  without appending. An overnight suspend showed a fixed ~708-minute offset; a
  small fixed offset is the same shape forming. NEVER take the minimum across
  the two clocks -- that picks whichever one is corrupted and reports a
  suspended fleet as fully active, the exact failure this instrument exists to
  prevent.

- **The floor and the threshold are applied HERE**, by the script, not
  remembered by an agent between wakes. The measured failure a floor-as-advice
  produced was a genuine escalation fired at 80 seconds. They are printed on
  the summary line so a pasted report explains its own judgements.

- **A stalled clock alone is not a stopped session -- it may be a DEAD one.**
  An exited session's transcript stops growing exactly like a parked session's:
  same content clock, same shape, and nudging it addresses a process that no
  longer exists (this produced two false escalations in one shift before it was
  caught). Liveness comes from `session.harness_registry.snapshot()`, which is
  keyed by session id.

- **`EXITED` HAS A DERIVATION ORDER, and the clocks are not in it.**
    1. An OBSERVED exit transition for that peer, where one is available. The
       harness reporting something it saw beats any inference. It reaches this
       module only through `observed_exits`, because there is no queryable exit
       event anywhere in the engine -- the session-registry Monitor's
       `EXITED <name>` line exists in the Group-EM's context, not in state. A
       caller that saw one passes it; nothing is cached to fake having seen one.
    2. Registry absence, as CORROBORATION. Peers are ENUMERATED from the live
       roster (`read_pass.live_peers`, the watch's own source), so a rostered
       row is in the registry by construction and this leg fires only for a
       `names` injection that omits a transcript-bearing session.
    3. The clocks contribute NOTHING. A stalled content clock establishes
       idleness, never death.

  Registry absence is BOX-SCOPED: a peer running on another machine, or one
  whose messaging gate is off, is absent here and looks exactly like a corpse.
  (The same ambiguity is why a baton's `status: claimed` with no registry row is
  explicitly not proof of abandonment.) Anything short of the conjunction is
  `UNKNOWN` with reason `liveness-unresolved` -- and the reason set never gains
  a "probably terminated" member, because a confidence claim in a machine field
  invites the agent to decide how probable, which is the improvisation this
  design removes.

- **A REFUSED SESSION IS NOT A STALLED ONE, and the transcript says which.**
  A rate-limited peer's content clock stops for exactly one reason: the
  harness refused every request it made. Read as a stall it produces an
  `ESCALATE` whose only correct action is to ignore it -- and a limit window
  is fleet-wide, so it escalates every peer at once, on a box ~50 sessions
  share. Six such verdicts landed in one tick on 2026-09-01, all six false.
  This is a MISSING CHECK, not a threshold to tune: raising the threshold to
  90 minutes would have suppressed all six of that tick's verdicts INCLUDING
  the one real stall, and left the defect standing for the next window.
  The check is structured, never prose -- the same discipline `_is_out_of_work`
  keeps, and for the same reason: a session TALKING about rate limits (this
  fix's own author session did, at length) must not be classified as
  refused. The evidence is the harness's own `quotaLimits` object on the
  refusal record, and BOTH its legs are load-bearing:
    1. `status: "rejected"` with `resetsAt` still in the future. The reset
       stamp is the freshness token this case needs, so the suppression
       expires by itself and nothing has to remember to lift it.
    2. The refusal is still the LAST thing that happened to the session --
       within `RATE_LIMIT_STALENESS_MINUTES` of the content clock. `resetsAt`
       alone is NOT enough and this was measured, not reasoned: on 2026-09-01
       the six refusals carried `resetsAt` 18:30Z and every one of the six
       resumed at 16:42Z, so the nominal window over-suppresses by ~1.8h.
       While a session is genuinely still being refused its retries keep
       appending fresh refusal records, so this leg maintains itself; the
       moment it succeeds, real records push the clock past the refusal.
  Only `ESCALATE` is affected. `EXITED` still wins -- a refused peer whose
  process is gone is a corpse, not a waiting one -- and the downgrade goes to
  `UNKNOWN`/`rate-limited`, toward REPORTING and never toward SENDING: an
  honest "I cannot tell" costs the Group-EM one look, a wrong `ESCALATE`
  costs the fleet a nudge each.

- **`push` is the narrow case and the question is the default.** A session can
  name its next move and still be sitting behind a gate it gave a reason for.
  Pushing a gate is the one harm in this role that does not undo, so `push`
  requires a named move AND no named reason for stopping.

- **`UNKNOWN` reasons are a closed key set, never prose.**
  `liveness-unresolved`, `transcript-unreadable`, `no-records`,
  `clock-unparseable`. Add a key when a genuinely new case turns up; never emit
  a sentence. Prose in a machine field is prose the agent interprets, and
  interpretation is the drift this whole design exists to remove.

- **`EXITED` rows are self-dating.** They carry `EXITED since <iso>`, taken
  from the last record in the transcript, because three corpses re-escalating
  for five consecutive ticks read as a fresh alarm every time -- which is how a
  report trains its reader to skim past the real one. The summary line carries
  the count for the same reason: a terminal state is never invisible.

- **Omission is impossible.** A peer that cannot be classified emits an
  `UNKNOWN` row carrying its reason. A classifier that silently drops rows
  makes a broken instrument and a quiet fleet emit identically. The one
  deliberate exclusion is scope: a session not on the live roster is not a peer.
  A rostered peer whose transcript cannot be found is `UNKNOWN`
  (`transcript-unreadable`), never `EXITED`.

- **Failure must not read as quiet.** Exit 0 means a whole report, `peers=0`
  included. A non-zero exit means NO report -- nothing partial is printed, so
  the watcher says the oracle failed and stops rather than falling back to
  reading transcripts.

NAME RESOLUTION IS HONEST OR ABSENT, AND THE JOIN EXISTS. `harness_registry`
resolves a session id to the exact string `SendMessage` accepts -- `lookup(sid)`
asks it directly, and `snapshot()` answers the same question for every peer at
once, which is what this module uses because `lookup` is defined over that one
directory scan anyway (one scan for the whole roster, never one per row). The
consumer's contract says no join exists because a `RegistryRecord` carries no
session id: true of the record, false of the store, which is KEYED by it.

`snapshot()`/`lookup()` RESOLVE LIVE SESSIONS ONLY, and that is load-bearing.
A dead session is absent -- the registry has already forgotten it -- so absence
is an ANSWER ("not live on this box"), not a failure to resolve, and it is
exactly the corroborating leg the EXITED conjunction wants. It also means a dead
peer's name is not recoverable this way, which costs nothing: you only need an
address for a peer you might message, and you never message a corpse. Do not
extend this resolver to anything reading HISTORICAL records -- a stored claim
outlives the session that wrote it, so read-time resolution there misses exactly
the sessions that block people (memo 13354c9a9a).

Where the registry has no entry, the only fallback is a self-identification some
peer wrote into this peer's own transcript tail --
`agent-klabauter-a9 [3d18b2c0]` -- read off the tail this module already holds,
never a scan across the transcript corpus. A name is NEVER inferred from the
session-id prefix: that mapping is coincidence and is falsified on this very box
(`agent-klabauter-ad` runs on session `2374d3d0`). No name means
`UNADDRESSABLE`, and on an escalation that forces `nudge-shape: hold` plus
`report-to-group-em: true` -- the Group-EM reaches the peer, the watcher does not go
hunting for the name.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import sys
import time
from typing import Optional

from coordinator_core.group_em import read_pass
from coordinator_core.group_em import repo_root_arg
from coordinator_core.group_em import watch_heartbeat
from coordinator_core.ops.discover_working_repos import encode_projects_dir_name
from coordinator_core.quota_limits import rejected_resets_at

FLOOR_MINUTES = 5.0
THRESHOLD_MINUTES = 30.0
DIVERGENCE_MINUTES = 5.0
TAIL_BYTES = 400_000
#: Hard cap on `last-said`, applied at the EMITTING end. An uncapped field puts
#: the token cost straight back into the agent's context, which is the whole
#: thing this instrument removes.
LAST_SAID_CHARS = 300
RATE_LIMIT_STALENESS_MINUTES = 5.0

_TIMESTAMP = re.compile(r'(?<!\\)"timestamp"\s*:\s*"([^"\\]+)"')

_ASSISTANT_SCAN_LINES = 400

_SELF_ID = re.compile(r"(agent-klabauter-[0-9a-z]{2})\s*\[([0-9a-f]{6,8})\]", re.IGNORECASE)

_NEXT_MOVE = re.compile(
    r"(next (?:is|step|up|I)|I'?ll (?:now|next|run|dispatch|start)|about to|"
    r"remains? to|still (?:to|need)|then I|"
    r"(?:I'?ll|I will|I'?m going to) \w+|"
    r"\w+ing\b[^.!?]*\bnext\b)",
    re.IGNORECASE,
)

_NAMED_REASON = re.compile(
    r"(waiting (?:for|on)|blocked (?:by|on)|gated (?:by|on)|awaiting|"
    r"cannot proceed|can'?t proceed|until (?:the )?(?:PM|you|approval|a ruling)|"
    r"needs? (?:your|the PM'?s|PM |approval|a decision|a ruling)|"
    r"pending (?:your|the PM|approval|a decision)|handing (?:this )?(?:back|up)|"
    r"until \S+ (?:lands|ships|merges|land|ship|merge)|"
    r"they'?ll (?:ping|message|come back)|"
    r"waiting on (?:a |the )?peer|"
    r"neither of us can|"
    r"queued behind)",
    re.IGNORECASE,
)

#: A negator in the words just before a `_NAMED_REASON` hit, inside the same clause:
#: "Nothing is waiting on you" and "I'm not blocked on X" name no wait.
_NEGATED_LEAD = re.compile(
    r"\b(?:no|not|nothing|nobody|no one|never|none|no longer|without)\b[\w' ,]{0,24}$|n't\s+(?:\w+\s+)?$",
    re.IGNORECASE,
)
_CLAUSE_BREAK = re.compile(r"[.!?;:\n]")


def named_reason(text: str) -> Optional[re.Match[str]]:
    """The first `_NAMED_REASON` hit in `text` that its own clause does not negate."""
    for match in _NAMED_REASON.finditer(text):
        lead = text[: match.start()]
        breaks = list(_CLAUSE_BREAK.finditer(lead))
        clause = lead[breaks[-1].end():] if breaks else lead
        if not _NEGATED_LEAD.search(clause):
            return match
    return None

_COMPLETION_SKILLS = ("workstream-complete", "quick-wrap")
_COMPLETION_ATTRIBUTION = re.compile(
    r'"attributionSkill"\s*:\s*"[^"]*(?:%s)"' % "|".join(_COMPLETION_SKILLS)
)
_COMPLETION_COMMAND = re.compile(
    r"<command-name>[^<]*(?:%s)</command-name>" % "|".join(_COMPLETION_SKILLS)
)
_COMPLETION_WINDOW = 40

VERDICT_BETWEEN_TURNS = "between-turns"
#: An idle-AGE band (FLOOR_MINUTES..THRESHOLD_MINUTES since last turn), NEVER
#: a watch-ROLE classification -- no code path anywhere in group_em classifies
#: a session by whether it is running a watch command. This VALUE is compared
#: inside this module and emitted verbatim into every `peers[].verdict` row
#: this module hands to its consumer (module docstring's "THE CONSUMER OWNS
#: THE OUTPUT SHAPE"), so it does NOT change here -- a peer EM misread a
#: rendered "watch" row as a role and filed a false bug report on it (P103-C5,
#: docs/research/2026-09-11-group-em-watch-drops-named-live-peers.md); the fix
#: for THAT is the human-facing render annotation in `_render_row`. The value
#: stays "watch": it is a wire contract, and the gloss lives in the docs.
VERDICT_WATCH = "watch"
VERDICT_ESCALATE = "ESCALATE"
VERDICT_OUT_OF_WORK = "OUT-OF-WORK"
VERDICT_GROUP_EM_MOVED = "GROUP-EM-MOVED"
VERDICT_EXITED = "EXITED"
VERDICT_UNKNOWN = "UNKNOWN"

REASON_LIVENESS_UNRESOLVED = "liveness-unresolved"
REASON_TRANSCRIPT_UNREADABLE = "transcript-unreadable"
REASON_NO_RECORDS = "no-records"
REASON_CLOCK_UNPARSEABLE = "clock-unparseable"
REASON_RATE_LIMITED = "rate-limited"
#: The two DOWNGRADE keys. A MISSING ENRICHMENT DOWNGRADES TOWARD REPORTING,
#: NEVER TOWARD SENDING -- the rule that makes a partial build safe. Neither of
#: these omissions degrades into "the agent knows less"; both degrade into "the
#: agent does the wrong thing, confidently". Without out-of-work detection those
#: peers arrive as ESCALATE and the watcher nudges a session that has genuinely
#: run out, which no nudge fixes and only the Group-EM can route. Without the
#: Group-EM's offer log, suppression vanishes and the watcher re-nudges peers the
#: Group-EM routed an hour ago -- the exact thing the two-session-id split
#: exists to prevent. So the affected peers become `UNKNOWN` instead, which
#: routes to REPORT IT: the correct action under partial information, and
#: omission stays impossible.
REASON_OUT_OF_WORK_UNDETECTED = "out-of-work-undetected"
REASON_SUPPRESSION_UNAVAILABLE = "suppression-unavailable"
UNKNOWN_REASONS = frozenset({
    REASON_LIVENESS_UNRESOLVED,
    REASON_TRANSCRIPT_UNREADABLE,
    REASON_NO_RECORDS,
    REASON_CLOCK_UNPARSEABLE,
    REASON_RATE_LIMITED,
    REASON_OUT_OF_WORK_UNDETECTED,
    REASON_SUPPRESSION_UNAVAILABLE,
})

#: Divergence vocabulary. `fixed` (offset constant while both ages climb) means
#: the transcript stopped being written by its own session; `growing` means
#: something other than the session is still writing to it. Telling them apart
#: needs TWO observations and one invocation has one, so a single run emits
#: `unknown` with the minutes rather than guessing -- and no persistence file is
#: invented to manufacture a second sample.
#:
#: HARD CONSTRAINT -- THIS FIELD IS PURELY DESCRIPTIVE. It never becomes a
#: verdict, never feeds the EXITED derivation, and no consumer keys an action on
#: it. The tempting reading -- that a fixed offset corroborates termination --
#: was tested and REFUTED: of three confirmed corpses one showed 0.0m, one 1.4m
#: and one 7.4m, while live peers showed 0.0-0.5m. Divergence is neither
#: necessary nor sufficient for an exit. And the report never takes the minimum
#: across the two clocks, which would report a suspended fleet as active.
DIVERGENCE_NONE = "none"
DIVERGENCE_UNKNOWN = "unknown"
DIVERGENCE_FIXED = "fixed"
DIVERGENCE_GROWING = "growing"

SHAPE_PUSH = "push"
SHAPE_ASK = "ask-which-it-is"
SHAPE_ASSIGN = "assign"
SHAPE_HOLD = "hold"
NUDGE_SHAPES = frozenset({SHAPE_PUSH, SHAPE_ASK, SHAPE_ASSIGN, SHAPE_HOLD})

UNADDRESSABLE = "UNADDRESSABLE"

#: `answered-by-group-em` when only a delegated (attributed) offer holds the
#: peer inside cooldown: no Group-EM stamp, yet `nudge-shape: hold`. Parenthetical
#: on the existing value -- the per-peer field names are the consumer's.
ANSWERED_NO_DELEGATED = "no (delegated offer within cooldown)"

#: never emit `none`"). Matching `_NEXT_MOVE` establishes presence; failing to
#: match establishes NOTHING, because the space of ways to name a next move is
#: open -- so under this phrase-matching predicate every non-match is
#: `NEXT_MOVE_UNRESOLVED`, never `NEXT_MOVE_NONE`. `NEXT_MOVE_NONE` is kept
#: named here because the doc's vocabulary carries it, but no branch in this
#: module currently derives absence affirmatively (see `_peer_row`), so it is
#: presently UNREACHABLE from the whitelist path -- that is correct, not a
#: bug, per the doc's own ruling.
NEXT_MOVE_NONE = "none"
NEXT_MOVE_UNRESOLVED = "unresolved"


def projects_dir_for(repo_root: str, home: Optional[str] = None) -> str:
    base = home if home is not None else os.path.expanduser("~")
    return os.path.join(base, ".claude", "projects", encode_projects_dir_name(repo_root))


def _tail_text(path: str) -> tuple:
    """`(raw_text, readable)` for the last `TAIL_BYTES` of a transcript.

    ONE decode, and no JSON parse of the whole tail. Every question this module
    asks of a transcript -- the clock, the self-id, the completion ceremony --
    is answered by a pattern over this string; only the handful of lines that
    carry assistant prose are parsed as JSON. Parsing all ~15 tails in full was
    most of this module's process time, and it runs on a two-minute poll on a
    box ~50 peers share, so the cost is paid by all of them.

    `readable` is False only when the file itself could not be read -- that is
    `transcript-unreadable`, a different `UNKNOWN` reason from a file that read
    fine and held nothing (`no-records`). Collapsing the two loses the only
    signal separating an IO fault from an empty session.

    The first line of a mid-file seek is normally a fragment; nothing here
    depends on it being whole.
    """
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            handle.seek(max(0, size - TAIL_BYTES))
            raw = handle.read()
    except OSError:
        return "", False
    return raw.decode("utf-8", "replace"), True


def newest_timestamp(raw_text: str) -> Optional[float]:
    """The MAX `timestamp` in the tail as an epoch, or None if none is present.

    NOT the last one. Records are not monotonic in timestamp, so the last line
    is routinely not the latest moment in the file, and reading it reports a
    moving session as stalled. Records that carry no `timestamp` at all
    (`last-prompt`, `ai-title`, `mode`, `permission-mode`) simply contribute no
    match -- they are legitimately unstamped, not unreadable, and counting them
    as failures condemns healthy files.

    The pattern requires an UNESCAPED quote before the key, so a transcript
    quoting a JSON blob inside a message body cannot inject a timestamp.
    """
    newest = None
    for stamp in _TIMESTAMP.findall(raw_text):
        try:
            value = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if newest is None or value > newest:
            newest = value
    return newest


_QUOTED_SPAN = re.compile(r'"[^"\n]*"|\u201c[^\u201d\n]*\u201d|`[^`\n]*`')


def _own_voice(text: str) -> str:
    """Text with relayed speech removed: fenced blocks, `>` blockquote lines,
    and quoted spans. A `_NEXT_MOVE` match on what remains is the speaker's
    own sentence, never a peer's quoted one."""
    kept = []
    in_fence = False
    for line in text.split("\n"):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence or line.lstrip().startswith(">"):
            continue
        kept.append(_QUOTED_SPAN.sub(" ", line))
    return " ".join(" ".join(kept).split())


def _assistant_text(raw_text: str, own_voice: bool = False) -> list:
    said = []
    for line in raw_text.split("\n")[-_ASSISTANT_SCAN_LINES:]:
        if '"assistant"' not in line:
            continue
        try:
            record = json.loads(line)
        except Exception:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        content = (record.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        text = " ".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
        if own_voice:
            text = _own_voice(text)
            if text:
                said.append(text)
        elif text:
            said.append(" ".join(text.split()))
    return said


def _name_from_transcript(raw_text: str, session_id: str) -> Optional[str]:
    for name, ref in _SELF_ID.findall(raw_text):
        if session_id.startswith(ref.lower()):
            return name.lower()
    return None


def _is_out_of_work(raw_text: str) -> bool:
    """Did this session just finish a completion ceremony?

    Structured spellings only (`attributionSkill`, `<command-name>`), within the
    last `_COMPLETION_WINDOW` lines. Bare prose is not evidence: sessions discuss
    these skills constantly, including the one that wrote this file. The window
    is what keeps this "now" rather than "ever" -- a session that wrapped and
    then took new work is not out of work.
    """
    tail = "\n".join(raw_text.split("\n")[-_COMPLETION_WINDOW:])
    return bool(_COMPLETION_ATTRIBUTION.search(tail) or _COMPLETION_COMMAND.search(tail))


def rate_limited(raw_text: str, newest: Optional[float], now: float) -> bool:
    """Is this session's silence a refusal that has not lifted yet?

    True only under BOTH legs, and neither is sufficient alone:

    1. The newest `quotaLimits` object in the tail says `rejected` and its
       `resetsAt` is still in the future. That stamp is the freshness token --
       the suppression expires on its own and nothing has to remember to lift
       it.
    2. That refusal is still the last thing that happened to the session:
       within `RATE_LIMIT_STALENESS_MINUTES` of the content clock. Measured
       need, not caution -- the 2026-09-01 refusals nominally ran to 18:30Z and
       every peer resumed at 16:42Z, so leg 1 alone keeps suppressing a peer
       that got back to work an hour and a half ago.

    Only lines carrying `quotaLimits` are looked at, so this costs a regex over
    the tail and a handful of matches -- never a JSON parse of the tail, the
    cost `_tail_text` exists to avoid on a box the whole fleet shares.

    `newest` is the content clock (`newest_timestamp`); with none there is no
    clock to sit the refusal against and the answer is False -- toward
    reporting, which is where a peer with no clock already goes.
    """
    if newest is None:
        return False
    latest = None
    for line in raw_text.split("\n"):
        if '"quotaLimits"' not in line:
            continue
        resets_at = rejected_resets_at(line)
        stamp = _TIMESTAMP.search(line)
        if resets_at is None or not stamp:
            continue
        try:
            refused_at = datetime.datetime.fromisoformat(
                stamp.group(1).replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        if latest is None or refused_at > latest[0]:
            latest = (refused_at, resets_at)
    if latest is None:
        return False
    refused_at, resets_at = latest
    return resets_at > now and (newest - refused_at) / 60 <= RATE_LIMIT_STALENESS_MINUTES


def group_em_moved(repo_root: str, group_em_session_id: Optional[str]) -> bool:
    """Has the Group-EM moved off the session this report was armed for?

    The watcher watches on the Group-EM's standing, so a Group-EM that has moved
    invalidates the whole tick -- which is why this lives in the oracle rather
    than as a step the agent remembers to run first. Group-EM-holding is
    established by the nomination record (`group_em.nomination.read_authoritative`),
    the same record `group-em-enter` claims and the same one displacement is
    reported against; nothing here re-derives that from a roster.

    POSITIVE EVIDENCE ONLY. True requires a readable record naming a DIFFERENT
    session. No record, an unreadable one, or no `--group-em-session-id` given all
    answer False: absence of a record is not evidence the Group-EM moved, and
    stopping every tick on a missing file would be the same false-tidy failure
    as reporting a live peer dead.
    """
    if not group_em_session_id:
        return False
    try:
        from coordinator_core.group_em import nomination
        record = nomination.read_authoritative(repo_root)
    except Exception:
        return False
    holder = (record or {}).get("session_id")
    return bool(holder) and holder != group_em_session_id


def holder_liveness(repo_root: str, group_em_session_id: Optional[str]) -> Optional[dict]:
    """Is the session this whole tick is armed for actually alive, or a corpse still nominated?

    An ADDITIVE per-report field (C3, DR-408 second finding) -- ours to add, unlike the
    per-peer field names, verdict vocabulary, `push` trigger and `UNADDRESSABLE` disposition
    this module's header assigns to the consumer. It describes OUR input (the holder we were
    armed for), never their output vocabulary, and is carried alongside `group-em-moved`
    rather than folded into it: a moved holder and a dead-but-still-nominated one are different
    facts, and `group_em_moved` already owns the first.

    POSITIVE EVIDENCE ONLY, the same discipline `group_em_moved` keeps: no
    `--group-em-session-id`, an unreadable nomination record, or a record naming a DIFFERENT
    session as holder (that is `group_em_moved`'s story to tell, not this field's) all answer
    `None` -- "not established", never "dead". A live holder must never be reported dead for
    want of data.

    `nomination.is_live` takes the RECORD `nomination.read_authoritative` returns, never a bare
    session id -- passing a string raises `AttributeError: 'str' object has no attribute
    'get'`, silently swallowed by this function's own `except Exception` into the same
    fail-open `None`. The record read here is the SAME one `group_em_moved` reads (one
    `nomination.read_authoritative` call per site, matching this module's own no-second-read
    discipline elsewhere), so this field's verdict is about the exact session the tick rests
    on, never re-derived from `group_em_session_id` alone.
    """
    if not group_em_session_id:
        return None
    try:
        from coordinator_core.group_em import nomination
        record = nomination.read_authoritative(repo_root)
    except Exception:
        return None
    if not record:
        return None
    holder = record.get("session_id")
    if not holder or holder != group_em_session_id:
        return None
    try:
        result = nomination.is_live(record)
    except Exception:
        return None
    # `live` IS TRI-STATE, and the False arm is the narrow one: True (registry
    # row, pid confirmed), False (positive evidence the process is gone), None
    # (we looked and could not establish it). Only `pid_not_running` is evidence
    # of death. `no_registry_record` is REGISTRY ABSENCE, which is box-scoped --
    # `nomination`'s own docstring calls it "absence of registry evidence, not
    # evidence of absence, on a fleet that is multi-machine", and `claim`
    # REFUSES to supersede on it. Collapsing the two into one boolean reports a
    # Group EM alive on another machine, or one whose messaging gate is off, as
    # dead: the exact failure AC7 forbids and this function's own docstring
    # promises against. Found by the criterion-only reader at close-out, after
    # the falsifier had already gone green on a `live: False` that was itself
    # wrong.
    if result.live:
        return {"live": True, "reason": result.live_reason}
    if result.live_reason == "pid_not_running":
        return {"live": False, "reason": result.live_reason}
    return {"live": None, "reason": result.live_reason}


def _read_group_em_log(repo_root: str, group_em_session_id: Optional[str]) -> tuple:
    if not group_em_session_id:
        return [], True
    try:
        from coordinator_core.group_em import send_pass
        return send_pass.read_send_log(repo_root, group_em_session_id), True
    except Exception:
        return [], False


def _group_em_answer(log: list, group_em_session_id: Optional[str], peer_session_id: str,
                  now: float) -> tuple:
    """`(answered_by_group_em, within_cooldown)` from the Group-EM's own offer log.

    Suppression rides the report so the watcher never has to remember who it
    nudged across a wake. Reads the SAME log and SAME key `send_pass` arms on
    every offer -- never a second mechanism and never an operator-maintained
    mute list. A Group-EM we were not given cannot have answered anybody.

    ATTRIBUTED ROWS ARE EXCLUDED FROM `stamps` (C3b). `answered-by-group-em`
    means what its own docstring-adjacent field name says: answered by the
    Group EM itself. C1's delegated write carries `offered_by` -- the
    nudger's session id, never the holder's -- on rows written under the
    holder's key. Counting one of those toward `stamps` would report a
    poller's nudge under a field name that says the Group EM did it, the
    foreign-attribution defect this chunk closes (DR-372/DR-374's retired
    review-trail guard existed for the same reason). Suppression itself
    (`within`, via `_cooldown_remaining`) is untouched -- it keys on
    `offer_key` alone and never reads attribution, so C1 writing under the
    holder's key already widens suppression for free; this function adds no
    code on that side.
    """
    if not group_em_session_id:
        return None, False
    try:
        from coordinator_core.group_em import send_pass
        key = send_pass.offer_key(group_em_session_id, peer_session_id)
        within = send_pass._cooldown_remaining(
            log, key, now, send_pass.DEFAULT_COOLDOWN_SECONDS
        ) > 0
        stamps = [
            record.get("offered_at") for record in log
            if record.get("offer_key") == key
            and isinstance(record.get("offered_at"), (int, float))
            and record.get("offered_by") is None
        ]
    except Exception:
        return None, False
    if not stamps:
        return None, within
    latest = datetime.datetime.fromtimestamp(max(stamps), datetime.timezone.utc)
    return latest.strftime("%Y-%m-%dT%H:%M:%SZ"), within


def _verdict(age_minutes: Optional[float], in_registry: Optional[bool],
             out_of_work: bool, clock_reason: Optional[str] = None,
             observed_exit: bool = False, refused: bool = False) -> tuple:
    """`(verdict, reason)` from the content clock, registry presence and ceremony.

    `observed_exit` is the PRIMARY leg and short-circuits everything: the
    harness saw the session end, which beats any inference this module can make.
    `in_registry` is None when the registry could not be read; `age_minutes` is
    None when no record in the tail carried a timestamp. Liveness only changes
    the answer at or above the threshold: below it, a peer the registry has not
    caught up with is simply between turns, and calling it dead on a fresh clock
    would be absurd. At or above it, a peer the registry does not list has
    exited -- the second half of the conjunction, the first being that the
    transcript lives under this repo's project directory at all. A peer whose
    liveness could not be established is `UNKNOWN` with reason
    `liveness-unresolved`, never `EXITED`. Reasons are keys from
    `UNKNOWN_REASONS`, never sentences, and only `UNKNOWN` carries one.
    """
    if observed_exit:
        return VERDICT_EXITED, None
    if age_minutes is None:
        return VERDICT_UNKNOWN, clock_reason or REASON_CLOCK_UNPARSEABLE
    if age_minutes < FLOOR_MINUTES:
        return VERDICT_BETWEEN_TURNS, None
    if out_of_work:
        return VERDICT_OUT_OF_WORK, None
    if age_minutes < THRESHOLD_MINUTES:
        return VERDICT_WATCH, None
    if in_registry is None:
        return VERDICT_UNKNOWN, REASON_LIVENESS_UNRESOLVED
    if not in_registry:
        return VERDICT_EXITED, None
    # LAST, and only over `ESCALATE`. A refusal explains a stopped clock; it
    # never explains a missing process, so `EXITED` above still wins -- a
    # refused peer whose registry row is gone is a corpse, not a waiting one.
    if refused:
        return VERDICT_UNKNOWN, REASON_RATE_LIMITED
    return VERDICT_ESCALATE, None


def _nudge_shape(verdict: str, addressable: bool, within_cooldown: bool,
                 named_move: Optional[str], named_reason: bool,
                 registry_absent: bool = False) -> str:
    """Which of the two nudge sentences the watcher sends, or neither.

    `push` is the narrow case: an affirmatively named next move AND no named
    reason for stopping. A gate is a considered refusal with a reason;
    hesitation is the absence of one, and pushing a gate is the one harm in
    this role that does not undo -- so absent either condition the shape is the
    question. `hold` covers suppression, a gate-shaped stop, and an escalation
    with no address; `assign` belongs to `OUT-OF-WORK` alone and is addressed
    to the Group-EM, not the peer.

    `registry_absent` is an explicit, defensive guard (C11): a peer the
    registry read successfully and does not list must never be pushed, even
    though today's verdict ordering makes ESCALATE+absent unreachable (absent
    at or above threshold already resolves to EXITED in `_verdict`). Pushing a
    session that does not exist is a wrong action taken confidently, the harm
    this role must never risk, so the guard does not lean on that invariant
    holding forever.
    """
    if registry_absent:
        return SHAPE_HOLD
    if verdict == VERDICT_OUT_OF_WORK:
        return SHAPE_ASSIGN
    if verdict != VERDICT_ESCALATE:
        return SHAPE_HOLD
    if within_cooldown or not addressable or named_reason:
        return SHAPE_HOLD
    return SHAPE_PUSH if named_move else SHAPE_ASK


def _last_record_iso(raw_text: str) -> Optional[str]:
    newest = newest_timestamp(raw_text)
    if newest is None:
        return None
    return datetime.datetime.fromtimestamp(
        newest, datetime.timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")


def _divergence(age_minutes: Optional[float], mtime_age_minutes: Optional[float]) -> tuple:
    if age_minutes is None or mtime_age_minutes is None:
        return DIVERGENCE_NONE, None
    gap = abs(mtime_age_minutes - age_minutes)
    if gap <= DIVERGENCE_MINUTES:
        return DIVERGENCE_NONE, round(gap, 1)
    return DIVERGENCE_UNKNOWN, round(gap, 1)


def _peer_row(path: str, session_id: str, now: float, names: Optional[dict],
              group_em_log: list, group_em_session_id: Optional[str],
              observed_exits: frozenset = frozenset(),
              suppression_available: bool = True) -> dict:
    try:
        mtime_age = (now - os.path.getmtime(path)) / 60
    except OSError:
        mtime_age = None

    raw_text, readable = _tail_text(path)
    newest = newest_timestamp(raw_text)
    age = None if newest is None else (now - newest) / 60
    clock_reason = None
    if age is None:
        clock_reason = (
            REASON_TRANSCRIPT_UNREADABLE if not readable
            else REASON_NO_RECORDS if not raw_text.strip()
            else REASON_CLOCK_UNPARSEABLE
        )

    in_registry = (session_id in names) if names is not None else None
    name = (names or {}).get(session_id) or _name_from_transcript(raw_text, session_id)
    out_of_work = age is not None and age >= FLOOR_MINUTES and _is_out_of_work(raw_text)
    observed_exit = bool(
        observed_exits and (session_id in observed_exits or (name and name in observed_exits))
    )
    verdict, reason = _verdict(age, in_registry, out_of_work, clock_reason, observed_exit,
                               rate_limited(raw_text, newest, now))

    # C11: registry absence in the WATCH band. `_verdict`'s ordering never
    # reaches the registry branches below FLOOR..THRESHOLD, by design (the
    # docstring's guard is correct there -- a peer thirty seconds into a turn
    # the registry has not caught up with is between turns, not dead). But
    # `in_registry` is already computed above, so the fact that this WATCH row
    # is absent from a SUCCESSFULLY-read registry (`in_registry is False`,
    # never `None` -- an unreadable registry stays unknown) is in hand and
    # must not be silently dropped: the row states it, and the peer stops
    # inflating the `peers` count a crown routes on. Scoped to VERDICT_WATCH
    # only -- between-turns keeps the docstring's floor guard untouched, and
    # every other verdict either already resolves liveness itself (EXITED,
    # ESCALATE) or is out of this chunk's remit (OUT-OF-WORK).
    registry_absent = verdict == VERDICT_WATCH and in_registry is False

    said = _assistant_text(raw_text)
    last_said = said[-1][:LAST_SAID_CHARS] if said else None
    own_said = _assistant_text(raw_text, own_voice=True)
    named_move = next((line for line in reversed(own_said) if _NEXT_MOVE.search(line)), None)
    has_named_reason = any(named_reason(line) for line in said[-3:])
    answered, within_cooldown = _group_em_answer(group_em_log, group_em_session_id, session_id, now)
    if verdict == VERDICT_ESCALATE and not suppression_available:
        # Downgrade toward REPORTING. Nudging here would re-nudge whoever the
        # Group-EM already answered, which is the failure the offer log prevents.
        verdict, reason = VERDICT_UNKNOWN, REASON_SUPPRESSION_UNAVAILABLE
    shape = _nudge_shape(verdict, bool(name), within_cooldown, named_move, has_named_reason,
                        registry_absent)
    divergence, divergence_minutes = _divergence(age, mtime_age)
    exited = verdict == VERDICT_EXITED

    return {
        "session": session_id,
        "verdict": verdict,
        "reason": reason,
        "content-age": None if age is None else round(age, 1),
        "mtime-age": None if mtime_age is None else round(mtime_age, 1),
        # C11: absent from a SUCCESSFULLY-read registry, in the WATCH band
        # only (see `registry_absent` above). "absent" or None -- never a
        # confidence claim, matching every other closed-vocabulary field on
        # this row. This peer is excluded from `counts.peers` in
        # `build_report`, and `_nudge_shape` above already refused it a push.
        "registry": "absent" if registry_absent else None,
        "divergence": divergence,
        "divergence-minutes": divergence_minutes,
        "exited-since": _last_record_iso(raw_text) if exited else None,
        "answered-by-group-em": answered or (
            ANSWERED_NO_DELEGATED if within_cooldown else "no"),
        "nudge-shape": shape,
        "address": ("%s [%s]" % (name, session_id[:8])) if name else UNADDRESSABLE,
        "last-said": None if exited else last_said,
        # `exited` peers carry no nudge content at all (see `last-said` above)
        # -- not applicable, never computed, so this stays `None`/null rather
        # than picking a vocabulary value nobody reads. For a LIVE row the
        # predicate is a phrase whitelist: a match affirmatively establishes
        # `named_move`, but a non-match establishes nothing about the open
        # space of ways a session could have named its move, so it renders
        # `NEXT_MOVE_UNRESOLVED`, never `NEXT_MOVE_NONE` (coordinator-content-repo
        # bc5b1ba18).
        "named-next-move": (
            None if exited
            else named_move[:LAST_SAID_CHARS] if named_move
            else NEXT_MOVE_UNRESOLVED
        ),
        "report-to-group-em": verdict in (VERDICT_ESCALATE, VERDICT_OUT_OF_WORK) and not name,
    }


def _transcript_path(agent: dict, directory: str, projects_dir: Optional[str]) -> str:
    """A rostered peer's transcript: its own cwd's project dir, else `directory`."""
    session_id = agent["sessionId"]
    fallback = os.path.join(directory, "%s.jsonl" % session_id)
    cwd = agent.get("cwd")
    if projects_dir or not cwd:
        return fallback
    own = read_pass._transcript_path_for(session_id, cwd)
    return own if os.path.exists(own) or not os.path.exists(fallback) else fallback


def build_report(
    repo_root: str,
    group_em_session_id: Optional[str] = None,
    caller_session_id: Optional[str] = None,
    peer: Optional[str] = None,
    now: Optional[float] = None,
    projects_dir: Optional[str] = None,
    names: Optional[dict] = None,
    registry_read: bool = True,
    agents: Optional[list] = None,
    observed_exits: Optional[frozenset] = None,
) -> dict:
    """The fleet report. Peers are the live roster (`read_pass.live_peers`), never a glob.

    `agents`/`names` inject a roster; with neither, `registry_read=False` yields no
    peers. A failed live read raises, so the CLI exits non-zero with no report.
    """
    now = time.time() if now is None else now
    directory = projects_dir or projects_dir_for(repo_root)
    moved = group_em_moved(repo_root, group_em_session_id)
    # The roster is the enumeration AND the liveness map: `agents` (live
    # `read_pass.live_peers` rows) wins, else `names` (sid -> name) is the
    # injected roster. A failed live read raises -- no report, never a quiet one.
    if agents is None and names is not None:
        agents = [{"sessionId": sid, "name": name, "cwd": None} for sid, name in names.items()]
    elif agents is None and registry_read and not moved:
        agents = read_pass.live_peers(repo_root)
    if agents is not None and names is None:
        names = {a["sessionId"]: a.get("name") for a in agents}

    holder_live = holder_liveness(repo_root, group_em_session_id)
    observed_exits = frozenset(observed_exits or ())
    excluded = {sid.lower() for sid in (group_em_session_id, caller_session_id) if sid}
    group_em_log, suppression_available = _read_group_em_log(repo_root, group_em_session_id)
    rows = []
    # GROUP-EM-MOVED short-circuits the roster entirely. The rows would describe a
    # fleet this watcher no longer has standing over, and a row that is present
    # is a row something acts on. Still exit 0: a void tick, stated, is a whole
    # report.
    for agent in ([] if moved else sorted(agents or (), key=lambda a: a["sessionId"])):
        session_id = agent["sessionId"]
        if any(session_id.lower().startswith(sid) for sid in excluded):
            continue
        if peer and not session_id.startswith(peer):
            continue
        rows.append(_peer_row(
            _transcript_path(agent, directory, projects_dir), session_id, now, names,
            group_em_log, group_em_session_id, observed_exits, suppression_available))

    rows.sort(key=lambda row: -(row["content-age"] if row["content-age"] is not None else 1e9))

    def count(verdict) -> int:
        return sum(1 for row in rows if row["verdict"] == verdict)

    return {
        "repo-root": repo_root,
        "projects-dir": directory,
        "group-em-session-id": group_em_session_id,
        "registry-available": names is not None,
        "floor-minutes": FLOOR_MINUTES,
        "threshold-minutes": THRESHOLD_MINUTES,
        # GROUP-EM-MOVED is the REPORT'S state, not a peer's: it says this whole
        # tick is void because the standing the watcher watches on is gone. It
        # is a verdict in the consumer's closed table, carried here as the
        # top-level `verdict` so the watcher never has to look for it in rows.
        "verdict": VERDICT_GROUP_EM_MOVED if moved else None,
        "group-em-moved": moved,
        "holder-liveness": holder_live,
        # THE "INSTEAD OF" CLAUSE, and the reason `holder_live` is read rather
        # than merely computed. The defect was never that suppression decayed --
        # it is that it decayed SILENTLY, with a stale `answered-by-group-em`
        # stamp still reading like a Group EM that had just answered. This flag
        # is what makes the decay speak. Report-level and additive, the same
        # ownership as `holder-liveness`: it describes OUR input, never the
        # consumer's per-peer field names or verdict vocabulary, which this
        # module's header assigns to them and which are untouched here.
        # True ONLY on confirmed death (`live is False`); an unresolved holder
        # (`None`) is not evidence and must not raise this.
        "suppression-basis-unreliable": bool(
            holder_live is not None and holder_live.get("live") is False
        ),
        "peers": rows,
        "counts": {
            "peers": sum(
                1 for row in rows
                if row["registry"] != "absent" and row["verdict"] != VERDICT_EXITED
            ),
            "escalate": count(VERDICT_ESCALATE),
            "out-of-work": count(VERDICT_OUT_OF_WORK),
            "unknown": count(VERDICT_UNKNOWN),
            "exited": count(VERDICT_EXITED),
            "live": sum(
                1 for row in rows
                if row["registry"] != "absent" and row["verdict"] != VERDICT_EXITED
            ),
            # P103-C4: `peers` still merges two distinct populations that a
            # crown routing on a single number cannot tell apart -- a
            # shrinking fleet (fewer `actionable`) reads identically to a
            # narrowing filter (more `quiet`). Every row still in `peers`
            # (`registry != "absent"`, `verdict != EXITED`, per Item 63) falls
            # into EXACTLY ONE of: `quiet` (BETWEEN-TURNS/WATCH -- nothing to
            # act on) or `actionable` (ESCALATE/OUT-OF-WORK/UNKNOWN -- the
            # Group-EM has a decision to make). `escalate`/`out-of-work`/
            # `unknown` above already name the actionable split further; this
            # is the missing name for the quiet half, so `quiet + actionable
            # == peers == live` holds and nothing is merged without a name.
            # `summary_line`'s field set stays untouched for the same reason
            # `live` did: it is DoE-owned fixed-form, additive fields land on
            # this dict only.
            "quiet": sum(
                1 for row in rows
                if row["registry"] != "absent"
                and row["verdict"] in (VERDICT_BETWEEN_TURNS, VERDICT_WATCH)
            ),
            "actionable": sum(
                1 for row in rows
                if row["registry"] != "absent"
                and row["verdict"] in (VERDICT_ESCALATE, VERDICT_OUT_OF_WORK, VERDICT_UNKNOWN)
            ),
        },
        # THE STRUCK INSTANT, in the return DICT only -- never on `summary_line`
        # (staff-eng finding 3: `summary_line` is DoE-owned contract, spelled
        # verbatim at `fleet-watch-idle-report-contract.md:223`; moving what
        # renders there is C9-gated, not this chunk's to make). `now` is the
        # SAME clock every row's age was computed against this call, so this is
        # the instant the `counts` block above was struck, never a re-read.
        # Spelled `as_of`, not `taken_at` -- the falsifier's `_WHEN_TOKEN` does
        # not match `taken_at` (staff-eng finding 2).
        # Was a literal copy of
        # the fromtimestamp/strftime expression; now the shared seam.
        "as_of": watch_heartbeat.iso_instant(now),
    }


def summary_line(report: dict) -> str:
    """The last line, and the only one the watcher must read to know it has a
    whole report. The thresholds ride on it so a report pasted into the Group-EM's
    context explains its own judgements without a second lookup.

    SUPERSEDED (coordinator-content-repo bc5b1ba18,
    `fleet-watch-idle-report-contract.md` "Every field on this line is
    fixed-form"): this line used to argue `exited=` was our own additive
    field and that rendering it through `render_struck_count`'s parenthetical
    population gloss was therefore fine. Their amended contract spells
    `exited=` in the fixed-form string itself and in its own EXITED section --
    it is THEIR field, not ours, so it renders as a bare int like every other
    counter here: no prose, no parenthetical gloss, no second token
    (`counts_struck_at=`) beside `as_of`. Field order and the trailing
    `as_of=<iso>` (re-derived from `report["as_of"]`, the same instant
    `counts` was struck against, never a second clock) are exactly their
    format string; `GROUP-EM-MOVED` still lands before it so `as_of` stays
    the last thing on the line.
    """
    counts = report["counts"]
    return (
        "peers=%d escalate=%d out-of-work=%d exited=%d unknown=%d "
        "floor=%.0fm threshold=%.0fm group-em=%s%s as_of=%s" % (
            counts["peers"], counts["escalate"], counts["out-of-work"],
            counts["exited"], counts["unknown"],
            report["floor-minutes"], report["threshold-minutes"],
            report["group-em-session-id"] or "unset",
            " GROUP-EM-MOVED" if report["group-em-moved"] else "",
            report["as_of"],
        )
    )


def _render_row(row: dict) -> list:
    divergence = row["divergence"]
    if divergence != DIVERGENCE_NONE and row["divergence-minutes"] is not None:
        divergence = "%s(%.0fm)" % (divergence, row["divergence-minutes"])
    # Human-facing label only, C5: `row["verdict"]` (the wire value, unchanged
    # -- see VERDICT_WATCH's own docstring) reads as a role to a human unless
    # it is disambiguated where a human actually reads it. A peer EM read a
    # rendered `watch` row as "this peer is running the watch" and filed a
    # false bug report on it. `VERDICT_WATCH` alone is annotated; every other
    # verdict word already reads as what it means (`ESCALATE`, `EXITED`,
    # `UNKNOWN`, `OUT-OF-WORK`, `between-turns`).
    verdict_label = (
        row["verdict"] + " (idle-age band, not a role)"
        if row["verdict"] == VERDICT_WATCH else row["verdict"]
    )
    lines = ["  %-8s %-30s content=%s mtime=%s divergence=%s" % (
        row["session"][:8], verdict_label,
        "n/a" if row["content-age"] is None else "%.1fm" % row["content-age"],
        "n/a" if row["mtime-age"] is None else "%.1fm" % row["mtime-age"],
        divergence,
    )]
    if row["reason"]:
        lines.append("      reason: %s" % row["reason"])
    if row["exited-since"]:
        lines.append("      EXITED since %s" % row["exited-since"])
    if row["registry"] == "absent":
        lines.append("      registry: absent (excluded from peers count)")
    if row["verdict"] in (VERDICT_BETWEEN_TURNS, VERDICT_WATCH):
        return lines
    lines.append("      address: %s" % row["address"])
    lines.append("      answered-by-group-em: %s" % row["answered-by-group-em"])
    lines.append("      nudge-shape: %s" % row["nudge-shape"])
    if row["report-to-group-em"]:
        lines.append("      report-to-group-em: true")
    if row["verdict"] != VERDICT_EXITED:
        lines.append("      last-said: %s" % (row["last-said"] or "none"))
        lines.append("      named-next-move: %s" % (row["named-next-move"] or "none"))
    return lines


def render(report: dict, peer: Optional[str] = None) -> str:
    lines = []
    if report["group-em-moved"]:
        lines.append(
            "%s: %s no longer holds the Group-EM for %s. This tick is void -- stop and "
            "tell the Group EM." % (VERDICT_GROUP_EM_MOVED, report["group-em-session-id"],
                                    report["repo-root"]))
    if report.get("suppression-basis-unreliable"):
        holder = report.get("holder-liveness") or {}
        lines.append(
            "HOLDER-NOT-LIVE: %s is nominated for %s but its process is confirmed gone (%s). "
            "Every `answered-by-group-em` stamp below comes from that session's frozen log and "
            "ages out with nothing arming new ones -- suppression here is decaying, not holding. "
            "This is reported, never inferred: an unresolved holder does not raise this line."
            % (report.get("group-em-session-id"), report.get("repo-root"),
               holder.get("reason")))
    if peer and not report["peers"]:
        lines.append("no live transcript for %s" % peer)
    for row in report["peers"]:
        if row["verdict"] == VERDICT_BETWEEN_TURNS and not peer:
            continue
        lines.extend(_render_row(row))
    lines.append(summary_line(report))
    return "\n".join(lines)


def _cli(argv: Optional[list] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m coordinator_core.group_em.idle_report",
        description="The fleet-watch oracle: every peer, its idle age, its liveness, its "
                    "verdict, and the nudge context for any peer that has stopped.",
    )
    parser.add_argument(
        "--repo-root", required=True,
        help="Repository root whose fleet to report. Taken as an argument, never derived "
             "from cwd -- this runs under a harness tool whose working directory is not ours.")
    parser.add_argument(
        "--group-em-session-id",
        dest="group_em_session_id", default=None,
        help="The Group-EM's session id -- never the watcher's. Excluded from its own "
             "roster, and the owner of the offer log that decides a peer is already "
             "answered.")
    # `--crown-session-id` is the pre-2026-09-01 spelling, retained as an
    # accepted-but-unadvertised alias (DR-084's `_DEPRECATED_ALIASES` shape).
    # It is NOT cosmetic back-compat: coordinator-content-repo's fleet-watch agent definition
    # and group-em skill both instruct agents to pass the old spelling, argparse
    # hard-errors on an unknown flag, and those agents are dispatched and running.
    # Dropping it strands every live watcher the moment this lands. Retire it once
    # the sibling's text has moved -- see the memo
    # cross-repo/archive/...-crown-nomenclature-retired.md. `help=argparse.SUPPRESS`
    # keeps it out of --help so the canonical spelling is the only one advertised.
    parser.add_argument(
        "--crown-session-id",
        dest="group_em_session_id", default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        "--caller-session-id", default=None,
        help="Session running this poll, when a teammate holds the watch instead of the "
             "Group-EM. Also excluded from the roster.")
    parser.add_argument(
        "--peer", default=None,
        help="One session id (any prefix), for re-running a peer after a nudge to see "
             "whether the state moved.")
    parser.add_argument(
        "--json", action="store_true",
        help="Emit the same facts as a machine-readable object, for the Monitor and tests.")
    parser.add_argument(
        "--record-offer", dest="record_offer", action="append", default=None,
        metavar="PEER-SESSION-ID",
        help="Record an offer to this peer, under the Group-EM's key, attributed to "
             "--caller-session-id, before the report is built -- repeatable, one process "
             "for N peers. Recorded first so the SAME invocation's report reads the peers "
             "just recorded as suppressed, which is what prevents a double-nudge inside one "
             "tick. Requires BOTH --group-em-session-id and --caller-session-id: an "
             "unattributed row would be indistinguishable from one the Group-EM wrote itself.")
    args = parser.parse_args(argv)

    if args.record_offer and (not args.group_em_session_id or not args.caller_session_id):
        import sys as _sys

        print(
            "group-em-idle-report: --record-offer requires both --group-em-session-id and "
            "--caller-session-id", file=_sys.stderr)
        return 2

    try:
        args.repo_root = repo_root_arg.resolve_repo_root_arg(args.repo_root)
    except repo_root_arg.RepoRootArgError as exc:
        import sys as _sys

        print(f"group-em-idle-report: {exc}", file=_sys.stderr)
        return 2

    try:
        if args.record_offer:
            from coordinator_core.group_em import send_pass

            # A DISCARDED RETURN IS SUPPRESSION SILENTLY OFF -- the exact
            # failure this arm exists to prevent. `record_offers` reports
            # failure by RETURNING the peer ids it did not record (a malformed
            # id, or an OSError on the append), never by raising; dropping that
            # value means a batch that recorded NOTHING exits 0 with a
            # normal-looking report and no cooldown armed, and the next tick
            # re-nudges every one of them. Found by the criterion-only reader.
            unrecorded = send_pass.record_offers(
                args.repo_root, args.group_em_session_id, args.record_offer,
                args.caller_session_id,
            )
            if unrecorded:
                print(
                    "record-offer: FAILED to record %d of %d peer(s): %s"
                    % (len(unrecorded), len(args.record_offer), ", ".join(sorted(unrecorded))),
                    file=sys.stderr,
                )
                return 2
        report = build_report(
            args.repo_root,
            group_em_session_id=args.group_em_session_id,
            caller_session_id=args.caller_session_id,
            peer=args.peer,
        )
        rendered = json.dumps(report, indent=2, sort_keys=True) if args.json \
            else render(report, peer=args.peer)
    except Exception as exc:  # pragma: no cover - defensive, exercised by the exit contract
        import sys
        print("idle_report failed: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return 2
    print(rendered)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via _cli in tests
    raise SystemExit(_cli())
