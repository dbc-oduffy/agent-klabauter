"""Mechanical derivation of the kill-ledger's population — the artifact that
discharges *"did we get them all"* for a revival roadmap.

`state/kill-ledger.md` is prose with a stable heading shape (`## K-NNN — <what>`)
and a stable field vocabulary (`**Status:**`, `**Date`, `**Cost`, `**Breaks`,
`**What would have to be true...**`). A roadmap built by hand-transcribing that
file inherits whatever the transcriber's eye skipped. This module parses every
`## K-` heading, joins each entry against three live sources of truth — the op
registry (`live_registry_op_names`), `op_budget_suspension.SUSPENDED_OPS`, and
on-disk module presence — and refuses to emit an inventory in which any entry is
left UNCLASSIFIED.

Negative spec — what this module does NOT do:

- It does not decide dispositions. Verdicts (KEEP/MERGE/DEFER/DROP/MOVE) are a
  roadmap-planning judgment written into `reconciliation.md` by hand; this module
  supplies the population those verdicts must balance against, and nothing else.
- It does not measure anything. Every cost figure it surfaces is quoted from the
  ledger entry that recorded it, wall clock and all. Producing process-time
  baselines is `occupancy_scan.py`'s job, not this module's.
- It is not an op and must never be registered as one. It reads the whole ledger
  and imports both op packages eagerly; that is a dev-time cost, deliberately
  outside the 500ms brightline, which governs dispatched ops.
- It does not write to `state/`. Callers redirect stdout to wherever the
  inventory belongs, so a regeneration is diffable rather than silent.

Population vocabulary, derived not asserted:

- ``LANDED``     — a cut that reached disk. Status names a landing/removal and
                   the named op (if any) is absent from the live registry.
- ``CANDIDATE``  — nominated, never convicted. Status carries ``CANDIDATE`` and
                   the named op is still live.
- ``CONVICTED``  — convicted, cut not yet landed. The op is expected to still be
                   live; that is the state the entry describes, not a
                   disagreement with it. An op already gone while its entry
                   still reads CONVICTED is NOT quietly promoted to LANDED —
                   that would infer a population from liveness. It is
                   CONTESTED, like every other unstated fact.
- ``NON_CUT``    — proposed-and-blocked, closed-superseded, acquitted, or a
                   relocation.
- ``CUT_ELSEWHERE`` — the cut landed in another plane (the ledger entry says so
                   in as many words) while this repo's own registration survives
                   by design. Liveness here is the stated outcome, so it is not
                   contested; the note carries the cross-plane fact forward.
- ``REBUILT``    — the cut landed, and the requirement was later answered by a
                   from-scratch rebuild the entry records. The op is live again
                   on purpose. The entry's cost figures belong to the dead
                   predecessor and must not be quoted against the rebuild.
- ``WITHDRAWN``  — the NOMINATION was wrong and the op stays, unchanged. Nothing
                   was cut and nothing was rebuilt, so neither LANDED nor
                   REBUILT describes it: there is no dead predecessor and no
                   replacement. Distinct from NON_CUT, which records a cut
                   proposed and blocked, or superseded, or an acquittal on the
                   merits of the code — a withdrawal says the entry should not
                   have been opened.
                   K-040 is the worked case: `records.history` was nominated on
                   an unestablished requirement leg, and a consumer census that
                   read only this repo could not see the cross-repo caller that
                   established it. The op is live and must be — liveness is the
                   stated outcome, so it is not contested; an op ABSENT under a
                   withdrawn entry is, because something cut it anyway.
                   Expect this population to recur: a census blind to
                   cross-repo callers will keep nominating ops that have them.
- ``CONTESTED``  — the ledger's status and the live registry disagree. Never
                   silently resolved: a CONTESTED row is a defect report about
                   the ledger, surfaced by name.

A status vocabulary the rules cannot place is itself a defect — but it is the
*classifier's*, not the ledger's, and it drowns the real disagreements in noise.
Every disposition the ledger actually writes is placed by a named rule above.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from coordinator_core.op_census.cross_repo_consumers import ConsumerHit, scan_cross_repo_consumers
from coordinator_core.session.machinery_paths import kill_ledger_path

REPO_ROOT = Path(__file__).resolve().parents[2]
#: Sourced from `machinery_paths.kill_ledger_path`, the single owner of the
#: machinery root's layout, rather than rebuilt here. C7 moved the ledger out
#: of `state/` (moved, not killed — PM Adjudication 4) and this constant kept
#: the retired spelling, so every reader through it raised FileNotFoundError
#: against a path nothing has written since.
KILL_LEDGER = Path(kill_ledger_path(str(REPO_ROOT)))

#: Populations where "nothing needs this" is still an open assertion — the
#: only ones a memo hit is joined against. A terminal population (LANDED,
#: NON_CUT, CUT_ELSEWHERE, REBUILT, WITHDRAWN) restates or contradicts a
#: decision already recorded; scanning it is noise, not evidence.
NOMINATION_SHAPED_POPULATIONS = frozenset({"CANDIDATE", "CONVICTED"})

_ENTRY_SPLIT = re.compile(r"^## (?=K-\d)", re.M)
_HEADING = re.compile(r"^K-(\d+)\s*[—-]\s*(.*)$")
#: A range heading covers several K-ids that share one disposition, e.g.
#: `K-103..K-115 — the 200ms sweep`. Kept a distinct pattern rather than folding
#: into `_HEADING` so the single-id path stays byte-identical.
_RANGE_HEADING = re.compile(r"^K-(\d+)\.\.K-(\d+)\s*[—-]\s*(.*)$")
#: Attributes an op to its own K-id inside a range heading's per-op table —
#: `| K-103 | \`write_surface.emit_manifest\` | ...`. Best-effort: a row that
#: doesn't match this shape leaves that id's `op_name` as None rather than
#: guessing.
_RANGE_ROW_OP = re.compile(r"^\|\s*K-(\d+)\s*\|\s*`([a-z][a-z0-9_.]*)`\s*\|", re.M)

#: An op name in a heading or a `**What:**` line is written as `` `dotted.name` ``.
#: Anchored to the ledger's own convention: lowercase, dot-separated, no spaces.
_OP_NAME = re.compile(r"`([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+)`")

#: Registered ops whose names are a single bare word, no dot — `ping` is the only
#: one in the ledger, and it would be invisible to `_OP_NAME` above.
_BARE_OP_NAME = re.compile(r"^`([a-z][a-z0-9_]*)`$")

#: Heading-level op-KEY extraction for the Fate accessor (`fate_entries` /
#: `FateEntry`) — a distinct concern from `_OP_NAME`/`_BARE_OP_NAME` above, which
#: pick the SINGLE op a K-entry is "about" for `classify()`. A heading can name
#: several op keys (a multi-key cut), and the Fate line is a claim about ALL of
#: them, so this extraction returns every key, not one.
#:
#: Reconciled from the two pre-existing regexes rather than merged with
#: `_OP_NAME`: this one is deliberately narrower — no digits — matching
#: `test_kill_ledger_fate_is_current.py`'s original `_OP_KEY`, which is the
#: regression oracle this module must not silently loosen. `_OP_NAME` allows
#: `[a-z0-9_]` (digits) because some `**What:**`-field ops carry them; the
#: heading-only Fate check never needed that width and widening it here would
#: change which ops the existing test asserts over — the exact silent-merge
#: risk this module's own docstring warns against.
_OP_KEY = re.compile(r"`([a-z_]+(?:\.[a-z_]+)+)`")

#: Bare (undotted) op keys that headings name without a dot. Kept explicit
#: rather than pattern-matched, same rationale as `test_kill_ledger_fate_is_
#: current.py`'s original `_BARE_KEYS`: a bare lowercase word in backticks is
#: far more often a function or a field than an op. Keyed by `K-<n>` (the
#: `LedgerEntry.key` a range entry is expanded to), not by the range heading.
_BARE_KEYS = {"K-037": ["ping"]}

#: One `**Fate (YYYY-MM-DD):** <VALUE>` line per entry body, matched per-line
#: (not MULTILINE `re.search`, to mirror the test's original line-by-line scan
#: exactly — a body with more than one matching line is a ledger defect the
#: caller should see as `len(fate_values) != 1`, not one this regex resolves).
_FATE = re.compile(r"^- \*\*Fate \(\d{4}-\d{2}-\d{2}\):\*\* (LIVE|DEAD|OPEN|NOT-AN-OP|MIXED)\b")


class LedgerAbsent(FileNotFoundError):
    """Raised by `fate_entries()` when the ledger file does not exist on disk.

    A distinguishable result, not an empty list — the published mirror ships
    `coordinator_core/` without agent-klabauter's `state/` corpus (see this module's own
    docstring), so a non-test caller (`op_census.breaches`, C2) that cannot use
    `pytest.skip` must be able to tell "no corpus here" apart from "corpus read,
    zero findings". Rendering absence as `[]` would turn a published mirror into
    a silent all-clear — exactly the failure this module's CONTESTED population
    exists to refuse elsewhere.
    """


@dataclass
class FateEntry:
    """One `## K-` entry's heading-level op keys and its `Fate:` line(s) —
    the ~15-line question `test_kill_ledger_fate_is_current.py` asked
    privately, now answered once for every caller. Deliberately narrower than
    `LedgerEntry`: no `classify()` fields, so building this list never touches
    `_live_op_names()` or the eager op-package import that guards."""

    key: str
    title: str
    op_keys: List[str]
    fate_values: List[str]

_LANDED_MARKERS = (
    "landed",
    "removed",
    "deleted",
    "killed",
    "relocated",
    # A gravestone is a cut that landed with nothing replacing it — the
    # requirement retired, not deferred. It reads as LANDED here because that is
    # what it is on the registry: the op is gone and stays gone. Absent from this
    # tuple the status matched no rule at all and K-059 fell to CONTESTED, which
    # is this module's own stated defect ("a status vocabulary the rules cannot
    # place is the classifier's, not the ledger's") reported against the ledger.
    "gravestone",
    # `CUT.` records a landing the same way `killed`/`removed` do (K-103..K-115,
    # the 200ms sweep) — same defect shape as the `gravestone` addition above:
    # absent this marker the entry falls through to CONTESTED, which is this
    # module's own stated classifier gap, not a real ledger disagreement.
    "cut",
)
_NON_CUT_MARKERS = (
    "not yet cut",
    "not executed",
    "closed",
    "acquitted",
    "relocated",
)
#: A cut executed in a sibling plane, with this repo's registration surviving on
#: purpose. Quoted from K-006, the only entry that states it — kept a literal
#: phrase rather than a heuristic so a new cross-plane entry has to say so too.
_CROSS_PLANE_MARKERS = ("not by this repo",)
#: A cut that landed and was later answered by a from-scratch rebuild. Literal,
#: for the same reason as `_CROSS_PLANE_MARKERS`: an entry earns this population
#: by recording the rebuild, never by the classifier inferring one from liveness.
_REBUILT_MARKERS = ("then rebuilt",)
#: A nomination retracted with the op left standing. Literal and leading, for the
#: same reason as the two tuples above: an entry earns this population by opening
#: with the retraction, never by the classifier inferring one from a live op that
#: happens to carry a kill entry. Deliberately NOT matching the bare word
#: "withdrawn" anywhere in the status — a LANDED entry's prose can mention a
#: withdrawn objection, and this population must not be reachable by that.
_WITHDRAWN_MARKERS = ("withdrawn",)


@dataclass
class LedgerEntry:
    """One `## K-NNN` section, parsed. Field text is quoted from the ledger."""

    number: int
    key: str
    title: str
    status_text: str
    op_name: Optional[str]
    cost_text: str
    breaks_text: str
    returns_when_text: str
    body_chars: int
    #: Heading-level op keys and Fate line(s) — populated unconditionally by
    #: `parse_ledger`, consumed by `fate_entries()`. See `_op_keys_for` /
    #: `_fate_values_for` for why these are distinct from `op_name` above.
    op_keys: List[str] = field(default_factory=list)
    fate_values: List[str] = field(default_factory=list)
    population: str = "UNCLASSIFIED"
    op_live: Optional[bool] = None
    op_suspended: bool = False
    notes: List[str] = field(default_factory=list)
    #: Cross-repo memo evidence, joined in `build()` for nomination-shaped
    #: populations only. Never populated by `classify()` — see
    #: `NOMINATION_SHAPED_POPULATIONS` and `_join_cross_repo_evidence`.
    cross_repo_hits: List[ConsumerHit] = field(default_factory=list)


def _field(body: str, *labels: str, limit: int = 400) -> str:
    """First matching `**Label...**` run in `body`, whitespace-collapsed."""
    for label in labels:
        match = re.search(r"\*\*" + re.escape(label) + r"[^*]*\*\*[:.]?\s*(.+?)(?=\n\n|\Z)", body, re.S)
        if match:
            return " ".join(match.group(1).split())[:limit]
    return ""


#: Every disposition word the classifier can place, for `_status_text`'s
#: fallback below. Assembled from the marker tuples themselves rather than
#: restated, so a vocabulary added there is reachable by the fallback in the
#: same edit -- the drift that produced the gravestone and CUT. gaps twice.
_DISPOSITION_VOCABULARY = frozenset(
    _LANDED_MARKERS + _NON_CUT_MARKERS + _WITHDRAWN_MARKERS + ("candidate", "convicted")
)


def _status_text(body: str, *, limit: int = 260) -> str:
    """The entry's status text: its `**Status...**` run, or -- for an entry that
    opens with its disposition in bold instead of labelling it -- that opening
    run.

    THE GAP THIS CLOSES. `_field` requires a literal `**Status**` label. An
    entry written as `**WITHDRAWN.** The nomination is retracted...` yields an
    EMPTY status, which matches no rule in `classify()` and lands in its final
    `else` as CONTESTED -- rendered to a reader as "the ledger's status and the
    live registry disagree", a defect report about the ledger. There is no
    disagreement: the entry states its disposition plainly and this module
    could not read it. K-066 was exactly this, and its author fixed the ENTRY.
    The class recurs for as long as the reading is the narrow one, so the
    reading widens here (`state/handoffs/2026-08-29-eight-false-greens-a-kill-
    nomination-rev.md` § Next Steps 5).

    DELIBERATELY NARROW, because a wrong status is worse than an empty one:
      - Fires ONLY when there is no `**Status**` run at all. A labelled status
        always wins, so no currently-classified entry changes population.
      - Anchored to the START of the body. A disposition-first entry leads with
        it; a bold run further down is prose, and the windowed matches in
        `classify()` already exist because status prose is not disposition.
      - The bold run must EQUAL a known disposition word once trailing
        punctuation is stripped -- never merely start with one. `**Cut scope:**`
        opens with "cut" and is a section heading, not a disposition; requiring
        equality is what separates them without a heading blocklist that would
        need maintaining.

    An entry that matches none of this still returns "" and still reaches
    CONTESTED, which is correct: an entry that neither labels its status nor
    opens with a disposition has not stated one.
    """
    labelled = _field(body, "Status", limit=limit)
    if labelled:
        return labelled
    lead = re.match(r"\s*\*\*([^*\n]{1,80})\*\*[:.]?\s*(.*?)(?=\n\n|\Z)", body, re.S)
    if not lead:
        return ""
    disposition = lead.group(1).strip().rstrip(".:").lower()
    if disposition not in _DISPOSITION_VOCABULARY:
        return ""
    return " ".join((lead.group(1).strip() + " " + lead.group(2)).split())[:limit]


def _op_keys_for(key: str, title: str) -> List[str]:
    """Every op key a `## K-` heading names, for `fate_entries()` — see `_OP_KEY`
    for why this is a distinct extraction from `_op_name_for` below."""
    keys = [k for k in _OP_KEY.findall(title) if "/" not in k and not k.endswith(".py")]
    keys += _BARE_KEYS.get(key, [])
    return keys


def _fate_values_for(body: str) -> List[str]:
    """Every `**Fate (...):** <VALUE>` line in an entry's body, in order."""
    return [m.group(1) for m in (_FATE.match(line) for line in body.split("\n")) if m]


