#!/usr/bin/env python3
"""
check-description-length.py — CLI trampoline over agent-klabauter
coordinator_core.ops.check_description_length.

Assert each enabled SKILL.md description fits its budget. Three-tier limit:
    - `description-budget: <N>` frontmatter field present -> use N
    - PM-gated skill (description starts with "PM-GATED" / "**PM-GATED**")
      -> use 175
    - default -> 150

Advisory-only caller: /workweek-complete captures this script's stdout/rc
without propagating a non-zero exit to the ceremony (see
Coordinator-content-repo coordinator/docs/wiki/ceremony-calibration/workday-workweek-cadence.md).

Port target: coordinator_core.ops.check_description_length (agent-klabauter).
"""

from __future__ import annotations

import os
import sys


def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.ops.check_description_length import main as _op_main
    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        op_main = _import_main()
    except RuntimeError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("check-description-length.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
    except ImportError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("check-description-length.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
    return op_main((sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
