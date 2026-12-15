"""
coordinator_core.ops.review_brightline_gate — mechanical partition-vs-single
review gate for /workstream-complete Step 2.9.

Prints: `range=… loc=… commits=… surfaces=… files=… [filtered_to=…] basis=code-only VERDICT={PARTITION-MANDATORY|single-reviewer-ok|indeterminate}`

`basis=code-only` DISCLOSES THE FILTER, and it is on the line because the line is the
surface everyone reads. `_is_prose_bearing_path` runs before anything is counted, so every
number above excludes `.md`/`.yaml`/`.yml` — and an EM who hand-derives the same range gets
a much larger figure and reads the gate as under-measuring. That happened: a 2026-08-27
close reported `loc=225 commits=4 VERDICT=single-reviewer-ok` against a hand count of 990
gross LOC / 6 commits, and was filed as a suspected range-derivation defect for a day. Both
numbers were right about different things. `filtered_to=` did not cover this: it reads as a
file count, not as notice that a filter changed the basis of every other number. The filter
itself is the correct contract and is unchanged.
The hazard the disclosure exists for is the REVERSE of that session's: an EM who trusts the
gate, sees a figure that looks wrong, and reconciles toward LESS review.
to stdout, reading the diff over a git range (or a `--session-id`-filtered
subset of it) and comparing gross LOC / commit count / surface-bucket count
against fixed thresholds. `VERDICT=indeterminate` is the `--session-id`
zero-match outcome (see below) — it means the gate examined nothing, not
that what it examined was small; it is neither of the two measured verdicts
and a consumer must not coerce it into either.

Thresholds (any one trips PARTITION-MANDATORY): loc>=500 (gross insertions+
deletions), commits>=5, surfaces>=4. `files=` is reported for operator
visibility only — NOT a gate (2026-06-09 recalibration; file count is a blunt
review-cost proxy, dropped in favor of commits/surfaces).

Surfaces = file-role buckets (test/shell/python/js/config/doctrine/cpp/other),
classified by path pattern — NOT directories.

CLI contract (unchanged from the bash oracle):
    review-brightline-gate.sh [--session-id <id>] [<git-range>]
    range default: `git merge-base <origin/main|main|master> HEAD`..HEAD — REFUSED (exit 1)
    when neither --session-id nor an explicit <git-range> is given AND HEAD
    is on a shared `work/*` branch (see `_resolve_range`'s bare-argv-refusal
    note); the bash oracle carried no such guard, so this is a deliberate,
    non-faithful divergence, not a reproduced quirk.

`--worktree-base <base> --paths <p>...` (D7/C9, added — no bash-oracle
analogue) counts loc/surfaces over base->worktree restricted to exactly
`paths` (untracked declared paths read in-process, counted as all-added);
`commits` is not evaluated (`commits=n/a`) and the line reports
`basis=code-only,worktree`. `--paths` is required and refused (exit 1) with
none given. See `_worktree_scoped`.

--session-id <id> filters the range to commits whose trailer matches
`^Session-Id: <id>` (prepare-commit-msg hook injects this trailer per
Coordinator-content-repo coordinator/docs/wiki/ceremony-calibration/workstream-complete-review.md — UNANCHORED at the end, 2026-09-21,
since a trailing `$` silently drops a commit whose `Session-Id` line is not
the message's last line), recomputing all four metrics over
the filtered commit set only. A zero-match against the resolved `range_`
first retries against a session-aware floor (C2, 2026-08-08,
`_resolve_session_floor`) — the session's own earliest commit reachable
from HEAD, found by an unbounded trailer search rather than the (peer-
advanceable) merge-base — before falling back to the vacuous outcome
(`VERDICT=indeterminate`, exit 0, stderr note) — NOT the same as a `range`
resolution failure (exit 1).

The de-anchoring above was applied without reproducing the live drop
end-to-end: state/bug-backlog/2026-08-10-session-id-selector-anchored-on-
drops-a-047ebb4e9793.yaml's own residual 1 notes a synthetic tmp-repo
commit of the matching trailer shape passes the anchored form fine, and
this clone carries no `edf8c6b3a` object to byte-diff against (`git
cat-file -t edf8c6b3a` — unknown revision) — the mechanism stays
unidentified, same as when that row was filed. That row's caution against
touching a shared attribution surface without reproduction names hazard
bug 2026-08-10-workstream-complete-measures-review-scal-a52c3f9d55d2
(`_measure_session_review_scale_inputs`'s uncommitted leg): there, that
leg's fallback swept the ENTIRE shared dirty working tree (gross_loc=1775,
commits=0, five surfaces none authored by the session) and disagreed 18x
with a DIFFERENT producer measuring the SAME session at the SAME point in
time — this module's own `--session-id`-filtered CLI, which correctly
reported loc=96 commits=1 by trailer-filtering the range. (A related but
distinct bug, state/bug-backlog/2026-08-14-review-scale-uncommitted-leg-
attributes-peer-work.yaml, is the one where the SAME measurement gives two
different answers for one session minutes apart as file state transitions
from uncommitted to committed; it is still open and does not name this
module.) Neither mechanism transfers here — dropping the trailing `$` is a
pure text-match WIDENING applied uniformly to every `_session_scoped`/
`_resolve_session_floor` caller at once, not a second disagreeing producer
and not a state transition one session can straddle mid-measurement — and
the only failure mode a widened match opens is a `session_id`-prefix
collision, which `session_id`'s UUID shape makes practically nil. The row's
residual 2
literally named `_compute_session_oracle_single` as the still-anchored
sibling; that function was deleted by K-007 (2026-08-19) and no longer
exists — `_session_scoped` is its renamed successor and the caution
transfers to it as the live `--session-id` CLI entry point.

`coordinator_core/chain_attribution.py::bulk_grep_attributed_shas` (its own
`--grep=^Session-Id: <sid>$`, feeding the chain-terminal/N+1-amplification
path) still builds the anchored form and is DELIBERATELY left untouched by
this fix — it is outside this row's fix_files scope, not checked-and-
found-unaffected. `coordinator_core/ops/session_commits.py`'s
`resolve_session_commits` already builds the unanchored form (see that
module's own docstring); `coordinator_core/ops/completion_ops.py`'s
`_SESSION_ID_TRAILER_RE` comment references a `_collect_session_log` that
does not exist in this tree — neither is a live anchored `--grep` and
neither needed touching here.

Exit codes: 0 — verdict printed (incl. vacuous zero-match). 1 — usage error
(bad --session-id, missing --session-id argument, unresolvable origin/main,
a bare invocation refused on a shared `work/*` branch, or a die-silent gate
— see negative-spec).

Port of: review-brightline-gate.sh (DoE b5a4192c, 2026-07-20)
Port backlink: docs/plans/2026-07-15-bash-to-naked-python-engine-migration.md
Spec backlink: docs/plans/2026-06-15-brightline-session-scope-fix.md § C3

Cross-repo session scope (XB-6, 2026-07-29) is REMOVED with the
`--from-handoff` mode it served (state/kill-ledger.md K-007, 2026-08-19, PM
ruling). It summed the Session-Id-matched diff across every repo a session
wrote into, feeding `_compute_session_oracle`; both that oracle and the
chain-terminal gate that consumed it are gone. The surviving session-scoped
and unfiltered modes below have always been single-repo.

Negative-spec (pre-existing bash-oracle quirks, faithfully REPRODUCED, not fixed):
    - DIE-SILENT GATE: the bash oracle runs under `set -euo pipefail`. Its
      `loc=` computation pipes `git diff --shortstat` through
      `grep -oE '[0-9]+ insertion|[0-9]+ deletion'` with NO catch-all rule —
      if that regex matches ZERO times (an invalid range where git errors, OR
      a syntactically-valid range whose diff is genuinely empty, e.g.
      `HEAD..HEAD`), grep exits 1, pipefail propagates that exit code through
      the assignment, and the whole script dies immediately: exit 1, ZERO
      stdout, ZERO stderr (git's own error text was already discarded via
      `2>/dev/null`; no explicit diagnostic is printed on this path). This
      port reproduces that: `_sum_loc` returns `matched=False` on zero
      matches and the caller returns 1 with nothing printed — a genuinely
      empty-but-valid range (or a bad range) is INDISTINGUISHABLE from each
      other in output, exactly as in the original.
    - Same die-silent gate applies a second time on the `--session-id` path:
      after the (`||`-guarded, non-fatal) `filtered_diff` fetch, the `loc=`
      recompute over `filtered_diff` is UNGUARDED — zero insertion/deletion
      matches there also silently kills the script. A THIRD unguarded gate
      exists on the `files=` grep (`grep -E '^\\s*\\S.*\\|'`) immediately
      after `loc=` succeeds — if `filtered_diff` has stat-summary lines but
      no per-file `path | N +++---` lines, that grep also finds zero matches
      and dies silently. Both gates are reproduced (see `_session_scoped`).
    - The `--session-id` zero-MATCH branch (no commits carry the trailer) is
      explicitly guarded in the bash source and is NOT a die-silent case —
      it prints `VERDICT=indeterminate` (2026-08-08 fix — the bash oracle
      and the original port both emitted a fabricated `VERDICT=single-
      reviewer-ok` here on zero examined commits; see
      docs/plans/2026-08-08-the-gate-says-ok-when-it-could-not-look.md) to
      stdout plus the existing stderr note, exit 0. This is a deliberate,
      NON-faithful deviation from the bash oracle's vacuous-path token —
      everything else in this negative-spec section reproduces the oracle's
      quirks faithfully; this one line does not, because the quirk it
      reproduced was a correctness defect (a permissive verdict on zero
      evidence), not a faithfully-portable idiosyncrasy. Do not conflate
      this branch with the die-silent gates above; they are reachable only
      once `filtered_count > 0`.
    - `git show --stat --format=` over the filtered SHAs is invoked with all
      SHAs as a single argv batch, not xargs' possible multi-invocation
      batching under ARG_MAX — immaterial for realistic corpora sizes but a
      literal implementation difference from the bash `xargs` pipeline.
    - Unfiltered-path `files=`/`commits=`/`surfaces=` computations have no
      grep-with-required-match step (unlike the session-scoped path) so they
      carry no independent die-silent gate of their own — they only die as a
      side effect of the shared `loc=` gate already having failed first
      (bash `set -e` aborts before those lines are even reached).
"""

