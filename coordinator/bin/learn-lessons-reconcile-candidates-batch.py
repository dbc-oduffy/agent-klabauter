#!/usr/bin/env python3
# learn-lessons-reconcile-candidates-batch — CLI trampoline over agent-klabauter
# coordinator_core.learn_lessons_assemble.batch: one bounded native batch of
# the candidate-restatement reconciliation Distill Prepare otherwise launches
# once per existing wiki page (see learn-lessons-reconcile-candidates, which
# stays the single-topic command and the older-pin compatibility route).
# Direct-import variant, same shape as learn-lessons-reconcile-candidates.
#
# Usage:
#   learn-lessons-reconcile-candidates-batch SPEC_FILE
#
# SPEC_FILE is a JSON array of {topic_key, wiki_path, text_file} objects; the
# relative paths resolve against the caller's cwd. Prints one JSON object keyed
# by topic_key, each value {wiki_path, status, candidate_restatements} (an
# error row carries `error`). READ-ONLY.
#
# Exit codes (locally scoped to this CLI):
#   0 — every final row ok.
#   1 — a completed batch in which at least one final row is an error.
#   2 — malformed or over-limit whole request: stderr only, empty stdout.
#   3 — transport failure (engine root unresolvable, import failure).
from __future__ import annotations
"""learn-lessons-reconcile-candidates-batch — see the # comment block above for
the RAG-bait purpose text (the polyglot shebang line above makes THIS
triple-quoted string a silently-discarded expression statement, not the
module __doc__ — same convention as learn-lessons-reconcile-candidates)."""

import sys
from types import ModuleType

_TRANSPORT_FAIL = 3


def _import_module() -> ModuleType:
    import lib  # noqa: F401 — bootstraps coordinator/bin/lib onto sys.path
    from cc_invoke import require_dispatch_engine_on_path

    require_dispatch_engine_on_path()
    import coordinator_core.learn_lessons_assemble.batch as _mod

    return _mod


def main(argv: list[str]) -> int:
    try:
        mod = _import_module()
    except RuntimeError as exc:
        print(
            f"learn-lessons-reconcile-candidates-batch: AGENT_KLABAUTER_ROOT resolution failed: {exc}",
            file=sys.stderr,
        )
        return _TRANSPORT_FAIL
    except ImportError as exc:
        print(
            "learn-lessons-reconcile-candidates-batch: "
            f"coordinator_core.learn_lessons_assemble.batch not importable: {exc}",
            file=sys.stderr,
        )
        return _TRANSPORT_FAIL

    return mod.main(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
