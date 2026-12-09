"""
coordinator_core.ops.workday_complete_backfill_scan — skipped-workday backfill detector.

Port of: workday-complete-backfill-scan.sh (DoE b5a4192c, 2026-07-20)
Spec backlink: coordinator-content-repo:pln-workday-complete-go-local-day--532ea9 § C3
Spec backlink: coordinator-content-repo:pln-bash-polyglot-clean-slate-full-5c71ee
Spec backlink: pln-de-machine-workday-complete-ba-f1b7e6 § C1

Purpose: `/workday-complete` Step 3.5 calls the
trampoline over this module to detect past days with commits but no daily-summary
record. Emits TSV rows per past day (within `--lookback`) that need backfill
attention.

Daily changelogs are a per-DAY narrative, not per-device (2026-07-19 PM ruling):
this scanner has exactly one row shape, keyed by day only — there is no machine
column and no per-machine fan-out.

  `<YYYY-MM-DD>\\t<commit_count>\\t<baseline_sha>\\t<tip_sha>`   (`TSV_COLUMNS`, 4 columns)

Library entry: `scan(repo_root, lookback) -> GapScan` (the rows `main()` prints,
plus `older_gaps`); `gap_summary_lines(rows)` renders them for a judgment point.

baseline_sha is the parent of that day's OLDEST commit (across the full-day
union span, see below); tip_sha is NEWEST. Rows are emitted OLDEST-FIRST so the
caller backfills chronologically. Empty stdout = no missed days (the common,
healthy case).

Fleet-wide driving: one session scans every repo, no per-repo-rooted session
needed. Pass `--repo-root <dir>` (or `scan(<dir>)`; `COORDINATOR_ROOT` is the
test-only equivalent) and the scan reads that repo's git history and state, not the
cwd's. step9-dispatch's repo-identity MISMATCH refusal applies only to a root derived
from the cwd, so it does not fire for an explicit root. A commit into a sibling repo
stays assent-gated: this scan is read-only and authorizes none.

Bounded by `--lookback` (default 14 days) so a long-idle repo never triggers an
unbounded historical backfill.

Exit codes (main()):
    0 — success. Includes the healthy empty-output case AND every git-lookup
        failure inside the per-day scan body (those degrade to "skip this row"
        per the faithfully-reproduced bash-oracle `|| true` swallow-failure
        posture, never a hard failure of the whole scan).
    1 — CLI usage error (unknown flag, unexpected positional argument,
        non-positive-integer `--lookback`) OR the process cwd is not a git
        repository and `COORDINATOR_ROOT` is not set. Both are pre-flight
        validation failures, distinct from any in-scan degrade.
This module has no agent-klabauter-transport dependency of its own (it IS the agent-klabauter
module) — the transport-failure code (import/engine-root resolution) lives at
the DoE trampoline layer, which treats that failure as best-effort/
advisory (exit 0, loud stderr) since this scanner only ever feeds a nudge or
an auto-backfill fan-out, never a hard ceremony gate. See the trampoline's own
comment block for its chosen code.

Negative-spec (do NOT "fix" mid-port — faithfully reproduced oracle quirks):
    - `_resolve_state_root_seam` (Rule-5 default-branch resolution, mirroring
      `ops/check_weekly_staleness.py::_resolve_state_root`) ALWAYS re-derives
      from the actual process cwd's git root, never from a `COORDINATOR_ROOT`
      test-only override, UNLESS `COORDINATOR_ROOT` is set — in which case the
      whole seam is bypassed and `<COORDINATOR_ROOT>/state` is used directly.
      This mirrors the bash oracle's documented pre-existing quirk that
      `coordinator_state_root` never reads the script's own `$ROOT` variable.
    - The bare-bash-4-version guard at the top of the `.sh` oracle has no
      Python analog (irrelevant once the logic runs as a plain Python module)
      and is intentionally NOT reproduced here.
    - Does NOT write any file — read-only scan (stdout/stderr only).
    - `_window_args` passes bare (offset-less) `YYYY-MM-DDTHH:MM:SS` strings to
      `git log --after/--before`; git's date parser interprets a timezone-less
      date-time in the INVOKING PROCESS's local system timezone, not UTC. This
      faithfully mirrors the bash oracle it ports, which passes the same bare
      dates to git identically — changing it to a UTC-explicit computation
      would DIVERGE from the oracle. ANTI-SCOPE (see
      docs/plans/2026-07-19-de-machine-backfill-scan-per-day.md Anti-scope):
      do NOT "fix" this seam. (The test suite pins its own process TZ to UTC
      so fixture commits and the window agree deterministically in CI/local
      runs — that's a test-determinism fix, not a change to this seam.)
    - Per-day coverage, not per-machine: a day is covered when it carries a
      changelog block AND a daily-summary record (existence) AND, when it has
      commits, its summary anchor is tip-aligned (`_tip_gap_days`). Tip
      alignment reads each `archive/daily-summaries/<day>*.md`'s live
      `covered_tip_sha` (`changelog_ops._recorded_anchor_sha`) against the day's
      full-day-union tip:
        * some anchor equals or descends from the tip -> covered;
        * every anchor is a strict ancestor of the tip (a same-day commit
          landed after the wrap) -> gap, emitted as the ordinary row;
        * an anchor that is neither ancestor nor descendant (a concurrent peer
          holds the tip on another branch) -> covered. This diverged-anchor
          residual is deliberate: a peer whose own branch never wraps the day
          is not re-flagged;
        * no resolvable anchor (`none`, `null`, missing, fenced-only,
          unresolvable) -> covered, with a stderr WARN naming the day.
      Ancestry comes from one lookback-wide `rev-list --parents`, walked in
      process. A walk that leaves that window before meeting its target
      reports "not related", which can only push a day toward covered — the
      clock-skew residual. The tip leg costs a fixed number of git processes
      per scan regardless of `--lookback`; the per-day loop spawns none.
      The union span only covers fully-skipped days; merged peer work is
      reached only when the peer's branch merged into the union refs
      (work/*/* ∪ main ∪ HEAD) before the wrapping machine ran. A merge-only
      day is excluded by `--no-merges`.
    - Thin-summary leg: a covered, tip-aligned day whose summary text fails the A0
      content-gap predicate (`changelog_ops._completion_gap_reason` /
      `_range_gap_reason`: completion entries >= 2x Work Completed bullets, or cited
      in-range SHAs under 50%) is emitted as the ordinary row and named on stderr
      (`THIN_SUMMARY_PREFIX`). Its commit set is the day's union bucket from the same
      one `git log`; cited tokens resolve in the tip leg's one `cat-file`; no
      per-day spawn. The rewrite for such a row sources `docs/delivery` records first
      (`changelog_ops.delivery_sources_for_date`).
    - AND-not-OR coverage: `_day_covered` requires BOTH a week-changelog block (live under
      `state/week-changelog/` or swept into `archive/week-changelogs/<week>/`,
      see `_has_changelog_block`) AND
      `archive/daily-summaries/<day>*.md` to exist — see `_day_covered`'s own
      docstring for the two live incidents (dangling-link blindness;
      summary-written-first no-op) the OR caused and why the `<day>*.md` glob
      tolerance (still present, still correct) is not the same thing as
      unioning across the two directories. Do NOT re-introduce the OR as a
      "safe superset" — that reasoning is exactly what this fix retires.
"""