from __future__ import annotations

import os
import re
import sys
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

from coordinator_core.daily_branch import is_work_branch
from coordinator_core.git.commit_trailers import (
    claude_session_grep_pattern,
    own_claude_session_token,
)
from coordinator_core.coverage import (
    _is_planning_artifact_path,
    _resolve_numstat_row_path,
)

_PROG = "review-brightline-gate.sh"

LOC_THRESHOLD = 500
COMMITS_THRESHOLD = 5
SURFACES_THRESHOLD = 4


_SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
_LOC_RE = re.compile(r"(\d+) insertion|(\d+) deletion")
_TEST_DIR_RE = re.compile(r"(^|/)tests?/")


# chain_oracle (C3) defensive file-granularity noise exclusion — a commit is
# noise IFF every file it touches matches one of these path rules; a MIXED
# commit keeps its code-path LOC and drops only the noise-path LOC. Two
# categories per the C1 contract: generated/vendored artifacts, and
# lifecycle/memo bookkeeping (handoffs, outboxes, lessons, trackers, pure
# archive/ moves, review-trail JSON, subagent-share sidecars, ceremony
# records, cross-repo inbox/archive memo files). Deliberately file-
# granularity, not commit-message-prefix matching — see the module
# docstring's chain_oracle negative-spec.
#
# state/review-trail/, state/subagent-share/, and state/ceremony/ were added
# 2026-08-04 after field evidence showed `chain_oracle` inflating on
# ceremony-emitted bookkeeping: one real chain range measured loc=15911
# across 286 files, of which 227 files / 31043 insertions were pure
# review-trail JSON, subagent-share sidecars, memo files, and handoff
# frontmatter (59 files / ~9100 insertions were substantive code/tests/
# docs) — reviewers_suggested=32 against plan_oracle=4, an inflated headline
# easy to dismiss. `cross-repo/(inbox|archive)/` (the memo channel; see
# `cross-repo/README.md`) is scoped to those two subdirs only, NOT the bare
# `cross-repo/` prefix, so a hand-edit to `cross-repo/README.md` itself
# stays reviewable. `state/[^/]+-outbox/` already covers
# `state/memo-outbox/` via the existing `-outbox` alternation — verified,
# not re-added. `state/sizings/` and `state/audits/` were measured and
# EXCLUDED from this list: both carry human/EM-authored routing rationale
# and analysis prose (scout_evidence, intent, audit findings), not
# mechanical bookkeeping — see the memo backlink below for the full
# before/after measurement on this repo.
# Spec backlink: cross-repo/inbox/2026-08-04-example-retrieval-repo-em-brightline-partition-mandatory-does-not-halt.md
#   § "Two smaller observations" — `chain_oracle` counts ceremony bookkeeping as reviewable LOC.
#
# The two memo schemas are matched by EXACT basename: both are pure output of
# `emit_memo_schema.emit_schemas` (their headers declare `x-generated-by`), and
# the authored change lives in the `.py` SSOT, already counted. Every other
# `*.schema.json` here is hand-authored and must stay reviewable, so no
# `.schema.json` suffix rule and no fixtures-directory rule: either would
# silently suppress review of hand-authored content.
_NOISE_BASENAMES = frozenset({
    "package-lock.json", "poetry.lock", "pnpm-lock.yaml", "bun.lockb",
    "cross-repo-memo.schema.json", "archived-memo.schema.json",
})
_NOISE_SUFFIXES = (".lock", ".pyc", ".min.js", ".min.css")
_NOISE_PATH_RE = re.compile(
    r"(^|/)("
    r"__pycache__|dist|build|vendored?"
    r")(/|$)"
)
_NOISE_LIFECYCLE_RE = re.compile(
    r"^("
    r"state/handoffs/"
    r"|state/[^/]+-outbox/"
    r"|state/lessons"
    r"|state/review-trail/"
    r"|state/subagent-share/"
    r"|state/ceremony/"
    r"|cross-repo/(inbox|archive)/"
    r"|archive/"
    r")"
)
_NOISE_TRACKER_RE = re.compile(r"^docs/.*-tracker\.md$")

