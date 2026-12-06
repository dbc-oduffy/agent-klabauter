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


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_runner()
    except RuntimeError as exc:
        from engine_failure import message
        print(message("check-competitor-positioning-nudge.py", exc, effect="The nudge check did not run; the run continues."), file=sys.stderr)
        return 0
    except ImportError as exc:
        from engine_failure import message
        print(message("check-competitor-positioning-nudge.py", exc, effect="The nudge check did not run; the run continues."), file=sys.stderr)
        return 0

    try:
        code = run_op_main("coordinator_core.ops.check_competitor_positioning_nudge", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        from engine_failure import message
        print(message("check-competitor-positioning-nudge.py", exc, effect="The nudge check did not run; the run continues."), file=sys.stderr)
        return 0
    return code


if __name__ == "__main__":
    sys.exit(main())