from __future__ import annotations

import glob
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time as _dtime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from coordinator_core._agent_klabauter_root import _machine_local_get
from coordinator_core.daily_day import local_day as _coordinator_local_day
from coordinator_core.engine_root import coordinator_engine_root_env
from coordinator_core.win_portability import no_console_creationflags, same_path


_CREATIONFLAGS = no_console_creationflags()

_GIT_TIMEOUT = 20

_CLAUDE_HOME_ENV = "CLAUDE_HOME"

# The stdout row contract; consumers read these four columns by index.
TSV_COLUMNS = ("date", "commit_count", "baseline_sha", "tip_sha")

DEFAULT_LOOKBACK = 14

# Hard floor for `GapScan.older_gaps`, in days before today: bounds the extended
# `git log` range when no covered day exists before the window.
OLDER_GAPS_CEILING_DAYS = 90

# stderr line prefix `main()` writes for `older_gaps`; consumers parse by this constant.
OLDER_GAPS_PREFIX = "older-gaps:"

# stderr line prefix `main()` writes per thin covered day: `thin-summary: <day>: <reason>`.
THIN_SUMMARY_PREFIX = "thin-summary:"


@dataclass(frozen=True)
class GapRow:
    """One uncovered day: `TSV_COLUMNS` in order."""

    date: str
    commit_count: int
    baseline_sha: str
    tip_sha: str

    def tsv(self) -> str:
        return "\t".join((self.date, str(self.commit_count), self.baseline_sha, self.tip_sha))


@dataclass(frozen=True)
class GapScan:
    """Scan result. `older_gaps` holds uncovered days before the lookback window;
    `thin` maps each covered day reported as a row because its summary fails the
    A0 content-gap predicate to the reason."""

    rows: List[GapRow] = field(default_factory=list)
    older_gaps: List[str] = field(default_factory=list)
    thin: Dict[str, str] = field(default_factory=dict)


def gap_summary_lines(rows: List[GapRow], cap: int = 12) -> List[str]:
    """One `YYYY-MM-DD  N commits` line per row, at most `cap`, then `+K more`."""
    lines = [f"{r.date}  {r.commit_count} commits" for r in rows[:cap]]
    if len(rows) > cap:
        lines.append(f"+{len(rows) - cap} more")
    return lines

# ---------------------------------------------------------------------------
# git subprocess helpers
# ---------------------------------------------------------------------------


def _run_git(args: List[str], cwd: Optional[str] = None) -> Optional["subprocess.CompletedProcess[str]"]:
    """Run a git subcommand with a bounded timeout and a closed stdin.

    Every call in this module loops over externally-authored repo state (refs,
    commit history spanning an arbitrary lookback window) — per the porter
    addendum's P1 unbounded-hang rule, EVERY subprocess.run here carries both
    `timeout=` and `stdin=subprocess.DEVNULL`.
    """
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT,
            stdin=subprocess.DEVNULL,
            **_CREATIONFLAGS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git_stdout(args: List[str], cwd: Optional[str] = None) -> str:
    """Run git and return stripped stdout, or "" on any failure (mirrors `... || true`)."""
    result = _run_git(args, cwd=cwd)
    if result is None or result.returncode != 0:
        return ""
    return result.stdout.strip()


