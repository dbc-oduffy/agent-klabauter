#!/usr/bin/env python3
"""publish-test-parity.py -- pre-round check that the publish transform leaves tests green.

Applies the percolate content transform to test modules (read at a source ref), runs each
at source and transformed, and prints:
  DIVERGES <rel>::<test>     passes at source, fails transformed
  SOURCE-FAILS <rel>         the module already fails at source, so parity is unmeasured
  TOUCHED <rel>:<line>       a literal line the transform rewrites
  PARITY-SUMMARY ...         measured counts: modules, pass, source-fails, diverges, uncollected, deselected, unpublished
Exit codes: 0 clean; 1 when a DIVERGES line is printed (SOURCE-FAILS and TOUCHED are reported, never fatal);
2 on an operational error, or when more than a tenth of the source modules fail to collect (parity unmeasured;
stderr names the collection cause), or when `--budget-secs` expired before any module was judged; 3 partial verdict: `--budget-secs` (whole-run cap) expired before every
selected module ran, PARITY-SUMMARY carries `partial=yes` and stderr lists the modules not run (above 50, one per
line in `<round log stem>.not-judged.txt` beside the round log, which stderr names). Exit 3 is neither
a pass nor an operational error.
A module the target does not publish (decided from the target's clone and the source ref's publish rows, never a hand-written
list) runs at source only: SOURCE-FAILS when red, never DIVERGES, and counted in `unpublished=` of PARITY-SUMMARY.
A full selection (`--all`) under a budget judges the transform's own tests plus a stratified slice sized by the
budget, and exits 3.
Selection is the test modules the transform rewrites plus those importing a rewritten module (`--mirror` names the
clone the transform is applied against and does not widen it), narrowed to those whose own bytes, imported rewritten
module or applicable conftest changed since the source the mirror last published (its `_engine_source_head`, or its
`origin/candidate` tip when newer); the others are reported as not measured. An unreadable or non-ancestor base, or a
changed transform input, runs the full selection and prints why. `--all` selects every module the transform changes;
`--paths` names modules. Run on the candidate before a round, never inside one.
Stdout and stderr are also written to .coordinator-local/publish-rounds/<utc>-publish-test-parity.log, with one
`[timing] publish-test-parity: step:<stage>:` line per stage (wall, cpu, spawns, files, engine) on stderr.
"""

from __future__ import annotations

import argparse
import contextlib
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any, Iterator

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import lib  # noqa: E402,F401 -- bootstraps coordinator/bin/lib onto sys.path
from cc_invoke import ensure_engine_on_path  # noqa: E402

ensure_engine_on_path(__file__)

from coordinator_core.percolate import test_transform_parity as parity  # noqa: E402

LABEL = "publish-test-parity"


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--source-ref", default="HEAD", help="git ref the tests and code are read at (default HEAD)")
    p.add_argument("--target", default=parity.DEFAULT_TARGET, help="percolate target whose transform is applied")
    p.add_argument("--paths", nargs="+", metavar="REL", default=None,
                   help="repo-relative test modules (default: every test module the transform changes)")
    p.add_argument("--all", action="store_true", dest="all_modules",
                   help="every test module the transform changes, measured against the source bytes, not the published tree; "
                        "under a budget it judges the transform's own tests plus a stratified slice and exits 3")
    p.add_argument("--budget-secs", type=float, default=parity.DEFAULT_BUDGET_SECS,
                   help="one wall-clock cap on the whole run (default: %(default)s s); an overrun returns a partial "
                        "verdict (partial=yes, unrun modules on stderr or in a .not-judged.txt) and exits 3; a full selection "
                        "judges a slice sized by the budget")
    p.add_argument("--mirror", default=None,
                   help="published clone the transform is applied against; it no longer widens selection and, with --all too, "
                        "decides which modules the target publishes: one it lacks runs at source only, prints SOURCE-FAILS "
                        "when red, never DIVERGES, and is counted in unpublished= (default: the target's registered clone)")
    p.add_argument("--repo-root", default=str(_REPO_ROOT), help="repo to read tests from (default: this repo)")
    return p


def _phase_accounting() -> Any:
    """`bin/lib/phase_accounting`: stdlib-only, loaded on first use."""
    bin_lib = str(Path(__file__).resolve().parent / "lib")
    if bin_lib not in sys.path:
        sys.path.insert(0, bin_lib)
    import phase_accounting  # noqa: PLC0415

    return phase_accounting


