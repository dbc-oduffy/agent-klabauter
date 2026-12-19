"""Arm fix builds happen in the live tree as the arm's own hunks, with no exported tree."""

from __future__ import annotations

from coordinator_core.ops.dispatch_emit import emit


def test_every_arm_brief_builds_in_the_live_tree_and_names_no_export():
    clause = emit._isolated_arm_build_clause()
    assert "Build in the live tree" in clause
    assert "Clone, export or copy no tree." in clause
    assert not hasattr(emit, "_LANDING_EXPORT_MODULE")


def test_a_row_whose_acceptance_names_a_commit_reads_it_and_names_no_second_tree():
    """Example-Game-Repo 16e866: the clause named baseline-export, which refuses every sha, after a hand archive was denied."""
    clause = emit._isolated_arm_build_clause()
    assert "`git show <commit>:<path>`" in clause and "acceptance needs a second tree" in clause
    assert "baseline-export --sha" not in clause
    assert "pinned replay" not in emit._foreign_red_clause()


def test_the_route_the_clause_names_is_one_the_subagent_clone_guard_admits():
    """Example-Game-Repo 16e866: the clause sent a subagent to `git archive | tar`, which the guard denies."""
    from coordinator_core.bash_guards import block_clone_shaped_cruft as guard

    clause = emit._isolated_arm_build_clause()
    subagent = {"tool_name": "Bash", "agent_id": "a1", "agent_type": "coordinator:executor"}
    told = "git show 033dcb4d47:Source/T5.cpp"
    assert "git show <commit>:<path>" in clause
    assert guard.check({**subagent, "tool_input": {"command": told}}) is None
    by_hand = "git archive 033dcb4d47 | tar -x -C /tmp/b"
    assert guard.check({**subagent, "tool_input": {"command": by_hand}}) is not None