def _git_lines(args: List[str], cwd: Optional[str] = None) -> List[str]:
    """Run git and return non-empty stdout lines, or [] on any failure."""
    result = _run_git(args, cwd=cwd)
    if result is None or result.returncode != 0:
        return []
    return [ln for ln in result.stdout.splitlines() if ln]


# ---------------------------------------------------------------------------
# state-root seam (self-contained Rule-5 mirror — see negative-spec above)
# ---------------------------------------------------------------------------


def _claude_home() -> str:
    override = os.environ.get(_CLAUDE_HOME_ENV)
    if override:
        return override
    return os.path.join(os.path.expanduser("~"), ".claude")


def _agent_klabauter_root() -> Optional[str]:
    override = (coordinator_engine_root_env(__name__) or "").strip()
    if override:
        return override
    return _machine_local_get("repos.agent_klabauter")


def _same_path(a: str, b: str) -> bool:
    """Thin alias onto ``coordinator_core.win_portability.same_path`` -- the
    consolidated primitive (state/sizings/2026-08-07-path-equality-
    consolidates-onto-one-prim.yaml). Promoted from realpath-only to
    samefile-then-fallback semantics: broader (junction-aware) equality is
    correct here since this call site only checks "is git_root the meta-repo
    home", where a junction-aliased home must compare equal."""
    return same_path(a, b)


def _git_root_of_cwd() -> Optional[str]:
    out = _git_stdout(["rev-parse", "--show-toplevel"])
    return out or None


def _resolve_state_root_seam() -> Optional[str]:
    """Mirror `coordinator_state_root` Rule 5 (bare call, no --central/--subject/
    --artifact) — meta-repo cwd routes to the engine root/state; sibling-repo cwd uses
    <git-root>/state. Always resolves from the actual process cwd, never from any
    COORDINATOR_ROOT override (see module negative-spec)."""
    git_root = _git_root_of_cwd()
    if not git_root:
        return None
    if _same_path(git_root, _claude_home()):
        agent_klabauter_root = _agent_klabauter_root()
        if agent_klabauter_root is None:
            return None
        return os.path.join(agent_klabauter_root, "state")
    return os.path.join(git_root, "state")


# ---------------------------------------------------------------------------
# date arithmetic
# ---------------------------------------------------------------------------


def _date_minus(d: str, n: int) -> str:
    """Return YYYY-MM-DD n days before d, or "" if d is unparseable."""
    try:
        return (date.fromisoformat(d) - timedelta(days=n)).isoformat()
    except ValueError:
        return ""


# ---------------------------------------------------------------------------
# per-day coverage predicate
# ---------------------------------------------------------------------------


def _dir_has_day_file(directory: str, day: str) -> bool:
    """True iff a file matching `<day>*.md` exists in `directory`.

    The `<day>*.md` glob is the ONLY tolerance this predicate carries — it
    absorbs the DEC-1 (2026-07-19) filename-shape transition (post-de-machining
    `<day>.md` vs legacy per-machine `<day>-<machine>.md`), both of which name
    the SAME artifact type in the SAME directory. It is not a stand-in for
    checking a different directory.
    """
    return bool(glob.glob(os.path.join(directory, f"{day}*.md")))


# Content marker `backfill_gaps()` stamps into a synthesized changelog stub's
# heading (`coordinator_core.ops.changelog_ops._compose_backfill_block`):
# `## {date} — {host} (synthesized backfill)`. A content marker, not a
# filename convention, on purpose — a rename or archive-sweep of the file
# does not silently strip it (2026-08-11 fix, see
# cross-repo/inbox/2026-08-11-example-retrieval-repo-em-backfill-changelog-cli-three-
# defects.md item 3).
_SYNTHESIZED_BACKFILL_MARKER = "(synthesized backfill)"


def _is_synthesized_backfill_stub(path: str) -> bool:
    """True iff the changelog block at `path` is a `backfill_gaps()`-synthesized
    raw-`git log` stub rather than human-curated narrative.

    Read failures (permissions, encoding) are treated as "not a stub" — fail
    toward reporting the day as covered-by-a-real-file is the wrong direction
    here, but an unreadable file is already a distinct, louder problem than
    this predicate exists to catch; it must not silently swallow a read error
    as a false negative on the day being uncovered.
    """
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _SYNTHESIZED_BACKFILL_MARKER in text