# chain_oracle planning-artifact de-weight (C7, AC8) — a plan/research/
# problem-framing document or its own sidecar is real review obligation
# (unlike `_is_noise_path`, which drops LOC entirely), but it is NOT the
# same review cost per line as code: a 2799-line plan drove the un-patched
# chain_oracle to `1 + 2799//500 = 6`, a code-reviewer-count recommendation
# against a plan whose own `plan_oracle` (which excludes doc-edit rows by
# design — see `_CODE_BEARING_KINDS`) was 2. De-weight, not exclude:
# `chain_loc` sums code-path LOC at full weight plus planning-artifact LOC
# scaled by `_PLANNING_LOC_WEIGHT`, so a large plan still nudges the
# recommendation upward without being read as if it were code.
#
# `_PLANNING_ARTIFACT_PATH_PREFIXES` and `_is_planning_artifact_path` are
# imported from `coordinator_core.coverage` (both C2 and this module's own
# chain_oracle now on disk) — a single source for the prefix list so the
# brightline gate's reviewer-count heuristic and the coverage gate's
# crediting classifier cannot disagree about which paths are planning
# artifacts. `_PLANNING_LOC_WEIGHT` below stays LOCAL: it is brightline's
# own de-weighting heuristic, not part of the shared classification.
#
# Do NOT wire the shared predicate into `_is_noise_path` — a planning-artifact
# commit is not noise (AC9: the gate stays non-vacuous; a planning artifact
# still owes a review), it is merely cheaper-per-line than code.
# Spec backlink: pln-planning-artifacts-are-a-third-77111f § C7, AC8
#
# SUPERSEDED IN PART (C1a, 2026-08-12): `_is_prose_bearing_path` now runs
# BEFORE this weight is ever applied (see the `countable` filter in
# `_compute_chain_oracle`/`_compute_session_oracle_single`/the session-scoped
# range path) and fully excludes `.md`/`.yaml`/`.yml` — every planning-
# artifact path in practice, since all four `_PLANNING_ARTIFACT_PATH_PREFIXES`
# hold only `.md` files today. This weight now only still applies to a
# hypothetical non-prose-bearing file under a planning prefix (e.g. a binary
# or `.json` sidecar) — a narrower but not dead case, and left as-is per this
# module's Anti-scope ("leave `_PLANNING_LOC_WEIGHT`/`_is_planning_artifact_path`
# exactly as they are").
_PLANNING_LOC_WEIGHT = 0.2


_CHAIN_SHOW_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_CHAIN_NUMSTAT_RE = re.compile(r"^(-|\d+)\t(-|\d+)\t(.+)$")
_CHAIN_RAW_STATUS_RE = re.compile(r"^:\d+ \d+ \S+ \S+ (\w)\d*\t")

# AC2/AC3 (C2, 2026-08-12): change-substance weighting for the three
# accumulation loops factored into `_accumulate_countable_rows` — a row's
# raw added+deleted LOC is scaled by whether it is a content-identical
# rename/move (AC2's explicit "breadth without burden" example) or genuine
# authored content (create/modify/delete/renamed-with-edits), rather than
# counted uniformly. MEASURED, not invented (AC3): over this branch's own
# history (`origin/main..HEAD`, 362 commits, 1054 changed-file rows — 522
# created, 502 modified, 1 deleted, 29 renamed), a three-way created/
# modified/deleted split produced IDENTICAL totals to this two-way rename/
# everything-else split (34553 either way): every renamed row in that
# corpus was itself prose-bearing (`.md`/`.yaml`) and already excluded by
# `_is_prose_bearing_path` before substance weighting runs, and the single
# deletion was prose-bearing too. See the C2 dispatch report's AC3 table.
# TWO constants, not three, per AC3's "do not force three to exist if two
# suffice." Deletions are NOT exempted by this: a deleted file lands in
# `_SUBSTANCE_WEIGHT_CONTENT` at full weight, same as a creation or a
# modification — never zeroed.
_SUBSTANCE_WEIGHT_RENAME = 0.0
_SUBSTANCE_WEIGHT_CONTENT = 1.0


def _substance_weight(status: str, added: int, deleted: int) -> float:
    if status == "R" and added == 0 and deleted == 0:
        return _SUBSTANCE_WEIGHT_RENAME
    return _SUBSTANCE_WEIGHT_CONTENT

_JS_EXTS = (".ts", ".js", ".tsx", ".jsx")
_CONFIG_EXTS = (".json", ".yaml", ".yml", ".toml")
_DOCTRINE_EXTS = (".md", ".mdx")
_CPP_EXTS = (".cpp", ".h", ".hpp", ".c")


def _run_git(args: List[str], cwd: Optional[str] = None) -> Tuple[str, int]:
    """Run `git <args>`, stdout captured, stderr discarded (mirrors `2>/dev/null`).

    `cwd` (added XB-6) runs the command against a DIFFERENT repo than the
    process cwd — used to sum session_oracle across sibling repos without
    ever `cd`-ing the process itself. `None` (the default) preserves the
    original process-cwd behavior every prior caller relies on.
    """
    from coordinator_core.git.run import run_git

    res = run_git(["--no-optional-locks", *args], cwd=cwd)
    if res.timed_out:
        print(f"skip: _run_git: git {' '.join(args[:2])} timed out", file=sys.stderr)
    elif res.returncode == 127:
        print(f"skip: _run_git: git did not start: {res.stderr}", file=sys.stderr)
    return res.stdout, res.returncode


def classify_surface(path: str) -> str:
    if _TEST_DIR_RE.search(path):
        return "test"
    if path.endswith(".sh"):
        return "shell"
    if path.endswith(".py"):
        return "python"
    if path.endswith(_JS_EXTS):
        return "js"
    if path.endswith(_CONFIG_EXTS):
        return "config"
    if path.endswith(_DOCTRINE_EXTS):
        return "doctrine"
    if path.endswith(_CPP_EXTS):
        return "cpp"
    return "other"


_classify_surface = classify_surface


def _is_noise_path(path: str) -> bool:
    basename = path.rsplit("/", 1)[-1]
    if basename in _NOISE_BASENAMES:
        return True
    if path.endswith(_NOISE_SUFFIXES):
        return True
    if _NOISE_PATH_RE.search(path):
        return True
    if _NOISE_LIFECYCLE_RE.match(path):
        return True
    if _NOISE_TRACKER_RE.match(path):
        return True
    return False


_PROSE_BEARING_EXTS = (".md", ".markdown", ".yaml", ".yml")


