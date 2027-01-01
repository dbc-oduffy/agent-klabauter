"""
coordinator_core.cartography._skip_dirs — shared vendor/build/VCS directory-name set.

Purpose: single implementation of the "skip these directory NAMES during a
tree walk" convention. Callers import ``SKIP_DIR_NAMES`` from here instead of
declaring their own copy.

This is a directory-NAME set, not a file classifier — it prunes an entire
subtree by directory basename during a walk (``.venv``, ``node_modules``,
``dist``, ...). It says nothing about whether an individual FILE (e.g. a test
module) is a build/test artifact; that is a different predicate
(``coordinator_core.cartography.chunk_table.is_test_artifact``), deliberately
not folded into this set.

Negative-spec:
  - Does NOT walk anything itself — pure data, no I/O.
  - Does NOT enumerate test-framework directories (``tests/``, ``__tests__/``,
    ``spec/``, ``test/``) — those are legitimate tracked-source containers in
    many repos, not vendor/build noise; test-artifact exclusion is a
    filename/path-shaped predicate elsewhere, not a directory-name skip.

Spec backlink: cross-repo/inbox/2026-08-06-coordinator-content-repo-em-cartography-chunk-table-producer-seam.md
"""

from __future__ import annotations

SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
        ".tox",
    }
)