def _has_changelog_block(root: str, state_root: Optional[str], day: str) -> bool:
    """True iff a week-changelog block exists for `day`, live OR archived.

    A changelog block does not stay in `state/week-changelog/` — the weekly
    ceremony sweeps the closed week into `archive/week-changelogs/<week-start>/`
    and leaves only the CURRENT week live. Both locations hold the SAME artifact
    type; the union here is a live-vs-archived LOCATION tolerance, exactly like
    `_dir_has_day_file`'s filename-shape tolerance, and is categorically NOT the
    cross-artifact-type OR that `_day_covered` retires. Consulting only the live
    directory would flag every day older than the current week as an
    unrecoverable gap forever (measured 2026-08-06: 11 of 11 days in a 14-day
    lookback, every one of them fully recorded).

    Archived blocks resolve under `root`, so they are consulted even when
    `state_root` is unresolvable — an existing archived block is positive
    evidence of coverage, and suppressing it would manufacture a gap rather than
    fail safe.

    A matched `<day>*.md` whose content carries the `_SYNTHESIZED_BACKFILL_MARKER`
    (`backfill_gaps()`'s raw-`git log` stub, stamped "synthesized — daily
    ceremony skipped, no human-curated narrative") is NOT positive evidence of
    coverage — its own heading says a human never wrote it. Existence alone
    used to satisfy this predicate (2026-08-11 fix, see cross-repo/inbox/
    2026-08-11-example-retrieval-repo-em-backfill-changelog-cli-three-defects.md item 3);
    that let the synthesized stub permanently occupy the slot the curated
    block was meant to fill, with nothing reporting the substitution. A
    matched synthesized stub is logged to stderr (loud, not silent) and the
    day is still treated as needing the changelog half — same failure shape
    `_day_covered`'s own docstring already names for the retired OR predicate:
    a coverage check reading an artifact's existence as its adequacy. That
    class is now closed for synthesized stubs too, not just for the
    cross-artifact-type OR.
    """
    candidates: List[str] = []
    if state_root:
        candidates.extend(glob.glob(os.path.join(state_root, "week-changelog", f"{day}*.md")))
    archive_root = os.path.join(root, "archive", "week-changelogs")
    candidates.extend(glob.glob(os.path.join(archive_root, "*", f"{day}*.md")))

    # A stub is closed by a machine-named daily summary (`<day>-*.md`): the
    # ceremony ran for that day, only the curated block never replaced the stub.
    stub_closed = bool(
        glob.glob(os.path.join(root, "archive", "daily-summaries", f"{day}-*.md"))
    )
    covered = False
    for path in candidates:
        if _is_synthesized_backfill_stub(path):
            if stub_closed:
                covered = True
                continue
            print(
                f"workday_complete_backfill_scan: {day}: {path} is a synthesized "
                f"backfill stub (no human-curated narrative) — NOT counted as "
                f"changelog coverage for this day; missing: curated changelog "
                f"block state/week-changelog/{day}*.md",
                file=sys.stderr,
            )
            continue
        covered = True
    return covered


def _day_covered(root: str, state_root: Optional[str], day: str) -> bool:
    """AND coverage predicate (2026-08-06 fix, replacing the 2026-07-19 DEC-1 OR):
    a day is "covered" only when BOTH a changelog block (live in
    `state/week-changelog/` or swept into `archive/week-changelogs/<week>/`, see
    `_has_changelog_block`) AND a daily-summary record
    (`archive/daily-summaries/`) exist for it, each tolerant of the `<day>*.md`
    filename-shape transition (see `_dir_has_day_file`).

    Why the prior OR was wrong: `state/week-changelog/` and
    `archive/daily-summaries/` are two DIFFERENT artifact types (a per-day
    narrative block vs. a per-day analyst summary), not two filename shapes of
    the same artifact — DEC-1's tolerance was meant for the latter (see
    `_dir_has_day_file`) and got over-applied to the former. Unioning across
    them let either artifact alone mask the other's absence: (1) a
    week-changelog block whose own `Links:` line named a
    `archive/daily-summaries/<day>-<machine>.md` file that was never written
    (dangling-link blindness — the OR saw the changelog block and called the
    day covered without the linked summary ever existing); (2) writing the
    daily summary before Step 6 Phase B ran flipped the archive/ side of the OR
    true, so `workday-complete-close backfill-dispatch-rows` silently no-opped
    and the changelog block never landed, making Step 6 -> Step 6b ordering
    load-bearing for a reason nobody could see. Both are the same root bug: OR
    across artifact types papers over exactly the gap this scanner exists to
    catch. See the 2026-08-06 incident writeup this fix responds to.

    Same shape, second instance (2026-08-11): `_has_changelog_block` itself
    used to read a `<day>*.md` file's mere EXISTENCE as changelog coverage,
    which let a `backfill_gaps()`-synthesized raw-`git log` stub — content, no
    human narrative — silently satisfy the changelog half forever. Closed by
    having `_has_changelog_block` read the stub's own content marker rather
    than trust the glob match; see its docstring.

    Legitimately summary-less days (Step 7's `skip_no_new_work` disposition —
    see `coordinator_core/workday_complete/brief.py` `jp_step4b_analyst_dispatch`)
    are NOT a false-positive risk under AND: that disposition requires zero new
    commits for the day, and `main` only emits a row through
    `_scan_full_day_union` — a day with zero commits in the full-day union ref
    span never gets a row appended regardless of what this predicate returns
    (see `_scan_full_day_union`'s early `if not entries: return`). The AND
    tightening only bites on days that DID have commits, which is exactly the
    class Step 7 does not skip.

    `state_root` unresolvable (`None`, see `_resolve_state_root_seam`): treated
    as "the LIVE changelog directory cannot be consulted" rather than "changelog
    side skipped" — a day with real commits, no archived block, and an
    unresolvable state_root is reported as a gap, never silently swallowed.
    Under-reporting a gap is the failure mode this fix exists to close;
    over-reporting one when the seam itself is broken is the safe direction.
    """
    summary_dir = os.path.join(root, "archive", "daily-summaries")
    return _has_changelog_block(root, state_root, day) and _dir_has_day_file(summary_dir, day)


# ---------------------------------------------------------------------------
# full-day union commit-window collection (AC3/DEC-3)
# ---------------------------------------------------------------------------


def _window_args(prev_day: str, day: str) -> List[str]:
    """Return the `--after`/`--before` args bounding `(prev_day 23:59:59, day
    23:59:59]` for `day`. Bare offset-less date-times — see module negative-spec
    for the accepted host-local-TZ oracle-fidelity quirk this implies."""
    return ["--after", f"{prev_day}T23:59:59", "--before", f"{day}T23:59:59"]


