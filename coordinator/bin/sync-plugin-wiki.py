#!/usr/bin/env python3
from __future__ import annotations
# sync-plugin-wiki.py — CLI trampoline over agent-klabauter coordinator_core.ops.sync_plugin_wiki.
#
# Finish-strangler port (bash-to-naked-python clean-slate migration): the bash
# implementation (plugin-doctrine wiki single-tree-invariant validator — grep-discovers
# docs/wiki/ citations across plugin files, checks no dev-side mirror exists at
# ~/.claude/docs/wiki/<name>.md) has been fully ported to
# coordinator_core/ops/sync_plugin_wiki.py, with parity tests in
# coordinator_core/ops/test_sync_plugin_wiki.py. This file is now a thin DoE-side
# (contract) trampoline over that agent-klabauter (engine) module, per DR-047 (DoE owns
# contract/generator, agent-klabauter owns engine).
#
# Shebang note: the SHEBANG line above is `#!/usr/bin/env python3`, generator-
# owned by `gen-launcher-shim.py --ensure-unix`, and correct for this shape. On
# Windows, this file's co-located `.cmd` twin wins via `PATHEXT` when invoked
# as a bareword, so the shebang is never read there; on macOS/Linux `python3`
# is the right interpreter. Caution: callers must invoke via the extensionless
# name or a resolved-interpreter prefix, never a bareword `.py` through git-
# bash — git-bash DOES honor the shebang and would exec-127 with no `python3`
# present. See the carve-out in coordinator-content-repo's coordinator/docs/wiki/bash-on-
# windows-gotchas.md § Carve-out (cross-repo — this wiki lives in the
# coordinator-content-repo repo, not here).
#
# Exit codes (preserved from the bash oracle): 0 clean, 1 PLUGIN_ROOT unresolvable
# (fail-loud — this is a doctrine-integrity gate, not a best-effort nudge), 2 usage
# error (unknown flag), 5 dev-side mirror detected (single-tree invariant broken).
#
# Spec backlink: coordinator-content-repo:pln-bash-polyglot-clean-slate-full-5c71ee

import os
import sys

def _import_runner():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.cli_entry import run_op_main

    return run_op_main


def _engine_failed(exc: BaseException, ran: bool = False) -> int:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from engine_failure import EFFECT_MAY_HAVE_COMPLETED, EFFECT_NOT_RUN, message

    effect = EFFECT_MAY_HAVE_COMPLETED if ran else EFFECT_NOT_RUN
    print(message("sync-plugin-wiki.py", exc, effect=effect), file=sys.stderr)
    return 1


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_runner()
    except (RuntimeError, ImportError) as exc:
        return _engine_failed(exc)

    try:
        code = run_op_main("coordinator_core.ops.sync_plugin_wiki", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        return _engine_failed(exc, ran=True)

    return code


if __name__ == "__main__":
    sys.exit(main())
