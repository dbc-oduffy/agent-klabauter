
from coordinator_core.ops.dispatch_emit.bg_isolation import INBAND_CLAUSE
from coordinator_core.backlog_grind_assemble.readers_blitz import (
    _DONE_SUMMARY_CONSTRAINT_TEMPLATE as _BLITZ_DONE_SUMMARY,
    _FOOTPRINT_CONSTRAINT_TEMPLATE as _BLITZ_FOOTPRINT,
)
from coordinator_core.backlog_grind_assemble.readers_mise import (
    _DONE_SUMMARY_CONSTRAINT_TEMPLATE as _MISE_DONE_SUMMARY,
    _FOOTPRINT_CONSTRAINT_TEMPLATE as _MISE_FOOTPRINT,
    _SELF_VERIFY_CONSTRAINT as _MISE_SELF_VERIFY,
)
from coordinator_core.executor_return_contract import (
    FOOTPRINT_CONSTRAINT_TEMPLATE,
    done_summary_constraint,
    self_verify_constraint,
)


def test_footprint_constraint_template_matches_mise_verbatim():
    assert FOOTPRINT_CONSTRAINT_TEMPLATE == _MISE_FOOTPRINT


def test_footprint_constraint_template_matches_blitz_verbatim():
    assert FOOTPRINT_CONSTRAINT_TEMPLATE == _BLITZ_FOOTPRINT


def test_footprint_constraint_template_pinned_bytes():
    assert FOOTPRINT_CONSTRAINT_TEMPLATE == (
        "This footprint is the planned set of files, not a fence: [list]. "
        "Create and edit each of those files "
        "with Write/Edit: the write tools record the content fingerprint the "
        "commit checks. A file outside it that the work needs is created or "
        "edited with Write/Edit too, never skipped, and named in your DONE "
        "summary; STOP and report back via the DONE summary with status BLOCKED "
        "only when that path is edit-guarded (CLAUDE.md, AGENTS.md or another "
        "doctrine file) or a coordinator guard denies the write. Only when the harness denies the Write tool on a path in "
        "this footprint with \"Subagents should return findings as text\", write "
        "that path with a quoted Bash heredoc, never skip it, and name it in your "
        "report; a background-isolation refusal is not that denial and follows "
        "the in-band reply rule. A path already written with "
        "Write is never overwritten through Bash: the commit refuses that as "
        "blob drift. A coordinator guard's denial stays a stop. Never use sed, "
        "tee or redirection to edit. Bash stays correct for reading, searching "
        "and running tests. If a Bash write already happened, name those paths "
        "in your report. A declared path a CLI writes is claimed after the CLI "
        "exits with `coordinator-invoke dispatch.claim_cli_write "
        "'{\"run_id\":..,\"row_id\":..,\"path\":..,\"cli\":..,\"agent_id\":..}'`, "
        "never read back through Write."
    )


def test_footprint_constraint_routes_a_cli_written_path_to_the_claim_op():
    assert "dispatch.claim_cli_write" in FOOTPRINT_CONSTRAINT_TEMPLATE
    assert "Write it back unchanged" not in FOOTPRINT_CONSTRAINT_TEMPLATE


def test_footprint_constraint_names_the_write_tools_and_admits_harness_denied_heredoc():
    text = FOOTPRINT_CONSTRAINT_TEMPLATE
    assert "[list]" in text
    assert "MUST NOT create or modify any file" not in text
    assert "planned set of files, not a fence" in text
    assert "outside it that the work needs is created or edited with Write/Edit too" in text
    assert "only when that path is edit-guarded" in text
    assert "Write/Edit" in text
    assert "the harness denies the Write tool on a path in this footprint with" in text
    assert '"Subagents should return findings as text"' in text
    assert "quoted Bash heredoc, never skip it" in text
    assert "a background-isolation refusal is not that denial" in text
    assert "content fingerprint the commit checks" in text
    assert "blob drift" in text
    assert "A coordinator guard's denial stays a stop" in text
    assert "orphan" not in text
    assert "Bash stays correct for reading, searching and running tests" in text
    assert "If a Bash write already happened, name those paths in your report." in text


def test_self_verify_constraint_reproduces_mise_hand_dispatch_bytes():
    rendered = self_verify_constraint(commit_authority="the EM")
    assert rendered == _MISE_SELF_VERIFY


def test_self_verify_constraint_step_four_does_not_ban_the_step_two_git_read():
    rendered = self_verify_constraint(commit_authority="the EM")
    assert "you do not invoke git under any circumstance" not in rendered
    assert "git status --porcelain -- <footprint paths>" in rendered
    assert "Only the EM commits, once per wave" in rendered


