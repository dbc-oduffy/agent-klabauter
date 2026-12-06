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


def _engine_failure_text(exc: BaseException) -> str:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    import engine_failure

    return engine_failure.message(
        "list-week-changelog.py", exc, effect="The changelog was not listed; the run continues."
    )


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_runner()
    except (RuntimeError, ImportError) as exc:
        print(_engine_failure_text(exc), file=sys.stderr)
        return 0

    try:
        code = run_op_main("coordinator_core.ops.list_week_changelog", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        print(_engine_failure_text(exc), file=sys.stderr)
        return 0

    return code


if __name__ == "__main__":
    sys.exit(main())
