#!/usr/bin/env python3

from __future__ import annotations

import os
import sys


def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.contract.cockpit_schema.emit_schema import main as _op_main
    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        op_main = _import_main()
    except RuntimeError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("coordinator-cockpit-emit-schema.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
    except ImportError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("coordinator-cockpit-emit-schema.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
    op_main((sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
