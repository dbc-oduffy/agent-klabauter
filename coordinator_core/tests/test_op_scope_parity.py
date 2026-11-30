"""
coordinator_core.tests.test_op_scope_parity — Parity surface contract tests for
OP_KEY_SCOPE, WORKTREE_SCOPED_OPS, and auth-seam read tokens (cross-repo importable
exports, DR § AC-1b and DoE-shim auth-seam symmetry).

Tests:
  - WORKTREE_SCOPED_OPS derivation integrity: equals the set of keys in OP_KEY_SCOPE
    whose scope ∈ {common_dir, show_top}.
  - OP_KEY_SCOPE immutability: assignment raises TypeError (MappingProxyType).
  - Top-level package importability: both op-scope names and token readers importable
    from coordinator_core.
  - Spot-asserts on known members of WORKTREE_SCOPED_OPS (scoped ops IN) and known
    non-members (central/none ops NOT IN).
  - __all__ membership: read_token and read_token_ro declared in package __all__.

Spec backlink: docs/decisions/2026-07-04-coordinator-core-global-multiplex-topology.md § AC-1b
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from coordinator_core.ipc import OP_KEY_SCOPE, WORKTREE_SCOPED_OPS, _OP_KEY_SCOPE


# ---------------------------------------------------------------------------
# Derivation integrity
# ---------------------------------------------------------------------------

def test_worktree_scoped_ops_derivation():
    """WORKTREE_SCOPED_OPS must equal the set derived from _OP_KEY_SCOPE at import time."""
    expected = frozenset(
        op for op, scope in _OP_KEY_SCOPE.items() if scope in ("common_dir", "show_top")
    )
    assert WORKTREE_SCOPED_OPS == expected


# ---------------------------------------------------------------------------
# Immutability
# ---------------------------------------------------------------------------

def test_deliverable_rollup_is_common_dir_scoped():
    """deliverable.rollup MUST be common_dir-keyed — it resolves DR-207 spine edges over
    main-worktree-rooted state/, so dispatch must supply the worktree common_dir. A missing
    keying entry silently degrades it to central-scope (repo_root=None → empty for every
    deliverable); the command-type smoke caught exactly that regression at execute time.
    Spec: docs/plans/2026-07-06-agent-klabauter-deliverable-spine-factsupply-op.md § C2/C3."""
    assert _OP_KEY_SCOPE.get("deliverable.rollup") == "common_dir"
    assert "deliverable.rollup" in WORKTREE_SCOPED_OPS


def test_records_query_is_common_dir_scoped():
    """records.query MUST be common_dir-keyed — it reads main-worktree-rooted project records,
    so the real transport (coordinator_core.invoke) must inject repo_root. A missing keying entry
    falls the op through to scope "none" → repo_root=None → the handler's empty-payload branch,
    which turns every downstream gate (DoE assert-no-terminal-plans / audit-roadmap stub-coverage)
    into a silent dead false-passer. The differential parity suite drives the handler with an
    explicit fixture root on both sides and never exercises invoke scope-registration, so this
    membership assert is the ONLY regression that guards the real-transport path.
    Cross-repo memo: cross-repo/inbox/2026-07-06-strang-11-records-query-repo-root-not-injected.md."""
    assert _OP_KEY_SCOPE.get("records.query") == "common_dir"
    assert "records.query" in WORKTREE_SCOPED_OPS


def test_op_key_scope_is_immutable():
    """OP_KEY_SCOPE is a MappingProxyType — assignment must raise TypeError."""
    with pytest.raises(TypeError):
        OP_KEY_SCOPE["ping"] = "x"  # type: ignore[index]


# ---------------------------------------------------------------------------
# Top-level package importability
# ---------------------------------------------------------------------------

def test_top_level_package_importable():
    """Both op-scope names must be importable directly from the coordinator_core package."""
    from coordinator_core import OP_KEY_SCOPE as pkg_scope, WORKTREE_SCOPED_OPS as pkg_scoped
    # Verify identity — same objects, not copies.
    assert pkg_scope is OP_KEY_SCOPE
    assert pkg_scoped is WORKTREE_SCOPED_OPS


# ---------------------------------------------------------------------------
# Auth-seam token reader parity (DoE-shim auth-seam consumer symmetry)
# ---------------------------------------------------------------------------

def test_token_readers_top_level_importable():
    """read_token and read_token_ro must be importable directly from coordinator_core."""
    from coordinator_core import read_token as pkg_read_token, read_token_ro as pkg_read_token_ro
    from coordinator_core.authz.token import read_token, read_token_ro
    # Verify identity — same callables, not copies.
    assert pkg_read_token is read_token
    assert pkg_read_token_ro is read_token_ro


def test_token_readers_in_dunder_all():
    """read_token and read_token_ro must be declared in coordinator_core.__all__."""
    import coordinator_core
    assert "read_token" in coordinator_core.__all__
    assert "read_token_ro" in coordinator_core.__all__


# ---------------------------------------------------------------------------
# Spot-asserts — known members (scoped) and non-members (central / none)
# ---------------------------------------------------------------------------

def test_known_scoped_ops_in_worktree_scoped_ops():
    """Known worktree-scoped ops must be members of WORKTREE_SCOPED_OPS."""
    assert "ci.run_pip_audit" in WORKTREE_SCOPED_OPS
    # handoff.has_live_children -- DELETED 2026-08-27 (kill ledger K-113).
    # Its scope row went with it; the remaining three still pin the contract.
    assert "hooks.nudge_foreground_agent_dispatch" in WORKTREE_SCOPED_OPS
    assert "hooks.nudge_em_code_dispatch" in WORKTREE_SCOPED_OPS


def test_known_non_scoped_ops_not_in_worktree_scoped_ops():
    """Known none-scoped ops must NOT be members of WORKTREE_SCOPED_OPS."""
    assert "ping" not in WORKTREE_SCOPED_OPS
    assert "hooks.suggest_sonnet_research" not in WORKTREE_SCOPED_OPS


def test_per_repo_state_writers_are_common_dir_scoped():
    """goal.append must be common_dir-scoped (2026-07-07 cutover).

    Prior to 2026-07-07 this was classified "central" — bypassing the per-request
    repo key entirely. The per-repo-emission-cutover plan (chunk C3) reclassified it
    to "common_dir" so the calling repo's _origin_worktree is used to derive the
    per-repo state root. It REQUIRES _origin_worktree and appears in
    WORKTREE_SCOPED_OPS. A regression here would silently route it to
    repo_root=None and re-introduce the hardlocked-to-~/.claude bug.

    `artifact.emit`, `emit.cadence`, and the readerless backlog-depth recorder were
    pinned here too until they were CUT (see docs/problems/2026-08-22-artifact-emit-
    cannot-be-earned-back-in-its-current-shape.md and the backlog-history shard
    gravestone under docs/decisions/). The surviving writer keeps the invariant.
    Spec: docs/plans/2026-07-07-per-repo-emission-cutover.md § C3 / AC1
    """
    assert _OP_KEY_SCOPE.get("goal.append") == "common_dir"
    assert "goal.append" in WORKTREE_SCOPED_OPS


def test_cut_emission_ops_have_no_scope_entry():
    """The CUT emission ops must leave no scope row behind.

    A stale `_OP_KEY_SCOPE` entry for a deleted op is not inert: it is the shape a
    future re-registration would silently inherit, and it makes the roster read as
    though the op still exists. Removal lands in the same commit as the op.
    """
    for op in ("artifact.emit", "emit.cadence", "emission.publish"):
        assert _OP_KEY_SCOPE.get(op) is None, f"{op} still carries a scope row"
        assert op not in WORKTREE_SCOPED_OPS


# ---------------------------------------------------------------------------
# DR-279 blast-radius table pinning
# ---------------------------------------------------------------------------

_DR_279_PATH = (
    Path(__file__).resolve().parents[2]
    / "docs" / "decisions" / "DR-279-repo-on-a-none-scoped-op-fails-loud.md"
)


def _dr_279_enumerated_ops() -> frozenset[str]:
    """Parse the whitespace-delimited op table out of DR-279's fenced code block.

    The table lives inside a single ``` ... ``` block under the "## Blast radius"
    heading, whitespace-column-aligned prose (not one-per-line) — split on any
    run of whitespace rather than assuming a delimiter.
    """
    text = _DR_279_PATH.read_text(encoding="utf-8")
    match = re.search(r"## Blast radius.*?```\n(.*?)```", text, re.DOTALL)
    assert match, "DR-279's blast-radius fenced code block not found — doc structure changed"
    return frozenset(match.group(1).split())


# ---------------------------------------------------------------------------
# Stale-row consistency gate (2026-08-16, K-005 chain_ancestry_waivers.reap
# cleanup) — every _OP_KEY_SCOPE key must resolve to a REGISTERED op.
# ---------------------------------------------------------------------------

# Deliberately-reserved keys with no corresponding registered op. Add an entry
# here — with a comment naming why — rather than loosening the assertion below.
#
# coverage.gate / coverage.halt_on_uncovered: BOTH ops' owning module
# (coordinator_core/ops/coverage_gate.py) was deleted by K-001
# (state/kill-ledger.md) — genuinely dead, same class as the
# chain_ancestry_waivers.reap row this test exists to catch. NOT removed from
# _OP_KEY_SCOPE here because a DIFFERENT checked-in test,
# coordinator_core/tests/test_op_classification_manifest.py::
# test_manifest_op_keys_resolve_in_the_scope_table, asserts every op-key cell
# in the historical audit manifest
# (state/audits/2026-07-22-command-payload-inventory/op-classification.tsv)
# resolves in _OP_KEY_SCOPE — and that manifest's row 25 still cites
# "coverage.halt_on_uncovered" as its op-key. Removing these two rows makes
# THAT test fail (verified: it passes at the pre-this-change merge-base and
# fails only after the removal). Reconciling the audit manifest itself is a
# separate, out-of-scope decision (whether/how to retire a historical audit
# artifact's row) — flagged to the dispatching EM rather than resolved here.
_SCOPE_TABLE_ALLOWLIST: frozenset[str] = frozenset(
    {"coverage.gate", "coverage.halt_on_uncovered"}
)


# Converse direction (every registered op has a scope row) is INTENTIONALLY
# NOT asserted here: op_scopes.py's own module docstring documents that the
# absent-entry default ("none") is a valid, deliberate classification for
# unclassified/test-only ops — the docstring's own words are "Default for an
# op NOT in this table: 'none' ... All production ops are listed explicitly;
# a missing entry is an oversight, not a silent promotion to
# working-tree-scoped". Enforcing raw membership both ways would make every
# newly-registered op fail this test at REGISTRATION time (before its author
# has had a chance to classify it), which is a worse failure mode than the
# one this gate exists to close — the stale-row direction above is the one
# with no legitimate exception; the missing-row direction has one
# (unclassified/test-only ops), so it stays advisory (existing coverage:
# test_op_classification_manifest.py / the registration-quad check already
# audit new-op completeness at review time, not import time).


def test_dr_279_blast_radius_table_matches_live_registry():
    """DR-279's hand-copied 73-op enumeration must equal the live registry's none-scoped ops.

    The table was presented as "enumerated from the live
    registry... not guessed" but had no test pinning it to that registry, so it could
    drift silently exactly like the op docstrings C10 swept. This test re-derives the
    same set the DR's own enumeration methodology describes (every op in the eager
    `_REGISTRY` whose `OP_KEY_SCOPE.get(op, "none")` resolves to "none") and asserts
    equality with the doc's parsed table. A failure here means either a new/removed op
    changed the none-scoped set, or the op was reclassified — in either case DR-279's
    prose table needs a matching update, not silent drift.
    """
    import coordinator_core.ops

    # Populate the registry here rather than borrowing whatever a sibling test
    # module imported first — see the sibling test's Blind spots note: the bare
    # package import registers nothing since lazy-only registration landed.
    coordinator_core.ops._eager_import_all()
    from coordinator_core.ipc import _REGISTRY

    live_none_scoped = frozenset(
        op for op in _REGISTRY if OP_KEY_SCOPE.get(op, "none") == "none"
    )
    doc_enumerated = _dr_279_enumerated_ops()
    assert doc_enumerated == live_none_scoped, (
        "DR-279's blast-radius table has drifted from the live registry.\n"
        f"  In doc but not live registry: {sorted(doc_enumerated - live_none_scoped)}\n"
        f"  In live registry but not doc: {sorted(live_none_scoped - doc_enumerated)}\n"
        "  Update docs/decisions/DR-279-repo-on-a-none-scoped-op-fails-loud.md's "
        "'Blast radius' table to match."
    )


# --- Scope-table coverage: no dispatchable op may fall to the default -------
#
# `resolve_op_repo_key` and `baton_assemble.apply` both read the scope as
# `OP_KEY_SCOPE.get(op, "none")`. That default is the documented rule for an
# unclassified op, and it cannot tell "assigned none" from "never classified":
# a dispatchable op missing from the table is silently treated as touching no
# repo state, and runs without a concurrency partition key instead of raising.
#
# Nothing catches that at runtime by design, so it is pinned here. The gap is
# a table edit away at all times -- an op added to OP_MODULE_MAP without a
# scope row -- and the failure it produces is a partitioning bug, not an
# error. Prompted by `push.outstanding`, which reached the published engine
# with neither half and made the defaulted lookup print a scope nobody had
# assigned (2026-08-26, coordinator-content-repo-94; see
# `coordinator_core/invoke/__main__.py`'s --repo arg-scope check, now gated on
# `_registry_map.resolves()`).


def test_every_dispatchable_op_is_scope_classified():
    """Every op in OP_MODULE_MAP must carry an explicit OP_KEY_SCOPE row."""
    from coordinator_core.ops._registry_map import OP_MODULE_MAP

    unclassified = sorted(set(OP_MODULE_MAP) - set(OP_KEY_SCOPE))
    assert not unclassified, (
        "dispatchable op(s) absent from OP_KEY_SCOPE, so `OP_KEY_SCOPE.get(op, "
        '"none")` silently scopes them to no repo key: %s' % unclassified
    )


def test_registry_map_has_no_duplicate_op_keys():
    """A duplicated key is invisible at runtime -- the later row wins -- so it
    survives review and merges cleanly from both sides. The machine-a merge left
    `push.outstanding` in twice (fixed 2026-08-26); this reads the source text
    because the parsed dict cannot show what it collapsed."""
    import re
    from pathlib import Path

    from coordinator_core.ops import _registry_map

    source = Path(_registry_map.__file__).read_text(encoding="utf-8")
    keys = re.findall(r'^\s+"([^"]+)":\s+"coordinator_core\.', source, re.M)
    duplicates = sorted({k for k in keys if keys.count(k) > 1})
    assert not duplicates, "duplicate OP_MODULE_MAP key(s): %s" % duplicates