def _collect_union_refs(root: str) -> List[str]:
    """Enumerate the full-day union ref set (AC3/DEC-3): local `work/*/*` heads +
    `origin/work/*/*` remotes + `main` (local + origin) via a single
    `for-each-ref` sweep, PLUS the literal checked-out `HEAD` ref. HEAD is
    included IN THE UNION (not a separate fallback path) so the no-work-refs /
    checked-out-non-work-branch case preserves reach WITHOUT `git log --all`
    (ANTI-SCOPE forbids `--all`). The `<owner>/*/*` patterns (this box's
    `compute_owner()`) ride in the same call, beside the legacy `work/` ones."""
    from coordinator_core.machine_resolver import compute_owner

    owner = compute_owner()
    refs = _git_lines(
        [
            "-C",
            root,
            "for-each-ref",
            "--format=%(refname)",
            "refs/heads/work/*/*",
            "refs/remotes/origin/work/*/*",
            f"refs/heads/{owner}/*/*",
            f"refs/remotes/origin/{owner}/*/*",
            "refs/heads/main",
            "refs/remotes/origin/main",
        ]
    )
    refs.append("HEAD")
    return refs


def _tip_and_oldest(entries: List[Tuple[int, str]]) -> Tuple[Optional[str], Optional[str]]:
    """Mirror the bash sort|awk dedup-and-pick idiom: tip = sha of the
    highest-ct entry, oldest = sha of the lowest-ct entry (ties keep
    original/insertion order, matching a stable sort)."""
    if not entries:
        return None, None
    tip = max(entries, key=lambda e: e[0])[1]
    oldest = min(entries, key=lambda e: e[0])[1]
    return tip, oldest


def _rev_parse_parent(root: str, sha: str) -> str:
    """Parent of sha, or sha itself on failure (root-commit fallback)."""
    out = _git_stdout(["-C", root, "rev-parse", f"{sha}^"])
    return out or sha


def _scan_full_day_union(
    root: str,
    day: str,
    prev_day: str,
    out: List["GapRow"],
    refs: Optional[List[str]] = None,
) -> None:
    """Full-day union span (AC3/DEC-3): union of `git log --no-merges` across
    work/*/* ∪ main ∪ HEAD (local + origin), deduped by SHA. base = parent of
    the oldest commit, tip = newest, count = unique non-merge commit count.

    `count` and `base..tip` describe DIFFERENT COMMIT SETS: `count` is the size
    of a time-windowed union across many refs; `base..tip` is topological
    single-ref ancestry, so it drops commits on sibling branches and picks up
    ancestors of `tip` from outside the day window. Treat `base`/`tip` as an
    anchor pair (`workday-complete-close.py backfill-dispatch-rows` and
    `workday-complete-backfill-anchor.py run` read columns 0..3 only), never as
    a description of the union. The row is `TSV_COLUMNS`, four columns; no
    commit-list column is emitted.
    """
    if refs is None:
        refs = _collect_union_refs(root)
    if not refs:
        return
    lines = _git_lines(
        [
            "-C",
            root,
            "log",
            "--no-merges",
            "--format=%ct %H",
            *_window_args(prev_day, day),
            *refs,
        ]
    )
    if not lines:
        return

    seen: set = set()
    entries: List[Tuple[int, str]] = []
    for ln in lines:
        parts = ln.split(" ", 1)
        if len(parts) != 2:
            continue
        ts_str, sha = parts
        if sha in seen:
            continue
        seen.add(sha)
        try:
            ts = int(ts_str)
        except ValueError:
            # Malformed timestamp field in this log line -- drop just this entry,
            # not the whole day's union.
            continue
        entries.append((ts, sha))

    if not entries:
        return

    tip, oldest = _tip_and_oldest(entries)
    if tip is None or oldest is None:
        return
    base = _rev_parse_parent(root, oldest)
    out.append(GapRow(day, len(entries), base, tip))


# ---------------------------------------------------------------------------
# tip-alignment leg
# ---------------------------------------------------------------------------

_NO_ANCHOR_VALUES = frozenset({"", "none", "null"})


def _day_anchor_tokens(root: str, day: str) -> Dict[str, List[str]]:
    """Map daily summary paths to their recorded coverage anchors."""
    from coordinator_core.frontmatter.primitives import read_fm_field, split_frontmatter
    from coordinator_core.ops.changelog_ops import _recorded_anchor_sha

    found: Dict[str, List[str]] = {}
    pattern = os.path.join(root, "archive", "daily-summaries", f"{day}*.md")
    for path in sorted(glob.glob(pattern)):
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            found[path] = []
            continue
        tok = _recorded_anchor_sha(text)
        anchors = [tok] if tok and tok.lower() not in _NO_ANCHOR_VALUES else []
        frontmatter = split_frontmatter(text)
        refs = read_fm_field(frontmatter.fm_text, "covered_ref_tips") if frontmatter else None
        if refs and refs.startswith("[") and refs.endswith("]"):
            tips = [tip.strip() for tip in refs[1:-1].split(",")]
            if all(re.fullmatch(r"[A-Fa-f0-9]{40}|[A-Fa-f0-9]{64}", tip) for tip in tips):
                anchors.extend(tips)
        found[path] = anchors
    return found


