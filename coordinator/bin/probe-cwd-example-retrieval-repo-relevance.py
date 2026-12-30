#!/usr/bin/env python3
"""
probe-cwd-example-retrieval-repo-relevance.py — CLI trampoline over agent-klabauter
coordinator_core.ops.probe_cwd_example_retrieval_repo_relevance.

Port of: probe-cwd-example-retrieval-repo-relevance.sh (DoE b5a4192c, 2026-07-20). The bash implementation (workstream-start
gift-shape signal for example-retrieval-repo visibility — AC-9 visibility matrix,
settings-home-seam registry lookup, whoami UE-detection subprocess probe,
MCP-health + engine-corpus sentinel reads) has been fully ported to
coordinator_core/ops/probe_cwd_example_retrieval_repo_relevance.py (agent-klabauter), with a
co-located pytest (test_probe_cwd_example_retrieval_repo_relevance.py). This file is now
a thin DoE-side (contract) trampoline over that agent-klabauter (engine) module, per
DR-047 (DoE owns contract, agent-klabauter owns engine).

Variant #1 port — PRISTINE, no agent-klabauter shim borrows this module; nothing else
imports coordinator_core.ops.probe_cwd_example_retrieval_repo_relevance.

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

Always exits 0 — this probe is advisory, never gating. Preserved verbatim in
the ported module's main().

Spec backlink: docs/plans/2026-05-20-portable-code-substrate.md § Chunk 3
DoE-side test oracle (run against this trampoline, must pass unchanged):
    coordinator/tests/test_probe_cwd_example_retrieval_repo_relevance.sh
"""

from __future__ import annotations

import os
import sys

def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.ops.probe_cwd_example_retrieval_repo_relevance import main as _op_main

    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    if (sys.argv[1:] if argv is None else argv)[:1] in (["--help"], ["-h"]):
        print("usage: probe-cwd-example-retrieval-repo-relevance.py [-h]\nprint the example-retrieval-repo relevance line for the cwd; always exits 0")
        return 0
    try:
        op_main = _import_main()
    except (RuntimeError, ImportError) as exc:
        import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
        import engine_failure

        print(
            engine_failure.message(
                "probe-cwd-example-retrieval-repo-relevance", exc, effect="The relevance probe did not run; the run continues."
            ),
            file=sys.stderr,
        )
        return 0

    return op_main((sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
