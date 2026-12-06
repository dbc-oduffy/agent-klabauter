#!/usr/bin/env python3
"""
workday-start-step0-reconcile.py — CLI trampoline over agent-klabauter
coordinator_core.ops.workday_start_step0_reconcile.

Finish-strangler port (DR-059): the bash implementation (Step 0.4.5 —
Reconcile with origin/main, called by workday-start-step0.py after the
precedence switch resolves on a non-main active branch) has been fully
ported to coordinator_core/ops/workday_start_step0_reconcile.py, co-located
test coordinator_core/ops/test_workday_start_step0_reconcile.py. This file
is now a thin DoE-side (contract) trampoline over that agent-klabauter (engine)
module, per DR-047 (DoE owns contract/generator, agent-klabauter owns engine).

Shebang note: the SHEBANG line above is `#!/usr/bin/env python3`, generator-
owned by `gen-launcher-shim.py --ensure-unix`, and correct for this shape. On
Windows, this file's co-located `.cmd` twin wins via `PATHEXT` when invoked as
a bareword, so the shebang is never read there; on macOS/Linux `python3` is the
right interpreter. Caution: callers must invoke via the extensionless name or a
resolved-interpreter prefix, never a bareword `.py` through git-bash — git-bash
DOES honor the shebang and would exec-127 with no `python3` present. See the
carve-out in coordinator-content-repo's coordinator/docs/wiki/bash-on-windows-gotchas.md §
Carve-out (cross-repo — this wiki lives in the coordinator-content-repo repo, not
here).

Exit-code convention: this is a FAIL-LOUD gate script, not a never-block
hook (contrast coordinator-auto-push). An engine-root-resolution or
import failure is a hard error — sys.exit(1) — matching the ported module's
own "1 — unexpected error" convention, never a silent exit 0.

Exit codes (parity-critical, unchanged from the bash oracle / ported module):
    0 — already-includes / fast-forward / merge succeeded.
    3 — a failed `--no-ff` merge; the CODES are unchanged, but what moved is
        which stdout string exit 3 can carry: a genuine content conflict
        (`RECONCILE-CONFLICT-OPEN`, merge held open for a file-only resolver
        and `reconcile-merge-conclude`; `RECONCILE-CONFLICT` when no
        conflicted path was parsed, merge aborted, PM resolves first), the merge applying but its
        commit being refused (`RECONCILE-MERGE-COMMIT-REFUSED`, commonly a
        commit hook — not a PM A/B/C decision), or the merge never starting
        at all (`RECONCILE-MERGE-NOT-STARTED` — also not a PM A/B/C
        decision), or origin/main adding a machine-local path
        (`RECONCILE-MACHINE-LOCAL-REFUSED`, refused before any merge starts).
        See the ported module's own docstring for the full
        discrimination.
    1 — unexpected error (including this trampoline's own link failure).

Spec backlink: coordinator-content-repo:pln-bash-to-naked-python-engine-mi-c09292

DR-276: routed through `coordinator_core.cli_entry.run_op_main` rather than a
plain in-process `import ... as _op_main` + `sys.exit(op_main(argv))` tail, so
any paths the op declares via `declare_write` become a session scope-touch
claim (this op reconciles via `git merge`/`git fetch` subprocess calls only —
it never writes a repo file directly — so it declares none; routing it is a
baseline-shrink, not a behavior change).
"""

from __future__ import annotations

import os
import sys

def _import_run_op_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def _engine_failed(exc: BaseException, ran: bool = False) -> int:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from engine_failure import EFFECT_MAY_HAVE_COMPLETED, EFFECT_NOT_RUN, message

    effect = EFFECT_MAY_HAVE_COMPLETED if ran else EFFECT_NOT_RUN
    print(message("workday-start-step0-reconcile", exc, effect=effect), file=sys.stderr)
    return 1


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_run_op_main()
    except (RuntimeError, ImportError) as exc:
        return _engine_failed(exc)

    try:
        code = run_op_main("coordinator_core.ops.workday_start_step0_reconcile", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        return _engine_failed(exc, ran=True)

    return code


if __name__ == "__main__":
    sys.exit(main())
