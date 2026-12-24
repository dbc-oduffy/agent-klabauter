"""
coordinator_core.ops.plan_status_transition — plan-lifecycle status stamp (stamp-implemented).

Purpose: native Python port of coordinator-content-repo coordinator/bin/plan-status-transition.js —
the authorized writer of a plan's ``status:`` frontmatter field when a plan finishes
execution. Deliberately thin, single-verb CLI (mirrors the JS oracle's own framing:
a plan's lifecycle has exactly one mutating transition today, not the multi-verb
machinery handoffs/memos need).

Usage (argv, mirrors the node CLI verbatim):
    plan-status-transition stamp-implemented --plan <path>
    plan-status-transition stamp-implemented --plan <path> --override-reason "<why>"
    plan-status-transition stamp-implemented --plan <path> --falsifier-verdict pass \\
        --falsifier-output "<observation>" --prose "<observation tied to the criterion, naming HEAD sha>"
    plan-status-transition stamp-implemented --plan <path> --decision-record <committed-DR-path>
    plan-status-transition stamp-superseded --plan <path> --by <successor-plan-path>
    plan-status-transition stamp-reopened --plan <path> --reason "<why>"
    plan-status-transition stamp-blocked --plan <path> --reason "<why>"
    plan-status-transition stamp-unblocked --plan <path>
    plan-status-transition stamp-abandoned --plan <path> --reason "<why>"
    plan-status-transition stamp-landed --plan <path> --reason "<why>" [--no-commit]
    plan-status-transition stamp-deferred --plan <path> --reason "<why>" [--no-commit]
    plan-status-transition stamp-unstaled --plan <path> [--no-commit]
    plan-status-transition <any verb above> ... --check

``--check`` writes nothing: it exits with the apply's own refusal and exit code, or 0 saying
what would be stamped (commit and cascade are not evaluated).

``--override-reason`` (2026-08-10, cross-repo memo example-retrieval-repo-em-close-out-
stamps-implemented-without-reading-the-ac-table.md): an explicit,
self-documenting override of `stamp-implemented`'s own completeness verdict
(the AC-open-rows advisory `_ac_open_rows_warning` prints -- advisory only,
never a gate, per the binding contract at `state/cross-repo/archive/2026-
08-27-coordinator-content-repo-em-ac-table-disposition.md`: "It reports and never
blocks... The emission names the table's advisory standing") -- the sanctioned
successor to two independently-invented, mutually-divergent frontmatter
spellings (`status_stamped_by`/`status_stamped_reason` in one repo,
`status_stamped_by_hand` in another) a hand-edit introduced when this op had
no supported override path at all. A REQUIRED, non-empty reason string, not
a bare boolean `--force` -- see `_stamp_implemented`'s "Completeness-verdict
override" note for the field shape written (`status_override_by`,
`status_override_reason`, `status_override_at`) and why insertion order is
reversed. Omitting the flag leaves behaviour byte-for-byte unchanged from
before this addition: no new refusal, no new field, nothing silently
loosened. The live-foreign-holder refusal (`_refuse_if_live_foreign_holder`)
and the locked-write/commit-ownership machinery are UNCHANGED and still run
in full on this path -- the override only ever concerns the completeness
verdict, never who may hold the write. Rejected outright on
`stamp-superseded` (see `main()`): that verb asserts no completeness at all,
so there is nothing there for the flag to override.

Since P129-C1, this flag does NOT discharge the separate goal-falsifier
refusal `_stamp_implemented` now evaluates before the flip (see that
function's own docstring) -- that refusal's only escape is an existing
`status_override_by`/`_reason`/`_at` attestation bound to the plan's
current body sha (AC19, the same trio close-out's own gate reads). The two
escapes share field names but never discharge each other: giving
`--override-reason` on a plan that already carries that trio is itself
refused (the second-override-trio refusal), because the flag's own write
below has no collision check against fields it does not own.

NOTE (schema declaration, out of this change's scope): `status_override_by`
/ `status_override_reason` / `status_override_at` are written here but NOT
yet declared in the vendored `coordinator_core/frontmatter/schemas/
plan.schema.json` -- that file was outside this change's authorized file
scope (`coordinator_core/ops/plan_status_transition.py` +
`coordinator_core/ops/tests/` only). `plan.schema.json` has no
`additionalProperties: false` at the top level, so these fields validate
today without a schema entry, but they are UNDOCUMENTED there. Flagged for
a follow-up schema-declaration edit, not silently skipped.

``stamp-superseded`` (C2, docs/plans/2026-08-06-<this-plan>.md): the second
authorized writer of a plan's ``status:`` field, added because ``implemented``
is machine-derivable from git evidence while ``superseded`` is not -- it
requires naming WHAT superseded a plan, which is human/EM judgment this op
cannot infer. See ``_stamp_superseded``'s own docstring for the full
contract; it deliberately requires ``--by`` and refuses without it (no
inference from ``folded_into_workstream`` or any other field), is not
reachable from any sweep/cascade/ceremony tail, and is not present in the
(now-deleted) node oracle this module ports from -- see "Divergence from the
node oracle" below.

Divergence from the node oracle (2026-08-06, C2): ``plan-status-transition.js``
no longer exists on disk in coordinator-content-repo (see cross-repo/archive/2026-07-22-
Agent-klabauter-em-plan-status-transition-wired-node-spawn-gone.md -- it was
declared deletable once this module's ``stamp-implemented`` had zero
remaining agent-klabauter callers routed through it). There is therefore no live
oracle to hold byte-parity against for ``stamp-superseded``; this verb is
Agent-klabauter-native by construction, not a port. Flagged for the EM/PM, not
decided silently here.

The ``stamp-implemented`` verb performs an atomic replace-not-append flip of the
plan's ``status:`` field to ``implemented``:
  - status in {draft, reviewed, approved, executing} -> replaced with 'implemented'
  - status in {implemented, superseded, abandoned, deferred} -> NO-OP, exit 0
    (idempotent re-run + respects terminal/deferred states -- does not resurrect
    a plan someone deliberately marked abandoned/deferred/superseded)

Halt-safety note: this CLI does NOT special-case 'executing' -- executing->implemented
DOES flip here. Any halt-mid-execution safety property belongs at the calling seam
(the thing that decides whether it's safe to declare a plan done), not this writer.

Exit codes:
    0 -- transition applied (cascade clean or nothing to cascade) OR
         already-at-target/terminal no-op
    1 -- error (bad args, missing --plan, file not found, missing/unparseable frontmatter)
    2 -- transition applied, but the terminal-state cascade (see below) resolved no
         downstream artifact -- the flip itself succeeded; the cascade needs attention.

Byte-parity with the node oracle (`coordinator/bin/plan-status-transition.js`) held through
2 -- superseded by the docs/plans/2026-08-04-terminal-state-propagation-join-keys.md § C6
Addendum (Q4, PM-ratified 2026-08-04): hanging a cascade off this CLI's `main()` retires
that claim deliberately -- this is now the true single writer both DoE's polyglot
trampoline and agent-klabauter's own ceremony callers meet at, so it owns the third outcome above.

Port source: coordinator/bin/plan-status-transition.js (coordinator-content-repo)
Parity oracle: coordinator-content-repo coordinator/bin/plan-status-transition.js (node, hand-run
    golden-oracle diff during port -- not the coordinator/bin/plan-status-transition.test.js
    file, which was not re-run by this port).

Negative-spec:
    - Does NOT do a full YAML parse -- uses the shared text-based frontmatter
      primitives (split_frontmatter/read_fm_field/replace_fm_field/rebuild), the
      same module handoff_transition.py and memo_transition.py already share --
      byte-identical rebuild behavior with the node oracle's own splitFrontmatter/
      readFmField/replaceFmField (bin/lib/schema.js), not a re-derivation.
    - No @register_op / no registry wiring -- this is a plain module with a
      main(argv) CLI entry point, called by the DoE-side polyglot trampoline via
      direct in-process import (template-variant #1: safe-leaf early-win port),
      NOT a JSON-RPC op. See docs/wiki (coordinator-content-repo) port template for the
      direct-import-vs-registered-op discriminator.
    - RETIRED (2026-08-04, C6 Addendum Q4, PM-ratified): "no locking, single-writer,
      not a concurrent-mutation hot path" no longer holds now that a successful
      non-no-op flip fires the terminal-state cascade (deliverable.cascade_terminal)
      off this module's own main() -- both DoE's polyglot trampoline and agent-klabauter's
      ceremony callers meet here, so the plan's own flip write now routes through
      coordinator_core.locked_write.locked_rmw exactly like every other lifecycle
      frontmatter mutator in this repo (handoff_transition.py's _claim/_unclaim/_ship,
      etc.) -- see _stamp_implemented.

Commit ownership (2026-08-05): a real (non-no-op) flip is committed by THIS op,
scoped to exactly the plan path it just wrote, immediately after the write lands
(``_commit_plan_flip``, called from ``_stamp_implemented``). Writer-commits
shape: the write and its commit land together so the op never exits with the
stamp left as an unswept dirty working-tree edit. Only fires on the
fallback-plain-write branch's/``locked_rmw`` branch's real flip
(``_state["flipped"]``) AND when a git repo was resolved for the plan path
(``git_common_dir``/``worktree_root`` both non-None) -- the dry-run
scratch-copy branch (plan path outside any git worktree) never reaches a
commit attempt, by the same reasoning `_run_cascade` already documents for
that branch.

No-worktree-read commit (2026-08-06, C3, DR-272 Defect 1): commits now route
through ``coordinator_core.ops.ceremony.git_native.commit_authored_content``
(C2), not ``commit_scoped``. This op is DEFINITELY-MULTI-WRITER
(``completion_ops.py``'s ``completion.reconcile_commits``/``plan.append_session``
write the same plan files with no lock at all), so ``commit_scoped``'s AGREE
branch -- which stages and commits whatever is currently on the worktree path
-- could silently absorb a foreign edit that lands on the plan path between
this op's lock release and its commit call. ``commit_authored_content`` never
reads the worktree on ``path``; it only ever commits the exact ``content``
bytes handed to it -- ``locked_rmw``'s own return value on the fresh-write
branch (``written_text``), or the lock-held, re-validated on-disk text on the
resume branch (see ``_read_and_validate_resume_content`` -- THE RESUME BRANCH
HAS NO AUTHORED BYTES: those bytes were authored by a previous invocation,
never this one, so they are re-validated against this op's own terminal
state, ``status: implemented``, before being committed under this op's name).

Stranded-flip resume (2026-08-05, code-reviewer Finding 1, c6169575 review):
a commit-failure on a real flip is NOT the end of the story -- the write
already landed on disk before the commit was attempted, so a failed commit
leaves `status: implemented` stranded, uncommitted. Rather than gate solely
on "did THIS invocation flip the file" (which would make the very next
invocation read the now-frozen status and silently no-op forever, never
recovering the stranded write), the terminal/no-op branch also checks
whether the plan path is currently dirty in git (`_plan_path_dirty`) and,
if so, attempts the commit anyway -- reporting it distinctly ("committed the
stranded write now") from a genuine terminal no-op so a caller/ceremony can
tell the two apart.

DR-211 (`docs/decisions/DR-211-fleet-op-substrate-write-boundary.md`) D1 is
the standing category precedent this extends -- writer-side commit
ownership of coordinator substrate -- NOT a DR that already covers this op:
DR-211 ratifies `fleet.*` specifically (D1's "Ops sanctioned" list) and does
not itself admit `plan_status_transition`. The commit mechanism used here
(`git_native.commit_scoped`, the same D3-descended computed-selector every
other writer-commits site in this repo now uses) already satisfies D3's
FORWARD/FORWARD-B/REVERSE analysis without a bespoke re-derivation.

Byte-parity retirement note (2026-08-04, PM-ratified, see the Deviation
paragraph above): the repo-wide byte-parity obligation to the node oracle's
`splitFrontmatter`/`readFmField`/`replaceFmField` primitives and this CLI's
own stdout lines is what still survives -- a git commit of the already-
written plan file perturbs neither. The commit-failure diagnostic added
below is a NEW stderr line reached only on a git-commit failure; it does not
alter any existing stdout line the node-oracle byte-parity obligation, while
it held, ever covered.

``stamp-reopened`` (2026-08-16, PM-authorized directly, no plan file — see
this op's own git history for the dispatch that added it): the THIRD
authorized writer of a plan's ``status:`` field, and the only one that moves
a plan OUT of a frozen status. It exists to repair a since-fixed defect: a
now-closed gate could stamp a plan ``status: implemented`` (a member of
``_FROZEN_STATUSES``, terminal-by-convention) while its own plan-tasks spine
still carried row(s) at ``disposition: open`` — a corpus scan found 18 such
plans, and because ``implemented`` is frozen, nothing could ever move them
off that false-clean status again. The defect that produced this is fixed
(no NEW plan can be mis-stamped this way), but the engine had no way to
LEAVE the state by design; this verb is the exit, not a new way in.

Root cause the freeze rationale itself misses: ``_FROZEN_STATUSES`` exists
to protect HUMAN-DECLARED judgments (``abandoned``, ``deferred``,
``superseded`` — see ``_stamp_superseded``'s own docstring) from being
silently overwritten by this op's own machine-derived flip logic.
``implemented`` is the one member of that set THIS OP WRITES ITSELF — a rule
authored to guard a human's word is, for that one member, guarding this
op's own prior machine-derived output instead. ``stamp-reopened`` is scoped
to repairing exactly that one member, and only when the spine itself
disagrees with it (see the precondition-gate below) — it does not touch
``abandoned``/``deferred``/``superseded`` at all.

Negative-spec (the scope limits are the load-bearing half of this verb):
  - Moves ``implemented -> landed`` and NOTHING ELSE. There is no generic
    ``--to <status>`` flag and none will be added here — ``plan.schema.json``
    already defines ``landed`` as "every chunk's code is on the branch, but
    not every spine row has reached a disposition yet... NOT terminal",
    which is exactly the true state a false-``implemented`` plan with open
    spine rows is actually in; a plan reopened to ``landed`` re-stamps to
    ``implemented`` again by the ORDINARY ``stamp-implemented`` path, once
    (and only once) its spine rows resolve. Widening this verb's target set
    (``implemented -> draft``/``executing``, or any other pair) is
    reintroducing the false-clean this verb exists to repair — a status this
    op can move ANYWHERE is no longer evidence of anything.
  - Never reachable from a sweep, cascade, or ceremony tail — mirrors
    ``stamp-superseded``'s identical negative-spec below verbatim. No
    ``@register_op``, no registry entry, no caller anywhere in this module
    or its siblings invokes it programmatically. One plan at a time, with a
    stated reason, typed by a human/EM — never looped over the corpus by an
    automated sweep, however well-intentioned; a sweep that reopens 18
    plans unattended is the same failure mode as the gate that closed them
    wrongly in the first place, just pointed the other way.
  - Precondition-gated on a COMPUTED verdict
    (``directives_spine_worklist.compute_open_spine_row_gate``), never on
    the caller's bare assertion that a plan is wrongly stamped — see
    ``_stamp_reopened``'s own docstring for why a second, bespoke oracle is
    not written here.
  - Does NOT walk back the original cascade (see "Reverse cascade" below) —
    only reports the inconsistency it leaves behind.

Reverse cascade — report, never auto-reverse (2026-08-16): the ORIGINAL
false flip fired ``_run_cascade``, which may have advanced downstream
``state/handoffs/*.md``/sizing artifacts believing the plan's work was
fully done. Reopening the plan does not, and must not, walk any of that
back — precedent (commit ``2c5c7f907``) already ruled that artifacts
describing work that genuinely landed stay as they are; a handoff/sizing
that advanced is not FALSE just because its governing plan's own status
was. ``_stamp_reopened`` detects any live governing handoff (reusing
``_find_governing_handoff_paths``, the same reverse-join
``_refuse_if_live_foreign_holder`` already uses — not a second lookup) and
prints it as an advisory inconsistency note; it never mutates the handoff.

Path containment (2026-08-06, C2a, docs/plans/2026-08-06-writer-side-commit-
ownership-lock-gap.md): until this addition, this op had NO containment
guard of any kind -- it flipped `status:` and committed ANY path the caller
named, provided the file carried parseable frontmatter, unlike its sibling
ops `queue_close` (`contained_path`) and `memo_transition`
(`_containment_check`). This op is about to be handed a strictly more
powerful commit primitive (C2's no-worktree-read entrypoint) than the
`commit_scoped` it uses today -- a guardless op plus a more powerful commit
primitive is a materially different exposure, which is why C2a promotes
this from a previously-deferred item into the active spine ahead of C3.
`_stamp_implemented` now checks `--plan` against `coordinator_core.ops.
_path_guard.contained_path`, mirroring `queue_close`'s call site verbatim
(``contained_path(candidate, [allowed_root])``), with the resolved git
worktree root itself as the sole allowed root -- unlike `queue_close`
(one fixed well-known directory, `state/improvement-queue/`), a plan
document has no single conventional subdirectory this op can assume
(existing callers/tests exercise `--plan` pointed at arbitrary paths
inside the repo, not only `docs/plans/`), so the guard's containment
domain is the whole worktree: still closes off the caller-supplied-path
blast-radius this op's own family already guards against (a fat-fingered
absolute path landing a status flip + commit somewhere entirely outside
the repo), without narrowing what a legitimate `--plan` value may already
be. Only enforced when a git worktree was actually resolved for `--plan`:
the pre-existing no-repo fallback branch (a dry-run scratch copy
deliberately materialized outside any git worktree, see the "No
resolvable git repo root" comment below) has no worktree root to check
against, and is untouched.
"""

from __future__ import annotations

MUTATES = ["docs/plans/*.md"]  # flips any caller-supplied --plan file's status: frontmatter field (data-dependent target)

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional

import yaml

from coordinator_core.frontmatter.primitives import (
    canonical_body_sha,
    insert_fm_field,
    read_fm_field,
    read_fm_field_unquoted,
    read_fm_nested_field,
    rebuild,
    remove_fm_field,
    stamp_approved_body_sha,
    check_approved_body,
    APPROVED_BODY_CHANGED,
    replace_fm_field,
    split_frontmatter,
    unquote_yaml_scalar,
    write_fm_nested_field,
)
from coordinator_core import plan_completion_ledger as _ledger
from coordinator_core.ops._path_guard import contained_path
from coordinator_core.session.output_tree_layout import iter_dir_entries, locate
from coordinator_core.temp_layout import managed_tempdir
from coordinator_core.ops.ceremony import git_native
from coordinator_core.wire_paths import rel_id
from coordinator_core.atomic_replace import atomic_write_bytes

_PROG = "plan-status-transition"


def _write_plan_atomic(plan_path: str, text: str) -> None:
    """Replace the plan file with `text` via same-directory temp + os.replace.

    Trap: never open the plan in "w" mode -- an interrupted write leaves a
    zero-byte plan. Bytes are encoded without newline translation, matching
    the prior newline="" text-mode write.
    """
    atomic_write_bytes(plan_path, text.encode("utf-8"))

# YAML comment start: a `#` preceded by whitespace (space or tab). A `#` not
# preceded by whitespace is a literal character, not a comment start -- this
# lookbehind mirrors that rule exactly (single line value, so no MULTILINE
# needed -- read_fm_field already isolates one line's worth of value text).
_TRAILING_COMMENT_RE = re.compile(r'(?<=[ \t])#.*$')


def _strip_unquoted_trailing_comment(raw: Optional[str]) -> Optional[str]:
    """Strip a YAML-legal trailing inline comment from an UNQUOTED scalar.

    ``read_fm_field`` returns the raw on-disk text after ``key:``, so a line
    like ``status: executing  # authorized 2026-07-21`` yields the raw value
    ``"executing  # authorized 2026-07-21"`` -- YAML itself parses this as
    just ``executing`` (a ``#`` preceded by whitespace starts a comment that
    runs to end-of-line), but nothing upstream of this function strips it,
    so the value silently misses both ``_FROZEN_STATUSES`` and
    ``_FLIPPABLE_STATUSES`` and the CLI fail-louds on an otherwise-valid plan.

    Only strips when the value is UNQUOTED -- a quoted scalar
    (``status: "draft"`` / ``status: 'draft'``) has its quotes protecting
    everything inside, including any literal ``#``; this function leaves
    quoted values untouched and defers entirely to ``unquote_yaml_scalar``
    for those (order of operations: comment-strip first, unquote second, and
    this function is a no-op on anything that looks quoted so the two never
    fight over the same text).

    Negative-spec: does not STRIP a comment trailing a *closing* quote (e.g.
    ``"draft"  # note``) -- full quote-tracking (mirroring
    ``schema.js:stripInlineComment`` in coordinator-content-repo) is out of scope for this
    bounded, module-local fix. Left untouched here (returned verbatim, comment
    included), that shape is detected and fail-louded with a clear diagnostic
    by the caller (``_stamp_implemented``) rather than surfaced as a garbled
    "unexpected current status" -- see the caller's quoted-scalar-plus-
    trailing-comment check, immediately after this function is called.
    """
    if raw is None:
        return raw
    if raw.startswith("'") or raw.startswith('"'):
        return raw
    return _TRAILING_COMMENT_RE.sub('', raw).rstrip()


