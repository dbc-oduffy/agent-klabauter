#!/usr/bin/env python3

from __future__ import annotations

import os
import sys


def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.invoke.__main__ import main as _op_main
    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    del argv
    try:
        op_main = _import_main()
    except RuntimeError as exc:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from engine_failure import EFFECT_NOT_RUN, NOT_FOUND, REPORTED_ERROR, classify, message

        cause = classify(exc)
        print(
            message(
                "coordinator-invoke",
                exc,
                effect=EFFECT_NOT_RUN,
                cause=NOT_FOUND if cause == REPORTED_ERROR else cause,
            ),
            file=sys.stderr,
        )
        return 2
    except ImportError as exc:
        import lib  # noqa: F401 -- bootstraps coordinator/bin/lib onto sys.path
        from engine_failure import EFFECT_NOT_RUN, message

        print(message("coordinator-invoke", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
    op_main()
    return 0


if __name__ == "__main__":
    sys.exit(main())