def _commit_buckets(
    root: str, refs: List[str], first: str, last: str
) -> Dict[str, List[Tuple[int, str]]]:
    """`(ct, sha)` entries per host-local calendar day in `first..last` from ONE
    `git log`. A commit stamped exactly 23:59:59 belongs to both that day and the
    next, matching the inclusive `_window_args` bounds."""
    prev_first = _date_minus(first, 1)
    if not prev_first:
        return {}
    lines = _git_lines(
        [
            "-C",
            root,
            "log",
            "--no-merges",
            "--format=%ct %H",
            *_window_args(prev_first, last),
            *refs,
        ]
    )
    buckets: Dict[str, List[Tuple[int, str]]] = {}
    seen: Set[str] = set()
    for ln in lines:
        parts = ln.split(" ", 1)
        if len(parts) != 2 or parts[1] in seen:
            continue
        try:
            ts = int(parts[0])
            dt = datetime.fromtimestamp(ts)
        except (ValueError, OverflowError, OSError):
            continue
        seen.add(parts[1])
        owners = [dt.date().isoformat()]
        if dt.time() == _dtime(23, 59, 59):
            owners.append((dt.date() + timedelta(days=1)).isoformat())
        for owner in owners:
            if first <= owner <= last:
                buckets.setdefault(owner, []).append((ts, parts[1]))
    return buckets


def _parent_graph(root: str, refs: List[str], anchors: List[str], since_day: str) -> Dict[str, List[str]]:
    """Parent map from ONE `git rev-list --parents` over the union refs and the
    resolved anchors, bounded below by `since_day`."""
    graph: Dict[str, List[str]] = {}
    for ln in _git_lines(
        ["-C", root, "rev-list", "--parents", f"--since={since_day}T00:00:00", *refs, *anchors]
    ):
        fields = ln.split()
        if fields:
            graph[fields[0]] = fields[1:]
    return graph


