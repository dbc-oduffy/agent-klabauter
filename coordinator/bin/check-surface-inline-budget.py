#!/usr/bin/env python3

from __future__ import annotations

import os
import sys


def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.ops.check_surface_inline_budget import main as _op_main

    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        op_main = _import_main()
    except RuntimeError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("check-surface-inline-budget.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 2
    except ImportError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("check-surface-inline-budget.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 2

    return op_main((sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