# Question answered (C8b rename, 2026-07-27): "is this status frozen against
# the stamp-implemented flip?" (flippability) -- i.e. does `stamp-implemented`
# treat the plan's current status as a no-op rather than mutating it. This is
# NOT the same partition as the other "terminal"-named sets elsewhere in the
# codebase, and none of them are expected to agree:
#   - lifecycle_constants.PLAN_ARCHIVABLE_STATUS (alias: PLAN_TERMINAL_STATUS)
#     answers "can this plan's file be git-mv'd into archive/?" (archivability)
#     -- 'deferred' is deliberately excluded there but included here.
#   - ops.records_query.liveness()'s plan branch answers "what LIVE/BLOCKED/
#     DONE cockpit bucket does this status fall into?" -- 'deferred' maps to
#     BLOCKED there, not into a single terminal/non-terminal bucket.
# Three defensible, independent answers to three different questions about a
# plan's status, not a bug. Plan: 2026-07-27-plan-line-item-resolution-model.md § C8b.
_FROZEN_STATUSES = frozenset({"implemented", "superseded", "abandoned", "closed", "deferred"})
# `blocked` (C1, docs/plans/2026-09-23-plan-blocked-state.md) is deliberately
# in NEITHER this set NOR `_FLIPPABLE_STATUSES` below: it is non-terminal (an
# approved plan held by something outside it), and `stamp-unblocked` is its
# only exit -- every other rung verb refuses it through the generic
# "unexpected current status" branch each already has, with no new code.
# Ordered list (not just a set) -- the error message below reproduces this exact
# insertion order verbatim, matching the node oracle's `[...FLIPPABLE_STATUSES]`
# (a JS Set iterates in insertion order; Python frozenset does not).
# 'landed' (C8a, plan-line-item-resolution-model, D9) sits between 'executing' and
# 'implemented' in the schema enum -- it is NOT terminal (spine rows may still be
# open) and IS flippable to 'implemented' once resolution completes, so it is
# placed in that same slot here.
_FLIPPABLE_STATUSES_ORDER = ["draft", "reviewed", "approved", "executing", "landed"]
_FLIPPABLE_STATUSES = frozenset(_FLIPPABLE_STATUSES_ORDER)

# Mirrors execute_plan_assemble.close_out_and_stamp._CLOSE_OUT_PARTIAL_FIELD
# (same literal, not imported -- that module imports THIS one, so the
# reverse import would cycle). `_stamp_implemented`'s already-terminal
# no-op branch below is the ONLY other writer that ever needs this name;
# every other close-out reader/writer of the field lives in that module.
_CLOSE_OUT_PARTIAL_FIELD = "close_out_last_partial"


def repair_absent_approved_stamp(text: str) -> str:
    """`text` with `approved_body_sha` stamped when status is exactly `approved` and the
    stamp is ABSENT; otherwise `text` unchanged. A present stamp, right or wrong, is
    never touched (that is `restamp`'s job), and `executing` or later is never repaired."""
    split = split_frontmatter(text)
    if split is None:
        return text
    status = _strip_unquoted_trailing_comment(read_fm_field(split.fm_text, "status"))
    status = unquote_yaml_scalar(status) if status is not None else status
    if status != "approved" or read_fm_field_unquoted(split.fm_text, "approved_body_sha"):
        return text
    return stamp_approved_body_sha(text)


class _Opts:
    __slots__ = (
        "verb", "plan", "by", "override_reason", "reason", "findings",
        "falsifier_verdict", "falsifier_output", "prose", "no_commit", "ship_sha",
        "ledger_met", "cascade", "decision_record", "check",
    )

    def __init__(
        self,
        verb: Optional[str],
        plan: Optional[str],
        by: Optional[str] = None,
        override_reason: Optional[str] = None,
        reason: Optional[str] = None,
        findings: Optional[str] = None,
        falsifier_verdict: Optional[str] = None,
        falsifier_output: Optional[str] = None,
        prose: Optional[str] = None,
        no_commit: bool = False,
        ship_sha: Optional[str] = None,
        ledger_met: Optional[str] = None,
        cascade: bool = True,
        decision_record: Optional[str] = None,
        check: bool = False,
    ) -> None:
        self.check = check
        self.decision_record = decision_record
        self.cascade = cascade
        self.no_commit = no_commit
        self.ship_sha = ship_sha
        self.ledger_met = ledger_met
        self.falsifier_verdict = falsifier_verdict
        self.falsifier_output = falsifier_output
        self.prose = prose
        self.verb = verb
        self.plan = plan
        self.by = by
        self.override_reason = override_reason
        self.reason = reason
        self.findings = findings


class _CliError(Exception):
    """Raised for any fail-loud CLI condition; carries the message to print on stderr."""


#: The `stamp-implemented`-only flags that record `exit_criterion_met` (see
#: `_exit_criterion_met_block`). Parsed generically like `--by`/`--reason`;
#: `main()` rejects them out-of-verb.
_EXIT_CRITERION_FLAGS = {
    "--falsifier-verdict": "falsifier_verdict",
    "--falsifier-output": "falsifier_output",
    "--prose": "prose",
}

#: `plan.schema.json` `exit_criterion_met.falsifier_output.maxLength`.
_FALSIFIER_OUTPUT_MAX = 4096


def _parse_args(argv: List[str]) -> _Opts:
    """Parse argv (post-program-name, i.e. sys.argv[1:] equivalent).

    Mirrors the node oracle's parseArgs(process.argv) contract, but takes argv
    already stripped of the interpreter/script-path pair (this module's main()
    receives argv the same way handoff_gate_aging.main() does -- args only).

    ``--by`` (C2, ``stamp-superseded`` only) is parsed generically here rather
    than gated on ``verb`` -- ``stamp-implemented`` simply never receives it,
    and rejecting an out-of-verb flag is `main()`'s job, not the parser's,
    mirroring how `--plan` itself is unconditionally recognised regardless
    of verb.

    ``--override-reason`` (2026-08-10, cross-repo memo
    2026-08-10-example-retrieval-repo-em-close-out-stamps-implemented-without-reading-
    the-ac-table.md) is parsed the same way, generically, for the same
    reason: gating an out-of-verb flag belongs to `main()`, not the parser
    (see the rejection there for `stamp-superseded`).

    ``--reason`` (2026-08-16, `stamp-reopened` only) is parsed the same
    generic way, for the same reason -- `stamp-reopened` requires it
    (see `_stamp_reopened`), and `main()` rejects it out-of-verb, mirroring
    `--by`/`--override-reason` above.

    ``--findings`` (C6a, `stamp-review-verified` only, docs/plans/2026-08-20-
    the-rungs-get-writers.md) is parsed the same generic way, for the same
    reason -- `stamp-review-verified` requires it (see
    `_stamp_review_verified`; a review-trail PATH, not a bare count), and
    `main()` rejects it out-of-verb, mirroring `--by`/`--override-reason`/
    `--reason` above.
    """
    verb = argv[0] if argv else None
    opts = _Opts(verb=verb, plan=None)
    i = 1
    while i < len(argv):
        a = argv[i]
        if a == "--plan":
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            opts.plan = argv[i]
        elif a == "--by":
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            opts.by = argv[i]
        elif a == "--override-reason":
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            opts.override_reason = argv[i]
        elif a == "--reason":
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            opts.reason = argv[i]
        elif a == "--findings":
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            opts.findings = argv[i]
        elif a == "--check":
            opts.check = True
        elif a == "--no-commit":
            opts.no_commit = True
        elif a == "--no-cascade":
            opts.cascade = False
        elif a == "--ship-sha":
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            opts.ship_sha = argv[i]
        elif a == "--decision-record":
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            opts.decision_record = argv[i]
        elif a == "--ledger-met":
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            opts.ledger_met = argv[i]
        elif a in _EXIT_CRITERION_FLAGS:
            if i + 1 >= len(argv):
                raise _CliError(f"flag requires a value: {a}")
            i += 1
            setattr(opts, _EXIT_CRITERION_FLAGS[a], argv[i])
        else:
            raise _CliError(f"unknown argument: {a}")
        i += 1
    return opts


#: Closed two-kind registry (AC1). The handler's own kind registry
#: (`deliverable_cascade._KIND_REGISTRY`) is closed at exactly these two names
#: and `_kind_descriptor` raises fail-loud on anything else -- enumerated here
#: rather than introduced as a plugin seam, per the plan's anti-scope.
_CASCADE_TARGET_KINDS = ("handoff", "sizing")


_OPEN_SIZING_STATUSES = ("sized", "routed")


def _cited_sizing_open(plan_path: str) -> bool:
    """True when the plan's `sizing_object:` names a sizing still sized/routed.

    One frontmatter read and one YAML read: the repeat no-op stays free (AC6i), and only a
    plan whose cited sizing never closed pays for the cascade.
    """
    from coordinator_core.archive_stamp import _resolve_repo_root_for

    try:
        split = split_frontmatter(Path(plan_path).read_text(encoding="utf-8"))
    except OSError:
        return False
    rel = (read_fm_field_unquoted(split.fm_text, "sizing_object") or "").strip() if split else ""
    if not rel or rel == "null":
        return False
    worktree, git_common_dir = _resolve_repo_root_for(Path(plan_path))
    if worktree is None or git_common_dir is None:
        return False
    # Sizings live in the main worktree, which is where the cascade itself looks.
    roots = [Path(git_common_dir).parent, Path(worktree)]
    target = next(
        (hit for root in roots if (hit := contained_path(root / rel, roots)) and hit.is_file()), None
    )
    if target is None:
        print(f"{_PROG}: {plan_path} sizing_object {rel} not found under the repo — no re-cascade", file=sys.stderr)
        return False
    try:
        doc = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        print(f"{_PROG}: {plan_path} sizing_object {rel} unreadable ({exc.__class__.__name__}) — no re-cascade", file=sys.stderr)
        return False
    return isinstance(doc, dict) and doc.get("status") in _OPEN_SIZING_STATUSES


def _recascade_due(plan_path: str, cascade: bool, prior_status: Optional[str]) -> bool:
    """True when a no-flip `stamp-implemented` still has a cascade to run."""
    return cascade and prior_status == "implemented" and _cited_sizing_open(plan_path)


def _cascade_if_implemented(plan_path: str, state: dict) -> int:
    """Cascade a plan found already `implemented` whose cited sizing never closed.

    A plan stamped by a hand or bulk edit never passed through the flip branch, so its
    sizing and baton stay open. Every other repeat stamp stays a genuine no-op (AC6i).
    """
    if not _recascade_due(plan_path, state.get("cascade", True), state.get("prior_status")):
        return 0
    return _run_cascade(plan_path, state.get("deliverable_id"))


def _run_cascade(plan_path: str, deliverable_id: Optional[str], ship_sha: str = "") -> int:
    """Fire the shared terminal-state cascade (deliverable.cascade_terminal, C6) once
    per target kind in `_CASCADE_TARGET_KINDS`, after a successful NON-no-op flip to
    status:implemented.

    Guarded on "a flip actually occurred" by construction: the only caller is the
    branch of _stamp_implemented that just wrote a real status change. The idempotent
    no-op path (status already frozen/terminal) never reaches this function, so a
    repeat `stamp-implemented` invocation on an already-implemented plan never
    re-cascades (AC6i) -- unchanged by targeting two kinds, since both runs still
    happen only from that same single non-no-op call site.

    Returns this leg's contribution to the CLI's own exit code (see module docstring):
    0 when the cascade is clean, there was nothing to cascade (no deliverable_id,
    repo-root unresolvable, or the deliverable LEGITIMATELY has no downstream
    artifact of any targeted kind -- `candidates_matched == 0` for every kind, see
    below), or AT LEAST ONE kind advanced something; 2 only when at least one
    targeted kind matched one or more candidates and every one of THOSE was
    refused (AC2) -- the flip itself still succeeded, this is a "needs attention"
    signal, not a reversal of the flip.

    Item 11 (DoE inbox-blitz thread, plan row C12): before this fix, an EMPTY
    cascade -- zero candidates matched for every targeted kind, which is the
    honest "this deliverable never had a downstream artifact of either kind"
    case -- returned exit_code 2 identically to a cascade that matched
    candidates and had every one of them refused. The two cases are not the
    same signal: a refusal means something needs attention (a candidate
    existed and this run could not advance it); a legitimately empty corpus
    means there was nothing to advance at all, and the flip needs no follow-up.
    `deliverable_cascade._handler`'s own result already distinguishes them --
    `candidates_matched == 0` names the empty case, `candidates_matched > 0`
    with nothing advanced names the refused case (see its own docstring's
    "Failure posture") -- so this function reads that field instead of
    treating every non-advancing result alike.
    """
    deliverable_id = (deliverable_id or "").strip()
    target_kinds = _CASCADE_TARGET_KINDS
    if not deliverable_id:
        print(
            f"{_PROG}: {plan_path} carries no deliverable_id — handoff cascade skipped "
            "(join key absent; never falls back to the plan: handoff pointer); "
            "sizings still join on their plan FK",
            file=sys.stderr,
        )
        target_kinds = ("sizing",)

    # Function-local imports: archive_stamp.py imports this module at module level
    # (cs_stamp_plan_implemented), so a module-level import here would cycle.
    from coordinator_core.archive_stamp import _resolve_repo_root_for
    from coordinator_core.ops.deliverable_cascade import cascade_terminal_sync

    # `_resolve_repo_root_for` returns (worktree_root, git_common_dir) -- the SECOND
    # element, bound here, is the git common dir (<worktree>/.git), never the
    # worktree root itself. `deliverable.cascade_terminal`'s own `repo_root` param
    # expects exactly this (its `main_worktree_root(repo_root)` call takes `.parent`,
    # which is only correct when the value passed in IS the common dir -- see that
    # module's own precondition note). Do not rename this back to `repo_root`: that
    # name previously caused a real false-negative (an actual repo root passed where
    # a common dir was expected silently scanned `<parent>/state/handoffs`, found
    # zero candidates, and reported a clean no-op).
    _, git_common_dir = _resolve_repo_root_for(Path(plan_path))
    if git_common_dir is None:
        print(
            f"{_PROG}: could not resolve git repo root for {plan_path} — cascade skipped",
            file=sys.stderr,
        )
        return 0

    # Per-kind results are collected before any "nothing advanced" narration is
    # emitted (AC4): if ANY kind advances, the flip is a clean success and the
    # OTHER kind's empty-corpus result is suppressed entirely -- printing it
    # unconditionally would inject a new stderr line into the handoff-only path
    # that no test, and no prior behaviour, ever produced.
    from coordinator_core.ops.goal_kr_cascade import discharge_goal_kr
    from coordinator_core.session.core import attributable_session_id

    kr_note = discharge_goal_kr(Path(plan_path), Path(git_common_dir).parent)
    if kr_note:
        print(f"{_PROG}: goal cascade: {kr_note}", file=sys.stderr)

    results: List["tuple[str, dict]"] = []
    any_advanced = False
    for target_kind in target_kinds:
        result = cascade_terminal_sync(
            {
                "deliverable_id": deliverable_id,
                "source_kind": "plan",
                "source_path": plan_path,
                "target_kind": target_kind,
                "ship_sha": ship_sha,
                "caller_session_id": attributable_session_id() or "",
            },
            repo_root=git_common_dir,
        )
        results.append((target_kind, result))
        advanced = result.get("advanced", [])
        if advanced:
            any_advanced = True
        for artifact in advanced:
            print(
                f"{_PROG}: cascade advanced {artifact.get('path') or artifact.get('handoff_path')}",
                file=sys.stderr,
            )
        for artifact in result.get("already_advanced", []):
            print(
                f"{_PROG}: cascade left {artifact.get('path')} as is: already advanced",
                file=sys.stderr,
            )
        for artifact in result.get("refused", []):
            print(
                f"{_PROG}: cascade refused "
                f"{artifact.get('path') or artifact.get('handoff_path')}: {artifact.get('reason')}",
                file=sys.stderr,
            )
        # `commit_error` (AC8) landed in
        # this result dict but was never read here; a commit failure with a
        # non-empty `advanced` list returned 0 in silence. Surface it without
        # touching exit_code, which stays keyed off `advanced` alone.
        commit_error = result.get("commit_error")
        if commit_error:
            print(f"{_PROG}: cascade commit failed: {commit_error}", file=sys.stderr)
        # C3: commit_notice carries a landed commit's own non-empty stderr
        # (e.g. commit_scoped's private-index-branch exclusion notice) --
        # mutually exclusive with commit_error, printed with a distinct,
        # non-failure framing word so a notice is never mistaken for an error.
        commit_notice = result.get("commit_notice")
        if commit_notice:
            print(f"{_PROG}: cascade commit note: {commit_notice}", file=sys.stderr)

    if any_advanced:
        return 0

    # Item 11: an empty cascade -- zero candidates matched, for every targeted
    # kind -- is a legitimate "this deliverable has no downstream artifact"
    # outcome, not a failure. Only a result that matched one or more
    # candidates and still advanced none of them (every candidate refused) is
    # the "needs attention" signal exit_code 2 exists to carry.
    any_matched = any(result.get("candidates_matched", 0) for _target_kind, result in results)
    if not any_matched:
        print(
            f"{_PROG}: {plan_path} — cascade resolved no downstream artifact for any "
            f"targeted kind ({', '.join(target_kinds)}); the deliverable "
            "legitimately has none — flip succeeded, no follow-up needed",
            file=sys.stderr,
        )
        return 0

    for target_kind, result in results:
        if result.get("exit_code") != 0:
            refused = result.get("refused") or []
            detail = result.get("error")
            if refused:
                detail = f"{detail}; " + "; ".join(
                    f"{a.get('path') or a.get('handoff_path')}: {a.get('reason')}"
                    for a in refused
                )
            elif result.get("candidates_matched", 0):
                detail = (
                    f"{target_kind}: {len(result.get('already_advanced') or [])} already "
                    f"advanced, {len(result.get('unreadable') or [])} unreadable"
                    + ("; scan incomplete" if result.get("scan_incomplete") else "")
                )
            print(
                f"{_PROG}: cascade resolved no downstream artifact for {plan_path}: "
                f"{detail}",
                file=sys.stderr,
            )
    # Trap: a re-stamp of an implemented plan is a no-op and never re-cascades,
    # and archival moves the plan next, so this line is the only retry route.
    for target_kind, result in results:
        if (
            result.get("candidates_matched", 0)
            and not result.get("advanced")
            and result.get("refused")
        ):
            params = json.dumps({
                "deliverable_id": deliverable_id,
                "source_kind": "plan",
                "source_path": plan_path,
                "target_kind": target_kind,
                **({"ship_sha": ship_sha} if ship_sha else {}),
            })
            print(
                f"{_PROG}: retry once the refusal clears: "
                f"coordinator-invoke deliverable.cascade_terminal '{params}'",
                file=sys.stderr,
            )
    return 2


def _archive_stamped_plan(
    plan_path: Path, worktree_root: Path, common_dir: Path
) -> "tuple[Optional[str], List[dict]]":
    """Archive `plan_path` and any of its sidecars immediately after this op
    just stamped it terminal and committed the flip -- the archival OCCASION
    `coordinator_core.ops.fleet.archive_plans`'s own module docstring names
    as unclosed ("nothing calls `plan_status_transition stamp-implemented`
    on a cadence" was the sweep-side half; this is the writer-side half:
    nothing fired archive_plans.plan_sweep at the moment a plan actually
    went terminal). Composes `archive_plans.plan_sweep` (classification) +
    `_common.archive_and_commit` (the same DR-211 D3/D4 move+commit helper
    `archive_plans._handle_act` already uses) rather than writing a second
    mover, per this chunk's own dispatch brief ("Don't write a second
    mover").

    Runs as a SEPARATE commit from the status-flip commit `_commit_plan_flip`
    already landed immediately before this is called: the flip write goes
    through `commit_authored_content` (exact caller-supplied bytes, no
    worktree read -- see module docstring "No-worktree-read commit"), while
    a plan move is a multi-path tree-delta `archive_and_commit` assembles
    from the worktree/index directly -- there is no shared commit route
    between those two shapes to land in one commit without building a new
    one, which this chunk's brief scopes out ("if they can't [land in one
    commit], commit the move immediately after").

    Own-claim exemption (2026-09-11, example-store-repo-fb defect, verified): the
    stamping session is almost always the SAME session that still holds this
    plan's own execute-plan claim (the ceremony claims the plan one
    directive before it stamps it terminal), so an unexempted `plan_sweep`
    call read that as a live foreign holder and skipped archival on the
    common path, silently -- the plan then sat in `docs/plans/` at a
    terminal status with no message. This function resolves ITS OWN caller's
    session id (`session.core.attributable_session_id`, the same accessor
    `_refuse_if_live_foreign_holder` already uses immediately above in this
    module) and passes it to `plan_sweep` as `exempt_session_id` -- see
    `archive_plans._is_claim_live`'s own docstring for the identity check
    this performs. A DIFFERENT, live session's claim on the same plan still
    blocks archival unchanged; only this op's own in-flight claim is
    exempted, never a foreign one.

    Returns `(None, skipped)` on success (archived, or genuinely nothing to
    archive -- `skipped` names WHY when non-empty: a foreign live claim, a
    destination conflict, the corpus scan racing the write and finding it
    already gone, etc. -- each entry `{"id": ..., "reason": ...}` straight
    off `plan_sweep`'s own `skipped` list, never discarded). Returns
    `(reason, skipped)` on a genuine archival failure -- the caller NEVER
    treats a non-None first element as cause to undo or hide the stamp that
    already landed; both elements are reported (stderr) only.
    """
    import asyncio

    from coordinator_core.ops.fleet._common import archive_and_commit
    from coordinator_core.ops.fleet.archive_plans import (
        _apply_untracked_sidecar_moves,
        _is_sidecar,
        _partition_untracked_sidecars,
        _primary_for_sidecar,
        collect_live_plan_paths,
        plan_sweep,
    )
    from coordinator_core.session.core import attributable_session_id

    try:
        plan_relpath = rel_id(plan_path.resolve(), worktree_root.resolve())
    except ValueError as exc:
        return (
            f"could not resolve {plan_path} as repo-relative to {worktree_root}: {exc}",
            [],
        )

    candidate_ids = [plan_relpath]
    try:
        for p in collect_live_plan_paths(worktree_root):
            if _is_sidecar(p) and _primary_for_sidecar(p) == plan_path.resolve():
                candidate_ids.append(rel_id(p, worktree_root))
    except OSError as exc:
        return f"could not scan docs/plans/ for sidecars of {plan_path}: {exc}", []

    try:
        exempt_session_id = attributable_session_id()
    except Exception:
        exempt_session_id = None

    moves, skipped = plan_sweep(
        worktree_root, common_dir, cap=len(candidate_ids), candidate_ids=candidate_ids,
        exempt_session_id=exempt_session_id,
    )
    if not moves:
        return None, skipped  # nothing archivable right now -- `skipped` names why, if anything

    # A fire-script sidecar is untracked by construction and has no blob for
    # archive_and_commit to repath; it follows its primary by plain rename,
    # only after the primary's commit returns.
    commit_moves, fs_sidecar_moves = _partition_untracked_sidecars(worktree_root, moves)
    failed: List[dict] = []
    if commit_moves:
        subject = (
            f"{_PROG}: archive {len(commit_moves)} plan document(s) "
            f"(archived on the stamp-terminal occasion, not a corpus sweep)\n"
        )
        try:
            _acted, failed = asyncio.run(
                archive_and_commit(worktree_root=worktree_root, moves=commit_moves, subject=subject)
            )
        except Exception as exc:  # noqa: BLE001 -- report, never let archival raise past the stamp
            return f"archive_and_commit raised: {exc}; sidecar rename not attempted", skipped
    if fs_sidecar_moves:
        _fs_acted, fs_failed = _apply_untracked_sidecar_moves(fs_sidecar_moves)
        failed = list(failed) + fs_failed

    if failed:
        return f"{len(failed)} of {len(moves)} move(s) failed: {failed}", skipped
    return None, skipped


