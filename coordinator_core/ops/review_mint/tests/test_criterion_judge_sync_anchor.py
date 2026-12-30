"""criterion_judge_brief tells the judge to rule a sync criterion against the recorded upstream sha."""

from coordinator_core.ops.review_mint.execute_review import criterion_judge_brief, sync_anchor_clause
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _judge_review

_SCHEMAS = {**_STAGE_SCHEMAS, "judge-result": {"type": "object"}}
_BASE = dict(plan_path="docs/plans/example.md", run_base_sha="a" * 40)


def test_clause_names_the_cli_with_the_briefs_repo_root():
    prompt, _ = criterion_judge_brief(
        _judge_review(), stage_schemas=_SCHEMAS, repo_root="/work/the-repo", **_BASE
    )
    assert "coordinator_core.ops.dispatch_emit.sync_anchor" in prompt
    assert "--root '/work/the-repo'" in prompt
    assert "met when the anchor reads reached, even if upstream has since advanced" in prompt


def test_clause_keeps_plan_path_slot_count():
    plain, _ = criterion_judge_brief(_judge_review(), stage_schemas=_SCHEMAS, **_BASE)
    prompt, _ = criterion_judge_brief(
        _judge_review(), stage_schemas=_SCHEMAS, repo_root="/work/the-repo", **_BASE
    )
    assert plain.count(_BASE["plan_path"]) >= 2
    assert prompt.count(_BASE["plan_path"]) == plain.count(_BASE["plan_path"])


def test_no_repo_root_leaves_the_prompt_byte_identical():
    review = _judge_review()
    plain, _ = criterion_judge_brief(review, stage_schemas=_SCHEMAS, **_BASE)
    assert "Sync anchors" not in plain
    rooted, _ = criterion_judge_brief(review, stage_schemas=_SCHEMAS, repo_root="/r", **_BASE)
    assert rooted.startswith(plain)
    assert rooted[len(plain):] == sync_anchor_clause("/r")