def _op_name_for(title: str, body: str) -> Optional[str]:
    """The op a K-entry is about, or None for entries that name a function or a
    mechanism rather than a registered op."""
    def _reject(name: Optional[str]) -> Optional[str]:
        """A dotted token ending in a file extension is a path, not an op —
        `coverage.py` reads as `coverage`.`py` to any dotted-name regex."""
        if name and name.rsplit(".", 1)[-1] in {"py", "md", "json", "yaml", "cmd", "ps1", "sh"}:
            return None
        return name

    bare = _BARE_OP_NAME.match(title.strip())
    if bare:
        return bare.group(1)
    heading_hit = _OP_NAME.search(title)
    if heading_hit:
        return _reject(heading_hit.group(1))
    what = _field(body, "What is removed", "What", limit=200)
    registered = re.search(r"`([a-z][a-z0-9_.]*)`,\s*registered at", body)
    if registered:
        return _reject(registered.group(1))
    what_hit = _OP_NAME.search(what)
    return _reject(what_hit.group(1)) if what_hit else None


def parse_ledger(text: str) -> List[LedgerEntry]:
    entries: List[LedgerEntry] = []
    for section in _ENTRY_SPLIT.split(text)[1:]:
        heading, _, body = section.partition("\n")
        stripped_heading = heading.strip()
        range_matched = _RANGE_HEADING.match(stripped_heading)
        if range_matched:
            entries.extend(_expand_range_entry(range_matched, body))
            continue
        matched = _HEADING.match(stripped_heading)
        if not matched:  # pragma: no cover - the split guarantees the shape
            raise ValueError(f"unparseable kill-ledger heading: {heading!r}")
        number = int(matched.group(1))
        key = f"K-{matched.group(1)}"
        title = matched.group(2).strip()
        entries.append(
            LedgerEntry(
                number=number,
                key=key,
                title=title,
                status_text=_status_text(body, limit=260),
                op_name=_op_name_for(matched.group(2), body),
                cost_text=_field(body, "Cost", "Measured cost", limit=260),
                breaks_text=_field(body, "What breaks", "Breaks", limit=260),
                returns_when_text=_field(
                    body,
                    "Returns when",
                    "Comes back when",
                    "What would have to be true",
                    limit=260,
                ),
                body_chars=len(body),
                op_keys=_op_keys_for(key, title),
                fate_values=_fate_values_for(body),
            )
        )
    return entries