def _relpath_for_commit(plan_path: Path, worktree_root: Path) -> "tuple[Optional[str], Optional[str]]":
    """Resolve the plan path's repo-relative id, without ever letting a raw
    ``ValueError`` escape into ``_stamp_implemented`` after the write has
    already landed (code-reviewer Finding 3, c6169575 review).

    ``rel_id`` raises ``ValueError`` when ``plan_path`` is not under
    ``worktree_root`` per ``Path.relative_to`` -- a live possibility when
    ``Path.resolve()`` and git's own ``rev-parse --show-toplevel`` disagree
    on symlink/mount-alias canonicalization (e.g. macOS ``/tmp`` vs
    ``/private/tmp``). Left unhandled, that raises AFTER the status flip is
    already on disk, bypassing the clean "flip succeeded, commit failed"
    stderr contract the rest of this module establishes and producing a raw
    traceback instead.

    Returns ``(relpath, None)`` on success or ``(None, error_message)`` on
    failure -- callers convert the latter into the same
    "succeeded but committing it failed"-shaped stderr line the
    ``commit_result.ok`` check already handles, never a bare traceback.
    """
    try:
        return rel_id(plan_path.resolve(), worktree_root.resolve()), None
    except ValueError as exc:
        return None, (
            f"could not resolve {plan_path} as repo-relative to {worktree_root}: {exc}"
        )


def _plan_path_dirty(worktree_root: Path, relpath: str) -> bool:
    """Return True iff ``relpath`` carries any uncommitted, PREVIOUSLY-TRACKED
    change (staged and/or unstaged) per ``git status --porcelain`` -- the
    stranded-flip detector for Finding 1 (code-reviewer, c6169575 review).

    Deliberately excludes a bare ``??`` (untracked) entry: a plan file that
    was never touched by this CLI and has simply never been committed at
    all (e.g. a fixture seeded directly with ``status: implemented``) must
    still take the genuine terminal no-op branch, not be mistaken for a
    stranded write this CLI itself left behind. A REAL stranded flip from a
    prior run always shows as a MODIFIED entry (staged and/or unstaged),
    never a fresh ``??``, because ``_commit_plan_flip``'s own
    ``commit_scoped`` call stages the path (via its AGREE branch's
    ``git add``) before a commit can fail on it.
    """
    result = git_native.status_porcelain(worktree_root)
    if not result.ok:
        return False
    for line in result.stdout.splitlines():
        if len(line) < 4:
            continue
        code, entry = line[:2], line[3:]
        if code == "??":
            continue
        if entry == relpath or entry.endswith(f" -> {relpath}"):
            return True
    return False


def _head_resolves(worktree_root: Path) -> bool:
    """Return True iff ``worktree_root``'s git repo has a resolvable ``HEAD``
    (i.e. at least one commit exists).

    ``commit_authored_content`` unconditionally requires ``HEAD`` to resolve
    (it runs ``git rev-parse HEAD`` as its first step) -- a brand-new repo
    with zero commits fails that call with a raw git diagnostic
    (``fatal: ambiguous argument 'HEAD'...``). This probe lets the caller
    detect that BEFORE ever attempting the commit, per the "detect before
    flipping the commit path, not after" requirement (2026-08-06, commit-
    authored-content reroute) -- so an operator sees a clear, module-styled
    diagnostic instead of a leaked raw git error.
    """
    return git_native.rev_parse_head(worktree_root).ok


def _plan_tracked_in_head(worktree_root: Path, relpath: str) -> bool:
    """Return True iff ``relpath`` exists in ``HEAD``'s tree.

    ``commit_authored_content`` deliberately refuses a path absent from
    ``HEAD`` (DR-272 § 3.3: it is built for in-place mutation of an
    existing reserved-noun file, not for first-committing a new one -- see
    that function's own docstring, and this module's docstring "No-
    worktree-read commit" section). This probe mirrors that refusal ahead
    of time so ``_stamp_implemented`` can skip the commit attempt cleanly
    rather than surface ``commit_authored_content``'s own raw refusal
    message as if it were a genuine commit failure.
    """
    result = git_native._git(["ls-tree", "HEAD", "--", relpath], cwd=worktree_root)
    return result.ok and bool(result.stdout.strip())


def _uncommittable_reason(worktree_root: Path, relpath: str) -> Optional[str]:
    """Why `stamp-implemented` leaves ``relpath`` uncommitted, or None when it may commit it."""
    if not _head_resolves(worktree_root):
        return "in a git repo with no commits yet (HEAD does not resolve)"
    if not _plan_tracked_in_head(worktree_root, relpath):
        return "not tracked in git (absent from HEAD)"
    return None


def _record_completion(worktree_root: Path, relpath: str, content: str, flip_sha: str) -> None:
    """Append the plan-completion ledger row for a committed completed-status flip and commit
    the ledger path. Never raises and never fails the flip: any failure warns on stderr."""
    try:
        fm = _ledger.frontmatter(content)
        status = read_fm_field_unquoted(fm, "status") or ""
        if status not in _ledger.COMPLETED_STATUSES or not flip_sha:
            return
        row = _ledger.make_row(
            relpath,
            status,
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            flip_sha,
            content.encode("utf-8"),
            _ledger.tshirt(worktree_root, fm),
            _ledger.spine_writes(content),
        )
        ledger_in_head = _plan_tracked_in_head(worktree_root, _ledger.LEDGER)
        ledger_path = _ledger.append_row(worktree_root, row)
        result = _commit_plan_flip(
            worktree_root,
            _ledger.LEDGER,
            f"{_PROG}: record completion of {relpath} ({status})\n",
            ledger_path.read_text(encoding="utf-8"),
            None,
            new_file=not ledger_in_head,
            record_completion=False,
        )
        if not result.ok:
            print(
                f"{_PROG}: completion ledger row for {relpath} appended but not committed: "
                f"{result.stderr}",
                file=sys.stderr,
            )
    except Exception as exc:  # recoverable work is never denied: the flip already landed
        print(f"{_PROG}: completion ledger skipped for {relpath}: {exc}", file=sys.stderr)


def _commit_plan_flip(
    worktree_root: Path,
    relpath: str,
    message: str,
    content: str,
    deliverable_id: Optional[str],
    *,
    new_file: bool = False,
    record_completion: bool = True,
) -> git_native.GitResult:
    """Commit the plan's own status flip, scoped to exactly the plan path
    just written -- the writer-side commit-ownership shape this module's
    docstring "Commit ownership" section documents.

    Uses ``git_native.commit_authored_content`` (C2, DR-272) rather than
    ``commit_scoped`` (2026-08-06, C3, Defect 1): ``content`` is always
    caller-supplied bytes -- either the text ``locked_rmw`` itself returned
    on the fresh-write branch, or the lock-held, re-validated on-disk text
    on the resume branch (see ``_read_and_validate_resume_content``) --
    never a re-read of the worktree at commit time. This closes the
    DEFINITELY-MULTI-WRITER vector `commit_scoped`'s AGREE branch left open
    (``completion_ops.py`` writes the same plan files with no lock at all):
    a foreign unstaged/staged edit landing on this exact path between the
    lock release and the commit call can no longer be silently absorbed
    into this op's own commit, because this entrypoint never reads the
    worktree on ``path`` at all -- it only ever commits the bytes it was
    handed.

    ``relpath``, ``message``, ``content`` and ``deliverable_id`` are all
    precomputed by the caller -- this function no longer resolves the
    repo-relative id itself, so a symlink/mount-alias ``ValueError`` is
    handled once, uniformly, at the call site rather than inside this
    helper. ``deliverable_id`` is passed straight through to
    ``commit_authored_content`` so its trailer tier-0 resolution reads it
    from this op's own already-parsed frontmatter state rather than
    re-opening the committed file itself (DR-272 bound 2).

    Returns the raw ``GitResult`` -- the caller decides how a failure maps
    to this CLI's own exit code (see _stamp_implemented).

    Attribution (state/bug-backlog/2026-08-18-scoped-git-commit-stamps-a-
    foreign-session-id-8d21f0c4e7b9.yaml): no caller of this function has a
    trusted, caller-resolved session identity to hand it -- ``_stamp_
    implemented``'s own ``--by`` flag is rejected outright by ``main()``
    before ``_stamp_implemented`` ever runs (an unauthenticated session-id
    override would let a caller disarm ``_refuse_if_live_foreign_holder``'s
    own-session check), and the other verbs' ``--by`` flags mean something
    else entirely (``_stamp_superseded``'s is a PLAN PATH, not a session
    id) or have no override at all (``_stamp_reopened``). This function
    therefore never passes ``attributed_session_id`` to
    ``commit_authored_content`` and falls through to that function's own
    blind env-var read, same as every other caller of it.
    """
    if new_file and deliverable_id:
        message = f"{message.rstrip()}\n\nDeliverable-Id: {deliverable_id}\n"
    if new_file:
        # commit_authored_new_file attaches no trailers; the message must arrive with them.
        from coordinator_core.git.commit_trailers import apply_missing_trailers

        message = apply_missing_trailers(message, worktree_root, [relpath])
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False, encoding="utf-8",
        dir=managed_tempdir(worktree_root),
    ) as fh:
        fh.write(message)
        msg_path = fh.name
    try:
        commit = (
            git_native.commit_authored_new_file if new_file else git_native.commit_authored_content
        )
        result = commit(
            relpath, content, msg_path, worktree_root, deliverable_id=deliverable_id,
        )
    finally:
        try:
            Path(msg_path).unlink()
        except OSError:
            pass  # best-effort tempfile cleanup; a leaked temp commit-message file is harmless
    if record_completion and result.ok:
        _record_completion(worktree_root, relpath, content, result.commit_sha or "")
    return result


def _validated_resume_text(plan_path: Path, old_text: str) -> str:
    """`old_text` with LF endings when it carries `status: implemented`; raises `MutateAbort` otherwise."""
    from coordinator_core.locked_write import MutateAbort

    text = old_text.replace("\r\n", "\n")
    split = split_frontmatter(text)
    if split is None:
        raise MutateAbort(
            f"{_PROG}: resume commit aborted -- no parseable YAML frontmatter in "
            f"{plan_path} (expected status: implemented)"
        )
    status = read_fm_field(split.fm_text, "status")
    status = _strip_unquoted_trailing_comment(status)
    status = unquote_yaml_scalar(status) if status is not None else status
    if status != "implemented":
        raise MutateAbort(
            f"{_PROG}: resume commit aborted -- {plan_path} no longer carries "
            f"status: implemented on disk (found {status!r}); refusing to commit "
            "unauthenticated content"
        )
    return text


def _dry_run_mutate(opts: _Opts, plan_path: Path, mutate: Callable[[str], str]) -> Optional[bool]:
    """Run a verb's `mutate` over the plan's text without locking or writing.

    Returns whether the apply would write, or None after printing the apply's refusal."""
    from coordinator_core.locked_write import MutateAbort

    try:
        old_text = plan_path.read_text(encoding="utf-8")
        return mutate(old_text) != old_text
    except FileNotFoundError:
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
    except MutateAbort as exc:
        print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
    return None


def _print_would_stamp(opts: _Opts, detail: str, commits: bool, cascades: bool = False) -> None:
    skipped = [name for name, runs in (("commit", commits), ("cascade", cascades)) if runs]
    if skipped:
        detail += f"; {' and '.join(skipped)} not evaluated"
    print(f"{_PROG}: {opts.plan} --check: {detail}")


def _print_check_noop(opts: _Opts, status: Optional[str]) -> None:
    # stderr: stdout is machine-read for the rung verbs.
    print(f"{_PROG}: {opts.plan} --check: no-op, status \"{status}\" — nothing to change", file=sys.stderr)


def _check_stamp(
    opts: _Opts,
    plan_path: Path,
    mutate: Callable[[str], str],
    state: dict,
    worktree_root: Optional[Path],
    target: Optional[str] = None,
) -> int:
    """`--check` for a verb whose only write is its flip. `target` defaults to `state["target"]`,
    which the verb's `mutate` may set."""
    writes = _dry_run_mutate(opts, plan_path, mutate)
    if writes is None:
        return 1
    if not writes:
        _print_check_noop(opts, state["prior_status"])
        return 0
    prior = state["prior_status"]
    target = target or state["target"]
    _print_would_stamp(
        opts,
        f"would stamp frontmatter, status stays \"{prior}\""
        if target == prior
        else f"would stamp status \"{prior}\" → {target}",
        commits=worktree_root is not None and not opts.no_commit,
    )
    return 0


def _check_implemented(
    opts: _Opts,
    plan_path: Path,
    mutate: Callable[[str], str],
    state: dict,
    worktree_root: Optional[Path],
) -> int:
    """`--check` for `stamp-implemented`, including its no-flip writes (stale-marker clear,
    stranded-commit resume, re-cascade), none of which run here."""
    writes = _dry_run_mutate(opts, plan_path, mutate)
    if writes is None:
        return 1
    prior = state["prior_status"]
    commits = worktree_root is not None and not opts.no_commit
    if state["flipped"]:
        _print_would_stamp(
            opts, f"would stamp status \"{prior}\" → implemented", commits=commits, cascades=opts.cascade
        )
        return 0
    if writes:
        _print_would_stamp(
            opts, f"would clear a stale {_CLOSE_OUT_PARTIAL_FIELD} marker (status \"{prior}\")", commits=commits
        )
        return 0
    cascades = _recascade_due(opts.plan, opts.cascade, prior)
    if commits:
        relpath, _ = _relpath_for_commit(plan_path, worktree_root)
        if (
            relpath is not None
            and _uncommittable_reason(worktree_root, relpath) is None
            and _plan_path_dirty(worktree_root, relpath)
        ):
            def resume(old_text: str) -> str:
                _validated_resume_text(plan_path, old_text)
                return old_text

            if _dry_run_mutate(opts, plan_path, resume) is None:
                return 1
            _print_would_stamp(
                opts, f"would commit the stranded \"{prior}\" flip", commits=True, cascades=cascades
            )
            return 0
    if cascades:
        _print_would_stamp(opts, f"no status change (\"{prior}\")", commits=False, cascades=True)
    else:
        _print_check_noop(opts, prior)
    return 0


def _read_and_validate_resume_content(
    plan_path: Path, git_common_dir: Path
) -> "tuple[Optional[str], Optional[str]]":
    """Re-read ``plan_path`` inside a lock-held read and confirm it still
    carries this op's own authored terminal state (``status: implemented``)
    before a resume commit is allowed to fire.

    THE RESUME BRANCH HAS NO AUTHORED BYTES (2026-08-06, C3, Defect 1): on
    a resume, ``locked_rmw`` either did not run this invocation or returned
    ``old_text`` unwritten -- the bytes that would be committed exist only
    on disk, authored by a PREVIOUS process, not by this invocation.
    Committing them unvalidated would re-open exactly the defect this
    module's Commit ownership section closes for the fresh-write branch.
    So the resume branch re-opens the lock, re-reads, and re-validates the
    frontmatter's ``status`` field is EXACTLY ``implemented`` -- the one
    terminal state this op's own ``stamp-implemented`` verb could itself
    have authored -- before treating the on-disk bytes as safe to commit
    under this op's own name.

    Deliberately narrower than ``_FROZEN_STATUSES``: a plan sitting at
    ``abandoned``/``superseded``/``deferred`` and independently dirty in
    git (for reasons unrelated to this CLI) is frozen, but it is NOT a
    state this op's own ``stamp-implemented`` verb could have produced --
    committing it under this op's commit message would launder unrelated
    dirty content as if it were this op's own stranded write. Only
    ``implemented`` is accepted (AC10).

    Uses a no-write ``locked_rmw`` mutate closure (returns ``old_text``
    unchanged) so the read is lock-held and race-free against a concurrent
    writer on the same path, without performing a second write.

    Returns ``(content, None)`` on success or ``(None, error_message)`` on
    a failed validation -- the caller converts the latter into a fail-loud
    stderr line and a non-zero exit (AC10), never a silent commit of
    unauthenticated content.
    """
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    captured: dict = {}

    def _validate(old_text: str) -> str:
        captured["text"] = _validated_resume_text(plan_path, old_text)
        return old_text  # validation-only read; never writes

    try:
        locked_rmw(plan_path, _validate, repo_root=git_common_dir)
    except FileNotFoundError:
        return None, f"{_PROG}: resume commit aborted -- plan not found: {plan_path}"
    except LockTimeout as exc:
        return None, (
            f"{_PROG}: resume commit aborted -- timed out waiting for file lock on "
            f"{plan_path}: {exc}"
        )
    except MutateAbort as exc:
        return None, (exc.args[0] if exc.args else f"{_PROG}: resume validation aborted")
    return captured.get("text"), None


def _find_governing_handoff_paths(root: Path, plan_path: Path, plan_deliverable_id: Optional[str]) -> List[Path]:
    """Reverse join: given a plan (identified by its own `deliverable_id`
    frontmatter and its path), find every `state/handoffs/*.md` baton that
    governs it — either by carrying a matching `deliverable_id`, or by an
    explicit `governing_plan:` field naming this plan path.

    This is the REVERSE of `workstream_complete._resolve_session_handoff_
    plan_by_deliverable_id` (handoff -> plan); that function is not reused
    directly (it walks `docs/plans/*.md` keyed off ONE handoff's
    `deliverable_id`, the opposite direction), but shares its
    frontmatter-primitive idiom rather than re-deriving it.

    Never raises: an unreadable/non-UTF-8 handoff is skipped, not fatal to
    the scan — mirrors the forward join's own resilience. Only scans the
    live `state/handoffs/` directory (never `state/handoffs/.archive/` or
    `archive/handoffs/`) — an archived handoff is not a live claim holder by
    construction.
    """
    handoffs_dir = root / "state" / "handoffs"
    if not handoffs_dir.is_dir():
        return []

    canonical_plan_id = plan_deliverable_id if plan_deliverable_id else None

    try:
        plan_resolved = plan_path.resolve()
    except OSError:
        plan_resolved = plan_path  # unresolvable plan path degrades to the unresolved form; "Never raises" above

    matches: List[Path] = []
    for handoff_path in iter_dir_entries(handoffs_dir, ".md"):
        try:
            handoff_text = handoff_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue  # per-handoff loop; an unreadable/non-UTF-8 handoff is skipped, not fatal to the scan -- see docstring
        split = split_frontmatter(handoff_text)
        if split is None:
            continue

        governing_plan_field = read_fm_field_unquoted(split.fm_text, "governing_plan")
        if governing_plan_field:
            candidate = Path(governing_plan_field)
            if not candidate.is_absolute():
                candidate = root / locate(str(root), governing_plan_field)
            try:
                if candidate.resolve() == plan_resolved:
                    matches.append(handoff_path)
                    continue
            except OSError:
                pass  # unresolvable candidate path just skips the path-equality check below for canonical_plan_id

        if canonical_plan_id is not None:
            handoff_deliverable_id = read_fm_field_unquoted(split.fm_text, "deliverable_id")
            if handoff_deliverable_id and handoff_deliverable_id == canonical_plan_id:
                matches.append(handoff_path)

    return matches


