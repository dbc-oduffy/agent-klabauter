#!/usr/bin/env python3

from __future__ import annotations

import os
import sys

def _import_runner():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def _engine_failed(exc: BaseException, ran: bool = False) -> int:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from engine_failure import EFFECT_MAY_HAVE_COMPLETED, message

    effect = (
        EFFECT_MAY_HAVE_COMPLETED
        if ran
        else "The workday-start marker was not written; the session start continues."
    )
    print(
        message(
            "write-workday-start-marker",
            exc,
            effect=effect,
        ),
        file=sys.stderr,
    )
    return 0


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_runner()
    except (RuntimeError, ImportError) as exc:
        return _engine_failed(exc)

    try:
        code = run_op_main("coordinator_core.ops.write_workday_start_marker", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        return _engine_failed(exc, ran=True)

    return code


if __name__ == "__main__":
    sys.exit(main())
