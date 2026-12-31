"""Leg register: the declared class and reason of every LLM leg an emitted workflow composes.

`emitted_legs` reads the `agent(` call sites of a composed script; `REGISTER` holds one `LegDecl`
per (workflow, label). Imports nothing from an emitter.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Optional

from coordinator_core.ops._workflow_contract import (
    _AGENT_CALL_SITE,
    _find_matching_paren,
    _quoted_end,
    _template_end,
    scrub,
)
from coordinator_core.session.record_homes import record_path


class LegClass(str, Enum):
    OP_WRAPPER = "op-wrapper"
    VERDICT_READER = "verdict-reader"
    DUPLICATE = "duplicate"
    OVER_MODELLED = "over-modelled"
    EARNS_ITS_COST = "earns-its-cost"


REFUSED_CLASSES = frozenset({LegClass.OP_WRAPPER, LegClass.VERDICT_READER})

EXPENSIVE_MODELS = frozenset({"opus"})
EXPENSIVE_EFFORTS = frozenset({"high", "xhigh", "max"})


@dataclass(frozen=True)
class LegDecl:
    """`runtime_floor` (an APM-ruling path) is admitted only on an op-wrapper."""

    workflow: str
    label: str
    cls: LegClass
    reason: str
    delivered_elsewhere: Optional[str] = None
    runtime_floor: Optional[str] = None
    tier_reason: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.reason.strip():
            raise ValueError(f"leg {self.workflow}/{self.label}: reason is required")
        if self.tier_reason is not None and not self.tier_reason.strip():
            raise ValueError(f"leg {self.workflow}/{self.label}: tier_reason, when present, must not be blank")
        if self.runtime_floor is not None and self.cls is not LegClass.OP_WRAPPER:
            raise ValueError(f"leg {self.workflow}/{self.label}: runtime_floor is admitted only on an op-wrapper")


@dataclass(frozen=True)
class EmittedLeg:
    label: str
    phase: Optional[str]
    agent_type: Optional[str]
    model: Optional[str]
    prompt: Optional[str] = None
    effort: Optional[str] = None


RELAY_MARKERS: tuple[str, ...] = (
    "return its JSON reply verbatim",
    "with the Read tool and return its JSON content verbatim",
    "Run exactly `",
    "rev-parse HEAD",
)


def relay_markers(prompt: Optional[str]) -> tuple[str, ...]:
    """The `RELAY_MARKERS` a leg prompt contains, in marker order; empty for None.

    `EmittedLeg.prompt` is the prompt's literal prefix (cut at the first `${` or `+`), so a marker
    after an interpolation, or a prompt that opens with code, is not seen."""
    if prompt is None:
        return ()
    return tuple(marker for marker in RELAY_MARKERS if marker in prompt)


RUNTIME_FLOOR_RULING = Path(
    record_path("", "apm-rulings", "2026-10-15-engine-ask-phase-consolidation.md")
).as_posix()


def _earns(workflow: str, label: str, reason: str, tier_reason: Optional[str] = None) -> LegDecl:
    return LegDecl(workflow, label, LegClass.EARNS_ITS_COST, reason, tier_reason=tier_reason)


def _floor(workflow: str, label: str, reason: str) -> LegDecl:
    return LegDecl(workflow, label, LegClass.OP_WRAPPER, reason, runtime_floor=RUNTIME_FLOOR_RULING)


_COMMIT_FLOOR = "the commit guard admits only coordinator:git-commit-agent, so it cannot fold into a preceding agent"
_TIER_CONTESTED_RULING = "rules on a contested judgment (accept or reject) that carries the run"
_TIER_AUTHORS_PLAN = "authors or rewrites a plan, whose quality the whole run inherits"
_REVIEW_ROLES = (
    ("review:coordinator:code-reviewer", "reads the diff and rules on it", _TIER_CONTESTED_RULING),
    (
        "review:coordinator:integrator", "applies the accepted review fixes",
        "applies fixes per a recorded ruling; opus is the roster's DoE-pinned type, a pin drop is owed in DoE, not here",
    ),
)


def _review_legs(workflow: str, *, prep: Optional[LegDecl] = None) -> tuple[LegDecl, ...]:
    """The review roles every workflow composes; `prep` is absent where the wave runs `review.prep` itself."""
    return (
        *((prep,) if prep else ()),
        *(_earns(workflow, label, reason, tier) for label, reason, tier in _REVIEW_ROLES),
        _floor(
            workflow, "review:coordinator:op-relay",
            "arm: a review wave whose only whole-diff entry is an op (low tier) has no judgment agent to carry the "
            "op's command, so the op relays on its own leg",
        ),
    )


REGISTER: tuple[LegDecl, ...] = (
    _earns("ask", "size", "scouts the ask and judges its size and route"),
    _earns("ask", "size-reword", "rewords a refused exit criterion; absorbed the gate op and sizing-assemble that ran after it"),
    _earns("ask", "accept", "the APM rules on the exit criterion", _TIER_CONTESTED_RULING),
    _earns("ask", "xl-exit", "the APM picks the XL exit; absorbed the split fanout op", _TIER_CONTESTED_RULING),
    _earns(
        "ask", "falsifier", "authors and records the baseline falsifier before any plan leg, blinded to the plan's ACs",
        "authors the check the close is judged by, so it runs on the falsifier agent's own tier",
    ),
    _earns("ask", "plan", "authors the plan", _TIER_AUTHORS_PLAN),
    _earns("ask", "plan-review", "reviews the plan", _TIER_CONTESTED_RULING),
    _earns(
        "ask", "plan-revise",
        "revises the plan against its review; spawned only when a pull's review found the plan unsaveable (PIVOT, ABORT, premise-failure REJECTED)",
        _TIER_AUTHORS_PLAN,
    ),
    _earns(
        "ask", "plan-apply-last-round",
        "applies the last plan review round's findings in place once the size's round cap is spent, or on a refire that keeps its plan; no review",
        _TIER_AUTHORS_PLAN,
    ),
    _earns("ask", "plan-prep-repair", "edits the refused plan in place against the gate's findings", _TIER_AUTHORS_PLAN),
    _earns("ask", "plan-patch", "applies a pulled plan's mechanical readiness repairs in place when its review did not find it unsaveable; no re-plan, no second blitz", _TIER_AUTHORS_PLAN),
    _earns(
        "ask", "coordination-delivery",
        "sends a message-only ask's peer messages or handoffs and records each recipient's delivery state; replaces the branch-writing run",
        "writes the message, resolves each live address and judges the send response with its own tools, so it runs on the executor tier",
    ),
    _earns("ask", "work:", "executes one row"),
    _earns(
        "ask", "lost-reply-reask:",
        "re-asks a row whose final reply reached the engine empty for its one-line status after inspecting what the row wrote",
        "inspects the row's report sidecar and changed files with its own tools, so it runs on the executor tier",
    ),
    _earns(
        "ask", "stale-rerun-wait",
        "waits out the landing's detached stale-test rerun to a terminal verdict on a test-runner so the commit stage re-sends the landing",
    ),
    _earns("ask", "verify:", "runs a row's or a wave's scoped tests and reports; composed only on the XS arm or with no declared test targets, where no terminal verify-tests leg runs"),
    _earns(
        "ask", "verify",
        "takes the verify-tests leg's result inline, writes the declared docs and note, then rules the criterion and the "
        "ledger; absorbed the criterion-judge, docs and ledger-check legs and the reviewer rows' verdict-write",
    ),
    _earns("ask", "verify-tests", "runs the manifest's scoped tests on a haiku test-runner and reports raw evidence; the verify agent rules on it"),
    _earns(
        "ask",
        "verify-tests-sidecar",
        "reads the pointed sidecar of a pointer-shaped tests-leg reply verbatim at prompt assembly, so the "
        "verify brief embeds resolved evidence and never a literal null beside the run-nothing instruction",
    ),
    _earns("ask", "overlay-verify", "runs the clean-overlay verify producer on a haiku test-runner and relays its exit code"),
    _earns("ask", "live-measure", "waits for the run's G-EM slot, restarts the serve on this tree and runs an owed live-measure row's measure command on a haiku test-runner; relays the stage's reply"),
    _earns("ask", "footprint", "reads the baton for an XS sizing's write footprint when the sizing carries none"),
    _earns("ask", "size-retry", "re-runs the scout when its first pass did not assemble the sizing"),
    _earns("ask", "apply-rulings", "applies the EM's J<n> rulings to a pulled plan in place; spawned only when the gate's pending_rulings is non-empty", _TIER_AUTHORS_PLAN),
    _earns("ask", "pull-split", "slices a pulled plan into smaller batons when its blocking findings exceed one baton", _TIER_AUTHORS_PLAN),
    _earns("ask", "ledger-replan", "re-plans the rows a resumed ledger still owes", _TIER_AUTHORS_PLAN),
    _earns("ask", "ledger-remaining", "executes the rows a resumed ledger still owes"),
    _earns(
        "ask", "ledger-fixer", "closes a same-reason re-halt's remaining ledger lines in-run",
        "edits code to close the unmet lines a refire alone would only re-halt on, so it runs on the executor tier",
    ),
    _earns(
        "ask", "owed-run", "performs the work an em-performed or memo-send owed row names, then records it with em-discharge",
        "performs real work with its own tools that no relay or script can do, so it runs on the executor tier",
    ),
    _earns(
        "ask", "cross-repo-route", "stages the owner-EM cross-repo-memo draft for a run whose whole footprint lies in a sibling repo and whose owner-root tests ran green; never sends",
        "writes a memo body with its own tools into the outbox, which no relay or script can do, so it runs on the executor tier",
    ),
    _earns(
        "dispatch", "walk-leg:",
        "writes a Playwright spec for one click-through row and runs it through the walk-leg door on the box's walk lease",
    ),
    _earns("ask", "ledger-fix:", "fixes one reopened chunk behind a not_met ledger row inside its footprint; the chunks run in parallel"),
    _earns("ask", "ledger-reverify", "re-judges only the reopened rows and re-runs only the reopened chunks' scoped tests"),
    _earns("ask", "halt-fix", "closes the owned failing tests and blocked-slice findings inside the review footprint before the review_blocked halt"),
    _earns("ask", "halt-reverify", "re-runs only the owned failing ids on a haiku test-runner and re-reads the blocked slices' findings after a halt-fix leg; writes nothing"),
    _earns("ask", "remnant-complete", "completes the not_met remnant (unattributed or capped ledger rows, a not_met criterion, a delivery FAIL) inside its footprint; the judge stays read-only"),
    _earns("ask", "remnant-reverify", "re-runs the scoped tests and re-rules the ledger, criterion and delivery once after the remnant leg"),
    _earns("ask", "remnant-rejudge", "re-judges the capped ledger rows the remnant re-verify left not_met against the repaired tree; edits nothing"),
    _earns(
        "ask", "writes-replan",
        "re-plans the rows the staged manifest owes as writes-undeclared-at-dispatch so each declares its writes",
        _TIER_AUTHORS_PLAN,
    ),
    _earns(
        "ask", "retest-await",
        "waits out the run's in-flight retest to a terminal verdict off-engine so the commit stage re-invokes the landing",
    ),
    _earns("ask", "ledger-late", "re-plans the rows a late-rows read found still owed", _TIER_AUTHORS_PLAN),
    _earns("ask", "retest-invariant", "re-runs the invariant's scoped test command and reports its status"),
    _floor(
        "ask", "blitz-stage-read",
        "arms: the plan-blitz arm whose readyOp never ran, and the stage-recover re-ask of a fold-site return that "
        "carried no stage_reply; the agents before the first are plan-blitz's own, which return inside the "
        "plugin-owned planBlitz, and the second exists because the preceding agent's reply was lost; the "
        "roadmap staged-from-disk read rides the same key for the same reason",
    ),
    _floor(
        "ask", "already-delivered-close",
        "arm: a review whose prep found no slices after an executor reported an already-delivered sha; the prep "
        "agent's own reply decides that the close op runs, and the op records the run landed",
    ),
    _floor(
        "ask", "chain-emit",
        "arm: the research-split chain, whose sibling sizing is minted by the xl-exit split fanout and known only "
        "from the halt after the gate; an M+ chain emits in the gate agent's tail",
    ),
    _floor(
        "ask", "chain-abandon",
        "arm: the research-split chain's abandon of an emitted sibling run when the chain check fails; runs only "
        "after the chain-emit relay, whose reply names the run to abandon, and no judgment agent follows it",
    ),
    _floor(
        "ask", "seam-fix",
        "arm: the roadmap arm's plan.seam_fix over the ready plans; the plan-blitz agents before it return inside "
        "the plugin-owned planBlitz, so none can carry the op",
    ),
    _floor(
        "ask", "frozen-waves",
        "arm: the roadmap arm's refill of lost waves from the frozen gate report; the stage reply it repairs is an "
        "agent relay, so no judgment agent can carry the read",
    ),
    _earns(
        "ask", "gate-held-wait",
        "waits out a gate reply held on a peer merge, then the gate re-runs; a timed wait, not an op, so it is no op-wrapper",
    ),
    _earns(
        "ask", "scope-admit",
        "lands the review halt-fix loop's add-task row and reads the refusal's live owners; runs on the gate shell type, not the plan author",
    ),
    _floor("ask", "commit", _COMMIT_FLOOR),
    _floor("ask", "halt-commit", _COMMIT_FLOOR),
    _floor("ask", "commit:wave-", _COMMIT_FLOOR),
    *_review_legs("ask"),
    _earns("emit", "work:", "executes one row"),
    _earns(
        "emit", "lost-reply-reask:",
        "re-asks a row whose final reply reached the engine empty for its one-line status after inspecting what the row wrote",
        "inspects the row's report sidecar and changed files with its own tools, so it runs on the executor tier",
    ),
    _earns("emit", "seam:wave-", "relays the wave's seam record and runs reachability over its landed range; "
          "runs the landed python test files when any landed"),
    _earns("emit", "seam-fix:wave-", "repairs an execution-failed seam drift inside the wave's declared "
          "footprint, once per wave"),
    _earns("emit", "verify:", "runs a row's scoped tests and reports"),
    _earns("emit", "falsifier-integrity:", "judges whether the falsifier can report red; absorbed the verdict-cache write"),
    _earns("emit", "chatty-overseer", "oversees the chatty roster"),
    _earns("emit", "chatty-survey", "surveys the chatty roster"),
    _earns("emit", "chatty-summary", "summarises the chatty run"),
    _earns("emit", "continue:", "continues a chatty executor"),
    _earns(
        "emit", "verify",
        "runs the plan's scoped tests, then rules the exit criterion in one agent on the judge's type, "
        "absorbing the serial test:terminal and exit-criterion-judge legs of the judge arm",
    ),
    _earns("emit", "status-reask:", "asks a row's finished reply for its contract status line"),
    _earns("ask", "status-reask:", "asks a row's finished reply for its contract status line"),
    _earns("emit", "test:terminal", "runs the plan's scoped tests once, after every wave, and reports"),
    _earns("emit", "review:coordinator:test-runner", "freezes the diff, runs tests and reports"),
    _earns("emit", "review:coordinator:overengineering-reviewer", "reads the diff for overbuild", _TIER_CONTESTED_RULING),
    _earns("emit", "review:coordinator:exit-criterion-judge", "rules whether the plan's exit criterion is met"),
    _floor("emit", "commit:wave-", _COMMIT_FLOOR),
    *_review_legs("emit", prep=_earns("emit", "review:coordinator:review-prep", "multi-step review prep")),
    _earns("grind", "size", "scouts a row and judges its size; absorbed the sizing-assemble op that ran after it"),
    _earns("grind", "triage", "classifies a row's fix verdict"),
    _earns("grind", "fix", "fixes the row"),
    _earns("grind", "close", "closes the row's record; folds to dispatch.grind_bookkeep when the close and its archive path are record paths"),
    _earns("grind", "split", "writes a triaged row's items to a file in sub-cap pieces, then splits the row over it"),
    _earns("grind", "verify-agent", "runs the row's tests and reports"),
    _earns("grind", "adjudicate", "the APM adjudicates a held row"),
    _floor("grind", "verify-op", "verify runs on an agent with no Edit/Write so the fix agent cannot launder the gate and absorbs the undo op and every non-landing row's undo"),
    _floor(
        "grind", "ledger-sweep:drain",
        "arm: the run close, in a `finally` after every stage; rows run in parallel batches so no single row agent "
        "is last, the last agent on a run with post stages is a commit leg the commit guard confines to its own "
        "type, and a throwing or agentless run still needs the sweep; absorbs the run-record op; stays on "
        "the executor type, not op-relay, because its prompt runs an ordered multi-command chain, not the one command op-relay relays; "
        "skipped when the run did not throw and every committed row was deferred to dispatch.grind_bookkeep",
    ),
    _floor("grind", "commit", _COMMIT_FLOOR + "; skipped when every queued row was deferred to dispatch.grind_bookkeep"),
    _floor("grind", "review-fix-commit", _COMMIT_FLOOR),
    *_review_legs("grind", prep=_earns("grind", "review:coordinator:review-prep", "multi-step review prep")),
    _earns("reverify", "review:coordinator:code-reviewer", "re-verifies a prior delivery FAIL's unbacked claims at HEAD"),
    _earns(
        "reverify", "review:coordinator:exit-criterion-judge",
        "runs the plan's scoped tests, then rules the exit criterion in one agent on the judge's type",
    ),
    _earns("reverify", "review:coordinator:test-runner", "re-runs the plan's scoped tests where no judge is rostered"),
    _earns("ask", "review:coordinator:test-runner", "re-runs the scoped tests over review-applied edits"),
    _earns("grind", "review:coordinator:test-runner", "re-runs the scoped tests over review-applied edits"),
    _earns("reverify", "review:coordinator:criterion-judge", "rules the plan's criterion against the register", _TIER_CONTESTED_RULING),
    *_review_legs("review", prep=_earns("review", "review:coordinator:review-prep", "multi-step review prep")),
    _earns("review", "review:coordinator:overengineering-reviewer", "reads the diff for overbuild", _TIER_CONTESTED_RULING),
    _earns("review", "review:coordinator:staff-eng", "reviews the diff as staff engineer", _TIER_CONTESTED_RULING),
    _earns("review", "review:coordinator:test-runner", "freezes the diff, runs tests and reports"),
)


class Disposition(str, Enum):
    """What the engine does with a leg: ENGINE never emits it, FOLD composes it only on a fallback arm,
    HOOK runs it in a hook with the agent call kept as the reader fallback, FLOOR is a closed op-wrapper,
    JUDGMENT stays an agent."""

    ENGINE = "engine"
    FOLD = "fold"
    HOOK = "hook"
    FLOOR = "floor"
    JUDGMENT = "judgment"


_DISPOSITION_WORKFLOWS = ("ask", "emit", "review")

#: Non-JUDGMENT dispositions. Two labels are split by arm in the plan's inventory but hold one key:
#: ("ask", "size-retry") is its no-values arm, and
#: ("ask", "verify") carries both the pre-rule fold and the fully-decided skip.
_NON_JUDGMENT: dict[tuple[str, str], tuple[Disposition, str]] = {
    ("ask", "footprint"): (
        Disposition.FOLD,
        "fold condition: the baton names write paths, so declared_footprint answers and the agent stays only as the fallback",
    ),
    ("ask", "verify"): (
        Disposition.FOLD,
        "fold condition: the engine pre-rule decides the ledger fields and --select-tests picks the tests; "
        "when nothing is owed the whole leg is skipped; an XS zero-doc run takes its verdict from dispatch.xs_verify_verdict "
        "over the haiku verify-tests leg's evidence and never spawns the agent; otherwise the agent stays",
    ),
    ("ask", "blitz-stage-read"): (Disposition.FLOOR, "stage op relay: plan-blitz readyOp-miss, stage-recover re-ask and roadmap staged-from-disk, none with a judgment agent to carry it"),
    ("ask", "commit"): (Disposition.FLOOR, _COMMIT_FLOOR),
    ("ask", "halt-commit"): (Disposition.FLOOR, _COMMIT_FLOOR),
    ("ask", "commit:wave-"): (Disposition.FLOOR, _COMMIT_FLOOR),
    ("emit", "commit:wave-"): (Disposition.FLOOR, _COMMIT_FLOOR),
    ("emit", "seam:wave-"): (
        Disposition.FLOOR,
        "the seam record relay and reachability run is mechanical: the Sonnet executor becomes a haiku test-runner",
    ),
    ("emit", "review:coordinator:review-prep"): (
        Disposition.FOLD,
        "fold condition: prep_in_wave runs review prep inside the review wave; the leg stays otherwise",
    ),
    ("emit", "test:terminal"): (
        Disposition.FOLD,
        "fold condition: --select-tests derives the edited set; the leg stays when the selection is empty or refused",
    ),
}


def _dispositions() -> dict[tuple[str, str], tuple[Disposition, str]]:
    table = dict(_NON_JUDGMENT)
    for decl in REGISTER:
        if decl.workflow in _DISPOSITION_WORKFLOWS:
            table.setdefault((decl.workflow, decl.label), (Disposition.JUDGMENT, decl.reason))
    return table


DISPOSITIONS: Mapping[tuple[str, str], tuple[Disposition, str]] = MappingProxyType(_dispositions())

#: (workflow, step) -> (trigger label, fallback label, reason). Steps are not REGISTER labels. Empty until
#: the hook that runs a step has landed.
HOOK_STEPS: Mapping[tuple[str, str], tuple[str, str, str]] = MappingProxyType({})


def engine_labels(workflow: str) -> frozenset[str]:
    """Labels of `workflow` whose disposition is ENGINE: never emitted."""
    return frozenset(label for (wf, label), (d, _) in DISPOSITIONS.items() if wf == workflow and d is Disposition.ENGINE)


def hook_labels(workflow: str) -> frozenset[str]:
    """Fallback labels of `workflow`'s HOOK_STEPS: the agent calls that survive behind a hook."""
    return frozenset(fallback for (wf, _), (_, fallback, _) in HOOK_STEPS.items() if wf == workflow)