def _expand_range_entry(matched: "re.Match[str]", body: str) -> List[LedgerEntry]:
    """One `K-<n>..K-<m>` heading becomes `m - n + 1` `LedgerEntry` rows — every
    id shares the range's title/status/cost/breaks/returns text and body_chars,
    so the entries-parsed vs `## K-` heading-count reconciliation in `build()`
    still counts the population this section actually covers, not the one
    section it happens to be written as. Op attribution is per-id, best-effort,
    from the range's own per-op table (`_RANGE_ROW_OP`); an id absent from that
    table gets `op_name=None` rather than a guess."""
    start, end, title = int(matched.group(1)), int(matched.group(2)), matched.group(3).strip()
    status_text = _status_text(body, limit=260)
    cost_text = _field(body, "Cost", "Measured cost", limit=260)
    breaks_text = _field(body, "What breaks", "Breaks", limit=260)
    returns_when_text = _field(
        body, "Returns when", "Comes back when", "What would have to be true", limit=260
    )
    body_chars = len(body)
    op_by_number = {int(n): op for n, op in _RANGE_ROW_OP.findall(body)}
    fate_values = _fate_values_for(body)
    return [
        LedgerEntry(
            number=number,
            key=f"K-{number}",
            title=title,
            status_text=status_text,
            op_name=op_by_number.get(number),
            cost_text=cost_text,
            breaks_text=breaks_text,
            returns_when_text=returns_when_text,
            body_chars=body_chars,
            op_keys=_op_keys_for(f"K-{number}", title),
            fate_values=fate_values,
        )
        for number in range(start, end + 1)
    ]