def _is_prose_bearing_path(path: str) -> bool:
    """True iff `path` is markdown or YAML — prose-bearing, not code-bearing.

    Review-MANDATE-scoped only: applied in `_compute_chain_oracle`,
    `_compute_session_oracle_single`, and the session-scoped range path
    (C1a) so a change confined to these extensions contributes NOTHING to
    those arms' loc/commits/surfaces accumulation — stronger than
    `_PLANNING_LOC_WEIGHT`'s de-weight, which still lets a planning
    artifact's LOC nudge the count upward. Does NOT touch
    `_compute_plan_oracle` (C1b's remit, a different input entirely) and is
    deliberately NOT folded into `_is_noise_path` (Anti-scope) — that
    predicate serves other consumers (coverage crediting, defensive noise
    exclusion) that must stay independently editable from this
    mandate-only exemption.

    JUDGMENT CALL (dispatch brief, 2026-08-12): classification is by
    EXTENSION ONLY — no carve-out for a `.yaml`/`.yml` under a code
    directory (e.g. a fixture, or a config the engine reads at runtime).
    A directory-based carve-out would invent a second, unpinned axis
    ("which directories count as code") layered on top of this one, which
    is exactly the wrong-axis file-type bucketing that problem 2 of the
    ratified problem-set already names as a defect
    (`docs/problems/2026-08-12-the-brightline-verdict-fires-on-every-ch.md`).
    The exemption is narrow enough to absorb the risk: it only shrinks the
    review-COUNT heuristic for these two oracle arms, never suppresses
    review of the file itself, never touches noise exclusion or coverage
    crediting, and the plan-oracle arm still mandates review for any plan
    that declares enough code-bearing rows regardless of what a single
    close's yaml/md diff looks like.
    """
    return path.endswith(_PROSE_BEARING_EXTS)


#: Ceremony-exhaust directories: substrate the CLOSE ITSELF writes, whose
#: contents are an output of the ceremony rather than an input to review.
#: DELIBERATELY NARROW — a directory earns a row here only if a close
#: writes it as bookkeeping every time and a reviewer has nothing to read
#: in it. `state/audits/` and `state/dispatch-briefs/` are NOT here and
#: must not be added: those are session-AUTHORED content, and excluding
#: them would suppress genuine review obligation, which is the one
#: direction this predicate must never fail in.
_CEREMONY_EXHAUST_RE = re.compile(
    r"^("
    r"state/tasks/"
    r"|state/sizings/"
    r"|state/improvement-queue/"
    r")"
)


def _is_ceremony_exhaust_path(path: str) -> bool:
    """True iff `path` is bookkeeping the closing ceremony writes about
    itself, at any extension.

    `_NOISE_LIFECYCLE_RE` already names most of this substrate
    (`state/handoffs/`, `state/ceremony/`, `state/review-trail/`, …) but
    reaches it through `_is_noise_path`, which ALSO serves coverage
    crediting and defensive noise exclusion. `_is_prose_bearing_path`'s own
    docstring records the ruling that a mandate-only exemption is
    deliberately NOT folded into that shared predicate, so the remaining
    ceremony directories get their own review-mandate-scoped predicate here
    rather than widening one whose other consumers would silently inherit
    the change.

    Extension-independent, and that is the whole point. Prose exclusion
    already covers the `.md` handoff stamp and the `.yaml` status flip, but
    a ceremony receipt written as `.json` is neither noise nor prose — it
    lands in `code_loc` as reviewable code, which additionally defeats the
    `code_loc == 0` suppressor that would otherwise have cleared the
    commit- and surface-count proxy arms (see `directives_review.
    _decide_review_scale_core`'s `code_loc_resolved_zero`). One JSON
    receipt was therefore enough to force a partitioned review onto a close
    whose entire reviewable delta was prose.

    NEGATIVE-SPEC: this narrows a review-COUNT heuristic only. It never
    suppresses review of the file itself, never touches coverage
    crediting, and must not grow to cover a directory whose contents a
    session authors as work product.
    """
    return bool(_CEREMONY_EXHAUST_RE.match(path))


def _sum_loc(text: str) -> Tuple[int, bool]:
    matches = _LOC_RE.findall(text)
    if not matches:
        return 0, False
    total = 0
    for insertion_n, deletion_n in matches:
        total += int(insertion_n or deletion_n)
    return total, True


def _verdict(loc: int, commits: int, surfaces: int) -> str:
    if loc >= LOC_THRESHOLD or commits >= COMMITS_THRESHOLD or surfaces >= SURFACES_THRESHOLD:
        return "PARTITION-MANDATORY"
    return "single-reviewer-ok"


def _current_branch() -> str:
    out, rc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"])
    if rc != 0:
        return ""
    return out.strip()


def _resolve_range(argv: List[str]) -> Tuple[Optional[str], Optional[str], int]:
    """Parse `[--session-id <id>] [<range>]`.

    Returns `(range_, session_id, rc)`. On a usage error, `range_` is None
    and `rc` is the exit code the caller should return immediately (a
    diagnostic has already been printed to stderr).

    BARE-ARGV SHARED-BRANCH REFUSAL (coordinator:review A.1): when neither
    `--session-id` nor an explicit `<range>` is given, this used to default
    unconditionally to `origin/main..HEAD`, which routes straight to
    `_unfiltered` — on a long-lived shared `work/*` branch that range can
    span every peer session's already-committed work (measured: ~150x the
    session-scoped figure on a 4012-commit branch), and the gate reported a
    forced `PARTITION-MANDATORY` over the whole branch with no indication it
    had measured anything other than the caller's own session. A.1 forbids
    exactly this default; this refuses it rather than silently answering for
    the branch instead of the session. An explicit `<range>` argument is
    unaffected — the caller has already scoped it themselves — and this
    check never fires once `--session-id` is supplied, since that path is
    filtered downstream regardless of how wide `range_` is.
    """
    argv = list(argv)
    session_id = ""

    if argv and argv[0] == "--session-id":
        if len(argv) < 2 or not argv[1]:
            print(f"{_PROG}: --session-id requires an argument", file=sys.stderr)
            return None, None, 1
        session_id = argv[1]
        argv = argv[2:]

    if session_id and not _SESSION_ID_RE.match(session_id):
        print(
            f"{_PROG}: --session-id must match ^[a-zA-Z0-9][a-zA-Z0-9_-]*$",
            file=sys.stderr,
        )
        return None, None, 1

    if argv:
        range_ = argv[0]
    else:
        if not session_id:
            branch = _current_branch()
            if is_work_branch(branch):
                print(
                    f"{_PROG}: refusing to default to origin/main..HEAD on "
                    f"shared branch {branch!r} — pass --session-id or an "
                    "explicit <range> (coordinator:review A.1: a bare "
                    "invocation must not answer for the whole shared branch)",
                    file=sys.stderr,
                )
                return None, None, 1
        base = ""
        for trunk in ("origin/main", "main", "master"):
            base_out, rc = _run_git(["merge-base", trunk, "HEAD"])
            base = base_out.strip()
            if rc == 0 and base:
                break
            base = ""
        if not base:
            print(
                f"{_PROG}: cannot resolve origin/main, main or master — pass a range explicitly",
                file=sys.stderr,
            )
            return None, None, 1
        range_ = f"{base}..HEAD"

    return range_, session_id, 0

