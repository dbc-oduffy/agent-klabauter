#!/usr/bin/env python3

from __future__ import annotations

import os
import sys


def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.ops.check_auto_memory_drained import main as _op_main

    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        op_main = _import_main()
    except RuntimeError as exc:
        from engine_failure import message
        print(message("check-auto-memory-drained", exc, effect="The check did not run; the run continues."), file=sys.stderr)
        return 0
    except ImportError as exc:
        from engine_failure import message
        print(message("check-auto-memory-drained", exc, effect="The check did not run; the run continues."), file=sys.stderr)
        return 0

    return op_main((sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
