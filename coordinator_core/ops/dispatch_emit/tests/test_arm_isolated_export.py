"""Arm fix builds happen in the live tree as the arm's own hunks, with no exported tree."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import emit


def test_every_arm_brief_builds_in_the_live_tree_and_names_no_export():
    clause = emit._isolated_arm_build_clause()
    assert "Build in the live tree" in clause
    assert "Clone, export or copy no tree." in clause
    assert not hasattr(emit, "_LANDING_EXPORT_MODULE")


def test_a_row_whose_acceptance_names_a_commit_may_replay_it_in_its_own_scratch():
    """example-retrieval-repo 364c8e: a blanket ban on exports contradicted a row that required a pinned-base replay."""
    clause = emit._isolated_arm_build_clause()
    assert "acceptance requires a check at a named commit" in clause
    assert "`git archive`" in clause and "row-owned scratch directory" in clause
    assert "bar the pinned replay" in emit._foreign_red_clause()