_STRING_START = re.compile(r"""\s*(['"`])""")
_KEY_VALUE = r"\b{key}\s*:\s*"


def _option_value(scrubbed_args: str, raw_args: str, key: str) -> Optional[str]:
    """Raw text of the first `key:` option that sits in code (never inside a string), or None."""
    m = re.search(_KEY_VALUE.format(key=key), scrubbed_args)
    if not m:
        return None
    return raw_args[m.end():]


def _literal_prefix(value: str) -> Optional[str]:
    """Literal text a string expression starts with, cut at `${` or the first `+`; None when it opens with code."""
    m = _STRING_START.match(value)
    if not m:
        return None
    quote = m.group(1)
    out: list[str] = []
    i = m.end()
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            out.append(value[i + 1])
            i += 2
            continue
        if ch == quote or (quote == "`" and value.startswith("${", i)):
            break
        out.append(ch)
        i += 1
    return "".join(out)


def _string_option(scrubbed_args: str, raw_args: str, key: str) -> Optional[str]:
    value = _option_value(scrubbed_args, raw_args, key)
    if value is None:
        return None
    return _literal_prefix(value)


_EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_EFFORT_LITERAL = re.compile(r"'(" + "|".join(_EFFORT_ORDER) + r")'")


def _effort_option(scrubbed_args: str, raw_args: str) -> Optional[str]:
    """The `effort:` literal; a parenthesised conditional of literals reads as its most expensive branch."""
    literal = _string_option(scrubbed_args, raw_args, "effort")
    if literal is not None:
        return literal
    value = _option_value(scrubbed_args, raw_args, "effort")
    if value is None or not value.startswith("("):
        return None
    scrubbed_value = scrubbed_args[len(scrubbed_args) - len(value):]
    close = _find_matching_paren(scrubbed_value, 0)
    found = _EFFORT_LITERAL.findall(value[:close])
    return max(found, key=_EFFORT_ORDER.index) if found else None