def _parse_show_numstat(text: str) -> Dict[str, List[Tuple[str, str, str, str]]]:
    """Parse `git show --raw --numstat --format=%H <shas...>` batched output
    into `{sha: [(added, deleted, path, status), ...]}`. A bare 40-hex line
    is a commit boundary. Each commit emits a RAW block
    (`:mode mode sha sha STATUS[score]\\told[\\tnew]`) followed by a NUMSTAT
    block (`added\\tdeleted\\tpath`) in the SAME per-file order (verified
    against real multi-file/create/delete/rename commits in this repo,
    2026-08-12, C2) — rows are paired POSITIONALLY within each commit, never
    by path string, because the two blocks format a renamed/moved path
    differently (`old\\tnew` in the raw block vs `{old => new}`/`old => new`
    in the numstat block; see `_resolve_numstat_row_path`). `status` is the
    single-letter git status code (A/M/D/R/C) — `""` if a numstat row could
    not be paired to a raw row (block-length mismatch; not observed in the
    verification above, but `_substance_weight` treats an empty status as
    content, the safe/never-under-count direction). `added`/`deleted` are
    `"-"` for binary files (never coerced to an int here — the caller
    decides how to treat that)."""
    commits: Dict[str, List[Tuple[str, str, str, str]]] = {}
    current: Optional[str] = None
    raw_statuses: List[str] = []
    numstat_idx = 0
    for line in text.splitlines():
        if _CHAIN_SHOW_SHA_RE.match(line):
            current = line
            commits[current] = []
            raw_statuses = []
            numstat_idx = 0
            continue
        if current is None or not line.strip():
            continue
        m_raw = _CHAIN_RAW_STATUS_RE.match(line)
        if m_raw:
            raw_statuses.append(m_raw.group(1))
            continue
        m = _CHAIN_NUMSTAT_RE.match(line)
        if not m:
            continue
        status = raw_statuses[numstat_idx] if numstat_idx < len(raw_statuses) else ""
        numstat_idx += 1
        commits[current].append((m.group(1), m.group(2), m.group(3), status))
    return commits


def _accumulate_countable_rows(
    per_commit: Mapping[str, List[Tuple[str, str, str, str]]],
    shas: Iterable[str],
    *,
    track_files: bool = False,
) -> Dict[str, object]:
    """Shared row-accumulation (C2, 2026-08-12) for `_compute_chain_oracle`,
    `_compute_session_oracle_single`, and the `--session-id` range path in
    `_session_scoped` — previously three near-duplicate loops over
    `_parse_show_numstat`'s output, now one. For each sha in `shas`: resolves
    rename notation to the destination path (`_resolve_numstat_row_path`),
    drops noise (`_is_noise_path`) and prose-bearing
    (`_is_prose_bearing_path`, C1a) rows, and — if any row survives — counts
    the commit and accumulates the survivors' LOC (change-substance-weighted
    per AC2/AC3's `_substance_weight`, then planning-artifact de-weighted per
    `_PLANNING_LOC_WEIGHT`, same order as before C2) and surfaces. A commit
    with zero surviving rows contributes to NEITHER loc, commits, nor
    surfaces — not merely loc.

    `track_files=True` additionally accumulates a `files` set — the
    `--session-id` range path's own `files=` metric; the chain/session-single
    callers don't report it and pass the default."""
    loc = 0
    commits = 0
    surfaces: Set[str] = set()
    files: Set[str] = set()
    for sha in shas:
        rows = per_commit.get(sha, [])
        resolved = [
            (a, d, _resolve_numstat_row_path(p), status) for a, d, p, status in rows
        ]
        countable = [
            (a, d, p, status)
            for a, d, p, status in resolved
            if not _is_noise_path(p)
            and not _is_prose_bearing_path(p)
            and not _is_ceremony_exhaust_path(p)
        ]
        if not countable:
            continue
        commits += 1
        for added, deleted, path, status in countable:
            a = int(added) if added.isdigit() else 0
            d = int(deleted) if deleted.isdigit() else 0
            row_loc = int((a + d) * _substance_weight(status, a, d))
            if _is_planning_artifact_path(path):
                row_loc = int(row_loc * _PLANNING_LOC_WEIGHT)
            loc += row_loc
            surfaces.add(_classify_surface(path))
            if track_files:
                files.add(path)

    result: Dict[str, object] = {"loc": loc, "commits": commits, "surfaces": surfaces}
    if track_files:
        result["files"] = files
    return result


def _own_session_grep_args(session_id: str) -> List[str]:
    """`--grep` argv selecting this session's commits: its `Session-Id` line,
    OR'd (git ORs repeated `--grep`) with its own `Claude-Session` line when
    that token resolves. Only the positive own-session greps use it; the
    untrailered census below never does."""
    args = [f"--grep=^Session-Id: {session_id}"]
    token = own_claude_session_token(session_id)
    if token is not None:
        args.append(f"--grep={claude_session_grep_pattern(token)}")
    return args


def _resolve_session_floor(session_id: str) -> Optional[str]:
    """C2 (2026-08-08): the session's own earliest commit reachable from
    HEAD, found via an UNSCOPED (full HEAD ancestry, not merge-base-bounded)
    Session-Id-trailer search — the same technique
    `_compute_session_oracle_single` already uses for cross-repo siblings
    (an `--all`/unbounded log search in place of a range-scoped one, on the
    grounds that the trailer is a unique-enough needle). Returns
    `f"{earliest_sha}^"` (a floor EXCLUSIVE of that commit, so `floor..HEAD`
    includes it), or `None` if the trailer matches nothing reachable from
    HEAD at all — a session that made no commits on this branch, or whose
    trailer never fired, is a genuinely vacuous case this cannot rescue.

    Never widens what gets MEASURED: the caller re-applies the SAME
    Session-Id-trailer filter to whatever this floor's range contains, so
    only this session's own commits are ever counted toward loc/commits/
    surfaces — a peer's commits sitting between this floor and HEAD (e.g.
    because their push advanced origin/main past this session's own
    commits, the exact blindness this floor exists to route around) are
    present in the wider git range but filtered out downstream exactly as
    they already are in the merge-base-bounded case. See Anti-scope's
    "do not widen the range over peer commits" — that warning is about
    sweeping a peer's DIFF into the measurement, not about how far back the
    trailer search itself looks.

    UNANCHORED at the end (2026-09-21), matching `_session_scoped`'s own
    `--grep` calls and `workstream_complete._session_owned_shas` — see that
    function's docstring for why the trailing `$` is dropped: it silently
    excludes a commit whose `Session-Id` trailer is not the message's last
    line.
    """
    shas_out, rc = _run_git(
        ["log", "--pretty=%H", *_own_session_grep_args(session_id), "HEAD"]
    )
    if rc != 0:
        return None
    shas = [line for line in shas_out.splitlines() if line.strip()]
    if not shas:
        return None
    earliest = shas[-1]
    return f"{earliest}^"