def fate_entries(ledger_path: Path = KILL_LEDGER) -> List[FateEntry]:
    """Heading op keys plus `Fate:` line(s) for every `## K-` entry — the light
    accessor over `parse_ledger`. Reaches `parse_ledger` only: never
    `_live_op_names()`, never `classify()`, so a caller under a process-time
    budget (C2's `op_census.breaches`) never pays this module's eager op-package
    import.

    Raises `LedgerAbsent` — never returns `[]` — when `ledger_path` does not
    exist. See `LedgerAbsent` for why that distinction is load-bearing."""
    if not ledger_path.is_file():
        raise LedgerAbsent(f"{ledger_path} does not exist")
    text = ledger_path.read_text(encoding="utf-8")
    entries = parse_ledger(text)
    return [
        FateEntry(key=e.key, title=e.title, op_keys=e.op_keys, fate_values=e.fate_values)
        for e in entries
    ]


def _live_op_names() -> frozenset:
    from coordinator_core.op_census.occupancy_scan import live_registry_op_names

    return live_registry_op_names()


def _suspended_op_names() -> frozenset:
    from coordinator_core.op_budget_suspension import SUSPENDED_OPS

    return frozenset(SUSPENDED_OPS)


def classify(
    entries: Sequence[LedgerEntry],
    *,
    live_ops: frozenset,
    suspended_ops: frozenset,
) -> None:
    """Assign every entry a population, in place. Never leaves UNCLASSIFIED —
    an entry the rules cannot place becomes CONTESTED with a stated reason."""
    for entry in entries:
        status = entry.status_text.lower()
        if entry.op_name is not None:
            entry.op_live = entry.op_name in live_ops
            entry.op_suspended = entry.op_name in suspended_ops

        is_candidate = "candidate" in status and "not yet convicted" in status
        is_landed = any(marker in status[:40] for marker in _LANDED_MARKERS)
        # Windowed like `is_landed`: every CANDIDATE status says "NOT YET
        # CONVICTED" further along, and `is_candidate` claims those first.
        is_convicted = "convicted" in status[:40] and not is_candidate
        # Windowed like `is_landed`/`is_non_cut` above, and for the same
        # reason (slice-b Finding 2): a status field runs to 260 chars, and a
        # phrase appearing late in one is prose ABOUT some other entry, not
        # this entry's own disposition. An unwindowed match would let a passing
        # reference to another op's rebuild earn this entry the population.
        is_cross_plane = any(marker in status[:100] for marker in _CROSS_PLANE_MARKERS)
        is_rebuilt = any(marker in status[:100] for marker in _REBUILT_MARKERS)
        # Windowed to the OPENING of the status, tighter than the others: a
        # withdrawal is the first thing such an entry says, and the word can
        # appear later in any entry's prose about a withdrawn objection or a
        # withdrawn recommendation. 40 chars is the same window `is_landed`
        # uses for the same reason.
        is_withdrawn = any(marker in status[:40] for marker in _WITHDRAWN_MARKERS)
        # Windowed to the status line's opening, like `is_landed` above: a
        # LANDED entry's authority prose says things like "closed out by C1g",
        # and an unwindowed substring test reads that as a CLOSED status.
        is_non_cut = any(marker in status[:80] for marker in _NON_CUT_MARKERS)

        if is_candidate:
            entry.population = "CANDIDATE"
            if entry.op_live is False:
                entry.population = "CONTESTED"
                entry.notes.append(
                    f"status says CANDIDATE but `{entry.op_name}` is absent from the live registry"
                )
        elif is_withdrawn:
            # Checked ahead of the cut populations because a withdrawal is not
            # one: nothing landed, so `is_landed` never fires, and falling
            # through to the final `else` is precisely the CONTESTED that
            # reported this module's own vocabulary gap as a ledger defect.
            entry.population = "WITHDRAWN"
            if entry.op_live is False:
                entry.population = "CONTESTED"
                entry.notes.append(
                    f"status withdraws the nomination but `{entry.op_name}` is absent from "
                    "the live registry -- something cut it anyway"
                )
        elif is_landed and is_rebuilt:
            entry.population = "REBUILT"
            if entry.op_live is False:
                entry.population = "CONTESTED"
                entry.notes.append(
                    f"status records a rebuild but `{entry.op_name}` is absent from the live registry"
                )
        elif is_landed and is_cross_plane:
            entry.population = "CUT_ELSEWHERE"
            entry.notes.append(
                "cut landed in another plane; this repo's registration survives by design"
            )
        elif is_landed and not is_non_cut:
            entry.population = "LANDED"
            if entry.op_live is True and not entry.op_suspended:
                entry.population = "CONTESTED"
                entry.notes.append(
                    f"status says landed/removed but `{entry.op_name}` is still registered"
                )
        elif is_convicted:
            entry.population = "CONVICTED"
            if entry.op_live is False:
                # Review (slice-b Finding 1): promoting this to LANDED because
                # the op went missing is inferring a population from liveness --
                # the exact move CONVICTED/CUT_ELSEWHERE/REBUILT exist to
                # forbid, made two branches from where it is forbidden. A cut
                # that landed is a fact the ledger states; an op that quietly
                # vanished from the registry while its entry still reads
                # CONVICTED is a disagreement, and disagreements are surfaced.
                entry.population = "CONTESTED"
                entry.notes.append(
                    f"status says CONVICTED but `{entry.op_name}` is already absent from the "
                    "live registry -- record the landing in the entry"
                )
        elif is_non_cut or "not yet cut" in entry.title.lower() or "candidate" in entry.title.lower():
            entry.population = "NON_CUT"
        elif is_landed:
            entry.population = "LANDED"
        else:
            entry.population = "CONTESTED"
            entry.notes.append("status line matched no population rule")

        if entry.op_suspended:
            entry.notes.append("still listed in SUSPENDED_OPS — refusing at dispatch")


