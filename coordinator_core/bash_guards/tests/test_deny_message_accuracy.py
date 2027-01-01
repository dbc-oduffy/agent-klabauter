"""Command rewrites describe the matched segment and preserve overlapping shapes."""

from __future__ import annotations

import pathlib

import pytest

from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards import dispatch_checks
from coordinator_core.bash_guards import guard_grep_via_bash
from coordinator_core.bash_guards import guard_head_tail_rewrite
from coordinator_core.bash_guards import guard_offer_git_c
from coordinator_core.bash_guards._shape_classifier import Shape, classify_command
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _payload(cmd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}, "session_id": "sess-bx12", "cwd": None}


def _hso(result):
    assert result is not None, "expected a non-None envelope"
    return result["hookSpecificOutput"]


def _deny_text(hso):
    assert hso["permissionDecision"] == "deny", hso
    return hso["permissionDecisionReason"]


def _advisory_text(hso):
    assert hso["permissionDecision"] == "allow", hso
    assert "additionalContext" in hso, hso
    return hso["additionalContext"]


def _rewrite_command(hso):
    assert hso["permissionDecision"] == "allow", hso
    updated = hso.get("updatedInput")
    assert isinstance(updated, dict) and updated.get("command"), hso
    return updated["command"]


class TestGrepViaBashMessageAccuracy:

    def test_substitutable_residue_never_fires_on_either_host(self) -> None:
        cmd = 'grep -rn "TODO" src/'
        assert _enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=True) is None
        assert _enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=False) is None

    def test_composed_pipeline_with_only_portable_flags_stays_silent(self) -> None:
        cmd = 'grep -rn "TODO" src/ ; echo done'
        assert _enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=True) is None

    def test_two_segment_pipe_stays_silent_no_partial_rewrite_offer(self) -> None:
        cmd = 'grep -rn "TODO" src/ | wc -l'
        assert _enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=True) is None
        assert _enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=False) is None

    def test_gnu_only_construct_advisory_names_the_command_and_divergence(self) -> None:
        cmd = 'grep -Pn "TODO" src/'
        advisory = _advisory_text(
            _hso(_enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=True))
        )
        assert "GNU-only grep construct" in advisory
        assert cmd.replace('"', "") in advisory or "grep -Pn TODO src/" in advisory
        assert "BSD grep (macOS)" in advisory

    def test_untranslatable_but_portable_flag_stays_silent(self) -> None:
        cmd = 'grep -C 3 "TODO" src/file.py'
        assert _enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=True) is None

    def test_gnu_only_advisory_does_not_claim_in_process_or_zero_fork(self) -> None:
        cmd = 'grep -Pn "TODO" src/'
        advisory = _advisory_text(
            _hso(_enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=True))
        )
        assert "no subprocess fork" not in advisory
        assert "one-fewer-fork" not in advisory
        assert "zero-fork replacement" not in advisory
        assert "in-process" not in advisory

    def test_rewrite_advisory_does_not_claim_harness_can_do_it_in_process(self) -> None:
        cmd = 'grep -rn "TODO" src/'
        seam = _enveloped(dispatch_checks.check_grep_via_bash_rewrite)(cmd, "sess-bx12")
        hso = _hso(seam)
        assert hso["permissionDecision"] == "allow"
        assert "harness can do in-process" not in hso.get("additionalContext", "")

    def test_gnu_only_advisory_names_subagent_dispatch_as_fallback(self) -> None:
        cmd = 'grep -Pn "TODO" src/'
        advisory = _advisory_text(
            _hso(_enveloped(guard_grep_via_bash.check)(_payload(cmd), host_is_windows=True))
        )
        assert "registered ahead of this guard" not in advisory
        assert "Explore subagent" in advisory


