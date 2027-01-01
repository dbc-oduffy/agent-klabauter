#!/usr/bin/env python3
"""verify-skill-anchor-links.py — dead-anchor gate for `<path>.md § <section>` citations.

Thin DoE-side (contract) trampoline over agent-klabauter's
coordinator_core.ops.verify_skill_anchor_links. Resolution is PATH-DIRECTED:
each `<path>.md § <section>` citation is checked against the file that citation
itself names, never against a union of doctrine files. An OPTIONAL manifest at
<content_root>/coordinator/doctrine-surfaces.json (override:
COORDINATOR_DOCTRINE_MANIFEST) supplies an alias map so home-relative citations
such as `~/.claude/CLAUDE.md` become checkable; its ABSENCE is not an error —
those citations simply stay QUALIFIED rather than resolved.

Scans every `.md` file under the plugin root's `skills/` and `commands/`; there
is no list of names.

Invoked from `/update-docs` Phase 11h. Exit codes are three distinct outcomes,
not a clean/dirty pair: 0 = checked, clean; 1 = checked, DEAD anchors found;
2 = COULD NOT CHECK (manifest present but broken, plugin root unresolvable, a
file that could not be read, or no citation tested against a heading).
A 2 is never a finding about the citations — it means the check did not happen
or was incomplete.

This trampoline's OWN failures are could-not-check conditions and exit 2 on the
same contract as the op's: engine root unresolvable, and the op module not
importable once it is. Neither says anything about the citations, so neither may
report 1 — a gate that could not load reporting a DEAD-anchor finding is the
false-signal class this gate exists to catch.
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


def _could_not_check(exc: BaseException) -> str:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from engine_failure import message

    return message("verify-skill-anchor-links", exc, effect="COULD NOT CHECK: no citation was read.")


def main(argv: "list[str] | None" = None) -> int:
    try:
        run_op_main = _import_run_op_main()
    except (RuntimeError, ImportError) as exc:
        print(_could_not_check(exc), file=sys.stderr)
        return 2

    try:
        code = run_op_main("coordinator_core.ops.verify_skill_anchor_links", (sys.argv[1:] if argv is None else argv))
    except ImportError as exc:
        print(
            _could_not_check(exc),
            file=sys.stderr,
        )
        return 2

    return code


if __name__ == "__main__":
    sys.exit(main())
