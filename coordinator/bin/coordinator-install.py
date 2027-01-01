#!/usr/bin/env python3
"""
coordinator-install.py — CLI trampoline over agent-klabauter
coordinator_core.install.coordinator_install_entry.main.

Purpose: the discoverable install entry an agent finds when it greps
``install`` in ``<settings-home>/bin/``. Before this existed that grep
returned five diagnostics and ``coordinator-uninstall`` — the destructive
inverse of what was asked for, under a name that reads correct. See the
module docstring in coordinator_core.install.coordinator_install_entry for
what it hands over to.

This file is a thin trampoline: resolve the engine root, import, forward argv,
forward exit code — matching coordinator-uninstall.py's shape, its closest
sibling in both naming and lifecycle.

Fail-loud-on-ambiguity: if the engine root cannot be resolved or the agent-klabauter
module is not importable, exit 1 rather than 0 — a silent no-op here would
leave an operator believing the chain was installed when nothing ran, which
is the same wrong-answer failure the entry exists to prevent.

Entry placement: no edit to coordinator/lib/bin-templates-manifest.py is
needed or wanted. That manifest classifies DoE-owned templates/bin/
artifacts; this CLI is picked up by substrate's dynamic agent-helper
forwarder derivation off agent-klabauter's own coordinator/bin/ listing, which is
what keeps the entry agent-klabauter-generated and out of DoE's tree.

Spec backlink: cross-repo/inbox/2026-08-17-coordinator-content-repo-em-install-entrypoint-what-we-need-from-you.md § 4a
Shape ruling:  cross-repo/inbox/2026-08-17-coordinator-content-repo-em-coordinator-install-entry-resolve-from-manifest.md § Question 1
"""

from __future__ import annotations

INSTALL_CLASS = True

import os
import sys


def _import_main():
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    agent_klabauter_root = require_dispatch_engine_on_path()
    from coordinator_core.install.coordinator_install_entry import main as _op_main
    return _op_main


def main(argv: "list[str] | None" = None) -> int:
    try:
        op_main = _import_main()
    except RuntimeError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("coordinator-install.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
    except ImportError as exc:
        from engine_failure import EFFECT_NOT_RUN, message
        print(message("coordinator-install.py", exc, effect=EFFECT_NOT_RUN), file=sys.stderr)
        return 1
    return op_main((sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
