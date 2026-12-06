#!/usr/bin/env python3
"""
verify-ue-overrides.py — CLI trampoline over agent-klabauter
coordinator_core.ops.verify_ue_overrides.

Finish-strangler port (DR-047/DR-059): the bash implementation (walks the
machine-local-registered UE-context directories and asserts each carries the
expected UE plugin override in .claude/settings.json — spec backlink docs/plans/
2026-05-20-coordinator-doctor-wiki.md § Chunk 10) has been fully ported to
coordinator_core/ops/verify_ue_overrides.py (co-located test:
test_verify_ue_overrides.py). This file is now a thin DoE-side (contract)
trampoline over that agent-klabauter (engine) module, per DR-047 (DoE owns
contract/generator, agent-klabauter owns engine).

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

Manual diagnostic only — per coordinator-content-repo coordinator/docs/wiki/install-playbook-rationale/per-project-plugin-gating.md § verify-ue-
overrides.sh, this is NEVER auto-invoked by any ceremony (its peer UE-context
dirs are specific to the source author's local machine layout). Run manually
when UE override drift is suspected; also referenced as coordinator-doctor P-9.

Exit convention: this is a FAIL-LOUD verification script (not an always-0
advisory like audit-enabled-plugins.py) — a missing/misconfigured registry or
override is a real drift signal the caller needs to see. On engine-root
resolution or import failure this trampoline therefore exits 1, not 0.

Spec backlink: coordinator-content-repo:pln-bash-polyglot-clean-slate-full-5c71ee
"""

from __future__ import annotations

import os
import sys


def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.ops.verify_ue_overrides import main as _op_main

    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        op_main = _import_main()
    except RuntimeError as exc:
        print(f"verify-ue-overrides.py: engine-root resolution failed: {exc}", file=sys.stderr)
        return 1
    except ImportError as exc:
        print(
            f"verify-ue-overrides.py: coordinator_core.ops.verify_ue_overrides not "
            f"importable: {exc}",
            file=sys.stderr,
        )
        return 1
    script_dir = os.path.dirname(os.path.abspath(__file__))

    from coordinator_core.cli_entry import recording_declared_writes

    with recording_declared_writes():
        code = op_main((sys.argv[1:] if argv is None else argv), script_dir)
    return code


if __name__ == "__main__":
    sys.exit(main())