def _label(scrubbed_args: str, raw_args: str) -> str:
    value = _option_value(scrubbed_args, raw_args, "label")
    if value is None:
        return ""
    prefix = _literal_prefix(value)
    if prefix is not None:
        return prefix
    ident = re.match(r"[A-Za-z_$][\w$.]*", value)
    return ident.group(0) if ident else ""


_REGEX_KEYWORDS = frozenset({"return", "typeof", "case", "in", "of", "void", "delete", "throw", "else", "do"})
_TRAILING_WORD = re.compile(r"[\w$]+$")
#: Wider than the longest regex keyword: a word cut by the window is longer than any keyword, so it never matches one.
_KEYWORD_WINDOW = 8
_CODE_RUN = re.compile(r"[^/'\"`]+")


def _regex_may_start(script: str, i: int) -> bool:
    """True when the `/` at `i` opens a regex literal rather than dividing: the token before it is not a value."""
    j = i
    while j > 0 and script[j - 1].isspace():
        j -= 1
    if j == 0:
        return True
    last = script[j - 1]
    if last.isalnum() or last in "_$":
        word = _TRAILING_WORD.search(script, max(0, j - _KEYWORD_WINDOW), j)
        return bool(word) and word.group(0) in _REGEX_KEYWORDS
    return last not in ")]}'\"`"


