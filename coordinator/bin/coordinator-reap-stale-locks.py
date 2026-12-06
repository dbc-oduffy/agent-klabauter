#!/usr/bin/env python3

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
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("coordinator-reap-stale-locks", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 2
    except ImportError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("coordinator-reap-stale-locks", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 2

    try:
        code = run_op_main("coordinator_core.ops.reap_stale_locks", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        from engine_failure import EFFECT_MAY_HAVE_COMPLETED, message
        print(message("coordinator-reap-stale-locks", exc, effect=EFFECT_MAY_HAVE_COMPLETED), file=sys.stderr)
        return 2

    return code


if __name__ == "__main__":
    sys.exit(main())
