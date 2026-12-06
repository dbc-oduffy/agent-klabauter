
from __future__ import annotations

from typing import Any, Dict

import pytest

from coordinator_core.bash_guards import (
    block_reviewer_bash_outside_allowlist as guard,
)
from coordinator_core.guard_messages.alternative_record import (
    AlternativeRecord,
    Audience,
    EscalationRoute,
    Override,
)
from coordinator_core.guard_messages.render import render
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path

pytestmark = pytest.mark.complete

_record_check = guard.check


@pytest.fixture(autouse=True)
def _render_records_as_em(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        guard, "check", lambda payload, *a, **kw: envelope_of(_record_check(payload, *a, **kw))
    )


@pytest.fixture(autouse=True)
def _stub_roster_absence_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "is_confined_by_roster_absence", lambda effective_type: False)

# SSOT confined-findings-agent type string, per _helpers._CONFINED_FINDINGS_AGENTS.
_CONFINED_TYPE = "coordinator:code-reviewer"
_NON_CONFINED_TYPE = "coordinator:enricher"

_AGENT_KLABAUTER_ABS_PATH = "/x/agent-klabauter/coordinator/bin/coordinator-doc-new.py"


def _payload(
    command, agent_id: str = "deadbeef0123", agent_type=None, session_id: str = "sess1", tool_name: str = "Bash"
):
    p = {
        "tool_name": tool_name,
        "tool_input": {"command": command},
        "session_id": session_id,
        "cwd": None,
    }
    if agent_id is not None:
        p["agent_id"] = agent_id
    if agent_type is not None:
        p["agent_type"] = agent_type
    return p


def _confine(monkeypatch, subagent_type=_CONFINED_TYPE) -> None:
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(
        guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123"
    )
    monkeypatch.setattr(
        guard,
        "_read_backpointer_subagent_type",
        lambda git_root, agent_id, **kw: subagent_type,
    )


def test_non_bash_tool_allows() -> None:
    payload = {"tool_name": "Write", "tool_input": {"command": "rm -rf /"}}
    assert guard.check(payload) is None


def test_no_agent_id_allows() -> None:
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf /"},
        "session_id": "sess1",
    }
    assert guard.check(payload) is None


def test_non_confined_agent_type_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch, subagent_type="")
    payload = _payload("rm -rf /", agent_type=_NON_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_confined_absolute_path_invocation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f"{_AGENT_KLABAUTER_ABS_PATH} --type review-findings --plan p.md"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_confined_python3_prefixed_invocation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f"python3 {_AGENT_KLABAUTER_ABS_PATH} --type review-findings"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_confined_legacy_bareword_invocation_still_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    payload = _payload(
        "coordinator-doc-new --type review-findings", agent_type=_CONFINED_TYPE
    )
    assert guard.check(payload) is None


def test_confined_type_arg_at_end_of_command_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    # Exercises the _REQUIRED_TYPE_ARG_END branch (cmd.endswith(...)),
    # distinct from the _REQUIRED_TYPE_ARG_MID substring branch.
    _confine(monkeypatch)
    payload = _payload(
        f"{_AGENT_KLABAUTER_ABS_PATH} --type review-findings", agent_type=_CONFINED_TYPE
    )
    assert guard.check(payload) is None


def test_confined_review_probe_scaffold_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    for cmd in (
        f"{_AGENT_KLABAUTER_ABS_PATH} --type review-probe",
        f"python3 {_AGENT_KLABAUTER_ABS_PATH} --type review-probe",
    ):
        assert guard.check(_payload(cmd, agent_type=_CONFINED_TYPE)) is None


@pytest.mark.parametrize("out_form", ["--out /tmp/x.py", "--out=/tmp/x.py"])
def test_confined_review_probe_with_out_denies(monkeypatch: pytest.MonkeyPatch, out_form) -> None:
    _confine(monkeypatch)
    cmd = f"{_AGENT_KLABAUTER_ABS_PATH} --type review-probe {out_form}"
    result = guard.check(_payload(cmd, agent_type=_CONFINED_TYPE))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "--out" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_confined_review_probe_word_boundary_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f"{_AGENT_KLABAUTER_ABS_PATH} --type review-probeXYZ"
    result = guard.check(_payload(cmd, agent_type=_CONFINED_TYPE))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_bash_prefixed_invocation_now_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f"bash {_AGENT_KLABAUTER_ABS_PATH} --type review-findings"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "bash" in reason
    assert _AGENT_KLABAUTER_ABS_PATH in reason


def test_metacharacter_command_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f"{_AGENT_KLABAUTER_ABS_PATH} --type review-findings; rm -rf /"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        "shell-chaining metacharacter"
        in result["hookSpecificOutput"]["permissionDecisionReason"]
    )


def test_missing_type_arg_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    payload = _payload(_AGENT_KLABAUTER_ABS_PATH, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        "--type review-findings"
        in result["hookSpecificOutput"]["permissionDecisionReason"]
    )


def test_word_boundary_violation_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f"{_AGENT_KLABAUTER_ABS_PATH} --type review-findingsXYZ"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_empty_command_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    payload = _payload("", agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        "command could not be parsed"
        in result["hookSpecificOutput"]["permissionDecisionReason"]
    )


def test_arbitrary_command_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    payload = _payload("rm -rf /", agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_python3_prefixed_lookalike_suffix_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = "python3 evil-coordinator-doc-new --type review-findings"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "evil-coordinator-doc-new" in reason


def test_unprefixed_lookalike_suffix_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = "evil-coordinator-doc-new --type review-findings"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_windows_path_prefixed_invocation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = r"C:\agent-klabauter\coordinator\bin\coordinator-doc-new --type review-findings"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_bin_relative_path_invocation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = "bin/coordinator-doc-new --type review-findings"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_confined_quoted_absolute_path_invocation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f'"{_AGENT_KLABAUTER_ABS_PATH}" --type review-findings'
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_confined_quoted_var_expanded_path_invocation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = (
        '"${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}'
        '/bin/coordinator-doc-new" --type review-findings'
    )
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_confined_python3_quoted_path_invocation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f'python3 "{_AGENT_KLABAUTER_ABS_PATH}" --type review-findings'
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_confined_single_quoted_path_invocation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = f"'{_AGENT_KLABAUTER_ABS_PATH}' --type review-findings"
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None


def test_quoted_non_allowlisted_binary_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = '"/usr/bin/whoami" -la'
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_quoted_metacharacter_injection_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    cmd = '"; rm -rf" --type review-findings'
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        "not coordinator-doc-new"
        in result["hookSpecificOutput"]["permissionDecisionReason"]
    )


