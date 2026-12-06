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


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _resolve_run_op_main()
    except RuntimeError as exc:
        from engine_failure import message
        print(message("check-weekly-staleness.py", exc, effect="The staleness check did not run; the run continues."), file=sys.stderr)
        print("UNKNOWN")
        return 0
    except ImportError as exc:
        from engine_failure import message
        print(message("check-weekly-staleness.py", exc, effect="The staleness check did not run; the run continues."), file=sys.stderr)
        print("UNKNOWN")
        return 0

    try:
        code = run_op_main("coordinator_core.ops.check_weekly_staleness", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        from engine_failure import message
        print(message("check-weekly-staleness.py", exc, effect="The staleness check did not run; the run continues."), file=sys.stderr)
        print("UNKNOWN")
        return 0

    return code


if __name__ == "__main__":
    sys.exit(main())