class _StageClock:
    """Records each `run_parity` stage's wall, cpu and process-tree cost; `emit` prints one
    `[timing]` line per stage plus `step:total` on stderr, in the shape of percolate-round's `_emit_step_timing`."""

    def __init__(self, label: str) -> None:
        self.label = label
        self._pa = _phase_accounting()
        self._acct = self._pa.get_account()
        self._m0 = self._acct.mark()
        self._t0 = time.perf_counter()
        self._c0 = time.process_time()
        self._leg0 = parity.leg_cpu_seconds()
        self._spans: list[tuple[str, float, float, object, float]] = []

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        wall0, cpu0, mark, leg0 = time.perf_counter(), time.process_time(), self._acct.mark(), parity.leg_cpu_seconds()
        try:
            yield
        finally:
            self._spans.append((name, time.perf_counter() - wall0, time.process_time() - cpu0,
                                self._acct.cost_since(mark), parity.leg_cpu_seconds() - leg0))

    def emit(self, memo: str | None = None) -> None:
        total = self._acct.cost_since(self._m0)
        rows = list(self._spans)
        rows.append(("total", time.perf_counter() - self._t0, time.process_time() - self._c0, total,
                     parity.leg_cpu_seconds() - self._leg0))
        costs = self._pa.attach_engine([r[3] for r in rows], self._acct.session_id)
        for (name, wall, cpu, _, leg), cost in zip(rows, costs):
            extra = f" memo={memo}" if memo and name == "candidates" else ""
            # invariant: pytest legs run in their own capped job, outside this process's tree, so their CPU is reported apart as leg_cpu
            print(f"  [timing] {self.label}: step:{name}: wall={wall:.3f}s cpu={cpu:.3f}s {cost.fields()} "
                  f"leg_cpu={leg:.3f}s{extra}", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    repo = Path(args.repo_root).resolve()
    with _phase_accounting().tee_round_log(repo, LABEL) as log_path:
        return _run(args, repo, log_path)


NOT_JUDGED_LIST_LIMIT = 50


def _report_not_run(counts: Any, log_path: Path | None) -> None:
    """Name the modules not run on stderr; above `NOT_JUDGED_LIST_LIMIT` they go one per line to
    `<round log stem>.not-judged.txt` beside the log, and stderr carries the count and that path."""
    head = f"publish-test-parity: partial verdict, {len(counts.not_run)} of {counts.total} modules not run"
    if len(counts.not_run) > NOT_JUDGED_LIST_LIMIT and log_path is not None:
        listing = log_path.with_name(log_path.stem + ".not-judged.txt")
        try:
            listing.write_text("".join(f"{rel}\n" for rel in counts.not_run), encoding="utf-8")
        except OSError:
            pass
        else:
            print(f"{head}: listed in {listing}", file=sys.stderr)
            return
    print(f"{head}: {', '.join(counts.not_run)}", file=sys.stderr)


def _run(args: argparse.Namespace, repo: Path, log_path: Path | None = None) -> int:
    clock = _StageClock(LABEL)
    try:
        extra: dict = {"budget_secs": args.budget_secs}
        if args.all_modules:
            extra["published_repo"] = None
        elif args.mirror:
            extra["published_repo"] = Path(args.mirror)
        if args.mirror:
            extra["publish_clone"] = Path(args.mirror)
        run = parity.run_parity(source_ref=args.source_ref, target=args.target, repo=repo,
                                rels=args.paths, clock=clock.stage, **extra)
    except subprocess.TimeoutExpired as exc:
        # a non-pytest stall (git, tar); a pytest overrun is a partial verdict, never this branch
        print(f"publish-test-parity: a subprocess timed out ({exc.cmd}; budget {args.budget_secs}s); parity unmeasured; "
              "raise --budget-secs or narrow with --paths", file=sys.stderr)
        clock.emit()
        return 2
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"publish-test-parity: {exc}", file=sys.stderr)
        clock.emit()
        return 2
    findings, touched = run.findings, run.touched
    printed_details: set[str] = set()
    for f in findings:
        if f.kind == "source-fails":
            print(f"SOURCE-FAILS {f.rel}" + (" (absent at ref)" if f.nodeid.endswith("<absent-at-ref>") else ""))
            if f.detail not in printed_details:
                printed_details.add(f.detail)
                for line in f.detail.splitlines():
                    print(f"    {line}")
        elif f.kind == "flag":
            print(f"FLAG {f.nodeid} (deliberate_wall_clock: passes at source, failed transformed again on a lone re-run; not a divergence)")
        else:
            print(f"DIVERGES {f.nodeid}")
            if f.xf_detail and f.xf_detail not in printed_details:
                printed_details.add(f.xf_detail)
                for line in f.xf_detail.splitlines():
                    print(f"    {line}")
    for rel, lineno, _before, _after in touched:
        print(f"TOUCHED {rel}:{lineno}")
    counts = getattr(findings, "counts", None) or parity.ParityCounts()
    print(f"PARITY-SUMMARY modules={counts.total} pass={counts.passed} source-fails={counts.source_fails} "
          f"diverges={counts.diverges} uncollected={counts.uncollected} deselected={counts.deselected} "
          f"unpublished={counts.unpublished} partial={'yes' if counts.partial else 'no'}"
          + (f" flags={counts.flags}" if counts.flags else ""))
    for line in parity.scope_lines(run.scope):
        print(line)
    unmeasured = parity.unmeasured(counts)
    if unmeasured:
        print(f"publish-test-parity: parity unmeasured, {counts.uncollected} of {parity.measured_modules(counts)} source modules "
              f"failed to collect (collection cause: {counts.cause})", file=sys.stderr)
    if counts.partial:
        _report_not_run(counts, log_path)
    nothing = parity.nothing_judged(counts)
    if nothing:
        print(f"publish-test-parity: parity unmeasured, 0 of {counts.total} modules judged within the "
              f"{args.budget_secs:g}s budget; raise --budget-secs or narrow with --paths", file=sys.stderr)
    clock.emit(run.memo if run.memo != "n/a" else None)
    if unmeasured or nothing:
        return 2
    if parity.fails_check(findings):
        return 1
    return 3 if counts.partial else 0


if __name__ == "__main__":
    sys.exit(main())
