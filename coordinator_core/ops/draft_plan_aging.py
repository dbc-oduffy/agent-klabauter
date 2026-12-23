"""
coordinator_core.ops.draft_plan_aging — mechanized draft-plan staleness/liveness detector.

Purpose: faithful clone of handoff_gate_aging's structure (same frontmatter-scalar
reader, same single-file-or-directory scan, same 0/1/2 exit contract), adapted to
the draft-plan liveness predicate. A stale, orphaned draft plan must not sit
silently in docs/plans/ forever — this module is the detector; the caller
(workday-start/workweek-start) drives the surfacing + decision prompt.

Predicate — a draft plan is STALE iff ALL hold:
  1. status: draft (frontmatter) — cheap short-circuit.
  2. now - created: >= 14 days.
  3. Liveness discriminator — NO recent real-work commit AND NO active baton:
     3a. Resolve scope: frontmatter paths, prefix-normalized (strip a leading
         "plugins/coordinator-claude/" so both the published-repo convention
         and this repo's bare convention resolve against this tree).
     3b. No commit within the aging window on a normalized scope path whose
         subject is NOT on the mechanical denylist (pickup:, reclaim(docs),
         session-init, frontmatter mutation). A no-scope plan fails 3b
         definitionally (toward surfacing) — no plan-doc-level git-log
         fallback.
     3c. No non-claimed handoff in state/handoffs/*.md references the plan's
         on-disk path in its body. An active baton suppresses STALE.

Checker-sidecar exclusion: docs/plans/ also holds report artifacts emitted by
prior-art-checker / reviewer / docs-checker / plan-coverage-checker
(*.prior-art-check.md, *.review.md, *.docs-check.md, *.plan-coverage-check.md).
These carry status:/created: frontmatter of their own but are NOT plans — both
the directory scan and single-file mode exclude/short-circuit them.

Exit codes (parity-critical — both callers branch on these):
  0 — no stale draft plans found
  1 — one or more stale draft plans found (fail loud)
  2 — internal error (missing path, bad frontmatter, unparseable date,
      git-log failure, or unresolvable handoff-read failure)
  3 — DoE trampoline transport failure (engine-root resolution / import
      failure) — NEVER returned by this module itself; allocated by
      coordinator/bin/draft-plan-aging.sh (DoE) as a dedicated code so
      transport failure can't collide with this module's own 0/1/2 business
      codes above, mirroring verify_dist_publish_repo_sync's identical
      resolution.

Port of: draft-plan-aging.sh (DoE b5a4192c, 2026-07-20)
Spec backlink: coordinator-content-repo:pln-continuity-artifact-staleness--bec61c § Design Fix #2, § Chunks C1
Port backlink: docs/plans/2026-07-15-bash-to-naked-python-engine-migration.md

Negative-spec:
    - Does NOT resolve GIT_ROOT — both the `git log` scope-path check and the
      `state/handoffs` scan run against the invoking process's ambient cwd,
      exactly like the bash oracle (which never `cd`s or resolves a repo
      root either). Callers must invoke this from within the target repo.
    - Does NOT parse full YAML for the `scope:` block extraction — reads a
      fixed indentation shape (`  - <path>` lines), byte-identical to the
      awk idiom in the bash oracle and to dirty_tree_gate's sibling reader.
    - Directory scan is one level only (`*.md`, no recursion), sorted for
      deterministic output — the bash oracle's `find -maxdepth 1` order is
      filesystem-arbitrary, but STALE detection is per-file-independent so
      this ordering refinement changes presentation only, not correctness.
    - Precedence quirk inherited verbatim from the bash oracle (and from
      handoff_gate_aging before it): when a directory scan mixes a parse
      error (file A) with genuine staleness (file B), STALE wins and the
      scan exits 1, not 2 — the parse-error diagnostic is still printed to
      stderr. This is intentional-inherited, not an oversight.

Sibling op — `plan.list_stale_executing` (JSON-RPC, EXTEND wave 1 C1g):

Purpose: list the `status: executing` plans under docs/plans/ (flat and month
folders, checker sidecars excluded), with each one's age and the run working on
it or the last one that did. Advisory only, never blocks.

Age is the plan file's modification time (one stat per plan, no git), read as a
local date; a future time ages 0. Known limit: a checkout or bulk rewrite
resets the time, so an age can read too low.

Run state comes from `ops.plan_run_state`, keyed on the plan's `sizing_object`.
`live` means "not shown to have ended": a run whose owner cannot be judged
counts as live.

Wire params:
    threshold_days (int, required) — a plan is stale iff age_days >= this.
    limit (int, 1..500, default 100) and offset (int, >= 0, default 0) — page.

Reply:
    total_executing       every executing plan, whatever the page; null when the
                          plan scan failed or no plan file could be read
    total_stale           null when age_lookup.status is "failed"
    total_no_run_record   plans with no run bound in the index; null unless
                          run_lookup.status is "ok"
    offset, limit, next_offset (null on the last page)
    plans                 the page: {path, age_days, stale, run}; age_days and
                          stale are null when the age is unknown
    stale                 the page's stale plans as {path, age_days}; null,
                          never [], when age_lookup.status is "failed"
    no_run_record         paths on the page with no run record
    age_lookup            {status: ok/partial/failed, basis, limit_of_basis, failed_count,
                          failures: first 20 {path, error}}; an unreadable plan
                          file counts, since its status is unknown
    run_lookup            {status: ok/partial/failed, unread_runs, error}
Rows sort by unknown age first, then oldest, then path. A plan that changes
between two calls can move across a page boundary.

Scope: common_dir (per op-classification.tsv) — this op scans the
CALLING repo's OWN docs/plans/, not agent-klabauter's. `repo_root` (injected by
ipc.dispatch_message as the request's git_common_dir) is REQUIRED; the
handler fails loud when it is None rather than silently falling back to
this repo's own docs/plans/ (the exact double-fail-open the manifest's
scope-verdict column warns against). The main-worktree root is derived via
coordinator_core.ops.fleet._common.main_worktree_root(repo_root) — same
convention as goal.append / artifact.emit — and docs/plans is a plain join
off it (DEC-1: no resolver exists for this join and none is warranted).

Idempotency (AC7): a pure read-only scan (stats, frontmatter and run-record
reads, zero writes, no subprocess of its own).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from coordinator_core.frontmatter.primitives import split_frontmatter
from coordinator_core.ipc import register_op
from coordinator_core.lifecycle_constants import PLAN_ORPHAN_TERMINAL_STATUS
from coordinator_core.ops._fm_util import extract_frontmatter_scalar
from coordinator_core.ops.fleet._common import main_worktree_root
from coordinator_core.session.output_tree_layout import flat_rel, iter_dir_entries, iter_entries
from coordinator_core.win_portability import no_console_creationflags


_CREATIONFLAGS = no_console_creationflags()

AGING_THRESHOLD_DAYS = 14

EXECUTING_STATUS = "executing"
DRAFT_STATUS = "draft"
REVIEWED_STATUS = "reviewed"
APPROVED_STATUS = "approved"
LANDED_STATUS = "landed"
BLOCKED_STATUS = "blocked"

# Checker-sidecar suffix denylist (report artifacts, not plans — see module
# docstring). Kept as a tuple so it's greppable and extensible.
SIDECAR_SUFFIXES = (".prior-art-check.md", ".review.md", ".docs-check.md", ".plan-coverage-check.md", ".plan-review-check.md")

# Mechanical commit-subject denylist prefixes (anchored — always prefixes in
# this repo's commit-message convention).
_MECHANICAL_PREFIXES = ("pickup:", "reclaim(docs)", "session-init")
# "frontmatter mutation" appears as a SUFFIX ("pickup: X — frontmatter
# mutation") and must stay an unanchored substring check.
_MECHANICAL_SUBSTRING = "frontmatter mutation"

_PROG = "draft-plan-aging.sh"  # literal program-name prefix — mirrors bash oracle stderr text
_GIT_LOG_TIMEOUT_SECS = 15


def _is_sidecar_file(path: str) -> bool:
    """True iff the basename ends in a checker-sidecar suffix (report artifact, not a plan)."""
    base = os.path.basename(path)
    return any(base.endswith(suffix) for suffix in SIDECAR_SUFFIXES)


def _is_census_local_sidecar(file_path: Path, directory: Path) -> bool:
    """Census-local sidecar predicate — used ONLY by `list_orphaned`'s
    population walk, additive to (never a replacement for) `_is_sidecar_file`
    above. Does NOT touch `SIDECAR_SUFFIXES`, `_is_sidecar_file`, `scan()`, or
    `check_one()` — AC10 parity depends on those staying untouched.

    A file is a sidecar of some parent plan iff its name has the shape
    `<stem>.<token>.md` where `<stem>.md` exists as a real file in
    *directory*. Concretely: split the stem (name minus the trailing `.md`)
    on `.`, left to right; if ANY resulting prefix + `.md` names a real file
    in *directory* (other than the file itself), this file is that plan's
    sidecar.

    This catches sidecar-naming variants `_is_sidecar_file`'s fixed
    four-suffix denylist cannot (`.review-the Director of Engineering.md`, `.node-map.md`,
    `.phase0.md`, a timestamped `.plan-coverage-check.<ts>.md`, etc.)
    without guessing at more literal suffixes — see module "Sibling op:
    plan.list_orphaned" docstring section, "Population" paragraph, for the
    corpus measurement that motivated this.

    A plan filename with no dot in its stem (the overwhelming common case,
    including hyphen-dated names like `2026-07-05-strang-03.md`) never
    matches — there is no prefix to test. A dotted plan name whose prefix is
    NOT itself a real file on disk also does not match, by construction —
    the anti-over-exclusion guard: this predicate never removes a plan that
    has no real parent to be a sidecar of.

    Residual limitation (documented, not fixed): a filename that legitimately
    contains a dot AND whose prefix coincidentally matches an unrelated real
    plan file on disk (e.g. a hypothetical `v1.2-notes.md` sitting alongside
    an unrelated real `v1.md`) is misclassified as that unrelated file's
    sidecar, with no actual parent/sidecar relationship between them. Left
    unnarrowed deliberately — requiring a marker-token-shaped suffix would
    reintroduce the suffix-guessing fragility this structural predicate
    replaced, and measurement across this repo's live corpus found zero
    false positives of this shape.
    """
    name = file_path.name
    if not name.endswith(".md"):
        return False
    stem = name[: -len(".md")]
    parts = stem.split(".")
    for i in range(1, len(parts)):
        prefix = ".".join(parts[:i])
        candidate = directory / f"{prefix}.md"
        if candidate.is_file():
            return True
    return False


def _read_scope_paths(text: str) -> List[str]:
    """Extract `scope:` block paths from YAML frontmatter.

    Mirrors the bash oracle's awk idiom:
        awk '/^scope:/{found=1; next}
             found && /^  - /{print substr($0, 5)}
             found && /^---/{exit}
             found && /^[a-z]/{exit}'
    """
    paths: List[str] = []
    found = False
    for line in text.splitlines():
        if not found:
            if line.startswith("scope:"):
                found = True
            continue
        if line.startswith("  - "):
            paths.append(line[4:])
            continue
        if line.startswith("---"):
            break
        if re.match(r"^[a-z]", line):
            break
    return paths


def _normalize_prefix(path: str) -> str:
    """Strip a leading "plugins/coordinator-claude/" prefix (condition 3a).

    So both the published-repo convention and this repo's bare convention
    resolve against this tree — the DoE-vs-published prefix trap.
    """
    prefix = "plugins/coordinator-claude/"
    if path.startswith(prefix):
        return path[len(prefix):]
    return path


_COMPLETED_ARCHIVE_DIR = os.path.join("archive", "completed")


# Dropped the `root` param; no caller ever
# passed it, and it was a config axis R2 was written to close off.
def _load_completed_deliverable_ids() -> frozenset:
    """Read every `archive/completed/**/*.md` completion entry's frontmatter
    `deliverable_id:` scalar ONCE, returning the set of ids that have a
    shipped completion entry.

    Join-key choice (defect 1 fix): `deliverable_id` equality, not `chain:`
    slug or `commits:` list membership. This is the SAME join key
    `resolve_plan_owner`/`list_orphaned` already use to link a plan to its
    owning handoff elsewhere in this module, and R2 (2026-08-04, see
    `resolve_plan_owner`'s docstring) rules out a second join key that can
    disagree with it — `chain:` is a human-authored slug with no uniqueness
    guarantee across unrelated workstreams, and `commits:` is a short-SHA
    list that only proves activity, not identity. A completion entry's own
    `deliverable_id:` frontmatter scalar (present on entries authored after
    the carry-observability fix, `_CARRY_OBSERVABILITY_FIX_LANDED_ON`) is
    the same value the plan itself carries, so equality is a direct,
    unambiguous join with no secondary-key disagreement risk.

    Called at most once per `scan()`/CLI invocation (see `scan()`'s
    threading of the result into `check_one`) — never once per plan, to stay
    inside the 200ms-per-process / no-second-full-corpus-scan brightline
    budget named in the dispatch brief. Missing directory or unreadable file
    degrades to an empty/partial set, never an exception (same degrade-not-
    crash idiom as the rest of this module).
    """
    ids = set()
    if not os.path.isdir(_COMPLETED_ARCHIVE_DIR):
        return frozenset()
    for dirpath, _dirnames, filenames in os.walk(_COMPLETED_ARCHIVE_DIR):
        # unsorted; the result feeds a
        # set, so ordering is unobservable, and this is a budgeted path.
        for name in filenames:
            if not name.endswith(".md"):
                continue
            path = os.path.join(dirpath, name)
            try:
                entry_text = Path(path).read_text(encoding="utf-8")
            # UnicodeDecodeError is a
            # ValueError subclass, not an OSError; without it, one malformed
            # file in the 657-entry externally-authored corpus crashed the
            # whole scan(), taking staleness detection down for every plan.
            except (OSError, UnicodeDecodeError):
                continue
            entry_deliverable_id = extract_frontmatter_scalar(entry_text, "deliverable_id")
            if entry_deliverable_id:
                ids.add(entry_deliverable_id)
    return frozenset(ids)


# required, not Optional[...]=None; the
# self-load branch had no production consumer and was where a future
# in-loop caller would silently re-pay the full-corpus read.
# Renamed from
# `_has_recent_real_work_commit`: the completion-entry arm below has no time
# bound (deliberate — delivered work isn't stale regardless of age), so
# "recent" no longer describes half of what this function returns. Only the
# git-log arm stays windowed; see docstring.
def _has_real_work_or_completion_match(
    file: str, completed_deliverable_ids: frozenset
) -> Tuple[Optional[bool], Optional[str]]:
    """Condition 3b: does ANY normalized scope path have a real-work commit
    (non-mechanical subject) within the aging window, OR does this plan's own
    `deliverable_id` match a shipped `archive/completed/` completion entry?

    The completion-entry arm closes defect 1: a plan delivered entirely
    through commits that never touch one of its own `scope:`-cited paths
    (the common case) previously read as having no real work at all. Both
    arms are ORed — the completion-entry match is additive, not a
    replacement for the pre-existing scope-path git-log arm.

    Only the git-log arm is windowed (`AGING_THRESHOLD_DAYS`, 14 days). The
    completion-entry arm is deliberately unbounded — a plan shipped years
    ago that still matches a completion entry is real, delivered work
    regardless of age, so it is not subject to the aging window at all.

    *completed_deliverable_ids* is the pre-loaded
    `_load_completed_deliverable_ids()` result — required, not optional:
    callers in a per-plan loop (`scan()`) MUST pass this through rather than
    letting each call rebuild it, to avoid a second full-corpus read per
    plan. There is no self-loading default; direct callers/tests pass the
    result of a single `_load_completed_deliverable_ids()` call (or an empty
    `frozenset()`) explicitly.

    Returns (True, None) if a real-work commit or a completion-entry match
    was found (NOT stale-toward on this condition), (False, None) if neither
    was found (including the no-scope-block case, which is definitionally
    False on the scope-path arm alone — no plan-doc-level git-log fallback),
    or (None, diagnostic) on a git-log invocation failure (distinct from a
    valid empty result).
    """
    try:
        text = Path(file).read_text(encoding="utf-8")
    except OSError:
        # Mirrors the bash oracle's awk `2>/dev/null` silent-degrade: an
        # unreadable file yields an empty scope-path list, not a crash.
        text = ""

    plan_deliverable_id = extract_frontmatter_scalar(text, "deliverable_id")
    if plan_deliverable_id and plan_deliverable_id in completed_deliverable_ids:
        return True, None

    raw_scope_paths = _read_scope_paths(text)
    scope_paths = [_normalize_prefix(p) for p in raw_scope_paths if p]

    if not scope_paths:
        # No-scope-block case: no scope path to prove a real-work commit
        # against. Condition 3b is definitionally False — fails toward
        # surfacing. Do NOT fall back to a plan-doc-level git-log check.
        return False, None

    try:
        result = subprocess.run(
            ["git", "log", f"--since={AGING_THRESHOLD_DAYS} days ago", "--format=%s", "--", *scope_paths],
            capture_output=True,
            text=True,
            timeout=_GIT_LOG_TIMEOUT_SECS,
            stdin=subprocess.DEVNULL,
            **_CREATIONFLAGS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"skip: _has_real_work_or_completion_match: result = subprocess.run( failed: {exc}", file=sys.stderr)
        return None, (
            f"{_PROG}: {file}: git log failed on scope paths ({' '.join(scope_paths)}): {exc}"
        )

    if result.returncode != 0:
        combined = (result.stdout or "") + (result.stderr or "")
        return None, (
            f"{_PROG}: {file}: git log failed on scope paths ({' '.join(scope_paths)}): {combined}"
        )

    log_output = result.stdout
    if not log_output.strip():
        # Valid empty result: no commits in window at all — not an error, not real work.
        return False, None

    for subject in log_output.splitlines():
        if not subject:
            continue
        lc_subject = subject.lower()
        if (
            not lc_subject.startswith(_MECHANICAL_PREFIXES)
            and _MECHANICAL_SUBSTRING not in lc_subject
        ):
            return True, None

    # Every in-window commit was mechanical.
    return False, None


def _has_active_baton(file: str) -> Tuple[Optional[bool], Optional[str]]:
    """Condition 3c: does any non-'claimed' handoff in state/handoffs/*.md
    reference this plan (its own on-disk path, as given) in its body?

    Also matches a plan referenced ONLY in a baton's structured `scope:`
    frontmatter list, never in narrative prose (defect 2 fix) — the
    pre-existing `plan_path in hf_text` scan is a raw substring match over
    the full handoff body and is blind to that case. Reuses this module's
    existing `_read_scope_paths` reader (the same one used for a plan's own
    scope block) rather than adding a third YAML-block reader, and
    `_normalize_prefix`-normalizes both the handoff's scope entries and the
    plan's own path before comparing, since a scope entry may carry the
    `plugins/coordinator-claude/` prefix variant.

    Returns (True, None) if an active baton is found (suppresses STALE),
    (False, None) otherwise. On a state/handoffs/ read failure, returns
    (None, diagnostic).
    """
    handoffs_dir = "state/handoffs"

    if not os.path.isdir(handoffs_dir):
        # No handoffs directory at all: nothing can reference the plan.
        return False, None

    try:
        entries = iter_dir_entries(handoffs_dir, ".md", strict=True)
    except OSError as exc:
        print(f"skip: _has_active_baton: cannot list {handoffs_dir}: {exc}", file=sys.stderr)
        return None, f"{_PROG}: {file}: failed to read {handoffs_dir}: {exc}"

    # Match target: the plan's own on-disk path, as given on the CLI — no
    # prefix-variant construction here (the plan's own path is never
    # prefix-ambiguous under this repo's convention; only scope-cited paths
    # inside the plan body are, and that's condition 3a's job, not 3c's).
    # A cite written before the plan moved into its month folder names the flat path.
    plan_paths = {file, flat_rel(file)}
    scope_targets = {_normalize_prefix(p) for p in plan_paths}

    for hf in entries:
        try:
            hf_text = Path(hf).read_text(encoding="utf-8")
        except OSError:
            print(f"skip: _has_active_baton: hf_text = Path(hf).read_text(encoding=\"utf-8\") failed: {sys.exc_info()[1]}", file=sys.stderr)
            continue

        status = extract_frontmatter_scalar(hf_text, "status")
        if status in ("claimed", "consumed"):
            continue

        if any(p in hf_text for p in plan_paths):
            return True, None

        hf_scope_paths = {_normalize_prefix(p) for p in _read_scope_paths(hf_text) if p}
        if scope_targets & hf_scope_paths:
            return True, None

    return False, None


# completed_deliverable_ids is keyword-only
# and required, not Optional[...]=None: every production caller already
# passes it, and an optional self-loading default is exactly the shape a
# future in-loop caller silently reacquires the per-plan corpus through.
def check_one(
    file: str,
    today: Optional[date] = None,
    *,
    completed_deliverable_ids: frozenset,
) -> Tuple[str, int]:
    """Evaluate the draft-plan staleness predicate for one plan file.

    *completed_deliverable_ids*: pre-loaded `_load_completed_deliverable_ids()`
    result, threaded through to `_has_real_work_or_completion_match`. `scan()`
    loads this once per invocation and passes it to every `check_one` call in
    its loop — never rebuilt per plan (brightline: no second full-corpus scan
    per plan).

    Returns (stdout_line_or_empty, rc). rc is 0 (not stale / no error) or 2
    (parse error / internal error). A non-empty stdout_line signals STALE.
    """
    if today is None:
        today = date.today()

    try:
        text = Path(file).read_text(encoding="utf-8")
    except OSError:
        # Mirrors the bash oracle's awk `2>/dev/null` silent-degrade: an
        # unreadable file reads as having no frontmatter fields at all.
        text = ""

    status = extract_frontmatter_scalar(text, "status")
    # Condition 1: status must be draft — cheap short-circuit.
    if status != "draft":
        return "", 0

    created = extract_frontmatter_scalar(text, "created")
    if not created:
        print(
            f"{_PROG}: {file}: draft plan missing 'created:' field — cannot evaluate aging",
            file=sys.stderr,
        )
        return "", 2

    try:
        created_date = date.fromisoformat(created.strip())
    except (ValueError, AttributeError):
        print(f"{_PROG}: {file}: unparseable created date '{created}'", file=sys.stderr)
        return "", 2

    age_days = (today - created_date).days
    # Condition 2: age >= 14 days.
    if age_days < AGING_THRESHOLD_DAYS:
        return "", 0

    # Condition 3b: recent real-work commit check.
    has_recent_work, err = _has_real_work_or_completion_match(file, completed_deliverable_ids)
    if err is not None:
        print(err, file=sys.stderr)
        return "", 2
    if has_recent_work:
        # Recent real-work commit found -> not stale.
        return "", 0

    # Condition 3c: active baton check.
    has_baton, err = _has_active_baton(file)
    if err is not None:
        print(err, file=sys.stderr)
        return "", 2
    if has_baton:
        # Active baton found -> not stale.
        return "", 0

    return (
        f"STALE: {file} (created {age_days}d ago, no real-work commit, no owning baton)",
        0,
    )


def scan(target: str, today: Optional[date] = None) -> Tuple[List[str], int]:
    """Top-level driver — mirrors the bash file's FILES=(...) collection + loop.

    target: a single plan file path, or a directory (scanned one level for
    *.md files, checker-sidecars excluded, sorted for deterministic output).

    Returns (stale_lines, rc) with rc arbitration: STALE wins over
    PARSE_ERROR-with-zero-stale (inherited verbatim from the bash oracle —
    see module negative-spec).
    """
    if os.path.isdir(target):
        files = [
            path
            for path in (
                os.path.join(target, os.path.relpath(entry, target))
                for entry in iter_dir_entries(target, ".md", strict=True)
            )
            if not _is_sidecar_file(path)
        ]
    else:
        if _is_sidecar_file(target):
            # Single-file mode on a checker sidecar: not a plan, never stale.
            return [], 0
        files = [target]

    completed_deliverable_ids = _load_completed_deliverable_ids()

    lines: List[str] = []
    stale_count = 0
    parse_error = False
    for f in files:
        line, rc = check_one(f, today, completed_deliverable_ids=completed_deliverable_ids)
        if rc == 2:
            parse_error = True
        if line:
            lines.append(line)
            stale_count += 1

    if parse_error and stale_count == 0:
        return lines, 2
    if stale_count > 0:
        return lines, 1
    return lines, 0


# ---------------------------------------------------------------------------
# Field-aware ownership resolver (AC1/AC2/AC14) — plan.list_orphaned's C1
# building block. Additive: does NOT touch _has_active_baton/check_one/scan/
# main above (AC10 — before/after parity depends on that separation).
#
# Ownership predicate (spec of record: coordinator-content-repo
# coordinator/docs/wiki/coordinator-tripwires.md § PLAN-ORPHAN-OWNERSHIP):
#   handoff.deliverable_id == plan.deliverable_id, raw-string equality.
#   A plan carrying no `deliverable_id` at all resolves to NO owner — retired
#   2026-08-04 (docs/plans/2026-08-04-terminal-state-propagation-join-keys.md
#   § C12, PM ruling R2): this resolver previously fell back to an anchored
#   path-pointer secondary key (a `**Plan:**` body line, or the now-retired
#   `plan:` frontmatter scalar) naming the plan by its on-disk path. R2 rules
#   out any second join key that can disagree with `deliverable_id` — the
#   secondary key was exactly that, so it is gone, not narrowed.
#   `origin_plan_id`, `scope:` membership, `workstream` equality, and raw
#   substring match confer NOTHING (AC1, AC2) — this resolver never reads
#   those fields at all, by construction.
#   Handoff `status` of both `open` AND `claimed` confers ownership;
#   `claimed` is the strongest signal in the enum, not a skip case.
# ---------------------------------------------------------------------------


def build_handoff_owner_index(repo_root: Path) -> Dict[str, str]:
    """One pass over `<repo_root>/state/handoffs/*.md`: deliverable_id ->
    repo-relative path of the first (name-sorted) `open`/`claimed` handoff
    carrying it. Callers resolving many plans build this once.
    """
    index: Dict[str, str] = {}
    handoffs_dir = Path(repo_root) / "state" / "handoffs"
    for hf_path in iter_dir_entries(handoffs_dir, ".md"):
        try:
            hf_text = hf_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            # unreadable/non-UTF-8/non-file handoff cannot be aged; skip it
            continue
        if extract_frontmatter_scalar(hf_text, "status") not in ("open", "claimed"):
            continue
        hf_id = extract_frontmatter_scalar(hf_text, "deliverable_id")
        if hf_id and hf_id not in index:
            index[hf_id] = hf_path.relative_to(repo_root).as_posix()
    return index


def resolve_plan_owner(
    plan_path: Path,
    repo_root: Path,
    plan_text: Optional[str] = None,
    owner_index: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """AC1/AC2 ownership resolver: does an `open`/`claimed` handoff under
    `<repo_root>/state/handoffs/*.md` own *plan_path*?

    Args:
        plan_path: path to the plan file (its own frontmatter is read for
            `deliverable_id`; its path relative to repo_root is the secondary
            key's comparison target).
        repo_root: explicit repo root (AC14) — the handoff corpus is read
            from `<repo_root>/state/handoffs/*.md` only. No ambient-cwd
            fallback.
        plan_text: optional pre-read contents of *plan_path*. When given, the
            plan file is NOT re-read from disk — callers that already hold
            the plan's text (e.g. `list_orphaned`'s population walk) should
            pass it through to avoid a duplicate read. When omitted (the
            default), this function reads the file itself, preserving the
            original standalone-call signature/behaviour.
        owner_index: optional `build_handoff_owner_index(repo_root)` result,
            built once by a caller resolving many plans.

    Returns:
        The repo-relative path (str, forward-slash separated) of the OWNING
        handoff, or None if the plan resolves to no owner.

    Raises:
        ValueError: if repo_root is None (AC14 — fail loud, matching
            `_plan_list_stale_executing`'s posture).
    """
    if repo_root is None:
        raise ValueError(
            "resolve_plan_owner requires an explicit repo_root; no "
            "ambient-cwd state/handoffs fallback (AC14)."
        )

    repo_root = Path(repo_root)
    plan_path = Path(plan_path)

    if plan_text is None:
        try:
            plan_text = plan_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            plan_text = ""
    plan_deliverable_id = extract_frontmatter_scalar(plan_text, "deliverable_id")
    if not plan_deliverable_id:
        # No deliverable_id, no join key — retired 2026-08-04 (C12/R2): a
        # plan with no deliverable_id at all now resolves to no owner rather
        # than falling to the retired path-pointer secondary key.
        return None
    if owner_index is None:
        owner_index = build_handoff_owner_index(repo_root)
    return owner_index.get(plan_deliverable_id)


# ---------------------------------------------------------------------------
# Sibling op: plan.list_stale_executing (JSON-RPC) — see module docstring
# "Sibling op" section for the full contract.
# ---------------------------------------------------------------------------

_DEFAULT_LIMIT = 100
_MAX_LIMIT = 500
_FAILURE_SAMPLE = 20
_HEAD_CHUNK = 16384
_O_BINARY = getattr(os, "O_BINARY", 0)


def _next_fence(data: bytes, pos: int) -> Optional[Tuple[int, int]]:
    """`(start, end)` of the next `---` line at or after *pos*, else None."""
    while True:
        hit = data.find(b"---", pos)
        if hit < 0:
            return None
        start = data.rfind(b"\n", 0, hit) + 1
        end = data.find(b"\n", hit)
        if end < 0:
            end = len(data)
        if data[start:end].strip() == b"---":
            return start, end
        pos = end


def _read_plan_head(path: str) -> bytes:
    """The bytes of *path* through the line closing its frontmatter; the whole
    file when it never closes."""
    fd = os.open(path, os.O_RDONLY | _O_BINARY)
    try:
        data = os.read(fd, _HEAD_CHUNK)
        while True:
            opening = _next_fence(data, 0)
            closing = opening and _next_fence(data, opening[1])
            # A line ending at the buffer's edge may be a split, longer one.
            if closing and closing[1] < len(data):
                return data[: closing[1]]
            more = os.read(fd, _HEAD_CHUNK * 4)
            if not more:
                return data
            data += more
    finally:
        os.close(fd)


def _lf_only(head: bytes) -> bytes:
    """A CR-only file has no line the fence search can see."""
    return head if b"\n" in head else head.replace(b"\r", b"\n")


def _head_value(head: bytes, field: str) -> Optional[str]:
    """`extract_frontmatter_scalar` over only the line that decides it; splitting
    every long head whole is too slow for the corpus."""
    opening = _next_fence(head, 0)
    if opening is None:
        return None
    at = head.find(f"\n{field}:".encode(), opening[1])
    if at < 0:
        return None
    end = head.find(b"\n", at + 1)
    line = head[at + 1 : end if end >= 0 else len(head)]
    return extract_frontmatter_scalar("---\n" + line.decode("utf-8", errors="replace"), field)


def _failure(path: str, exc: BaseException) -> Dict[str, str]:
    return {"path": path, "error": f"{type(exc).__name__}: {exc}"}


def _scan_executing_plans(
    plans_dir: Path, today: date
) -> Tuple[Optional[List[Tuple[Optional[int], str, Optional[str]]]], List[Dict[str, str]]]:
    """`(rows, failures)`; a row is `(age_days or None, repo-relative path,
    sizing_object or None)`. `rows` is None when the listing itself failed; a
    missing docs/plans is an empty list."""
    try:
        os.stat(plans_dir)
    except FileNotFoundError:
        return [], []
    except OSError as exc:
        return None, [_failure("docs/plans", exc)]
    try:
        entries = iter_dir_entries(plans_dir, ".md", strict=True)
    except OSError as exc:
        return None, [_failure("docs/plans", exc)]

    base_len = len(os.fspath(plans_dir))
    rows: List[Tuple[Optional[int], str, Optional[str]]] = []
    failures: List[Dict[str, str]] = []
    for entry in entries:
        full = os.fspath(entry)
        if _is_sidecar_file(full):
            continue
        rel = "docs/plans" + full[base_len:].replace(os.sep, "/")
        try:
            head = _lf_only(_read_plan_head(full))
        except OSError as exc:
            failures.append(_failure(rel, exc))
            continue
        if b"executing" not in head or _head_value(head, "status") != EXECUTING_STATUS:
            continue
        sizing = _head_value(head, "sizing_object")
        if sizing in ("", "null", "~"):
            sizing = None
        try:
            modified = date.fromtimestamp(os.stat(full).st_mtime)
        except (OSError, OverflowError, ValueError) as exc:
            failures.append(_failure(rel, exc))
            rows.append((None, rel, sizing))
            continue
        rows.append((max(0, (today - modified).days), rel, sizing))
    return rows, failures


def list_stale_executing(
    repo_root: Path,
    threshold_days: int,
    today: Optional[date] = None,
    *,
    limit: int = _DEFAULT_LIMIT,
    offset: int = 0,
) -> Dict[str, Any]:
    """The whole `plan.list_stale_executing` reply for *repo_root* — see the
    module docstring "Sibling op" section. Params are not validated here."""
    # Imported here: the draft-scan CLI imports this module and needs none of it.
    from coordinator_core.ops.plan_run_state import build_run_index, run_state

    if today is None:
        today = date.today()

    repo_root = Path(repo_root)
    rows, failures = _scan_executing_plans(repo_root / "docs" / "plans", today)
    scanned = rows is not None
    rows = rows or []
    rows.sort(key=lambda r: (r[0] is not None, -(r[0] or 0), r[1]))

    if not scanned or (failures and all(age is None for age, _, _ in rows)):
        age_status = "failed"
    else:
        age_status = "partial" if failures else "ok"
    age_failed = age_status == "failed"

    # Nothing read and something unreadable: a count of 0 would read as "none".
    counted = scanned and bool(rows or not failures)

    index = build_run_index(repo_root)
    plans: List[Dict[str, Any]] = [
        {
            "path": rel,
            "age_days": age,
            "stale": None if age is None else age >= threshold_days,
            "run": run_state(repo_root, index, sizing),
        }
        for age, rel, sizing in rows[offset : offset + limit]
    ]

    return {
        "total_executing": len(rows) if counted else None,
        "total_stale": None
        if age_failed
        else sum(1 for age, _, _ in rows if age is not None and age >= threshold_days),
        "total_no_run_record": sum(1 for _, _, sizing in rows if not index.has_run(sizing))
        if counted and index.status == "ok"
        else None,
        "offset": offset,
        "limit": limit,
        "next_offset": offset + limit if offset + limit < len(rows) else None,
        "plans": plans,
        "stale": None
        if age_failed
        else [{"path": p["path"], "age_days": p["age_days"]} for p in plans if p["stale"]],
        "no_run_record": [p["path"] for p in plans if p["run"]["state"] == "no_run_record"],
        "age_lookup": {
            "status": age_status,
            "basis": "file_mtime",
            "limit_of_basis": "a checkout or bulk rewrite resets file times: an age can read too low",
            "failed_count": len(failures),
            "failures": failures[:_FAILURE_SAMPLE],
        },
        "run_lookup": {
            "status": index.status,
            "unread_runs": index.unread_runs,
            "error": index.error,
        },
    }


def _int_param(params: dict, name: str, default: int, low: int, high: Optional[int] = None) -> int:
    value = params.get(name, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < low
        or (high is not None and value > high)
    ):
        bounds = f"{low}..{high}" if high is not None else f">= {low}"
        raise ValueError(f"plan.list_stale_executing requires {name} to be an integer {bounds}")
    return value


_LIST_STALE_EXECUTING_SCHEMA = {
    "type": "object",
    "properties": {
        "threshold_days": {"type": "integer", "description": "A plan is stale at this age in days or more."},
        "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_LIMIT, "default": _DEFAULT_LIMIT},
        "offset": {"type": "integer", "minimum": 0, "default": 0},
    },
    "required": ["threshold_days"],
    "additionalProperties": False,
}


@register_op("plan.list_stale_executing", params_schema=_LIST_STALE_EXECUTING_SCHEMA)
def _plan_list_stale_executing(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC 'plan.list_stale_executing' handler.

    See module docstring "Sibling op" section for the full wire contract.
    Fails loud when repo_root is None (common_dir scope requires
    _origin_worktree in the envelope) rather than silently scanning this
    repo's own docs/plans/ instead of the caller's — same posture as
    goal.append (AC5).
    """
    if repo_root is None:
        raise ValueError(
            "plan.list_stale_executing requires a per-repo dispatch key "
            "(_origin_worktree); repo_root is None — op scope must be "
            "'common_dir' and _origin_worktree must be present in the "
            "JSON-RPC envelope. No silent fallback to this repo's own "
            "docs/plans/."
        )

    raw_threshold = params.get("threshold_days")
    if raw_threshold is None or isinstance(raw_threshold, bool):
        raise ValueError("plan.list_stale_executing requires an integer threshold_days param")
    try:
        threshold_days = int(raw_threshold)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"plan.list_stale_executing requires an integer threshold_days param: {exc}"
        ) from exc

    limit = _int_param(params, "limit", _DEFAULT_LIMIT, 1, _MAX_LIMIT)
    offset = _int_param(params, "offset", 0, 0)

    derived_root = main_worktree_root(repo_root)
    return list_stale_executing(derived_root, threshold_days, limit=limit, offset=offset)


# ---------------------------------------------------------------------------
# Reverse direction (C3, AC7) — baton -> plan dangling-pointer detector.
#
# Same join C1's resolve_plan_owner performs (deliverable_id, the sole join
# key since 2026-08-04's C12/R2 retirement of the path-pointer secondary
# key), read in the OPPOSITE direction: instead of "does a handoff own this
# plan", "does this handoff's plan reference resolve to something real". Uses
# the SAME single walk of docs/plans that list_orphaned already performs to
# build the deliverable_id index below (no second corpus walk over
# docs/plans); state/handoffs/ is walked exactly once here (not once per
# plan, unlike resolve_plan_owner's per-plan walk in C1/C2).
#
# Per handoff:
#   `deliverable_id` present (frontmatter) -> resolves iff SOME plan file
#   (any status — a shipped/implemented plan is still a real file) carries
#   that same deliverable_id. This is C1's primary-key equality test,
#   direction-flipped. Absent that: nothing to check — not a finding (no
#   reference made). The retired path-pointer secondary key (a `**Plan:**`
#   body line, or the now-retired `plan:` frontmatter scalar) is no longer
#   consulted here either — R2 rules out any second join key that can
#   disagree with `deliverable_id`, in either join direction.
#
# Report only (AC7): never deletes the reference, never rewrites the baton,
# never creates the missing plan. Surfaced under `plan.list_orphaned`'s own
# envelope as `dangling_baton_references` rather than a third op — one
# census, two directions.
# ---------------------------------------------------------------------------


def _list_dangling_baton_plan_references(
    repo_root: Path,
    known_plan_deliverable_ids: Dict[str, List[str]],
) -> List[Dict[str, str]]:
    """One walk of `<repo_root>/state/handoffs/*.md`, reporting every plan
    reference that does not resolve (AC7). See section docstring above for
    the precedence rule and join direction.

    `known_plan_deliverable_ids` is the deliverable_id -> repo-relative-paths
    index built by list_orphaned's own single walk of docs/plans (ALL plan
    files, any status) — passed in so this function never re-walks
    docs/plans itself.
    """
    findings: List[Dict[str, str]] = []

    handoffs_dir = repo_root / "state" / "handoffs"
    if not handoffs_dir.is_dir():
        return findings

    for hf_path in iter_dir_entries(handoffs_dir, ".md"):
        try:
            hf_text = hf_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            # unreadable/non-UTF-8 handoff cannot be aged; skip it
            continue

        rel_handoff = hf_path.relative_to(repo_root).as_posix()

        deliverable_id = extract_frontmatter_scalar(hf_text, "deliverable_id")
        if not deliverable_id:
            # No deliverable_id, no plan reference made — not a finding. The
            # retired path-pointer secondary key is no longer consulted here.
            continue

        if deliverable_id not in known_plan_deliverable_ids:
            findings.append(
                {
                    "handoff": rel_handoff,
                    "reference": deliverable_id,
                    "reference_kind": "deliverable_id",
                }
            )

    return findings


# ---------------------------------------------------------------------------
# Sibling op: plan.list_orphaned (JSON-RPC, C2) — the tiered orphan census
# built on C1's resolve_plan_owner. Spec of record: coordinator-content-repo
# coordinator/docs/wiki/coordinator-tripwires.md § PLAN-ORPHAN-OWNERSHIP,
# implementation plan docs/plans/2026-07-31-plan-orphan-ownership-resolver.md
# § C2. Advisory only — never blocks (same posture as list_stale_executing).
#
# Population (AC3): every *.md under <repo_root>/docs/plans/, sidecars
# excluded (BOTH the fixed `_is_sidecar_file` four-suffix denylist AND the
# census-local `_is_census_local_sidecar` structural predicate — a file
# excluded by either is excluded; see that function's docstring for why the
# fixed denylist alone under-excludes the live corpus), whose status is NOT
# in PLAN_ORPHAN_TERMINAL_STATUS. The status enum is OPEN: any status
# outside PLAN_ORPHAN_TERMINAL_STATUS is non-terminal
# by construction (fails toward surfacing) and IS included in the population;
# a status that is furthermore not one of the two known non-terminal values
# ("draft", "executing") is ALSO recorded in the `unrecognized_status`
# diagnostic bucket, alongside inclusion in the population — both, not
# either/or (AC3, AC16).
#
# Non-plan exclusion (cross-repo memo
# cross-repo/inbox/2026-08-03-coordinator-content-repo-em-two-rulings-plan-orphan-population-and-dr088-antiscope.md
# § 1, coordinator-content-repo coordinator/docs/wiki/coordinator-tripwires.md §
# PLAN-ORPHAN-OWNERSHIP): a file under docs/plans/ that survives the sidecar
# exclusions above but carries NO YAML frontmatter block at all (structural
# presence, via `coordinator_core.frontmatter.primitives.split_frontmatter`
# returning None — never a probe for a particular key such as `status:`, so
# a real plan merely missing `status:` still counts as a plan and still
# reaches `unrecognized_status`) is not a plan — `docs/plans/INDEX.md` and
# `README.md` are the motivating cases. It is excluded from the population
# and counted in `non_plan_excluded_count`, the same counted-never-alarmed
# shape as `parked_below_threshold_count` / `legacy_unjoinable_count`.
# Deliberately NOT a filename denylist — that rots as new non-plan files
# land in the directory; frontmatter presence is cheap and unambiguous.
#
# Accounting invariant (deviation from the memo's literal two-term form,
# documented here per that memo's instruction): the memo states
# `scanned_count == population_count + non_plan_excluded_count`. That is not
# satisfiable as written against this code, because a frontmatter-bearing
# plan whose status is in PLAN_ORPHAN_TERMINAL_STATUS is scanned but
# deliberately excluded from population_count — under the literal two-term
# form such a plan would be an uncounted drop. This module implements the
# invariant's INTENT (nothing silently dropped) as a strict superset:
#
#     scanned_count == population_count + non_plan_excluded_count + terminal_count
#
# `scanned_count` counts every *.md file that reached the frontmatter read
# (i.e. passed the sidecar exclusions and was successfully read from disk).
# `terminal_count` counts frontmatter-bearing plans skipped for terminal
# status. Files skipped BEFORE the frontmatter read — non-`.md` files,
# sidecars via `_is_sidecar_file` / `_is_census_local_sidecar`, or files that
# raised on read (`OSError`/`UnicodeDecodeError`) — are outside
# `scanned_count` entirely, same boundary `scan()`/`list_stale_executing`
# already draw for their own file-loop skips.
#
# Tiering (AC4/AC5/AC5a/AC6), applied only to UNOWNED, non-legacy plans:
#   P1 authorized_orphan — execution_authorized_by carries a real value
#     (branch on the field-STATE per extract_frontmatter_scalar's three-way
#     return: None/""/the literal string "null" all mean "no authorization" —
#     see _has_execution_authorization below). Loud, one line per plan, no
#     age gate.
#   P2 chain_gap — PARKED. No validated stub_id->deliverable_id join exists
#     in this fleet (see plan § C2 body); this tier NAME is kept in the
#     vocabulary as a placeholder and is NEVER populated. Every plan that
#     would otherwise be P2 falls to P3.
#   P3 parked — no authorization. Count only, gated on threshold_days (the
#     existing AGING_THRESHOLD_DAYS default): a plan younger than the
#     threshold is not yet ALARMED (too fresh to flag, same grace period as
#     the STALE-draft predicate above) but IS still counted, in the separate
#     `parked_below_threshold_count` bucket — the age gate governs whether P3
#     is surfaced/alarmed, never whether it exists in the census (AC5: the
#     partition is total). Suppressed means COUNTED, never dropped; never
#     expanded per-plan in the default render (AC6).
#
# `legacy_unjoinable` bucket (DoE ruling 95bf1cc4d, AC1a rescoping): a
# non-terminal, UNOWNED plan authored before the carry-observability fix
# (C0b) landed is structurally unjoinable — its deliverable_id, and any
# handoff's, was minted per-artifact rather than per-deliverable pre-fix, so
# no read-side resolver can recover the join; asserting such a plan is P1/P3
# would overstate confidence in a signal the fix itself proves was broken at
# mint time. Counted, never rendered as an alarm line, and excluded from
# BOTH the P1/P3 tiers and the unowned share AC1a's ~25% gate evaluates.
#
# Landing-cutoff caveat (documented, not silently guessed — see the module's
# spec backlink plan § C2 body "legacy-unjoinable bucket" note): C0b's fix
# has no git-commit-SHA landing marker to look up (nothing on disk stamps
# it), so the cutoff below is pinned to the calendar DATE the fix lands in
# THIS repo (2026-07-31), not a finer-grained commit timestamp. A future
# implementer with a real landing-commit reference should replace this
# constant with a git-log lookup; until then this is the best-available,
# explicitly-named approximation. A plan with no parseable `created:` field
# cannot be reliably dated against this cutoff at all — per this op's
# "fails toward surfacing, never silently guessed into a suppressed bucket"
# convention (AC3), such a plan is treated as post-carry (NOT legacy) rather
# than silently absorbed into the quiet legacy_unjoinable count.
_CARRY_OBSERVABILITY_FIX_LANDED_ON = date(2026, 7, 31)

# SSOT: coordinator_core/frontmatter/schemas/plan.schema.json
# (properties.status.enum) lists the full plan-status vocabulary:
# ["draft","reviewed","approved","executing","landed","implemented",
# "deferred","abandoned","superseded"]. This module does not parse that
# JSON at runtime (no JSON-read in this hot per-plan loop) — the frozenset
# below is a hand-kept literal that must track the schema enum's
# NON-terminal members. Terminal members are governed separately by
# PLAN_ORPHAN_TERMINAL_STATUS in lifecycle_constants.py, which is only
# PARTIALLY reconciled with the schema enum: it carries
# "shipped"/"complete"/"executed", absent from the enum entirely and retained
# as documented defensive tolerance. Its "landed" member was struck
# 2026-08-06 (DoE ruling 80b0b29fb) because the schema documents that value
# as explicitly non-terminal; "landed" therefore joins the frozenset below,
# and MUST stay in it — a status that is neither terminal nor listed here
# lands in the `unrecognized_status` diagnostic bucket, which is the same
# false-report class that made every "approved" plan read as unrecognized.
# Any future non-terminal status added to the schema enum must be added
# below by hand.
_KNOWN_NON_TERMINAL_PLAN_STATUSES = frozenset(
    {
        DRAFT_STATUS,
        EXECUTING_STATUS,
        REVIEWED_STATUS,
        APPROVED_STATUS,
        LANDED_STATUS,
        BLOCKED_STATUS,
    }
)


def _has_execution_authorization(text: str) -> Optional[str]:
    """AC5a field-state branch for `execution_authorized_by`.

    `extract_frontmatter_scalar` returns None for an absent key, "" for a
    valueless key, and the truthy STRING "null" for an explicit
    `execution_authorized_by: null` — all three mean "no authorization."
    Returns the real value (non-null, non-empty) iff one is present,
    otherwise None. Callers MUST branch on this return, not on
    `is not None` or bare truthiness against the raw extractor result.
    """
    value = extract_frontmatter_scalar(text, "execution_authorized_by")
    if value is None or value == "" or value == "null":
        return None
    return value


def _plan_created_date(text: str) -> Optional[date]:
    """Parse the `created:` frontmatter scalar as a date, or None if absent
    or unparseable — mirrors check_one's own created-date parsing.
    """
    created = extract_frontmatter_scalar(text, "created")
    if not created:
        return None
    try:
        return date.fromisoformat(created.strip())
    except (ValueError, AttributeError):
        return None


def list_orphaned(
    repo_root: Path,
    threshold_days: int,
    today: Optional[date] = None,
) -> Dict[str, Any]:
    """Compute core for `plan.list_orphaned` — see module "Sibling op" section
    above for the full tier/bucket contract.

    Raises:
        ValueError: if repo_root is None (AC14 — same fail-loud posture as
            resolve_plan_owner / _plan_list_stale_executing).
    """
    if repo_root is None:
        raise ValueError(
            "list_orphaned requires an explicit repo_root; no ambient-cwd "
            "docs/plans fallback (AC14)."
        )

    if today is None:
        today = date.today()

    repo_root = Path(repo_root)
    plans_dir = repo_root / "docs" / "plans"

    authorized_orphan: List[Dict[str, Any]] = []
    unrecognized_status: List[Dict[str, Any]] = []
    parked_count = 0
    parked_below_threshold_count = 0
    legacy_unjoinable_count = 0
    population_count = 0
    owned_count = 0
    owner_index = build_handoff_owner_index(repo_root)
    # non_plan_excluded_count / scanned_count / terminal_count — see the
    # "Non-plan exclusion" / "Accounting invariant" module docstring
    # paragraphs above this function for the invariant these three satisfy
    # and why it deviates from the memo's literal two-term form.
    non_plan_excluded_count = 0
    scanned_count = 0
    terminal_count = 0
    # Reverse-direction (C3, AC7) index: deliverable_id -> repo-relative
    # paths, populated from EVERY plan file this walk visits regardless of
    # status — a shipped/implemented plan is still a real file a handoff may
    # validly reference. Built from this SAME walk so the reverse check
    # never re-walks docs/plans on its own (see
    # _list_dangling_baton_plan_references).
    plan_deliverable_ids: Dict[str, List[str]] = {}

    if not plans_dir.is_dir():
        return {
            "authorized_orphan": authorized_orphan,
            "chain_gap": [],
            "parked_count": parked_count,
            "parked_below_threshold_count": parked_below_threshold_count,
            "legacy_unjoinable_count": legacy_unjoinable_count,
            "unrecognized_status": unrecognized_status,
            "population_count": population_count,
            "owned_count": owned_count,
            "non_plan_excluded_count": non_plan_excluded_count,
            "scanned_count": scanned_count,
            "terminal_count": terminal_count,
            "dangling_baton_references": _list_dangling_baton_plan_references(
                repo_root, plan_deliverable_ids
            ),
        }

    for rel_path in sorted(iter_entries(str(repo_root), "docs/plans", ".md")):
        file_path = repo_root / rel_path
        if (
            _is_sidecar_file(str(file_path))
            or _is_census_local_sidecar(file_path, file_path.parent)
            or not file_path.is_file()
        ):
            continue

        try:
            text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            # unreadable/non-UTF-8 plan file cannot be scanned; skip it
            continue

        scanned_count += 1

        if split_frontmatter(text) is None:
            # Structural discriminator (memo § 1): no YAML frontmatter block
            # at all -> not a plan (INDEX.md, README.md). Never a probe for
            # a particular key — a real plan missing status: still has a
            # frontmatter block and falls through to the status handling
            # below, still reaching unrecognized_status.
            non_plan_excluded_count += 1
            continue

        plan_deliverable_id = extract_frontmatter_scalar(text, "deliverable_id")
        if plan_deliverable_id:
            plan_deliverable_ids.setdefault(plan_deliverable_id, []).append(rel_path)

        status = extract_frontmatter_scalar(text, "status")
        if status in PLAN_ORPHAN_TERMINAL_STATUS:
            terminal_count += 1
            continue

        population_count += 1

        if status not in _KNOWN_NON_TERMINAL_PLAN_STATUSES:
            unrecognized_status.append({"path": rel_path, "status": status})

        owner = resolve_plan_owner(
            file_path, repo_root, plan_text=text, owner_index=owner_index
        )
        if owner is not None:
            owned_count += 1
            continue

        # Unowned from here on. Legacy check BEFORE the P1/P3 authorization
        # branch — a pre-fix plan's ownership signal itself is unreliable, so
        # it must not be asserted into a tier that presumes the signal holds.
        created_date = _plan_created_date(text)
        if created_date is not None and created_date < _CARRY_OBSERVABILITY_FIX_LANDED_ON:
            legacy_unjoinable_count += 1
            continue

        # Precedence (AC5a): branch on execution_authorized_by's field-state
        # first — P1 (authorized) and not-P1 are mutually exclusive states of
        # the SAME field, never two independent booleans.
        authorized_by = _has_execution_authorization(text)
        if authorized_by is not None:
            authorized_orphan.append({"path": rel_path, "execution_authorized_by": authorized_by})
            continue

        # Not-P1: P2 (chain_gap) is parked/unreachable (no chain-membership
        # mechanism exists — see module docstring), so every remaining plan
        # falls to P3. The threshold_days age gate governs whether P3 is
        # SURFACED as the alarmed `parked_count` tier (AC4) — it does not
        # govern whether the plan EXISTS in the census at all (AC5/AC6: the
        # partition must be total, never dropping a plan). A plan under the
        # threshold still counts, just in the separate `parked_below_threshold_count`
        # bucket — counted, never alarmed, same "suppressed means counted"
        # spirit as `legacy_unjoinable_count`.
        # No parseable created: on a non-legacy plan: fails toward the
        # alarmed tier (age_days pinned to threshold_days), never silently
        # routed to parked_below_threshold_count.
        age_days = (today - created_date).days if created_date is not None else threshold_days
        if age_days >= threshold_days:
            parked_count += 1
        else:
            parked_below_threshold_count += 1

    return {
        "authorized_orphan": authorized_orphan,
        "chain_gap": [],
        "parked_count": parked_count,
        "parked_below_threshold_count": parked_below_threshold_count,
        "legacy_unjoinable_count": legacy_unjoinable_count,
        "unrecognized_status": unrecognized_status,
        "population_count": population_count,
        "owned_count": owned_count,
        "non_plan_excluded_count": non_plan_excluded_count,
        "scanned_count": scanned_count,
        "terminal_count": terminal_count,
        "dangling_baton_references": _list_dangling_baton_plan_references(
            repo_root, plan_deliverable_ids
        ),
    }


@register_op("plan.list_orphaned")
def _plan_list_orphaned(params: dict, repo_root: Optional[Path] = None) -> dict:
    """JSON-RPC 'plan.list_orphaned' handler.

    See module "Sibling op: plan.list_orphaned" docstring section for the
    full wire contract. Fails loud when repo_root is None — same posture as
    plan.list_stale_executing (common_dir scope requires _origin_worktree in
    the envelope); no silent fallback to this repo's own docs/plans/.
    """
    if repo_root is None:
        raise ValueError(
            "plan.list_orphaned requires a per-repo dispatch key "
            "(_origin_worktree); repo_root is None — op scope must be "
            "'common_dir' and _origin_worktree must be present in the "
            "JSON-RPC envelope. No silent fallback to this repo's own "
            "docs/plans/."
        )

    raw_threshold = params.get("threshold_days")
    if raw_threshold is None or isinstance(raw_threshold, bool):
        raise ValueError("plan.list_orphaned requires an integer threshold_days param")
    try:
        threshold_days = int(raw_threshold)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"plan.list_orphaned requires an integer threshold_days param: {exc}"
        ) from exc

    derived_root = main_worktree_root(repo_root)
    return list_orphaned(derived_root, threshold_days)


def main(argv: List[str]) -> int:
    """CLI entry: arg validation, scan, print, return rc."""
    if not argv:
        print(f"{_PROG}: missing argument: <plan-path-or-directory>", file=sys.stderr)
        return 2

    target = argv[0]
    if not os.path.exists(target):
        print(f"{_PROG}: path not found: {target}", file=sys.stderr)
        return 2

    lines, rc = scan(target)
    for line in lines:
        print(line)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