def _refuse_if_live_foreign_holder(plan_path: Path, worktree_root: Path, closing_sid: Optional[str]) -> Optional[str]:
    """Refuse a `stamp-implemented` write when a DIFFERENT, LIVE session
    still holds this plan's governing handoff with in-flight
    `deployment_state` — defence-in-depth for the incident this closes: a
    session-shape misdetection resolved a LIVE PEER's plan as the closing
    session's own governing plan and stamped it `implemented` (cross-repo
    memo `2026-08-10-example-retrieval-repo-em-wsc-misdetection-wrote-to-a-live-peers-
    plan.md`).

    Returns a human-readable refusal reason (non-None -> caller must fail
    loud, no write, no cascade) or `None` when the write may proceed.

    Negative-spec — WHY this is keyed on LIVENESS, not provenance equality,
    and must not be "simplified" back to either:
      - The ceremony claims the plan itself one directive earlier via
        `d-claim-plan-execution-lock` (`directives_lessons_plan.
        build_plan_claim_and_stamp_directives`), so a check against the
        PLAN-CLAIM holder reads as self-held and is vacuous.
      - The misdetection this guards against corrupts the plan<->handoff
        provenance JOIN itself (a wrong plan was resolved as "governing"
        in the first place), so a provenance-EQUALITY check is also
        vacuous under the exact failure this guards against.
      - Only "a DIFFERENT session is alive right now and still holds this
        work in flight" survives both failure modes. That is the entire
        condition below — nothing more, nothing less.

    Terminal-safe by construction: every ambiguity (zero handoffs found,
    more than one, unreadable frontmatter, unresolvable/self sid, dead
    holder, terminal `deployment_state`) returns `None` (proceed). This
    guard only fires on a POSITIVELY-established live foreign holder — a
    guard that blocked on absence of evidence would wedge every plan-less
    or handoff-less session, which is not this incident's shape.
    """
    from coordinator_core.lifecycle_constants import HANDOFF_TERMINAL_DEPLOYMENT
    from coordinator_core.session.core import attributable_session_id
    from coordinator_core.session.liveness import session_live

    plan_deliverable_id = None
    try:
        plan_text = plan_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        plan_text = None
    if plan_text is not None:
        split = split_frontmatter(plan_text.replace("\r\n", "\n"))
        if split is not None:
            plan_deliverable_id = read_fm_field_unquoted(split.fm_text, "deliverable_id")

    candidates = _find_governing_handoff_paths(worktree_root, plan_path, plan_deliverable_id)
    if len(candidates) != 1:
        # Zero -> nothing governs this plan (or it is genuinely plan-less
        # from a handoff's perspective); more than one -> ambiguous join,
        # same "do not guess" discipline as the forward join. Both proceed.
        return None

    handoff_path = candidates[0]
    try:
        handoff_text = handoff_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    split = split_frontmatter(handoff_text)
    if split is None:
        return None

    claimed_by = read_fm_field_unquoted(split.fm_text, "claimed_by")
    if not claimed_by:
        return None

    try:
        resolved_closing_sid = closing_sid or attributable_session_id()
    except Exception:
        resolved_closing_sid = None
    if not resolved_closing_sid or claimed_by == resolved_closing_sid:
        # `attributable_session_id`, not `resolve_session_id`: this guard's
        # whole job is to compare a foreign claim against THIS session, and
        # inside the warm server the env tiers `resolve_session_id` degrades
        # to name whoever spawned the engine. Measured 2026-08-30 —
        # `coordinator-harvest-deferrals` through the warm door told the
        # observing session its OWN claim was foreign, naming a live peer as
        # "this session"; the mirror case is a genuine foreign claim
        # matching the server owner's id and the guard staying silent over
        # it. Empty (a warm request that carried no identity) falls through
        # to proceed, unchanged from the pre-existing `None` behaviour: this
        # guard fires only on a POSITIVELY-established live foreign holder,
        # per its own docstring, and blocking on absence of evidence would
        # wedge every session the door cannot identify.
        return None

    if not session_live(claimed_by, cwd=str(worktree_root)):
        return None

    deployment_state = read_fm_field_unquoted(split.fm_text, "deployment_state")
    if deployment_state and deployment_state in HANDOFF_TERMINAL_DEPLOYMENT:
        return None

    return (
        f"{plan_path} is governed by {handoff_path} (deployment_state={deployment_state!r}), "
        f"claimed by LIVE session {claimed_by} (this session: {resolved_closing_sid!r}) — "
        "refusing to stamp implemented over a foreign in-flight claim"
    )


def _ac_open_rows_warning(plan_path: str, plan_text: str) -> None:
    """Emit an advisory-only WARNING to stderr naming any still-open
    `## Acceptance Criteria` table rows, immediately after a successful
    (non-no-op) `stamp-implemented` flip -- cross-repo memo
    `2026-08-10-example-retrieval-repo-em-close-out-stamps-implemented-without-
    reading-the-ac-table.md` from example-retrieval-repo-em: this CLI's own flip gate
    is entirely the `_FROZEN_STATUSES`/`_FLIPPABLE_STATUSES` vocabulary
    matrix; it never opened the plan's AC table at all.

    Deliberately NOT gated on `spine_fully_resolved` (unlike
    `close_out_and_stamp`'s own caller-side gate on `_ac_table_desync_
    finding`) -- this path has no spine verdict to gate on: the
    workstream-complete directive route (`cs_stamp_plan_implemented` ->
    `plan_status_transition.main(["stamp-implemented", ...])`) bypasses
    `close_out_and_stamp` entirely, so this is the ONLY AC-awareness this
    route gets, and it must not silently wait on a verdict it cannot see.

    Advisory only, never blocking (per the driving memo: "a warning that
    can be acknowledged is probably right; a refusal that forces the table
    to lie would be worse than what exists now"): never raises, never
    changes the exit code, never skips or reverts the write already on
    disk. An unparseable/absent/malformed AC table stays silent, mirroring
    `_ac_table_desync_finding`'s own degrade-quietly posture -- this
    function's own broad `except Exception` is a second, redundant
    backstop on top of that one, not a substitute for it.

    The emitted line speaks close-out's own binding advisory register
    (P129-C2 -- docs/plans/2026-09-12-the-direct-stamp-verb-refuses-what-
    close-out-refuses.md), built from the lifted `_ac_advisory_text`
    helper close-out itself calls, per `state/cross-repo/archive/2026-08-
    27-coordinator-content-repo-em-ac-table-disposition.md` (accepted): "The emission
    names the table's advisory standing." No "WARNING" token, and no gate
    -- see that memo's other binding constraint, quoted at this module's
    own `--override-reason` paragraph.

    Coupling decision: reuses the AC-table parser
    (`goal_gate._ac_table_desync_finding` and its own helpers, which
    `close_out_and_stamp` re-exports) rather than hand-rolling a second,
    divergent AC oracle. Imported from `goal_gate`, never from
    `close_out_and_stamp`: that module's heavy closure would load on every
    flip, and it imports THIS module at module scope. The import stays
    FUNCTION-LOCAL so a flip with nothing to warn about loads no AC parser.
    """
    try:
        from coordinator_core.execute_plan_assemble.goal_gate import (
            _ac_advisory_text,
            _ac_table_desync_finding,
        )

        finding = _ac_table_desync_finding(plan_text, spine_fully_resolved=True)
        if finding is None:
            return
        print(
            f"{_PROG}: {plan_path}{_ac_advisory_text(finding)}",
            file=sys.stderr,
        )
    except Exception:
        return


def _read_and_normalize_status(fm_text: str, plan_display: str) -> str:
    """Read the ``status`` field, comment-strip, and unquote it -- the
    genuinely-identical status-parsing primitive (C1, docs/plans/2026-08-20-
    the-rungs-get-writers.md) that opens ``_stamp_implemented``'s,
    ``_stamp_superseded``'s, and ``_stamp_reopened``'s own ``mutate()``
    closures verbatim, byte-for-byte (same four edge cases, same fail-loud
    messages): a missing ``status:`` key, a comment-only value
    (``status: #note``), a YAML-legal unquoted trailing inline comment
    (``status: executing  # note``, see ``_strip_unquoted_trailing_comment``),
    and a quoted scalar with a trailing inline comment
    (``"draft"  # note`` -- detected and fail-louded, not silently mishandled
    by ``unquote_yaml_scalar``). Raises ``coordinator_core.locked_write.
    MutateAbort`` on any of the first three failure shapes; returns the
    fully comment-stripped, unquoted status string otherwise.

    ``plan_display`` is the caller's own ``opts.plan`` (or equivalent
    display string) -- reproduced verbatim in every raised message, matching
    each verb's own pre-extraction wording exactly.

    Not wired into the three existing verbs -- they keep their own inline
    copies verbatim (see this chunk's dispatch brief: "Do not re-express the
    three EXISTING verbs on these primitives... leave _stamp_implemented,
    _stamp_reopened, _stamp_superseded exactly as they are"). This exists
    for C2's new verbs to build on.
    """
    from coordinator_core.locked_write import MutateAbort

    status = read_fm_field(fm_text, "status")
    if status is None:
        raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {plan_display}")
    # A comment-only value (`status: #note`, no real value before the `#`) is,
    # per YAML, an absent/null status -- see the identical inline comment on
    # each pre-extraction verb's own copy of this check.
    if status.startswith("#"):
        raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {plan_display}")
    status = _strip_unquoted_trailing_comment(status)
    if status and status[0] in ("'", '"') and not status.endswith(status[0]):
        raise MutateAbort(
            f"{_PROG}: status value appears to carry a quoted-scalar-plus-trailing-comment, "
            f"which this CLI does not support -- remove the inline comment or the quotes "
            f"({plan_display})"
        )
    unquoted = unquote_yaml_scalar(status)
    # `unquote_yaml_scalar` is typed `str | None` for its own callers that pass
    # a raw `read_fm_field` result; `status` is a non-empty `str` by here, so the
    # None arm is unreachable -- kept explicit rather than annotated away.
    return status if unquoted is None else unquoted


def _resolve_worktree_root_and_check_containment(
    plan_path: Path, plan_display: str
) -> "tuple[Optional[Path], Optional[Path], Optional[str]]":
    """Resolve the plan's git worktree root + common dir, and -- when a
    worktree was resolved -- enforce path containment against it: the
    genuinely-identical worktree-resolution-plus-containment primitive (C1,
    docs/plans/2026-08-20-the-rungs-get-writers.md) that opens
    ``_stamp_implemented``'s, ``_stamp_superseded``'s, and
    ``_stamp_reopened``'s bodies verbatim (containment is scoped to the
    whole resolved worktree, not ``docs/plans/`` specifically -- see the
    module docstring's "Path containment" section for why a plan document
    has no single conventional subdirectory this op can assume).

    Returns ``(worktree_root, git_common_dir, refusal_message)``:
    ``worktree_root``/``git_common_dir`` mirror ``_resolve_repo_root_for``'s
    own contract (either may be ``None`` when no git repo was resolved for
    ``plan_path``); a non-``None`` ``refusal_message`` means the caller must
    print it to stderr and return exit code 1 without proceeding further --
    mirrors each verb's own pre-extraction ``--plan escapes the resolved git
    worktree`` fail-loud verbatim.

    Not wired into the three existing verbs -- they keep their own inline
    copies verbatim (see this chunk's dispatch brief). This exists for C2's
    new verbs to build on.
    """
    from coordinator_core.archive_stamp import _resolve_repo_root_for

    worktree_root, git_common_dir = _resolve_repo_root_for(plan_path)

    if worktree_root is not None:
        if contained_path(plan_path, [worktree_root]) is None:
            return (
                worktree_root,
                git_common_dir,
                f"{_PROG}: --plan escapes the resolved git worktree: {plan_display!r}",
            )

    return worktree_root, git_common_dir, None


def _exit_criterion_record_error(opts: _Opts) -> Optional[str]:
    """Why the `--falsifier-*`/`--prose` flags cannot record `exit_criterion_met`,
    or None when they are absent (nothing to record) or well-formed.

    The verb records a caller-supplied, already-judged observation and never
    runs the falsifier itself; only a `pass` verdict is recordable, because a
    `fail` cannot reach `implemented` through the goal gate anyway.
    """
    given = (opts.falsifier_verdict, opts.falsifier_output, opts.prose)
    if all(v is None for v in given):
        return None
    if any(v is None or not v.strip() for v in given):
        return (
            "recording exit_criterion_met needs all of --falsifier-verdict, "
            "--falsifier-output and --prose, each non-empty"
        )
    if opts.falsifier_verdict != "pass":
        return (
            "--falsifier-verdict must be 'pass': a failing observation cannot "
            "stamp implemented"
        )
    if len(opts.falsifier_output) > _FALSIFIER_OUTPUT_MAX:
        return (
            f"--falsifier-output exceeds {_FALSIFIER_OUTPUT_MAX} chars: narrow "
            "the observation, never truncate the record"
        )
    return None


def _exit_criterion_met_block(opts: _Opts) -> str:
    """The indented YAML body of `exit_criterion_met` for a passing, asserted run."""
    from datetime import datetime, timezone

    from coordinator_core.session.core import attributable_session_id

    record = {
        "asserted": True,
        "asserted_by": attributable_session_id() or "unknown-session",
        "asserted_at": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "falsifier_output": opts.falsifier_output,
        "falsifier_verdict": "pass",
        "prose": opts.prose,
    }
    dumped = yaml.safe_dump(
        record, default_flow_style=False, sort_keys=False, allow_unicode=True, width=10**6
    )
    return "".join("  " + line + "\n" for line in dumped.splitlines())


def _with_register_tally(fm_text: str, worktree_root: Path, plan_display: str) -> str:
    """`fm_text` with `review_stamp.register` set to the plan's register tally; unchanged when
    the plan carries no `register_claims`. Raises `MutateAbort` on a non-zero count or an
    unreadable register."""
    from coordinator_core.locked_write import MutateAbort
    from coordinator_core.ops.requirement_register import (
        plan_claims,
        plan_register_tally,
        register_owed,
    )

    sizing_rel, _ = plan_claims(fm_text)
    if not sizing_rel:
        return fm_text
    tally = plan_register_tally(fm_text, worktree_root)
    if tally is None:
        raise MutateAbort(
            f"{_PROG}: refusing to stamp implemented: {plan_display}: "
            f"register_claims.sizing {sizing_rel} has no readable requirement_register"
        )
    owed = register_owed(tally)
    if owed:
        counts = ", ".join(f"{k}={v}" for k, v in owed.items())
        raise MutateAbort(
            f"{_PROG}: refusing to stamp implemented: {plan_display}: "
            f"review_stamp.register tally is non-zero ({counts}) against {sizing_rel}"
        )
    parsed = yaml.safe_load(fm_text)
    existing = parsed.get("review_stamp") if isinstance(parsed, dict) else None
    stamp = dict(existing) if isinstance(existing, dict) else {}
    stamp["register"] = tally
    dumped = yaml.safe_dump(
        stamp, default_flow_style=False, sort_keys=False, allow_unicode=True, width=10**6
    )
    return write_fm_nested_field(fm_text, "review_stamp", "".join("  " + l + "\n" for l in dumped.splitlines()))


def _register_coverage_refusal(split, worktree_root: Path, plan_path: Optional[Path] = None) -> Optional[str]:
    """The `register: R<n> not_built (...)` sentence for a plan whose `register_claims` cites a sizing
    holding a register row no spine row claims or whose claimants' writes are all absent; None for a
    plan without `register_claims`, an unreadable sizing (the tally leg refuses that), or no spine."""
    from coordinator_core.frontmatter.body_blocks import LocateStatus, locate_fenced_block
    from coordinator_core.ops import requirement_register as rr
    from coordinator_core.ops import wiring_contract
    from coordinator_core.ops._sizing_citation import resolve_sizing_citation
    from coordinator_core.ops.dispatch_emit.requirements_ledger import ruled_out_ids

    sizing_rel, _ = rr.plan_claims(split.fm_text)
    if not sizing_rel:
        return None
    sizing_path = resolve_sizing_citation(worktree_root, sizing_rel)
    if sizing_path is None:
        return None
    try:
        register = rr.read_register(sizing_path.read_text(encoding="utf-8"))
        located = locate_fenced_block(split.body_with_leading_newline)
        spine = yaml.safe_load(located.body) if located.status is LocateStatus.LOCATED else None
    except (OSError, yaml.YAMLError):
        return None
    if register is None or not isinstance(spine, list):
        return None
    from coordinator_core.ops.plan_tasks_mutate import em_discharge_closes, read_em_discharges

    entries = read_em_discharges(Path(plan_path)) if plan_path else {}
    discharged = [
        r["id"]
        for r in spine
        if isinstance(r, dict) and r.get("id") in entries and em_discharge_closes(r, entries[r["id"]])
    ]
    return wiring_contract.register_coverage_refusal(
        spine, register.rows, worktree_root, exclude=ruled_out_ids(register.rows), discharged=discharged
    )


def _close_halted_sibling_runs(plan_path: Path, worktree_root: Optional[Path]) -> None:
    """Close the halted run of *plan_path*'s cited sizing and report what the close frees.

    Never raises and never changes the stamp's exit code: the mark is runtime scratch,
    a failure is one stderr line.
    """
    if worktree_root is None:
        return
    try:
        split = split_frontmatter(plan_path.read_text(encoding="utf-8"))
        sizing_rel = (read_fm_field_unquoted(split.fm_text, "sizing_object") or "").strip() if split else ""
        if not sizing_rel or sizing_rel == "null":
            return
        plan_rel = rel_id(plan_path.resolve(), Path(worktree_root).resolve())
        from coordinator_core.ops.dispatch_emit.run_close import close_halted_runs_for_plan

        result = close_halted_runs_for_plan(Path(worktree_root), plan_rel, sizing_rel)
        if result["closed"]:
            print(
                f"{_PROG}: closed halted run(s) {', '.join(result['closed'])}; "
                f"released: {result['released'] or 'none'}; "
                f"superseded: {result['superseded'] or 'none'}"
            )
    except Exception as exc:  # noqa: BLE001 -- advisory leg; the stamp already landed
        print(f"{_PROG}: halted-run close failed: {exc.__class__.__name__}: {exc}", file=sys.stderr)


