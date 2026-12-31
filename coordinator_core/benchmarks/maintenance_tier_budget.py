"""Benchmark harness measuring `git maintenance run` cost against a churned
scratch repo, to size the maintenance-tier time budget against real object
and ref volume rather than a freshly-initialized empty repo.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import shutil
import time
from pathlib import Path
from typing import Iterator, Optional

from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise
from coordinator_core.git.run import run_git
from coordinator_core.temp_layout import managed_tempdir

_REPO_ROOT = Path(__file__).resolve().parents[2]


def scratch_root() -> Path:
    """Falsifier scratch dir under the per-repo managed Temp root, resolved per call."""
    return managed_tempdir(_REPO_ROOT) / "coordinator-falsifier"


def __getattr__(name: str) -> Path:
    if name == "SCRATCH_ROOT":
        return scratch_root()
    raise AttributeError(name)

_TIER_BUDGET_SAMPLES = 3
_TIER_BUDGET_CHURN = 200


def _apply_coordinator_registration(repo: Path) -> None:
    from coordinator_core.install import git_perf_config
    from coordinator_core.ops import configure_git

    cwd = os.getcwd()
    try:
        os.chdir(str(repo))
        configure_git.main([])
    finally:
        os.chdir(cwd)
    git_perf_config.apply(repo)


def _churn(repo: Path, commits: int) -> None:
    """Give a repo real work to maintain. A tier measured against a tidy repo
    reproduces the optimistic condition the original spike measured under and
    reads green whatever the code does.

    One `git fast-import` spawn, not an `add`/`commit` pair per iteration
    (2N -> 1). The commits are real commit objects reachable from the branch,
    each with its own tree and message; `git maintenance run` reads object and
    ref state, never how the objects were produced.

    Negative-spec, both learned the hard way:

    - `from` is emitted on the FIRST commit only, and must name the resolved
      PRE-IMPORT tip SHA-1. The ref NAME is rejected ("can't create a branch
      from itself") because the stream has not updated it yet, and omitting
      `from` starts a parentless ROOT commit that discards the seed.
    - The `\\n` after each `data <count>` block is fast-import's boundary
      marker and is not counted in `<count>` -- so a body that already ends in
      a newline does not gain a second one in the blob.
    """
    branch = run_git(["symbolic-ref", "--short", "HEAD"], cwd=str(repo)).stdout.strip()
    if not branch:
        raise RuntimeError(
            "maintenance_tier_budget._churn: %s is on a detached HEAD; "
            "cannot resolve a branch ref to fast-import commits onto" % repo
        )
    ref = "refs/heads/%s" % branch
    tip = run_git(["rev-parse", "HEAD"], cwd=str(repo)).stdout.strip()
    base_ts = int(time.time())
    parts: list = []
    for i in range(commits):
        content = ("line %d\n" % i).encode("utf-8")
        message = ("churn %d" % i).encode("utf-8")
        parts.append(("commit %s\n" % ref).encode("utf-8"))
        parts.append(
            ("committer f <f@example.com> %d +0000\n" % (base_ts + i)).encode("utf-8")
        )
        parts.append(b"data %d\n" % len(message))
        parts.append(message + b"\n")
        if i == 0 and tip:
            parts.append(("from %s\n" % tip).encode("utf-8"))
        parts.append(b"M 100644 inline churn.txt\n")
        parts.append(b"data %d\n" % len(content))
        parts.append(content + b"\n")
    run_git(["fast-import", "--quiet"], cwd=str(repo), input=b"".join(parts))


def add_small_packs_and_loose(repo: Path, packs: int, loose_commits: int) -> str:
    """Give `repo` the daily tier's real input: `packs` one-blob packs (the shape
    a pack-per-commit store accumulates), `loose_commits` reachable loose
    commits, and one unreachable loose blob. Returns the unreachable blob's sha.
    """
    # One fast-import; each `checkpoint` closes the open pack, so every blob lands in its own.
    stream = []
    for i in range(packs):
        blob = b"small pack %d\n" % i
        stream.append(b"blob\ndata %d\n" % len(blob) + blob + b"\ncheckpoint\n")
    if stream:
        run_git(
            ["-c", "fastimport.unpackLimit=0", "fast-import", "--quiet"], cwd=str(repo), input=b"".join(stream)
        )
    for i in range(loose_commits):
        run_git(
            ["-c", "user.email=f@example.com", "-c", "user.name=f",
             "commit", "-q", "--allow-empty", "-m", "loose %d" % i],
            cwd=str(repo),
        )
    return run_git(
        ["hash-object", "-w", "--stdin"], cwd=str(repo), input=b"unreachable\n"
    ).stdout.strip()


_DAILY_FIXTURE_PACKS = 60
_DAILY_FIXTURE_LOOSE = 20


def _make_throwaway_clone(work: Optional[Path] = None) -> Path:
    if work is None:
        work = mkdtemp_for_clone(_REPO_ROOT, prefix="falsifier-worktree-")
        atexit.register(shutil.rmtree, work, ignore_errors=True)
    run_git(["init", "-q"], cwd=str(work))
    (work / "seed.txt").write_text("seed\n", encoding="utf-8", newline="\n")
    run_git(["add", "seed.txt"], cwd=str(work))
    run_git(
        ["-c", "user.email=falsifier@example.com", "-c", "user.name=falsifier",
         "commit", "-q", "-m", "seed", "--", "seed.txt"],
        cwd=str(work),
    )
    return work


@contextlib.contextmanager
def _throwaway_clone() -> Iterator[Path]:
    """A `_make_throwaway_clone` repo removed on exit: a sample left behind fails the pytest session that ran it."""
    work = mkdtemp_for_clone(_REPO_ROOT, prefix="falsifier-worktree-")
    try:
        yield _make_throwaway_clone(work)
    finally:
        rmtree_or_raise(work, label="falsifier-worktree")


def check_maintenance_tier_budget(repo: Path):
    """Every maintenance tier runs under the 500ms process-time brightline.

    Measures the real tier argv vectors the ceremony op ships, against a repo
    carrying INDUCED CHURN -- a tier measured against a repo with nothing to do
    reproduces the same optimistic condition the spike measured under, and
    would read green whatever the code did.

    PROCESS TIME AND SPAWN COUNT, NEVER WALL CLOCK: wall clock on this box
    measures the ~50 peer sessions' load, not our cost.

    <!-- Review: coordinator:code-reviewer (a75785618af408dd8) -- two P1s on
    this conjunct, both applied:

    (1) leg ORDER. `run_tier` runs `git prune --expire=...` BEFORE the
    maintenance-run leg. This was load-bearing when the weekly tier was
    `--schedule=weekly`, which included `loose-objects` -- that task PACKS
    loose objects (unreachable ones included) and `prune` only removes LOOSE
    ones, so a prune sequenced after it reaped nothing and exited 0. The
    weekly tier has since been killed and rebuilt as `--task=pack-refs`,
    which packs nothing, so the order no longer matters WITHIN the tier. It
    is still built from `run_tier`'s own order rather than restated, because
    the daily tier does still run `loose-objects` and defeats the prune the
    same way across tiers (state/bug-backlog/2026-08-30-the-daily-tier-packs-
    unreachable-objects-309a82437447.yaml). The
    legs below are now built directly from `gm._TIER_ARGV`/`gm._PRUNE_EXPIRE`
    in `run_tier`'s own prune-then-maintenance-run order for "weekly", rather
    than restating a hand-picked order that had drifted from it.

    (2) k=3 AVERAGING OF A NON-IDEMPOTENT COMMAND. `git maintenance run` (and
    `git prune`) do real work on their first invocation against churned state
    and near-nothing on repeats once the repo is already tidy --
    `batched_process_time_ms`'s k-repeat-and-divide model assumes uniform
    per-invocation cost, which averaging 1 real run with k-1 cheap no-op
    reruns violates, systematically UNDERSTATING true first-run cost. Fixed
    by measuring each leg with k=1: every argv below runs exactly once against
    this repo's current state, so there is no repeat to be a no-op against --
    the sample IS the first (and only) invocation. This trades the k=20
    default's sub-tick averaging resolution (~0.78ms) for Windows tick
    quantisation (~15.6ms) on a single sample; accepted because honesty about
    non-idempotent first-run cost matters more here than sub-tick precision,
    and margin to the 500ms bar was measured at 31-218ms in the prior spike --
    comfortably clear of one tick's slop. `sample["rc"]` is also now asserted
    per leg (separate finding): a leg whose command errored immediately would
    otherwise read as a cheap PASS with no correctness check. -->

    <!-- Second measurement pass, after the k=1 fix above proved necessary but
    not sufficient. Two further defects, both applied:

    (2a) THE TIERS SHARED ONE REPO, IN ORDER. hourly, then daily, then weekly,
    against the same worktree -- so the weekly leg was measured against a repo
    the two cheaper tiers had already partly tidied. That is the same
    non-idempotence error as (2) above, displaced from repeats onto tiers, and
    it understates in the same direction. Each tier now provisions its own
    freshly-churned repo per sample, which is also why this conjunct ignores
    the `repo` it is handed: by the time it runs, that worktree has been
    registered and had garbage planted in it by the sibling conjuncts.

    (2b) ONE SAMPLE IS NOT A MEASUREMENT ON WINDOWS. k=1 trades repeat-averaging
    away for ~15.6ms tick quantisation, and a single quantised sample is noise
    -- an independent k=1 run recorded a full `--schedule=weekly` maintenance
    run at 0.0ms, i.e. zero ticks. Amortisation has to come from somewhere;
    with repeats ruled out by non-idempotence it comes from N INDEPENDENT COLD
    samples, each against its own fresh repo, averaged. The mean over N is what
    is compared to the bar; the max is reported beside it so a fat tail is
    visible rather than averaged away. N=3 keeps this instrument runnable in a
    few minutes; raise `_TIER_BUDGET_SAMPLES` for a higher-N run rather than
    standing up a second file -- a retired standalone probe at N=12 once read
    hourly=41.7ms, daily=16.9ms, weekly=222.7ms (max 265.6ms), all under the
    bar, but it measured `--schedule=weekly`, a composition this module no
    longer ships, so that reading is retired, not authoritative. -->
    """
    try:
        from coordinator_core.benchmarks.process_time import batched_process_time_ms
        from coordinator_core.ops import git_maintenance as gm
    except ImportError as exc:
        return False, "maintenance-tier entrypoint not importable: %s" % exc

    def _legs_for(tier, target) -> list[list[str]]:
        out = []
        if tier == "daily":
            # The loose leg's enumeration; its pack-objects step takes stdin, which
            # the process-time harness cannot feed.
            out.append(
                ["git", "-C", str(target), "rev-list", "--objects", "--unpacked", "--all",
                 "--reflog", "--no-object-names"]
            )
        if tier == "weekly":
            out.append(["git", "-C", str(target), "prune", "--expire=%s" % gm._PRUNE_EXPIRE])
        out.append(["git", "-C", str(target), *gm._TIER_ARGV[tier]])
        if tier == "daily":
            out.append(["git", "-C", str(target), *gm._MIDX_WRITE_ARGV])
        return out

    worst = 0.0
    breaches = []
    parts = []
    rc_failures = []
    for tier in gm.TIERS:
        totals = []
        proc_counts = []
        for _ in range(_TIER_BUDGET_SAMPLES):
            total_ms = 0.0
            total_procs = 0.0
            with _throwaway_clone() as target:
                _apply_coordinator_registration(target)
                _churn(target, _TIER_BUDGET_CHURN)
                if tier == "daily":
                    add_small_packs_and_loose(target, _DAILY_FIXTURE_PACKS, _DAILY_FIXTURE_LOOSE)
                for cmd in _legs_for(tier, target):
                    sample = batched_process_time_ms(cmd, k=1, cwd=str(target))
                    if sample["rc"] != 0:
                        rc_failures.append("%s: %r rc=%d" % (tier, cmd, sample["rc"]))
                    total_ms += sample["process_time_ms"]
                    total_procs += sample["procs_per_call"]
            totals.append(total_ms)
            proc_counts.append(total_procs)
        mean_ms = sum(totals) / len(totals)
        parts.append(
            "%s=%.1fms mean of %d cold (max %.1f) /%.1f procs"
            % (tier, mean_ms, len(totals), max(totals), sum(proc_counts) / len(proc_counts))
        )
        worst = max(worst, mean_ms)
        if mean_ms >= 500:
            breaches.append(tier)

    ok = not breaches and not rc_failures
    detail = "%s (bar 500ms, worst %.1fms)" % ("; ".join(parts), worst)
    if breaches:
        detail += " -- OVER on: %s" % ", ".join(breaches)
    if rc_failures:
        detail += " -- NONZERO RC: %s" % "; ".join(rc_failures)
    return ok, detail