def _join_cross_repo_evidence(entries: Sequence[LedgerEntry]) -> None:
    """Populate `cross_repo_hits` in place for nomination-shaped entries only
    (`NOMINATION_SHAPED_POPULATIONS`). An entry whose `op_name` is None is
    skipped — there is nothing to match on. Called from `build()`, after
    `classify()` has run, never from inside `classify()` itself: that
    function's contract is population assignment from the ledger and the
    live registry, and is called directly by tests with injected sets that
    carry no memo corpus."""
    candidates = [
        e
        for e in entries
        if e.population in NOMINATION_SHAPED_POPULATIONS and e.op_name is not None
    ]
    if not candidates:
        return
    op_names = {e.op_name for e in candidates}
    hits_by_name = scan_cross_repo_consumers(op_names)
    for entry in candidates:
        entry.cross_repo_hits = hits_by_name.get(entry.op_name, [])


def _counts(entries: Sequence[LedgerEntry]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for entry in entries:
        counts[entry.population] = counts.get(entry.population, 0) + 1
    return counts


def render(entries: Sequence[LedgerEntry], *, heading_count: int) -> str:
    counts = _counts(entries)
    lines: List[str] = []
    lines.append("<!-- GENERATED by coordinator_core/op_census/kill_ledger_inventory.py — do not hand-edit -->")
    lines.append("")
    lines.append("# Kill-ledger inventory — mechanically derived")
    lines.append("")
    lines.append(
        f"`## K-` headings found: **{heading_count}** · entries parsed: **{len(entries)}** · "
        "unclassified: **0** by construction (an unplaceable entry is CONTESTED, not omitted)."
    )
    lines.append("")
    lines.append(
        "Populations: "
        + " · ".join(f"**{name}** {count}" for name, count in sorted(counts.items()))
    )
    lines.append("")
    contested = [e for e in entries if e.population == "CONTESTED"]
    if contested:
        lines.append("## CONTESTED — the ledger and the live registry disagree")
        lines.append("")
        for entry in contested:
            lines.append(f"- **{entry.key}** — {entry.title} — " + "; ".join(entry.notes))
        lines.append("")
    else:
        lines.append("No CONTESTED rows: every entry's status agrees with the live registry.")
        lines.append("")

    # This section prints unconditionally, hits or not — an absent section is
    # this module's own defect in miniature (AC5): indistinguishable from a
    # scan that never ran. The explicit "scanned — none found" line is what
    # makes a clean scan legible as a scan, not a gap.
    lines.append("## CROSS-REPO EVIDENCE — memos naming a nomination-shaped op")
    lines.append("")
    hit_rows = [
        (entry, hit)
        for entry in entries
        if entry.population in NOMINATION_SHAPED_POPULATIONS
        for hit in entry.cross_repo_hits
    ]
    if hit_rows:
        for entry, hit in hit_rows:
            lines.append(
                f"- **{entry.key}** `{entry.op_name}` — {hit.memo_path} ({hit.box}, {hit.shape})"
            )
    else:
        lines.append("scanned — none found")
    lines.append("")

    # Preference ORDER, not the set of populations that may be rendered. The
    # set is whatever the classifier actually produced: a population absent
    # from this literal used to be dropped from the report silently, so an
    # entry that vanished read exactly like an entry that did not exist. That
    # is the same failure this module exists to prevent one level up -- it
    # reports disagreements by name rather than resolving them quietly -- and
    # it bit on the WITHDRAWN addition, which classified correctly and then
    # rendered nowhere. Anything unranked sorts last rather than disappearing.
    _ORDER = (
        "LANDED",
        "CANDIDATE",
        "CONVICTED",
        "REBUILT",
        "WITHDRAWN",
        "NON_CUT",
        "CUT_ELSEWHERE",
        "CONTESTED",
    )
    produced = {e.population for e in entries}
    for population in sorted(
        produced, key=lambda p: (_ORDER.index(p) if p in _ORDER else len(_ORDER), p)
    ):
        rows = [e for e in entries if e.population == population]
        if not rows:
            continue
        lines.append(f"## {population} ({len(rows)})")
        lines.append("")
        lines.append("| K | what | op | live? | suspended | cost (as recorded) | breaks | returns-when |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for entry in sorted(rows, key=lambda e: e.number):
            live = "—" if entry.op_live is None else ("yes" if entry.op_live else "no")
            lines.append(
                "| {key} | {title} | {op} | {live} | {susp} | {cost} | {breaks} | {returns} |".format(
                    key=entry.key,
                    title=_cell(entry.title),
                    op=f"`{entry.op_name}`" if entry.op_name else "—",
                    live=live,
                    susp="yes" if entry.op_suspended else "—",
                    cost=_cell(entry.cost_text, 160),
                    breaks=_cell(entry.breaks_text, 160),
                    returns=_cell(entry.returns_when_text, 160),
                )
            )
        lines.append("")
    return "\n".join(lines)


def _cell(text: str, limit: int = 120) -> str:
    collapsed = " ".join(text.split()).replace("|", "\\|")
    if len(collapsed) > limit:
        collapsed = collapsed[: limit - 1].rstrip() + "…"
    return collapsed or "—"


def _heading_count(text: str) -> int:
    """Count of K-ids named by `## K-` headings, range headings expanded —
    the same population `parse_ledger` produces, so `build()`'s reconciliation
    compares like with like instead of sections against ids."""
    count = 0
    for heading in re.findall(r"^## (K-.+)$", text, re.M):
        range_matched = _RANGE_HEADING.match(heading.strip())
        if range_matched:
            count += int(range_matched.group(2)) - int(range_matched.group(1)) + 1
        else:
            count += 1
    return count


def build(ledger_path: Path = KILL_LEDGER) -> Tuple[List[LedgerEntry], int]:
    text = ledger_path.read_text(encoding="utf-8")
    heading_count = _heading_count(text)
    entries = parse_ledger(text)
    if len(entries) != heading_count:
        raise AssertionError(
            f"parsed {len(entries)} entries from {heading_count} `## K-` headings — "
            "the parser dropped a section"
        )
    classify(entries, live_ops=_live_op_names(), suspended_ops=_suspended_op_names())
    _join_cross_repo_evidence(entries)
    return entries, heading_count


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--ledger", type=Path, default=KILL_LEDGER)
    parser.add_argument(
        "--fail-on-contested",
        action="store_true",
        help="exit 1 if any entry's status disagrees with the live registry",
    )
    parser.add_argument(
        "--fail-on-cross-repo-evidence",
        action="store_true",
        help="exit 1 if any nomination-shaped entry is named by a cross-repo memo",
    )
    args = parser.parse_args(argv)

    entries, heading_count = build(args.ledger)
    sys.stdout.write(render(entries, heading_count=heading_count) + "\n")

    failed = False

    contested = [e for e in entries if e.population == "CONTESTED"]
    if contested and args.fail_on_contested:
        for entry in contested:
            sys.stderr.write(f"CONTESTED {entry.key}: {'; '.join(entry.notes)}\n")
        failed = True

    cross_repo_hit_entries = [
        e for e in entries if e.population in NOMINATION_SHAPED_POPULATIONS and e.cross_repo_hits
    ]
    if cross_repo_hit_entries and args.fail_on_cross_repo_evidence:
        for entry in cross_repo_hit_entries:
            for hit in entry.cross_repo_hits:
                sys.stderr.write(
                    f"CROSS-REPO-EVIDENCE {entry.key} `{entry.op_name}`: {hit.memo_path}\n"
                )
        failed = True

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