def _stamp_implemented(opts: _Opts) -> int:
    """Perform the stamp-implemented verb; returns the exit code.

    Prints its own stdout/stderr lines (byte-parity with the node oracle for the plan's
    own flip; the cascade's own messages are new, see _run_cascade) rather than
    returning a structured result -- this CLI has no IPC/op-result contract, only a
    stdout/stderr + exit-code contract (see module docstring).

    The read-check-write sequence for the plan's own status field runs inside ONE
    coordinator_core.locked_write.locked_rmw mutate closure (2026-08-04, C6 Addendum
    Q4 retirement of this module's former "not a concurrent-mutation hot path" claim
    -- see the module docstring's Negative-spec) so a concurrent stamp attempt on the
    same plan file cannot race the read against the write.

    A real (non-no-op) flip is committed by this function immediately after the
    write lands, scoped to exactly the plan path (see the module docstring's
    "Commit ownership" section and `_commit_plan_flip`) -- the op takes ownership
    of committing its own terminal write rather than leaving it for a later
    archival sweep to find.

    Goal-falsifier gate (P129-C1): before the flip, `mutate()` now evaluates
    `close_out_and_stamp._evaluate_goal_falsifier_gate` against the plan's
    own pre-flip text and refuses (`MutateAbort`, no write, no commit, no
    cascade) whenever close-out would also refuse it. The two escapes are
    kept deliberately separate and neither discharges the other: an
    existing `status_override_by`/`_reason`/`_at` attestation (AC19, bound
    to the plan's current body sha) suppresses the GOAL gate's own refusal,
    while `--override-reason` suppresses only this verb's AC-open-rows
    advisory (see "Completeness-verdict override" below) and is refused
    outright when that trio is already present, so the two can never
    collide into duplicate YAML keys.
    """
    if not opts.plan:
        print(f"{_PROG}: stamp-implemented requires --plan <path>", file=sys.stderr)
        return 1
    record_error = _exit_criterion_record_error(opts)
    if record_error is not None:
        print(f"{_PROG}: {record_error}", file=sys.stderr)
        return 1
    # `--override-reason` (2026-08-10) fails loud on an EMPTY reason (flag
    # given with a blank/whitespace-only value) the same way `--by` fails
    # loud without `--override-reason` on stamp-superseded above: the
    # override is a judgment call the caller must state, not a bare
    # boolean toggle -- see module docstring "Override" note and this
    # function's own "Completeness-verdict override" section below.
    override_reason = opts.override_reason
    if override_reason is not None and not override_reason.strip():
        print(
            f"{_PROG}: --override-reason requires a non-empty reason "
            "(state WHY the completeness verdict is being overridden -- "
            "no bare/blank override)",
            file=sys.stderr,
        )
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)

    from coordinator_core.archive_stamp import _resolve_repo_root_for
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    # `_resolve_repo_root_for` returns (worktree_root, git_common_dir) -- see the
    # identical rename note in `_run_cascade` above for why the second element is
    # bound to `git_common_dir`, never `repo_root`. `locked_rmw`'s own `repo_root`
    # kwarg below accepts either a worktree root or a `.git` dir (see its
    # docstring), so passing the common dir here is correct either way -- this
    # rename is honesty, not a behaviour change. `worktree_root` (the first
    # element, unused before the 2026-08-05 commit-ownership addition) is now
    # needed by `_commit_plan_flip` below -- `commit_scoped`'s own `cwd` and its
    # relpath-computation both want the worktree root, never the `.git` dir.
    worktree_root, git_common_dir = _resolve_repo_root_for(plan_path)

    # Path containment (C2a, see module docstring "Path containment" section):
    # mirrors queue_close's `contained_path(candidate, [queue_dir])` call site
    # verbatim, with docs/plans/ under the resolved worktree root as the sole
    # allowed root. Only enforced when a git worktree was actually resolved --
    # the no-repo dry-run-scratch-copy fallback below has no worktree-rooted
    # docs/plans/ to check against and is deliberately left out of this guard's
    # scope (same reasoning `_run_cascade` already documents for that branch).
    if worktree_root is not None:
        if contained_path(plan_path, [worktree_root]) is None:
            print(
                f"{_PROG}: --plan escapes the resolved git worktree: {opts.plan!r}",
                file=sys.stderr,
            )
            return 1

    if worktree_root is not None:
        refusal_reason = _refuse_if_live_foreign_holder(plan_path, worktree_root, opts.by)
        if refusal_reason is not None:
            print(f"{_PROG}: refusing to stamp implemented: {refusal_reason}", file=sys.stderr)
            return 1

    _state: dict = {
        "flipped": False,
        "prior_status": None,
        "deliverable_id": None,
        "override_applied": False,
        "cleared_stale_marker": False,
        "cascade": opts.cascade,
    }

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = read_fm_field(split.fm_text, "status")
        if status is None:
            raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {opts.plan}")
        # A comment-only value (`status: #note`, no real value before the `#`) is,
        # per YAML, an absent/null status -- read_fm_field's own `\s*` already
        # consumed the whitespace before the `#`, so the raw captured text starts
        # at index 0 with `#`. Route this to the same "no status field" diagnostic
        # as a genuinely missing key, rather than letting the literal "#note"
        # fall through to the matrix lookup and produce an opaque
        # `unexpected current status "#note"` for what is really a missing value.
        if status.startswith("#"):
            raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {opts.plan}")
        # read_fm_field returns the RAW on-disk text, quotes included; without this
        # unquote a `status: "draft"` line fails the _FROZEN_STATUSES /
        # _FLIPPABLE_STATUSES set lookup silently on an otherwise well-formed plan
        # -- the exact regression the node oracle's A-F3 review fix called out.
        # 2026-07-21: the local _unquote_scalar copy is retired in favour of the
        # shared primitive, which mirrors schema.js unquoteScalar identically.
        # 2026-07-21: comment-strip added ahead of the unquote -- a YAML-legal
        # trailing inline comment (`status: executing  # authorized ...`) is
        # equally raw-text-only from read_fm_field and equally invisible to the
        # set lookup below until stripped. See _strip_unquoted_trailing_comment
        # docstring for why this runs BEFORE unquote_yaml_scalar (quoted values
        # must not have their protected contents touched by the comment strip).
        status = _strip_unquoted_trailing_comment(status)
        # A quoted value with a trailing inline comment (e.g. `"draft"  # note`) is
        # left untouched by the comment-strip above (it no-ops on anything that
        # looks quoted -- see _strip_unquoted_trailing_comment docstring), so the
        # raw text still carries the trailing comment and no longer ends with the
        # matching quote character. unquote_yaml_scalar would silently fail to
        # strip the quotes on that shape too, surfacing a garbled
        # `unexpected current status "\"draft\"  # note"`. Detect the shape and
        # fail loud with a clear diagnostic instead.
        if status and status[0] in ("'", '"') and not status.endswith(status[0]):
            raise MutateAbort(
                f"{_PROG}: status value appears to carry a quoted-scalar-plus-trailing-comment, "
                f"which this CLI does not support -- remove the inline comment or the quotes "
                f"({opts.plan})"
            )
        status = unquote_yaml_scalar(status)

        # UNQUOTED, not raw (break-class fix, 2026-08-04). This value is not
        # echoed or rewritten -- it is handed to `deliverable.cascade_terminal`
        # as a JOIN KEY and exact-string-compared against each live handoff's
        # own parsed `deliverable_id`. The handoff side of that join reads a
        # PARSED frontmatter mapping (quotes already gone); this side read the
        # RAW on-disk text, so a conventionally-quoted `deliverable_id: "dlv-…"`
        # arrived carrying its quote characters and matched nothing. Observed
        # live: a plan stamped `implemented` reported "no live handoff carries
        # deliverable_id='\"dlv-…\"'" while the matching handoff sat in
        # state/handoffs/, so the cascade silently advanced nothing and the
        # handoff had to be shipped by hand.
        #
        # Silent by construction, which is why it survived: an empty candidate
        # set is indistinguishable from "correctly nothing to cascade", and the
        # op's own contract treats that as success. `status` above already gets
        # the comment-strip + unquote treatment for the same reason; this field
        # was simply missed. `read_fm_field_unquoted` is the documented
        # comparison-safe sibling and does both steps.
        _state["deliverable_id"] = read_fm_field_unquoted(split.fm_text, "deliverable_id")

        if status in _FROZEN_STATUSES:
            _state["flipped"] = False
            _state["prior_status"] = status
            # An already-`implemented` plan that still carries a stale
            # `close_out_last_partial:` marker took this branch identically
            # to a genuinely clean terminal plan -- the marker is otherwise
            # only ever cleared by close_out_and_stamp's own certified-ship
            # call site, never by a caller (such as workstream_complete's
            # stamp-implemented directive) that reaches an ALREADY-terminal
            # plan through this verb. Clear it here too, so
            # gates.consumed_handoff_completeness leg A
            # (coordinator_core/workstream_complete/__init__.py) stops
            # reading a shipped plan as indeterminate forever. Scoped to
            # "implemented" only -- the certified-ship clear this mirrors
            # never ran for the other frozen statuses either, so this must
            # not invent a new guarantee for them.
            if (
                status == "implemented"
                and read_fm_field(split.fm_text, _CLOSE_OUT_PARTIAL_FIELD) is not None
            ):
                cleared_fm = remove_fm_field(split.fm_text, _CLOSE_OUT_PARTIAL_FIELD)
                _state["cleared_stale_marker"] = True
                return rebuild(split, cleared_fm)
            return old_text  # byte-identical -> locked_rmw skips the write; no cascade

        if status not in _FLIPPABLE_STATUSES:
            expected = ", ".join(_FLIPPABLE_STATUSES_ORDER)
            raise MutateAbort(
                f"{_PROG}: unexpected current status \"{status}\" for stamp-implemented — "
                f"expected one of: {expected}"
            )

        # Second-override-trio refusal (P129-C1, docs/plans/2026-09-12-the-
        # direct-stamp-verb-refuses-what-close-out-refuses.md): `--override-
        # reason` and the `status_override_*` attestation trio are two
        # SEPARATE escapes that share field names (`plan.schema.json`
        # declares one trio, and close-out's AC19 reads that same trio as
        # its goal attestation) -- neither may discharge the other. A plan
        # that already carries any of `status_override_by`/`_reason`/`_at`
        # and is ALSO given `--override-reason` would otherwise silently
        # write duplicate YAML keys (the flag's own insertion below has no
        # collision check of its own). Refused before the goal gate below,
        # and before any write, so this and the goal gate can never both
        # fire on the same invocation.
        if override_reason is not None and (
            read_fm_field_unquoted(split.fm_text, "status_override_by")
            or read_fm_field_unquoted(split.fm_text, "status_override_reason")
            or read_fm_field_unquoted(split.fm_text, "status_override_at")
        ):
            raise MutateAbort(
                f"{_PROG}: {opts.plan} already carries a status_override_by/"
                "_reason/_at attestation -- the existing attestation stands; "
                "drop --override-reason"
            )

        from coordinator_core.ops.review_stamp import criterion_refusal

        unmet = criterion_refusal(plan_path, split.fm_text)
        if unmet is not None:
            raise MutateAbort(f"{_PROG}: refusing to stamp implemented: {opts.plan}: {unmet}")

        # Goal-falsifier gate (P129-C1): the direct verb is the second door
        # into `status: implemented` (`/workstream-complete`'s `d-stamp-
        # plan-implemented` -> `archive_stamp.cs_stamp_plan_implemented` ->
        # this verb), and until now it never consulted the goal observation
        # `goal_gate._evaluate_goal_falsifier_gate` (re-exported by
        # `close_out_and_stamp`) already gates on -- see this module's own
        # docstring "Design, pinned where an executor would otherwise
        # choose" section. Imported from the light `goal_gate` leaf, never
        # from `close_out_and_stamp`, so the flip does not load that closure.
        # Skipped entirely when `worktree_root is None` (close-out's own
        # `--dry-run` scratch copy, or any plan outside a git worktree):
        # close-out has already evaluated this exact text, and the gate's
        # own helpers fail toward not refusing on anything they cannot read.
        # Recording (`--falsifier-*`): a plan with no spine has no close-out
        # row to carry `exit_criterion_met`, and the gate below refuses its
        # absence, so a landed spineless plan could never stamp. The record
        # lands in the same write as the flip and the gate judges the text WITH
        # it, so a refused stamp leaves nothing behind. An existing record
        # stands: overwriting a prior observation is never this flag's job.
        recorded_fm = split.fm_text
        gate_text = text
        decision_attested = False
        if opts.decision_record is not None:
            # Decision-record close: a plan whose deliverable is a decision has no
            # criterion to falsify, so the attestation is the landed record itself.
            if read_fm_nested_field(split.fm_text, "prime_exit_criterion") is not None:
                raise MutateAbort(
                    f"{_PROG}: {opts.plan} declares a prime_exit_criterion; "
                    "--decision-record is only for plans with none -- record the "
                    "observation with --falsifier-*/--prose"
                )
            if worktree_root is None:
                raise MutateAbort(
                    f"{_PROG}: --decision-record needs the plan inside a git worktree "
                    "to verify the record is tracked"
                )
            record_rel = opts.decision_record.strip().replace("\\", "/")
            record_abs = contained_path(Path(worktree_root) / record_rel, [worktree_root])
            if (
                not record_rel
                or record_abs is None
                or not _plan_tracked_in_head(Path(worktree_root), record_rel)
            ):
                raise MutateAbort(
                    f"{_PROG}: --decision-record {opts.decision_record!r} is not a "
                    "committed file under the repo; land the decision record first"
                )
            if read_fm_field(split.fm_text, "decision_record") is not None:
                raise MutateAbort(
                    f"{_PROG}: {opts.plan} already carries decision_record -- "
                    "the existing attestation stands; drop --decision-record"
                )
            recorded_fm = insert_fm_field(
                split.fm_text, "decision_record", record_rel, after_key="status"
            )
            decision_attested = True
        if opts.falsifier_verdict is not None:
            if read_fm_nested_field(split.fm_text, "prime_exit_criterion") is None:
                raise MutateAbort(
                    f"{_PROG}: {opts.plan} declares no prime_exit_criterion; "
                    "there is no criterion to record an observation against"
                )
            if read_fm_field(split.fm_text, "exit_criterion_met") is not None:
                raise MutateAbort(
                    f"{_PROG}: {opts.plan} already carries exit_criterion_met -- "
                    "the existing record stands; drop --falsifier-*/--prose"
                )
            recorded_fm = write_fm_nested_field(
                split.fm_text, "exit_criterion_met", _exit_criterion_met_block(opts)
            )
            gate_text = rebuild(split, recorded_fm)

        # Wiring refusal: no attestation or --override-reason discharges it.
        if worktree_root is not None:
            from coordinator_core.ops import wiring_contract

            try:
                wiring_fm = yaml.safe_load(split.fm_text)
            except yaml.YAMLError:
                wiring_fm = None if "wiring" in split.fm_text else {}
            if not isinstance(wiring_fm, dict):
                wiring_refusal = "wiring: malformed"
            elif "wiring" not in wiring_fm:
                wiring_refusal = None
            else:
                wiring_refusal = wiring_contract.refusal(
                    wiring_fm,
                    Path(worktree_root),
                    git_native.rev_parse_head(worktree_root).stdout.strip(),
                )
            if wiring_refusal is not None:
                raise MutateAbort(
                    f"{_PROG}: refusing to stamp implemented: {opts.plan}: "
                    f"{wiring_refusal}; fix the part or stamp closed_partial"
                )
            coverage_refusal = _register_coverage_refusal(split, Path(worktree_root), Path(opts.plan))
            if coverage_refusal is not None:
                raise MutateAbort(
                    f"{_PROG}: refusing to stamp implemented: {opts.plan}: "
                    f"{coverage_refusal}; claim the row or stamp closed_partial"
                )

        if worktree_root is not None and not decision_attested:
            from coordinator_core.execute_plan_assemble.goal_gate import (
                _evaluate_goal_falsifier_gate,
                _goal_refusal_next_move,
            )

            goal_gate = _evaluate_goal_falsifier_gate(gate_text, worktree_root)
            if goal_gate is not None and goal_gate.get("refused"):
                body_sha = canonical_body_sha(text)
                raise MutateAbort(
                    f"{_PROG}: refusing to stamp implemented: {opts.plan}: prime "
                    f"exit criterion goal observation refused "
                    f"({goal_gate['reason']}): {goal_gate['detail']}. "
                    f"{_goal_refusal_next_move(goal_gate['reason'])} To override, "
                    "add a status_override_by/status_override_reason/"
                    "status_override_at attestation whose reason names the "
                    f"current body sha ({body_sha}); --override-reason does "
                    "not discharge this refusal."
                )

        # Review-stamp refusal (MK1, coordinator-content-repo docs/plans/2026-09-27-review-
        # inside-execute-plan.md): a SUBJECT plan (approved strictly after
        # review_stamp.is_subject_plan's cutoff; the slate's own delivery is
        # exempt) cannot reach `implemented` without a valid `review_stamp`
        # whose tree is still the tree of an ancestor commit and whose spine
        # `writes:` are not superseded by a later commit. `--override-reason`
        # does not reach this refusal -- same standing as
        # `_refuse_if_live_foreign_holder` above.
        if worktree_root is not None:
            from coordinator_core.ops.review_stamp import subject_refusal

            review_refusal = subject_refusal(plan_path, worktree_root, split.fm_text)
            if review_refusal is not None:
                raise MutateAbort(
                    f"{_PROG}: refusing to stamp implemented: {opts.plan}: {review_refusal}"
                )

        if worktree_root is not None:
            recorded_fm = _with_register_tally(recorded_fm, worktree_root, opts.plan)

        fm_text = replace_fm_field(recorded_fm, "status", "implemented")

        # Completeness-verdict override (2026-08-10): record WHO overrode
        # the AC-open-rows advisory (`_ac_open_rows_warning` below) and WHY,
        # as canonical schema'd frontmatter -- the sanctioned successor to
        # the two ad-hoc, mutually-divergent hand-authored spellings
        # (`status_stamped_by`/`status_stamped_reason` in one repo,
        # `status_stamped_by_hand` in another) this closes. Only written on
        # a REAL flip (this branch), never on the frozen/no-op branch above
        # -- an override with nothing to override (the plan was already
        # terminal) writes nothing. Inserted in reverse (`at`, then
        # `reason`, then `by`) because `insert_fm_field(..., after_key=
        # "status")` anchors each new line immediately after `status:`,
        # pushing the previously-inserted line down -- the last insertion
        # ends up first, giving the on-disk order status -> by -> reason ->
        # at (see `_stamp_superseded`'s identical single-field use of this
        # anchor for the established idiom this mirrors).
        if override_reason is not None:
            from datetime import datetime, timezone

            from coordinator_core.session.core import attributable_session_id

            override_by = attributable_session_id() or "unknown-session"
            override_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            fm_text = insert_fm_field(fm_text, "status_override_at", override_at, after_key="status")
            fm_text = insert_fm_field(fm_text, "status_override_reason", override_reason, after_key="status")
            fm_text = insert_fm_field(fm_text, "status_override_by", override_by, after_key="status")
            _state["override_applied"] = True
            _state["override_by"] = override_by
            _state["override_at"] = override_at

        _state["flipped"] = True
        _state["prior_status"] = status
        return rebuild(split, fm_text)

    if opts.check:
        return _check_implemented(opts, plan_path, mutate, _state, worktree_root)

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        # No resolvable git repo root -- falls back to the ORIGINAL (pre-C6)
        # plain read-modify-write, byte-for-byte. This is the correct behaviour,
        # not a compromise: locking exists to serialise concurrent writers
        # sharing one lock-sidecar namespace keyed off the repo's git common
        # dir, and a path outside any git worktree (e.g. close_out_and_stamp's
        # `--dry-run` scratch copy, deliberately materialized in the system
        # temp directory so the LIVE plan is never touched) has no such
        # namespace and no concurrent-writer hazard by construction -- it is
        # read and deleted by exactly one process, one call. _run_cascade below
        # independently re-resolves git_common_dir from the same path and no-ops
        # the same way, so a repo-less plan path never reaches a real write
        # against state/handoffs/ either.
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        if new_text != old_text:
            _write_plan_atomic(plan_path, new_text)
        written_text = new_text

    # Only reachable when a git repo was actually resolved (`worktree_root` is
    # non-None only when `git_common_dir` is, per `_resolve_repo_root_for`'s own
    # contract) -- the dry-run scratch-copy branch (no git repo) never reaches
    # this, matching `_run_cascade`'s identical no-repo no-op below.
    relpath: Optional[str] = None
    # Untracked-plan / no-HEAD skip-commit detection (2026-08-06, commit-
    # authored-content reroute): `commit_authored_content` REFUSES a path
    # that does not exist in HEAD, and requires HEAD to exist at all -- both
    # correct, DR-272-bound refusals this op must never route around (see
    # module docstring "No-worktree-read commit"). Detected here, BEFORE any
    # commit attempt is made, exactly mirroring `_plan_path_dirty`'s own
    # deliberate exclusion of `??` (untracked) entries one section below: an
    # untracked plan is never resumed by this op, so it must also never be
    # first-committed by this op. `untracked_reason` is None when a commit
    # is safe to attempt; otherwise it names the reason for the operator-
    # facing skip diagnostic below.
    untracked_reason: Optional[str] = None
    # ``--no-commit``: the caller commits the plan; with ``relpath`` left None every
    # commit, resume and archival branch below is skipped, and no git probe runs.
    if worktree_root is not None and opts.no_commit:
        print(
            f"{_PROG}: {opts.plan} --no-commit: plan written to disk, commit left to the caller",
            file=sys.stderr,
        )
    elif worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason = _uncommittable_reason(worktree_root, relpath)

    if not _state["flipped"]:
        if _state.get("cleared_stale_marker"):
            # This run's own mutate cleared close_out_last_partial (see that
            # branch's comment) without flipping status -- the plan was
            # already implemented. Commit that clear now, scoped to exactly
            # this path, the same "writer commits its own write" discipline
            # the real-flip branch below follows; written_text is this run's
            # own locked_rmw return value, never a re-read of the worktree.
            if worktree_root is not None and relpath is not None:
                if untracked_reason is not None:
                    print(
                        f"{_PROG}: {opts.plan} is {untracked_reason} -- stale "
                        "close_out_last_partial marker cleared on disk but left "
                        "uncommitted (this op mutates an existing tracked file in "
                        "place; it does not first-commit a new one into git)",
                        file=sys.stderr,
                    )
                else:
                    message = (
                        f"{_PROG}: clear stale close_out_last_partial marker on "
                        f"{relpath} (status already \"{_state['prior_status']}\")\n"
                    )
                    commit_result = _commit_plan_flip(
                        worktree_root, relpath, message, written_text, _state["deliverable_id"],
                        record_completion=False,
                    )
                    if not commit_result.ok:
                        print(
                            f"{_PROG}: {opts.plan} cleared a stale close_out_last_partial "
                            f"marker but committing it failed: {commit_result.stderr}",
                            file=sys.stderr,
                        )
                        return 1
            print(
                f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" is terminal — "
                "cleared a stale close_out_last_partial marker"
            )
            return 0
        # Finding 1 (code-reviewer, c6169575 review): the ORIGINAL no-op branch
        # here gated committing entirely on "did THIS invocation flip the
        # file" -- a commit failure on a real flip leaves `status: implemented`
        # stranded on disk, uncommitted; the very next invocation reads that
        # frozen status, sets flipped=False, and would take this branch
        # unconditionally, never resuming the stranded commit. Any caller of
        # this CLI has no other path back in to recover it. Distinguish the
        # genuine terminal no-op (nothing on disk to commit) from a stranded
        # dirty write (a prior run's flip that never got committed) by
        # checking git status on this exact path -- only the latter attempts
        # a commit here.
        if (
            worktree_root is not None
            and relpath is not None
            and untracked_reason is None
            and _plan_path_dirty(worktree_root, relpath)
        ):
            resume_content, resume_err = _read_and_validate_resume_content(
                plan_path, git_common_dir
            )
            if resume_err is not None:
                print(resume_err, file=sys.stderr)
                return 1
            message = (
                f"{_PROG}: stamp status (resumed) {_state['prior_status']} on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, resume_content, _state["deliverable_id"],
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} has a stranded uncommitted status flip from a prior "
                    f"run, and committing it now failed too: {commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1
            print(
                f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" was already flipped "
                "on disk by a prior run but never committed — committed the stranded write now"
            )
            _close_halted_sibling_runs(plan_path, worktree_root)
            return _cascade_if_implemented(opts.plan, _state)
        print(f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" is terminal/deferred — no-op")
        if _state["prior_status"] == "implemented":
            _close_halted_sibling_runs(plan_path, worktree_root)
        return _cascade_if_implemented(opts.plan, _state)

    stamp_sha = ""
    # Commit ownership (see module docstring "Commit ownership" section): a real
    # flip just landed on disk -- commit it now, scoped to exactly this plan path.
    if worktree_root is not None and relpath is not None:
        if untracked_reason is not None:
            # The EM's decision (2026-08-06, commit-authored-content
            # reroute): an op whose contract is in-place mutation must not
            # be the thing that first-commits a file into git. The flip has
            # already landed on disk (above) -- report that plainly and
            # skip the commit rather than let `commit_authored_content`'s
            # own refusal (or a raw "ambiguous argument HEAD" git error)
            # leak through as if the flip itself had failed.
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- status flip landed on "
                "disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            # ASCII `->`, not the Unicode `→` the stdout success line below uses --
            # deliberate (code-reviewer Finding 5, c6169575 review): a commit
            # message is read by `git log`/`git show` in arbitrary terminals and
            # tooling (some of which still mangle non-ASCII), while the stdout
            # line is this process's own output, encoded and flushed by this
            # interpreter. Same event, two different portability requirements.
            message = f"{_PROG}: stamp status \"{_state['prior_status']}\" -> implemented on {relpath}\n"
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, _state["deliverable_id"],
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                    f"{commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1
            stamp_sha = commit_result.stdout.strip() if isinstance(commit_result.stdout, str) else ""

    if written_text is not None:
        _ac_open_rows_warning(opts.plan, written_text)

    if _state.get("override_applied"):
        # Loud on purpose (stdout, not stderr): this is the audit trail the
        # cross-repo memo asked for -- an operator overriding the
        # completeness verdict must see it echoed back, not have it land
        # silently alongside the ordinary flip line below.
        print(
            f"{_PROG}: {opts.plan} completeness verdict OVERRIDDEN by "
            f"{_state['override_by']} at {_state['override_at']} — reason: "
            f"{override_reason}"
        )

    print(f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" → implemented")

    _close_halted_sibling_runs(plan_path, worktree_root)

    # Under --no-commit no stamp sha exists; without the caller's sha the cascade refuses
    # every baton and the flip reports as failed while the baton strands at ready_to_fire.
    cascade_exit = (
        _run_cascade(opts.plan, _state["deliverable_id"], stamp_sha or opts.ship_sha or "")
        if opts.cascade
        else 0
    )

    # Archival occasion (see _archive_stamped_plan docstring): only attempted
    # when the flip itself was actually committed (worktree resolved, not
    # untracked) -- an uncommitted flip has nothing archival should be
    # allowed to move yet. Best-effort/advisory: a failure here is reported
    # on stderr and never changes this function's own exit code, mirroring
    # _ac_open_rows_warning's identical "never blocks, never reverts" posture.
    if worktree_root is not None and relpath is not None and untracked_reason is None:
        archive_err, archive_skipped = _archive_stamped_plan(plan_path, worktree_root, git_common_dir)
        if archive_err is not None:
            print(
                f"{_PROG}: {opts.plan} was stamped implemented and committed, but "
                f"the archival sweep failed: {archive_err}",
                file=sys.stderr,
            )
        elif archive_skipped:
            reasons = "; ".join(f"{s.get('id')}: {s.get('reason')}" for s in archive_skipped)
            print(
                f"{_PROG}: {opts.plan} was stamped implemented and committed, but "
                f"the archival sweep skipped it: {reasons}",
                file=sys.stderr,
            )

    return cascade_exit


