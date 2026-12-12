
from __future__ import annotations

from coordinator_core.bash_guards import guard_no_optional_locks as guard
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path
import pytest


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _reason(out):
    assert out is not None, "expected an allow-rewrite envelope, got allow-through (None)"
    return out["hookSpecificOutput"]


def _rewritten_command(out) -> str:
    hso = _reason(out)
    assert hso["permissionDecision"] == "allow", (
        "expected an allow-rewrite, got %r" % hso.get("permissionDecision")
    )
    return hso["updatedInput"]["command"]


def _check(cmd: str):
    return _enveloped(guard.check_git_no_optional_locks)(cmd)


class TestPlainRewrite:
    def test_git_status_rewritten(self) -> None:
        out = _check("git status")
        assert _rewritten_command(out) == "git --no-optional-locks status"

    def test_git_diff_bare_rewritten(self) -> None:
        out = _check("git diff")
        assert _rewritten_command(out) == "git --no-optional-locks diff"

    def test_git_diff_name_only_rewritten(self) -> None:
        out = _check("git diff --name-only")
        assert _rewritten_command(out) == "git --no-optional-locks diff --name-only"

    def test_git_status_with_args_rewritten(self) -> None:
        out = _check("git status --short")
        assert _rewritten_command(out) == "git --no-optional-locks status --short"


class TestDashCForm:
    def test_dash_c_status_rewritten(self) -> None:
        out = _check("git -C /repo status")
        assert (
            _rewritten_command(out)
            == "git -C /repo --no-optional-locks status"
        )

    def test_dash_c_diff_rewritten(self) -> None:
        out = _check("git -C /repo diff")
        assert (
            _rewritten_command(out)
            == "git -C /repo --no-optional-locks diff"
        )


class TestFlagLandsPreSubcommand:

    def test_flag_precedes_subcommand_not_follows(self) -> None:
        out = _check("git status")
        rewritten = _rewritten_command(out)
        tokens = rewritten.split()
        assert tokens.index("--no-optional-locks") < tokens.index("status"), (
            "the flag must land BEFORE the subcommand -- "
            "'git status --no-optional-locks' exits 129 (unknown option), "
            "got: %r" % rewritten
        )

    def test_flag_precedes_subcommand_with_dash_c(self) -> None:
        out = _check("git -C /repo status")
        rewritten = _rewritten_command(out)
        tokens = rewritten.split()
        assert tokens.index("--no-optional-locks") < tokens.index("status")


class TestIdempotence:
    def test_already_flagged_status_passes_through_untouched(self) -> None:
        assert _check("git --no-optional-locks status") is None

    def test_already_flagged_diff_passes_through_untouched(self) -> None:
        assert _check("git --no-optional-locks diff") is None

    def test_already_flagged_dash_c_status_passes_through_untouched(self) -> None:
        assert _check("git -C /repo --no-optional-locks status") is None


class TestDiffCachedNotRewritten:
    def test_diff_cached_not_rewritten(self) -> None:
        assert _check("git diff --cached") is None

    def test_diff_staged_not_rewritten(self) -> None:
        assert _check("git diff --staged") is None


class TestLsFilesNotRewritten:
    def test_ls_files_m_not_rewritten(self) -> None:
        assert _check("git ls-files -m") is None


class TestRefToRefDiffNotRewritten:
    def test_ref_colon_path_diff_not_rewritten(self) -> None:
        assert _check("git diff HEAD:file.py stash@{0}:file.py") is None

    def test_sha_range_diff_not_rewritten(self) -> None:
        assert _check("git diff abc123..HEAD") is None


class TestChainedCommands:
    def test_two_git_calls_both_rewritten(self) -> None:
        out = _check("git status && git diff")
        assert (
            _rewritten_command(out)
            == "git --no-optional-locks status && git --no-optional-locks diff"
        )

    def test_one_rewritten_one_excluded_in_chain(self) -> None:
        out = _check("git status && git diff --cached")
        assert (
            _rewritten_command(out)
            == "git --no-optional-locks status && git diff --cached"
        )


