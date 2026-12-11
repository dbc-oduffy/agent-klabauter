
from __future__ import annotations

import os
import shlex

import pytest

from coordinator_core.bash_guards import dispatch_checks
from coordinator_core.bash_guards import guard_offer_git_c as guard
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _reason(out):
    assert out is not None, "expected a deny/rewrite envelope, got allow (None)"
    return out["hookSpecificOutput"]


def _assert_warn(hso) -> None:
    assert hso["permissionDecision"] == "allow" and "updatedInput" not in hso, (
        "expected a warn (allow + context, no rewrite), got %r" % hso
    )
    assert hso["additionalContext"]


def _warn_context(out) -> str:
    hso = _reason(out)
    _assert_warn(hso)
    return hso["additionalContext"]


def _rewritten_command(out) -> str:
    hso = _reason(out)
    assert hso.get("permissionDecision") != "deny" and "updatedInput" in hso, (
        "expected a rewrite, got %r" % hso.get("permissionDecision")
    )
    return hso["updatedInput"]["command"]


@pytest.fixture(autouse=True)
def _clean_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COORDINATOR_ALLOW_CD_PREFIX", raising=False)


class TestBareCdGitStillDenies:

    def test_bare_cd_and_git_auto_rewrites(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /repo && git log -1")
        assert _rewritten_command(out) == "git -C /repo log -1"


class TestTildeTargetExpandsBeforeQuoting:

    def test_leading_tilde_is_expanded_not_quoted(self) -> None:
        home = os.path.expanduser("~")
        out = _enveloped(guard.check_offer_git_c)("cd ~/X/peer && git log -1")
        rewritten = _rewritten_command(out)

        assert "~" not in rewritten
        assert rewritten == "git -C %s log -1" % shlex.quote(home + "/X/peer")

    def test_bare_tilde_target_is_expanded(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd ~ && git status")
        rewritten = _rewritten_command(out)

        assert rewritten == "git -C %s status" % shlex.quote(os.path.expanduser("~"))

    def test_non_tilde_target_is_byte_identical_to_before(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /repo/sub && git log -1")
        assert _rewritten_command(out) == "git -C /repo/sub log -1"


class TestEnvPrefixEvasionNowDenies:

    def test_single_env_assignment_before_cd_denies(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("FOO=1 cd /repo && git log -1")
        reason = _warn_context(out)
        assert "'git -C /repo'" in reason

    def test_multiple_env_assignments_before_cd_denies(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("FOO=1 BAR=2 cd /repo && git log -1")
        reason = _warn_context(out)
        assert "'git -C /repo'" in reason


class TestWrapperWordEvasionNowDenies:
    """The same evasion shape via a wrapper word instead of an env
    assignment -- `_FIND_WRAPPER_WORDS` covers both."""

    def test_env_wrapper_word_before_cd_denies(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("env cd /repo && git log -1")
        _warn_context(out)

    def test_sudo_wrapper_word_before_cd_denies(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("sudo cd /repo && git log -1")
        _warn_context(out)


class TestGitSidePrefixAutoRewritesCarryingThePrefix:

    def test_env_assignment_before_git_auto_rewrites(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /repo && FOO=1 git log -1")
        assert _rewritten_command(out) == "FOO=1 git -C /repo log -1"


class TestRewriteCasePreservesPrefix:

    def test_prefix_survives_into_rewrite_not_dropped(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /repo && FOO=1 git status")
        assert _rewritten_command(out) == "FOO=1 git -C /repo status"


class TestNicePrefixOnGitSegmentAutoRewrites:

    def test_nice_bare_numeric_before_git_auto_rewrites_carrying_nice_forward(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /repo && nice -19 git log -1")
        assert _rewritten_command(out) == "nice -19 git -C /repo log -1"

    def test_nice_n_flag_form_before_git_auto_rewrites(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /repo && nice -n 19 git status")
        assert _rewritten_command(out) == "nice -n 19 git -C /repo status"

    def test_nice_before_git_with_all_git_followers_auto_rewrites(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "cd /tmp/repo && nice -19 git status && git log -1"
        )
        assert _rewritten_command(out) == (
            "nice -19 git -C /tmp/repo status && git -C /tmp/repo log -1"
        )


class TestNicePrefixOnCdSegmentStillDenies:

    def test_nice_before_cd_still_denies_not_promoted(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("nice -19 cd /repo && git log -1")
        reason = _warn_context(out)
        assert "'git -C /repo'" in reason


class TestNonExecWrapperOnGitSideNeverAutoRewrites:
    """`bash_guard-consolidated-execution.md` M5 corpus addition. `which` /
    `busybox` / `setsid` are NOT in `_FIND_WRAPPER_WORDS` (the same
    strip-loop this guard shares with `check_runaway_find` via
    `_strip_leading_env_and_wrappers`), so none of them peel off `seg1`'s
    head here -- `seg1_stripped` stays `which git status` / `busybox git
    status` / `setsid git status`, none of which match `^git\\s`, and the
    guard falls through to `None` (no rewrite, no deny) for all three.

    Pinned as its own regression cell rather than folded into the `nice`/
    `sudo`/`env` wrapper-promotion tests above: `which` genuinely does not
    execute its argument (it only prints a path), `busybox` is an applet
    dispatcher, and `setsid` changes session/controlling-terminal semantics
    -- none of the three is safe to silently rewrite into `git -C <dir>
    ...` even if a future wrapper-table widening ever taught this guard to
    recognize them as command-position wrappers at all."""

    def test_which_before_git_never_auto_rewrites(self) -> None:
        assert _enveloped(guard.check_offer_git_c)("cd /repo && which git status") is None

    def test_busybox_before_git_never_auto_rewrites(self) -> None:
        assert _enveloped(guard.check_offer_git_c)("cd /repo && busybox git status") is None

    def test_setsid_before_git_never_auto_rewrites(self) -> None:
        assert _enveloped(guard.check_offer_git_c)("cd /repo && setsid git status") is None


class TestExistingBailsUnaffected:

    def test_cwd_matches_target_multiline_bails_to_none(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /repo && git log -1\n", cwd="/repo")
        assert out is None


class TestQuotedSemicolonHoleClosed:

    def test_quoted_semicolon_no_longer_bails_gets_rewritten(self) -> None:
        out = _enveloped(guard.check_offer_git_c)('cd /repo && git commit -m "a; b"')
        hso = _reason(out)
        assert hso.get("permissionDecision") != "deny"
        assert hso["updatedInput"]["command"] =='git -C /repo commit -m "a; b"'

    def test_quoted_semicolon_with_real_follower_denies_not_bails(self) -> None:
        out = _enveloped(guard.check_offer_git_c)('cd /repo && git commit -m "a; b"; echo done')
        hso = _reason(out)
        _assert_warn(hso)
        assert "'git -C /repo'" in hso["additionalContext"]


class TestOverrideStillSuppresses:
    def test_override_env_suppresses_plain_form(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COORDINATOR_ALLOW_CD_PREFIX", "1")
        assert _enveloped(guard.check_offer_git_c)("cd /repo && git log -1") is None

    def test_override_env_suppresses_prefixed_form(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COORDINATOR_ALLOW_CD_PREFIX", "1")
        assert _enveloped(guard.check_offer_git_c)("FOO=1 cd /repo && git log -1") is None


class TestAllGitFollowersAutoRewrite:

    def test_single_git_no_followers_still_auto_rewrites(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /tmp/repo && git status")
        assert _rewritten_command(out) == "git -C /tmp/repo status"

    def test_two_git_followers_auto_rewrites_both_anchored(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "cd /tmp/repo && git status && git log --oneline"
        )
        assert (
            _rewritten_command(out)
            == "git -C /tmp/repo status && git -C /tmp/repo log --oneline"
        )

    def test_git_followers_with_args_and_flags_all_anchored(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "cd /tmp/repo && git diff --stat && git status --porcelain -- subdir/"
        )
        assert _rewritten_command(out) == (
            "git -C /tmp/repo diff --stat && "
            "git -C /tmp/repo status --porcelain -- subdir/"
        )

    def test_three_git_followers_all_anchored(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "cd /tmp/repo && git fetch && git status && git log -1"
        )
        assert _rewritten_command(out) == (
            "git -C /tmp/repo fetch && git -C /tmp/repo status && "
            "git -C /tmp/repo log -1"
        )

    def test_semicolon_separated_git_followers_all_anchored(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /tmp/repo && git status; git log -1")
        assert (
            _rewritten_command(out)
            == "git -C /tmp/repo status; git -C /tmp/repo log -1"
        )


class TestNonGitFollowerStaysRungBWithSafeOffer:
    """The restraint this promotion must NOT erode: a non-git follower is
    not provably equivalent under the rewrite (it resolves relative paths
    against the ORIGINAL cwd, not the cd target), so the chain must keep
    denying rather than auto-rewriting."""

    def test_non_git_follower_denies_not_rewrites(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /tmp/repo && git status && ls subdir/")
        hso = _reason(out)
        _assert_warn(hso)

    def test_non_git_follower_offer_anchors_the_git_segment(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /tmp/repo && git status && ls subdir/")
        reason = _warn_context(out)
        assert "'git -C /tmp/repo'" in reason
        assert "ls subdir/" not in reason

    def test_non_git_follower_advisory_is_one_short_line(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /tmp/repo && git status && ls subdir/")
        reason = _warn_context(out)
        assert "\n" not in reason
        assert len(reason.encode("utf-8")) < 150
        assert "Not anchored" not in reason and "Did you mean" not in reason

    def test_first_follower_non_git_second_follower_git_only_first_flagged(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "cd /tmp/repo && git status && ls subdir/ && git log -1"
        )
        hso = _reason(out)
        _assert_warn(hso)
        reason = hso["additionalContext"]
        assert "'git -C /tmp/repo'" in reason
        assert "\n" not in reason


class TestAttachedRepoRootWithNonGitFollowerAllows:
    """F10 (GH #71): a leading `cd` into a REAL repo root (`.git` present)
    with a non-git follower must pass through unrewritten rather than deny
    -- a `-C` rewrite would lose cwd tracking for the follower anyway."""

    def test_attached_repo_root_with_non_git_follower_allows(self, tmp_path: Path) -> None:
        origin = tmp_path / "origin_repo"
        (origin / ".git").mkdir(parents=True)
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        out = _enveloped(guard.check_offer_git_c)(
            "cd %s && git status && ls subdir/" % repo, cwd=str(origin)
        )
        assert out is None

    def test_non_repo_directory_with_non_git_follower_still_denies(self, tmp_path: Path) -> None:
        origin = tmp_path / "origin_repo"
        (origin / ".git").mkdir(parents=True)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        out = _enveloped(guard.check_offer_git_c)(
            "cd %s && git status && ls subdir/" % scratch, cwd=str(origin)
        )
        hso = _reason(out)
        _assert_warn(hso)

    def test_no_cwd_supplied_still_denies_even_for_real_repo_target(self, tmp_path: Path) -> None:
        # No payload `cwd` corroborating signal -- must not fire on the
        # target's `.git` presence alone.
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        out = _enveloped(guard.check_offer_git_c)(
            "cd %s && git status && ls subdir/" % repo
        )
        hso = _reason(out)
        _assert_warn(hso)


class TestFollowerAnchoringRespectsExistingBailOuts:

    def test_env_prefix_before_cd_with_all_git_followers_still_denies(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "FOO=1 cd /tmp/repo && git status && git log -1"
        )
        hso = _reason(out)
        _assert_warn(hso)

    def test_env_prefix_before_first_git_with_all_git_followers_now_auto_rewrites(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "cd /tmp/repo && FOO=1 git status && git log -1"
        )
        assert _rewritten_command(out) == (
            "FOO=1 git -C /tmp/repo status && git -C /tmp/repo log -1"
        )

    def test_env_prefix_on_a_follower_itself_is_not_anchored(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "cd /tmp/repo && git status && FOO=1 git log -1"
        )
        hso = _reason(out)
        _assert_warn(hso)
        assert "'git -C /tmp/repo'" in hso["additionalContext"]

    def test_multiline_all_git_followers_bails_no_auto_rewrite(self) -> None:
        out = _enveloped(guard.check_offer_git_c)(
            "cd /tmp/repo && git status && git log -1\n"
        )
        hso = _reason(out)
        _assert_warn(hso)

    def test_override_env_suppresses_all_git_followers_form(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COORDINATOR_ALLOW_CD_PREFIX", "1")
        assert (
            _enveloped(guard.check_offer_git_c)(
                "cd /tmp/repo && git status && git log -1"
            )
            is None
        )


class TestOfferAnchorFollowersHelperDirect:

    def test_all_git_segments_anchored_no_unanchored(self) -> None:
        # NOTE: `followers` starts exactly at the separator, with no leading
        # whitespace -- `_offer_awk_parse` absorbs any space before the
        # '&&'/';' into the PRECEDING segment's body, never into TAIL. Mirror
        # that shape here rather than a hand-picked leading space.
        rewritten, unanchored = guard._offer_anchor_followers(
            "&& git status && git log -1", "/tmp/repo"
        )
        assert rewritten == "&& git -C /tmp/repo status && git -C /tmp/repo log -1"
        assert unanchored == []

    def test_non_git_segment_left_verbatim_and_reported(self) -> None:
        rewritten, unanchored = guard._offer_anchor_followers(
            "&& git status && ls subdir/", "/tmp/repo"
        )
        assert rewritten == "&& git -C /tmp/repo status && ls subdir/"
        assert unanchored == ["ls subdir/"]

    def test_quoted_separators_inside_a_follower_do_not_split_it(self) -> None:
        rewritten, unanchored = guard._offer_anchor_followers(
            '&& git commit -m "a; b"', "/tmp/repo"
        )
        assert rewritten == "&& git -C /tmp/repo commit -m 'a; b'"
        assert unanchored == []

    def test_unterminated_quote_fails_closed_returns_none_unanchored(self) -> None:
        rewritten, unanchored = guard._offer_anchor_followers(
            '&& git commit -m "unterminated', "/tmp/repo"
        )
        assert rewritten == '&& git commit -m "unterminated'
        assert unanchored is None


class TestPowerShellIdiomDialectNeutral:

    def test_semicolon_chained_powershell_style_denies(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /tmp/repo; git status; git log -1")
        assert (
            _rewritten_command(out)
            == "git -C /tmp/repo status; git -C /tmp/repo log -1"
        )

    def test_semicolon_chained_non_git_follower_still_denies(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("cd /tmp/repo; git status; ls subdir/")
        hso = _reason(out)
        _assert_warn(hso)


class TestSharedHelperPinsBothCallers:

    def test_find_is_find_segment_strips_env_assignment(self) -> None:
        assert dispatch_checks._find_is_find_segment("FOO=1 find /repo -name x")

    def test_find_is_find_segment_strips_wrapper_word(self) -> None:
        assert dispatch_checks._find_is_find_segment("sudo find /repo -name x")

    def test_find_is_find_segment_strips_chained_prefixes(self) -> None:
        assert dispatch_checks._find_is_find_segment("FOO=1 sudo BAR=2 find /repo -name x")

    def test_find_is_find_segment_rejects_non_find(self) -> None:
        assert not dispatch_checks._find_is_find_segment("FOO=1 echo find")

    def test_offer_git_c_strips_env_assignment_before_cd(self) -> None:
        out = _enveloped(guard.check_offer_git_c)("FOO=1 cd /repo && git log -1")
        assert out is not None

    def test_strip_leading_env_and_wrappers_returns_literal_suffix(self) -> None:
        seg = "FOO=1 sudo BAR=2 find /repo"
        stripped = dispatch_checks._strip_leading_env_and_wrappers(seg)
        assert stripped == "find /repo"
        assert seg.endswith(stripped)


class TestMultiRepoContainerCwdAllows:
    """A cwd that is the parent of the target repo (a cloud session's
    container dir) is the multi-repo shape: pass through, don't deny."""

    def test_container_parent_cwd_with_non_git_follower_allows(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        out = _enveloped(guard.check_offer_git_c)(
            "cd %s && git status && ls subdir/" % repo, cwd=str(tmp_path)
        )
        assert out is None


class TestFollowerShellSyntaxNotQuoted:
    def test_redirections_survive_in_suggestion(self, tmp_path: Path) -> None:
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        out = _enveloped(guard.check_offer_git_c)(
            "cd %s && git status; which pnpm >/dev/null 2>&1" % scratch,
            cwd=str(tmp_path / "elsewhere"),
        )
        reason = _reason(out)["additionalContext"]
        assert "'git -C <path>'" in reason or "'git -C %s'" % scratch in reason
        assert "\n" not in reason


def test_heredoc_follower_kept_verbatim(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    cmd = "cd %s && git status && python3 - <<'X'\nprint('a b')\nX" % scratch
    out = _enveloped(guard.check_offer_git_c)(cmd, cwd=str(tmp_path / "elsewhere"))
    if out is not None:
        reason = _reason(out)["additionalContext"]
        assert "'<<X'" not in reason and "\"print('a b')\"" not in reason


def test_read_only_cd_git_pipeline_warns_with_suggestion_never_denies() -> None:
    out = envelope_of(
        guard.check_offer_git_c(
            "cd /r && git log -1; sed -n 1,5p f ; ls d | grep x"
        )
    )
    hso = _reason(out)
    _assert_warn(hso)
    assert "'git -C /r'" in hso["additionalContext"]


def test_rewrite_and_deny_are_records_carrying_a_subagent_route() -> None:
    from coordinator_core.guard_messages.alternative_record import (
        AlternativeRecord,
        Audience,
        EscalationRoute,
        Override,
    )
    from coordinator_core.guard_messages.render import render

    rewrite = guard.check_offer_git_c("cd /repo && git log -1")
    deny = guard.check_offer_git_c("cd /repo && git status && ls rel/path")
    for record, kind in ((rewrite, "rewrite"), (deny, "advisory")):
        assert isinstance(record, AlternativeRecord) and record.verdict_kind == kind
        assert any(isinstance(m, Override) for m in record.members)
        assert any(isinstance(m, EscalationRoute) for m in record.members)
        text = str(render(record, Audience.SUBAGENT))
        assert "COORDINATOR_ALLOW_CD_PREFIX" not in text
    assert rewrite.updated_input == {"command": "git -C /repo log -1"}


_ADVISORY_CAP = 150


@pytest.mark.parametrize(
    "cmd",
    [
        "cd /tmp/repo && git status && ls subdir/",
        "cd /tmp/repo && git status; which pnpm >/dev/null 2>&1",
        "cd /" + "d" * 200 + " && git status && ls x",
    ],
)
def test_advisory_is_one_line_under_byte_cap_in_both_texts(cmd: str) -> None:
    record = guard.check_offer_git_c(cmd)
    assert record is not None
    for text in (record.summary, record.em_text):
        assert "\n" not in text
        assert len(text.encode("utf-8")) < _ADVISORY_CAP
        assert "Did you mean" not in text and "Not anchored" not in text


def test_no_advisory_without_git_after_cd() -> None:
    assert guard.check_offer_git_c("cd /tmp/repo && ls") is None