def _stamp_superseded(opts: _Opts) -> int:
    """Perform the stamp-superseded verb (C2, docs/plans/2026-08-06-<this-
    plan>.md); returns the exit code.

    Purpose: `implemented` is machine-derivable from git evidence (did the
    work land) -- `superseded` is not. It requires naming WHAT superseded a
    plan, which is human/EM judgment this op cannot infer (not from
    `folded_into_workstream`, not from any other frontmatter field already on
    the plan). So this verb takes that judgment as a REQUIRED argument
    (``--by <successor-plan-path>``) and refuses outright without it, rather
    than defaulting or guessing -- the same discipline that keeps
    `stamp-implemented` itself from writing any status a caller merely
    asserts (see this module's docstring and `_FLIPPABLE_STATUSES`).

    Mirrors `_stamp_implemented`'s authorized-writer discipline (path
    containment, locked read-modify-write, writer-side commit ownership,
    exit-code conventions) exactly -- see that function's docstring for the
    shared machinery this one reuses verbatim. Diverges only where the verb
    itself differs:
      - requires `--by`, validated to exist on disk, before touching `--plan`
        at all (fail loud, no inference -- see module docstring "C2" note);
      - writes `superseded_by: <--by value>` alongside the status flip, the
        durable record of the judgment call this verb exists to capture;
      - never fires the terminal-state cascade (`_run_cascade` is specific to
        `deliverable.cascade_terminal`'s `stamp-implemented` semantics; a
        superseded plan has nothing live left to cascade).

    Negative-spec: NOT reachable from any automated sweep, cascade, or
    ceremony tail -- this function is only ever invoked from `main()`'s
    explicit `stamp-superseded` verb dispatch, itself only reachable via a
    human/EM-typed CLI invocation naming both `--plan` and `--by` by hand.
    No `@register_op`, no registry entry, no caller anywhere in this module
    or its siblings invokes it programmatically -- an operator must always
    supply the judgment call live.
    """
    if not opts.plan:
        print(f"{_PROG}: stamp-superseded requires --plan <path>", file=sys.stderr)
        return 1
    if not opts.by:
        print(
            f"{_PROG}: stamp-superseded requires --by <successor-plan-path> "
            "(no inference -- name what superseded this plan)",
            file=sys.stderr,
        )
        return 1
    if not os.path.exists(opts.by):
        print(f"{_PROG}: --by path not found: {opts.by}", file=sys.stderr)
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)

    from coordinator_core.archive_stamp import _resolve_repo_root_for
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    worktree_root, git_common_dir = _resolve_repo_root_for(plan_path)

    if worktree_root is not None:
        if contained_path(plan_path, [worktree_root]) is None:
            print(
                f"{_PROG}: --plan escapes the resolved git worktree: {opts.plan!r}",
                file=sys.stderr,
            )
            return 1

    by_value = opts.by
    _state: dict = {"flipped": False, "prior_status": None}

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = read_fm_field(split.fm_text, "status")
        if status is None:
            raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {opts.plan}")
        if status.startswith("#"):
            raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {opts.plan}")
        status = _strip_unquoted_trailing_comment(status)
        if status and status[0] in ("'", '"') and not status.endswith(status[0]):
            raise MutateAbort(
                f"{_PROG}: status value appears to carry a quoted-scalar-plus-trailing-comment, "
                f"which this CLI does not support -- remove the inline comment or the quotes "
                f"({opts.plan})"
            )
        status = unquote_yaml_scalar(status)

        if status == "superseded":
            _state["flipped"] = False
            _state["prior_status"] = status
            return old_text  # byte-identical -> locked_rmw skips the write

        if status in _FROZEN_STATUSES:
            # Terminal, but not already-superseded (implemented/abandoned/
            # deferred) -- refused, not silently no-op'd: those are distinct
            # judgment calls this verb must not overwrite quietly.
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is already terminal at status \"{status}\" -- "
                "stamp-superseded refuses to overwrite a different terminal status"
            )

        if status not in _FLIPPABLE_STATUSES:
            expected = ", ".join(_FLIPPABLE_STATUSES_ORDER)
            raise MutateAbort(
                f"{_PROG}: unexpected current status \"{status}\" for stamp-superseded — "
                f"expected one of: {expected}"
            )

        fm_text = replace_fm_field(split.fm_text, "status", "superseded")
        if read_fm_field(fm_text, "superseded_by") is not None:
            fm_text = replace_fm_field(fm_text, "superseded_by", by_value)
        else:
            fm_text = insert_fm_field(fm_text, "superseded_by", by_value, after_key="status")
        _state["flipped"] = True
        _state["prior_status"] = status
        return rebuild(split, fm_text)

    if opts.check:
        return _check_stamp(opts, plan_path, mutate, _state, worktree_root, "superseded")

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        if new_text != old_text:
            _write_plan_atomic(plan_path, new_text)

    if not _state["flipped"]:
        print(f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" is already superseded — no-op")
        return 0

    if worktree_root is not None and opts.no_commit:
        # The caller owns the commit and the archive move; the plan stays at its path.
        print(
            f"{_PROG}: {opts.plan} --no-commit: plan written to disk, commit and archive left to the caller",
            file=sys.stderr,
        )
    elif worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason: Optional[str] = None
        if not _head_resolves(worktree_root):
            untracked_reason = "in a git repo with no commits yet (HEAD does not resolve)"
        elif not _plan_tracked_in_head(worktree_root, relpath):
            untracked_reason = "not tracked in git (absent from HEAD)"

        if untracked_reason is not None:
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- status flip landed on "
                "disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            message = (
                f"{_PROG}: stamp status \"{_state['prior_status']}\" -> superseded "
                f"(by {by_value}) on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, None,
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                    f"{commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1

            # Archival occasion (see _archive_stamped_plan docstring, and the
            # identical call site in _stamp_implemented): only when the flip
            # itself actually committed. Best-effort/advisory only -- never
            # undoes or hides the stamp, never changes this function's exit
            # code.
            archive_err, archive_skipped = _archive_stamped_plan(plan_path, worktree_root, git_common_dir)
            if archive_err is not None:
                print(
                    f"{_PROG}: {opts.plan} was stamped superseded and committed, but "
                    f"the archival sweep failed: {archive_err}",
                    file=sys.stderr,
                )
            elif archive_skipped:
                reasons = "; ".join(f"{s.get('id')}: {s.get('reason')}" for s in archive_skipped)
                print(
                    f"{_PROG}: {opts.plan} was stamped superseded and committed, but "
                    f"the archival sweep skipped it: {reasons}",
                    file=sys.stderr,
                )

    print(
        f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" → superseded (by {by_value})"
    )
    return 0


def _stamp_reopened(opts: _Opts) -> int:
    """Perform the stamp-reopened verb (2026-08-16, PM-authorized directly);
    returns the exit code.

    Purpose: the ONLY writer that moves a plan OUT of ``implemented`` — see
    this module's docstring "stamp-reopened" section for the incident this
    repairs (a since-fixed defect stamped ``implemented`` while the plan's
    own spine still had open rows; 18 plans found by corpus scan). Moves
    ``implemented -> landed`` and NOTHING ELSE — no generic ``--to``, no
    other source/target pair; see the module docstring's negative-spec for
    why widening this verb's target set is how it becomes the false-clean
    it exists to repair.

    Precondition-gated on a COMPUTED verdict, never the caller's assertion:
    reuses ``directives_spine_worklist.compute_open_spine_row_gate`` (the
    same oracle `workstream_complete/__init__.py` already gates
    ``d-stamp-plan-implemented`` on) rather than writing a second, bespoke
    "does this plan have open spine rows" check — the standing convention
    this repo already follows for the AC-table oracle
    (`_ac_open_rows_warning` reuses `_ac_table_desync_finding` rather than
    re-deriving it). The plan itself is its own "governing plan" for this
    gate's purposes (it is the spine being reopened, not some other
    session's inherited baton) -- `governing_plan_slug` is the plan path's
    stem, used only for the gate's own human-readable summary/warn text,
    never for gate logic. Refuses unless the gate's `verdict` is exactly
    `"applicable"` with `open_count > 0` -- `"not-applicable"` (spine
    resolved, genuinely nothing open) and `"indeterminate"` (could not
    resolve the spine at all) both refuse: this verb requires POSITIVE
    evidence of an open row, not merely the absence of a clean verdict.

    Negative-spec: NOT reachable from any automated sweep, cascade, or
    ceremony tail -- mirrors `_stamp_superseded`'s identical negative-spec
    verbatim (see that function's docstring). Only ever invoked from
    `main()`'s explicit `stamp-reopened` verb dispatch, itself only
    reachable via a human/EM-typed CLI invocation naming both `--plan` and
    `--reason` by hand -- never looped over the corpus.

    Reverse cascade -- report, never auto-reverse (module docstring's
    "Reverse cascade" section): after a successful flip, this function
    reuses `_find_governing_handoff_paths` (the same reverse plan-
    ->handoff join `_refuse_if_live_foreign_holder` already performs, not a
    second lookup) to detect any handoff that may have been advanced by the
    original (now-known-false) cascade, and prints it as an advisory
    inconsistency note on stdout. It never mutates, claims, or reverses
    that handoff -- precedent (commit `2c5c7f907`) already ruled that
    artifacts describing work that genuinely landed stay as they are.

    Mirrors `_stamp_superseded`'s authorized-writer discipline (path
    containment, locked read-modify-write, writer-side commit ownership,
    exit-code conventions) exactly -- see that function's docstring for the
    shared machinery this one reuses verbatim. Diverges only where the verb
    itself differs:
      - requires `--reason`, a non-empty string, before touching `--plan`
        at all (fail loud, no bare `--force` -- mirrors `--override-reason`
        on `stamp-implemented`, not `--by`'s "path that must exist" shape,
        since a reopen reason is prose, not a filesystem reference);
      - refuses unless the CURRENT on-disk status is exactly `"implemented"`
        (not any member of `_FROZEN_STATUSES` -- a `superseded`/`abandoned`/
        `deferred` plan is a human judgment call this verb does not touch);
      - refuses unless `compute_open_spine_row_gate` confirms an open row;
      - writes `status: landed` plus `reopened_by`/`reopened_reason`/
        `reopened_at`, the durable audit trail of the judgment call this
        verb records (mirrors `superseded_by`'s role on `stamp-superseded`);
      - never fires the terminal-state cascade (`_run_cascade` is specific
        to `stamp-implemented`'s own semantics; a plan moving OUT of
        `implemented` has nothing new to cascade forward) -- instead prints
        the reverse-cascade advisory note described above.
    """
    if not opts.plan:
        print(f"{_PROG}: stamp-reopened requires --plan <path>", file=sys.stderr)
        return 1
    if not opts.reason or not opts.reason.strip():
        print(
            f"{_PROG}: stamp-reopened requires --reason \"<why>\" "
            "(state WHY this plan is being reopened -- no bare/blank reason)",
            file=sys.stderr,
        )
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)

    from coordinator_core.archive_stamp import _resolve_repo_root_for
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
    from coordinator_core.workstream_complete.directives_spine_worklist import (
        compute_open_spine_row_gate,
    )

    worktree_root, git_common_dir = _resolve_repo_root_for(plan_path)

    if worktree_root is not None:
        if contained_path(plan_path, [worktree_root]) is None:
            print(
                f"{_PROG}: --plan escapes the resolved git worktree: {opts.plan!r}",
                file=sys.stderr,
            )
            return 1

    gate = compute_open_spine_row_gate(plan_path.stem, plan_path)
    if gate.verdict != "applicable" or gate.open_count <= 0:
        print(
            f"{_PROG}: refusing to reopen {opts.plan}: the computed spine-row gate found "
            f"no open row ({gate.summary_line}) -- stamp-reopened only repairs a plan whose "
            "spine genuinely has an open row; the caller's own assertion is not evidence",
            file=sys.stderr,
        )
        return 1

    reason_value = opts.reason
    _state: dict = {"flipped": False, "prior_status": None, "deliverable_id": None}

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = read_fm_field(split.fm_text, "status")
        if status is None:
            raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {opts.plan}")
        if status.startswith("#"):
            raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {opts.plan}")
        status = _strip_unquoted_trailing_comment(status)
        if status and status[0] in ("'", '"') and not status.endswith(status[0]):
            raise MutateAbort(
                f"{_PROG}: status value appears to carry a quoted-scalar-plus-trailing-comment, "
                f"which this CLI does not support -- remove the inline comment or the quotes "
                f"({opts.plan})"
            )
        status = unquote_yaml_scalar(status)
        _state["deliverable_id"] = read_fm_field_unquoted(split.fm_text, "deliverable_id")

        if status != "implemented":
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is at status \"{status}\", not \"implemented\" -- "
                "stamp-reopened only moves implemented -> landed, no other transition"
            )

        from datetime import datetime, timezone

        from coordinator_core.session.core import attributable_session_id

        reopened_by = attributable_session_id() or "unknown-session"
        reopened_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        fm_text = replace_fm_field(split.fm_text, "status", "landed")
        fm_text = insert_fm_field(fm_text, "reopened_at", reopened_at, after_key="status")
        fm_text = insert_fm_field(fm_text, "reopened_reason", reason_value, after_key="status")
        fm_text = insert_fm_field(fm_text, "reopened_by", reopened_by, after_key="status")

        _state["flipped"] = True
        _state["prior_status"] = status
        _state["reopened_by"] = reopened_by
        _state["reopened_at"] = reopened_at
        return rebuild(split, fm_text)

    if opts.check:
        return _check_stamp(opts, plan_path, mutate, _state, worktree_root, "landed")

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        if new_text != old_text:
            _write_plan_atomic(plan_path, new_text)
        written_text = new_text

    if not _state["flipped"]:
        # Unreachable in practice (`mutate` either flips or raises MutateAbort
        # above), kept only as a defensive mirror of the sibling verbs' shape.
        return 1

    if worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason: Optional[str] = None
        if not _head_resolves(worktree_root):
            untracked_reason = "in a git repo with no commits yet (HEAD does not resolve)"
        elif not _plan_tracked_in_head(worktree_root, relpath):
            untracked_reason = "not tracked in git (absent from HEAD)"

        if untracked_reason is not None:
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- status flip landed on "
                "disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            message = (
                f"{_PROG}: stamp status \"{_state['prior_status']}\" -> landed "
                f"(reopened, reason: {reason_value}) on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, _state["deliverable_id"],
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                    f"{commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1

    print(
        f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" → landed (reopened by "
        f"{_state['reopened_by']} at {_state['reopened_at']} — reason: {reason_value})"
    )

    # Reverse-cascade advisory (report only -- see module docstring "Reverse
    # cascade" and this function's own docstring): the original flip may have
    # advanced a governing handoff. Detected here, AFTER the write/commit
    # above already landed -- this note never gates or reverses the reopen.
    if worktree_root is not None:
        governing = _find_governing_handoff_paths(worktree_root, plan_path, _state["deliverable_id"])
        for handoff_path in governing:
            try:
                handoff_text = handoff_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue  # advisory-only cascade note; an unreadable governing handoff is skipped, never gates the reopen
            split = split_frontmatter(handoff_text)
            if split is None:
                continue
            deployment_state = read_fm_field_unquoted(split.fm_text, "deployment_state")
            print(
                f"{_PROG}: NOTE: {handoff_path} governs this plan and carries "
                f"deployment_state={deployment_state!r} -- it may have been advanced by the "
                "original (now-reopened) implemented flip's cascade; this op does NOT walk "
                "that back, reported for operator awareness only",
                file=sys.stderr,
            )

    return 0


def _stamp_blocked(opts: _Opts) -> int:
    """Perform the stamp-blocked verb (C1, docs/plans/2026-09-23-plan-blocked-
    state.md); returns the exit code.

    Records "this approved plan is held by something outside it, and why".
    Accepts source `approved` only. A source already `blocked` with the SAME
    `--reason` is a byte-identical no-op (idempotent re-run); a `blocked`
    source with a DIFFERENT reason rewrites `status_reason` only, leaving
    `status` untouched. Any other source raises `MutateAbort`, naming the
    status and "expected: approved" -- `blocked` is deliberately in neither
    `_FROZEN_STATUSES` nor `_FLIPPABLE_STATUSES` (see those definitions), so
    this is the ONLY writer of `status: blocked`.

    Uses the same shared machinery `_stamp_rung`'s docstring documents
    (`_resolve_worktree_root_and_check_containment`, `_read_and_normalize_
    status`, `locked_rmw` + `MutateAbort`, `_relpath_for_commit` /
    `_head_resolves` / `_plan_tracked_in_head` / `_commit_plan_flip`) rather
    than a fourth hand-copy.

    Negative-spec: no `@register_op`, no sweep/cascade/ceremony caller --
    typed by a human/EM only, mirroring `_stamp_reopened`'s identical
    negative-spec. Never fires `_run_cascade` (specific to `stamp-
    implemented`'s own semantics).
    """
    if not opts.plan:
        print(f"{_PROG}: stamp-blocked requires --plan <path>", file=sys.stderr)
        return 1
    if not opts.reason or not opts.reason.strip():
        print(
            f"{_PROG}: stamp-blocked requires --reason \"<why>\" "
            "(state WHY this plan is blocked -- no bare/blank reason)",
            file=sys.stderr,
        )
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)
    plan_display: str = opts.plan

    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    worktree_root, git_common_dir, refusal = _resolve_worktree_root_and_check_containment(
        plan_path, plan_display
    )
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 1

    reason_value = opts.reason
    _state: dict = {"flipped": False, "prior_status": None, "deliverable_id": None}

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = _read_and_normalize_status(split.fm_text, plan_display)
        _state["deliverable_id"] = read_fm_field_unquoted(split.fm_text, "deliverable_id")
        _state["prior_status"] = status

        if status == "blocked":
            existing_reason = read_fm_field_unquoted(split.fm_text, "status_reason")
            if existing_reason == reason_value:
                _state["flipped"] = False
                return old_text  # byte-identical -> locked_rmw skips the write
            fm_text = replace_fm_field(split.fm_text, "status_reason", reason_value)
            _state["flipped"] = True
            return rebuild(split, fm_text)

        if status != "approved":
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is at status \"{status}\" -- stamp-blocked refuses "
                "a non-approved source, expected: approved"
            )

        fm_text = replace_fm_field(split.fm_text, "status", "blocked")
        if read_fm_field(fm_text, "status_reason") is not None:
            fm_text = replace_fm_field(fm_text, "status_reason", reason_value)
        else:
            fm_text = insert_fm_field(fm_text, "status_reason", reason_value, after_key="status")

        _state["flipped"] = True
        return rebuild(split, fm_text)

    if opts.check:
        return _check_stamp(opts, plan_path, mutate, _state, worktree_root, "blocked")

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        if new_text != old_text:
            _write_plan_atomic(plan_path, new_text)
        written_text = new_text

    if not _state["flipped"]:
        print(
            f"{_PROG}: {opts.plan} status \"blocked\" already carries reason "
            f"{reason_value!r} -- no-op"
        )
        return 0

    if worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason: Optional[str] = None
        if not _head_resolves(worktree_root):
            untracked_reason = "in a git repo with no commits yet (HEAD does not resolve)"
        elif not _plan_tracked_in_head(worktree_root, relpath):
            untracked_reason = "not tracked in git (absent from HEAD)"

        if untracked_reason is not None:
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- status flip landed on "
                "disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            message = (
                f"{_PROG}: stamp status \"{_state['prior_status']}\" -> blocked "
                f"(reason: {reason_value}) on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, _state["deliverable_id"],
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                    f"{commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1

    print(
        f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" → blocked "
        f"(reason: {reason_value})"
    )
    return 0


def _stamp_unblocked(opts: _Opts) -> int:
    """Perform the stamp-unblocked verb (C1, docs/plans/2026-09-23-plan-
    blocked-state.md); returns the exit code.

    The only exit from `status: blocked`, returning a plan to `approved`
    and removing `status_reason` entirely. Accepts source `blocked` only --
    any other source raises `MutateAbort`, naming the status and "expected:
    blocked". Deliberately NOT wired as a `stamp-approved` re-entry source
    (module Anti-scope): `stamp-approved` fires automatically from the
    exec-auth stamp path, and accepting `blocked` there would silently
    clear a hold as a side effect.

    Same shared machinery as `_stamp_blocked` (see that function's
    docstring) -- no fourth hand-copy.
    """
    if not opts.plan:
        print(f"{_PROG}: stamp-unblocked requires --plan <path>", file=sys.stderr)
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)
    plan_display: str = opts.plan

    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    worktree_root, git_common_dir, refusal = _resolve_worktree_root_and_check_containment(
        plan_path, plan_display
    )
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 1

    _state: dict = {"flipped": False, "prior_status": None, "deliverable_id": None}

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = _read_and_normalize_status(split.fm_text, plan_display)
        _state["deliverable_id"] = read_fm_field_unquoted(split.fm_text, "deliverable_id")
        _state["prior_status"] = status

        if status != "blocked":
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is at status \"{status}\" -- stamp-unblocked refuses "
                "a non-blocked source, expected: blocked"
            )

        fm_text = replace_fm_field(split.fm_text, "status", "approved")
        fm_text = remove_fm_field(fm_text, "status_reason")

        _state["flipped"] = True
        return rebuild(split, fm_text)

    if opts.check:
        return _check_stamp(opts, plan_path, mutate, _state, worktree_root, "approved")

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        if new_text != old_text:
            _write_plan_atomic(plan_path, new_text)
        written_text = new_text

    if not _state["flipped"]:
        # Unreachable in practice (`mutate` either flips or raises MutateAbort
        # above), kept only as a defensive mirror of the sibling verbs' shape.
        return 1

    if worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason: Optional[str] = None
        if not _head_resolves(worktree_root):
            untracked_reason = "in a git repo with no commits yet (HEAD does not resolve)"
        elif not _plan_tracked_in_head(worktree_root, relpath):
            untracked_reason = "not tracked in git (absent from HEAD)"

        if untracked_reason is not None:
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- status flip landed on "
                "disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            message = (
                f"{_PROG}: stamp status \"blocked\" -> approved on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, _state["deliverable_id"],
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                    f"{commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1

    print(f"{_PROG}: {opts.plan} status \"blocked\" → approved")
    return 0


