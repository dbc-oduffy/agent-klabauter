#!/usr/bin/env python3

from __future__ import annotations

INSTALL_CLASS = False

import os
import sys

def _resolve_run_op_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def _engine_failed(exc: BaseException) -> int:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from engine_failure import EFFECT_NOT_RUN, message

    print(message("validate-install-contract.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
    return 2


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _resolve_run_op_main()
    except (RuntimeError, ImportError) as exc:
        return _engine_failed(exc)

    try:
        code = run_op_main("coordinator_core.ops.validate_install_contract", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        return _engine_failed(exc)

    return code


if __name__ == "__main__":
    sys.exit(main())
