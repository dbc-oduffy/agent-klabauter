#!/usr/bin/env python3
"""publish-test-parity.py -- pre-round check that the publish transform leaves tests green.

Applies the percolate content transform to test modules (read at a source ref), runs each
at source and transformed, and prints:
  DIVERGES <rel>::<test>     passes at source, fails transformed
  SOURCE-FAILS <rel>         the module already fails at source, so parity is unmeasured
  TOUCHED <rel>:<line>       a literal line the transform rewrites
  PARITY-SUMMARY ...         measured counts: modules, pass, source-fails, diverges, uncollected
Exit 1 only when a DIVERGES line is printed; SOURCE-FAILS and TOUCHED are reported, never fatal.
Exit 2 on an operational error, or when more than a tenth of the source modules fail to collect
(parity unmeasured; stderr names the collection cause), or when a pytest side outlasts `--budget-secs`.
Selection is the delta since the target's published tree (`--mirror` names another clone); `--all` selects every
module the transform changes; `--paths` names modules. Run on the candidate before a round, never inside one.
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
                   help="every test module the transform changes, measured against the source bytes, not the published tree")
    p.add_argument("--budget-secs", type=float, default=parity.DEFAULT_BUDGET_SECS,
                   help="one wall-clock cap on both pytest sides together (default: %(default)s); an overrun exits 2")
    p.add_argument("--mirror", default=None,
                   help="published clone whose tree is the selection base (default: the target's registered clone)")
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
    with _phase_accounting().tee_round_log(repo, LABEL):
        return _run(args, repo)


def _run(args: argparse.Namespace, repo: Path) -> int:
    clock = _StageClock(LABEL)
    try:
        extra: dict = {"budget_secs": args.budget_secs}
        if args.all_modules:
            extra["published_repo"] = None
        elif args.mirror:
            extra["published_repo"] = Path(args.mirror)
        run = parity.run_parity(source_ref=args.source_ref, target=args.target, repo=repo,
                                rels=args.paths, clock=clock.stage, **extra)
    except subprocess.TimeoutExpired as exc:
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
          f"diverges={counts.diverges} uncollected={counts.uncollected} deselected={counts.deselected}")
    unmeasured = parity.unmeasured(counts)
    if unmeasured:
        print(f"publish-test-parity: parity unmeasured, {counts.uncollected} of {counts.total} source modules "
              f"failed to collect (collection cause: {counts.cause})", file=sys.stderr)
    clock.emit(run.memo if run.memo != "n/a" else None)
    if unmeasured:
        return 2
    return 1 if parity.fails_check(findings) else 0


if __name__ == "__main__":
    sys.exit(main())