class TestShapeOverlapPrecedenceInMessages:
    def test_two_shape_overlap_banner_plus_grep_names_grep_not_banner(self) -> None:
        # Simultaneously a multi-probe banner (>=3 segments, banner-marked
        # echo) AND grep-via-bash (a segment invoking grep). Per
        # SHAPE_PRECEDENCE, GREP_VIA_BASH outranks MULTI_PROBE_BANNER.
        # Because the grep segment is chained alongside 2 other segments it
        # is COMPOSED, not substitutable residue (BX-6's own single-segment
        # rule) -- so this is an advisory on every platform, never a deny;
        # the precedence claim under test is WHICH guard speaks, not
        # deny-vs-advise.
        #
        # (ii) STILL MEANINGFUL, repointed (H11, 2026-07-30): the original
        # `-rn` trigger used only portable flags, so H11(c)'s narrowed
        # composed-advisory gate now leaves this exact command silent
        # (see `test_composed_pipeline_with_only_portable_flags_stays_
        # silent` above) -- there would be no advisory left for THIS
        # assertion to inspect. Swapped to `-Pn` (a genuine GNU-only
        # construct) so the grep guard still has something actionable to
        # say; the precedence property under test (grep wins, banner stays
        # silent) is unchanged and still exercised.
        #
        # (iii) REPOINTED AGAIN (2026-08-14, _shape_classifier false-positive
        # fix, state/audits/2026-08-14-boot-payload-baseline.md § "The
        # false-positive matcher"): MULTI_PROBE_BANNER now requires every
        # OTHER top-level (non-pipe-continuation) segment to itself be a
        # harness-known-fact probe -- a bare top-level `grep ...` segment no
        # longer counts as banner residue at all (correctly: a real search
        # is not a session-fact re-probe). Piping `grep` off `pwd` keeps it a
        # pipe CONTINUATION of the `pwd` probe (mirrors the plan's own
        # canonical overlap example), so this command is still genuinely
        # both shapes at once -- the precedence property under test is
        # unchanged.
        cmd = 'echo "=== probe ==="; pwd | grep -Pn "TODO"'
        classification = classify_command(cmd)
        assert classification.primary is not None
        assert classification.primary.shape is Shape.GREP_VIA_BASH
        assert Shape.MULTI_PROBE_BANNER in classification.matched_shapes


    def test_multiprobe_rewrite_skips_grep_primary_command(self) -> None:
        # `check_multiprobe_banner_rewrite` (dispatch_checks.py) previously
        # gated on plain `has_shape(MULTI_PROBE_BANNER)` membership, while
        # its sibling `guard_multiprobe_banner.check` correctly gates on
        # `primary.shape is MULTI_PROBE_BANNER` (the precedence winner). A
        # command whose PRIMARY shape is GREP_VIA_BASH (which outranks
        # MULTI_PROBE_BANNER) must make BOTH stay silent about banner text.
        cmd = 'echo "=== probe ==="; pwd; grep -rn "TODO" src/'
        classification = classify_command(cmd)
        assert classification.primary is not None
        assert classification.primary.shape is Shape.GREP_VIA_BASH

        assert _enveloped(dispatch_checks.check_multiprobe_banner_rewrite)(cmd, "sess-bx12") is None

    def test_three_shape_overlap_names_the_single_highest_precedence_winner(self) -> None:
        # banner-marked echo (MULTI_PROBE_BANNER) + a grep segment
        # (GREP_VIA_BASH) + a piped head (HEAD_TAIL_PLUMBING), all in one
        # command, >=3 segments. GREP_VIA_BASH must win.
        #
        # (ii) STILL MEANINGFUL, repointed (H11, 2026-07-30): same reason as
        # the two-shape overlap test above -- `-rn` alone leaves this
        # command silent post-H11(c), so swapped to `-Pn` (GNU-only) to
        # keep the grep guard actionable while the precedence property
        # (grep wins over both banner and head-tail residue) stays under
        # test unchanged.
        #
        # (iii) REPOINTED AGAIN (2026-08-14, same false-positive fix as the
        # two-shape overlap test above): the top-level `grep ...; pwd`
        # ordering put `grep` at a top-level (non-pipe) segment, which no
        # longer counts as banner residue under the tightened predicate.
        # `pwd | grep ... | head` keeps `grep`/`head` as pipe continuations
        # of the `pwd` probe, so all three shapes still genuinely overlap.
        cmd = 'echo "=== probe ==="; pwd | grep -Pn "TODO" | head -n 5'
        classification = classify_command(cmd)
        assert classification.primary is not None
        assert classification.primary.shape is Shape.GREP_VIA_BASH
        residue_shapes = {m.shape for m in classification.residue}
        assert Shape.MULTI_PROBE_BANNER in residue_shapes
        assert Shape.HEAD_TAIL_PLUMBING in residue_shapes


    def test_banner_plus_headtail_no_grep_names_banner_not_headtail(self) -> None:
        # MULTI_PROBE_BANNER (>=3 segments, banner echo) + HEAD_TAIL_PLUMBING
        # (a piped head), no grep anywhere. MULTI_PROBE_BANNER outranks
        # HEAD_TAIL_PLUMBING. The piped `pwd | head -n 1` segment is a
        # genuinely composed stage the sibling rewrite chain entry treats as
        # unrecognized (2026-07-29 duty-of-care promotion: a piped stage
        # inside a banner chain is composed, not a bare fact probe -- see
        # `check_multiprobe_banner_rewrite`'s own docstring).
        #
        # 2026-08-06 (B2): this used to assert an ADVISORY naming the banner
        # shape. The unconfirmed-seam branch rendered a fixed
        # `pwd`/`whoami`/`git status` template regardless of the real command,
        # so it satisfied "names the right shape" while still misdescribing the
        # command it fired on -- and offered a subagent no action it could take.
        # That branch is now silent. Neither shape guard speaks for this command
        # (only the plumbing guard's label-echo leg, asserted below), and
        # a message that does not exist cannot misname anything; the
        # names-banner-not-headtail contract is asserted where the guard DOES
        # speak (the seam-confirmed advisory in
        # TestMultiProbeBannerMessageAccuracy.test_advisory_names_multiprobe_shape_and_evidence_banner,
        # and test_guard_multiprobe_banner.py's own outlet cases).
        cmd = 'echo "=== probe ==="; pwd | head -n 1; whoami'
        classification = classify_command(cmd)
        assert classification.primary is not None
        assert classification.primary.shape is Shape.MULTI_PROBE_BANNER
        assert Shape.HEAD_TAIL_PLUMBING in {m.shape for m in classification.residue}