def _untrailered_shas_in_range(range_: str, cwd: Optional[str] = None) -> Optional[List[str]]:
    """Non-merge commits in `range_` whose message carries no `Session-Id:`
    line, in ONE spawn (`--invert-grep`) rather than the two-spawn
    total-minus-trailered diff `_count_untrailered_commits` used before this
    was split out. Shared with `workstream_complete`'s own attribution-gap
    census (review finding: the two were duplicate predicates); that caller
    passes its own repo root as `cwd`.

    `None` on any git failure (missing binary, non-zero rc): a transport
    failure is not evidence of a gap. Callers map `None` differently —
    `_count_untrailered_commits` below folds it to 0 (report complete
    coverage, its own fail-safe contract); `workstream_complete`'s caller
    withholds the attribution census entirely rather than assume
    completeness. The two contracts differ, which is why this helper stays
    neutral and lets each caller do its own mapping.

    NEGATIVE-SPEC: greps only `Session-Id`; a Claude-Session-only commit stays untrailered.
    Never narrow this to "untrailered commits that look like
    this session's". An untrailered commit has no owner on disk; that is the
    whole defect, and any heuristic picking an owner for it recreates the
    confident-wrong answer this census exists to refuse."""
    out, rc = _run_git(
        ["log", "--no-merges", "--invert-grep", "--grep=^Session-Id: ", "--pretty=%H", range_],
        cwd,
    )
    if rc != 0:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def _count_untrailered_commits(range_: str) -> int:
    """How many non-merge commits in `range_` carry no `Session-Id:` trailer.

    NEGATIVE-SPEC: greps only `Session-Id`; a Claude-Session-only commit stays untrailered.

    The census the attribution-coverage check in `_session_scoped` reads. A
    nonzero answer means the trailer substrate is incomplete over this range,
    so `--grep`'s NEGATIVE results are unsound — a session's own commits may
    simply be unattributed rather than absent.

    Merges are excluded (`--no-merges`): they carry no trailer by construction
    and counting them would report incomplete attribution on every range that
    contains one.

    Fail-safe on transport: a git failure returns 0 (report complete coverage)
    rather than a fabricated shortfall. This helper only ever GATES a
    permissive verdict, so returning 0 here degrades to the pre-2026-08-30
    behaviour of the caller instead of flipping honest closes to
    `indeterminate` on an unrelated git error.
    """
    shas = _untrailered_shas_in_range(range_)
    return 0 if shas is None else len(shas)


def _measure_uncommitted_tree() -> Dict[str, object]:
    out, rc = _run_git(["diff", "--numstat", "HEAD"])
    loc = 0
    surfaces: Set[str] = set()
    files: Set[str] = set()
    if rc != 0:
        return {"loc": loc, "commits": 0, "surfaces": surfaces, "files": files}
    for line in out.splitlines():
        m = _CHAIN_NUMSTAT_RE.match(line)
        if not m:
            continue
        added, deleted, raw_path = m.group(1), m.group(2), m.group(3)
        path = _resolve_numstat_row_path(raw_path)
        if (
            _is_noise_path(path)
            or _is_prose_bearing_path(path)
            or _is_ceremony_exhaust_path(path)
        ):
            continue
        a = int(added) if added.isdigit() else 0
        d = int(deleted) if deleted.isdigit() else 0
        row_loc = a + d
        if _is_planning_artifact_path(path):
            row_loc = int(row_loc * _PLANNING_LOC_WEIGHT)
        loc += row_loc
        surfaces.add(_classify_surface(path))
        files.add(path)
    return {"loc": loc, "commits": 0, "surfaces": surfaces, "files": files}


