#!/usr/bin/env python3

from __future__ import annotations

import os
import sys


def _resolve_run_op_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def _engine_failure_text(exc: BaseException, *, ran: bool = False) -> str:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    import engine_failure

    effect = engine_failure.EFFECT_MAY_HAVE_COMPLETED if ran else engine_failure.EFFECT_NOT_RUN
    return engine_failure.message("mint-deliverable-id", exc, effect=effect)


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _resolve_run_op_main()
    except (RuntimeError, ImportError) as exc:
        print(_engine_failure_text(exc), file=sys.stderr)
        return 1

    try:
        code = run_op_main("coordinator_core.ops.mint_deliverable_id", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        print(_engine_failure_text(exc, ran=True), file=sys.stderr)
        return 1

    return code


if __name__ == "__main__":
    sys.exit(main())