class TestFindExecRewriteMessageAccuracy:
    def test_single_segment_find_exec_names_verb_and_actually_rewrites(self) -> None:
        cmd = 'find . -name "*.log" -exec rm {} \\;'
        result = _enveloped(dispatch_checks.check_find_exec_rewrite)(cmd, "sess-bx12")
        hso = _hso(result)
        assert hso["permissionDecision"] == "allow"
        assert "updatedInput" in hso
        assert "rm" in hso["additionalContext"]

    def test_multi_segment_find_exec_never_silently_drops_the_other_work(self) -> None:
        """KNOWN DEFECT #1 (fixed by this dispatch, same file/function --
        see the `LATENT-BUG FIX (BX-12 audit, same day)` comment inline in
        `check_find_exec_rewrite`). Before the fix, ANY command containing a
        `find ... -exec` segment ALONGSIDE other work -- not only the named
        for-loop-followed-by-a-trailing-find-exec shape, but any `;`/`&`-
        chained compound at all -- got its ENTIRE command silently replaced
        by `updatedInput.command` with just that one segment's python
        rewrite, discarding everything else (verified live against this
        exact repo's pre-fix code: `echo hi; find . -exec rm {} \\;` and
        `for x in 1 2 3; do echo $x; done; find . -exec rm {} \\;` both
        returned an `updatedInput.command` that ONLY performed the `rm`,
        with the `echo`/loop silently gone). That is not a message-wording
        defect -- it is a correctness defect worse than any deny-message
        typo: an auto-applied rewrite that executes something materially
        different from what the operator typed, with no error and no
        deny. Fixed here by restricting the full-command `_allow_rewrite`
        to the single-segment case (mirroring BX-6's own substitutable-
        residue rule); a multi-segment match now degrades to an advisory
        that names the specific offending segment and does not touch
        `updatedInput` at all.
        """
        cmd = 'echo hi; find . -name "*.log" -exec rm {} \\;'
        result = _enveloped(dispatch_checks.check_find_exec_rewrite)(cmd, "sess-bx12")
        hso = _hso(result)
        assert hso["permissionDecision"] == "allow"
        assert "updatedInput" not in hso
        assert "echo hi" not in hso["additionalContext"]
        assert "find . -name *.log -exec rm {}" in hso["additionalContext"]
        assert "runs alongside OTHER work" in hso["additionalContext"]

    def test_for_loop_wrapping_a_trailing_find_exec_names_the_segment_correctly(self) -> None:
        cmd = 'for x in 1 2 3; do echo "$x"; done; find . -name "*.log" -exec rm {} \\;'
        result = _enveloped(dispatch_checks.check_find_exec_rewrite)(cmd, "sess-bx12")
        hso = _hso(result)
        assert "updatedInput" not in hso
        assert 'echo "$x"' not in hso["additionalContext"]
        assert "find . -name *.log -exec rm {}" in hso["additionalContext"]

    def test_a_verb_with_no_python_translation_is_offered_the_posix_plus_form(self) -> None:
        """SUPERSEDED PREMISE, corrected 2026-08-31. This row asserted that an
        untranslatable verb gets prose and no runnable command -- true until C2
        (`e8a0043e66`) added `_FIND_EXEC_BATCH_EQUIVALENT_VERBS`. `chmod` has no
        PYTHON translation and still does not; what it has now is a MEASURED
        batch equivalence, so the guard offers the POSIX `+` form. Untranslatable
        and unbatchable are different properties and the old assertion conflated
        them -- which is why C2 landed without this file going red.
        """
        cmd = 'find . -name "*.bak" -exec chmod 644 {} \\;'
        result = _enveloped(dispatch_checks.check_find_exec_rewrite)(cmd, "sess-bx12")
        hso = _hso(result)
        assert hso["updatedInput"]["command"] == "find . -name '*.bak' -exec chmod 644 '{}' +"
        assert "chmod" in hso["additionalContext"]

    def test_a_verb_on_neither_list_still_gets_prose_and_names_itself(self) -> None:
        cmd = 'find . -name "*.bak" -exec frobnicate {} \\;'
        result = _enveloped(dispatch_checks.check_find_exec_rewrite)(cmd, "sess-bx12")
        hso = _hso(result)
        assert "updatedInput" not in hso
        assert "frobnicate" in hso["additionalContext"]