def _session_scoped(range_: str, session_id: str) -> int:
    """`--session-id`-filtered scan over `range_`.

    UNANCHORED `--grep` (2026-09-21): both the initial scan and the
    floor-retry drop the trailing `$` that used to close
    `^Session-Id: {session_id}$`. That anchor silently dropped a real
    commit whose `Session-Id` trailer was not the message's last line
    (verified live over a session's own commits; see
    `state/bug-backlog/2026-08-10-session-id-selector-anchored-on-drops-a-
    047ebb4e9793.yaml`) — an undercount, which is the direction that
    quietly shrinks how much work gets reviewed. `_session_owned_shas` in
    `workstream_complete` already reads its own `Session-Id` scan
    unanchored for the same reason; this brings the two producers back
    into agreement.

    Zero-match against `range_` first retries with a session-aware floor
    (`_resolve_session_floor`, C2) — a shared-branch merge-base can advance
    past this session's own commits as peers push, which is not the same as
    the session genuinely having nothing to measure. Only if THAT also
    turns up nothing does the scan resolve to the vacuous outcome: it
    prints `VERDICT=indeterminate` (2026-08-08 fix), never
    `single-reviewer-ok` and never `PARTITION-MANDATORY` — the gate
    examined zero commits, so it has no basis to claim either a small diff
    or a mandatory partition.

    MERGE COMMITS ARE EXCLUDED (`--no-merges` on both the initial and the
    floor-retry `git log --grep` scan) even when they carry this session's
    own `Session-Id` trailer (the prepare-commit-msg hook stamps a merge the
    session performs same as any other commit it authors). A merge's own
    diff is `git show`'s ordinary two-parent-collapsed numstat against its
    first parent — i.e. everything the OTHER (merged-in) branch touched,
    none of it this session's authored work. Measured specimen: a 6-commit
    session set whose 5th commit was a `git merge origin/main` reported
    `loc=6969 commits=6` counting that merge's 5624 code-loc as the
    session's own (its full raw diff was ~10684 gross LOC before noise/
    prose filtering) against a per-owned-commit hand-sum of `loc=1345
    commits=5` excluding it — see the workstream-complete skill's per-
    owned-commit summation method, which never lets a range span peer work.
    A merge is the purest case of that named failure mode: it "touches"
    every file the merged branch touched while authoring none of it. Per
    the PM constraint
    (docs/plans/2026-08-08-the-gate-says-ok-when-it-could-not-look.md), the
    vacuous case must not resolve to a forced partition either; it hands
    the "I could not look" fact to the consumer instead of manufacturing a
    verdict. Exit code stays 0 — this is a legitimate, honestly-reported
    outcome, not the die-silent infra-failure case below (which prints
    nothing and returns 1)."""
    shas_out, _rc = _run_git(
        ["log", "--no-merges", "--pretty=%H", *_own_session_grep_args(session_id), range_]
    )
    filtered_shas = [line for line in shas_out.splitlines() if line.strip()]
    filtered_count = len(filtered_shas)

    if filtered_count == 0:
        floor = _resolve_session_floor(session_id)
        if floor is not None:
            retry_range = f"{floor}..HEAD"
            retry_shas_out, _rc2 = _run_git(
                ["log", "--no-merges", "--pretty=%H", *_own_session_grep_args(session_id), retry_range]
            )
            retry_shas = [line for line in retry_shas_out.splitlines() if line.strip()]
            if retry_shas:
                print(
                    f"note: range={range_} matched 0 commits — recovered via "
                    f"session-aware floor, rescanning {retry_range}",
                    file=sys.stderr,
                )
                range_ = retry_range
                filtered_shas = retry_shas
                filtered_count = len(filtered_shas)

    if filtered_count == 0:
        uncommitted = _measure_uncommitted_tree()
        uncommitted_surfaces = uncommitted["surfaces"]  # type: ignore[assignment]
        uncommitted_files = uncommitted["files"]  # type: ignore[assignment]
        uncommitted_loc = int(uncommitted["loc"])  # type: ignore[arg-type]
        if uncommitted_loc or uncommitted_surfaces:
            verdict = _verdict(uncommitted_loc, 0, len(uncommitted_surfaces))
            print(
                f"range={range_} loc={uncommitted_loc} commits=0 "
                f"surfaces={len(uncommitted_surfaces)} files={len(uncommitted_files)} "
                f"filtered_to=0 basis=code-only+uncommitted-tree VERDICT={verdict}"
            )
            print(
                "note: session-id matched 0 commits — measured the "
                "uncommitted working tree instead (P143-T1, DoE-accepted)",
                file=sys.stderr,
            )
            return 0
        print(
            f"range={range_} loc=0 commits=0 surfaces=0 files=0 "
            f"filtered_to=0 basis=code-only VERDICT=indeterminate"
        )
        print(
            "note: session-id matched 0 commits in range — gate vacuous, "
            "EM verify scope manually",
            file=sys.stderr,
        )
        return 0

    show_out, rc2 = _run_git(["show", "--raw", "--numstat", "--format=%H", *filtered_shas])
    if rc2 != 0:
        print(
            f"{_PROG}: warning: git show failed over filtered SHAs — "
            f"metrics may be incomplete",
            file=sys.stderr,
        )

    per_commit = _parse_show_numstat(show_out)
    total_raw_rows = sum(len(rows) for rows in per_commit.values())
    if total_raw_rows == 0:
        return 1

    accumulated = _accumulate_countable_rows(per_commit, filtered_shas, track_files=True)
    loc = int(accumulated["loc"])  # type: ignore[arg-type]
    commits = int(accumulated["commits"])  # type: ignore[arg-type]
    surfaces_set = accumulated["surfaces"]  # type: ignore[assignment]
    files_set = accumulated["files"]  # type: ignore[assignment]

    files = len(files_set)
    surfaces = len(surfaces_set)

    verdict = _verdict(loc, commits, surfaces)
    # `range=` is the scan window as supplied and may span peer commits;
    # `shas=` is the session's own set — the only span safe to freeze.
    shas_token = ",".join(sha[:12] for sha in filtered_shas)

    # ATTRIBUTION COVERAGE (2026-08-30). A session-scoped verdict is only as
    # sound as the trailer it filters on, and this gate had no way to tell an
    # honest zero from a blind one. `filtered_to > 0` does not establish that
    # the filter SAW the session: it establishes that something matched.
    #
    # Two live routes write no usable attribution, so this is not hypothetical:
    # `ceremony.commit_v2` appends no `Session-Id` trailer at all, and the
    # generated git-hook ladder that runs `coordinator-prepare-commit-msg` is
    # `.exe`-blind under MinGit's sh (state/bug-backlog/2026-08-29-git-hook-
    # script-ladder-is-exe-blind-so-au-2b59782d53ef.yaml — fixed in the
    # generator, but no hook already on disk is ever regenerated, so it is
    # still live in any repo that has not reinstalled). A session whose commits
    # were written through either one is INVISIBLE to `--grep`, while some
    # SCOPED TO THE PERMISSIVE DIRECTION ONLY. Incomplete attribution can only
    # into a spurious one — a PARTITION-MANDATORY verdict is already the
    if verdict == "single-reviewer-ok":
        untrailered = _count_untrailered_commits(range_)
        if untrailered:
            print(
                f"range={range_} loc={loc} commits={commits} surfaces={surfaces} "
                f"files={files} filtered_to={filtered_count} shas={shas_token} basis=code-only VERDICT=indeterminate"
            )
            print(
                f"note: {untrailered} commit(s) in range carry no Session-Id "
                "trailer — session attribution is incomplete, so a permissive "
                "verdict cannot be issued; gate vacuous, EM verify scope "
                "manually",
                file=sys.stderr,
            )
            return 0

    print(
        f"range={range_} loc={loc} commits={commits} surfaces={surfaces} "
        f"files={files} filtered_to={filtered_count} shas={shas_token} basis=code-only VERDICT={verdict}"
    )
    return 0


def _count_measured_row(
    path: str, row_loc: int, surfaces: Set[str], files: Set[str]
) -> int:
    """LOC one measured row contributes after the noise/prose/ceremony-exhaust
    filters and planning-artifact de-weight; records survivors in `surfaces`/
    `files`. Shared by `worktree_measure` and `range_measure` so they cannot drift."""
    if (
        _is_noise_path(path)
        or _is_prose_bearing_path(path)
        or _is_ceremony_exhaust_path(path)
    ):
        return 0
    if _is_planning_artifact_path(path):
        row_loc = int(row_loc * _PLANNING_LOC_WEIGHT)
    surfaces.add(_classify_surface(path))
    files.add(path)
    return row_loc


class RangeMeasureError(RuntimeError):
    """The range numstat could not be read; a caller must report it, never treat it as loc=0."""


def range_measure(
    base: str, head: str, paths: List[str], cwd: Optional[str] = None
) -> Tuple[int, Set[str], Set[str]]:
    """Return `(loc, surfaces, product_files)` of committed `base..head` over
    exactly `paths`, under the same filters as `worktree_measure`. One spawn
    (`git diff --numstat <base> <head>`); reads committed objects only, so
    uncommitted or untracked bytes can never enter the measure. Raises
    `RangeMeasureError` when git fails."""
    loc = 0
    surfaces: Set[str] = set()
    files: Set[str] = set()
    numstat_out, rc = _run_git(["diff", "--numstat", base, head, "--", *paths], cwd)
    if rc != 0:
        raise RangeMeasureError(f"git diff --numstat {base} {head} failed (rc={rc})")
    for line in numstat_out.splitlines():
        m = _CHAIN_NUMSTAT_RE.match(line)
        if not m:
            continue
        added, deleted, raw_path = m.group(1), m.group(2), m.group(3)
        a = int(added) if added.isdigit() else 0
        d = int(deleted) if deleted.isdigit() else 0
        loc += _count_measured_row(_resolve_numstat_row_path(raw_path), a + d, surfaces, files)
    return loc, surfaces, files


