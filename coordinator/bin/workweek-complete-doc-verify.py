#!/usr/bin/env python3

from __future__ import annotations

import sys
from pathlib import Path

def main(argv: "list[str] | None" = None) -> int:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_colocated_engine_on_path

    try:
        require_colocated_engine_on_path(__file__)
    except RuntimeError as exc:
        from engine_failure import EFFECT_NOT_RUN, message

        print(message("workweek-complete-doc-verify", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 3

    from coordinator_core.cli_entry import run_op_main

    return run_op_main("coordinator_core.ops.doc_content_verify", (sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
