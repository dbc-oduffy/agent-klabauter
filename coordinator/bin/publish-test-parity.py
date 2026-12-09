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
(parity unmeasured; stderr names the collection cause). Run on the candidate before a round, never inside one.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tarfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from coordinator_core.percolate import test_transform_parity as parity  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--source-ref", default="HEAD", help="git ref the tests and code are read at (default HEAD)")
    p.add_argument("--target", default=parity.DEFAULT_TARGET, help="percolate target whose transform is applied")
    p.add_argument("--paths", nargs="+", metavar="REL", default=None,
                   help="repo-relative test modules (default: every test module the transform changes)")
    p.add_argument("--repo-root", default=str(_REPO_ROOT), help="repo to read tests from (default: this repo)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    repo = Path(args.repo_root).resolve()
    try:
        rels = args.paths if args.paths else parity.default_candidates(
            args.source_ref, target=args.target, repo=repo)
        findings = parity.check_parity(rels, source_ref=args.source_ref, target=args.target, repo=repo)
        touched = parity.touched_literals(rels, source_ref=args.source_ref, target=args.target, repo=repo)
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, tarfile.TarError) as exc:
        print(f"publish-test-parity: {exc}", file=sys.stderr)
        return 2
    for f in findings:
        if f.kind == "source-fails":
            print(f"SOURCE-FAILS {f.rel}" + (" (absent at ref)" if f.nodeid.endswith("<absent-at-ref>") else ""))
            for line in f.detail.splitlines():
                print(f"    {line}")
        else:
            print(f"DIVERGES {f.nodeid}")
    for rel, lineno, _before, _after in touched:
        print(f"TOUCHED {rel}:{lineno}")
    counts = getattr(findings, "counts", None) or parity.ParityCounts()
    print(f"PARITY-SUMMARY modules={counts.total} pass={counts.passed} source-fails={counts.source_fails} "
          f"diverges={counts.diverges} uncollected={counts.uncollected}")
    if parity.unmeasured(counts):
        print(f"publish-test-parity: parity unmeasured, {counts.uncollected} of {counts.total} source modules "
              f"failed to collect (collection cause: {counts.cause})", file=sys.stderr)
        return 2
    return 1 if parity.fails_check(findings) else 0


if __name__ == "__main__":
    sys.exit(main())