def _mask_regex_literals(script: str) -> str:
    """Same-length copy with every regex literal's body blanked.

    Trap: `scrub` reads a quote inside a regex literal (`/'/g`) as a string delimiter and inverts its
    quote state for the rest of the script, hiding every `agent(` call after it.
    """
    blanks: list[tuple[int, int]] = []
    n = len(script)
    i = 0
    while i < n:
        ch, nxt = script[i], script[i + 1] if i + 1 < n else ""
        if ch not in "/'\"`":
            i = _CODE_RUN.match(script, i).end()
        elif ch == "/" and nxt == "/":
            j = script.find("\n", i)
            i = n if j < 0 else j
        elif ch == "/" and nxt == "*":
            j = script.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif ch in ("'", '"'):
            i = _quoted_end(script, i + 1, ch) + 1
        elif ch == "`":
            i = _template_end(script, i + 1) + 1
        elif ch == "/" and _regex_may_start(script, i):
            j, in_class = i + 1, False
            while j < n and script[j] != "\n" and (in_class or script[j] != "/"):
                if script[j] == "\\":
                    j += 1
                elif script[j] == "[":
                    in_class = True
                elif script[j] == "]":
                    in_class = False
                j += 1
            if j < n and script[j] == "/":
                blanks.append((i + 1, j))
                i = j + 1
            else:
                i += 1
        else:
            i += 1
    if not blanks:
        return script
    pieces: list[str] = []
    last = 0
    for a, b in blanks:
        pieces.append(script[last:a])
        pieces.append("x" * (b - a))
        last = b
    pieces.append(script[last:])
    return "".join(pieces)


