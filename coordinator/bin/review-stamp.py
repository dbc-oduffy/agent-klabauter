#!/usr/bin/env python3
"""review-stamp.py — CLI trampoline over agent-klabauter's coordinator_core.ops.review_stamp.

Coordinator-content-repo docs/plans/2026-09-27-review-inside-execute-plan.md, row MK1. Binds a
plan to the terminal commit its execute-review wave verified, and refuses to
mint the stamp on any of: a FAIL delivery verdict, a failed/missing build-test
record, an unresolved finding, a confinement violation, a foreign claim, or
zero product files.

Usage:
  review-stamp.py mint --plan <path> --build-test <sidecar path> [--repo-root <path>]
  review-stamp.py rejudge --plan <path> [--repo-root <path>]
  review-stamp.py check --plan <path> [--supersession] [--repo-root <path>]
  review-stamp.py product-files --diff <path>

Exit codes (parity with the ported module — coordinator_core/ops/review_stamp.py):
  0 — success
  1 — content/refusal error (mint refused, check found a refusal reason)
  2 — usage/transport error (bad args, unresolvable repo root)
  3 — engine-root resolution / import failure

Spec backlink: coordinator_core/ops/review_stamp.py module docstring.
"""

import sys

EXIT_TRANSPORT_FAILURE = 3


def _import_runner():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def _engine_failed(exc: BaseException, ran: bool = False) -> int:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from engine_failure import EFFECT_MAY_HAVE_COMPLETED, EFFECT_NOT_RUN, message

    effect = EFFECT_MAY_HAVE_COMPLETED if ran else EFFECT_NOT_RUN
    print(message("review-stamp.py", exc, effect=effect), file=sys.stderr)
    return EXIT_TRANSPORT_FAILURE


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_runner()
    except (RuntimeError, ImportError) as exc:
        return _engine_failed(exc)

    try:
        code = run_op_main(
            "coordinator_core.ops.review_stamp", (sys.argv[1:] if argv is None else argv)
        )
    except ImportError as exc:
        return _engine_failed(exc, ran=True)

    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
