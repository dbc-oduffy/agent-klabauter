#!/usr/bin/env python3

from __future__ import annotations

INSTALL_CLASS = True

import os
import sys

def _import_runner():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def _engine_failure_text(exc: BaseException, *, ran: bool = False) -> str:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    import engine_failure

    effect = engine_failure.EFFECT_MAY_HAVE_COMPLETED if ran else engine_failure.EFFECT_NOT_RUN
    return engine_failure.message("install-shell-init-guard-seam.py", exc, effect=effect)


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_runner()
    except (RuntimeError, ImportError) as exc:
        print(_engine_failure_text(exc), file=sys.stderr)
        return 1

    try:
        code = run_op_main("coordinator_core.ops.install_shell_init_guard_seam", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        print(_engine_failure_text(exc, ran=True), file=sys.stderr)
        return 1

    return code


if __name__ == "__main__":
    sys.exit(main())
