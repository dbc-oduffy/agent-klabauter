#!/usr/bin/env python3
"""walk-leg.py: thin door into `coordinator_core.walk_leg.run`.

Usage:
  python walk-leg.py run --plan PLAN --row ID --spec PATH --run-dir DIR [--role R] [--repo-root PATH] [--run-id ID]
      [--lease-timeout SECONDS]

Exit codes: 0 PASS or BLOCKED, 1 FAIL or busy lease, 2 usage error or an undeclared repo walk setting.
"""
from __future__ import annotations

import sys

RUN_MODULE = "coordinator_core.walk_leg.run"


def main(argv: "list[str] | None" = None) -> int:
    args = argv if argv is not None else sys.argv[1:]

    try:
        import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
        import cc_invoke

        cc_invoke.require_engine_on_path(__file__)
        from coordinator_core.cli_entry import run_op_main
    except Exception as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("walk-leg.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 2

    return run_op_main(RUN_MODULE, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