# Source statuses `stamp-abandoned` accepts -- a plan cancelled before (or
# during, from a hold) execution ever produced anything worth keeping. Does
# NOT include `executing`/`landed` (work is already in flight -- see
# `_stamp_abandoned`'s own docstring for why those refuse toward
# `closed_partial`/`stamp-superseded` instead) or any `_FROZEN_STATUSES`
# member (a human judgment call already made; this verb never overwrites a
# different terminal status, mirroring `_stamp_superseded`'s identical
# refusal).
_ABANDONABLE_STATUSES = frozenset({"draft", "reviewed", "approved", "blocked"})


def _stamp_abandoned(opts: _Opts) -> int:
    """Perform the stamp-abandoned verb (IBPBE-B04c, docs/plans/2026-09-26-
    inbox-blitz-part-b-engine-defects.md); returns the exit code.

    Purpose: a plan cancelled BEFORE execution ever produced anything worth
    keeping has no writer today -- `stamp-superseded` requires naming a
    successor plan (there may be none), and `stamp-implemented` never
    accepts a bare cancellation. This verb records that judgment call
    directly: legal from `draft`, `reviewed`, `approved` and `blocked`
    (`_ABANDONABLE_STATUSES`) only -- a plan already `executing`/`landed`
    has work in flight, and `implemented` plus every other
    `_FROZEN_STATUSES` member is a different terminal judgment already
    made. Both refuse, naming the two verbs that DO fit those shapes
    (`closed_partial` for a genuine delivered tranche, `stamp-superseded`
    for an already-existing successor) rather than silently accepting a
    cancellation that would misrepresent either.

    Mirrors `_stamp_superseded`'s authorized-writer discipline (path
    containment via `_resolve_worktree_root_and_check_containment`, status
    parsing via `_read_and_normalize_status`, locked read-modify-write,
    writer-side commit ownership, exit-code conventions) exactly, per this
    row's own instruction ("modelled on stamp-superseded's arm") -- see that
    function's docstring for the shared machinery this one reuses. Diverges
    only where the verb itself differs:
      - requires `--reason`, a non-empty string (written as `status_reason`,
        mirroring `_stamp_blocked`'s field, not `_by`'s "path that must
        exist" shape -- an abandon reason is prose, not a successor plan);
      - writes `status_reason` alongside the status flip, the durable record
        of the judgment call this verb exists to capture;
      - never fires the terminal-state cascade (`_run_cascade` is specific
        to `stamp-implemented`'s own semantics; an abandoned plan has
        nothing live left to cascade).

    Negative-spec: NOT reachable from any automated sweep, cascade, or
    ceremony tail -- mirrors `_stamp_superseded`'s identical negative-spec
    verbatim (see that function's docstring). Only ever invoked from
    `main()`'s explicit `stamp-abandoned` verb dispatch, itself only
    reachable via a human/EM-typed CLI invocation naming both `--plan` and
    `--reason` by hand -- never looped over the corpus.
    """
    if not opts.plan:
        print(f"{_PROG}: stamp-abandoned requires --plan <path>", file=sys.stderr)
        return 1
    if not opts.reason or not opts.reason.strip():
        print(
            f"{_PROG}: stamp-abandoned requires --reason \"<why>\" "
            "(state WHY this plan is abandoned -- no bare/blank reason)",
            file=sys.stderr,
        )
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)
    plan_display: str = opts.plan

    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    worktree_root, git_common_dir, refusal = _resolve_worktree_root_and_check_containment(
        plan_path, plan_display
    )
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 1

    reason_value = opts.reason
    _state: dict = {"flipped": False, "prior_status": None, "deliverable_id": None}

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = _read_and_normalize_status(split.fm_text, plan_display)
        _state["deliverable_id"] = read_fm_field_unquoted(split.fm_text, "deliverable_id")
        _state["prior_status"] = status

        if status not in _ABANDONABLE_STATUSES:
            expected = ", ".join(sorted(_ABANDONABLE_STATUSES))
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is at status \"{status}\" -- stamp-abandoned "
                f"refuses this source (expected one of: {expected}); if the plan "
                "delivered a genuine, load-bearing tranche use closed_partial, or if "
                "a successor plan already exists use stamp-superseded instead"
            )

        fm_text = replace_fm_field(split.fm_text, "status", "abandoned")
        if read_fm_field(fm_text, "status_reason") is not None:
            fm_text = replace_fm_field(fm_text, "status_reason", reason_value)
        else:
            fm_text = insert_fm_field(fm_text, "status_reason", reason_value, after_key="status")

        _state["flipped"] = True
        return rebuild(split, fm_text)

    if opts.check:
        return _check_stamp(opts, plan_path, mutate, _state, worktree_root, "abandoned")

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        if new_text != old_text:
            _write_plan_atomic(plan_path, new_text)
        written_text = new_text

    if not _state["flipped"]:
        # Unreachable in practice (`mutate` either flips or raises MutateAbort
        # above), kept only as a defensive mirror of the sibling verbs' shape.
        return 1

    if worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason: Optional[str] = None
        if not _head_resolves(worktree_root):
            untracked_reason = "in a git repo with no commits yet (HEAD does not resolve)"
        elif not _plan_tracked_in_head(worktree_root, relpath):
            untracked_reason = "not tracked in git (absent from HEAD)"

        if untracked_reason is not None:
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- status flip landed on "
                "disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            message = (
                f"{_PROG}: stamp status \"{_state['prior_status']}\" -> abandoned "
                f"(reason: {reason_value}) on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, _state["deliverable_id"],
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                    f"{commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1

    print(
        f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" → abandoned "
        f"(reason: {reason_value})"
    )
    return 0


# Stand-down verbs: the honest exits from `executing` for a session that ends
# with work still open. `executing` is the liveness signal pickup, the cadence
# promoters and the claim machinery read, so a plan whose session has stood
# down must be able to leave it without asserting delivery (`stamp-implemented`
# is gated on a passing exit criterion). verb -> (target status, legal sources).
# `abandoned` is deliberately absent: `_stamp_abandoned` refuses work in flight.
#
# `stamp-unstaled` is the one exit from a stale deferral (a draft|reviewed plan
# parked by `stamp-deferred` with a `stale...` reason): it returns the plan to
# the status recorded in the `[from: <status>]` suffix `stamp-deferred` appends
# to `status_reason`, and clears the reason. Its target is read from the plan,
# so the table carries "" for it. Any other deferral is refused untouched.
_STANDDOWN_VERBS = {
    "stamp-landed": ("landed", frozenset({"executing"})),
    "stamp-deferred": ("deferred", frozenset({"executing", "landed", "draft", "reviewed"})),
    "stamp-unstaled": ("", frozenset({"deferred"})),
}
_STALE_REOPEN_STATUSES = frozenset({"draft", "reviewed"})
_STALE_REASON_RE = re.compile(r"^\s*stale\b", re.IGNORECASE)
_DEFERRED_FROM_RE = re.compile(r"\s*\[from: (draft|reviewed)\]\s*$")


def stale_reopen_target(status_reason: Optional[str]) -> Optional[str]:
    """Prior status a stale deferral returns to, or None when `status_reason`
    does not mark a recoverable stale deferral (no `stale` lead, no marker)."""
    if not status_reason or not _STALE_REASON_RE.match(status_reason):
        return None
    m = _DEFERRED_FROM_RE.search(status_reason)
    return m.group(1) if m else None


def _stamp_standdown(opts: _Opts) -> int:
    """Perform `stamp-landed` / `stamp-deferred`; returns the exit code.

    `stamp-landed`: executing -> landed. Every chunk's code is on the branch but
    a spine row is undisposed; `landed` is non-terminal and re-enters
    `stamp-implemented` later. `stamp-deferred`: executing|landed|draft|reviewed
    -> deferred. Remaining work is paused pending another workstream (frozen,
    resumable by a human judgment call only). From draft|reviewed the prior
    status is appended to `status_reason` as `[from: <status>]`.
    `stamp-unstaled`: deferred -> that recorded status, only when the reason
    leads with `stale` and carries the marker; clears `status_reason`; its
    `--reason` is optional.

    `stamp-landed`/`stamp-deferred` require a non-blank `--reason`, written as
    `status_reason` (the durable record of the stand-down). None asserts
    completeness, so none fires `_run_cascade`. Same shared machinery as
    `_stamp_abandoned`; `--no-commit` leaves the commit to the caller. Typed by a
    human/EM only, never reachable from a sweep or cascade; the one engine caller is
    ``close_background._land_plan_after_refusal`` (every row closed, ``stamp-implemented`` refused on wiring).
    """
    verb = opts.verb or ""
    target, sources = _STANDDOWN_VERBS[verb]
    unstale = verb == "stamp-unstaled"
    if not opts.plan:
        print(f"{_PROG}: {verb} requires --plan <path>", file=sys.stderr)
        return 1
    if not unstale and (not opts.reason or not opts.reason.strip()):
        print(
            f"{_PROG}: {verb} requires --reason \"<why>\" "
            f"(state WHY this plan is standing down at {target} -- no bare/blank reason)",
            file=sys.stderr,
        )
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)
    plan_display: str = opts.plan

    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    worktree_root, git_common_dir, refusal = _resolve_worktree_root_and_check_containment(
        plan_path, plan_display
    )
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 1

    reason_value = opts.reason
    _state: dict = {"prior_status": None, "deliverable_id": None, "target": target}

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = _read_and_normalize_status(split.fm_text, plan_display)
        _state["deliverable_id"] = read_fm_field_unquoted(split.fm_text, "deliverable_id")
        _state["prior_status"] = status

        if status not in sources:
            expected = ", ".join(sorted(sources))
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is at status \"{status}\" -- {verb} "
                f"refuses this source (expected one of: {expected})"
            )

        if unstale:
            reopen_to = stale_reopen_target(
                read_fm_field_unquoted(split.fm_text, "status_reason")
            )
            if reopen_to is None:
                raise MutateAbort(
                    f"{_PROG}: {opts.plan} is deferred but not as a stale deferral "
                    "(status_reason must lead with \"stale\" and end \"[from: draft|reviewed]\") "
                    "-- stamp-unstaled refuses it"
                )
            _state["target"] = reopen_to
            fm_text = replace_fm_field(split.fm_text, "status", reopen_to)
            return rebuild(split, remove_fm_field(fm_text, "status_reason"))

        fm_text = replace_fm_field(split.fm_text, "status", target)
        if status in _STALE_REOPEN_STATUSES:
            _state["reason"] = f"{reason_value.strip()} [from: {status}]"
        else:
            _state["reason"] = reason_value
        if read_fm_field(fm_text, "status_reason") is not None:
            fm_text = replace_fm_field(fm_text, "status_reason", _state["reason"])
        else:
            fm_text = insert_fm_field(fm_text, "status_reason", _state["reason"], after_key="status")
        return rebuild(split, fm_text)

    if opts.check:
        return _check_stamp(opts, plan_path, mutate, _state, worktree_root)

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        _write_plan_atomic(plan_path, new_text)
        written_text = new_text

    shown_reason = _state.get("reason") or (
        (opts.reason or "").strip() or "stale deferral re-opened on pickup"
    )
    if worktree_root is not None and opts.no_commit:
        print(
            f"{_PROG}: {opts.plan} --no-commit: plan written to disk, commit left to the caller",
            file=sys.stderr,
        )
    elif worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason: Optional[str] = None
        if not _head_resolves(worktree_root):
            untracked_reason = "in a git repo with no commits yet (HEAD does not resolve)"
        elif not _plan_tracked_in_head(worktree_root, relpath):
            untracked_reason = "not tracked in git (absent from HEAD)"

        if untracked_reason is not None:
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- status flip landed on "
                "disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            message = (
                f"{_PROG}: stamp status \"{_state['prior_status']}\" -> {_state['target']} "
                f"(reason: {shown_reason}) on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, _state["deliverable_id"],
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                    f"{commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1

    print(
        f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" → {_state['target']} "
        f"(reason: {shown_reason})"
    )
    return 0


def _stamp_rung(
    opts: _Opts, verb: str, target_status: str, allow_landed_reentry: bool = False
) -> int:
    """Shared body for the three rung-advance verbs (C2, docs/plans/2026-08-20-
    the-rungs-get-writers.md): ``stamp-reviewed`` (target ``reviewed``),
    ``stamp-approved`` (target ``approved``), and ``stamp-executing`` (target
    ``executing``). Templated on ``_stamp_implemented``/``_stamp_superseded``'s
    programmatic-caller and commit-ownership contract (path containment,
    locked read-modify-write, writer-side commit ownership via
    ``_commit_plan_flip``, exit-code conventions) -- see those functions'
    docstrings for the shared machinery this one reuses verbatim. Uses the
    genuinely-identical status-parsing (``_read_and_normalize_status``) and
    worktree-resolution-plus-containment (``_resolve_worktree_root_and_check_
    containment``) primitives C1 extracted specifically for these three new
    verbs to build on (AC7's four edge cases survive by construction, not by
    a fourth hand-copy).

    Positively ceremony-reachable, unlike ``_stamp_superseded``/``_stamp_
    reopened``'s negative-spec (never copy their "not reachable from any
    sweep/cascade/ceremony tail" wording onto these three): ``stamp-reviewed``
    fires from inside the ``review-exec-auth-stamp`` binary (AC10),
    ``stamp-approved`` fires from inside the exec-auth stamp path (AC8), and
    ``stamp-executing`` fires from inside ``session.claims.claim_plan(...,
    for_execution=True)`` (AC11) -- each a genuine ceremony call site this
    module gains, not merely a human-typed CLI line.

    Uniform semantics (AC2-AC6), all keyed off ``target_status``'s own index
    in ``_FLIPPABLE_STATUSES_ORDER``:
      - a `_FROZEN_STATUSES` source refuses, non-zero, naming the status
        (AC2) -- these three verbs assert no completeness, so a terminal
        plan is never silently reinterpreted as "still climbing the rungs";
      - a source outside `_FLIPPABLE_STATUSES` (and not frozen either)
        aborts non-zero, naming the status and the expected set (AC5);
      - a source already AT OR PAST `target_status`'s rung is an rc-0 no-op
        that WRITES NOTHING (AC4) -- the same byte-identical-return shape
        `_stamp_implemented`'s frozen branch and `_stamp_reopened`'s
        already-implemented-only gate establish;
      - ``allow_landed_reentry`` (``stamp-executing`` only, AC6): `landed`
        sits PAST `executing` in `_FLIPPABLE_STATUSES_ORDER`, so the generic
        at-or-past rule above would treat it as a no-op -- but `landed` is
        exactly `stamp-reopened`'s own re-park target, and the re-execution
        flow that follows a reopen re-enters the plan claim and fires
        `stamp-executing` on that landed plan. Treating that as "already
        past" leaves the plan reading `landed` while executors are actively
        running it -- reintroducing the exact status lie this plan removes.
        So `landed` is special-cased here as a legitimate re-entry source
        that DOES flip, for this one target only.

    Never fires the terminal-state cascade (`_run_cascade` is specific to
    `stamp-implemented`'s `deliverable.cascade_terminal` semantics) and never
    accepts `--by`/`--reason`/`--override-reason` -- `main()` rejects all
    three per its existing argument-rejection idiom before this function is
    ever called (AC3: none of these verbs assert completeness, so none may
    claim to override a completeness verdict).
    """
    if not opts.plan:
        print(f"{_PROG}: {verb} requires --plan <path>", file=sys.stderr)
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)
    # Bound once after the guard above so the mutate closure carries a `str`
    # rather than `opts.plan`'s declared `str | None`.
    plan_display: str = opts.plan

    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    worktree_root, git_common_dir, refusal = _resolve_worktree_root_and_check_containment(
        plan_path, plan_display
    )
    if refusal is not None:
        print(refusal, file=sys.stderr)
        return 1

    target_index = _FLIPPABLE_STATUSES_ORDER.index(target_status)
    _state: dict = {"flipped": False, "prior_status": None, "deliverable_id": None}

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = _read_and_normalize_status(split.fm_text, plan_display)
        _state["deliverable_id"] = read_fm_field_unquoted(split.fm_text, "deliverable_id")

        if status in _FROZEN_STATUSES:
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is at frozen status \"{status}\" -- {verb} refuses "
                "a frozen source"
            )

        if status not in _FLIPPABLE_STATUSES:
            expected = ", ".join(_FLIPPABLE_STATUSES_ORDER)
            raise MutateAbort(
                f"{_PROG}: unexpected current status \"{status}\" for {verb} — "
                f"expected one of: {expected}"
            )

        status_index = _FLIPPABLE_STATUSES_ORDER.index(status)
        is_reentry = allow_landed_reentry and status == "landed"

        if (
            status == "executing"
            and target_status in ("reviewed", "approved")
            and check_approved_body(text)[0] == APPROVED_BODY_CHANGED
        ):
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is executing and its body changed since approval; "
                f"{verb} cannot re-approve it. "
                "Use `review-exec-auth-stamp restamp <plan> --by <reviewer> --reason <text>`."
            )

        if not is_reentry and status_index >= target_index:
            _state["flipped"] = False
            _state["prior_status"] = status
            if target_status == "approved":
                repaired = repair_absent_approved_stamp(text)
                if repaired != text:
                    _state["flipped"] = True
                    return repaired
            return old_text  # byte-identical -> locked_rmw skips the write

        fm_text = replace_fm_field(split.fm_text, "status", target_status)
        _state["flipped"] = True
        _state["prior_status"] = status
        flipped_text = rebuild(split, fm_text)
        if target_status == "approved":
            return stamp_approved_body_sha(flipped_text)
        return flipped_text

    if opts.check:
        return _check_stamp(opts, plan_path, mutate, _state, worktree_root, target_status)

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        if new_text != old_text:
            _write_plan_atomic(plan_path, new_text)
        written_text = new_text

    if not _state["flipped"]:
        print(
            f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" is already at or past "
            f"\"{target_status}\" — no-op",
            # stderr: stdout is a single machine-read path for apply-plan token substitution.
            file=sys.stderr,
        )
        return 0

    if worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason: Optional[str] = None
        head_ok = _head_resolves(worktree_root)
        if not head_ok:
            untracked_reason = "in a git repo with no commits yet (HEAD does not resolve)"
        elif not _plan_tracked_in_head(worktree_root, relpath):
            untracked_reason = "not tracked in git (absent from HEAD)"

        # The approved rung is the one that first-commits an untracked plan: the op that
        # marks a plan ready owns landing it. Every other rung leaves it uncommitted.
        first_commit = untracked_reason is not None and head_ok and target_status == "approved"
        if untracked_reason is not None and not first_commit:
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- status flip landed on "
                "disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            message = (
                f"{_PROG}: stamp status \"{_state['prior_status']}\" -> {target_status} "
                f"on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, _state["deliverable_id"],
                new_file=first_commit,
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} status flip succeeded but committing it failed: "
                    f"{commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1

    print(
        f"{_PROG}: {opts.plan} status \"{_state['prior_status']}\" → {target_status}"
    )
    return 0


def _stamp_reviewed(opts: _Opts) -> int:
    """Perform the stamp-reviewed verb (C2): flips ``draft -> reviewed``.

    See ``_stamp_rung`` for the shared contract (AC2-AC5). Fires from inside
    the ``review-exec-auth-stamp`` binary (AC10) -- from its ``mark-reviewed``
    verb at review-integration completion (the producer that actually leaves a
    plan observable at this rung) and, redundantly and as an at-or-past no-op
    by then, from its ``stamp`` verb at PM execution-approval -- ceremony-
    reachable by design, not a human-typed CLI line (see ``_stamp_rung``'s own docstring
    for why this positively diverges from ``_stamp_superseded``/``_stamp_
    reopened``'s negative-spec).
    """
    return _stamp_rung(opts, "stamp-reviewed", "reviewed")


def _stamp_approved(opts: _Opts) -> int:
    """Perform the stamp-approved verb (C2): flips ``draft``/``reviewed`` ->
    ``approved``.

    See ``_stamp_rung`` for the shared contract (AC2-AC5). Fires from inside
    the exec-auth stamp path, in a separate lock+commit after that path
    returns 0 (AC8) -- ceremony-reachable by design, not a human-typed CLI
    line (see ``_stamp_rung``'s own docstring for why this positively
    diverges from ``_stamp_superseded``/``_stamp_reopened``'s negative-spec).
    """
    return _stamp_rung(opts, "stamp-approved", "approved")


