#!/usr/bin/env python3

from __future__ import annotations

import os
import sys

def _prepare_agent_klabauter_root() -> None:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()


def _engine_failure_text(exc: BaseException) -> str:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    import engine_failure

    return engine_failure.message("parse-resolves-trailer.py", exc, effect=engine_failure.EFFECT_NOT_RUN)


def main(argv: "list[str] | None" = None) -> int:
    try:
        _prepare_agent_klabauter_root()
    except RuntimeError as exc:
        print(_engine_failure_text(exc), file=sys.stderr)
        return 2

    from coordinator_core.cli_entry import run_op_main

    try:
        code = run_op_main("coordinator_core.ops.parse_resolves_trailer", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        print(_engine_failure_text(exc), file=sys.stderr)
        return 2

    return code


if __name__ == "__main__":
    sys.exit(main())