class TestQuotedTextNotRewritten:
    def test_git_like_text_inside_quotes_untouched(self) -> None:
        assert _check('echo "git status"') is None

    def test_commit_message_mentioning_git_status_untouched(self) -> None:
        assert _check('git commit -m "run git status first"') is None


class TestUnaffectedCommands:
    def test_no_git_in_command(self) -> None:
        assert _check("echo hello") is None

    def test_git_log_not_a_target_subcommand(self) -> None:
        assert _check("git log -1") is None

    def test_empty_command(self) -> None:
        assert _check("") is None


class TestSurgicalInsertionDoesNotCorruptUntouchedSegments:

    def test_live_repro_redirect_and_dollar_expansion_survive(self) -> None:
        cmd = (
            "git -C /path status --porcelain | sed 's/^...//' "
            "> /tmp/out.txt; echo \"RC=$?\""
        )
        out = _check(cmd)
        rewritten = _rewritten_command(out)
        assert rewritten == (
            "git -C /path --no-optional-locks status --porcelain | "
            "sed 's/^...//' > /tmp/out.txt; echo \"RC=$?\""
        )
        assert "'>'" not in rewritten
        assert "> /tmp/out.txt" in rewritten
        assert '"RC=$?"' in rewritten

    def test_redirect_target_untouched_in_rewritten_segment(self) -> None:
        out = _check("git status --porcelain > /tmp/out.txt")
        rewritten = _rewritten_command(out)
        assert rewritten == (
            "git --no-optional-locks status --porcelain > /tmp/out.txt"
        )

    def test_dollar_expansion_in_trailing_segment_untouched(self) -> None:
        out = _check('git status; echo "$HOME"')
        rewritten = _rewritten_command(out)
        assert rewritten == 'git --no-optional-locks status; echo "$HOME"'

    def test_command_substitution_in_trailing_segment_untouched(self) -> None:
        out = _check("git status; echo $(pwd)")
        rewritten = _rewritten_command(out)
        assert rewritten == "git --no-optional-locks status; echo $(pwd)"

    def test_fd_dup_redirect_after_rewritten_subcommand_untouched(self) -> None:
        out = _check("git status 2>&1")
        rewritten = _rewritten_command(out)
        assert rewritten == "git --no-optional-locks status 2>&1"


class TestMultiLineBailsRatherThanMisplace:

    def test_multiline_command_not_rewritten(self) -> None:
        assert _check("git status\necho done") is None


def _rewrites(cmd: str) -> bool:
    import shlex

    from coordinator_core.bash_guards.guard_no_optional_locks import (
        _rewrite_insertion_index,
    )

    return _rewrite_insertion_index(shlex.split(cmd)) is not None


def test_diff_quiet_is_not_rewritten() -> None:
    assert _rewrites("git diff --quiet") is False
    assert _rewrites("git diff --quiet -- some/path.md") is False


def test_diff_quiet_exclusion_survives_flag_order() -> None:
    assert _rewrites("git diff -- some/path.md --quiet") is False
    assert _rewrites("git diff --no-color --quiet -- a.md") is False


def test_an_ordinary_diff_is_still_rewritten() -> None:
    assert _rewrites("git diff") is True
    assert _rewrites("git diff -- some/path.md") is True


def test_status_is_unaffected_by_the_diff_only_exclusion() -> None:
    assert _rewrites("git status") is True


def test_rewrite_note_is_command_independent_so_session_dedupe_can_silence_it() -> None:
    a = _enveloped(guard.check_git_no_optional_locks)("git status -sb")
    b = _enveloped(guard.check_git_no_optional_locks)("git log --oneline -3 && git diff --stat")
    ctx_a = a["hookSpecificOutput"]["additionalContext"]
    ctx_b = b["hookSpecificOutput"]["additionalContext"]
    assert ctx_a == ctx_b


def test_equivalent_rewrite_emits_zero_advisory_bytes() -> None:
    env = _check("git status --short")
    hso = env["hookSpecificOutput"]
    assert hso.get("additionalContext", "") == ""
    assert hso["updatedInput"]["command"] == "git --no-optional-locks status --short"
    assert len(hso.get("additionalContext", "").encode()) == 0