def _stamp_executing(opts: _Opts) -> int:
    """Perform the stamp-executing verb (C2): flips ``draft``/``reviewed``/
    ``approved`` -> ``executing``, and additionally accepts ``landed`` as a
    legitimate re-entry source (AC6) -- see ``_stamp_rung``'s own docstring
    for why ``landed``, which sits PAST ``executing`` in
    ``_FLIPPABLE_STATUSES_ORDER``, must flip here rather than no-op.

    See ``_stamp_rung`` for the shared contract (AC2-AC5). Fires from inside
    ``session.claims.claim_plan(..., for_execution=True)``, anchored on
    claim success (AC11) -- ceremony-reachable by design, not a human-typed
    CLI line (see ``_stamp_rung``'s own docstring for why this positively
    diverges from ``_stamp_superseded``/``_stamp_reopened``'s negative-spec).
    """
    return _stamp_rung(opts, "stamp-executing", "executing", allow_landed_reentry=True)


def _stamp_review_verified(opts: _Opts) -> int:
    """Perform the stamp-review-verified verb (C6a, docs/plans/2026-08-20-
    the-rungs-get-writers.md); returns the exit code.

    Writes ``review_verified_by`` / ``review_verified_at`` /
    ``review_verified_findings`` alongside a plan already sitting at the
    terminal ``implemented`` status -- mirrors ``_stamp_implemented``'s
    existing ``status_override_{by,reason,at}`` write shape verbatim (same
    ``insert_fm_field(..., after_key="status")`` idiom, same reversed
    insertion order so the last-inserted field ends up first on disk,
    giving on-disk order ``status -> review_verified_by ->
    review_verified_findings -> review_verified_at``), in ONE
    ``locked_rmw`` closure (AC14) -- the read-check-write sequence for the
    attest fields cannot race a concurrent attest/flip on the same plan.

    ``review_verified_findings`` carries the REVIEW-TRAIL **path**
    (e.g. ``state/review-trail/findings/...``), never a bare count -- a
    count drifts from the record already on disk and cannot distinguish a
    P1 from a nitpick (dispatch brief, C6a).

    IDEMPOTENCE (AC14) -- the named key is ``review_verified_findings``,
    the review-trail path itself (stated explicitly per the dispatch
    brief: "the sender asked which key we use and their tripwire will be
    built against the answer"): re-running this verb with the SAME
    ``--findings`` path already on disk is a byte-identical no-op
    (``locked_rmw`` skips the write, AC14's "re-runs the same wrap -- no
    second write"); a genuine SECOND review produces a NEW review-trail
    record at a different path, so a different ``--findings`` value always
    writes (AC14's "a second review -- writes"), overwriting the prior
    attest's by/at/findings with the new review's -- this field means "the
    most recently verified review", not "the first one ever recorded".

    Refuses (non-zero, no write) unless the plan's on-disk ``status`` is
    EXACTLY ``implemented`` -- this attest asserts a completed review OF a
    terminal implementation; a plan not yet (or no longer) ``implemented``
    has nothing for this verb to attest against. Deliberately narrower
    than ``_FROZEN_STATUSES``: ``superseded``/``abandoned``/``deferred``
    are refused too, same as any non-``implemented`` status, per the same
    reasoning ``_read_and_validate_resume_content`` already applies (only
    ``implemented`` is a state this attest can mean anything against).

    Never flips ``status`` itself (that is ``stamp-implemented``'s job
    alone, unchanged) and never fires the terminal-state cascade
    (``_run_cascade`` is specific to ``stamp-implemented``'s own flip
    semantics; an attest write has nothing new to cascade). A real
    (non-no-op) write is committed by this function immediately after it
    lands, scoped to exactly the plan path -- mirrors
    ``_stamp_superseded``'s identical writer-side commit-ownership shape
    (``_commit_plan_flip``), not a third invented commit path.

    Negative-spec: does NOT accept ``--by``/``--reason``/
    ``--override-reason`` -- ``main()`` rejects all three out-of-verb, the
    same existing argument-rejection idiom every other verb already uses
    (see the module's Anti-scope: "Do not add ``--by`` or ``--reason`` to
    the new verbs").
    """
    if not opts.plan:
        print(f"{_PROG}: stamp-review-verified requires --plan <path>", file=sys.stderr)
        return 1
    if not opts.findings:
        print(
            f"{_PROG}: stamp-review-verified requires --findings <review-trail-path> "
            "(the record already on disk under state/review-trail/findings/ -- "
            "not a bare count)",
            file=sys.stderr,
        )
        return 1
    if not os.path.exists(opts.plan):
        print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
        return 1

    plan_path = Path(opts.plan)

    from coordinator_core.archive_stamp import _resolve_repo_root_for
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw

    worktree_root, git_common_dir = _resolve_repo_root_for(plan_path)

    if worktree_root is not None:
        if contained_path(plan_path, [worktree_root]) is None:
            print(
                f"{_PROG}: --plan escapes the resolved git worktree: {opts.plan!r}",
                file=sys.stderr,
            )
            return 1

    findings_value = opts.findings
    _state: dict = {"flipped": False, "prior_status": None}

    def mutate(old_text: str) -> str:
        text = old_text.replace("\r\n", "\n")

        split = split_frontmatter(text)
        if split is None:
            raise MutateAbort(f"{_PROG}: no parseable YAML frontmatter in {opts.plan}")

        status = read_fm_field(split.fm_text, "status")
        if status is None:
            raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {opts.plan}")
        if status.startswith("#"):
            raise MutateAbort(f"{_PROG}: no \"status\" field found in frontmatter of {opts.plan}")
        status = _strip_unquoted_trailing_comment(status)
        if status and status[0] in ("'", '"') and not status.endswith(status[0]):
            raise MutateAbort(
                f"{_PROG}: status value appears to carry a quoted-scalar-plus-trailing-comment, "
                f"which this CLI does not support -- remove the inline comment or the quotes "
                f"({opts.plan})"
            )
        status = unquote_yaml_scalar(status)
        _state["prior_status"] = status

        if status != "implemented":
            raise MutateAbort(
                f"{_PROG}: {opts.plan} is at status \"{status}\", not \"implemented\" -- "
                "stamp-review-verified only attests a plan already terminal at implemented"
            )

        existing_findings = read_fm_field_unquoted(split.fm_text, "review_verified_findings")
        if existing_findings == findings_value:
            _state["flipped"] = False
            return old_text  # byte-identical -> locked_rmw skips the write; idempotent re-run

        from datetime import datetime, timezone

        from coordinator_core.session.core import attributable_session_id

        verified_by = attributable_session_id() or "unknown-session"
        verified_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        fm_text = split.fm_text
        if read_fm_field(fm_text, "review_verified_by") is not None:
            # A second review after fixes (a DIFFERENT findings path already
            # established above) -- replace all three fields in place rather
            # than re-inserting, leaving their existing on-disk position
            # (immediately after `status:`) untouched.
            fm_text = replace_fm_field(fm_text, "review_verified_by", verified_by)
            fm_text = replace_fm_field(fm_text, "review_verified_findings", findings_value)
            fm_text = replace_fm_field(fm_text, "review_verified_at", verified_at)
        else:
            # Inserted in reverse (`at`, then `findings`, then `by`) because
            # `insert_fm_field(..., after_key="status")` anchors each new
            # line immediately after `status:`, pushing the
            # previously-inserted line down -- the last insertion ends up
            # first, giving the on-disk order status -> by -> findings ->
            # at. Mirrors `_stamp_implemented`'s identical
            # `status_override_{by,reason,at}` insertion idiom verbatim.
            fm_text = insert_fm_field(fm_text, "review_verified_at", verified_at, after_key="status")
            fm_text = insert_fm_field(fm_text, "review_verified_findings", findings_value, after_key="status")
            fm_text = insert_fm_field(fm_text, "review_verified_by", verified_by, after_key="status")

        _state["flipped"] = True
        _state["by"] = verified_by
        _state["at"] = verified_at
        return rebuild(split, fm_text)

    if opts.check:
        return _check_stamp(opts, plan_path, mutate, _state, worktree_root, "implemented")

    written_text: Optional[str] = None
    if git_common_dir is not None:
        try:
            written_text = locked_rmw(plan_path, mutate, repo_root=git_common_dir)
        except FileNotFoundError:
            print(f"{_PROG}: plan not found: {opts.plan}", file=sys.stderr)
            return 1
        except LockTimeout as exc:
            print(f"{_PROG}: timed out waiting for file lock on {opts.plan}: {exc}", file=sys.stderr)
            return 1
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
    else:
        with open(plan_path, "r", encoding="utf-8", newline="") as f:
            old_text = f.read()
        try:
            new_text = mutate(old_text)
        except MutateAbort as exc:
            print(exc.args[0] if exc.args else f"{_PROG}: mutation aborted", file=sys.stderr)
            return 1
        if new_text != old_text:
            _write_plan_atomic(plan_path, new_text)
        written_text = new_text

    if not _state["flipped"]:
        print(
            f"{_PROG}: {opts.plan} already carries review_verified_findings={findings_value!r} — no-op"
        )
        return 0

    if worktree_root is not None:
        relpath, relpath_err = _relpath_for_commit(plan_path, worktree_root)
        if relpath_err is not None:
            print(
                f"{_PROG}: {opts.plan} review-verified attest succeeded but committing it failed: "
                f"{relpath_err}",
                file=sys.stderr,
            )
            return 1
        untracked_reason: Optional[str] = None
        if not _head_resolves(worktree_root):
            untracked_reason = "in a git repo with no commits yet (HEAD does not resolve)"
        elif not _plan_tracked_in_head(worktree_root, relpath):
            untracked_reason = "not tracked in git (absent from HEAD)"

        if untracked_reason is not None:
            print(
                f"{_PROG}: {opts.plan} is {untracked_reason} -- review-verified attest landed "
                "on disk but was left uncommitted (this op mutates an existing tracked "
                "file in place; it does not first-commit a new one into git)",
                file=sys.stderr,
            )
        else:
            message = (
                f"{_PROG}: attest review_verified (by {_state['by']}, findings "
                f"{findings_value}) on {relpath}\n"
            )
            commit_result = _commit_plan_flip(
                worktree_root, relpath, message, written_text, None,
            )
            if not commit_result.ok:
                print(
                    f"{_PROG}: {opts.plan} review-verified attest succeeded but committing it "
                    f"failed: {commit_result.stderr}",
                    file=sys.stderr,
                )
                return 1

    print(
        f"{_PROG}: {opts.plan} review verified by {_state['by']} at {_state['at']} "
        f"(findings: {findings_value})"
    )
    return 0


def stamp_implemented(
    plan_path: str,
    *,
    falsifier_verdict: Optional[str] = None,
    falsifier_output: Optional[str] = None,
    prose: Optional[str] = None,
    no_commit: bool = False,
    ship_sha: Optional[str] = None,
    ledger_met: Optional[str] = None,
    cascade: bool = True,
) -> int:
    """Run the ``stamp-implemented`` verb in-process with the CLI's own argv contract; returns its exit code.

    ``cascade=False`` skips the terminal-state cascade (the deliverable and goal fan-out) and
    leaves it to the caller; the default keeps the CLI's behaviour. ``ship_sha`` and
    ``ledger_met`` need ``no_commit``. A ledger observation cannot replace the judgment in the review stamp.
    """
    argv = ["stamp-implemented", "--plan", plan_path]
    for flag, value in (
        ("--falsifier-verdict", falsifier_verdict),
        ("--falsifier-output", falsifier_output),
        ("--prose", prose),
        ("--ship-sha", ship_sha),
        ("--ledger-met", ledger_met),
    ):
        if value is not None:
            argv += [flag, value]
    if no_commit:
        argv.append("--no-commit")
    if not cascade:
        argv.append("--no-cascade")
    return main(argv)


def main(argv: List[str]) -> int:
    """CLI entry: dispatch on the verb (``stamp-implemented`` / ``stamp-superseded``).

    Mirrors the node oracle's main()/switch(opts.verb) shape. Neither verb is
    registered anywhere else in this codebase -- both are only reachable
    through this explicit dispatch, invoked by a human/EM-typed CLI call
    (see `_stamp_superseded`'s negative-spec).
    """
    # The success lines carry a non-ASCII arrow; on a cp1252 console a strict stdout
    # raises AFTER the plan write and commits landed and flips the exit code to 1.
    # "replace" makes the print incapable of failing the already-committed mutation.
    for _stream in (sys.stdout, sys.stderr):
        _reconfigure = getattr(_stream, "reconfigure", None)
        if _reconfigure is not None:
            try:
                _reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    try:
        opts = _parse_args(argv)
    except _CliError as exc:
        print(f"{_PROG}: {exc}", file=sys.stderr)
        return 1

    if opts.verb != "stamp-implemented" and any(
        getattr(opts, attr) is not None for attr in _EXIT_CRITERION_FLAGS.values()
    ):
        print(
            f"{_PROG}: {opts.verb} does not accept --falsifier-verdict/"
            "--falsifier-output/--prose (they record exit_criterion_met for "
            "stamp-implemented only)",
            file=sys.stderr,
        )
        return 1

    if opts.decision_record is not None and (
        opts.verb != "stamp-implemented" or opts.falsifier_verdict is not None
    ):
        print(
            f"{_PROG}: --decision-record is for stamp-implemented only, "
            "and excludes --falsifier-*/--prose",
            file=sys.stderr,
        )
        return 1

    if opts.no_commit and opts.verb not in (
        "stamp-implemented", "stamp-superseded", "stamp-landed", "stamp-deferred", "stamp-unstaled",
    ):
        print(
            f"{_PROG}: {opts.verb} does not accept --no-commit "
            "(only stamp-implemented, stamp-superseded, stamp-landed, stamp-deferred and stamp-unstaled "
            "can leave their write to a caller's commit)",
            file=sys.stderr,
        )
        return 1

    if not opts.cascade and opts.verb != "stamp-implemented":
        print(f"{_PROG}: {opts.verb} does not accept --no-cascade (only stamp-implemented cascades)", file=sys.stderr)
        return 1

    if opts.ship_sha is not None and opts.verb == "stamp-superseded":
        print(f"{_PROG}: stamp-superseded does not accept --ship-sha", file=sys.stderr)
        return 1

    if opts.ship_sha is not None and not opts.no_commit:
        print(
            f"{_PROG}: --ship-sha requires --no-commit (a committing stamp ships on its own sha)",
            file=sys.stderr,
        )
        return 1

    if opts.ledger_met is not None and (opts.verb != "stamp-implemented" or not opts.no_commit):
        print(
            f"{_PROG}: --ledger-met requires stamp-implemented with --no-commit "
            "(a run's terminal commit supplies it)",
            file=sys.stderr,
        )
        return 1

    if opts.verb == "stamp-implemented":
        if opts.by is not None:
            # Hardening (latent, not live -- see module docstring/dispatch
            # brief): `_refuse_if_live_foreign_holder` takes an unauthenticated
            # `closing_sid` override with NO verification against the actual
            # resolved session identity. The only programmatic caller
            # (`cs_stamp_plan_implemented`) never supplies `--by`, so this is
            # unreached in production today -- but `_parse_args`'s own
            # docstring already promises "rejecting an out-of-verb flag is
            # main()'s job", and until now that promise was undischarged.
            print(
                f"{_PROG}: stamp-implemented does not accept --by "
                "(it has no successor-plan judgment call to record, and "
                "silently accepting it would let a caller disarm "
                "_refuse_if_live_foreign_holder's own-session check with an "
                "unauthenticated session id)",
                file=sys.stderr,
            )
            return 1
        if opts.reason is not None:
            print(
                f"{_PROG}: stamp-implemented does not accept --reason "
                "(it has no reopening judgment call to record -- that is "
                "stamp-reopened's own flag)",
                file=sys.stderr,
            )
            return 1
        return _stamp_implemented(opts)

    if opts.verb == "stamp-superseded":
        if opts.reason is not None:
            print(
                f"{_PROG}: stamp-superseded does not accept --reason "
                "(it has no reopening judgment call to record -- name the "
                "successor via --by instead)",
                file=sys.stderr,
            )
            return 1
        if opts.override_reason is not None:
            # Symmetric rejection to `--by` on stamp-implemented above:
            # `--override-reason` names an explicit judgment call about the
            # COMPLETENESS verdict this op's `stamp-implemented` verb
            # (advisorily) checks via `_ac_open_rows_warning` -- a
            # `stamp-superseded` plan is not being asserted "done" at all,
            # so there is no completeness verdict here for the flag to
            # override. Rejected rather than silently ignored so a
            # caller's typo/copy-paste is never absorbed quietly.
            print(
                f"{_PROG}: stamp-superseded does not accept --override-reason "
                "(it has no completeness verdict to override -- name the "
                "successor via --by instead)",
                file=sys.stderr,
            )
            return 1
        return _stamp_superseded(opts)

    if opts.verb == "stamp-reopened":
        if opts.by is not None:
            print(
                f"{_PROG}: stamp-reopened does not accept --by "
                "(it has no successor-plan judgment call to record -- use --reason)",
                file=sys.stderr,
            )
            return 1
        if opts.override_reason is not None:
            print(
                f"{_PROG}: stamp-reopened does not accept --override-reason "
                "(it has no completeness verdict to override -- use --reason)",
                file=sys.stderr,
            )
            return 1
        return _stamp_reopened(opts)

    if opts.verb == "stamp-blocked":
        if opts.by is not None:
            print(
                f"{_PROG}: stamp-blocked does not accept --by "
                "(it has no successor-plan judgment call to record -- use --reason)",
                file=sys.stderr,
            )
            return 1
        if opts.override_reason is not None:
            print(
                f"{_PROG}: stamp-blocked does not accept --override-reason "
                "(it has no completeness verdict to override -- use --reason)",
                file=sys.stderr,
            )
            return 1
        if opts.findings is not None:
            print(
                f"{_PROG}: stamp-blocked does not accept --findings "
                "(it has no review-trail attest to record -- use --reason)",
                file=sys.stderr,
            )
            return 1
        return _stamp_blocked(opts)

    if opts.verb == "stamp-unblocked":
        if opts.by is not None:
            print(
                f"{_PROG}: stamp-unblocked does not accept --by "
                "(it has no successor-plan judgment call to record)",
                file=sys.stderr,
            )
            return 1
        if opts.override_reason is not None:
            print(
                f"{_PROG}: stamp-unblocked does not accept --override-reason "
                "(it has no completeness verdict to override)",
                file=sys.stderr,
            )
            return 1
        if opts.reason is not None:
            print(
                f"{_PROG}: stamp-unblocked does not accept --reason "
                "(the hold already cleared -- there is nothing left to record; "
                "the original reason was on stamp-blocked)",
                file=sys.stderr,
            )
            return 1
        if opts.findings is not None:
            print(
                f"{_PROG}: stamp-unblocked does not accept --findings "
                "(it has no review-trail attest to record)",
                file=sys.stderr,
            )
            return 1
        return _stamp_unblocked(opts)

    if opts.verb == "stamp-abandoned":
        if opts.by is not None:
            print(
                f"{_PROG}: stamp-abandoned does not accept --by "
                "(it has no successor-plan judgment call to record -- use --reason)",
                file=sys.stderr,
            )
            return 1
        if opts.override_reason is not None:
            print(
                f"{_PROG}: stamp-abandoned does not accept --override-reason "
                "(it has no completeness verdict to override -- use --reason)",
                file=sys.stderr,
            )
            return 1
        if opts.findings is not None:
            print(
                f"{_PROG}: stamp-abandoned does not accept --findings "
                "(it has no review-trail attest to record -- use --reason)",
                file=sys.stderr,
            )
            return 1
        return _stamp_abandoned(opts)

    if opts.verb in _STANDDOWN_VERBS:
        for flag, name in (
            (opts.by, "--by"),
            (opts.override_reason, "--override-reason"),
            (opts.findings, "--findings"),
        ):
            if flag is not None:
                print(
                    f"{_PROG}: {opts.verb} does not accept {name} (use --reason)",
                    file=sys.stderr,
                )
                return 1
        return _stamp_standdown(opts)

    if opts.verb in ("stamp-reviewed", "stamp-approved", "stamp-executing"):
        # AC3: none of the three rung-advance verbs assert completeness, so
        # none may claim to override a completeness verdict -- symmetric
        # rejection to `stamp-superseded`/`stamp-reopened` above, same
        # existing argument-rejection idiom.
        if opts.override_reason is not None:
            print(
                f"{_PROG}: {opts.verb} does not accept --override-reason "
                "(it has no completeness verdict to override)",
                file=sys.stderr,
            )
            return 1
        if opts.verb == "stamp-reviewed":
            return _stamp_reviewed(opts)
        if opts.verb == "stamp-approved":
            return _stamp_approved(opts)
        return _stamp_executing(opts)

    if opts.verb == "stamp-review-verified":
        # Same existing argument-rejection idiom as every verb above: none
        # of --by/--reason/--override-reason mean anything to this attest
        # write (see module Anti-scope: "Do not add --by or --reason to
        # the new verbs" -- this verb has no successor-plan judgment call,
        # no reopening judgment call, and no completeness verdict to
        # override).
        if opts.by is not None:
            print(
                f"{_PROG}: stamp-review-verified does not accept --by "
                "(it has no successor-plan judgment call to record)",
                file=sys.stderr,
            )
            return 1
        if opts.reason is not None:
            print(
                f"{_PROG}: stamp-review-verified does not accept --reason "
                "(it has no reopening judgment call to record -- name the "
                "review-trail path via --findings instead)",
                file=sys.stderr,
            )
            return 1
        if opts.override_reason is not None:
            print(
                f"{_PROG}: stamp-review-verified does not accept --override-reason "
                "(it has no completeness verdict to override -- name the "
                "review-trail path via --findings instead)",
                file=sys.stderr,
            )
            return 1
        return _stamp_review_verified(opts)

    print(
        f"{_PROG}: unknown verb: {opts.verb or '(none)'} — supported: stamp-implemented, "
        "stamp-superseded, stamp-reopened, stamp-reviewed, stamp-approved, stamp-executing, "
        "stamp-review-verified, stamp-blocked, stamp-unblocked, stamp-abandoned, "
        "stamp-landed, stamp-deferred, stamp-unstaled",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
