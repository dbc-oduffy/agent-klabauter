#!/usr/bin/env python3
from __future__ import annotations

import os
import sys

_TRANSPORT_FAILURE_EXIT = 2


def _import_run_op_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def _engine_failure_text(exc: BaseException) -> str:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    import engine_failure

    return engine_failure.message("parse-completeness-item", exc, effect=engine_failure.EFFECT_NOT_RUN)


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_run_op_main()
    except (RuntimeError, ImportError) as exc:
        print(_engine_failure_text(exc), file=sys.stderr)
        return _TRANSPORT_FAILURE_EXIT

    try:
        code = run_op_main("coordinator_core.ops.parse_completeness_item", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        print(_engine_failure_text(exc), file=sys.stderr)
        return _TRANSPORT_FAILURE_EXIT

    return code


if __name__ == "__main__":
    sys.exit(main())