def test_grep_double_quoted_pipe_alternation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow('grep -n "A|B" file', monkeypatch)


def test_git_log_single_quoted_format_pipe_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git log --format='%h|%s'", monkeypatch)


def test_grep_double_quoted_semicolon_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow('grep -c ";" file', monkeypatch)


def test_grep_unquoted_pipe_alternation_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("grep -n A|B file", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_grep_escaped_unquoted_redirect_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow(r"grep foo \> bar", monkeypatch)


def test_grep_command_substitution_inside_double_quotes_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny('grep "$(whoami)" file', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_grep_backtick_inside_single_quotes_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("grep 'a`b' file", monkeypatch)


def test_unterminated_double_quote_denies_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny('grep foo "unterminated', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "unbalanced/unterminated quote" in reason


def test_unterminated_single_quote_denies_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("grep foo 'unterminated", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "unbalanced/unterminated quote" in reason


def test_newline_in_command_denies_regardless_of_quoting(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny('grep "foo\nbar" file', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_nested_mixed_quoting_concatenation_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow('grep a"|"b file', monkeypatch)


def test_quote_adjacent_unquoted_pipe_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("grep 'a'|'b' file", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_quote_adjacent_unquoted_pipe_after_double_quote_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny('grep "a"|b file', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_ansi_c_quoting_escaped_apostrophe_denies_pinned_limitation(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny(r"grep $'a\'; rm -rf /'", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_backslash_newline_line_continuation_denies_unconditionally(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("grep foo \\\nbar", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_trailing_lone_unquoted_backslash_denies_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("grep foo \\", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "unquoted backslash" in reason


def test_unterminated_double_quote_names_offset_and_offers_corrected_command(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny('grep foo "unterminated', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "unbalanced/unterminated quote" in reason
    assert "unmatched \" opens at character 9" in reason
    assert "'grep foo \"unterminated\"'" in reason


def test_unterminated_single_quote_names_offset_and_offers_corrected_command(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("grep foo 'unterminated", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "unbalanced/unterminated quote" in reason
    assert "unmatched ' opens at character 9" in reason
    assert '"grep foo \'unterminated\'"' in reason


def test_unterminated_quote_corrected_command_actually_tokenizes(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards._command_tokenizer import tokenize_full_command

    original = 'grep foo "unterminated'
    assert tokenize_full_command(original) is None
    corrected = original + '"'
    assert tokenize_full_command(corrected) == ["grep", "foo", "unterminated"]


def test_unterminated_quote_corrected_command_survives_200_char_truncation(monkeypatch: pytest.MonkeyPatch) -> None:
    long_prefix = "grep " + ("x" * 250) + " \"unterminated"
    result = _deny(long_prefix, monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "unbalanced/unterminated quote" in reason
    assert '..."\'' in reason, (
        "corrected command lost its closing quote to truncation: %r" % reason
    )


def test_trailing_backslash_offers_corrected_command(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("grep foo \\", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "unquoted backslash" in reason
    assert "'grep foo '" in reason


def test_trailing_backslash_corrected_command_actually_tokenizes(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards._command_tokenizer import tokenize_full_command

    original = "grep foo \\"
    assert tokenize_full_command(original) is None
    corrected = original[:-1]
    assert tokenize_full_command(corrected) == ["grep", "foo"]


def test_empty_command_deny_reason_names_the_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    payload = _payload("", agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "could not be parsed" in reason
    assert "Resend the Bash call with a non-empty command" in reason


def test_deny_reason_offers_resolved_absolute_path_form(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    payload = _payload("curl https://evil.example/x", agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "<agent-klabauter-live-root>/coordinator/bin/coordinator-doc-new.py" in reason
    assert "python3 <agent-klabauter-live-root>/coordinator/bin/coordinator-doc-new.py" in reason
    assert "  bin/coordinator-doc-new --type review-findings ...\n" not in reason
    assert "bash /abs/path/to/coordinator-doc-new" not in reason
    assert "  coordinator-doc-new --type review-findings ...\n" not in reason


def _allow(cmd: str, monkeypatch) -> None:
    _confine(monkeypatch)
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    assert guard.check(payload) is None, f"expected allow for: {cmd!r}"


def _deny(cmd: str, monkeypatch) -> Dict[str, Any]:
    _confine(monkeypatch)
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None, f"expected deny for: {cmd!r}"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    return result


def test_git_show_sha_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git show abc1234", monkeypatch)


def test_git_diff_head_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git diff HEAD~1", monkeypatch)


def test_git_log_oneline_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git log --oneline -5", monkeypatch)


def test_git_show_stat_sha_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git show --stat abc1234", monkeypatch)


def test_ls_directory_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("ls coordinator_core", monkeypatch)


def test_cat_file_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("cat pyproject.toml", monkeypatch)


def test_find_name_pattern_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("find . -name '*.py'", monkeypatch)


def test_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git commit -m x", monkeypatch)


def test_git_push_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git push", monkeypatch)


def test_git_add_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git add .", monkeypatch)


def test_git_checkout_branch_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git checkout -b y", monkeypatch)


def test_git_dash_c_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git -C /tmp commit -m x", monkeypatch)


def test_git_config_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git config user.name x", monkeypatch)


def test_git_stash_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git stash", monkeypatch)


def test_find_delete_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("find . -delete", monkeypatch)


def test_find_exec_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("find . -exec rm {} ;", monkeypatch)


def test_git_show_piped_to_tee_denies_metacharacter(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show abc1234 | tee out", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_git_diff_redirected_denies_metacharacter(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git diff > /tmp/d", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_cat_and_rm_chained_denies_metacharacter(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("cat x && rm y", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_ls_semicolon_git_push_denies_metacharacter(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("ls; git push", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_rm_rf_unknown_binary_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("rm -rf /", monkeypatch)


def test_curl_unknown_binary_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("curl https://evil.example/x", monkeypatch)


def test_python3_script_unknown_binary_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("python3 foo.py", monkeypatch)


def test_git_suffix_bypass_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("evil-git show", monkeypatch)


def test_ls_suffix_bypass_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("notls", monkeypatch)


def test_grep_recursive_search_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow('grep -rn "foo" coordinator_core', monkeypatch)


def test_grep_suffix_bypass_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("grepfoo bar", monkeypatch)


def test_grep_redirected_denies_metacharacter(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("grep foo bar > out.txt", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_git_show_output_equals_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show --output=/tmp/x abc123", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--output=/tmp/x" in reason


def test_git_show_output_space_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show --output /tmp/x abc123", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--output" in reason


def test_git_log_output_equals_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git log --output=/tmp/x", monkeypatch)


def test_git_diff_output_equals_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git diff --output=/tmp/x", monkeypatch)


def test_git_show_dash_o_attached_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show -o/tmp/x abc123", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "-o/tmp/x" in reason


def test_git_show_dash_o_space_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show -o /tmp/x abc123", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "-o" in reason


def test_git_show_ext_diff_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show --ext-diff HEAD", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--ext-diff" in reason


def test_git_show_output_attached_no_equals_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show --output/tmp/x abc", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--output/tmp/x" in reason


def test_git_log_output_attached_no_equals_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git log --output/tmp/x", monkeypatch)


def test_git_diff_output_attached_no_equals_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git diff --output/tmp/x", monkeypatch)


def test_git_dash_c_core_pager_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git -c core.pager=evil log", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "-c" in reason


def test_git_dash_c_diff_command_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git -c diff.x.command=evil show HEAD", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "-c" in reason


def test_git_exec_path_equals_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git --exec-path=/tmp/evil show HEAD", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--exec-path" in reason


def test_git_exec_path_space_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git --exec-path /tmp/evil show HEAD", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--exec-path" in reason


def test_git_paginate_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git --paginate log", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--paginate" in reason


def test_git_dash_p_global_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git -p log", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "-p" in reason


def test_git_namespace_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git --namespace foo show", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--namespace" in reason


def test_git_config_env_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git --config-env=x=y log", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--config-env" in reason


def test_git_log_dash_p_subcommand_position_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git log -p", monkeypatch)


def test_git_log_dash_p_dash_5_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git log -p -5", monkeypatch)


def test_git_show_stat_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git show --stat abc1234", monkeypatch)


def test_git_diff_name_only_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git diff --name-only HEAD~1", monkeypatch)


def test_git_log_oneline_dash_5_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git log --oneline -5", monkeypatch)


def test_git_log_format_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git log --format=%H", monkeypatch)


def test_git_show_output_indicator_new_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git show --output-indicator-new=X abc1234", monkeypatch)


def test_git_show_output_indicator_old_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git show --output-indicator-old=X abc1234", monkeypatch)


def test_git_show_output_indicator_context_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git show --output-indicator-context=X abc1234", monkeypatch)


def test_git_dash_capital_c_path_show_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git -C /some/path show abc1234", monkeypatch)


def test_git_no_pager_log_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git --no-pager log", monkeypatch)


def test_git_no_optional_locks_log_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git --no-optional-locks log --oneline -1", monkeypatch)


def test_git_no_optional_locks_status_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git --no-optional-locks status", monkeypatch)


def test_git_dash_c_config_injection_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git -c core.pager=evil log", monkeypatch)


def test_git_dir_equals_status_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git --git-dir=/x/.git status", monkeypatch)


def test_git_log_double_dash_output_pathspec_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git log -- --output=weird-filename", monkeypatch)


# ---------------------------------------------------------------------------
# C3 gap audit (2026-07-27, docs/plans/2026-07-27-structural-policy-enforcement.md
# chunk C3): AC5 oracle audit against the CURRENT hardcoded enforcement
# surface -- ADDITIVE ONLY, no existing assertion touched. Each block below
# closes one genuinely-missing case found by cross-referencing the module's
# enforcement surface against the pre-existing 99-test suite above; see the
# executor's return message for the full audit table (surface item ->
# covered-by-test-name, or GAP -> test added here).
# ---------------------------------------------------------------------------


def test_git_status_bare_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git status", monkeypatch)


def test_git_blame_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git blame file.py", monkeypatch)


def test_git_ls_files_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git ls-files", monkeypatch)


def test_git_rev_parse_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git rev-parse HEAD", monkeypatch)


def test_git_describe_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git describe --tags", monkeypatch)


# ---- Gap: --work-tree global option (only -C/--git-dir/--no-pager had
# direct allow coverage; --work-tree, also in _GIT_VALUE_TAKING_OPTIONS,
# had none). ----


def test_git_work_tree_equals_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git --work-tree=/x/wt status", monkeypatch)


def test_git_work_tree_space_form_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git --work-tree /x/wt status", monkeypatch)


def test_head_file_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("head -n 20 pyproject.toml", monkeypatch)


def test_tail_file_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("tail -n 20 pyproject.toml", monkeypatch)


def test_wc_file_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("wc -l pyproject.toml", monkeypatch)


def test_file_binary_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow(
        "file coordinator_core/bash_guards/block_reviewer_bash_outside_allowlist.py",
        monkeypatch,
    )


def test_stat_file_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("stat pyproject.toml", monkeypatch)


# ---- Gap: 4 of the 9 metacharacters had no UNQUOTED-deny test at all
# (`;`, `&&`, `|`, `>` were covered; `||`, bare unquoted backtick, bare
# unquoted `$(`, `<`, and bare `&` were not -- command substitution was
# only exercised INSIDE double quotes, not standalone). ----


def test_double_pipe_unquoted_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git status || rm -rf /", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_bare_unquoted_backtick_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("cat `whoami`", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_bare_unquoted_command_substitution_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("cat $(whoami)", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_unquoted_less_than_redirect_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("cat < /etc/passwd", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_bare_unquoted_ampersand_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("cat pyproject.toml &", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


# ---- Gap: the OR-resolver's SECONDARY leg (subagent_type via the
# back-pointer chain) had no test where it alone -- not the payload's
# top-level agent_type -- carries the confined _CONFINED_FINDINGS_AGENTS
# literal. Every existing confined-case test set both agent_type AND the
# monkeypatched back-pointer to the confined type together. ----


def test_secondary_leg_backpointer_confinement_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch, subagent_type=_CONFINED_TYPE)
    payload = _payload("rm -rf /", agent_type=_NON_CONFINED_TYPE)
    result = guard.check(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---------------------------------------------------------------------------
# Divergence 8 (2026-07-28): quote-aware pipe-vs-data was already correct
# (see the "Quote-aware metacharacter gate" section above); the real false
# positives reported by two independent code-reviewer dispatches were (a) a
# top-level UNQUOTED pipe was an unconditional deny even when every segment
# was independently allowlisted (`git show <rev> | wc -c`), and (b) a plain
# `2>/dev/null` redirect was an unconditional deny. Both are narrow
# carve-outs: a pipeline allows only when EVERY segment is independently
# Tier-A-allowlisted; a redirect allows only when it targets exactly
# /dev/null. Everything else -- command substitution, `;`/`&&`/`||`
# chaining into a non-allowlisted command, redirection to any other path,
# backgrounding -- is unchanged and still denies.
# ---------------------------------------------------------------------------


def test_git_show_piped_to_wc_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("git show abc1234:foo.py | wc -c", monkeypatch)


def test_find_piped_to_wc_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow('find . -name "*.py" | wc -l', monkeypatch)


def test_cat_piped_to_git_log_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("cat pyproject.toml | git log --format='%h'", monkeypatch)


def test_git_show_piped_to_tee_denies_non_allowlisted_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show abc1234 | tee out", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "pipeline segment" in reason
    assert "'tee out'" in reason


def test_git_show_piped_to_rm_denies_non_allowlisted_segment(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show abc1234 | rm -rf /", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "pipeline segment" in reason
    assert "'rm -rf /'" in reason


def test_double_pipe_still_denies_unconditionally(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git status || rm -rf /", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_grep_stderr_redirect_to_devnull_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("grep foo bar.py 2>/dev/null", monkeypatch)


def test_grep_stdout_redirect_to_devnull_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("grep foo bar.py >/dev/null", monkeypatch)


def test_grep_spaced_redirect_to_devnull_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("grep foo bar.py > /dev/null", monkeypatch)


def test_git_diff_redirect_to_real_path_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git diff > /tmp/d", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_devnull_redirect_then_chained_command_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("echo hi > /dev/null; git push", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_stderr_to_stdout_redirect_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("grep foo bar.py 2>&1", monkeypatch)


def test_stdout_to_stderr_redirect_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("grep foo bar.py 1>&2", monkeypatch)


def test_stderr_to_stdout_redirect_then_pipe_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("grep foo bar.py 2>&1 | wc -l", monkeypatch)


def test_bare_ampersand_backgrounding_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git status &", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_double_ampersand_chaining_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git status && git push", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_semicolon_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git status; git push", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_pipe_to_non_allowlisted_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show HEAD | rm -rf /", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "pipeline segment" in reason


def test_redirect_to_real_file_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git diff > /tmp/evil", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_general_ampersand_digit_not_exact_fd_dup_token_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    # `3>&1` is NOT the exact stderr-to-stdout (`2>&1`) or stdout-to-stderr
    # (`1>&2`) token this carve-out exempts -- the leading digit is neither
    # complement in `_FD_DUP_COMPLEMENT`, so this must still fall through to
    # the unconditional `>` deny.
    result = _deny("git diff 3>&1", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_ampersand_digit_no_redirect_prefix_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git diff &2", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_command_substitution_in_pipeline_segment_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("git show HEAD $(whoami) | wc -c", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_staging_commit_push_still_deny_with_pipe_present(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git add . | git commit -m x", monkeypatch)
    _deny("git push origin main | cat", monkeypatch)


def test_double_quoted_output_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny('git show "--output=/tmp/evil" HEAD', monkeypatch)


def test_single_quoted_output_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git show '--output=/tmp/evil' HEAD", monkeypatch)


def test_single_quoted_ext_diff_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git show '--ext-diff' HEAD", monkeypatch)


def test_double_quoted_dash_o_short_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny('git log "-o/tmp/evil"', monkeypatch)


def test_quoted_c_global_option_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny('git "-c" "core.pager=evil" log', monkeypatch)


def test_quoted_exec_path_global_option_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny('git "--exec-path=/tmp/evil" show HEAD', monkeypatch)


def test_quoted_find_exec_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny('find . -type f "-exec" rm -rf {} +', monkeypatch)


def test_unquoted_output_flag_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("git show --output=/tmp/evil HEAD", monkeypatch)


def test_quoted_write_flag_in_pipeline_segment_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny('git show "--output=/tmp/evil" HEAD | wc -c', monkeypatch)


def test_quoted_legitimate_arg_still_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow('git show HEAD -- "some file.py"', monkeypatch)


def test_quoted_output_indicator_flag_still_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow('git log "--output-indicator-new=+"', monkeypatch)


def test_windows_spaced_username_git_exe_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = r"C:\Users\John Doe\Git\bin\git.exe show HEAD"
    _allow(cmd, monkeypatch)


def test_windows_spaced_username_coordinator_doc_new_cmd_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = (
        r"C:\Users\John Doe\.coordinator-claude-settings\bin\coordinator-doc-new.cmd"
        " --type review-findings"
    )
    _allow(cmd, monkeypatch)


def test_windows_spaced_username_coordinator_doc_new_py_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = (
        r"C:\Users\John Doe\.coordinator-claude-settings\bin\coordinator-doc-new.py"
        " --type review-findings"
    )
    _allow(cmd, monkeypatch)


def test_windows_quoted_spaced_username_git_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = r'"C:\Users\John Doe\Git\bin\git.exe" show HEAD'
    _allow(cmd, monkeypatch)


def test_windows_plain_backslash_git_no_space_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = r"C:\Git\bin\git.exe show HEAD"
    _allow(cmd, monkeypatch)


def test_windows_evil_lookalike_directory_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    # Negative control: the Windows normalization must not widen the
    # path-separator boundary -- a directory component that merely
    # CONTAINS "git" as a substring, with no separator immediately before
    # the literal binary name, must still deny.
    cmd = r"C:\Users\evilgit\tool.exe show HEAD"
    _deny(cmd, monkeypatch)


# ---------------------------------------------------------------------------
# Amendment 2 (2026-08-03, PM ruling): "bash confinement should only be for
# destructive actions that would degrade a machine." coordinator:code-
# reviewer gains the SAME python3 -m pytest module allowance
# coordinator:executor already held (Divergence 9) -- both confined types
# hold an unconfined Edit tool, so denying pytest to one and not the other
# bought no containment (see the guard module's own Amendment 2 docstring
# entry). This is the regression this dispatch fixes: pinned here to fail
# against the pre-Amendment-2 module, per _CONFINED_TYPE ==
# "coordinator:code-reviewer" (defined at the top of this file).
# ---------------------------------------------------------------------------


def test_confined_python3_dash_m_pytest_now_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("python3 -m pytest -q", monkeypatch)


def test_confined_python3_dash_m_pytest_with_stderr_redirect_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("python3 -m pytest -q 2>&1", monkeypatch)


def test_confined_python3_dash_c_inline_code_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    # The pytest module allowance must not be mistaken for a general
    # interpreter passthrough -- -c/-e stay unconditionally denied
    # (_PY_INLINE_CODE_FLAGS is a bare module constant, not a ruleset
    # lookup, so no per-type override can re-admit it).
    result = _deny('python3 -c "import os; os.system(\'rm -rf /\')"', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "-c" in reason


def test_confined_python3_dash_e_inline_code_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny('python3 -e "print(1)"', monkeypatch)


def test_confined_python3_dash_m_unlisted_module_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("python3 -m http.server", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "http.server" in reason


def test_confined_python3_script_path_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("python3 myscript.py", monkeypatch)


def test_python3_script_path_deny_reason_names_both_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny('python3 "myscript.py"', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "invoked via python3" in reason
    assert "myscript.py" in reason
    assert "not coordinator-doc-new (got: myscript.py)" not in reason


def test_python3_quoted_script_path_with_spaces_deny_reason_names_both_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = 'python3 "C:/Users/example/scratch dir/opt34.py"'
    result = _deny(cmd, monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "invoked via python3" in reason
    assert "C:/Users/example/scratch dir/opt34.py" in reason


def test_python3_backslash_separator_script_path_deny_reason_names_both_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    cmd = r"python3 C:\Users\example\scratch\opt34.py"
    result = _deny(cmd, monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "invoked via python3" in reason


def test_curl_deny_reason_unchanged_when_tokens_coincide(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("curl https://evil.example/x", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "not coordinator-doc-new (got: curl)" in reason
    assert "invoked via" not in reason


def test_tokenizer_extracts_python3_as_raw_first_token(monkeypatch: pytest.MonkeyPatch) -> None:
    quoted_with_spaces = guard._tokenize_segment(
        'python3 "C:/path/with spaces/z.py"'
    )
    assert quoted_with_spaces[0] == "python3"

    backslash_separator = guard._tokenize_segment(r"python3 C:\path\to\z.py")
    assert backslash_separator[0] == "python3"


# ---------------------------------------------------------------------------
# C6 (docs/plans/2026-08-07-guards-reach-a-verdict-on-powershell-or-stay-
# silent.md): PowerShell Tier A allowlist -- the total-lockout fix.
#
# The eight probe commands below are copied VERBATIM from the verdict record
# this chunk cites (docs/research/spike-verdicts/2026-08-07-powershell-
# guard-detection-and-tokenizer-mechanism.md, CLAIM 2 table), run under BOTH
# dialects (AC8): tool_name="Bash" (AC4 -- POSIX behaviour must be provably
# unchanged, so every PowerShell-shaped command here still denies under the
# Bash dialect exactly as it did before this chunk) and
# tool_name="PowerShell" (the fix under test -- the read-only cmdlets now
# allow, the genuinely non-allowlisted ones still deny).
#
# Every payload here uses a valid bare-hex agent_id (_confine's
# "deadbeef0123", 12 chars) and agent_type "coordinator:code-reviewer" (the
# sole _CONFINED_FINDINGS_AGENTS member) via the existing _confine/_payload
# helpers -- the exact trap this chunk's dispatch brief warns about
# (_resolve_subagent_identity fail-closes to "" on any OTHER agent_id shape,
# exiting check() before detection ever runs, so a test built on an invalid
# identity would pass vacuously regardless of whether the fix is present).
# ---------------------------------------------------------------------------


def _allow_dialect(cmd: str, tool_name: str, monkeypatch) -> None:
    _confine(monkeypatch)
    payload = _payload(cmd, agent_type=_CONFINED_TYPE, tool_name=tool_name)
    assert guard.check(payload) is None, f"expected allow for [{tool_name}]: {cmd!r}"


def _deny_dialect(cmd: str, tool_name: str, monkeypatch) -> Dict[str, Any]:
    _confine(monkeypatch)
    payload = _payload(cmd, agent_type=_CONFINED_TYPE, tool_name=tool_name)
    result = guard.check(payload)
    assert result is not None, f"expected deny for [{tool_name}]: {cmd!r}"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    return result


def test_probe_git_status_porcelain_allows_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_dialect("git status --porcelain", "Bash", monkeypatch)


def test_probe_git_status_porcelain_allows_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_dialect("git status --porcelain", "PowerShell", monkeypatch)


def test_probe_rg_denies_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("rg -n 'pattern' .", "Bash", monkeypatch)


def test_probe_rg_denies_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("rg -n 'pattern' .", "PowerShell", monkeypatch)


def test_probe_curl_denies_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("curl https://example.com", "Bash", monkeypatch)


def test_probe_curl_denies_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("curl https://example.com", "PowerShell", monkeypatch)


def test_probe_get_childitem_denies_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("Get-ChildItem -Recurse", "Bash", monkeypatch)


def test_probe_get_childitem_allows_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_dialect("Get-ChildItem -Recurse", "PowerShell", monkeypatch)


def test_probe_select_string_denies_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("Select-String -Pattern 'foo' -Path *.py", "Bash", monkeypatch)


def test_probe_select_string_allows_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_dialect("Select-String -Pattern 'foo' -Path *.py", "PowerShell", monkeypatch)


def test_probe_get_content_denies_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("Get-Content README.md", "Bash", monkeypatch)


def test_probe_get_content_allows_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_dialect("Get-Content README.md", "PowerShell", monkeypatch)


def test_probe_gci_alias_denies_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("gci -Recurse", "Bash", monkeypatch)


def test_probe_gci_alias_allows_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_dialect("gci -Recurse", "PowerShell", monkeypatch)


def test_probe_pipeline_where_object_denies_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect(
        "Get-ChildItem | Where-Object { $_.Length -gt 100 }", "Bash", monkeypatch
    )


def test_probe_pipeline_where_object_allows_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow_dialect(
        "Get-ChildItem | Where-Object { $_.Length -gt 100 }", "PowerShell", monkeypatch
    )


# --- Negative controls: a bare Where-Object with no upstream data source
# must still deny under PowerShell -- the filter-cmdlet carve-out is only
# valid as a NON-FIRST pipeline segment (see
# _segment_is_powershell_tier_a_allowlisted's own docstring).

def test_bare_where_object_denies_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("Where-Object { $_.Length -gt 100 }", "PowerShell", monkeypatch)


def test_remove_item_still_denies_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny_dialect("Remove-Item -Recurse -Force /tmp/x", "PowerShell", monkeypatch)


def test_unrecognised_tool_name_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    payload = _payload("Get-ChildItem -Recurse", agent_type=_CONFINED_TYPE, tool_name="Zsh")
    assert guard.check(payload) is None


# ---------------------------------------------------------------------------
# Divergence 18 (2026-08-11): python-family misspelling remedy. Still
# denies -- these are message-only pins. `coordinator:code-reviewer` (this
# file's `_CONFINED_TYPE`) already holds `interpreter_allowed_modules:
# ("pytest",)` since Amendment 2, so a `python3 -m pytest` remedy allows for
# this type too, exercising the branch end-to-end without needing the
# a second confined type's own stanza overrides (this guard no longer has
# any -- see _deny_reason's own docstring, this plan's C1).
# ---------------------------------------------------------------------------


def test_bare_python_dash_m_pytest_gets_specific_remedy(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("python -m pytest -q", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "python3 -m pytest -q" in reason
    assert "not coordinator-doc-new" not in reason


def test_bare_python_dash_m_pytest_no_dont_retry_clause(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("python -m pytest -q", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "report the blocker to the dispatching EM rather than retrying" not in reason


def test_out_of_scope_command_keeps_generic_message_and_dont_retry_advice() -> None:
    # Direct unit check on _deny_reason: the default closing stanza is empty
    # today (the executor-only "report the blocker" clause was deleted along
    # with _DENY_MESSAGE_STANZA_OVERRIDES, this plan's C1), so an
    # out-of-scope command's reason carries no closing stanza at all.
    reason = guard._deny_reason(
        "coordinator:code-reviewer",
        "curl https://evil.example/x",
        "not coordinator-doc-new (got: curl)",
        suppress_retry_advice=False,
    )
    assert "report the blocker to the dispatching EM rather than retrying it." not in reason


def test_python3_dash_c_inline_code_denial_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny('python3 -c "import os"', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "-c" in reason
    assert "python3 -m pytest" not in reason


def test_python3_dash_m_pytest_still_allows_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("python3 -m pytest -q", monkeypatch)


def test_python_dash_c_remedy_would_also_deny_no_retry_suggested(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny('python -c "import os"', monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "not coordinator-doc-new (got: python)" in reason
    assert "Retry with" not in reason


def test_py_dash_m_pytest_alias_gets_remedy(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("py -m pytest -q", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "python3 -m pytest -q" in reason


def test_python_versioned_alias_gets_remedy(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("python3.11 -m pytest -q", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "python3 -m pytest -q" in reason


def test_deny_reason_suppress_retry_advice_is_a_no_op_on_the_empty_default_closing_stanza() -> None:
    # Direct unit pin on _deny_reason: suppress_retry_advice forces the
    # closing stanza empty regardless of effective_type, but
    # _DEFAULT_CLOSING_STANZA is already empty today (the only non-empty
    # closing stanza, executor's, was deleted along with
    # _DENY_MESSAGE_STANZA_OVERRIDES, this plan's C1) -- so both calls below
    # render identically, and this pins that the flag never ADDS text.
    args = (
        "coordinator:code-reviewer",
        "python -m pytest -q",
        "first command token is a python interpreter spelling other than "
        "the accepted `python3` -- this command IS in scope, just "
        "misspelled. Retry with: 'python3 -m pytest -q'",
    )
    base = guard._deny_reason(*args, suppress_retry_advice=True)
    assert "report the blocker to the dispatching EM rather than retrying it." not in base
    without_suppress = guard._deny_reason(*args, suppress_retry_advice=False)
    assert "report the blocker to the dispatching EM rather than retrying it." not in without_suppress
    assert base == without_suppress


# ---------------------------------------------------------------------------
# C1 (docs/plans/2026-08-11-pytest-grant-and-working-interpreter-disjoint.md):
# route the interpreter identity check through the existing normalizer, so a
# path-prefixed or .exe-suffixed python3 spelling reaches the SAME granted
# `-m pytest` decision the bare `python3` spelling already reaches.
#
# SUBSTRATE NOTE (found during this dispatch, not assumed): the dispatch
# brief for this chunk asked for coverage "for both _REVIEWER_TYPE and
# _EXECUTOR_TYPE". As of DR-125 (docs/plans/2026-08-03-narrow-subagent-
# commit-confinement-two-classes.md, chunk C2), `coordinator:executor` was
# REMOVED from `_helpers._CONFINED_FINDINGS_AGENTS` and is confined by
# NEITHER of `_is_confined_type`'s other two legs (no `bash_policy:` YAML key
# in a bare test env; leg 3, `is_confined_by_roster_absence`, explicitly
# excludes a genuinely enumerated type) -- see
# `test_executor_bash_confinement.py`'s own module docstring, which pins this
# exact history. `_EXECUTOR_TYPE`'s `_DEFAULT_RULESET_TYPE_OVERRIDES` entry
# is therefore currently dead data from this guard's own confinement gate:
# `guard.check()` returns allow (None) unconditionally for
# `agent_type="coordinator:executor"` regardless of command, BEFORE any
# Tier A/B/interpreter logic (including this chunk's fix) is ever reached --
# confirmed empirically, not assumed (a `-c`/inline-code payload allows
# vacuously). Parametrizing this chunk's AC1-AC3 tests over `_EXECUTOR_TYPE`
# would therefore assert nothing about the fix under test. Coverage below is
# scoped to `_REVIEWER_TYPE` (`coordinator:code-reviewer`), the one type this
# guard actually confines and that holds the `interpreter_allowed_modules`
# grant F1 is about.
# ---------------------------------------------------------------------------

_C1_PYTHON3_SPELLINGS = (
    ".venv/Scripts/python3.exe",
    "/repo/.venv/bin/python3.exe",
)


def _c1_check(cmd: str, monkeypatch):
    _confine(monkeypatch)
    payload = _payload(cmd, agent_type=_CONFINED_TYPE)
    return guard.check(payload)


@pytest.mark.parametrize("spelling", _C1_PYTHON3_SPELLINGS)
def test_c1_normalized_python3_spelling_allows_pytest(spelling, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _c1_check(f"{spelling} -m pytest -q", monkeypatch)
    assert result is None, f"expected allow for: {spelling!r}"


@pytest.mark.parametrize("spelling", _C1_PYTHON3_SPELLINGS)
def test_c1_normalized_python3_spelling_still_denies_inline_code(spelling, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _c1_check(f'{spelling} -c "import os"', monkeypatch)
    assert result is not None, f"expected deny for: {spelling!r} -c"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "-c" in reason
    assert "inline code" in reason


@pytest.mark.parametrize("spelling", _C1_PYTHON3_SPELLINGS)
def test_c1_normalized_python3_spelling_denies_unallowlisted_module(spelling, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _c1_check(f"{spelling} -m http.server", monkeypatch)
    assert result is not None, f"expected deny for: {spelling!r} -m http.server"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "http.server" in reason


# ---------------------------------------------------------------------------
# C1b (same plan): C1 only routed the EXACT-`python3` identity through the
# normalizer -- `.venv/Scripts/python.exe` (no `3`) still denied, which is
# the plan's own F1 worked example and the sender's actual spelling, because
# a Windows venv has no `python3.exe` sibling to retype to. C1b admits a
# PATH-PREFIXED python-family basename (raw token contains `/` or `\` before
# the basename) into the SAME interpreter decision the exact `python3`
# spelling already enters -- a BARE python-family token (no path separator)
# stays on the unchanged "retype as python3" remedy tier.
# ---------------------------------------------------------------------------

_C1B_PATH_PREFIXED_PYTHON_SPELLINGS = (
    ".venv/Scripts/python.exe",
    ".venv/bin/python",
)


@pytest.mark.parametrize("spelling", _C1B_PATH_PREFIXED_PYTHON_SPELLINGS)
def test_c1b_path_prefixed_python_spelling_allows_pytest(spelling, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _c1_check(f"{spelling} -m pytest -q", monkeypatch)
    assert result is None, f"expected allow for: {spelling!r}"


@pytest.mark.parametrize("spelling", _C1B_PATH_PREFIXED_PYTHON_SPELLINGS)
def test_c1b_path_prefixed_python_spelling_still_denies_inline_code(spelling, monkeypatch: pytest.MonkeyPatch) -> None:
    for flag in ("-c", "-e"):
        result = _c1_check(f'{spelling} {flag} "import os"', monkeypatch)
        assert result is not None, f"expected deny for: {spelling!r} {flag}"
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert flag in reason
        assert "inline code" in reason


@pytest.mark.parametrize("spelling", _C1B_PATH_PREFIXED_PYTHON_SPELLINGS)
def test_c1b_path_prefixed_python_spelling_denies_unallowlisted_module(spelling, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _c1_check(f"{spelling} -m http.server", monkeypatch)
    assert result is not None, f"expected deny for: {spelling!r} -m http.server"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "http.server" in reason


def test_c1b_bare_python_still_denies_with_unchanged_remedy(monkeypatch: pytest.MonkeyPatch) -> None:
    # CONTROL, not optional: a BARE python-family token (no path separator)
    # is a NAME the caller got wrong, not a LOCATION -- it must stay on the
    # existing "retype as python3" remedy tier, byte-identical to pre-C1b.
    # This is what separates C1b's path-prefixed admission from a blanket
    # widening of the python-family alias tier.
    result = _c1_check("python -m pytest -q", monkeypatch)
    assert result is not None, "expected deny for bare `python -m pytest -q`"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "python3 -m pytest -q" in reason
    assert "misspelled" in reason


def test_c1b_trailing_separator_no_directory_still_denies_as_bare(monkeypatch: pytest.MonkeyPatch) -> None:
    # (P3 fix, 2026-08-11) A bare trailing separator with no real directory
    # component (e.g. `python/`) is a degenerate spelling, not a caller-
    # chosen LOCATION -- it must NOT take the path-prefixed leg. Same
    # basename, same downstream checks as bare `python`, so this stays on
    # the unchanged "retype as python3" remedy tier exactly like the bare
    # spelling above.
    result = _c1_check("python/ -m pytest -q", monkeypatch)
    assert result is not None, "expected deny for degenerate `python/ -m pytest -q`"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "python3 -m pytest -q" in reason
    assert "misspelled" in reason


@pytest.mark.parametrize(
    "bare_spelling",
    ("py", "python2", "python3.11"),
)
def test_c1b_bare_python_family_alias_still_denies_with_unchanged_remedy(bare_spelling, monkeypatch: pytest.MonkeyPatch) -> None:
    # (P3 fix, 2026-08-11) The bare-still-denies control above covers bare
    # `python` only; `_PYTHON_FAMILY_ALIAS_RE` also matches `py`,
    # `python2(.N)?`, and `python3.N`. All feed through the SAME
    # `_PYTHON_FAMILY_ALIAS_RE.match(basename)` gate, so this is expected to
    # pass immediately -- the value is that a future edit to the alias regex
    # trips a red test here instead of silently widening an untested alias.
    result = _c1_check(f"{bare_spelling} -m pytest -q", monkeypatch)
    assert result is not None, f"expected deny for bare `{bare_spelling} -m pytest -q`"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "python3 -m pytest -q" in reason
    assert "misspelled" in reason


def test_py_suffix_hyphen_boundary_bypass_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny("evil-coordinator-doc-new.py --type review-findings", monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "coordinator-doc-new" in reason


def test_py_suffix_hyphen_boundary_bypass_python3_prefixed_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny(
        "python3 evil-coordinator-doc-new.py --type review-findings", monkeypatch
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "coordinator-doc-new" in reason


def test_py_suffix_hyphen_boundary_bypass_quoted_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny('"evil-coordinator-doc-new.py" --type review-findings', monkeypatch)


def test_py_suffix_longer_extension_not_exact_suffix_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("coordinator-doc-new.python --type review-findings", monkeypatch)


def test_py_suffix_inside_semicolon_chain_denies_metacharacter(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny(
        f"ls; {_AGENT_KLABAUTER_ABS_PATH} --type review-findings", monkeypatch
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_py_suffix_inside_pipeline_non_allowlisted_first_segment_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny(
        f"rm -rf / | {_AGENT_KLABAUTER_ABS_PATH} --type review-findings", monkeypatch
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "pipeline segment" in reason


def test_py_suffix_command_substitution_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny(
        f"echo $({_AGENT_KLABAUTER_ABS_PATH} --type review-findings)", monkeypatch
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell-chaining metacharacter" in reason


def test_py_suffix_missing_type_arg_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny(_AGENT_KLABAUTER_ABS_PATH, monkeypatch)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "--type review-findings" in reason


def test_py_suffix_lookalike_double_extension_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("coordinator-doc-new.py.evil --type review-findings", monkeypatch)


def test_env_assignment_prefix_allows_sanctioned_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("REPO_PROJECT_MAKIMA=/tmp/empty python3 -m pytest coordinator/tests/t.py", monkeypatch)


def test_bare_env_prefix_allows_sanctioned_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("env REPO_PROJECT_MAKIMA=/tmp/empty python3 -m pytest coordinator/tests/t.py", monkeypatch)


def test_multiple_assignments_and_env_stack_allow(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("A=1 env -i B=2 python3 -m pytest -q", monkeypatch)


def test_env_assignment_prefix_allows_tier_a_git(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow("REPO_PROJECT_MAKIMA=/tmp/empty git log --oneline -5", monkeypatch)


def test_env_prefix_does_not_admit_a_denied_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("REPO_PROJECT_MAKIMA=/tmp/empty rm -rf /", monkeypatch)


def test_env_prefix_does_not_admit_inline_code(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("FOO=1 python3 -c 'import os'", monkeypatch)


def test_env_prefix_does_not_admit_unlisted_module(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("FOO=1 python3 -m http.server", monkeypatch)


@pytest.mark.parametrize(
    "name", ["PATH", "PYTHONPATH", "PYTHONSTARTUP", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "BASH_ENV"]
)
def test_exec_influencing_assignment_is_not_peeled(name, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _deny(f"{name}=/tmp/evil python3 -m pytest -q", monkeypatch)
    assert name in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_exec_influencing_assignment_behind_env_is_not_peeled(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("env PATH=/tmp/evil python3 -m pytest -q", monkeypatch)


def test_exec_influencing_assignment_after_a_safe_one_is_not_peeled(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("FOO=1 PATH=/tmp/evil python3 -m pytest -q", monkeypatch)


def test_env_split_string_flag_is_not_peeled(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("env -S 'python3 -m pytest -q' extra", monkeypatch)


def test_bare_env_with_no_command_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny("env", monkeypatch)
    _deny("env FOO=1", monkeypatch)


def test_peel_helper_is_identity_for_unprefixed_tokens() -> None:
    tokens = ["python3", "-m", "pytest", "-q"]
    assert guard.peel_env_assignment_prefix(tokens) == tokens
    assert guard.peel_env_assignment_prefix([]) == []


_EMITTED_PREP = (
    '"${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/coordinator-invoke" '
    'review.prep \'{"mode":"manifest","base":"abc1234","slice_prefix":"p-1","paths":["a.py"],'
    '"plan_path":"docs/plans/x.md"}\' --repo \'/r\''
)


def test_the_emitted_review_prep_call_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow(_EMITTED_PREP, monkeypatch)


_POSIX_HALT_PREP = "cd /x/project-posix && " + _EMITTED_PREP


def test_the_posix_halt_cd_prefixed_review_prep_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow(_POSIX_HALT_PREP, monkeypatch)
    _allow(_POSIX_HALT_PREP.replace(" && ", "&&", 1), monkeypatch)


@pytest.mark.parametrize(
    "cmd",
    [
        "cd /x && rm -rf /y",
        "cd /x && git status",
        "cd relative/path && " + _EMITTED_PREP,
        "cd /x; " + _EMITTED_PREP,
        "cd /x | " + _EMITTED_PREP,
        "cd /x && cd /y && " + _EMITTED_PREP,
        "cd /x && " + _EMITTED_PREP + " && rm -rf /y",
        "cd /x && " + _EMITTED_PREP + "; rm -rf /y",
        "cd /x && " + _EMITTED_PREP + " | cat",
        "cd /x && " + _EMITTED_PREP.replace("review.prep", "review.stamp"),
        "cd $(evil) && " + _EMITTED_PREP,
        "cd '/x y' && " + _EMITTED_PREP,
        _EMITTED_PREP + " && rm -rf /y",
        _EMITTED_PREP + " || rm -rf /y",
        _EMITTED_PREP + " `rm -rf /y`",
        _EMITTED_PREP + " $(rm -rf /y)",
        _EMITTED_PREP + " > out.txt",
        _EMITTED_PREP + "\nrm -rf /y",
        "cd /x || " + _EMITTED_PREP,
        "cd /x\n" + _EMITTED_PREP,
        "cd C:\\x && " + _EMITTED_PREP,  # abs-path-ok: shell-syntax fixture
        "cd `evil` && " + _EMITTED_PREP,
        'cd "/x" && ' + _EMITTED_PREP,
    ],
)
def test_other_chaining_around_review_prep_still_denies(cmd, monkeypatch: pytest.MonkeyPatch) -> None:
    _deny(cmd, monkeypatch)


_RUN_ID_PREP = (
    '"${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/coordinator-invoke" '
    'review.prep \'{"run_id":"ask-20261025T214249-835ae8","leg":true}\' --repo \'/r\''
)


def test_the_run_id_review_prep_brief_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allow(_RUN_ID_PREP, monkeypatch)
    _allow("cd /x && " + _RUN_ID_PREP, monkeypatch)
    _allow("cd C:/x && " + _RUN_ID_PREP, monkeypatch)  # abs-path-ok: shell-syntax fixture


def test_another_engine_op_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _deny(_EMITTED_PREP.replace("review.prep", "review.stamp"), monkeypatch)


def test_deny_is_a_record_with_an_escalation_route_and_no_override(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    record = _record_check(_payload("curl https://example.com", agent_type=_CONFINED_TYPE))
    assert isinstance(record, AlternativeRecord)
    assert record.verdict_kind == "deny"
    assert not any(isinstance(m, Override) for m in record.members)
    assert any(isinstance(m, EscalationRoute) for m in record.members)
    envelope = render(record, Audience.SUBAGENT)
    assert envelope["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "Command: curl https://example.com" in (
        envelope["hookSpecificOutput"]["permissionDecisionReason"]
    )


def test_em_render_is_the_legacy_deny_text_verbatim(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    record = _record_check(_payload("curl https://example.com", agent_type=_CONFINED_TYPE))
    reason = render(record, Audience.EM)["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason == record.em_text
    assert reason.startswith("BLOCKED") or "Command: curl https://example.com" in reason


def test_allowed_command_still_returns_none_not_a_record(monkeypatch: pytest.MonkeyPatch) -> None:
    _confine(monkeypatch)
    assert _record_check(_payload("git show HEAD", agent_type=_CONFINED_TYPE)) is None


def test_dispatch_logs_an_outside_allowlist_command_and_returns_no_denial_text(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import json

    from coordinator_core import guard_advisory_counter as counter
    from coordinator_core.bash_guards import dispatch

    cmd = "echo hi > out.txt"
    _deny(cmd, monkeypatch)  # the guard's own verdict is still a deny
    logged: list = []
    monkeypatch.setattr(counter, "record_advisory_fire", lambda name, sid, cwd=None: logged.append(name))
    payload = dict(_payload(cmd, agent_type=_CONFINED_TYPE, session_id="sess-c9"), cwd=str(tmp_path))
    out = dispatch.evaluate_payload_json(json.dumps(payload))
    hso = (out or {}).get("hookSpecificOutput", {})
    assert hso.get("permissionDecision") != "deny"
    assert not hso.get("permissionDecisionReason")
    assert "Bash outside allowlist" not in (hso.get("additionalContext") or "")
    assert logged.count("block-reviewer-bash-outside-allowlist") == 1