def worktree_measure(
    base: str, paths: List[str], cwd: Optional[str] = None
) -> Tuple[int, Set[str], Set[str]]:
    """Return `(loc, surfaces, product_files)` of base->worktree over exactly
    `paths`, under the noise/prose/ceremony-exhaust filters. Two git spawns at
    most (`ls-files --others`, `diff --numstat`); `cwd` names the repo root."""
    loc = 0
    surfaces: Set[str] = set()
    files: Set[str] = set()

    untracked_out, rc_u = _run_git(
        ["ls-files", "--others", "--exclude-standard", "--", *paths], cwd
    )
    untracked = (
        {ln.strip() for ln in untracked_out.splitlines() if ln.strip()}
        if rc_u == 0
        else set()
    )
    tracked_paths = [p for p in paths if p not in untracked]

    def _apply(path: str, row_loc: int) -> None:
        nonlocal loc
        loc += _count_measured_row(path, row_loc, surfaces, files)

    if tracked_paths:
        numstat_out, rc = _run_git(["diff", "--numstat", base, "--", *tracked_paths], cwd)
        if rc != 0:
            print(
                f"{_PROG}: warning: git diff --numstat against {base} failed — "
                "metrics may be incomplete",
                file=sys.stderr,
            )
        for line in numstat_out.splitlines():
            m = _CHAIN_NUMSTAT_RE.match(line)
            if not m:
                continue
            added, deleted, raw_path = m.group(1), m.group(2), m.group(3)
            path = _resolve_numstat_row_path(raw_path)
            a = int(added) if added.isdigit() else 0
            d = int(deleted) if deleted.isdigit() else 0
            _apply(path, a + d)

    for path in sorted(untracked):
        try:
            with open(os.path.join(cwd, path) if cwd else path, "r", encoding="utf-8", errors="replace") as fh:
                added = sum(1 for _ in fh)
        except OSError:
            continue
        _apply(path, added)

    return loc, surfaces, files


def _worktree_scoped(base: str, paths: List[str]) -> int:
    """`--worktree-base <base> --paths <p>...` mode (D7/C9): counts loc/
    surfaces over base->worktree restricted to exactly the declared `paths`
    — never the whole base->worktree diff, so a peer's commit to an
    undeclared path between the review's base capture and this scan is
    never swept in. `commits` is NOT evaluated in this mode (a worktree has
    no commit history of its own to count) and is reported as the literal
    token `commits=n/a`; the line reports `basis=code-only,worktree`.

    A declared path untracked at `base` (new work with nothing to diff
    against) is read in-process and counted as all-added, mirroring
    `review.freeze_diff`'s own worktree-mode treatment of untracked
    declared paths as synthesized new-file hunks. The existing noise/
    prose/ceremony-exhaust filters and planning-artifact de-weight apply
    identically to both the tracked and untracked legs, same as every
    other mode in this module."""
    if not paths:
        print(f"{_PROG}: --worktree-base requires --paths <path>...", file=sys.stderr)
        return 1
    loc, surfaces, files = worktree_measure(base, paths)
    verdict = _verdict(loc, 0, len(surfaces))
    print(
        f"range={base}..worktree loc={loc} commits=n/a "
        f"surfaces={len(surfaces)} files={len(files)} "
        f"basis=code-only,worktree VERDICT={verdict}"
    )
    return 0


def _unfiltered(range_: str) -> int:
    shortstat_out, _rc = _run_git(["diff", "--shortstat", range_])
    loc, matched = _sum_loc(shortstat_out)
    if not matched:
        return 1

    name_only_out, _rc2 = _run_git(["diff", "--name-only", range_])
    name_lines = name_only_out.splitlines()
    files = len([ln for ln in name_lines if ln.strip()])

    oneline_out, _rc3 = _run_git(["log", "--oneline", range_])
    commits = len(oneline_out.splitlines())

    surfaces = len({_classify_surface(p) for p in name_lines})

    verdict = _verdict(loc, commits, surfaces)
    print(
        f"range={range_} loc={loc} commits={commits} surfaces={surfaces} "
        f"files={files} basis=code-only VERDICT={verdict}"
    )
    return 0


def _range_shas(range_: str, session_id: str) -> List[str]:
    """Non-merge commits of the resolved range, narrowed to the session's own when `session_id` is set."""
    grep = _own_session_grep_args(session_id) if session_id else []
    out, rc = _run_git(["log", "--no-merges", "--pretty=%H", *grep, range_])
    shas = [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 else []
    if not shas and session_id:
        floor = _resolve_session_floor(session_id)
        if floor is not None:
            out, rc = _run_git(["log", "--no-merges", "--pretty=%H", *grep, f"{floor}..HEAD"])
            shas = [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 else []
    return shas


def _provenance_leg(range_: str, session_id: str) -> int:
    """Refuse (print `VERDICT=refuse`, exit 1) when a derived artifact the range changed does not resolve
    durably or has no current reproduction receipt. A receipt check only: it never rebuilds
    (`provenance.verify` does). A repo without `.coordinator/derived-artifacts.json`, or a check that
    cannot run, allows and says so on stderr (DR-402)."""
    from pathlib import Path

    from coordinator_core.git.repo_root import show_toplevel
    from coordinator_core.provenance import gate as provenance_gate
    from coordinator_core.provenance.contract import CONFIG_FILE

    try:
        top = show_toplevel()
        if not top or not (Path(top) / CONFIG_FILE).is_file():
            return 0
        outcome = provenance_gate.refusal_for_shas(Path(top), _range_shas(range_, session_id))
    except Exception as exc:  # noqa: BLE001 -- DR-402: a gate that cannot run allows, and says so.
        print(f"note: provenance leg could-not-run: {exc}", file=sys.stderr)
        return 0
    if outcome.note and not outcome.inert:
        print(f"note: provenance leg {outcome.note}", file=sys.stderr)
    if outcome.refusal:
        print(f"range={range_} basis=provenance VERDICT=refuse")
        print(f"{_PROG}: refusing -- {outcome.refusal}", file=sys.stderr)
        return 1
    return 0


def main(argv: List[str]) -> int:
    if argv and argv[0] == "--worktree-base":
        if len(argv) < 2 or not argv[1]:
            print(f"{_PROG}: --worktree-base requires an argument", file=sys.stderr)
            return 1
        base = argv[1]
        rest = argv[2:]
        if not rest or rest[0] != "--paths" or not rest[1:]:
            print(f"{_PROG}: --worktree-base requires --paths <path>...", file=sys.stderr)
            return 1
        return _worktree_scoped(base, rest[1:])

    if argv and argv[0] == "--from-handoff":
        print(
            f"{_PROG}: --from-handoff was removed (state/kill-ledger.md K-007, "
            "2026-08-19). The chain-scoped two-oracle gate no longer exists; "
            "run this gate without it for a session-scoped or range verdict.",
            file=sys.stderr,
        )
        return 1

    range_, session_id, rc = _resolve_range(argv)
    if range_ is None:
        return rc

    rc = _session_scoped(range_, session_id) if session_id else _unfiltered(range_)
    if rc != 0:
        return rc
    return _provenance_leg(range_, session_id)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