def _day_summary_text(root: str, day: str) -> str:
    """Concatenated text of every `archive/daily-summaries/<day>*.md`."""
    parts: List[str] = []
    for path in sorted(glob.glob(os.path.join(root, "archive", "daily-summaries", f"{day}*.md"))):
        try:
            parts.append(Path(path).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return "\n".join(parts)


def _thin_summary_days(
    root: str,
    days: List[str],
    texts: Dict[str, str],
    buckets: Dict[str, List[Tuple[int, str]]],
    resolved: Dict[str, Optional[str]],
) -> Dict[str, str]:
    """Existence-covered days whose summary fails the A0 content-gap predicate
    (`changelog_ops._completion_gap_reason` / `_range_gap_reason`, the same guards
    `inject_anchor` runs), mapped to the reason. Commits per day come from the
    scan's one batched `git log`, cited tokens from the shared `resolved` map, and
    completion counts from one uncapped collection: no per-day spawn. An
    unresolvable completion count skips only the completion guard, with a WARN."""
    from coordinator_core.ops.changelog_ops import (
        _bullet_count,
        _completion_counts_for_dates,
        _completion_gap_reason,
        _range_gap_reason,
        _sha_like_tokens,
    )

    candidates = [d for d in days if buckets.get(d)]
    if not candidates:
        return {}
    counts: Optional[Dict[str, int]] = None
    try:
        counts = _completion_counts_for_dates(Path(root), candidates)
    except RuntimeError as exc:
        print(
            f"workday_complete_backfill_scan: WARN thin-summary completion guard skipped: {exc}",
            file=sys.stderr,
        )
    thin: Dict[str, str] = {}
    for day in candidates:
        text = texts.get(day, "")
        reason = (
            _completion_gap_reason(counts[day], _bullet_count(text)) if counts is not None else None
        )
        if reason is None:
            range_shas = {sha for _ts, sha in buckets[day]}
            cited = {resolved.get(t) for t in _sha_like_tokens(text)} & range_shas
            reason = _range_gap_reason(day, text, len(range_shas), len(cited))
        if reason is not None:
            thin[day] = reason
    return thin


def _tip_gap_days(
    root: str,
    covered_days: List[str],
    refs: List[str],
    buckets: Dict[str, List[Tuple[int, str]]],
    extra_tokens: Tuple[str, ...] = (),
    resolved_out: Optional[Dict[str, Optional[str]]] = None,
) -> Set[str]:
    """Days with reachable commits absent from every summary anchor's history.

    A day's commits can be spread across divergent refs. Reused summaries from
    multiple branches jointly cover them. The ancestry read is shared across days.
    `extra_tokens` ride the same one `cat-file` resolution; the full token map
    lands in `resolved_out` when given."""
    if not covered_days:
        return set()
    per_day = {day: _day_anchor_tokens(root, day) for day in covered_days}
    tokens = sorted(
        {t for files in per_day.values() for toks in files.values() for t in toks} | set(extra_tokens)
    )
    resolved: Dict[str, Optional[str]] = {}
    if tokens:
        from coordinator_core.ops.changelog_ops import _batch_resolve_commits

        resolved = _batch_resolve_commits(Path(root), tokens)
    if resolved_out is not None:
        resolved_out.update(resolved)
    day_anchors: Dict[str, Set[str]] = {}
    for day, files in per_day.items():
        shas = {resolved.get(t) for toks in files.values() for t in toks}
        day_anchors[day] = {s for s in shas if s}

    graph: Optional[Dict[str, List[str]]] = None
    closures: Dict[str, Set[str]] = {}

    def closure(start: str) -> Set[str]:
        cached = closures.get(start)
        if cached is not None:
            return cached
        seen_nodes: Set[str] = set()
        stack = [start]
        while stack:
            node = stack.pop()
            if node in seen_nodes:
                continue
            seen_nodes.add(node)
            stack.extend(graph.get(node, ()) if graph is not None else ())
        closures[start] = seen_nodes
        return seen_nodes

    gaps: Set[str] = set()
    for day in covered_days:
        commits = {sha for _, sha in buckets.get(day, [])}
        if not commits:
            continue
        anchors = day_anchors[day]
        if not anchors:
            print(
                f"workday_complete_backfill_scan: WARN {day}: no resolvable "
                f"covered_tip_sha in {sorted(per_day[day])} — tip alignment "
                f"unchecked, day treated as covered",
                file=sys.stderr,
            )
            continue
        missing = commits - anchors
        if not missing:
            continue
        if graph is None:
            floor = _date_minus(min(covered_days), 2)
            all_anchors = sorted({a for s in day_anchors.values() for a in s})
            graph = _parent_graph(root, refs, all_anchors, floor or min(covered_days))
            if not graph:
                print("workday_complete_backfill_scan: WARN commit ancestry unavailable", file=sys.stderr)
        if not graph:
            continue
        for anchor in anchors:
            missing.difference_update(closure(anchor))
            if not missing:
                break
        if missing:
            gaps.add(day)
    return gaps


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(
    argv: List[str],
) -> Tuple[Optional[int], Optional[str], Optional[str], Optional[str]]:
    """Returns (lookback, today_override, repo_root, error_message). error_message
    set means usage error (exit 1).

    `--repo-root` (2026-08-29): this op is the PRODUCER of the Step 3.5 gap-row
    TSV that both the Phase-A0 anchor and the Phase-B dispatcher consume, and
    both of those receive their root explicitly. Without this flag the producer
    alone resolved its root from the process cwd, so under in-process directive
    dispatch it scanned whatever tree the ceremony happened to stand in and
    silently mis-drove both writers. `COORDINATOR_ROOT` is not the answer: its
    own warning names it TEST-ONLY."""
    lookback = DEFAULT_LOOKBACK
    today_override = None
    repo_root = None
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--lookback":
            if i + 1 >= len(argv):
                return None, None, None, "--lookback needs a value"
            raw = argv[i + 1]
            # Bash oracle: [[ "$LOOKBACK" =~ ^[0-9]+$ ]] — unsigned decimal digits
            # only; "-5"/"+5"/"3.5" are all rejected. Regex-gate BEFORE int() so a
            # leading '+' (which int() would silently accept) is faithfully rejected.
            if not re.match(r"^[0-9]+$", raw):
                return None, None, None, f"--lookback must be a positive integer (got '{raw}')"
            lookback = int(raw)
            i += 2
        elif arg == "--today":
            if i + 1 >= len(argv):
                return None, None, None, "--today needs a value"
            raw = argv[i + 1]
            # --- Tier 2 (behaviour change -- PM sign-off required) ---
            # A malformed --today silently degraded the scan into a no-op: every
            # `_date_minus` call on an unparseable base date returns "" (see
            # `_date_minus` docstring), which makes the main loop's `if not day:
            # continue` skip EVERY iteration -- the tool exits 0 having scanned
            # zero days, reporting "no backfill gaps found" when it never looked.
            # Regex-gate at parse time (mirrors the --lookback idiom above) so
            # malformed input is a usage error, not a silent empty scan.
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw):
                return None, None, None, f"--today must be YYYY-MM-DD (got '{raw}')"
            try:
                date.fromisoformat(raw)
            except ValueError:
                return None, None, None, f"--today must be a valid YYYY-MM-DD date (got '{raw}')"
            today_override = raw
            # --- end Tier 2 ---
            i += 2
        elif arg == "--repo-root":
            if i + 1 >= len(argv):
                return None, None, None, "--repo-root needs a value"
            repo_root = argv[i + 1]
            if not os.path.isdir(repo_root):
                return None, None, None, f"--repo-root is not a directory: '{repo_root}'"
            i += 2
        elif arg.startswith("-"):
            return None, None, None, f"Unknown option: {arg}"
        else:
            return None, None, None, f"Unexpected argument: {arg}"
    if lookback < 1:
        return None, None, None, f"--lookback must be a positive integer (got '{lookback}')"
    return lookback, today_override, repo_root, None


_USAGE = (
    "usage: workday-complete-backfill-scan [--lookback DAYS] [--today YYYY-MM-DD] "
    "[--repo-root DIR]\n"
    "Emits <day>\\t<commits>\\t<baseline_sha>\\t<tip_sha> per past day with commits "
    "but no daily summary; empty output = no gaps. --lookback defaults to 14."
)


