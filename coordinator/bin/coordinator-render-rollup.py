#!/usr/bin/env python3

from __future__ import annotations

import os
import sys


def _resolve_run_op_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    import coordinator_core

    resolved_file = getattr(coordinator_core, "__file__", None) or ""
    if not os.path.abspath(resolved_file).startswith(os.path.abspath(agent_klabauter_root) + os.sep):
        raise ImportError(
            f"coordinator_core resolved from {resolved_file!r}, not under "
            f"the engine root {agent_klabauter_root!r}"
        )

    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _resolve_run_op_main()
    except RuntimeError as exc:
        from engine_failure import message
        print(message("coordinator-render-rollup.py", exc, effect="The rollup was not rendered; the run continues."), file=sys.stderr)
        return 0
    except ImportError as exc:
        from engine_failure import message
        print(message("coordinator-render-rollup.py", exc, effect="The rollup was not rendered; the run continues."), file=sys.stderr)
        return 0

    try:
        code = run_op_main("coordinator_core.ops.coordinator_render_rollup", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        from engine_failure import EFFECT_MAY_HAVE_COMPLETED, message
        print(message("coordinator-render-rollup.py", exc, effect=EFFECT_MAY_HAVE_COMPLETED), file=sys.stderr)
        return 0

    return code


if __name__ == "__main__":
    sys.exit(main())