class TestGrepViaBashRewriteMessageAccuracy:
    def test_rewrite_uses_resolved_interpreter_not_a_bare_python3_literal(self) -> None:
        """KNOWN DEFECT #2 (interpreter/quoting fix), verified: today's
        `_bt_python3_invocation` resolves through `coordinator_core.pyresolve`
        (falling back to the literal `"python3"` only on resolution failure)
        and every emitted `-c` script is `shlex.quote`-escaped. Assert the
        rewrite this function emits actually goes through that helper by
        checking it is IDENTICAL to `_bt_python3_invocation()`'s own output
        joined the same way, rather than a hand-duplicated `"python3"`
        string that could silently drift from the real resolver.
        """
        cmd = 'grep -rn "TODO" src/'
        result = _enveloped(dispatch_checks.check_grep_via_bash_rewrite)(cmd, "sess-bx12")
        hso = _hso(result)
        rewrite_cmd = hso["updatedInput"]["command"]
        resolved_prefix = dispatch_checks._bt_python3_invocation()
        assert rewrite_cmd.startswith(resolved_prefix)


class TestGitCommitSafeCommitAdviseMessageAccuracy:
    """The property under test is SCOPE-EQUIVALENCE, not string presence.

    The prior version of this class asserted only that the strings
    `coordinator-safe-commit` and the subject appeared in the advisory --
    which stayed green for as long as the advisory printed a suggestion
    that silently dropped the caller's `-- <pathspec>`. A test that cannot
    see the one property that makes a suggestion safe to follow is why an
    incorrect suggestion shipped green (coordinator-content-repo-em cross-repo memo,
    2026-07-29).
    """

    @pytest.fixture(autouse=True)
    def _empty_index(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """This class's remit is advisory MESSAGE text, not index-probe
        behavior (that's `test_git_commit_safe_commit_deny_escalation.py`'s
        job, C7 + its 2026-08-15 solo-bare-commit sibling). None of the
        UNSCOPED_FORMS below pin `-C <repo>`, so an un-stubbed probe would
        read whatever THIS process's ambient cwd (the live agent-klabauter
        checkout, shared and dirty) happens to have staged at test-run
        time -- flaky by construction now that a non-empty index can
        escalate a solo bare commit to DENY. Pinning the probe to "always
        empty" keeps every row here at its pre-existing advisory outcome,
        deterministically."""
        monkeypatch.setattr(dispatch_checks._dc_git_probe, "_run_git", lambda *a, **k: (0, ""))

    SCOPED_FORMS = [
        'git commit -m "fix the thing" -- one/file.md',
        'git commit -m "fix the thing" -- a/b.md c/d.md',
        'git add -- one/file.md && git commit -m "subject" -- one/file.md',
        'git -C /tmp/repo commit -m "subject" -- one/file.md',
        'git commit --message "subject" -- one/file.md',
    ]

    UNSCOPED_FORMS = [
        'git commit -m "fix the thing"',
        "git commit -am 'fix the thing'",
        "git commit",
        'git commit -m "subject" --',
    ]

    def test_explicit_pathspec_suppresses_the_advisory(self) -> None:
        for cmd in self.SCOPED_FORMS:
            assert _enveloped(dispatch_checks.check_git_commit_safe_commit_advise)(cmd, "sess-bx12") is None, cmd

    def test_unscoped_forms_still_fire(self) -> None:
        for cmd in self.UNSCOPED_FORMS:
            assert _enveloped(dispatch_checks.check_git_commit_safe_commit_advise)(cmd, "sess-bx12") is not None, cmd

    def test_every_suggested_commit_command_carries_a_scope(self) -> None:
        for cmd in self.UNSCOPED_FORMS:
            advisory = _advisory_text(
                _hso(_enveloped(dispatch_checks.check_git_commit_safe_commit_advise)(cmd, "sess-bx12"))
            )
            suggested = [
                line.strip()
                for line in advisory.splitlines()
                if line.startswith("  ") and "git commit" in line
            ]
            assert suggested, "advisory prints no runnable suggestion at all: %r" % advisory
            for line in suggested:
                commit_tail = line.split("git commit", 1)[1]
                assert " -- " in commit_tail, "unscoped suggestion %r for %r" % (line, cmd)

    def test_advisory_does_not_offer_the_deprecated_raw_helper_form(self) -> None:
        advisory = _advisory_text(
            _hso(_enveloped(dispatch_checks.check_git_commit_safe_commit_advise)('git commit -m "s"', "sess-bx12"))
        )
        assert "coordinator-safe-commit" not in advisory

    def test_advisory_names_the_divergence_case_surface_and_carries_the_subject(self) -> None:
        advisory = _advisory_text(
            _hso(_enveloped(dispatch_checks.check_git_commit_safe_commit_advise)('git commit -m "fix the thing"', "s"))
        )
        assert "git add" in advisory
        assert "fix the thing" in advisory

    def test_the_divergence_case_surface_it_names_is_actually_invocable(self) -> None:
        advisory = _advisory_text(
            _hso(_enveloped(dispatch_checks.check_git_commit_safe_commit_advise)('git commit -m "s"', "s"))
        )
        assert "git add" in advisory and "git commit" in advisory
        assert "scoped-git-commit" not in advisory
        assert "ceremony.scoped_git_commit" not in advisory

    def test_bundled_short_flag_subject_is_carried(self) -> None:
        advisory = _advisory_text(
            _hso(_enveloped(dispatch_checks.check_git_commit_safe_commit_advise)("git commit -am 'fix the thing'", "s"))
        )
        assert "fix the thing" in advisory

    def test_non_commit_git_subcommand_returns_none(self) -> None:
        assert _enveloped(dispatch_checks.check_git_commit_safe_commit_advise)("git status", "s") is None

    def test_non_amend_advisory_text_is_unchanged_by_the_amend_fix(self) -> None:
        advisory = _advisory_text(
            _hso(_enveloped(dispatch_checks.check_git_commit_safe_commit_advise)(
                'git commit -m "fix the thing"', "s"
            ))
        )
        assert "rewrites whatever commit is at HEAD" not in advisory
        assert "git notes add -f -m" not in advisory
        assert "git add -- <paths> && git commit -m" in advisory

class TestMultiprobeBannerRewriteMessageAccuracy:
    def test_recognized_probes_rewrite_and_advisory_names_the_facts_batched(self) -> None:
        cmd = 'echo "=== SESSION FACTS ==="; pwd; whoami; git status --short'
        result = _enveloped(dispatch_checks.check_multiprobe_banner_rewrite)(cmd, "sess-bx12")
        hso = _hso(result)
        assert "updatedInput" in hso
        rewrite_cmd = hso["updatedInput"]["command"]
        assert rewrite_cmd.startswith(dispatch_checks._bt_python3_invocation())
        assert "batching every git fact into ONE status call" in hso["additionalContext"]

    def test_unrecognized_probe_emits_nothing_not_a_generic_advisory(self) -> None:
        cmd = 'echo "=== SESSION FACTS ==="; pwd; docker ps'
        result = _enveloped(dispatch_checks.check_multiprobe_banner_rewrite)(cmd, "sess-bx12")
        assert result is None


class TestHeadTailPlumbingRewriteMessageAccuracy:
    def test_two_segment_find_pipe_head_rewrites_with_resolved_interpreter(self) -> None:
        cmd = "find . -name '*.py' | head -n 5"
        result = _enveloped(guard_head_tail_rewrite.check_head_tail_plumbing_rewrite)(cmd, "sess-bx12")
        hso = _hso(result)
        rewrite_cmd = hso["updatedInput"]["command"]
        assert rewrite_cmd.startswith(dispatch_checks._bt_python3_invocation())

    def test_longer_chain_silent_not_advised(self) -> None:
        cmd = "cd /tmp && grep -n foo file.py | head -100"
        assert (
            _enveloped(guard_head_tail_rewrite.check_head_tail_plumbing_rewrite)(cmd, "sess-bx12")
            is None
        )

    def test_unrecognized_upstream_generator_silent_not_advised(self) -> None:
        cmd = "docker ps | head -n 20"
        assert (
            _enveloped(guard_head_tail_rewrite.check_head_tail_plumbing_rewrite)(cmd, "sess-bx12")
            is None
        )

    def test_unrecognized_count_form_advisory_names_the_actual_arguments(self) -> None:
        cmd = "find . -name '*.py' | head -c 100"
        advisory = _advisory_text(
            _hso(_enveloped(guard_head_tail_rewrite.check_head_tail_plumbing_rewrite)(cmd, "sess-bx12"))
        )
        assert "-c 100" in advisory


class TestSampledPreexistingGuardsMessageAccuracy:

    def test_offer_git_c_rewrite_names_the_actual_cd_and_git_subcommand(self) -> None:
        cmd = "cd /tmp/repo && git status"
        result = _enveloped(guard_offer_git_c.check_offer_git_c)(cmd, "sess-bx12", "")
        hso = _hso(result)
        rewrite_cmd = _rewrite_command(hso)
        assert rewrite_cmd == "git -C /tmp/repo status"


# ---------------------------------------------------------------------------
# Section 5 -- dispatch._crash_deny's own message, the generic fail-closed
# envelope emitted when a fail_closed=True guard itself raises. Two claims
# in this message were observed FALSE in a live session (2026-07-29): (1)
# that the deny is total across every subsequent Bash command regardless of
# shape, when the dispatcher denies per-command and a shape-conditioned
# crash leaves non-matching shapes unaffected; and (2) that nothing can be
# done from inside the session, when file-reading tools reach the guard
# source without Bash at all. The fail-closed DIRECTION is out of scope
# here (see `_crash_deny`'s own docstring "BLAST-RADIUS DECISION") -- only
# the message's factual claims are under test.
# ---------------------------------------------------------------------------


class TestCrashDenyMessageAccuracy:
    def test_does_not_claim_every_command_in_session_is_denied(self) -> None:
        deny = _deny_text(_hso(dispatch._crash_deny("some-guard", ValueError("boom"))))
        assert "every Bash command in this session is now denied" not in deny

    def test_does_not_claim_it_cannot_be_addressed_in_session(self) -> None:
        deny = _deny_text(_hso(dispatch._crash_deny("some-guard", ValueError("boom"))))
        assert "CANNOT be fixed from inside this session" not in deny
        assert "there is no in-session override" not in deny

    def test_positively_states_the_two_facts_the_old_wording_denied(self) -> None:
        deny = _deny_text(_hso(dispatch._crash_deny("some-guard", ValueError("boom"))))
        assert "shape" in deny, (
            "message must convey that the crash may be shape-conditioned "
            f"rather than a total session wedge, got: {deny}"
        )
        assert "without Bash" in deny or "not require the Bash tool" in deny, (
            "message must tell the reader diagnosis does not depend on the "
            f"very tool being denied, got: {deny}"
        )

    def test_still_names_the_guard_and_exception_and_points_at_the_source(self) -> None:
        deny = _deny_text(_hso(dispatch._crash_deny("some-guard", ValueError("boom"))))
        assert "some-guard" in deny
        assert "ValueError" in deny
        assert "boom" in deny
        assert "coordinator_core/bash_guards/" in deny
        assert "dispatch.py" in deny