def main(argv: List[str]) -> int:
    if "-h" in argv or "--help" in argv:
        print(_USAGE)
        return 0
    lookback, today_override, repo_root_arg, err = _parse_args(argv)
    if err is not None:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    assert lookback is not None

    coordinator_root = os.environ.get("COORDINATOR_ROOT", "").strip()
    warn_suppress = os.environ.get("COORDINATOR_ROOT_WARN_SUPPRESS", "") == "1"

    cwd_top = _git_root_of_cwd()
    if cwd_top:
        try:
            cwd_top = os.path.realpath(cwd_top)
        except OSError:
            # Same fallback as cr_real below: keep the unresolved path rather than fail.
            pass

    if coordinator_root and not warn_suppress and cwd_top:
        try:
            cr_real = os.path.realpath(coordinator_root)
        except OSError:
            cr_real = coordinator_root
        if os.path.normcase(cr_real) != os.path.normcase(cwd_top):
            print(
                f"WARNING: COORDINATOR_ROOT='{coordinator_root}' differs from the cwd "
                f"git toplevel '{cwd_top}'. COORDINATOR_ROOT is a TEST-ONLY override; "
                "continuing with it as the repo root for this run. If this is a live "
                "ceremony on a consumer project, unset COORDINATOR_ROOT and re-run "
                "(COORDINATOR_ROOT_WARN_SUPPRESS=1 silences this in tests).",
                file=sys.stderr,
            )

    # An explicit --repo-root outranks both: it is the only one of the three
    # that is a CONTRACT rather than an ambient fact about where the process
    # happens to stand (COORDINATOR_ROOT's own warning above names itself
    # TEST-ONLY, and cwd is what in-process directive dispatch gets wrong).
    root = repo_root_arg or coordinator_root or cwd_top
    if not root:
        print(
            "ERROR: no repo root — pass --repo-root, or run from inside a git repo",
            file=sys.stderr,
        )
        return 1

    if repo_root_arg:
        # Mirrors `_resolve_state_root_seam` exactly, resolved from the given
        # root instead of the cwd: a meta-repo root routes to agent-klabauter's state,
        # anything else to <root>/state. Not a bare join — that would send a
        # `~/.claude` root to a state dir that does not exist.
        state_root: Optional[str] = (
            (os.path.join(_agent_klabauter_root(), "state") if _agent_klabauter_root() else None)
            if _same_path(root, _claude_home())
            else os.path.join(root, "state")
        )
    elif coordinator_root:
        state_root = os.path.join(root, "state")
    else:
        state_root = _resolve_state_root_seam()

    result = _scan(root, state_root, lookback, today_override)
    for row in result.rows:
        print(row.tsv())
    for thin_day, thin_reason in result.thin.items():
        print(f"{THIN_SUMMARY_PREFIX} {thin_day}: {thin_reason}", file=sys.stderr)
    if result.older_gaps:
        print(
            f"{OLDER_GAPS_PREFIX} {len(result.older_gaps)} day(s), "
            f"{result.older_gaps[0]}..{result.older_gaps[-1]}",
            file=sys.stderr,
        )
    return 0


def scan(repo_root: str, lookback: int = DEFAULT_LOOKBACK, today: Optional[str] = None) -> GapScan:
    """Read-only library entry: the rows `main()` prints for `repo_root`, plus
    `older_gaps`. State root resolves as `main()` does for `--repo-root`."""
    state_root: Optional[str] = (
        (os.path.join(_agent_klabauter_root(), "state") if _agent_klabauter_root() else None)
        if _same_path(repo_root, _claude_home())
        else os.path.join(repo_root, "state")
    )
    return _scan(repo_root, state_root, lookback, today)


def _scan(root: str, state_root: Optional[str], lookback: int, today_override: Optional[str]) -> GapScan:
    today = today_override or _coordinator_local_day()

    out: List[GapRow] = []

    days: List[Tuple[str, str]] = []
    i = lookback
    while i >= 1:
        day = _date_minus(today, i)
        i -= 1
        if not day:
            continue
        prev_day = _date_minus(day, 1)
        if not prev_day:
            continue
        days.append((day, prev_day))

    covered = [d for d, _p in days if _day_covered(root, state_root, d)]
    covered_set = set(covered)
    refs = _collect_union_refs(root) if days else []
    buckets: Dict[str, List[Tuple[int, str]]] = {}
    older_first = _date_minus(today, OLDER_GAPS_CEILING_DAYS)
    if days:
        window_first, window_last = days[0][0], days[-1][0]
        # The extended range rides the one `git log` the tip leg already makes.
        low = older_first if older_first and older_first < window_first else window_first
        buckets = _commit_buckets(root, refs, low, window_last)
    texts = {day: _day_summary_text(root, day) for day in covered}
    resolved: Dict[str, Optional[str]] = {}
    content_tokens: Set[str] = set()
    if covered:
        from coordinator_core.ops.changelog_ops import _sha_like_tokens

        content_tokens = {t for text in texts.values() for t in _sha_like_tokens(text)}
    gap_days = (
        _tip_gap_days(root, covered, refs, buckets, tuple(sorted(content_tokens)), resolved)
        if covered
        else set()
    )
    thin = _thin_summary_days(
        root, [d for d in covered if d not in gap_days], texts, buckets, resolved
    )
    for day, prev_day in days:
        if day in covered_set and day not in gap_days and day not in thin:
            continue
        _scan_full_day_union(root, day, prev_day, out, refs)

    older: List[str] = []
    if days and older_first:
        window_first = days[0][0]
        day = _date_minus(window_first, 1)
        while day and day >= older_first:
            if _day_covered(root, state_root, day):
                break
            if day in buckets:
                older.append(day)
            day = _date_minus(day, 1)
        older.reverse()
    emitted = {row.date for row in out}
    return GapScan(
        rows=out, older_gaps=older, thin={d: r for d, r in thin.items() if d in emitted}
    )


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