def emitted_legs(script: str) -> list[EmittedLeg]:
    """One `EmittedLeg` per `agent(` call site, in source order; a templated label keeps its literal prefix."""
    scrubbed = scrub(_mask_regex_literals(script))
    legs: list[EmittedLeg] = []
    for m in _AGENT_CALL_SITE.finditer(scrubbed):
        open_paren = m.end() - 1
        close = _find_matching_paren(scrubbed, open_paren)
        s_args, r_args = scrubbed[open_paren:close], script[open_paren:close]
        legs.append(
            EmittedLeg(
                label=_label(s_args, r_args),
                phase=_string_option(s_args, r_args, "phase"),
                agent_type=_string_option(s_args, r_args, "agentType"),
                model=_string_option(s_args, r_args, "model"),
                effort=_effort_option(s_args, r_args),
                prompt=_literal_prefix(r_args[1:]),
            )
        )
    return legs


_UNFOLDED_OP_RELAY_TYPE = "coordinator:op-relay"
_UNFOLDED_LABELS = frozenset({"late-rows-read"})
_UNFOLDED_PREFIXES = ("place-",)


def refuse_unfolded_legs(workflow: str, script: str) -> list[str]:
    """One message per composed leg that must fold into another: a `place-` leg, `late-rows-read`, or an
    op-relay leg with no floor declaration for `workflow`. Empty means the script is clean; the caller raises."""
    from coordinator_core.ops.dispatch_emit.prompt_fragments import _DEF_RE

    labels = dict(_DEF_RE.findall(script))
    refused: list[str] = []
    for leg in emitted_legs(script):
        label = _literal_prefix(labels.get(leg.label, "")) or leg.label
        if label.startswith(_UNFOLDED_PREFIXES) or label in _UNFOLDED_LABELS:
            refused.append(f"{workflow}: leg {label!r} is a sub-minute model leg and must fold into another leg")
        elif leg.agent_type == _UNFOLDED_OP_RELAY_TYPE:
            decl = lookup(workflow, label)
            if decl is None or not decl.runtime_floor:
                refused.append(f"{workflow}: op-relay leg {label!r} has no floor declaration and must fold into another leg")
    return refused


def lookup(workflow: str, label: str) -> Optional[LegDecl]:
    for decl in REGISTER:
        if decl.workflow == workflow and decl.label == label:
            return decl
    return None
