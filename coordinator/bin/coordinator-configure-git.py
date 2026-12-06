#!/usr/bin/env python3
"""
coordinator-configure-git — CLI trampoline over agent-klabauter
coordinator_core.ops.configure_git.

Applies coordinator's git-config hardening to a repo — two content-neutral,
idempotent local-config settings (`gc.autoDetach false`, `core.checkStat
minimal`) that mitigate concurrent-EM index.lock leaks and Git-for-Windows/
NTFS phantom-dirty-index churn. See the ported module's docstring
(coordinator_core/ops/configure_git.py) for the full per-setting rationale;
this file is now a thin DoE-side trampoline, the bash oracle having been
fully ported (landed agent-klabauter-side at f5aa81c6).

Usage:
  coordinator-configure-git            # configure the current repo
  coordinator-configure-git --global    # set the machine-wide default

Exit codes (parity-critical — matches coordinator_core.ops.configure_git.main
exactly):
  0 — configured (or already correct).
  1 — business failure: not a git repository (per-repo mode only), or a
      `git config` set call failed.
  2 — DEDICATED transport/config-failure code, distinct from both business
      codes above: AGENT_KLABAUTER_ROOT resolution failed, or
      coordinator_core.ops.configure_git was not importable.

Spec backlink: cross-repo/inbox/2026-05-30-index-lock-leak-concurrent-em.md
               (example-game-repo consult); coordinator-content-repo coordinator/docs/wiki/concurrent-em-git-operations/concurrent-em-hazards.md § H21.
Prior bash implementation: see git log (coordinator/bin/coordinator-configure-git,
                           81 lines, retired on this cutover).
"""

import os
import sys


def _import_runner():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_runner()
    except RuntimeError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("coordinator-configure-git", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 2
    except ImportError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("coordinator-configure-git", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 2

    try:
        code = run_op_main("coordinator_core.ops.configure_git", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        from engine_failure import EFFECT_MAY_HAVE_COMPLETED, message
        print(message("coordinator-configure-git", exc, effect=EFFECT_MAY_HAVE_COMPLETED), file=sys.stderr)
        return 2

    return code


if __name__ == "__main__":
    sys.exit(main())