def test_self_verify_constraint_emitted_path_names_named_authority():
    rendered = self_verify_constraint(
        commit_authority="the `coordinator:git-commit-agent` phase"
    )
    assert "leave it to the EM" not in rendered
    assert "Only the EM commits" not in rendered
    assert "Only the `coordinator:git-commit-agent` phase commits" in rendered
    assert (
        "leave it to the `coordinator:git-commit-agent` phase"
        in rendered
    )


def test_self_verify_constraint_deferred_verification_authority_defaults_to_commit_authority():
    rendered = self_verify_constraint(commit_authority="the EM")
    assert rendered == self_verify_constraint(
        commit_authority="the EM", deferred_verification_authority="the EM"
    )


def test_self_verify_constraint_splits_commit_and_deferred_verification_authority():
    rendered = self_verify_constraint(
        commit_authority="the `coordinator:git-commit-agent` phase",
        deferred_verification_authority=(
            "the `coordinator:git-commit-agent` phase and the terminal "
            "`coordinator:test-runner` phase"
        ),
    )
    assert (
        "Only the `coordinator:git-commit-agent` phase commits, once per wave"
        in rendered
    )
    assert (
        "Only the `coordinator:git-commit-agent` phase and the terminal "
        "`coordinator:test-runner` phase commits"
    ) not in rendered
    assert (
        "leave it to the `coordinator:git-commit-agent` phase and the "
        "terminal `coordinator:test-runner` phase"
        in rendered
    )


def test_done_summary_constraint_reproduces_mise_bytes():
    rendered = done_summary_constraint(
        output_path_template=(
            "state/queue-grind/mise/evidence/[run-id]/[item-id].done.md"
        ),
        extra_fields=(
            "changed-path list (from `git status --porcelain -- "
            "<footprint paths> | cut -c4-`)",
            "AC checklist (each criterion checked or note)",
            "footprint-scoped verification commands run + outcomes",
            (
                "any spec-named verification broader than your footprint "
                "that you deferred to the EM"
            ),
            "and any deviations from the spec",
        ),
    )
    assert rendered == _MISE_DONE_SUMMARY


def test_done_summary_constraint_reproduces_blitz_bytes():
    rendered = done_summary_constraint(
        output_path_template=(
            "state/queue-grind/bug/evidence/[run-id]/[item-id].done.md"
        ),
        extra_fields=(
            "the changed-path list (`files`)",
            "`before`/`after` snippets",
            "the verification result you observed",
            "and any deviations from the recommended fix",
        ),
    )
    assert rendered == _BLITZ_DONE_SUMMARY


def test_done_summary_constraint_no_commit_sha_rule_present():
    rendered = done_summary_constraint(
        output_path_template="some/path.md",
        extra_fields=("a field",),
    )
    assert "Do not include a commit SHA" in rendered
    assert "still uncommitted when you write this summary" in rendered


def test_done_summary_constraint_reply_rule_names_own_path():
    rendered = done_summary_constraint(
        output_path_template="some/path.md",
        extra_fields=("a field",),
    )
    assert "Reply EXACTLY `<STATUS>: some/path.md`" in rendered
    assert "`DONE`, `PARTIAL`, or `BLOCKED`; the in-band form below is the one exception." in rendered


def test_done_summary_constraint_carries_inband_clause_exactly_once_after_every_tail():
    for kwargs in (
        {},
        {"gate_owed_reply": True, "checkpoint_path_template": "c.md"},
    ):
        rendered = done_summary_constraint(
            output_path_template="p.md", extra_fields=("f",), **kwargs
        )
        assert rendered.count(INBAND_CLAUSE) == 1
        assert rendered.endswith(INBAND_CLAUSE)
        assert rendered.index("Reply EXACTLY `<STATUS>: p.md`") < rendered.index(INBAND_CLAUSE)


def test_done_summary_constraint_checkpoint_is_additive_and_default_off():
    base = done_summary_constraint(output_path_template="p.md", extra_fields=("f",))
    on = done_summary_constraint(
        output_path_template="p.md",
        extra_fields=("f",),
        checkpoint_path_template="c.md",
    )
    assert "CHECKPOINT" not in base
    assert on.startswith(base.removesuffix(" " + INBAND_CLAUSE))
    assert "reply EXACTLY `CHECKPOINT: c.md`" in on
    assert "never a DONE" in on


def test_done_summary_constraint_gate_owed_reply_is_additive_and_default_off():
    base = done_summary_constraint(output_path_template="p.md", extra_fields=("f",))
    off = done_summary_constraint(
        output_path_template="p.md", extra_fields=("f",), gate_owed_reply=False
    )
    on = done_summary_constraint(
        output_path_template="p.md", extra_fields=("f",), gate_owed_reply=True
    )
    assert off == base
    assert on.startswith(base.removesuffix(" " + INBAND_CLAUSE))
    assert "second line of the reply" not in base
    assert "When the summary carries a `gate-blocker:` line" in on
    assert "second line of the reply" in on
