#!/usr/bin/env python3

from __future__ import annotations

import sys


def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_main()
    except RuntimeError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("archive-auto-memory-rows", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
    except ImportError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("archive-auto-memory-rows", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1

    return run_op_main(
        "coordinator_core.ops.archive_auto_memory_rows",
        (sys.argv[1:] if argv is None else argv),
    )


if __name__ == "__main__":
    sys.exit(main())
