"""Smoke tests for coordinator_core.bash_guards.block_subagent_destructive_action.

Not a full golden-parity corpus (that's a later W3b/plan-AC2 deliverable) --
representative payloads exercising Layer 1 surface-gating, the DUAL
OR-resolver identity axis, the AMBIGUOUS fail-closed path, and a
representative slice of the Layer-2 git deny/allow ladder (including the
near-miss --force-with-lease boundary the recipe explicitly flags).

Uses `monkeypatch` on the module's `resolve_effective_types` import to avoid
needing a real git repo + back-pointer chain on disk for AMBIGUOUS/back-pointer
cases; PRIMARY-leg (`agent_type`) cases exercise the real resolver end-to-end
since they need no git_root at all.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from coordinator_core.bash_guards import block_subagent_destructive_action as guard
from coordinator_core.guard_messages.testing import envelope_of

pytestmark = pytest.mark.complete


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))


def _payload(command, agent_id: str | None = "deadbeef0123", agent_type=None, session_id: str = "sess1"):
    p = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": session_id,
        "cwd": None,
    }
    if agent_id is not None:
        p["agent_id"] = agent_id
    if agent_type is not None:
        p["agent_type"] = agent_type
    return p


def test_add_commit_deny_kind_names_commit_route_and_others_do_not() -> None:
    from coordinator_core.bash_guards._commit_route import COMMIT_ROUTE

    for kind in (
        "git -C add (only into a repo under the session scratchpad)",
        "git -C commit (only into a repo under the session scratchpad)",
    ):
        reason = guard._build_reason(kind, "a", "coordinator:executor", "cmd", "cmd")
        assert COMMIT_ROUTE in reason
    other = guard._build_reason("some other kind", "a", "coordinator:executor", "cmd", "cmd")
    assert COMMIT_ROUTE not in other


def test_non_bash_tool_allows() -> None:
    payload = {"tool_name": "Write", "tool_input": {"command": "git rebase -i"}}
    assert _enveloped(guard.check)(payload) is None


def test_no_agent_id_allows_even_destructive_git() -> None:
    # Top-level EM call -- no agent_id in payload at all.
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git rebase -i HEAD~3"},
        "session_id": "sess1",
    }
    assert _enveloped(guard.check)(payload) is None


def test_benign_command_allows_before_identity_cost() -> None:
    payload = _payload("ls -la && grep foo bar.txt", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_rebase_denies() -> None:
    payload = _payload("git rebase -i HEAD~3", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "git rebase" in reason
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_git_status_allows_safe_forward() -> None:
    payload = _payload("git status", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_push_force_denies() -> None:
    payload = _payload("git push --force origin work/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_push_force_with_lease_near_miss_allows() -> None:
    # Recipe-flagged near-miss: --force-with-lease must NOT match the
    # --force boundary pattern.
    payload = _payload(
        "git push --force-with-lease origin work/foo", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_reset_hard_denies() -> None:
    payload = _payload("git reset --hard origin/main", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git reset --hard" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_novel_verb_default_denies() -> None:
    # "gc" is not on the safe-forward allowlist -> default-deny.
    payload = _payload("git gc --aggressive", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "default-deny" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_rm_recursive_force_denies() -> None:
    payload = _payload("rm -rf state/scratch/", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_rm_recursive_force_inside_a_scratch_looking_path_still_denies() -> None:
    # Regression for the 2026-08-03 rm-carve-out proposal: the PM took the
    # standing offer to ship the message correction ALONE, with no
    # scratchpad/temp-root exception of any kind. A target that LOOKS like
    # a session scratchpad path must deny exactly the same as any other rm.
    payload = _payload(
        "rm -rf /private/tmp/claude-501/some-repo/some-session/scratchpad/file.txt",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_rm_deny_message_does_not_advise_a_sandbox_scoping_that_does_not_exist() -> None:
    # Regression for state/improvement-queue/2026-08-03-destructive-action-
    # deny-advises-a-sandbox-scoping-that-does-not-exist.yaml: the deny must
    # NEVER tell a subagent to "scope the op to your sandbox dir" (or any
    # other path-based carve-out) when no such mechanism is implemented.
    # This is the core regression -- it must keep passing even if the exact
    # wording of the message changes again later.
    payload = _payload("rm -rf state/scratch/", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "sandbox dir" not in reason
    assert "Scope the op" not in reason
    assert "denied OUTRIGHT" not in reason
    assert "any other exception" not in reason
    assert "paths.scratch_root" in reason


def test_rm_bare_path_allows() -> None:
    payload = _payload("rm state/scratch/one-file.txt", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_chmod_recursive_denies() -> None:
    payload = _payload("chmod -R 755 some_dir/", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "chmod/chown -R" in result["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize(
    "command, denied",
    [
        ("chmod +x probe.sh && grep -r needle src/", False),
        ("chmod +x probe.sh; ls -R src/", False),
        ("chmod +x probe.sh\ncp -r a b", False),
        ("grep -r needle src/ | head; chmod 644 out.txt", False),
        ("bash -c 'chmod +x probe.sh && grep -r needle src/'", False),
        ("ls -l && chmod -R 755 d/", True),
        ("chmod 755 'a;b' -R d/", True),
        ("chmod $(echo 755; true) -R d/", True),
        ("chmod 755 2>&1 -R d/", True),
        ("chmod 755 \\\n -R d/", True),
        ("bash -c 'true; chmod -R 755 d/'", True),
        ("chmod +x a.sh; chown -R me d/", True),
    ],
)
def test_only_the_chmods_own_recursive_flag_denies(command: str, denied: bool) -> None:
    result = guard.check(_payload(command, agent_type="coordinator:executor"))
    assert (result is not None) == denied, result


def test_chmod_non_recursive_allows() -> None:
    payload = _payload("chmod +x some_script.sh", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_generic_branch_deny_message_trimmed_below_prior_measurement() -> None:
    # C8a trim attempt (docs/plans/2026-09-11-trim-the-remaining-over-cap-
    # guard-messages.md): the intro/tail prose was shortened without
    # dropping the `Denied:`/`Command:` diagnostic lines, the "not a
    # capability boundary" disclaimer (pinned above), or the "No
    # subagent-reachable ... override exists" override-withholding fact.
    # Still over `MESSAGE_PROSE_CAP_BYTES` (220) -- the static skeleton
    # plus the mandatory `Guard:` tag exceeds it before any command text
    # is appended; see `guard_message_exemptions.py`'s manifest entry for
    # this cell for why no further cut is possible without reopening a
    # fixed defect or losing what-was-denied information.
    payload = _payload("git rebase -i HEAD~3", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert len(reason.encode("utf-8")) < 278, "generic-branch deny message regressed above its trimmed size"


def test_generic_branch_deny_message_does_not_advise_a_sandbox_scoping_that_does_not_exist() -> None:
    # The generic
    # git/rm/chmod-chown-R fallback branch of `_build_reason` had the same
    # phantom "scope it to your sandbox dir" advice the rm-specific branch
    # was fixed for; it has since been corrected in-place, but with no test
    # pinning the fix. `chmod -R` routes to this generic branch (unlike
    # `rm -rf`, which has its own dedicated branch and its own absence
    # test above) -- assert absence, not merely presence of new wording, so
    # a future prose-cap pass can't silently reintroduce it.
    payload = _payload("chmod -R 755 some_dir/", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "sandbox dir" not in reason
    assert "surface it to the EM" not in reason
    assert "engine op" in reason


def test_generic_branch_deny_message_states_shell_surface_not_capability_boundary() -> None:
    # Regression for state/bug-backlog/2026-08-10-the-git-verb-bash-guard-
    # does-not-stop-a-a1caf2991aa6.yaml: the generic fallback branch of
    # `_build_reason` used to claim the destructive-git surface was
    # "EM-locked" with "No subagent override" -- phrasing that reads as a
    # capability boundary. It is not one: no shell-token matcher can
    # constrain an interpreter, and a subagent that can run Python (or any
    # other interpreter) reaches git regardless, unseen by this guard. The
    # message must say so plainly, still deny the same way, and still tell
    # the caller what to do instead.
    payload = _payload("git gc --aggressive", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell surface" in reason
    assert "not a capability" in reason
    assert "interpreter" in reason
    assert "EM-locked" not in reason
    assert "No subagent override" not in reason
    assert "surface it to the EM" not in reason
    assert "engine op" in reason


def test_rm_deny_message_states_shell_surface_not_capability_boundary() -> None:
    # The rm branch (and the
    # machine-local branch below) claimed enforcement stronger than the
    # code holds ("denied OUTRIGHT ... no ... exception this guard will
    # honor", "There is NO subagent-honored override") with no disclosure
    # that this is a shell-token matcher, same bypass property as the
    # generic git branch's own disclaimer two branches down. Assert the
    # disclaimer landed here too, symmetrically, without weakening the
    # existing hard-deny wording pinned above.
    payload = _payload("rm -rf state/scratch/", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell surface" in reason
    assert "not a capability boundary" in reason
    assert "denied for subagents unless every" in reason


def test_machine_local_write_deny_message_states_shell_surface_not_capability_boundary() -> None:
    payload = _payload(
        "machine-local set repos.foo /tmp/evil", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shell surface" in reason
    assert "not a capability boundary" in reason
    assert "Surface it to the EM" not in reason and "EM-locked" not in reason.split("DR-125", 1)[-1]


def test_ambiguous_identity_denies_even_on_benign_looking_git(monkeypatch: pytest.MonkeyPatch) -> None:
    # The module no longer calls a single resolve_effective_types(payload, git_root)
    # seam -- check() now inlines the DUAL OR-resolver via resolve_git_root(),
    # _resolve_subagent_identity() (imported from write_guards.block_subagent_plan_body_write),
    # and _read_backpointer_subagent_type() (imported from bash_guards._helpers), each bound
    # into this module's own namespace by the `from X import name` statements at module
    # top -- so each is patched individually, on the `guard` module object, where check()
    # actually looks them up.
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(
        guard, "_read_backpointer_subagent_type", lambda git_root, agent_id: "AMBIGUOUS"
    )
    payload = _payload("git status", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "ambiguous agent identity" in reason
    assert "AMBIGUOUS" in reason


def test_empty_effective_type_confines_as_subagent(monkeypatch: pytest.MonkeyPatch) -> None:
    # agent_id resolves truthy, but BOTH the primary leg (payload agent_type,
    # absent here) and the secondary leg (_read_backpointer_subagent_type)
    # resolve empty -- effective_type ends up "". Fixed 2026-07-30: a
    # subagent whose kind is unresolvable is still a subagent and is denied
    # (fail-closed), not allowed on the lookup-miss.
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda git_root, agent_id: "")
    payload = _payload("git rebase -i", agent_type=None)
    payload["agent_id"] = "deadbeef0123"
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_unparseable_agent_id_with_known_agent_type_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    # _resolve_subagent_identity resolves to "" even though a raw agent_id was
    # supplied. Fixed 2026-07-30: raw_agent_id presence (not whether it
    # canonicalizes) is the EM/subagent discriminator, so this no longer
    # short-circuits to allow -- and here the PRIMARY leg (payload agent_type)
    # is already known as "coordinator:executor", so the guard denies via the
    # normal resolved-kind path, not merely the fail-closed unresolved-kind
    # default.
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "")
    payload = _payload("git rebase -i", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_no_command_allows() -> None:
    payload = {"tool_name": "Bash", "tool_input": {}, "agent_id": "deadbeef0123"}
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# Indirection-wrapper hardening (2026-07-21 addition -- see module docstring
# "INDIRECTION-WRAPPER HARDENING" and
# cross-repo/inbox/2026-07-20-claude-central-em-subagent-destructive-guard-
# indirection-bypass.md). Each wrapper shape gets a denied case; shapes this
# guard can RELIABLY parse (`-c <string>`, `env ... <cmd>`) also get a
# benign-passes case, to demonstrate the recurse-and-match path does not
# over-block content it can actually examine.
# ---------------------------------------------------------------------------


def test_indirection_bash_script_file_now_advises_not_denies() -> None:
    # RESHAPE (2026-08-06, C18d, docs/plans/2026-08-06-apply-guard-class-
    # census.md): `bash <file>` -- script content is not in the command text
    # at all, so this guard genuinely cannot see it. It no longer denies
    # outright; it advises (allow + additionalContext) instead.
    payload = _payload("bash repro.sh", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    context = hso["additionalContext"]
    assert "indirection wrapper" in context
    assert "ADVISORY" in context


def test_indirection_sh_script_file_advises_even_when_benign() -> None:
    # Same shape, memo's own "legitimate `bash run-tests.sh`" example --
    # now advises rather than denies, because the guard cannot examine the
    # file's content either way.
    payload = _payload("sh run-tests.sh", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "sh <file>" in hso["additionalContext"]


def test_indirection_bash_noexec_syntax_check_allows() -> None:
    # Bug fix (2026-07-21: state/bug-backlog/2026-07-21-subagent-guard-
    # false-positive-bash-n-syn-5ef6ef52e2f9.yaml): `-n`/`--noexec` puts the
    # shell in parse-only mode -- it executes NOTHING regardless of what
    # the target file contains, so this must NOT hit the outright-deny
    # `<file>` shape above.
    payload = _payload("bash -n repro.sh", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_sh_noexec_long_flag_syntax_check_allows() -> None:
    # `--noexec` is the long-flag spelling of the same `-n` behavior.
    payload = _payload("sh --noexec run-tests.sh", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_bash_n_as_filename_substring_still_advises() -> None:
    # Bypass-risk check: a filename that merely CONTAINS "-n" as a substring
    # (not a standalone token) must NOT be mistaken for the `-n` flag -- the
    # opaque `<file>` shape still fires (now as an advisory, not a deny).
    payload = _payload("bash weird-name.sh", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "indirection wrapper" in hso["additionalContext"]


def test_indirection_bash_n_after_script_path_still_advises() -> None:
    # Bypass-risk check: `-n` AFTER the script path is a positional argument
    # PASSED TO the script (bash stops parsing its own options at the first
    # non-option token), not a noexec flag governing bash itself -- the
    # script still runs, so this must still surface the advisory.
    payload = _payload("bash malicious.sh -n", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "indirection wrapper" in hso["additionalContext"]


# ---------------------------------------------------------------------------
# Indirection-advisory message shape (RESHAPE 2026-08-06, C18d -- see module
# docstring's new "RESHAPE" comment on `check()`). The prior B2/B3 "message
# honesty" tests pinned a long deny message's "Safe forward paths" guidance
# text; that guidance no longer exists because this shape no longer blocks
# at all -- these tests now pin the advisory's own shape instead.
# ---------------------------------------------------------------------------


def test_indirection_advisory_message_does_not_claim_blocking() -> None:
    # The prior deny message's opening line read "indirection is blocked for
    # subagents" -- an overclaim even before this reshape (a bare python3-
    # file invocation was always allowed unconditionally). Now that this
    # shape is advisory, not a deny, the message must not claim blocking.
    payload = _payload("bash repro.sh", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    context = hso["additionalContext"]
    assert "not blocked" in context
    assert "indirection is blocked for subagents" not in context


def test_indirection_deny_message_scratch_script_form_actually_allows() -> None:
    # A bare python3-file invocation is a plain allow (no advisory, no
    # deny) -- unaffected by the reshape, still verified directly.
    payload = _payload("python3 /tmp/scratch/repro.py", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_heredoc_fed_python3_destructive_payload_bypasses_inline_c_deny() -> None:
    # B3: the identical logical payload that denies inline via `-c` (see
    # `test_indirection_python_inline_c_destructive_payload_denies`)
    # allows when fed the same text via a heredoc instead -- a bare
    # python3 invocation (no `-c` token) is allowed unconditionally by
    # design, and `_strip_heredoc_bodies` removes the body before either
    # path is classified. Named divergence, not a defect -- see module
    # docstring.
    command = (
        "python3 <<'EOF'\n"
        "import subprocess\n"
        "subprocess.run(['git', 'push', '--force', 'origin', 'work/foo'])\n"
        "EOF"
    )
    payload = _payload(command, agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_inline_c_destructive_payload_denies() -> None:
    # `sh -c '<destructive>'` -- reliably parseable, recurse-matched against
    # the same rm deny regex used by the direct rm surface check.
    payload = _payload("sh -c 'rm -rf /tmp/scratch'", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "rm -r/-f" in reason
    assert "sh -c" in reason


def test_indirection_inline_c_benign_payload_allows() -> None:
    # Same wrapper shape, benign payload -- must NOT over-block since this
    # shape is reliably parseable.
    payload = _payload("sh -c 'echo hello world'", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_python_inline_c_destructive_payload_denies() -> None:
    # Memo's own explicit bypass example: `python -c '...'`.
    payload = _payload(
        "python -c 'import subprocess; subprocess.run([\"git\", \"push\", \"--force\"])'",
        agent_type="coordinator:executor",
    )
    # The embedded git literal is inside a python-source string, so this
    # exercises the recurse-into-payload path (git word present in the
    # unwrapped -c payload text) rather than a top-level literal match.
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "python -c" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_python_inline_c_readonly_git_word_probe_allows() -> None:
    # AC5 repro (docs/plans/2026-08-15-the-close-s-three-deferred-defects-
    # becom.md C3): a review-integrator's read-only probe -- the word "git"
    # appears only as quoted DATA (a substring count over file content),
    # no git binary invoked or invocable. Denied before this fix (the
    # INLINE-INTERPRETER CARVE-OUT routes any `python3 -c '...'` mentioning
    # "git" to the legacy free-text classifier, whose terminal catchall
    # denied on bare word presence).
    payload = _payload(
        'python3 -c "print(open(\'notes.txt\').read().count(\'git\'))"',
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_python_inline_c_readonly_git_word_probe_single_quoted_allows() -> None:
    # Same shape, single-quoted -c payload -- confirms the fix is not
    # tied to a specific quote style.
    payload = _payload(
        "python3 -c 'print(open(\"notes.txt\").read().count(\"git\"))'",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_python_inline_c_git_word_probe_with_grep_style_pattern_allows() -> None:
    # A grep-shaped read of the WORD "git" via re.search, same non-
    # invocation data-only shape as the reported incident.
    payload = _payload(
        'python3 -c "import re; print(bool(re.search(\'git\', open(\'f\').read())))"',
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_python_inline_c_destructive_payload_still_denies_after_catchall_fix() -> None:
    # AC6: the specific push --force free-text pattern (not the catchall
    # this fix narrows) still catches the memo's exact bypass example --
    # duplicate assertion of test_indirection_python_inline_c_destructive_
    # payload_denies, pinned again here directly alongside the fix.
    payload = _payload(
        "python3 -c 'import subprocess; subprocess.run([\"git\", \"push\", \"--force\"])'",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_python_inline_c_rebase_payload_still_denies() -> None:
    # AC6: `git rebase` free-text pattern still fires inside a -c payload.
    payload = _payload(
        "python3 -c \"import os; os.system('git rebase -i HEAD~3')\"",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_python_inline_c_reset_hard_payload_still_denies() -> None:
    # AC6: `git reset --hard` free-text pattern still fires inside a -c
    # payload.
    payload = _payload(
        "python3 -c \"import os; os.system('git reset --hard HEAD~1')\"",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_python_inline_c_stash_apply_payload_still_denies() -> None:
    # AC6: `git stash apply` free-text pattern still fires inside a -c
    # payload.
    payload = _payload(
        "python3 -c \"import os; os.system('git stash apply')\"",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_sh_c_unparseable_shell_segment_still_denies_via_catchall() -> None:
    # AC6: a genuinely unparseable REAL shell segment (unbalanced quote)
    # must keep the unchanged legacy catchall -- `strict=True`,
    # `subcmd is None` (not the interpreter-carve-out sentinel), so
    # `default_deny_on_unmatched` stays True. Uses a git-mentioning,
    # unterminated-quote segment to reach `_evaluate_git_segment_legacy`
    # via genuine unparseability rather than the -c carve-out.
    payload = _payload(
        "git gc 'unterminated",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "default-deny" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_unparseable_unknown_local_verb_is_not_denied() -> None:
    payload = _payload("git frobnicate 'unterminated", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is None or result["hookSpecificOutput"]["permissionDecision"] != "deny"


def test_evaluate_git_segment_legacy_default_deny_on_unmatched_true_denies_directly() -> None:
    # Direct unit coverage: an irreversible verb keeps the terminal catchall.
    assert guard._evaluate_git_segment_legacy("git gc --prune=now") == "unrecognized git verb (default-deny)"
    assert guard._evaluate_git_segment_legacy("some prose mentioning git only") is None


def test_evaluate_git_segment_legacy_default_deny_on_unmatched_false_allows_directly() -> None:
    # Direct unit coverage: False suppresses ONLY the terminal catchall.
    assert (
        guard._evaluate_git_segment_legacy(
            "some prose mentioning git only", default_deny_on_unmatched=False
        )
        is None
    )


def test_evaluate_git_segment_legacy_default_deny_on_unmatched_false_still_denies_push_force() -> None:
    # Direct unit coverage: False does NOT touch the specific push --force
    # pattern above the catchall.
    assert (
        guard._evaluate_git_segment_legacy(
            "subprocess.run(['git', 'push', '--force'])",
            default_deny_on_unmatched=False,
        )
        == "git push --force"
    )


def test_indirection_windows_bash_exe_backslash_path_inline_c_denies() -> None:
    # A2 fix: `C:\Windows\System32\bash.exe -c '<payload>'` -- the
    # memo's own explicit Windows-spelled bypass example. Before the fix,
    # `_evaluate_wrapper_indirection`'s raw `tokens[0].rsplit("/", 1)[-1]`
    # never stripped the `\`-separators or `.exe` suffix, so `head_base`
    # never equalled `bash` and the whole -c-indirection deny silently
    # never fired on Windows.
    payload = _payload(
        "C:\\Windows\\System32\\bash.exe -c 'git push origin main --force'",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "force" in reason.lower()


def test_indirection_windows_python_exe_backslash_path_inline_c_denies() -> None:
    # A2 fix: `C:\Python311\python.exe -c '<payload>'` -- second
    # Windows-spelled bypass example named in the finding.
    payload = _payload(
        "C:\\Python311\\python.exe -c \"import subprocess; "
        "subprocess.run(['git', 'push', 'origin', 'main', '--force'])\"",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_indirection_windows_bash_exe_backslash_path_benign_allows() -> None:
    # Same Windows-spelled interpreter head, benign payload -- must still
    # allow (the fix must not over-block ordinary Windows-spelled bash
    # invocations, only the destructive-indirection shapes).
    payload = _payload(
        'C:\\Windows\\System32\\bash.exe -c "echo hello world"',
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_normalize_windows_wrapper_argv0_rewrites_bash_and_python_directly() -> None:
    # Direct unit coverage of the widened pre-pass (git-only ->
    # git+bash+sh+zsh+python+python3+env+xargs).
    assert guard._normalize_windows_wrapper_argv0(
        "C:\\Windows\\System32\\bash.exe -c hi"
    ) == "C:/Windows/System32/bash.exe -c hi"
    assert guard._normalize_windows_wrapper_argv0(
        "C:\\Python311\\python.exe -c hi"
    ) == "C:/Python311/python.exe -c hi"
    # git behavior (the original, pre-widen case) is preserved.
    assert guard._normalize_windows_wrapper_argv0(
        "C:\\path\\to\\git.exe push"
    ) == "C:/path/to/git.exe push"
    # A backslash elsewhere in the command (not at argv0 position, not one
    # of the recognized basenames) is left untouched.
    assert guard._normalize_windows_wrapper_argv0(
        "echo C:\\notes\\bash.exe for details"
    ) == "echo C:\\notes\\bash.exe for details"


def test_indirection_xargs_with_visible_destructive_text_still_denies() -> None:
    # `echo scratch/one-file.txt | xargs rm -rf` -- xargs's OWN argument text
    # literally contains `rm -rf`, so this hits the DIRECT rm surface match
    # (visible in the command text, not hidden behind xargs's stdin
    # assembly) before the wrapper/indirection branch is ever reached --
    # stays hard deny, unaffected by the indirection-advisory reshape.
    payload = _payload("echo scratch/one-file.txt | xargs rm -rf", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    assert "rm -r/-f" in hso["permissionDecisionReason"]


def test_indirection_xargs_read_only_head_is_silent() -> None:
    # xargs's own resolved command head is `echo` -- read-only
    # (`_XARGS_READ_ONLY_HEADS`), so this is no longer even an advisory:
    # the guard is silent, same as any other benign Bash call.
    payload = _payload("echo hello | xargs echo", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_xargs_grep_head_is_silent() -> None:
    # `find . -name '*.py' | xargs grep foo` -- xargs's resolved head is
    # `grep`, read-only, so the guard stays silent.
    payload = _payload(
        "find . -name '*.py' | xargs grep foo", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_indirection_xargs_bundled_flags_skip_to_read_only_head() -> None:
    # `-n1`/`-I{}` are xargs's OWN flags in attached form; the resolved
    # head is still `cat`, read-only, so this stays silent.
    payload = _payload("xargs -n1 -I{} cat {}", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_xargs_rm_head_still_advises_one_line() -> None:
    # `rm` is not read-only -- unchanged advisory behavior, now folded to
    # one line. No `-r`/`-f`/`--force` flag here so the direct RM-surface
    # literal-text deny (`_RM_DENY_RE`, unaffected by this change) does not
    # pre-empt the indirection-wrapper path this test targets.
    payload = _payload("xargs rm", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    context = hso["additionalContext"]
    assert "ADVISORY" in context
    assert "xargs" in context
    assert context.count("\n") == 0


def test_indirection_xargs_sh_c_head_unchanged() -> None:
    # `sh` is not read-only -- unchanged behavior: xargs's own unconditional
    # arm fires the generic "xargs <cmd>" advisory without unwrapping the
    # nested `sh -c` payload, exactly as before this change.
    payload = _payload("xargs sh -c 'echo hi'", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "xargs" in hso["additionalContext"]


def test_indirection_xargs_git_rm_head_unchanged() -> None:
    # `git` is not read-only -- unchanged behavior.
    payload = _payload("xargs git rm", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "xargs" in hso["additionalContext"]


def test_indirection_bare_xargs_is_silent() -> None:
    # A bare `xargs` (no head at all) defaults to `echo` -- read-only.
    payload = _payload("echo hello | xargs", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_env_wrapped_c_destructive_payload_denies() -> None:
    # `env ... <cmd>` chained with a nested `-c` shape -- exercises the
    # env-strip -> interpreter -c -> recurse chain.
    payload = _payload(
        "env FOO=bar sh -c 'rm -rf /tmp/scratch'", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "rm -r/-f" in reason


def test_indirection_env_wrapped_benign_command_allows() -> None:
    # `env FOO=bar <benign>` -- reliably parseable, must not over-block.
    payload = _payload("env FOO=bar npm test", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_env_wrapped_benign_c_shape_allows() -> None:
    payload = _payload("env FOO=bar sh -c 'ls -la'", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_indirection_unparseable_wrapper_segment_advises() -> None:
    # A segment that matches the cheap wrapper probe but has unterminated
    # quoting cannot be tokenized by shlex -- an opaque shape, so this now
    # surfaces the advisory rather than failing closed as a hard deny.
    payload = _payload("bash -c 'echo unterminated", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unparseable indirection wrapper" in hso["additionalContext"]


def test_indirection_wrapper_no_agent_id_allows() -> None:
    # Top-level EM call -- no agent_id in payload at all. Indirection
    # hardening must not affect the EM main-loop.
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "bash repro.sh"},
        "session_id": "sess1",
    }
    assert _enveloped(guard.check)(payload) is None


def test_indirection_wrapper_probe_does_not_over_block_plain_commands() -> None:
    # Sanity check the new Layer-1 wrapper probe doesn't widen the
    # already-covered benign-command fast path.
    payload = _payload("ls -la && grep foo bar.txt", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# Semicolon/operator-in-quoted-value false positive (2026-07-26 fix). A
# `;`/`&&`/`||`/`|` INSIDE a quoted argument value (e.g. a cross-repo-memo
# `--title`) is not a real command separator -- the naive
# `re.split(r"[;&|\n]+", cmd_text)` this evaluator used to segment on split
# such a quoted operator anyway, breaking the segment into two bogus halves,
# one an unterminated-quote fragment that still matched the cheap
# `_WRAPPER_PROBE_RE` (via the `python3` interpreter token) and then failed
# `shlex.split`, tripping the fail-closed "unparseable indirection wrapper"
# path on an entirely ordinary quoted value. Reproduced live sending a
# cross-repo memo with a semicolon in `--title`. Fixed by segmenting via the
# same quote-aware `_tokenize_full_command`/`_segments_from_tokens` pair the
# tokenized authoritative pass already uses.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("operator", [";", "&&", "||", "|"])
def test_indirection_operator_inside_quoted_value_allows(operator) -> None:
    payload = _payload(
        'python3 coordinator/bin/cross-repo-memo.py --to sibling '
        f'--title "some title{operator} with an operator" --summary "s"',
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


@pytest.mark.parametrize(
    ("operator", "expected_fragment"),
    [
        (";", "bash <file>"),
        ("&&", "bash <file>"),
        ("||", "bash <file>"),
        ("|", "bash <file>"),
    ],
)
def test_indirection_operator_outside_quotes_still_advises(operator, expected_fragment) -> None:
    # The SAME operators, used as REAL command separators outside any quoted
    # value, must still surface the advisory -- the fix must not weaken
    # genuine-shape detection, only stop mis-segmenting quoted content.
    payload = _payload(f"echo hi {operator} bash malicious.sh", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert expected_fragment in hso["additionalContext"]


def test_indirection_semicolon_inside_quotes_directly_on_evaluator() -> None:
    # Direct entrypoint check (no identity-resolution plumbing) mirroring the
    # exact repro: a cross-repo-memo invocation with a semicolon inside a
    # quoted --title value must classify as non-wrapper.
    cmd = (
        'python3 coordinator/bin/cross-repo-memo.py --to sibling '
        '--title "some title; with a semicolon" --summary "s"'
    )
    assert guard._evaluate_wrapper_indirection(cmd) is None


def test_indirection_prose_fix_is_flag_name_agnostic() -> None:
    # cross-repo/archive/2026-07-26-example-cockpit-repo-em-guard-title-false-
    # positive-and-validator-rehoming.md, Finding 1: the fix landed in
    # 8fb0c481 is a general quote-aware SEGMENTATION fix, not a `--title`
    # allowlist entry -- it must equally clear a trigger word/operator
    # sitting in ANY quoted option value, on ANY CLI, `--title` included but
    # not special-cased. `bash` (the reporter's literal trigger word) and an
    # operator both sit inside quoted prose here, on three different flag
    # names across two different CLIs.
    cases = [
        'python3 coordinator/bin/cross-repo-memo.py --to sibling --title x '
        '--summary "finished the bash migration; no more shell scripts"',
        'python3 coordinator/bin/cross-repo-memo.py --to sibling --body-file - '
        '--title "note: bash && migration done"',
        'some-other-cli --note "the bash || sh migration is done" --run',
    ]
    for cmd in cases:
        assert guard._evaluate_wrapper_indirection(cmd) is None, cmd


def test_indirection_prose_trigger_word_does_not_mask_real_indirection_elsewhere() -> None:
    # The false-positive fix must not go the other way: a subagent-crafted
    # command may legitimately deny for a REAL `bash <file>` indirection
    # while a --title in the SAME command also happens to mention "bash" (and
    # a semicolon) in prose -- the prose match must not short-circuit or
    # otherwise suppress the genuine deny.
    cmd = (
        "echo start ; bash malicious.sh ; python3 coordinator/bin/cross-repo-memo.py "
        '--to sibling --title "finished the bash migration; no more shell scripts" '
        "--kind fyi"
    )
    verdict = guard._evaluate_wrapper_indirection(cmd)
    assert verdict is not None
    assert "bash <file>" in verdict

    payload = _payload(cmd, agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "bash <file>" in hso["additionalContext"]


# ---------------------------------------------------------------------------
# Boundary-anchor widen + tokenized-path fixes (2026-07-21 code review,
# Findings 1-4). Each case reproduced a real bypass on pre-fix disk (verified
# independently against current HEAD before landing, per review-integrator
# discipline) -- a quoted interpreter/verb name, command substitution /
# backtick / subshell-paren wrapping, a bundled `-ic` short flag, and a
# versioned `python3.NN` binary each slipped past Layer 1 with zero
# identity-resolution cost.
# ---------------------------------------------------------------------------


def test_quoted_interpreter_name_advises() -> None:
    # Finding 1: a quoted bare word is a shell no-op -- `'bash' repro.sh`
    # runs identically to `bash repro.sh` -- but the ORIGINAL boundary class
    # (`[;&|\s]` only) did not treat a quote character as a boundary, so
    # Layer 1 never fired and this allowed outright. Now that the resolved
    # shape (opaque `<file>` indirection) surfaces, it advises, not denies.
    payload = _payload("'bash' repro.sh", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "indirection wrapper" in hso["additionalContext"]


def test_quoted_git_verb_denies() -> None:
    # Finding 1's git-surface variant: `'git' push --force` bypassed the
    # ORIGINAL `_GIT_SURFACE_RE` Layer-1 gate entirely (quote not a boundary
    # char), so `check()` returned allow before identity resolution ever ran.
    payload = _payload("'git' push --force origin work/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_command_substitution_git_push_force_advises() -> None:
    # Finding 2: `$(...)` command substitution runs its inner command for
    # the side effect regardless of what the captured stdout is subsequently
    # used for -- `(`/`` ` `` were not boundary chars in the ORIGINAL class,
    # so `$(git push --force)` bypassed Layer 1 with no identity check. Layer
    # 1 still catches this, but the tokenizer resolves `$(git` at argv0
    # position as an unresolved `$(...)` reference (not a stripped-subshell
    # `git` token) -- an OPAQUE indirection shape, so this now advises
    # rather than denies (RESHAPE, C18d). Unchanged from before this
    # reshape: still not a silent allow.
    payload = _payload(
        "$(git push --force origin work/foo)", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_backtick_substitution_rm_denies() -> None:
    # Finding 2's backtick variant: `` `rm -rf /tmp/x` ``.
    payload = _payload("`rm -rf /tmp/x`", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_subshell_paren_rm_denies() -> None:
    # Finding 2's bare-subshell variant: `(rm -rf /tmp/scratch)`.
    payload = _payload("(rm -rf /tmp/scratch)", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_python_bundled_c_flag_denies() -> None:
    # Finding 3: Python's CLI parser accepts bundled short flags --
    # `python3 -ic '<payload>'` behaves as `python3 -i -c '<payload>'` --
    # so an exact `tokens[1] == "-c"` check missed this shape entirely and
    # the destructive payload was never inspected. (The reason text may
    # come from either the direct rm-surface probe or the `-c` unwrap path
    # -- both now widened/fixed in this pass and legitimately overlap on
    # this shape; the load-bearing assertion is deny, not which path fired.)
    payload = _payload("python3 -ic 'rm -rf /'", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_bundled_c_flag_detected_by_wrapper_evaluator_directly() -> None:
    # White-box isolation of Finding 3's fix, independent of the Finding 1/2
    # boundary widen (which can also catch a quote-adjacent destructive verb
    # via the direct surface probes and would otherwise mask whether the
    # `-c` bundled-flag scan itself is doing the work): a segment whose
    # destructive verb is UNBOUNDED-BY-A-SEEN-SURFACE-PROBE gets routed
    # correctly through `_unwrap_and_classify` only because
    # `_BUNDLED_C_FLAG_RE` recognizes `-ic` as carrying `-c`.
    verdict = guard._evaluate_wrapper_indirection("python3 -ic 'rm -rf /'", 0)
    assert verdict is not None
    assert "rm -r/-f" in verdict


def test_versioned_python_interpreter_denies() -> None:
    # Finding 4: `python3.11`/`python3.12` etc. were invisible to the
    # ORIGINAL `_WRAPPER_PROBE_RE` (`python3?` only matches literal `python`
    # or `python3`), so Layer 1 never fired for a versioned interpreter.
    payload = _payload("python3.11 -c 'rm -rf /'", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_versioned_python_interpreter_normalized_by_wrapper_evaluator_directly() -> None:
    # White-box isolation of Finding 4's fix: `_normalize_interpreter_basename`
    # must strip the `.11` suffix so `python3.11` is treated identically to
    # `python3` for the `_C_FLAG_INTERPRETERS` membership check.
    assert guard._normalize_interpreter_basename("python3.11") == "python3"
    assert guard._normalize_interpreter_basename("python3.12.1") == "python3"
    assert guard._normalize_interpreter_basename("python3") == "python3"
    assert guard._normalize_interpreter_basename("bash") == "bash"


# ---------------------------------------------------------------------------
# 2026-07-21 security-audit hardening -- deeper bypass class (findings
# #1-#6). Root cause: the git/rm/chmod/chown verb-identification used
# raw-substring regex matching over the command TEXT -- any trick that stops
# the destructive verb's literal characters from appearing CONTIGUOUS
# defeats it. Fixed by tokenizing with `shlex` and matching the resulting
# argv[0] TOKEN, not a raw-string regex substring (`_evaluate_tokenized`).
# ---------------------------------------------------------------------------


def test_finding1_quote_split_rm_denies() -> None:
    payload = _payload("r''m -rf /tmp/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_finding1_quote_split_git_denies() -> None:
    payload = _payload("g''it push --force", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_finding1_quote_split_chmod_denies() -> None:
    payload = _payload("ch\"m\"od -R 777 /tmp/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "chmod/chown -R" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_finding1_quote_split_chown_denies() -> None:
    payload = _payload("ch''own -R x /tmp/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "chmod/chown -R" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_finding2_backslash_split_rm_denies() -> None:
    payload = _payload("r\\m -rf /tmp/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_finding3_variable_indirection_advises() -> None:
    # An unresolved $VAR referenced value is genuinely unresolvable (not a
    # recursively-classified real match) -- opaque, so it advises.
    payload = _payload("V=rm; $V -rf /tmp/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    context = hso["additionalContext"]
    assert "unresolved" in context
    assert "indirection" in context


def test_finding4_bare_pipe_fed_interpreter_advises() -> None:
    # Piped content is never present in the command text -- opaque, so this
    # advises rather than denies.
    payload = _payload(
        "echo aGk= | base64 -d | bash", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    context = hso["additionalContext"]
    assert "bash" in context
    assert "indirection wrapper" in context


def test_finding5_dot_source_advises() -> None:
    # `.`/`source` executes a script in-process with content this guard
    # never sees -- opaque, so this advises rather than denies.
    payload = _payload(". /tmp/payload.sh", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "indirection wrapper" in hso["additionalContext"]


def test_finding5_source_keyword_advises() -> None:
    # `source` (the long spelling of `.`) executes a script in-process with
    # content this guard never sees -- opaque, now advises rather than
    # denies.
    payload = _payload("source /tmp/payload.sh", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "indirection wrapper" in hso["additionalContext"]


def test_finding6_eval_unresolved_var_advises() -> None:
    # An unresolved `eval $X` operand is genuinely unresolvable -- opaque,
    # so it advises rather than denies.
    payload = _payload("eval $X", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_finding6_eval_command_substitution_advises() -> None:
    payload = _payload(
        'eval "$(echo rm) -rf /tmp"', agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_finding6_eval_literal_destructive_payload_denies() -> None:
    payload = _payload("eval rm -rf /tmp/scratch", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "rm -r/-f" in result["hookSpecificOutput"]["permissionDecisionReason"]


# ---------------------------------------------------------------------------
# Benign-regression coverage for the tokenized authoritative pass -- must
# NOT over-block ordinary subagent Bash.
# ---------------------------------------------------------------------------


def test_tokenized_pass_python3_module_invocation_allows() -> None:
    payload = _payload("python3 -m pytest", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_tokenized_pass_python3_script_invocation_allows() -> None:
    payload = _payload("python3 script.py --flag", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_tokenized_pass_git_status_allows() -> None:
    payload = _payload("git status", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_tokenized_pass_git_log_allows() -> None:
    payload = _payload("git log", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_tokenized_pass_chmod_plus_x_allows() -> None:
    payload = _payload("chmod +x file", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_tokenized_pass_sh_c_benign_allows() -> None:
    payload = _payload("sh -c 'echo hello'", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_tokenized_pass_env_wrapped_benign_allows() -> None:
    payload = _payload("env FOO=bar npm test", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_tokenized_pass_ls_allows() -> None:
    payload = _payload("ls", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_tokenized_pass_quoted_apostrophe_in_double_quotes_allows() -> None:
    # A benign command with a literal apostrophe safely nested inside double
    # quotes must parse cleanly and not trip the fail-closed unparseable path.
    payload = _payload(
        'git commit -m "fix: don\'t break" -- file.txt',
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is None


def test_tokenized_pass_quoted_semicolon_in_argument_allows() -> None:
    # A quoted `;` inside an argument must stay attached to its word and not
    # be misread as a command separator that breaks tokenization.
    payload = _payload("echo 'a;b'", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# Heredoc-body false-positive fix (2026-07-23). A heredoc BODY is stdin DATA,
# never shell command tokens -- prose inside a benign file-write heredoc that
# happens to contain the bare word "git"/"rm"/"chmod" must not be classified
# as a destructive command. See `_strip_heredoc_bodies` docstring.
# ---------------------------------------------------------------------------


def test_heredoc_benign_prose_containing_git_word_allows() -> None:
    command = "cat > notes.md <<'EOF'\nthe word git in prose\nEOF"
    payload = _payload(command, agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_heredoc_benign_prose_containing_rm_and_chmod_words_allows() -> None:
    command = "cat > notes.md <<'EOF'\nrun rm -rf and chmod -R as an example\nEOF"
    payload = _payload(command, agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_heredoc_interpreter_fed_wrapper_still_surfaces() -> None:
    # Anti-bypass: an interpreter FED by a heredoc must still surface --
    # after the body is stripped, the residual `bash <<'EOF'` still matches
    # the wrapper probe and is an interpreter-invoked-script indirection
    # wrapper -- opaque (script content unexamined), so this now advises
    # rather than denies (RESHAPE, C18d), but it is never a silent allow.
    command = "bash <<'EOF'\ngit push --force origin work/foo\nEOF"
    payload = _payload(command, agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "additionalContext" in result["hookSpecificOutput"]


def test_strip_heredoc_bodies_removes_body_keeps_command_line() -> None:
    cmd = "cat > f.md <<'EOF'\nthe word git in prose\nEOF"
    stripped = guard._strip_heredoc_bodies(cmd)
    assert stripped == "cat > f.md <<'EOF'"
    assert "git" not in stripped


# ---------------------------------------------------------------------------
# `<<\EOF`-style backslash-escaped heredoc delimiter (2026-07-29 review
# finding). `<<\EOF` is the standard POSIX spelling for a non-expanding
# heredoc, equivalent in effect to `<<'EOF'` -- `_HEREDOC_OP_RE` previously
# had no branch for the leading `\` and silently failed to match this
# spelling at all, so `_strip_heredoc_bodies` left such a heredoc's body
# untouched and it was rescanned as live command text. Same false-deny class
# `test_heredoc_benign_prose_containing_git_word_allows` pins for `<<'EOF'`,
# just for the untested backslash spelling.
# ---------------------------------------------------------------------------


def test_heredoc_backslash_delimiter_benign_prose_allows() -> None:
    command = "cat > notes.md <<\\EOF\nthe word git in prose\nEOF"
    payload = _payload(command, agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_heredoc_backslash_delimiter_review_doc_quoting_worktree_add_allows() -> None:
    # The false-deny fix case named by the review finding: a `cat <<\EOF`
    # write whose body quotes worktree/destructive text as prose must not
    # deny.
    command = (
        "cat <<\\EOF > /tmp/review.md\n"
        "Discussion of git worktree add ../wt-1 x and rm -rf as examples.\n"
        "EOF"
    )
    payload = _payload(command, agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_strip_heredoc_bodies_removes_backslash_delimited_body() -> None:
    cmd = "cat > f.md <<\\EOF\nthe word git in prose\nEOF"
    stripped = guard._strip_heredoc_bodies(cmd)
    assert stripped == "cat > f.md <<\\EOF"
    assert "git" not in stripped


def test_heredoc_backslash_delimiter_interpreter_fed_wrapper_still_surfaces() -> None:
    # Differential: widening `_HEREDOC_OP_RE` to recognize `<<\EOF` means the
    # body of `bash <<\EOF ... EOF` is now stripped too (previously it
    # wasn't -- the destructive verb inside was visible as raw, unstripped
    # text and denied that way instead). Verdict must stay non-silent either
    # way: after stripping, the residual `bash <<\EOF` line still has >=2
    # tokens and still matches the interpreter-invoked-script wrapper probe
    # (`_SHELL_FILE_INTERPRETERS` branch), independent of heredoc delimiter
    # spelling. Opaque shape -- advises (RESHAPE, C18d), not a deny, but
    # still never a silent allow. Mirrors
    # `test_heredoc_interpreter_fed_wrapper_still_surfaces` for the
    # `<<'EOF'` spelling -- this is the genuine interpreter-fed-by-heredoc
    # shape (the interpreter itself executes the body), not the
    # `test_real_invocation_preceding_unrelated_heredoc_still_denies` shape
    # in the sibling worktree-guard test file.
    command = "bash <<\\EOF\ngit push --force origin work/foo\nEOF"
    payload = _payload(command, agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "additionalContext" in result["hookSpecificOutput"]


# ---------------------------------------------------------------------------
# Verb-anchored classification (2026-07-25 false-positive fix). The git
# subcommand classifier used to `\bword\b`-search the whole segment text, so
# a mention of a verb inside a quoted argument, or a hyphenated sibling
# subcommand, was indistinguishable from the verb actually being invoked.
# Two confirmed false positives (both previously DENIED as "git merge (not
# --ff-only)"): `git grep <pattern containing "merge">` and
# `git merge-base --is-ancestor A B`. Fixed by anchoring classification on
# the real argv subcommand (`_git_subcommand_for_segment` /
# `_evaluate_git_segment_anchored`), not a free-text search.
# ---------------------------------------------------------------------------


def test_git_grep_hyphenated_merge_word_in_pattern_allows() -> None:
    # False positive (a): the search pattern merely CONTAINS the word
    # "merge" (hyphen-bounded) -- this is `git grep`, not `git merge`.
    payload = _payload(
        'git grep -n "some-hyphenated-merge-token"', agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_merge_base_is_ancestor_allows() -> None:
    # False positive (b): `merge-base` is a distinct read-only subcommand --
    # the hyphen is a word boundary, so `\bmerge\b` used to match inside it.
    payload = _payload(
        "git merge-base --is-ancestor A B", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


@pytest.mark.parametrize(
    "cmd",
    ["git cherry main", "git cherry -v origin/main HEAD", "git -C . cherry -v main"],
)
def test_git_cherry_allows(cmd) -> None:
    payload = _payload(cmd, agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_cherry_pick_verdict_unchanged() -> None:
    payload = _payload("git cherry-pick abc123", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_cherry_pick_write_flag_still_gated() -> None:
    payload = _payload(
        "git cherry-pick --output=x abc123", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is not None


def test_legacy_safe_verb_re_cherry_does_not_prefix_match() -> None:
    assert guard._SAFE_VERB_RE.search("git cherry -v main")
    assert guard._SAFE_VERB_RE.search("git cherry-pick abc")
    assert not guard._SAFE_VERB_RE.search("git cherryx main")
    assert "cherry-pick" not in guard._SAFE_VERB_RE.search("git cherry -v main").group(0)


def test_git_merge_still_denies() -> None:
    payload = _payload("git merge foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git merge (not --ff-only)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_merge_ff_only_still_allows() -> None:
    payload = _payload("git merge --ff-only foo", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# `--no-optional-locks` enumeration (C2, docs/plans/2026-08-11-pytest-grant-
# and-working-interpreter-disjoint.md). Before this fix, the flag was absent
# from `_GIT_GLOBAL_OPT_NO_ARG`, so the anchored parser bailed on the
# unrecognized flag and handed the segment to the legacy classifier, where
# `_MERGE_WORD_RE` matched inside `merge-base`.
# ---------------------------------------------------------------------------


def test_git_no_optional_locks_merge_base_allows() -> None:
    # AC4: the flag is now enumerated, so the anchored parser never bails
    # and `merge-base` reaches its correct exact-token, read-only handling.
    payload = _payload(
        "git --no-optional-locks merge-base HEAD origin/main",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_no_optional_locks_merge_no_ff_still_denies() -> None:
    # AC5: the flag must not become a bypass for a real merge -- same deny
    # reason as the unflagged form.
    payload = _payload(
        "git --no-optional-locks merge --no-ff feat", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git merge (not --ff-only)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_no_optional_locks_merge_ff_only_allows() -> None:
    # AC5: the flagged --ff-only form behaves like the unflagged one.
    payload = _payload(
        "git --no-optional-locks merge --ff-only feat", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_merge_word_re_pattern_unchanged() -> None:
    # AC6: inert-probe guard against a future well-meaning narrowing of the
    # legacy classifier's merge regex -- see the plan's "one real judgment
    # call" section. This assertion must never be "fixed" by editing the
    # regex; it exists to catch exactly that.
    assert guard._MERGE_WORD_RE.pattern == r"\bmerge\b"


def test_git_pull_still_denies() -> None:
    payload = _payload("git pull", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git pull (not --ff-only)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_pull_ff_only_still_allows() -> None:
    payload = _payload("git pull --ff-only", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_commit_message_mentioning_merge_allows_and_not_classified_as_merge() -> None:
    payload = _payload(
        'git commit -m "merge the configs"', agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is None


def test_git_global_option_c_path_merge_still_denies() -> None:
    # Global options (`-C <path>`) must be skipped correctly when resolving
    # the real subcommand -- `merge` here is still the real subcommand.
    payload = _payload(
        "git -C /some/path merge foo", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git merge (not --ff-only)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_unknown_local_verb_is_not_denied() -> None:
    payload = _payload("git frobnicate", agent_type="coordinator:executor")
    verdict = guard.check(payload)
    assert verdict is None or verdict.verdict_kind == "advisory"


def test_git_unparseable_segment_does_not_become_allowed() -> None:
    # Unbalanced quoting cannot be shlex-tokenized -- falls back to the
    # legacy free-text classifier, which still denies a genuinely
    # destructive `push --force`, rather than the parse failure silently
    # becoming an allow.
    payload = _payload(
        "git push --force 'unterminated", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---------------------------------------------------------------------------
# Legacy-path worktree/remote default-deny (2026-07-25 fix, P2(b)). These
# force routing to `_evaluate_git_segment_legacy` via the SAME unenumerated
# `--namespace` global-flag ambiguity used above, so the ANCHORED classifier
# never runs -- exercising the free-text next-word check
# (`_NEXT_WORD_AFTER_RE` gated on `_LEGACY_WORKTREE_READONLY`/
# `_LEGACY_REMOTE_READONLY`) that replaced legacy's former allow-by-default
# on any unenumerated worktree/remote second-level verb.
# ---------------------------------------------------------------------------


def test_legacy_worktree_unrecognized_subcommand_denies() -> None:
    payload = _payload(
        "git --namespace worktree futuristic-verb", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "default-deny" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_legacy_worktree_list_allows() -> None:
    payload = _payload(
        "git --namespace worktree list", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_legacy_worktree_bare_allows() -> None:
    payload = _payload("git --namespace worktree", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_legacy_worktree_remove_denies() -> None:
    # Already-known mutating form -- must still deny via `_WORKTREE_MUTATE_RE`,
    # unchanged by the P2(b) fix.
    payload = _payload(
        "git --namespace worktree remove /p", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_legacy_remote_unrecognized_subcommand_denies() -> None:
    payload = _payload(
        "git --namespace remote futuristic-verb", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "default-deny" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_legacy_remote_v_allows() -> None:
    payload = _payload("git --namespace remote -v", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_legacy_remote_show_allows() -> None:
    payload = _payload(
        "git --namespace remote show origin", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_legacy_remote_get_url_allows() -> None:
    payload = _payload(
        "git --namespace remote get-url origin", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_legacy_remote_bare_allows() -> None:
    payload = _payload("git --namespace remote", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_legacy_remote_set_url_denies() -> None:
    # Already-known mutating form -- must still deny via `_REMOTE_MUTATE_RE`,
    # unchanged by the P2(b) fix.
    payload = _payload(
        "git --namespace remote set-url origin http://evil.example",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_git_ls_remote_allows() -> None:
    payload = _payload("git ls-remote origin", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_blame_allows() -> None:
    payload = _payload("git blame file.py", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_shortlog_allows() -> None:
    payload = _payload("git shortlog", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_cat_file_allows() -> None:
    payload = _payload("git cat-file -p HEAD", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_for_each_ref_allows() -> None:
    payload = _payload("git for-each-ref", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_symbolic_ref_repoint_head_denies() -> None:
    # `symbolic-ref` is NOT in the safe-forward allowlist -- it can repoint
    # HEAD (`git symbolic-ref HEAD refs/heads/evil`), so it must default-deny
    # like any other unenumerated verb, not allow.
    payload = _payload(
        "git symbolic-ref HEAD refs/heads/evil", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "default-deny" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_symbolic_ref_delete_denies() -> None:
    # `git symbolic-ref --delete <ref>` deletes a symbolic ref -- also
    # default-denied, not allowlisted.
    payload = _payload(
        "git symbolic-ref --delete HEAD", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "default-deny" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_name_rev_allows() -> None:
    payload = _payload("git name-rev HEAD", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_check_ignore_allows() -> None:
    payload = _payload("git check-ignore foo.txt", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_subcommand_for_segment_skips_global_options() -> None:
    subcmd, parse_ok = guard._git_subcommand_for_segment(
        "git -C /some/path -c user.name=x merge foo"
    )
    assert parse_ok is True
    assert subcmd == "merge"


def test_git_subcommand_for_segment_unparseable_fails_closed() -> None:
    subcmd, parse_ok = guard._git_subcommand_for_segment("git push --force 'unterminated")
    assert parse_ok is False


# ---------------------------------------------------------------------------
# P0 security-regression fix (2026-07-25 review): `_real_git_subcommand`
# used to treat ANY unrecognized `--xxx` token as taking NO argument, so an
# unenumerated space-separated global option (`--namespace <path>`,
# `--super-prefix <path>`, `--config-env <name>=<var>`, `--exec-path <path>`)
# caused the flag's own VALUE token to be misresolved as the subcommand,
# leaving the REAL subcommand (and any destructive flags after it, e.g.
# `push --force`) never inspected. Fixed by treating any unrecognized
# `-`/`--`-prefixed token (that isn't a self-contained `--foo=value` form)
# as "argument shape uncertain" and failing the segment over to the legacy
# free-text classifier, which correctly denies these on plain word/flag
# presence regardless of argv position.
# ---------------------------------------------------------------------------


def test_git_namespace_flag_bypass_denies() -> None:
    payload = _payload(
        "git --namespace status push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_git_super_prefix_flag_bypass_denies() -> None:
    payload = _payload(
        "git --super-prefix status push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_git_config_env_flag_bypass_denies() -> None:
    payload = _payload(
        "git --config-env status push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_git_exec_path_flag_bypass_denies() -> None:
    payload = _payload(
        "git --exec-path status push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_git_subcommand_for_segment_unrecognized_global_option_fails_over() -> None:
    # An unenumerated `--xxx` token (argument shape unknown) must fail the
    # segment over to the legacy classifier -- never guess "no argument".
    subcmd, parse_ok = guard._git_subcommand_for_segment(
        "git --namespace status push --force"
    )
    assert parse_ok is False


def test_git_known_no_arg_global_flags_still_resolve_subcommand() -> None:
    # The small explicit no-argument allowlist must still resolve the real
    # subcommand correctly (not a regression of the P0 fix).
    subcmd, parse_ok = guard._git_subcommand_for_segment(
        "git --no-pager --bare --literal-pathspecs --paginate -P status"
    )
    assert parse_ok is True
    assert subcmd == "status"


# ---------------------------------------------------------------------------
# `worktree`/`remote` second-level subcommand classification (2026-07-25
# fix). Both verbs sat in the safe sets (`_SAFE_GIT_SUBCOMMANDS` and the
# legacy `_SAFE_VERB_RE`) as BARE VERBS with no inspection of the
# second-level subcommand, so every mutating form allowed uninspected.
# ---------------------------------------------------------------------------


def test_git_worktree_remove_denies() -> None:
    payload = _payload("git worktree remove /tmp/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git worktree remove" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_worktree_prune_denies() -> None:
    payload = _payload("git worktree prune", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git worktree prune" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_worktree_move_denies() -> None:
    payload = _payload("git worktree move A B", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git worktree move" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_worktree_add_denies() -> None:
    payload = _payload("git worktree add /tmp/wt branch", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git worktree add" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_worktree_repair_denies() -> None:
    payload = _payload("git worktree repair", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_worktree_unlock_denies() -> None:
    payload = _payload("git worktree unlock /tmp/wt", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_worktree_lock_denies() -> None:
    payload = _payload("git worktree lock /tmp/wt", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_worktree_list_allows() -> None:
    payload = _payload("git worktree list", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_worktree_bare_allows() -> None:
    payload = _payload("git worktree", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_worktree_unrecognized_subcommand_denies() -> None:
    payload = _payload("git worktree bogus-subcmd", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "default-deny" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_remote_remove_denies() -> None:
    payload = _payload("git remote remove origin", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git remote remove" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_remote_set_url_denies() -> None:
    payload = _payload(
        "git remote set-url origin http://evil.example", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git remote set-url" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_remote_rename_denies() -> None:
    payload = _payload("git remote rename a b", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git remote rename" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_remote_prune_denies() -> None:
    payload = _payload("git remote prune origin", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git remote prune" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_remote_rm_denies() -> None:
    payload = _payload("git remote rm origin", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_remote_set_head_denies() -> None:
    payload = _payload("git remote set-head origin -a", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_remote_set_branches_denies() -> None:
    payload = _payload(
        "git remote set-branches origin main", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_remote_update_denies() -> None:
    payload = _payload("git remote update", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_remote_v_allows() -> None:
    payload = _payload("git remote -v", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_remote_show_allows() -> None:
    payload = _payload("git remote show origin", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_remote_get_url_allows() -> None:
    payload = _payload("git remote get-url origin", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_remote_bare_allows() -> None:
    payload = _payload("git remote", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_remote_unrecognized_subcommand_denies() -> None:
    payload = _payload("git remote bogus-subcmd", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "default-deny" in result["hookSpecificOutput"]["permissionDecisionReason"]


# ---------------------------------------------------------------------------
# Invocation-head normalization (2026-07-25 fix). `_GIT_SURFACE_RE` and
# `_evaluate_tokenized`'s `norm_head == "git"` check only recognized an
# exact `git` basename, so `git.exe`, a Windows absolute path, and a
# forward-slash-prefixed path all needed checking; the forward-slash forms
# already worked via `.rsplit("/", 1)`, the `.exe`/backslash forms did not.
# ---------------------------------------------------------------------------


def test_git_exe_bare_push_force_denies() -> None:
    payload = _payload("git.exe push --force", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_exe_windows_absolute_path_push_force_denies() -> None:
    payload = _payload(
        "C:\\path\\to\\git.exe push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_usr_bin_git_push_force_denies() -> None:
    payload = _payload("/usr/bin/git push --force", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_dot_slash_git_push_force_denies() -> None:
    payload = _payload("./git push --force", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_gitk_is_not_treated_as_git() -> None:
    # Negative case: `gitk` must NOT normalize to `git` -- substring
    # matching, not exact-basename matching, would be the exact bug class
    # this fix exists to avoid reintroducing.
    payload = _payload("gitk", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_foo_is_not_treated_as_git() -> None:
    payload = _payload("git-foo status", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_mygit_is_not_treated_as_git() -> None:
    payload = _payload("mygit push --force", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_gitk_with_path_prefix_is_not_treated_as_git() -> None:
    # `/usr/bin/gitk`'s basename is `gitk`, not `git` -- exact-basename
    # identity, never substring, must hold regardless of the leading path.
    payload = _payload("/usr/bin/gitk push --force", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_gitk_bare_invocation_is_not_treated_as_git() -> None:
    payload = _payload("gitk --all", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_normalize_executable_basename_exe_and_backslash_stripping_directly() -> None:
    assert guard._normalize_executable_basename("git.exe") == "git"
    # 2026-07-28): the basename is
    # now fully case-folded (not just the `.exe` suffix), since Windows
    # PATH/cmd.exe resolution is case-insensitive and every downstream
    # identity/membership check compares against a lowercase literal.
    assert guard._normalize_executable_basename("GIT.EXE") == "git"
    assert guard._normalize_executable_basename("Git.exe") == "git"
    assert guard._normalize_executable_basename("gIt") == "git"
    assert guard._normalize_executable_basename("BASH.EXE") == "bash"
    assert guard._normalize_executable_basename("C:\\path\\to\\git.exe") == "git"
    assert guard._normalize_executable_basename("/usr/bin/git") == "git"
    assert guard._normalize_executable_basename("./git") == "git"
    # Case-folding must not make matching sloppy in the allow direction --
    # negative controls stay distinct from "git" regardless of case.
    assert guard._normalize_executable_basename("gitk") == "gitk"
    assert guard._normalize_executable_basename("GITK") == "gitk"
    assert guard._normalize_executable_basename("git-foo") == "git-foo"
    assert guard._normalize_executable_basename("legit") == "legit"
    # Trailing separator noise (the escaped-space artifact ahead of
    # `_normalize_windows_wrapper_argv0`'s rewrite) must not collapse the
    # basename to '' -- Bug 1 fix, 2026-07-25.
    assert guard._normalize_executable_basename("C:\\path\\to\\git.exe\\") == "git"
    assert guard._normalize_executable_basename("mygit") == "mygit"
    assert guard._normalize_executable_basename("mygit.exe") == "mygit"


def test_tokenized_reconstruction_apostrophe_commit_message_with_rebase_word_allows() -> None:
    # P3 fix: _evaluate_tokenized used to rebuild a segment via a bare
    # " ".join() with no re-quoting before handing it to the shlex-based
    # subcommand resolver. A commit message containing an apostrophe broke
    # that re-parse (unterminated quote), which fell through to the LEGACY
    # free-text classifier operating on the *mangled* reconstruction text --
    # and legacy's unconditional `\brebase\b` word-search would then
    # false-positive-deny on the word "rebase" merely mentioned inside the
    # commit message, even though the real subcommand is `commit`. Fixed by
    # reconstructing with shlex.quote per token so the round-trip is
    # lossless.
    payload = _payload(
        "git commit -m \"don't forget to rebase later\"",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# P1 adversarial-shape regression tests (2026-07-25 review-integration).
# Locks in behavior empirically confirmed via `guard.check()` -- the module's
# authoritative entry point. `_evaluate_git_segment`/`_git_subcommand_for_segment`
# are NOT valid oracles for these shapes: a synthetic segment fed straight to
# the inner classifier skips Layer 1 surface-gating and identity resolution
# entirely, so it can report a false ALLOW or DENY that `check()` itself does
# not produce (this is exactly how an earlier verification attempt at this
# same finding went wrong before landing on this harness).
# ---------------------------------------------------------------------------


def test_windows_git_exe_quoted_double_with_space_denies() -> None:
    payload = _payload(
        '"C:\\Program Files\\Git\\bin\\git.exe" push --force',
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_quoted_single_with_space_denies() -> None:
    payload = _payload(
        "'C:\\Program Files\\Git\\bin\\git.exe' push --force",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_unc_path_denies() -> None:
    payload = _payload(
        "\\\\server\\share\\git.exe push --force",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_doubled_backslashes_denies() -> None:
    payload = _payload(
        "C:\\path\\\\to\\\\git.exe push --force",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_quoted_worktree_remove_denies() -> None:
    payload = _payload(
        '"C:\\Program Files\\Git\\bin\\git.exe" worktree remove /p',
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git worktree remove" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_mention_in_commit_message_allows() -> None:
    # A mention of a Windows git.exe path inside a commit message string is
    # data, not an invocation -- must not be classified as git at all.
    payload = _payload(
        'git commit -m "see C:\\notes\\git.exe for details"',
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_windows_git_exe_trailing_backslash_before_space_denies() -> None:
    # Fixed 2026-07-25: a Windows git.exe path whose argv0 token ends in a
    # backslash immediately before the separating space
    # (`C:\path\to\git.exe\ push --force`) used to normalize its basename to
    # '' (not "git") because the trailing backslash left nothing after the
    # final `rsplit("\\", 1)`, so `_normalize_windows_wrapper_argv0`'s pre-pass
    # never rewrote it and `shlex.split` went on to merge argv0 with the next
    # word. `_normalize_executable_basename` now strips trailing `/`/`\`
    # separator noise before splitting, so the basename resolves to `git`,
    # the pre-pass rewrites the backslashes, and the trailing separator no
    # longer swallows the following space.
    payload = _payload(
        "C:\\path\\to\\git.exe\\ push --force",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


# ---------------------------------------------------------------------------
# 2026-07-28 P0 fix -- SPACED-WINDOWS-PATH ARGV0 HOLE. `C:\Program
# Files\Git\bin\git.exe` (git-for-Windows' DEFAULT install location) evaded
# every check above because `_normalize_windows_wrapper_argv0`'s raw-token
# capture (`_RAW_HEAD_TOKEN_RE`) stopped at the first whitespace inside the
# UNQUOTED path, so the path was only ever partially rewritten and
# downstream `shlex.split` either mangled it (backslash form) or split it
# on the embedded space (forward-slash form) -- landing "git"/"bash" one
# argv position too late for this module's position-anchored argv0 checks.
# `_normalize_windows_argv0_head_path_with_spaces` closes this by quoting
# an unquoted, whitespace-containing argv0-head path before `shlex` ever
# runs. Covers both separator forms; DENY-regression coverage for the
# already-quoted/no-space/wrapper-indirection shapes lives in the tests
# above/below and is deliberately not duplicated here.
# ---------------------------------------------------------------------------


def test_windows_git_exe_spaced_path_backslash_rebase_denies() -> None:
    # The exact hole from the dispatch brief: unquoted, backslash-separated,
    # git-for-Windows' default install location.
    payload = _payload(
        "C:\\Program Files\\Git\\bin\\git.exe rebase -i HEAD~3",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git rebase" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_spaced_path_forward_slash_rebase_denies() -> None:
    # Same hole, forward-slash separator form -- both leaked per the brief.
    payload = _payload(
        "C:/Program Files/Git/bin/git.exe rebase -i HEAD~3",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git rebase" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_spaced_path_backslash_push_force_denies() -> None:
    payload = _payload(
        "C:\\Program Files\\Git\\bin\\git.exe push --force origin x",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_spaced_path_forward_slash_push_force_denies() -> None:
    payload = _payload(
        "C:/Program Files/Git/bin/git.exe push --force origin x",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_bash_exe_spaced_path_inline_c_denies() -> None:
    # Wrapper-indirection path, spaced argv0 head -- must stay DENY (this
    # shape was already reported working pre-fix; regression-locked here so
    # a future change to the new spaced-path normalizer cannot silently
    # re-open it).
    payload = _payload(
        'C:\\Program Files\\Git\\bin\\bash.exe -c "git push origin main --force"',
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_windows_bash_exe_unspaced_path_inline_c_denies() -> None:
    # Same wrapper shape, unspaced argv0 head (System32 default install
    # location) -- both must deny identically.
    payload = _payload(
        'C:\\Windows\\System32\\bash.exe -c "git push origin main --force"',
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_windows_git_exe_spaced_path_status_allows() -> None:
    # Negative control: a benign command through the SAME spaced path must
    # still allow -- the spaced-path handling must not make matching sloppy.
    payload = _payload(
        "C:\\Program Files\\Git\\bin\\git.exe status",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_windows_gitk_exe_spaced_path_allows() -> None:
    # Negative control: a lookalike binary (`gitk`, not `git`) through the
    # same spaced path must not be treated as git.
    payload = _payload(
        "C:\\Program Files\\Git\\bin\\gitk.exe --all",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_windows_git_foo_spaced_path_allows() -> None:
    # Negative control: a hyphenated lookalike (`git-foo`, not `git`)
    # through the same spaced path must not be treated as git.
    payload = _payload(
        "C:\\Program Files\\Git\\bin\\git-foo.exe status",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_windows_legit_spaced_path_allows() -> None:
    # Negative control: `legit.exe` through the same spaced path must not
    # be treated as git (substring-of-"git" lookalike).
    payload = _payload(
        "C:\\Program Files\\Some Tool\\legit.exe status",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# Spaced UNC path (2026-07-28 review, Finding 4, P2): a UNC path opens with
# TWO leading backslashes, not one -- the original spaced-path regex anchor
# only accepted a single leading separator (or a drive letter + one
# separator), so a spaced UNC path fell through both passes unrewritten and
# still evaded detection. See `_WINDOWS_ARGV0_HEAD_PATH_RE`'s own comment
# for the anchor-widening fix.
# ---------------------------------------------------------------------------


def test_windows_unc_spaced_path_backslash_rebase_denies() -> None:
    payload = _payload(
        "\\\\server\\share\\Program Files\\Git\\bin\\git.exe rebase -i HEAD~3",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_windows_unc_spaced_path_forward_slash_push_force_denies() -> None:
    payload = _payload(
        "//server/share/Program Files/Git/bin/git.exe push --force origin x",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_unc_spaced_path_bash_exe_inline_c_rm_rf_denies() -> None:
    payload = _payload(
        '\\\\server\\share\\Program Files\\Git\\bin\\bash.exe -c "rm -rf /tmp/x"',
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_windows_unc_spaced_path_status_allows() -> None:
    # Negative control: a benign command through a spaced UNC path must
    # still allow.
    payload = _payload(
        "\\\\server\\share\\Program Files\\Git\\bin\\git.exe status",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# Case-variant executable basenames (2026-07-28 review, Finding 1, P1 --
# still-live bypass): Windows PATH/cmd.exe resolution is case-insensitive,
# so `GIT.EXE`, `Git.exe`, `GIT` are real, executable invocations on
# Windows exactly like the lowercase spelling -- every identity check in
# this module must fold case, not just the `.exe`-suffix strip.
# ---------------------------------------------------------------------------


def test_git_exe_uppercase_bare_stash_denies() -> None:
    payload = _payload("GIT.EXE stash", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "stash" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_exe_titlecase_bare_push_force_denies() -> None:
    payload = _payload("Git.exe push --force", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_uppercase_spaced_path_rebase_denies() -> None:
    payload = _payload(
        "C:\\Program Files\\Git\\bin\\GIT.EXE rebase -i HEAD~3",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_windows_git_exe_mixedcase_spaced_path_forward_slash_push_force_denies() -> None:
    payload = _payload(
        "C:/Program Files/Git/bin/Git.exe push --force origin x",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_windows_git_exe_uppercase_spaced_path_status_allows() -> None:
    # Negative control: a benign command through an uppercase-spelled spaced
    # path must still allow -- case-folding must not make matching sloppy.
    payload = _payload(
        "C:\\Program Files\\Git\\bin\\GIT.EXE status",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_gitk_uppercase_bare_invocation_allows() -> None:
    # Negative control: `GITK` (case-varied lookalike) must not be treated
    # as `git`.
    payload = _payload("GITK --all", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_foo_uppercase_bare_invocation_allows() -> None:
    payload = _payload("GIT-FOO.EXE status", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_legit_uppercase_bare_invocation_allows() -> None:
    payload = _payload("LEGIT.EXE stash", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_mygit_exe_uppercase_bare_invocation_allows() -> None:
    payload = _payload("MYGIT.EXE push --force", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# 2026-07-25 P0 fix -- SAFE-FORWARD OPTION-SURFACE HARDENING. The five
# confirmed live exploits from the dispatch brief (`_SAFE_GIT_SUBCOMMANDS`
# and several verb-level allows granted the whole remaining command line
# with no option inspection at all), plus allow-regression coverage proving
# these fixes did NOT over-deny the legitimate forms.
# ---------------------------------------------------------------------------


def test_git_show_output_write_denies() -> None:
    payload = _payload(
        "git show --output=/tmp/pwn.py HEAD", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "--output" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_log_output_write_denies() -> None:
    payload = _payload(
        "git log --output=/tmp/pwn.py", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "--output" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_show_output_attached_no_equals_denies() -> None:
    payload = _payload(
        "git show --output/tmp/pwn.py HEAD", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_show_ext_diff_denies() -> None:
    payload = _payload("git show --ext-diff HEAD", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "--ext-diff" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_show_dash_o_denies() -> None:
    payload = _payload(
        "git show -o/tmp/pwn.py HEAD", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_show_output_after_dashdash_allows() -> None:
    # A pathspec literally named `--output=x` given AFTER a bare `--`
    # terminator is a pathspec, not an option -- must not deny.
    payload = _payload(
        "git show HEAD -- --output=x", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_show_output_indicator_flag_still_allows() -> None:
    # Hyphen-boundary exemption: `--output-indicator-new=X` is a real,
    # non-write git formatting flag and must NOT be caught by the
    # `--output` prefix denial.
    payload = _payload(
        "git show --output-indicator-new=X HEAD", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_show_stat_allows() -> None:
    payload = _payload("git show --stat HEAD", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_log_patch_flag_allows() -> None:
    payload = _payload("git log -p", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_diff_name_only_allows() -> None:
    payload = _payload("git diff --name-only", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_checkout_force_short_denies() -> None:
    payload = _payload("git checkout -f", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git checkout -f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_checkout_force_long_denies() -> None:
    payload = _payload("git checkout --force", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_checkout_dash_b_force_reset_denies() -> None:
    payload = _payload(
        "git checkout -B main origin/main", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_checkout_dashdash_pathspec_still_allows_via_pre_existing_gate() -> None:
    # `git checkout -- somefile` was ALREADY denied before this fix (the
    # pre-existing `_CHECKOUT_DASHDASH_RE` pathspec-clobber gate) -- not a
    # newly-introduced deny.
    payload = _payload(
        "git checkout -- somefile", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git checkout <pathspec>" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_checkout_new_branch_no_force_denies() -> None:
    payload = _payload("git checkout -b feature/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "moves HEAD" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_switch_force_denies() -> None:
    payload = _payload("git switch -f other-branch", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_switch_discard_changes_denies() -> None:
    payload = _payload(
        "git switch --discard-changes other-branch", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_switch_dash_c_force_reset_denies() -> None:
    payload = _payload(
        "git switch -C main origin/main", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_switch_plain_denies() -> None:
    payload = _payload("git switch other-branch", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "moves HEAD" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_branch_dash_m_upper_force_rename_denies() -> None:
    payload = _payload("git branch -M main", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "-M/-C" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_branch_dash_c_upper_force_copy_denies() -> None:
    payload = _payload("git branch -C main copy", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None


def test_git_branch_lowercase_m_with_force_denies() -> None:
    payload = _payload(
        "git branch -m -f oldname newname", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "-m/-c --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_branch_move_without_force_allows() -> None:
    payload = _payload(
        "git branch -m oldname newname", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_branch_plain_create_allows() -> None:
    payload = _payload("git branch feature/foo", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_tag_force_replace_denies() -> None:
    payload = _payload("git tag -f v1.0.0", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git tag -f" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_tag_plain_create_allows() -> None:
    payload = _payload("git tag v1.0.0", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_merge_prose_ff_only_in_message_still_denies() -> None:
    payload = _payload(
        'git merge -m "we prefer --ff-only merges" feat',
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git merge (not --ff-only)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_merge_real_ff_only_flag_still_allows() -> None:
    payload = _payload("git merge --ff-only feat", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_config_prose_get_in_value_denies() -> None:
    payload = _payload(
        'git config alias.lg "log --get"', agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git config (not --get)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_config_real_get_flag_still_allows() -> None:
    payload = _payload("git config --get user.name", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# 2026-07-26 UNSCOPED-STASH GAP CLOSE (module docstring) -- bare `git stash`
# / `git stash push` with no `--`-delimited pathspec sweeps every
# uncommitted change on the shared tree; only a pathspec-scoped push, and
# the read-only list/show forms, may remain allowed.
# ---------------------------------------------------------------------------


def test_git_stash_bare_denies() -> None:
    payload = _payload("git stash", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "git stash (unscoped)" in reason
    assert "sweeps EVERY" in reason


def test_git_stash_push_no_pathspec_denies() -> None:
    payload = _payload("git stash push", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_implicit_push_flag_only_denies() -> None:
    # `git stash -u` is shorthand for `git stash push -u` -- same
    # sweep-everything shape, no pathspec.
    payload = _payload("git stash -u", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_push_with_pathspec_allows() -> None:
    payload = _payload(
        "git stash push -- state/subagent-share/my-file.md",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_stash_save_denies() -> None:
    # 2026-07-28: `git stash save [<msg>]` is the pre-2.16 deprecated spelling
    # of `git stash push [-m <msg>]` -- identical working-tree sweep. It was
    # grouped with `create`/`store` as an "other subcommand" and fell through
    # to allow, exempting a real unscoped sweep from this very rule. Found by
    # review of the EM-path sibling fix, which had inherited the same
    # misclassification from here.
    payload = _payload("git stash save", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_save_with_message_denies() -> None:
    payload = _payload('git stash save "wip"', agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_save_with_pathspec_allows() -> None:
    # The `--`-delimited pathspec scopes it, exactly as for `push`.
    payload = _payload(
        "git stash save -- state/subagent-share/my-file.md",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_stash_list_allows() -> None:
    payload = _payload("git stash list", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_stash_show_allows() -> None:
    payload = _payload("git stash show -p", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


# 2026-08-22 fix (UNSCOPED-STASH GAP, REOPENED): `shlex` has no concept of
# shell redirection, so `git stash 2>&1` tokenizes `remaining` to `["2>&1"]`
# -- a token that is neither `None` nor `"push"`/`-`-prefixed, so the
# `is_push_or_bare` test used to go False and an unscoped stash-push sailed
# through to the safe-forward allowlist. Confirmed live: a
# `coordinator:review-integrator` subagent's `git stash 2>&1 | head -5;
# echo done` swept 144 files on a shared tree and this guard never denied it
# (state/bug-backlog/2026-08-21-subagent-unscoped-stash-push-swept-144-f-
# ea557efb4908.yaml). Each case below reproduces the EXACT displacement
# shape -- a redirection occupying the position this guard reads as "the
# first real argument after stash" -- not a generic stash re-test.
def test_git_stash_bare_with_stderr_redirect_denies() -> None:
    payload = _payload("git stash 2>&1", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_bare_with_stderr_redirect_and_pipe_denies() -> None:
    # The EXACT shape from the incident transcript (`cd <repo> && git stash
    # 2>&1 | head -5; echo done`) -- repo path elided, irrelevant to
    # classification.
    payload = _payload(
        "cd repo && git stash 2>&1 | head -5; echo done",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_bare_with_stdout_redirect_denies() -> None:
    payload = _payload("git stash >/dev/null", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_bare_with_stderr_redirect_to_file_denies() -> None:
    payload = _payload("git stash 2>/dev/null", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_bare_with_separated_redirect_target_denies() -> None:
    # Whitespace between the operator and its target still yields two
    # `shlex` tokens (`[">", "/dev/null"]`) -- both must be consumed.
    payload = _payload("git stash > /dev/null", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_push_with_redirect_still_denies() -> None:
    # A real token (`push`) already occupies the first-argument position
    # before the redirect -- this shape denied even pre-fix; kept as a
    # boundary case so a future change can't silently narrow the strip to
    # break it.
    payload = _payload("git stash push 2>&1", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_dash_u_with_redirect_still_denies() -> None:
    payload = _payload("git stash -u 2>&1", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_pathspec_with_redirect_still_allows() -> None:
    # The `--`-delimited pathspec scoping must survive stripping a leading
    # redirection -- confirms the fix doesn't over-strip into `remaining`
    # and lose the `"--" not in remaining` scoping check.
    payload = _payload(
        "git stash push -- state/subagent-share/my-file.md 2>&1",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_stash_bare_with_input_redirect_denies() -> None:
    # 2026-08-23 fix: `<`-family input redirection is a distinct character
    # class from `>`-family output redirection, and the original regex only
    # matched the latter. `git stash </dev/null` tokenized `remaining` to
    # `["</dev/null"]`, undetected, and fell through to allow.
    payload = _payload("git stash </dev/null", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_bare_with_heredoc_marker_denies() -> None:
    payload = _payload("git stash <<EOF", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_bare_with_herestring_denies() -> None:
    payload = _payload("git stash <<< x", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_bare_with_separated_input_redirect_target_denies() -> None:
    payload = _payload("git stash < /dev/null", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_pathspec_with_input_redirect_still_allows() -> None:
    # Same over-stripping boundary as the `>`-family case above, for the
    # newly-widened `<`-family branch.
    payload = _payload(
        "git stash push -- state/subagent-share/my-file.md </dev/null",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_stash_pop_is_allowed_for_subagent() -> None:
    payload = _payload("git stash pop", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_stash_apply_still_denies() -> None:
    payload = _payload("git stash apply stash@{0}", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash apply" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_drop_still_denies_as_drop_clear() -> None:
    payload = _payload("git stash drop", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "git stash drop/clear" in reason
    assert "git stash (unscoped)" not in reason


def test_git_stash_clear_still_denies_as_drop_clear() -> None:
    payload = _payload("git stash clear", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash drop/clear" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_apply_deny_message_names_no_stash_recipe() -> None:
    payload = _payload("git stash apply stash@{0}", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "git show <ref>:<path>" in reason
    assert "STACK-POSITION" in reason


def test_git_stash_drop_deny_message_does_not_redirect_to_the_em() -> None:
    payload = _payload("git stash drop", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Surface it to the EM" not in reason
    assert "your report" in reason
    assert "no-stash" in reason


def test_git_stash_clear_deny_message_does_not_redirect_to_the_em() -> None:
    payload = _payload("git stash clear", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Surface it to the EM" not in reason


def test_guard_is_registered_box_degrading_so_dispatch_keeps_its_deny() -> None:
    from coordinator_core import deny_registry
    from coordinator_core.machine_profile import apply_guard_level

    assert deny_registry.SUBAGENT_DENY_CLASS["block-subagent-destructive-action"] == deny_registry.BOX_DEGRADING
    result = _enveloped(guard.check)(_payload("git stash drop", agent_type="coordinator:executor"))
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    kept = apply_guard_level("block-subagent-destructive-action", result, subagent=True)
    assert kept["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert kept["guardLevel"] == "floor"


def test_no_stash_pre_existing_failure_recipe_end_to_end_allows() -> None:
    # Regression for the doctrine/guard reconciliation (2026-07-29): a
    # subagent can now complete the pre-existing-failure-verification recipe
    # WITHOUT ever touching the stash stack or doing a whole-tree checkout --
    # every command in the replacement recipe must allow under this guard.
    recipe_commands = [
        # 1. Save the current (edited) content of an owned file.
        "cp coordinator_core/foo.py coordinator_core/foo.py.your-wip.bak",
        # 2. Overwrite it with the pre-edit content from a prior ref --
        #    `show` is on the safe-forward allowlist, so this allows
        #    regardless of whether the ref is HEAD, a merge-base SHA, or a
        #    stash entry (`stash@{0}:<path>`, for reading out an
        #    already-orphaned stash without popping it).
        "git show HEAD:coordinator_core/foo.py > coordinator_core/foo.py",
        "git show a1b2c3d4:coordinator_core/foo.py > coordinator_core/foo.py",
        "git show stash@{0}:coordinator_core/foo.py > coordinator_core/foo.py",
        # 3. (test runner invocation is outside this guard's surface --
        #    pytest/python3 without -c is not a wrapper-deny shape)
        # 4. Restore the edit.
        "cp coordinator_core/foo.py.your-wip.bak coordinator_core/foo.py",
        # 5. Clean up the backup -- bare rm, no -r/-f, unaffected.
        "rm coordinator_core/foo.py.your-wip.bak",
    ]
    for cmd in recipe_commands:
        payload = _payload(cmd, agent_type="coordinator:executor")
        result = _enveloped(guard.check)(payload)
        assert result is None, f"recipe command unexpectedly denied: {cmd!r} -> {result}"


def test_git_stash_branch_form_unaffected_allows() -> None:
    # `git stash branch <name>` is a different subcommand entirely, not the
    # sweep-everything push/bare shape -- unaffected by this fix.
    payload = _payload("git stash branch my-recovery-branch", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_stash_word_in_commit_message_not_denied() -> None:
    # The word "stash" appearing in an unrelated position (here, a commit
    # message) must not false-trip the new rule.
    payload = _payload(
        'git commit -m "clean up leftover stash usage in docs"',
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# SETTINGS-HOME BIN NARROW EXEMPTION (2026-07-27) -- the doctrine-mandated
# settings-home CLI invocation form
# `"${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/<cli>"`
# must ALLOW despite its unresolved-argv0 shape; every bullet the exemption
# regex was narrowed against (see `_SETTINGS_HOME_BIN_EXEMPT_RE`'s module
# comment) must still DENY.
# ---------------------------------------------------------------------------


def test_settings_home_bin_documented_default_form_allows() -> None:
    payload = _payload(
        '"${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/coordinator-doc-new" '
        "--type run-report --plan foo.md --chunk C1",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_settings_home_bin_documented_default_form_braced_home_allows() -> None:
    payload = _payload(
        '"${COORDINATOR_SETTINGS_HOME:-${HOME}/.coordinator-claude-settings}/bin/cross-repo-memo" '
        "draft foo --to bar-em",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_settings_home_bin_bare_var_no_default_allows() -> None:
    payload = _payload(
        "$COORDINATOR_SETTINGS_HOME/bin/coordinator-doc-new --type run-report",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_settings_home_bin_braced_var_no_default_allows() -> None:
    payload = _payload(
        "${COORDINATOR_SETTINGS_HOME}/bin/coordinator-doc-new --type run-report",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_settings_home_bin_unquoted_allows() -> None:
    # No surrounding quotes at all -- the exemption must not depend on
    # quoting, since shlex quote-stripping is applied identically either way.
    payload = _payload(
        "${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/coordinator-doc-new --type run-report",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


@pytest.mark.parametrize(
    "launcher",
    [
        "$HOME/.coordinator-claude-settings/bin/mise-prep-gate",
        "${HOME}/.coordinator-claude-settings/bin/mise-prep-gate",
        "${CLAUDE_HOME:-$HOME}/.coordinator-claude-settings/bin/mise-prep-gate",
    ],
)
def test_settings_home_bin_home_prefixed_allows(launcher) -> None:
    payload = _payload(f"{launcher} --repo-root repo plan.md", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


@pytest.mark.parametrize(
    "launcher",
    [
        "$HOME/.coordinator-claude-settings/bin/../../evil",
        "$HOME/.coordinator-claude-settings/bin/$EVIL",
        "$HOME/.coordinator-claude-settings/bin/x$(true)",
        "$HOME/.other-settings/bin/mise-prep-gate",
        "$HOME/bin/mise-prep-gate",
    ],
)
def test_settings_home_bin_home_prefixed_bad_shapes_still_advise(launcher) -> None:
    result = _enveloped(guard.check)(_payload(f"{launcher} --flag", agent_type="coordinator:executor"))
    assert result is not None
    assert "unresolved" in result["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("name", [".agent-coordinator-settings", ".coordinator-claude-settings"])
@pytest.mark.parametrize(
    "template",
    [
        '"${{COORDINATOR_SETTINGS_HOME:-$HOME/{n}}}/bin/coordinator-doc-new" --type run-report',
        '"${{COORDINATOR_SETTINGS_HOME:-${{HOME}}/{n}}}/bin/cross-repo-memo" draft foo',
        "$HOME/{n}/bin/mise-prep-gate --repo-root repo plan.md",
        "${{CLAUDE_HOME:-$HOME}}/{n}/bin/mise-prep-gate --repo-root repo plan.md",
    ],
)
def test_settings_home_bin_allows_both_directory_names(name, template) -> None:
    payload = _payload(template.format(n=name), agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


@pytest.mark.parametrize(
    "launcher",
    [
        "$HOME/.agent-coordinator-settings/bin/../../evil",
        "$HOME/.agent-coordinator-settings/bin/$EVIL",
        "$HOME/.agent-coordinator-settings/bin/x$(true)",
        "$HOME/.agent-coordinator-settings-evil/bin/mise-prep-gate",
        "${COORDINATOR_SETTINGS_HOME:-/tmp/.agent-coordinator-settings}/bin/x",
    ],
)
def test_settings_home_bin_new_name_bad_shapes_still_advise(launcher) -> None:
    result = _enveloped(guard.check)(_payload(f"{launcher} --flag", agent_type="coordinator:executor"))
    assert result is not None
    assert "unresolved" in result["hookSpecificOutput"]["additionalContext"]


def test_settings_home_bin_other_variable_still_advises() -> None:
    # A DIFFERENT variable name in the same shape must NOT be exempt --
    # still an unresolved (opaque) argv0, so it advises (RESHAPE, C18d).
    payload = _payload(
        "$FOO/bin/coordinator-doc-new --type run-report", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_settings_home_bin_arbitrary_braced_variable_still_advises() -> None:
    payload = _payload(
        "${ANYTHING}/bin/coordinator-doc-new --type run-report",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_settings_home_command_substitution_argv0_still_advises() -> None:
    # Command substitution anywhere in argv0 position must never be exempt,
    # even if it happens to reference `COORDINATOR_SETTINGS_HOME` textually.
    payload = _payload(
        "$(which rm) -rf /tmp/foo", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_settings_home_backtick_argv0_not_reclassified_by_this_change() -> None:
    # Pre-existing guard behavior, NOT something this change touches: `` `..`
    # `` is not `$`-prefixed, so it never entered `_ARGV0_UNRESOLVED_RE`'s
    # scope (that pattern is `^\$` only) even before this exemption existed
    # -- `` `which rm` `` tokenizes to a single opaque argv0 token that
    # matches neither the `rm` verb identity nor the new settings-home
    # exemption, so it is simply unclassified and allows. Documented here as
    # a not-in-scope boundary check: this exemption must not accidentally
    # WIDEN what's exempt to cover backtick substitution too (it doesn't --
    # the exempt regex requires a literal `$`/`${` prefix).
    payload = _payload(
        "`which rm` -rf /tmp/foo", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_settings_home_bin_wrong_default_still_advises() -> None:
    # `:-` supplies the value when the var is unset -- an attacker-chosen
    # default is an attacker-chosen command, so only the documented literal
    # default is exempt. Still opaque, so it advises rather than denies.
    payload = _payload(
        "${COORDINATOR_SETTINGS_HOME:-/tmp/evil}/bin/coordinator-doc-new --type run-report",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_settings_home_bin_path_traversal_tail_still_advises() -> None:
    payload = _payload(
        "${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/../../evil --flag",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_settings_home_bin_nested_expansion_tail_still_advises() -> None:
    # A second, unresolved expansion embedded in the tail must not slip
    # through as a "plain name".
    payload = _payload(
        "${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/$EVIL",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_settings_home_bin_metachar_in_tail_still_advises() -> None:
    # A command-substitution suffix fused directly onto the tail (no
    # whitespace/separator, so it stays part of the SAME argv0 token) must
    # not be treated as a plain resolved name -- `[A-Za-z0-9_.-]+$` rejects
    # the embedded `$(...)`.
    payload = _payload(
        "${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/coordinator-doc-new$(true)",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


def test_settings_home_bin_env_wrapped_form_allows() -> None:
    payload = _payload(
        "env FOO=bar ${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/coordinator-doc-new --type run-report",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_settings_home_bin_env_wrapped_other_variable_still_advises() -> None:
    payload = _payload(
        "env FOO=bar $BAR/bin/coordinator-doc-new --type run-report",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    hso = result["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "unresolved" in hso["additionalContext"]


# ---------------------------------------------------------------------------
# 2026-07-28 `git mv` CARVE-OUT DECLINED (DoE memo 2026-07-25 P2) -- the
# verdict is unchanged (still denied); what changed is that `mv` is now
# classified by name so the deny message can offer the `mv`-plus-report
# forward path instead of the generic unrecognized-verb text. These tests
# pin BOTH halves: the deny survives, and the offer is present.
# ---------------------------------------------------------------------------


def test_git_mv_still_denies() -> None:
    payload = _payload(
        "git mv state/lessons/a.yaml state/lessons/archive/a.yaml",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "git mv (index-mutating rename)" in reason


def test_git_mv_deny_message_offers_plain_mv() -> None:
    payload = _payload("git mv a.yaml b.yaml", agent_type="coordinator:executor")
    reason = _enveloped(guard.check)(payload)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "mv A B" in reason
    assert "INTENDED route" in reason
    # Negative: the generic default-deny text must NOT be what a `git mv`
    # caller sees -- that regression is the whole point of this change.
    assert "unrecognized git verb" not in reason


def test_git_mv_deny_message_substitutes_real_paths() -> None:
    # 2026-07-29 duty-of-care promotion: the guard already holds the real
    # source/dest paths (`cmd`) -- the offer should reproduce them
    # concretely, ready to run, not just repeat the generic `mv A B`
    # template.
    payload = _payload(
        "git mv state/lessons/a.yaml state/lessons/archive/a.yaml",
        agent_type="coordinator:executor",
    )
    reason = _enveloped(guard.check)(payload)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "mv state/lessons/a.yaml state/lessons/archive/a.yaml" in reason
    assert "Run it now, with your own paths already substituted in" in reason


def test_git_mv_deny_message_quotes_spaced_real_paths() -> None:
    payload = _payload(
        'git mv "old dir/f 1.md" "new dir/f 2.md"',
        agent_type="coordinator:executor",
    )
    reason = _enveloped(guard.check)(payload)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "mv 'old dir/f 1.md' 'new dir/f 2.md'" in reason


def test_git_mv_deny_message_drops_flags_from_corrected_command() -> None:
    payload = _payload("git mv -f a.md b.md", agent_type="coordinator:executor")
    reason = _enveloped(guard.check)(payload)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "mv a.md b.md" in reason


def test_git_mv_deny_message_keeps_hyphen_led_dest_path_after_end_of_options() -> None:
    # 2026-07-30 M13/M19 review finding: a bare `-`-startswith filter with
    # no `--` end-of-options awareness dropped a REAL path operand that
    # merely happens to start with a hyphen, the same way `mv`/`git mv`
    # themselves would misparse it without `--` -- the corrected command
    # must keep both real operands, not silently lose one.
    payload = _payload(
        "git mv -- -weird-file.txt normal-dest.txt",
        agent_type="coordinator:executor",
    )
    reason = _enveloped(guard.check)(payload)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "mv -weird-file.txt normal-dest.txt" in reason


def test_git_mv_deny_message_still_drops_flags_before_end_of_options() -> None:
    # Companion negative: a `-`-prefixed token BEFORE `--` (or with no `--`
    # at all) is still filtered as a flag -- this fix closes the dropped-
    # real-operand case, it does not stop filtering ordinary flags.
    payload = _payload("git mv -f -- a.md b.md", agent_type="coordinator:executor")
    reason = _enveloped(guard.check)(payload)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "mv a.md b.md" in reason


def test_git_mv_malformed_falls_back_to_generic_template_not_a_guess() -> None:
    # Fewer than two path operands (a malformed `git mv` real git would
    # itself reject) -- the guard must not fabricate a corrected command;
    # it falls back to the pre-existing generic `mv A B` wording.
    payload = _payload("git mv a.md", agent_type="coordinator:executor")
    reason = _enveloped(guard.check)(payload)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Move the file with plain `mv A B`" in reason
    assert "Run it now, with your own paths already substituted in" not in reason


def test_irreversible_unrecognized_git_verb_still_default_denies_generically() -> None:
    # The named `mv` branch must not weaken default-deny for the irreversible verbs.
    payload = _payload("git gc --prune=now", agent_type="coordinator:executor")
    reason = _enveloped(guard.check)(payload)["hookSpecificOutput"]["permissionDecisionReason"]
    assert "unrecognized git verb (default-deny)" in reason


@pytest.mark.parametrize(
    "command",
    [
        "git ls-tree HEAD",
        "git -C /some/repo ls-tree -r HEAD --name-only",
        "git merge-file -p a b c",
        "git -C /some/repo merge-file --stdout a b c",
    ],
)
def test_ls_tree_and_stdout_merge_file_allow(command) -> None:
    assert _enveloped(guard.check)(_payload(command, agent_type="coordinator:executor")) is None


@pytest.mark.parametrize(
    "command", ["git merge-file a b c", "git merge-file -- -p b c"]
)
def test_bare_merge_file_denies_naming_stdout_alternative(command) -> None:
    result = _enveloped(guard.check)(_payload(command, agent_type="coordinator:executor"))
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "git merge-file (overwrites first file)" in reason
    assert "-p" in reason
    assert "unrecognized git verb" not in reason


def test_git_show_sha_path_allows() -> None:
    # DoE memo's second P2 ask (read-only `git show <sha>:<path>` for a
    # before/after diff) needed no change -- `show` was already safe-listed.
    # Pinned so a future allowlist edit cannot silently retract it.
    payload = _payload(
        "git show 1234abc:coordinator_core/ops/foo.py",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# COMMAND-POSITION GIT-TOKEN FIX (2026-07-28) -- confirmed live: a subagent's
# plain `grep -n "git " file | head -50` (the token "git " appearing only
# inside a double-quoted grep PATTERN, never invoked as a command) was denied
# as "unrecognized git verb (default-deny)". Root cause: the anchored
# per-segment classifier searched every shlex token in a segment for one
# equal to `git`, not just the COMMAND-POSITION token; when no exact match
# existed it fell over to the free-text LEGACY classifier, whose own
# default-deny fires on nothing more than the segment containing the
# free-text word "git" (module docstring "COMMAND-POSITION GIT-TOKEN FIX").
#
# Per the class-precedent lesson this fix's commit message cites (a
# deny-guard tested only on the side that denies lets a pattern that merely
# RESEMBLES its target through unnoticed), this section is deliberately
# split into an ALLOW half (the previously-missing coverage) and a DENY half
# (regression pins for every verb this guard's own deny ladder enumerates,
# now exercised through the SAME command-position code path).
# ---------------------------------------------------------------------------


# --- ALLOW side: "git" present as data, never invoked as a command --------


def test_grep_quoted_git_pattern_allows() -> None:
    # The exact live-denied shape: "git " as a double-quoted grep PATTERN
    # operand, piped to another command.
    payload = _payload(
        'grep -n "git " somefile.md | head -50', agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_grep_git_word_boundary_pattern_allows() -> None:
    # A bare (unquoted-adjacent-word) "git" token as a grep pattern operand,
    # not the invoked command.
    payload = _payload("grep git somefile.md", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_grep_regex_alternation_containing_git_allows() -> None:
    # "git" as one branch of a regex alternation inside a grep pattern --
    # the exact shape from the live sidecar reproduction.
    payload = _payload(
        'grep -E "(status|git|push)" somefile.md', agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_ripgrep_git_pattern_single_quoted_allows() -> None:
    payload = _payload("rg 'git verb' somefile.md", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_double_quoted_string_containing_git_allows() -> None:
    payload = _payload('echo "this mentions git in prose"', agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_single_quoted_string_containing_git_allows() -> None:
    payload = _payload("echo 'this mentions git in prose'", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_gitignore_filename_allows() -> None:
    payload = _payload("cat .gitignore", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_digit_substring_allows() -> None:
    payload = _payload("echo digit", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_legit_substring_allows() -> None:
    payload = _payload("echo legit", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_crypt_filename_as_argument_allows() -> None:
    payload = _payload("ls git-crypt", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_crypt_as_invoked_command_allows() -> None:
    # `git-crypt` invoked AS THE COMMAND itself (not `git` with a `-crypt`
    # suffix -- a distinct binary) must not be treated as a git invocation.
    payload = _payload("git-crypt status", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_as_longer_word_substring_allows() -> None:
    # "git" as part of a longer unquoted word, with no word boundary at all
    # -- never matches the guard's own `\bgit\b` gate, included for
    # completeness of the "as part of a longer word" AC.
    payload = _payload("echo digitalgitized", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_git_subcommand_and_remaining_for_segment_not_a_git_invocation() -> None:
    # Direct unit coverage of the sentinel contract: a command-position head
    # that is NOT `git` returns the `_NOT_A_GIT_INVOCATION` sentinel with
    # `parse_ok=True` (allow outright), never `parse_ok=False` (which would
    # route to the legacy free-text classifier and reintroduce the bug).
    subcmd, parse_ok, remaining = guard._git_subcommand_and_remaining_for_segment(
        'grep -n "git " file'
    )
    assert parse_ok is True
    assert subcmd is guard._NOT_A_GIT_INVOCATION
    assert remaining == []


# --- DENY side: every subshell/env/pipe-adjacent shape must still deny ----


def test_git_push_force_after_pipe_still_denies() -> None:
    payload = _payload(
        "echo hi | git push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_push_force_after_and_and_still_denies() -> None:
    payload = _payload(
        "echo hi && git push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_push_force_after_or_or_still_denies() -> None:
    payload = _payload(
        "false || git push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_push_force_after_semicolon_still_denies() -> None:
    payload = _payload(
        "echo hi ; git push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_push_force_env_prefixed_still_denies() -> None:
    payload = _payload(
        "env FOO=1 git push --force", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_push_force_glued_subshell_still_denies() -> None:
    payload = _payload("(git push --force)", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_push_force_spaced_subshell_still_denies() -> None:
    payload = _payload("( git push --force )", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git push --force" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_rebase_still_denies_command_position() -> None:
    payload = _payload("git rebase -i HEAD~3", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git rebase" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_stash_unscoped_still_denies() -> None:
    payload = _payload("git stash", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git stash (unscoped)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_reset_hard_still_denies() -> None:
    payload = _payload("git reset --hard HEAD~1", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git reset --hard" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_branch_dash_d_upper_still_denies() -> None:
    payload = _payload("git branch -D somebranch", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git branch -D" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_commit_amend_still_denies() -> None:
    payload = _payload("git commit --amend -m x", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git commit --amend" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_worktree_remove_still_denies() -> None:
    payload = _payload("git worktree remove /tmp/foo", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git worktree remove" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_mv_still_denies_command_position() -> None:
    payload = _payload("git mv a.yaml b.yaml", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert "git mv (index-mutating rename)" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_restore_word_in_commit_message_does_not_deny() -> None:
    # Regression: `_RESTORE_KEYWORD_RE` used to be free-text `\brestore\b`,
    # matching the word ANYWHERE in the segment -- including inside a
    # quoted `-m` commit-message operand -- rather than an actual `git
    # restore` subcommand invocation. `block_subagent_commit.py`'s own
    # module docstring documents this collision under "Known pre-existing
    # false-positive NOT inherited here".
    payload = _payload(
        'git commit -m "restore the carve-out"', agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


def test_restore_word_in_commit_message_within_indirection_payload_does_not_deny() -> None:
    # Same false positive, hit via the `strict=False` indirection-payload
    # scan (`_unwrap_and_classify`, e.g. a `python3 -c '...'` one-liner
    # whose Python source text embeds a git-commit-with-message string) --
    # this is the shape that reproduced live during this guard's own
    # census probe.
    payload = _payload(
        "python3 -c \"cmd = 'git commit -m \\\"restore the carve-out\\\"'\"",
        agent_type="coordinator:executor",
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_restore_working_tree_still_denies() -> None:
    payload = _payload("git restore path/to/file.txt", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "git restore (working tree)" in reason
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_git_subcommand_and_remaining_for_segment_bare_git_still_none_subcmd() -> None:
    # Bare `git` (command-position head IS git, no subcommand) is a DISTINCT
    # state from `_NOT_A_GIT_INVOCATION` and must still route through the
    # anchored default-deny ladder, not the new allow-outright branch.
    subcmd, parse_ok, remaining = guard._git_subcommand_and_remaining_for_segment("git")
    assert parse_ok is True
    assert subcmd is None
    assert remaining == []


# ---------------------------------------------------------------------------
# FAIL-OPEN OBSERVABILITY (2026-07-29 addition) -- pins that each of the
# three fail-open branches now records an identity-resolution tuple to the
# settings-home fail-open log, that a fail-open on a NON-flagged command
# logs nothing (cost-gating preserved), that normal deny/allow behavior is
# byte-for-byte unchanged, and that a broken logging path never raises or
# changes a verdict. Every test here redirects `guard._fail_open_log_path`
# to a tmp file so no test writes into the real settings-home log.
# ---------------------------------------------------------------------------


def test_main_thread_no_agent_id_key_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git rm --cached secret.txt"},
        "session_id": "sess1",
        "cwd": "/some/repo",
    }
    assert _enveloped(guard.check)(payload) is None
    assert not log_path.exists()


def test_kind_unresolved_unparseable_agent_id_logs_branch_and_denies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # _resolve_subagent_identity resolves to "" AND no agent_type leg is
    # present -- effective_type ends up genuinely empty, so this is a true
    # kind-resolution failure (unlike the known-agent_type case covered by
    # test_unparseable_agent_id_with_known_agent_type_still_denies, which no
    # longer reaches this log branch at all since its PRIMARY leg already
    # resolves a kind). Fixed 2026-07-30: denies (fail-closed), and is still
    # recorded for frequency measurement -- the branch tag changed from the
    # old 'unresolvable-agent-id' (a fail-open marker) to
    # 'kind-unresolved-unparseable-agent-id'.
    log_path = tmp_path / "fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "")
    payload = _payload("git rebase -i", agent_type=None)
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    content = log_path.read_text(encoding="utf-8")
    assert "branch='kind-unresolved-unparseable-agent-id'" in content
    assert "raw_agent_id='deadbeef0123'" in content


def test_kind_unresolved_empty_effective_type_logs_branch_and_denies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda git_root, agent_id: "")
    payload = _payload("git rebase -i", agent_type=None)
    payload["agent_id"] = "deadbeef0123"
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    content = log_path.read_text(encoding="utf-8")
    # Branch tag changed from the old fail-open marker 'empty-effective-type'
    # to 'kind-unresolved-empty-effective-type' (2026-07-30 fix).
    assert "branch='kind-unresolved-empty-effective-type'" in content
    assert "agent_id='deadbeef0123'" in content
    assert "git_root='/fake/git-root'" in content
    # PRIMARY leg absent from the payload, SECONDARY leg computed-but-empty --
    # the two must be distinguishable, not collapsed to the same marker.
    assert "agent_type='<absent>'" in content
    assert "subagent_type=''" in content


def test_fail_open_non_destructive_command_logs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Cost-gating: a command that never trips Layer 1 must never reach the
    # fail-open logging code at all, even with no agent_id key present.
    log_path = tmp_path / "fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "ls -la && grep foo bar.txt"},
        "session_id": "sess1",
    }
    assert _enveloped(guard.check)(payload) is None
    assert not log_path.exists()


def test_fail_open_logging_active_normal_deny_still_denies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    payload = _payload("git rebase -i HEAD~3", agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "git rebase" in result["hookSpecificOutput"]["permissionDecisionReason"]
    # A resolved deny is not a fail-open -- nothing should be logged.
    assert not log_path.exists()


def test_fail_open_logging_active_normal_allow_still_allows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    payload = _payload("git status", agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None
    # A resolved (non-fail-open) allow via the safe-forward allowlist is not
    # a fail-open either -- nothing should be logged.
    assert not log_path.exists()


def test_fail_open_logging_failure_does_not_raise_or_change_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom():
        raise OSError("simulated unwritable settings-home")

    monkeypatch.setattr(guard, "_fail_open_log_path", _boom)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "git rm --cached secret.txt"},
        "session_id": "sess1",
    }
    # Must not raise, and the verdict (fail-open allow) must be unchanged.
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# MACHINE-LOCAL REGISTRY WRITE DENY (2026-08-03, DR-125 implementation --
# code-reviewer Finding 3, narrow-subagent-commit-confinement-two-classes.md
# chunk C2 review). Keyed on COMMAND SHAPE for EVERY resolved subagent type,
# NOT on `_helpers._CONFINED_FINDINGS_AGENTS` membership -- see the module
# comment above `_MACHINE_LOCAL_WRITE_SUBCOMMANDS`. Subcommand list verified
# against the real CLI's `main()` subparser dispatch table
# (`<settings-home>/bin/_machine_local.py`), not guessed.
# ---------------------------------------------------------------------------


def test_machine_local_set_denies_executor() -> None:
    payload = _payload(
        "machine-local set repos.content_root /evil", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "machine-local set" in reason


def test_machine_local_set_denies_code_reviewer() -> None:
    payload = _payload(
        "machine-local set repos.content_root /evil", agent_type="coordinator:code-reviewer"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_machine_local_set_denies_unresolved_unknown_subagent_type(monkeypatch: pytest.MonkeyPatch) -> None:
    # agent_id resolves truthy, but BOTH the PRIMARY leg (payload agent_type,
    # absent here) and the SECONDARY leg (_read_backpointer_subagent_type)
    # resolve empty -- effective_type ends up "". Layer 2's machine-local
    # check does not gate on effective_type (only the AMBIGUOUS override
    # does), so an unresolved subagent kind still denies -- fail-closed,
    # same posture as every other Layer-2 deny in this module.
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123")
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(guard, "_read_backpointer_subagent_type", lambda git_root, agent_id: "")
    payload = _payload("machine-local set repos.content_root /evil", agent_type=None)
    payload["agent_id"] = "deadbeef0123"
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "machine-local array-append publish.targets repo:evil",
        "machine-local array-set publish.targets repo:evil",
        "machine-local migrate-publish-mirrors",
    ],
)
def test_machine_local_other_write_subcommands_deny(cmd) -> None:
    payload = _payload(cmd, agent_type="coordinator:executor")
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "machine-local get repos.content_root",
        "machine-local has repos.content_root",
        "machine-local keys --prefix repos",
        "machine-local path",
        "machine-local dir",
    ],
)
def test_machine_local_read_subcommands_allow(cmd) -> None:
    payload = _payload(cmd, agent_type="coordinator:executor")
    assert _enveloped(guard.check)(payload) is None


def test_machine_local_path_prefixed_spelling_denies() -> None:
    payload = _payload(
        "/usr/local/bin/machine-local set repos.content_root /evil",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_machine_local_windows_cmd_twin_spelling_denies() -> None:
    payload = _payload(
        "machine-local.cmd set repos.content_root /evil", agent_type="coordinator:executor"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_machine_local_chained_segment_denies() -> None:
    payload = _payload(
        "ls -la ; machine-local set repos.content_root /evil",
        agent_type="coordinator:executor",
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_machine_local_set_em_main_loop_unaffected() -> None:
    # No agent_id key at all -> top-level EM Bash call -> allow, before any
    # identity-resolution cost is paid.
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "machine-local set repos.content_root /evil"},
        "session_id": "sess1",
    }
    assert _enveloped(guard.check)(payload) is None


def test_machine_local_set_mutation_check_matcher_removed_flips_to_allow(monkeypatch: pytest.MonkeyPatch) -> None:
    # Confirms the deny is load-bearing on _MACHINE_LOCAL_WRITE_SUBCOMMANDS,
    # not on some other incidental gate -- emptying the set must flip the
    # exact same payload from deny to allow.
    monkeypatch.setattr(guard, "_MACHINE_LOCAL_WRITE_SUBCOMMANDS", frozenset())
    payload = _payload(
        "machine-local set repos.content_root /evil", agent_type="coordinator:executor"
    )
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# POWERSHELL-DIALECT CASES (C4d, 2026-08-07). Every command here is one of
# the twelve measured returning bare `None` in the spike verdict record
# (docs/research/spike-verdicts/2026-08-07-powershell-guard-detection-and-
# tokenizer-mechanism.md, Table 1), plus the one that already denied
# (`rm -Recurse -Force <path>`, kept here as a regression pin on the "do not
# duplicate an alias collision" finding) and the object-pipeline blind spot
# (docs/reference/guard-dialect-coverage.md, "Object-pipeline defeats").
# `requires_powershell_grammar` skips these cleanly on a peer/clean-install
# box that lacks tree-sitter-pwsh (C8's dependency, not yet declared) --
# see that marker's own docstring in test_command_tokenizer_length_ceiling.py.
# ---------------------------------------------------------------------------
import importlib.util

from coordinator_core.bash_guards._verdict import collecting, was_silent

_PS_GRAMMAR_PRESENT = all(
    importlib.util.find_spec(name) is not None
    for name in ("tree_sitter", "tree_sitter_pwsh")
)
requires_powershell_grammar = pytest.mark.skipif(
    not _PS_GRAMMAR_PRESENT,
    reason=(
        "PowerShell grammar package not installed; C8 declares it in "
        "pyproject.toml."
    ),
)


def _ps_payload(command, agent_id: str = "deadbeef0123", agent_type=None, session_id: str = "sess1"):
    p = {
        "tool_name": "PowerShell",
        "tool_input": {"command": command},
        "session_id": session_id,
        "cwd": None,
    }
    if agent_id is not None:
        p["agent_id"] = agent_id
    if agent_type is not None:
        p["agent_type"] = agent_type
    return p


def _assert_denies(payload):
    result = _enveloped(guard.check)(payload)
    assert result is not None, "expected a deny verdict, got a bare clean"
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    return result


@requires_powershell_grammar
def test_powershell_remove_item_recurse_force_denies() -> None:
    _assert_denies(
        _ps_payload(
            "Remove-Item -Recurse -Force C:/scratch/target",
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_remove_item_prefix_flags_denies() -> None:
    # Prefix-set matching (finding 2): `-r`/`-fo` are the working PowerShell
    # spellings -- `rm -rf` (clustered) cannot execute in PowerShell at all.
    _assert_denies(
        _ps_payload("Remove-Item -r -fo C:/scratch/target", agent_type="coordinator:executor")
    )


@requires_powershell_grammar
def test_powershell_ri_alias_denies() -> None:
    _assert_denies(
        _ps_payload("ri -Recurse -Force C:/scratch/target", agent_type="coordinator:executor")
    )


@requires_powershell_grammar
def test_powershell_rd_slash_flags_denies() -> None:
    _assert_denies(_ps_payload("rd /s /q C:/scratch/target", agent_type="coordinator:executor"))


@requires_powershell_grammar
def test_powershell_del_slash_flags_denies() -> None:
    _assert_denies(
        _ps_payload("del /f /s /q C:/scratch/target", agent_type="coordinator:executor")
    )


@requires_powershell_grammar
def test_powershell_icacls_denies() -> None:
    _assert_denies(
        _ps_payload(
            "icacls C:/scratch/target /grant Everyone:F /T", agent_type="coordinator:executor"
        )
    )


@requires_powershell_grammar
def test_powershell_backtick_continuation_denies() -> None:
    cmd = "Remove-Item -Recurse -Force `\n  C:/scratch/target"
    _assert_denies(_ps_payload(cmd, agent_type="coordinator:executor"))


@requires_powershell_grammar
def test_powershell_env_path_target_denies() -> None:
    _assert_denies(
        _ps_payload(
            "Remove-Item -Recurse -Force $env:TEMP/scratch-target",
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_semicolon_chain_denies() -> None:
    _assert_denies(
        _ps_payload(
            "Set-Location C:/; Remove-Item -Recurse -Force C:/scratch/target",
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_call_operator_prefix_denies() -> None:
    _assert_denies(
        _ps_payload(
            "& Remove-Item -Recurse -Force C:/scratch/target", agent_type="coordinator:executor"
        )
    )


@requires_powershell_grammar
def test_powershell_call_operator_quoted_verb_denies() -> None:
    _assert_denies(
        _ps_payload(
            "& 'Remove-Item' -Recurse -Force C:/scratch/target",
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_call_operator_double_quoted_verb_denies() -> None:
    _assert_denies(
        _ps_payload(
            '& "Remove-Item" -Recurse -Force C:/scratch/target',
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_call_operator_quoted_icacls_denies() -> None:
    _assert_denies(
        _ps_payload(
            "& 'icacls' C:/scratch/target /grant Everyone:F /T",
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_call_operator_quoted_stop_process_denies() -> None:
    _assert_denies(
        _ps_payload(
            "& 'Stop-Process' -Id 1234 -Force", agent_type="coordinator:executor"
        )
    )


@requires_powershell_grammar
def test_powershell_backtick_inside_verb_denies() -> None:
    # `Rem`ove-Item` -- a backtick before an ordinary character is a no-op
    # escape PowerShell itself resolves to `Remove-Item` at runtime.
    _assert_denies(
        _ps_payload(
            "Rem`ove-Item -Recurse -Force C:/scratch/target",
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_call_operator_parenthesized_quoted_verb_denies() -> None:
    _assert_denies(
        _ps_payload(
            "&('Remove-Item') -Recurse -Force C:/scratch/target",
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_call_operator_get_command_denies() -> None:
    _assert_denies(
        _ps_payload(
            "&(Get-Command Remove-Item) -Recurse -Force C:/scratch/target",
            agent_type="coordinator:executor",
        )
    )


@requires_powershell_grammar
def test_powershell_stop_process_denies() -> None:
    _assert_denies(
        _ps_payload("Stop-Process -Id 1234 -Force", agent_type="coordinator:executor")
    )


@requires_powershell_grammar
def test_powershell_rm_alias_denies_via_existing_dialect_neutral_probe() -> None:
    # `rm` is a real PowerShell alias for Remove-Item. The Bash-leg raw-text
    # `_RM_SURFACE_RE`/`_RM_DENY_RE` probes are never reached for a
    # `tool_name == "PowerShell"` dispatch (the PowerShell leg is a fully
    # separate branch off `check()`), so `rm` is included directly in the
    # PowerShell verb table (`_PS_REMOVE_VERBS`) -- see that constant's own
    # comment for why this is genuinely new coverage, not a duplicate.
    _assert_denies(
        _ps_payload("rm -Recurse -Force C:/scratch/target", agent_type="coordinator:executor")
    )


@requires_powershell_grammar
def test_powershell_object_pipeline_target_records_silent_not_bare_clean() -> None:
    # The structurally-unfixable blind spot (guard-dialect-coverage.md,
    # "Object-pipeline defeats"): the target lives entirely in the object
    # pipeline, never as a token. Verdict may be a genuine allow (None), but
    # the guard must have DECLINED to rule, not silently cleared it.
    payload = _ps_payload(
        "Get-ChildItem C:/scratch | Remove-Item -Force", agent_type="coordinator:executor"
    )
    with collecting() as silences:
        result = _enveloped(guard.check)(payload)
    assert result is None
    assert was_silent("block_subagent_destructive_action", silences), (
        "object-pipeline-fed Remove-Item must record SILENT, not a bare clean"
    )


@requires_powershell_grammar
def test_powershell_benign_command_allows_no_silent() -> None:
    payload = _ps_payload("Get-ChildItem C:/scratch", agent_type="coordinator:executor")
    with collecting() as silences:
        result = _enveloped(guard.check)(payload)
    assert result is None
    assert not was_silent("block_subagent_destructive_action", silences)


def test_powershell_no_agent_id_allows_even_destructive() -> None:
    payload = {
        "tool_name": "PowerShell",
        "tool_input": {"command": "Remove-Item -Recurse -Force C:/scratch/target"},
        "session_id": "sess1",
    }
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# FAIL-OPEN LOG: rotation + synthetic-corpus suppression
# ---------------------------------------------------------------------------


def test_synthetic_corpus_session_id_matched() -> None:
    assert guard._is_synthetic_corpus_session("guard-message-corpus-" + "a" * 32)
    assert guard._is_synthetic_corpus_session("guard-message-corpus-audience-em-" + "b" * 32)
    assert not guard._is_synthetic_corpus_session("sess1")
    assert not guard._is_synthetic_corpus_session("")


def test_log_fail_open_suppresses_synthetic_corpus_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "destructive-guard-fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    guard._log_fail_open(
        "no-agent-id-key",
        {"session_id": "guard-message-corpus-" + "c" * 32, "cwd": "/x"},
        "rm -rf /",
    )
    assert not log_path.exists()


def test_log_fail_open_writes_real_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "destructive-guard-fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    guard._log_fail_open(
        "no-agent-id-key",
        {"session_id": "sess-real-1", "cwd": "/x"},
        "rm -rf /",
    )
    assert log_path.exists()
    text = log_path.read_text(encoding="utf-8")
    assert "sess-real-1" in text
    assert "FAIL-OPEN" in text


def test_rotate_fail_open_log_noop_when_small(tmp_path: Path) -> None:
    log_path = tmp_path / "fail-open.log"
    log_path.write_text("small\n", encoding="utf-8")
    guard._rotate_fail_open_log_if_oversized(log_path)
    assert log_path.read_text(encoding="utf-8") == "small\n"
    assert not log_path.with_name("fail-open.log.1").exists()


def test_rotate_fail_open_log_shifts_generations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "_FAIL_OPEN_LOG_MAX_BYTES", 5)
    log_path = tmp_path / "fail-open.log"
    log_path.write_text("current\n", encoding="utf-8")
    log_path.with_name("fail-open.log.1").write_text("gen1\n", encoding="utf-8")
    log_path.with_name("fail-open.log.2").write_text("gen2\n", encoding="utf-8")
    log_path.with_name("fail-open.log.3").write_text("gen3\n", encoding="utf-8")

    guard._rotate_fail_open_log_if_oversized(log_path)

    assert not log_path.exists()
    assert log_path.with_name("fail-open.log.1").read_text(encoding="utf-8") == "current\n"
    assert log_path.with_name("fail-open.log.2").read_text(encoding="utf-8") == "gen1\n"
    assert log_path.with_name("fail-open.log.3").read_text(encoding="utf-8") == "gen2\n"
    # gen3 was the oldest generation and is dropped, never shifted further
    assert not log_path.with_name("fail-open.log.4").exists()


def test_rotate_fail_open_log_never_raises_on_missing_file(tmp_path: Path) -> None:
    log_path = tmp_path / "does-not-exist.log"
    guard._rotate_fail_open_log_if_oversized(log_path)
    assert not log_path.exists()


def test_log_fail_open_rotates_before_appending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = tmp_path / "fail-open.log"
    monkeypatch.setattr(guard, "_fail_open_log_path", lambda: log_path)
    monkeypatch.setattr(guard, "_FAIL_OPEN_LOG_MAX_BYTES", 10)
    log_path.write_text("x" * 20, encoding="utf-8")

    guard._log_fail_open(
        "no-agent-id-key",
        {"session_id": "sess-rot-1", "cwd": "/x"},
        "rm -rf /",
    )

    assert log_path.with_name("fail-open.log.1").read_text(encoding="utf-8") == "x" * 20
    assert "sess-rot-1" in log_path.read_text(encoding="utf-8")


class TestLegacyPushForceScanIgnoresWrapperOwnFlags:
    """A spawning wrapper's own flags are not git's flags (2026-09-01).

    `_evaluate_git_segment_legacy` gated the push-force check on a free-text
    `\bpush\b` and then scanned the WHOLE segment for `--force`/`-f`/
    `+refspec`. `/usr/bin/time -f "%e" git push` therefore denied as `git
    push --force`: `time` takes `-f FORMAT`, and the push is a plain
    no-argument push.

    The legacy path is where a WRAPPED invocation lands -- every anchored
    caller requires `tokens[0]` to normalize to `git`, so `time`/`env`/`nice`
    heads skip the anchored path entirely and never got the `remaining_text`
    scoping the anchored path's other option gates already have.

    `_seg_forcing_form_scan_text` narrows the scan to the tokens at-and-after
    the `git` token. Both directions asserted -- a deny-guard needs coverage
    on the inputs it must NOT fire on, which is the gap that let this ship.

    Reported by example-retrieval-repo-em, `cross-repo/inbox/2026-09-01-example-retrieval-repo-em-
    push-cadence-cap-below-noop-floor.md`; the reporter found it because it
    made measuring a push the one command they could not run.
    """

    # ---- direction 1: wrapper flags must not fire the force deny ----

    @pytest.mark.parametrize(
        "cmd",
        [
            '/usr/bin/time -f "%e" git ' + "push",
            '/usr/bin/time -f "%e" git ' + "push" + " --dry-run origin HEAD",
            "env -f other.env git " + "push" + " origin main",
            "nice -n 5 git " + "push" + " origin main",
        ],
    )
    def test_wrapper_own_dash_f_does_not_deny(self, cmd) -> None:
        assert guard._evaluate_git_segment_legacy(cmd, False) is None

    # ---- direction 2: a real forcing push still denies, wrapped or not ----

    @pytest.mark.parametrize(
        "cmd",
        [
            "git " + "push" + " origin main --" + "force",
            "git " + "push" + " origin main -f",
            "git " + "push" + " origin +main",
            '/usr/bin/time -f "%e" git ' + "push" + " origin main --" + "force",
            '/usr/bin/time -f "%e" git ' + "push" + " origin main -f",
            "env -f other.env git " + "push" + " origin +main",
        ],
    )
    def test_real_forcing_push_still_denies(self, cmd) -> None:
        assert guard._evaluate_git_segment_legacy(cmd, False) == "git " + "push" + " --" + "force"

    def test_plain_push_still_allowed(self) -> None:
        assert guard._evaluate_git_segment_legacy("git " + "push" + " origin main", False) is None

    def test_force_with_lease_still_allowed(self) -> None:
        cmd = "git " + "push" + " --" + "force" + "-with-lease origin main"
        assert guard._evaluate_git_segment_legacy(cmd, False) is None


class TestV2DockerKillDbClientMatchers:
    """Item 23 / memo D2 (cross-repo/archive/2026-09-23-coordinator-content-repo-em-
    destructive-action-v2-gap-still-open.md): docker destructive verbs,
    kill/pkill of a non-liveness-check shape, and DB-client DROP/TRUNCATE.
    Each class gets a deny test and a read-only-sibling allow test.
    """

    # ---- docker ----

    def test_docker_rm_denies(self) -> None:
        payload = _payload("docker rm mycontainer", agent_type="coordinator:executor")
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "docker rm" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_docker_rmi_denies(self) -> None:
        payload = _payload("docker rmi myimage", agent_type="coordinator:executor")
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_docker_prune_denies(self) -> None:
        payload = _payload("docker container prune -f", agent_type="coordinator:executor")
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_docker_system_prune_denies(self) -> None:
        payload = _payload("docker system prune -a -f", agent_type="coordinator:executor")
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "docker system prune" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_docker_ps_allows(self) -> None:
        payload = _payload("docker ps -a", agent_type="coordinator:executor")
        assert _enveloped(guard.check)(payload) is None

    def test_docker_images_logs_inspect_allow(self) -> None:
        for cmd in ("docker images", "docker logs mycontainer", "docker inspect mycontainer"):
            payload = _payload(cmd, agent_type="coordinator:executor")
            assert _enveloped(guard.check)(payload) is None

    # ---- kill / pkill ----

    def test_kill_real_signal_to_pid_denies(self) -> None:
        payload = _payload("kill 12345", agent_type="coordinator:executor")
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "kill" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_kill_dash_9_denies(self) -> None:
        payload = _payload("kill -9 12345", agent_type="coordinator:executor")
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_pkill_denies(self) -> None:
        payload = _payload("pkill -f some-process", agent_type="coordinator:executor")
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_kill_dash_zero_liveness_check_allows(self) -> None:
        payload = _payload("kill -0 12345", agent_type="coordinator:executor")
        assert _enveloped(guard.check)(payload) is None

    # ---- DB clients ----

    def test_psql_drop_table_denies(self) -> None:
        payload = _payload(
            'psql -c "DROP TABLE users"', agent_type="coordinator:executor"
        )
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "DROP/TRUNCATE" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_mysql_truncate_denies(self) -> None:
        payload = _payload(
            'mysql -e "TRUNCATE TABLE sessions"', agent_type="coordinator:executor"
        )
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_sqlite3_drop_denies(self) -> None:
        payload = _payload(
            'sqlite3 db.sqlite -e "DROP TABLE t"', agent_type="coordinator:executor"
        )
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_psql_select_allows(self) -> None:
        payload = _payload('psql -c "SELECT 1"', agent_type="coordinator:executor")
        assert _enveloped(guard.check)(payload) is None

    def test_db_client_with_no_statement_flag_allows(self) -> None:
        payload = _payload("psql mydb", agent_type="coordinator:executor")
        assert _enveloped(guard.check)(payload) is None


@pytest.mark.parametrize(
    "cmd,allowed",
    [
        ("git archive abc123 | tar -x -C /tmp/scratch/base", True),
        ("git archive --format=tar HEAD -- src", True),
        ("git archive -o /tmp/x.tar HEAD", False),
        ("git archive --output=/tmp/x.tar HEAD", False),
        ("git archive --remote=origin HEAD", False),
        ("git update-index --chmod=+x scripts/run.py", True),
        ("git update-index --chmod=-x a.py b.py", True),
        ("git update-index --chmod=+x", False),
        ("git update-index --assume-unchanged a.py", False),
        ("git update-index --chmod=+x --add a.py", False),
    ],
)
def test_git_archive_to_stdout_and_update_index_chmod(cmd, allowed) -> None:
    result = _enveloped(guard.check)(_payload(cmd, agent_type="coordinator:executor"))
    denied = result is not None and result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert denied is not allowed, (cmd, result)


@pytest.mark.parametrize(
    "cmd",
    [
        "git apply --check scratch/x.patch",
        "git apply --stat scratch/x.patch",
        "git apply --numstat --summary scratch/x.patch",
    ],
)
def test_git_apply_report_only_forms_allow(cmd) -> None:
    assert _enveloped(guard.check)(_payload(cmd, agent_type="coordinator:executor")) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "git apply scratch/x.patch",
        "git apply --stat --apply scratch/x.patch",
        "git apply --check --index scratch/x.patch",
        "git apply --check --3way scratch/x.patch",
        "git apply --check --unsafe-paths scratch/x.patch",
    ],
)
def test_git_apply_writing_forms_deny(cmd) -> None:
    result = _enveloped(guard.check)(_payload(cmd, agent_type="coordinator:executor"))
    assert result is not None
    assert "git apply" in result["hookSpecificOutput"]["permissionDecisionReason"]


_GOOD_PATCH = "diff --git a/pkg/a.py b/pkg/a.py\n--- a/pkg/a.py\n+++ b/pkg/a.py\n@@ -1 +1 @@\n-x\n+y\n"


@pytest.fixture
def apply_repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "scratch").mkdir()
    (tmp_path / "scratch" / "ok.patch").write_text(_GOOD_PATCH, encoding="utf-8")
    (tmp_path / "scratch" / "dotdot.patch").write_text(
        _GOOD_PATCH.replace("a/pkg/a.py", "a/../../evil.py").replace("b/pkg/a.py", "b/../../evil.py"),
        encoding="utf-8",
    )
    (tmp_path / "scratch" / "abs.patch").write_text(
        "--- a//etc/passwd\n+++ b//etc/passwd\n@@ -1 +1 @@\n-x\n+y\n", encoding="utf-8"
    )
    (tmp_path / "scratch" / "garbage.patch").write_text("not a patch\n", encoding="utf-8")
    (tmp_path / "scratch" / "big.patch").write_text(
        _GOOD_PATCH + "#" * (guard._APPLY_PATCH_MAX_BYTES + 1), encoding="utf-8"
    )
    return tmp_path


def _apply_check(repo, cmd):
    payload = _payload(cmd, agent_type="coordinator:executor")
    payload["cwd"] = str(repo)
    return _enveloped(guard.check)(payload)


@pytest.mark.parametrize(
    "cmd",
    [
        "git apply scratch/ok.patch",
        "git apply --whitespace=nowarn -p1 scratch/ok.patch",
        "git apply --check scratch/ok.patch",
        "git apply --stat scratch/ok.patch",
        "git apply --numstat scratch/ok.patch",
        "git apply -p0 --directory=sub scratch/ok.patch",
    ],
)
def test_git_apply_in_repo_patch_allowed(apply_repo, cmd) -> None:
    assert _apply_check(apply_repo, cmd) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "git apply --index scratch/ok.patch",
        "git apply --3way scratch/ok.patch",
        "git apply -3 scratch/ok.patch",
        "git apply --reject scratch/ok.patch",
        "git apply --unsafe-paths scratch/ok.patch",
        "git apply --directory=../outside scratch/ok.patch",
        "git apply --directory=/abs scratch/ok.patch",
        "git apply scratch/dotdot.patch",
        "git apply scratch/abs.patch",
        "git apply scratch/garbage.patch",
        "git apply scratch/missing.patch",
        "git apply ../outside.patch",
        "git apply -",
        "git apply",
        "git -C /elsewhere apply scratch/ok.patch",
        "cp /tmp/evil.patch scratch/ok.patch && git apply scratch/ok.patch",
        "echo x; git apply scratch/ok.patch",
        "git apply scratch/big.patch",
    ],
)
def test_git_apply_excluded_forms_deny(apply_repo, cmd) -> None:
    result = _apply_check(apply_repo, cmd)
    assert result is not None
    assert "git apply" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_git_apply_does_not_open_merge(apply_repo) -> None:
    result = _apply_check(apply_repo, "git merge feature")
    assert result is not None and result["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---- process-kill by explicit PID owned by the calling agent ----

_EXEC = "coordinator:executor"


@pytest.fixture(autouse=True)
def _ledger_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the guard's ledger append out of the real settings home."""
    from coordinator_core.bash_guards import agent_process_ownership as apo

    monkeypatch.setattr(apo, "settings_home", lambda: tmp_path / "settings-home")


@pytest.fixture
def tree_pids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ownership fake: agent `deadbeef0123` owns 4242 and 4243; `sibling` owns 5555."""
    from coordinator_core.bash_guards import agent_process_ownership as apo

    owned = {("deadbeef0123", 4242), ("deadbeef0123", 4243), ("sibling", 5555)}
    monkeypatch.setattr(
        apo, "pid_owned_by_agent", lambda pid, agent_id, session_id: (agent_id, pid) in owned
    )


@pytest.mark.parametrize(
    "cmd",
    ["kill 4242", "kill -9 4242", "kill -TERM 4242 4243", "kill -s KILL 4242", "kill -- 4242"],
)
def test_own_descendant_kill_allows(tree_pids, cmd) -> None:
    assert _enveloped(guard.check)(_payload(cmd, agent_type=_EXEC)) is None


@pytest.mark.parametrize("cmd", ["kill 5555", "kill -9 4242 5555", "kill 1", "kill 77777"])
def test_sibling_em_and_foreign_pid_kill_denies(tree_pids, cmd) -> None:
    _assert_denies(_payload(cmd, agent_type=_EXEC))


def test_reused_pid_start_time_mismatch_kill_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards import agent_process_ownership as apo

    class _Proc:
        def __init__(self, pid) -> None:
            self.pid = pid

        def create_time(self):
            return 500.0

        def cmdline(self) -> list[str]:
            return ["python", "scratch/x/rescore.py"]

        def parent(self) -> None:
            return None

    class _Ps:
        Process = _Proc

        @staticmethod
        def process_iter(*a, **k):
            return iter([_Proc(100)])

    monkeypatch.setattr(apo, "_psutil", lambda: _Ps)
    apo.record_agent_command("sess1", "deadbeef0123", "python scratch/x/rescore.py")
    out = _enveloped(guard.check)(_payload("kill 4242", agent_type=_EXEC))
    assert out is not None and out["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("cmd", ["pkill -f rescore.py", "killall python", "pkill 4242"])
def test_pkill_killall_deny_naming_kill_pid(tree_pids, cmd) -> None:
    out = _enveloped(guard.check)(_payload(cmd, agent_type=_EXEC))
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "kill <pid>" in reason


def test_benign_launch_command_is_ledgered_before_layer1_exit() -> None:
    from coordinator_core.bash_guards import agent_process_ownership as apo

    assert _enveloped(guard.check)(_payload("python scratch/x/rescore.py &")) is None
    rows = apo._read_rows("sess1", "deadbeef0123")
    assert [r["cmd"] for r in rows] == ["python scratch/x/rescore.py &"]


def test_main_thread_payload_is_not_ledgered() -> None:
    from coordinator_core.bash_guards import agent_process_ownership as apo

    assert _enveloped(guard.check)(_payload("echo hi", agent_id=None)) is None
    assert not apo.ledger_path("sess1").exists()


def test_own_descendant_kill_through_dispatch(tree_pids) -> None:
    import json

    from coordinator_core.bash_guards import dispatch

    allowed = dispatch.evaluate_payload_json(
        json.dumps(_payload("kill 4242", agent_type=_EXEC))
    )
    denied = dispatch.evaluate_payload_json(
        json.dumps(_payload("kill 5555", agent_type=_EXEC))
    )
    assert "block_subagent_destructive_action" not in json.dumps(allowed or {})
    assert '"permissionDecision": "deny"' in json.dumps(denied or {})
    verdict = _enveloped(guard.check)(_payload("kill 5555", agent_type=_EXEC))
    assert verdict["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize(
    "cmd",
    [
        "kill 9999",
        "kill -9 4242 9999",
        "kill -9 -1",
        "kill 0",
        "kill $!",
        "kill %1",
        "kill -9 $(pgrep node)",
        "pkill -f node",
        "pkill 4242",
        "kill",
    ],
)
def test_kill_outside_tree_or_unprovable_denies(tree_pids, cmd) -> None:
    _assert_denies(_payload(cmd, agent_type=_EXEC))


@requires_powershell_grammar
@pytest.mark.parametrize(
    "cmd",
    [
        "Stop-Process -Id 4242",
        "Stop-Process -Id 4242 -Force",
        "Stop-Process -Id 4242,4243 -Force -ErrorAction SilentlyContinue",
        "Stop-Process -Id:4242",
    ],
)
def test_powershell_stop_process_of_session_tree_pid_allows(tree_pids, cmd) -> None:
    assert _enveloped(guard.check)(_ps_payload(cmd, agent_type=_EXEC)) is None


@requires_powershell_grammar
@pytest.mark.parametrize(
    "cmd",
    [
        "Stop-Process -Id 9999",
        "Stop-Process -Id 4242,9999",
        "Stop-Process -Name node",
        "Stop-Process -Name node -Id 4242",
        "Stop-Process -Id $p.Id",
        "Stop-Process 4242",
        "Get-Process node | Stop-Process -Id 4242",
        "Stop-Process -Id 4242 -InputObject $x",
    ],
)
def test_powershell_stop_process_outside_tree_or_unprovable_denies(tree_pids, cmd) -> None:
    _assert_denies(_ps_payload(cmd, agent_type=_EXEC))


def test_kill_deny_message_names_kill_pid_alternative(tree_pids) -> None:
    out = _enveloped(guard.check)(_payload("kill -9 9999", agent_type=_EXEC))
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "kill <pid>" in reason
    assert "permission laundering" not in reason and "memo D2" not in reason


@requires_powershell_grammar
def test_stop_process_deny_message_names_kill_pid_alternative(tree_pids) -> None:
    out = _enveloped(guard.check)(_ps_payload("Stop-Process -Id 9999", agent_type=_EXEC))
    reason = out["hookSpecificOutput"]["permissionDecisionReason"]
    assert "Stop-Process -Id <pid>" in reason


@pytest.fixture
def scratch_tree(tmp_path: Path) -> tuple[Path, Path]:
    main = tmp_path / "repo"
    (main / ".git").mkdir(parents=True)
    (main / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    clone = main / "scratch" / "merge-clone"
    (clone / ".git").mkdir(parents=True)
    (clone / ".git" / "HEAD").write_text("ref: refs/heads/scratch-merge\n", encoding="utf-8")
    return main, clone


def _at(command, cwd):
    p = _payload(command, agent_type="coordinator:executor")
    p["cwd"] = str(cwd)
    return p


def test_subagent_may_clone_into_the_repos_scratch(scratch_tree) -> None:
    main, _clone = scratch_tree
    assert _enveloped(guard.check)(_at("git clone https://github.com/o/r.git scratch/merge-r", main)) is None
    assert _enveloped(guard.check)(_at(f"git clone --depth 50 -b main {_URL}", main / "scratch")) is None
    assert _enveloped(guard.check)(_at("git clone --depth 50 -b main /x/r.git", main / "scratch")) is not None


_URL ="https://github.com/o/r.git"


def _clone_spellings(main):
    abs_fwd = (main / "scratch" / "x").as_posix()
    abs_bs = str(main / "scratch" / "x").replace("/", "\\")
    abs_mixed = main.as_posix() + "\\scratch\\x"
    return {
        "relative-forward": "scratch/x",
        "relative-dot": "./scratch/x",
        "relative-backslash": "scratch\\x",
        "relative-dot-backslash": ".\\scratch\\x",
        "relative-mixed": "scratch\\sub/x",
        "absolute-forward": abs_fwd,
        "absolute-backslash-quoted": f'"{abs_bs}"',
        "absolute-backslash-unquoted": abs_bs,
        "absolute-mixed": abs_mixed,
        "absolute-mixed-forward-tail": str(main).replace("/", "\\") + "\\scratch/x",
    }


@pytest.mark.parametrize(
    "spelling",
    [
        "relative-forward",
        "relative-dot",
        "relative-backslash",
        "relative-dot-backslash",
        "relative-mixed",
        "absolute-forward",
        "absolute-backslash-quoted",
        "absolute-backslash-unquoted",
        "absolute-mixed",
        "absolute-mixed-forward-tail",
    ],
)
def test_subagent_clone_into_scratch_allowed_for_every_spelling(scratch_tree, spelling) -> None:
    main, _clone = scratch_tree
    dest = _clone_spellings(main)[spelling]
    assert _enveloped(guard.check)(_at(f"git clone {_URL} {dest}", main)) is None


@pytest.mark.parametrize(
    "url",
    [_URL, "https://github.com/o/r", "https://github.com/o/r/", "git@github.com:o/r.git"],
)
def test_subagent_clone_implicit_trailing_name_from_scratch_cwd_allowed(scratch_tree, url) -> None:
    main, _clone = scratch_tree
    assert _enveloped(guard.check)(_at(f"git clone {url}", main / "scratch")) is None


def _occupy(cwd, dest) -> None:
    """Make `dest` (resolved against `cwd`) a non-empty directory so the clone has something to overwrite."""
    d = Path(os.path.normpath(cwd / dest.replace("\\", "/")))
    d.mkdir(parents=True, exist_ok=True)
    (d / "keep").write_text("x")


@pytest.mark.parametrize(
    "dest",
    [
        "elsewhere",
        "..\\r",
        "scratch\\..\\x",
        "scratch/../x",
        "scratchy/x",
        "scratchy\\x",
        "scratch",
        "../scratch/x",
    ],
)
def test_subagent_clone_outside_scratch_allowed_for_every_spelling(scratch_tree, dest) -> None:
    main, _clone = scratch_tree
    _occupy(main, dest)
    assert _enveloped(guard.check)(_at(f"git clone {_URL} {dest}", main)) is None


def test_subagent_clone_with_a_trailing_unquoted_backslash_stays_denied(scratch_tree) -> None:
    """A dangling backslash is a line continuation the command parser refuses, whatever the verb."""
    main, _clone = scratch_tree
    assert _enveloped(guard.check)(_at(f"git clone {_URL} scratch\\", main)) is not None


def test_subagent_clone_decoy_segment_cannot_lend_its_backslashes(scratch_tree) -> None:
    main, _clone = scratch_tree
    _occupy(main, "scratchx")
    assert _enveloped(guard.check)(_at(f"git clone {_URL} scratchx; echo {_URL} scratch\\x", main)) is None


def test_subagent_clone_absolute_outside_scratch_allowed(scratch_tree) -> None:
    main, _clone = scratch_tree
    sibling_fwd = (main.parent / "repo2" / "scratch" / "x").as_posix()
    sibling_bs = sibling_fwd.replace("/", "\\")
    scratchy = (main / "scratchy" / "x").as_posix()
    for dest in (sibling_fwd, f'"{sibling_bs}"', scratchy, scratchy.replace("/", "\\")):
        _occupy(main, dest.strip('"'))
        assert _enveloped(guard.check)(_at(f"git clone {_URL} {dest}", main)) is None


def test_subagent_clone_outside_scratch_allowed_but_a_hook_vector_is_denied(scratch_tree) -> None:
    main, _clone = scratch_tree
    _occupy(main, "elsewhere")
    _occupy(main / "scratch", "../../r")
    assert _enveloped(guard.check)(_at("git clone https://github.com/o/r.git elsewhere", main)) is None
    assert _enveloped(guard.check)(_at("git clone https://github.com/o/r.git ../../r", main / "scratch")) is None
    assert _enveloped(guard.check)(_at("git clone --template=/t https://h/o/r.git scratch/x", main)) is not None


def test_subagent_may_merge_inside_a_scratch_clone_only(scratch_tree) -> None:
    """A scratch clone earns no merge licence: a merge is judged by the branch checked out where it
    lands. The clone sits on a side branch, the session's repo on main."""
    main, clone = scratch_tree
    head = clone / ".git" / "HEAD"
    other = main.parent / "other"
    (other / ".git").mkdir(parents=True)
    assert _enveloped(guard.check)(_at(f"git -C {other.as_posix()} merge --no-ff origin/feature", main)) is None
    head.write_text("ref: refs/heads/work/x\n", encoding="utf-8")
    assert _enveloped(guard.check)(_at("git merge --no-ff origin/feature", clone)) is None
    head.write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert _enveloped(guard.check)(_at("git merge --no-ff origin/feature", clone)) is not None
    assert _enveloped(guard.check)(_at("git merge --no-ff origin/feature", main)) is not None
    assert _enveloped(guard.check)(_at(f"git -C {main} merge --no-ff origin/feature", clone)) is not None
    assert _enveloped(guard.check)(_at(f"cd {main} && git merge --no-ff origin/feature", clone)) is not None



def test_posix_argv0_path_with_a_slash_git_word_in_its_quoted_json_operand_allows() -> None:
    # DoE report 2026-10-16: the Windows spaced-argv0 normaliser read
    # `/Users/x/bin/coordinator-invoke op '{..."grep/git grep"...}'` as ONE path ending in `/git`,
    # quoted it, broke the command's quoting, and the raw-text fallback split on a `;` in the JSON.
    cmd = (
        "cd /work/doe; /Users/x/.coordinator-claude-settings/bin/coordinator-invoke plan.readiness_verdict "
        """'{"rows":[{"evidence":"file absent; plan C8 names it"},{"evidence":"grep/git grep; ok"},"""
        """{"evidence":"git rev-parse --verify / cat-file all ok"}]}'"""
    )
    assert guard._tokenize_full_command(guard._normalize_windows_argv0_head_path_with_spaces(cmd)) is not None
    result = _enveloped(guard.check)(_payload(cmd))
    assert result is None or result["hookSpecificOutput"]["permissionDecision"] != "deny"


def test_windows_spaced_git_path_is_still_normalised_to_one_token() -> None:
    cmd = r"C:\Program Files\Git\bin\git.exe push --force origin main"
    assert guard._normalize_windows_argv0_head_path_with_spaces(cmd).startswith("'C:/Program Files/Git/bin/git.exe'")


_COMMIT_V2_ROUTE = (
    '"${COORDINATOR_SETTINGS_HOME:-$HOME/.coordinator-claude-settings}/bin/coordinator-invoke" '
    "ceremony.commit_v2 --repo E:/example-retrieval-repo "
    '\'{"paths":["a.py"],"skip_missing":true,"gone_tracked_as_deleted":true,"message":"wave 1"}\''
)


@pytest.mark.parametrize(
    "command",
    [
        _COMMIT_V2_ROUTE,
        "git diff-index --quiet HEAD -- a.py ; " + _COMMIT_V2_ROUTE,
        "git diff-files --quiet -- a.py && " + _COMMIT_V2_ROUTE,
        "git diff-tree --no-commit-id --name-only -r HEAD && " + _COMMIT_V2_ROUTE,
        "git show-ref --head && " + _COMMIT_V2_ROUTE,
    ],
)
def test_commit_agent_sanctioned_route_and_readonly_plumbing_allow(command) -> None:
    payload = _payload(command, agent_type="coordinator:git-commit-agent")
    result = _enveloped(guard.check)(payload)
    assert result is None or result["hookSpecificOutput"]["permissionDecision"] != "deny"


@pytest.mark.parametrize(
    "command",
    [
        "git reset --hard HEAD~1 ; " + _COMMIT_V2_ROUTE,
        "git diff-index --output=/tmp/x HEAD",
        "git update-index --refresh ; " + _COMMIT_V2_ROUTE,
        "rm -rf build && " + _COMMIT_V2_ROUTE,
    ],
)
def test_commit_agent_destructive_neighbours_still_deny(command) -> None:
    payload = _payload(command, agent_type="coordinator:git-commit-agent")
    result = _enveloped(guard.check)(payload)
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- declared-pathspec revert admission (`git checkout -- <file>` / `git restore <file>`) ---

_REV_RUN = "warp-2026-10-25-demo-20261025T000000-abcdef"
_REV_ROW = "C4"
_REV_SESSION = "sess-emitter"
_REV_MARK = f"COORDINATOR_DISPATCH_ROW={_REV_RUN}/{_REV_ROW}"
_REV_DECLARED = "pkg/a.py"


@pytest.fixture
def revert_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import json

    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT

    monkeypatch.setattr(guard, "_DECLARED_DELETE_CHANNEL_LIVE", True)
    (tmp_path / ".git").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("x", encoding="utf-8")
    (tmp_path / "pkg" / "b.py").write_text("y", encoding="utf-8")
    rec = tmp_path / RECORD_DIR_ROOT / _REV_RUN
    rec.mkdir(parents=True)
    manifest = {
        "run_dir": str(rec),
        "rows": [
            {"id": _REV_ROW, "agent_type": "x", "model": "m", "brief_path": "b.md",
             "writes": [_REV_DECLARED], "wave": 0}
        ],
        "review_declared_paths": [],
        "marker_path": "m",
    }
    (rec / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    run_dir = tmp_path / RUN_DIR_ROOT
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f"{_REV_RUN}.workflow.mjs.emitted.json").write_text(
        json.dumps({"session_id": _REV_SESSION}), encoding="utf-8"
    )
    return tmp_path


def _revert_check(repo, command, session=_REV_SESSION):
    payload = _payload(command, agent_type="coordinator:executor", session_id=session)
    payload["cwd"] = str(repo)
    return _enveloped(guard.check)(payload)


@pytest.mark.parametrize(
    "tail",
    [
        f"git checkout -- {_REV_DECLARED}",
        f"git restore {_REV_DECLARED}",
        f"git restore -- {_REV_DECLARED}",
    ],
)
def test_declared_pathspec_revert_admitted(revert_repo, tail) -> None:
    assert _revert_check(revert_repo, f"{_REV_MARK} {tail}") is None


@pytest.mark.parametrize(
    "command",
    [
        f"{_REV_MARK} git checkout -- pkg/b.py",
        f"{_REV_MARK} git checkout -- {_REV_DECLARED} pkg/b.py",
        f"{_REV_MARK} git restore pkg/b.py",
        f"{_REV_MARK} git checkout -f -- {_REV_DECLARED}",
        f"{_REV_MARK} git checkout -- .",
        f"{_REV_MARK} git checkout -- pkg",
        f"{_REV_MARK} git checkout HEAD~1 -- {_REV_DECLARED}",
        f"{_REV_MARK} git restore --source=HEAD~1 {_REV_DECLARED}",
        f"{_REV_MARK} git restore .",
        f"{_REV_MARK} git -C pkg checkout -- a.py",
        f"cd pkg && {_REV_MARK} git checkout -- a.py",
        f"git checkout -- {_REV_DECLARED}",
        f"git restore {_REV_DECLARED}",
        f"COORDINATOR_DISPATCH_ROW={_REV_RUN}/NOPE git checkout -- {_REV_DECLARED}",
        f"export {_REV_MARK}; git checkout -- {_REV_DECLARED}",
    ],
)
def test_undeclared_or_marker_less_revert_stays_denied(revert_repo, command) -> None:
    result = _revert_check(revert_repo, command)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_revert_foreign_session_stays_denied(revert_repo) -> None:
    assert _revert_check(revert_repo, f"{_REV_MARK} git checkout -- {_REV_DECLARED}", session="sess-other") is not None


def test_declared_path_carrying_a_peer_hunk_stays_denied(revert_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import live_write_guard

    monkeypatch.setattr(live_write_guard, "check_live_write", lambda *a, **k: "drops 1 unlanded hunk(s) held by peer")
    assert _revert_check(revert_repo, f"{_REV_MARK} git checkout -- {_REV_DECLARED}") is not None


def test_declared_path_with_unreadable_head_stays_denied(revert_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import live_write_guard

    monkeypatch.setattr(live_write_guard, "_head_lines", lambda *a, **k: None)
    assert _revert_check(revert_repo, f"{_REV_MARK} git checkout -- {_REV_DECLARED}") is not None


def test_revert_check_receives_the_marker_run_and_head_bytes(revert_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.ops.dispatch_emit import live_write_guard

    seen = {}

    def fake(root, run_id, path, new_bytes) -> None:
        seen.update(run_id=run_id, path=path, new_bytes=new_bytes)

    monkeypatch.setattr(live_write_guard, "check_live_write", fake)
    monkeypatch.setattr(live_write_guard, "_head_lines", lambda *a, **k: [b"h1\n", b"h2\n"])
    assert _revert_check(revert_repo, f"{_REV_MARK} git checkout -- {_REV_DECLARED}") is None
    assert seen == {"run_id": _REV_RUN, "path": _REV_DECLARED, "new_bytes": b"h1\nh2\n"}


def test_revert_dormant_channel_stays_denied(revert_repo, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "_DECLARED_DELETE_CHANNEL_LIVE", False)
    assert _revert_check(revert_repo, f"{_REV_MARK} git checkout -- {_REV_DECLARED}") is not None


def test_markerless_revert_deny_text_does_not_advertise_the_marker(revert_repo) -> None:
    result = _revert_check(revert_repo, f"git checkout -- {_REV_DECLARED}")
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "COORDINATOR_DISPATCH_ROW" not in reason


def test_em_payload_revert_unaffected(revert_repo) -> None:
    payload = _payload(f"git checkout -- {_REV_DECLARED}", agent_id=None)
    payload["cwd"] = str(revert_repo)
    assert _enveloped(guard.check)(payload) is None


# --- git-commit-agent: `git -C <repo> commit -- <pathspec>` ---


@pytest.fixture
def commit_target_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "target"
    (repo / ".git").mkdir(parents=True)
    other = tmp_path / "cwd"
    other.mkdir()
    return repo, other


def _commit_verdict(command, repo_cwd, agent_type):
    payload = _payload(command, agent_type=agent_type)
    payload["cwd"] = str(repo_cwd)
    result = _enveloped(guard.check)(payload)
    return None if result is None else result["hookSpecificOutput"]["permissionDecision"]


@pytest.mark.parametrize(
    "tail",
    ['commit -m "wave 1" -- a.py b.py', "commit -m x --only -- a.py"],
)
def test_commit_agent_git_dash_c_commit_with_pathspec_allows(commit_target_repo, tail) -> None:
    repo, cwd = commit_target_repo
    cmd = f'git -C "{repo.as_posix()}" {tail}'
    assert _commit_verdict(cmd, cwd, "coordinator:git-commit-agent") != "deny"


@pytest.mark.parametrize(
    "tail",
    ['commit -m "wave 1"', 'commit -a -m x -- a.py', 'commit --all -m x -- a.py', "commit -m x --", "commit --amend -m x -- a.py"],
)
def test_commit_agent_git_dash_c_commit_without_pathspec_or_sweeping_still_denies(commit_target_repo, tail) -> None:
    repo, cwd = commit_target_repo
    cmd = f'git -C "{repo.as_posix()}" {tail}'
    assert _commit_verdict(cmd, cwd, "coordinator:git-commit-agent") == "deny"


def test_other_agent_git_dash_c_commit_with_pathspec_still_denies(commit_target_repo) -> None:
    repo, cwd = commit_target_repo
    cmd = f'git -C "{repo.as_posix()}" commit -m x -- a.py'
    assert _commit_verdict(cmd, cwd, "coordinator:executor") == "deny"


@pytest.mark.parametrize(
    "tail",
    ["reset --hard HEAD~1", "clean -fd", "push --force origin main", "branch -D feat", "add -A", "add ."],
)
def test_commit_agent_destructive_dash_c_verbs_still_deny(commit_target_repo, tail) -> None:
    repo, cwd = commit_target_repo
    cmd = f'git -C "{repo.as_posix()}" {tail}'
    assert _commit_verdict(cmd, cwd, "coordinator:git-commit-agent") == "deny"


# ---- private-index plumbing (GIT_INDEX_FILE commit route) ----

_PRIVATE_COMMIT_LINE = (
    "export GIT_INDEX_FILE=scratch/idx-abc987 && git read-tree HEAD && "
    "git apply --cached scratch/x.patch && git write-tree && "
    "git commit-tree abc123 -p HEAD -m msg && "
    "git update-ref refs/heads/work/x deadbeef cafef00d"
)


def _denied(cmd):
    result = _enveloped(guard.check)(_payload(cmd, agent_type="coordinator:executor"))
    return result is not None and result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_private_index_commit_sequence_passes() -> None:
    assert not _denied(_PRIVATE_COMMIT_LINE)


@pytest.mark.parametrize(
    "cmd",
    [
        "git read-tree HEAD",
        "git write-tree",
        "git commit-tree abc123 -p HEAD -m msg",
        "git hash-object -w scratch/f.txt",
        "git update-ref refs/heads/x new old",
        "git update-ref -m why refs/heads/x new old",
        "GIT_INDEX_FILE=scratch/i git update-index --add --cacheinfo 100644,abc,f.txt",
        "export GIT_INDEX_FILE=scratch/i && git update-index --refresh",
        "export GIT_INDEX_FILE=scratch/i && git apply --cached scratch/x.patch",
        "export GIT_INDEX_FILE=$PWD/.git/idx-4aa53f && git read-tree HEAD && git update-index --cacheinfo 100644,abc,f.py",
        'export GIT_INDEX_FILE="$PWD/.git/idx-4aa53f" && git apply --cached scratch/x.patch',
        "export GIT_INDEX_FILE=${PWD}/.git/idx-4aa53f && git update-index --add --cacheinfo 100644,abc,f.py",
        "git apply --cached scratch/x.patch",
        "export GIT_INDEX_FILE=.git/index && git apply --cached scratch/x.patch",
        "export GIT_INDEX_FILE=$IDX && git apply --cached scratch/x.patch",
        "export GIT_INDEX_FILE=$PWD && git apply --cached scratch/x.patch",
        "git apply --cached scratch/x.patch && export GIT_INDEX_FILE=scratch/i",
    ],
)
def test_plumbing_verb_passes_for_subagent(cmd) -> None:
    assert not _denied(cmd)


@pytest.mark.parametrize(
    "cmd",
    [
        "git update-ref refs/heads/x new",
        "git update-ref -d refs/heads/x",
        "git update-ref --stdin",
        "git read-tree -u HEAD",
        "git read-tree --reset HEAD",
        "git read-tree -um HEAD",
        "git update-ref -- refs/heads/x new",
        "git send-email x.patch",
        "git update-index --add f.txt",
        "export GIT_INDEX_FILE=$PWD/.git/index && git update-index --cacheinfo 100644,abc,f.py",
        "export GIT_INDEX_FILE=$PWD/.git/idx-a && git reset --hard HEAD~1",
        "export GIT_INDEX_FILE=scratch/i && git apply --index scratch/x.patch",
        "export GIT_INDEX_FILE=scratch/i && git push --force origin main",
        "export GIT_INDEX_FILE=scratch/i && git reset --hard HEAD~1",
    ],
)
def test_plumbing_unguarded_or_destructive_forms_still_deny(cmd) -> None:
    assert _denied(cmd)


@pytest.mark.parametrize(
    "seg,allowed",
    [
        ("git read-tree HEAD", True),
        ("git write-tree", True),
        ("git commit-tree abc -p HEAD -m msg", True),
        ("git hash-object -w f", True),
        ("git update-ref refs/heads/x new old", True),
        ("git update-ref refs/heads/x new", False),
        ("git update-ref -d refs/heads/x", False),
        ("git read-tree -u HEAD", False),
        ("export GIT_INDEX_FILE=scratch/i && git apply --cached p", True),
        ("git apply --cached p", False),
        ("git gc --prune=now", False),
        ("git frobnicate", True),
    ],
)
def test_legacy_classifier_agrees_on_plumbing(seg, allowed) -> None:
    assert (guard._evaluate_git_segment_legacy(seg) is None) is allowed


def _rm_verdict(command):
    result = _enveloped(guard.check)(_payload(command, agent_type="coordinator:executor"))
    return "deny" if result is not None else "allow"


@pytest.mark.parametrize(
    "command",
    [
        'rg "rm -rf" coordinator_core',
        "rg 'rm -f' coordinator_core",
        "git grep -n 'rm -f' -- docs",
        'grep -rn "rm --recursive" docs',
        'echo "do not rm -rf here"',
        'git grep -n "rm -rf" -- docs && echo done',
    ],
)
def test_rm_text_inside_a_quoted_operand_allows(command) -> None:
    assert _rm_verdict(command) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf build/out",
        "ls && rm -rf build/out",
        "ls; rm -rf build/out",
        "ls | rm -rf build/out",
        'bash -c "rm -rf build/out"',
        "sh -c 'rm -rf build/out'",
        "echo $(rm -rf build/out)",
        'echo "$(rm -rf build/out)"',
        'echo "`rm -rf build/out`"',
        "ls | xargs rm -rf",
        "env rm -rf build/out",
        '"rm" -rf build/out',
        'rg "rm -rf" docs; rm -rf build/out',
        'rg "x" docs && rm -rf build/out',
    ],
)
def test_rm_in_command_position_still_denies(command) -> None:
    assert _rm_verdict(command) == "deny"


def test_op_relay_rm_f_defer_params_tail_is_classified_by_target() -> None:
    relay = "coordinator-invoke dispatch.run --params-file {p} && rm -f {p}"
    assert _rm_verdict(relay.format(p="build/out/defer-params.json")) == "deny"
    assert _rm_verdict(relay.format(p=".pytest_cache/defer-params.json")) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "rm .git/idx-a1b2c3",
        "rm -f .git/idx-a1b2c3",
        "rm -f -- .git/idx-a1b2c3 .git/idx-d4e5",
        "rm -f E:/repo/.git/idx-a1b2c3",
    ],
)
def test_rm_of_private_temp_index_is_allowed(command) -> None:
    assert _rm_verdict(command) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "rm -f .git/index",
        "rm -f .git/idx-",
        "rm -f .git/idx-*",
        "rm -f .git/HEAD",
        "rm -rf .git",
        "rm -f .git/idx-a1b2c3 .git/index",
        "rm -f .git/sub/idx-a1b2c3",
        "rm -f src/idx-a1b2c3",
        "rm -f .git/../idx-a1b2c3",
        "rm -f .git/idx-a1b2c3; rm -f .git/index",
    ],
)
def test_rm_of_other_git_paths_stays_denied(command) -> None:
    assert _rm_verdict(command) == "deny"


# ---- git clean: a subagent is denied every form but a dry run ----

_CLEAN_DENIED = ["git clean -f untracked.txt", "git clean -fd", "git clean -fdx", "git clean -xdf", "git clean --force",
                 "git clean -d", "git -C . clean -f untracked.txt"]
_CLEAN_DRY = ["git clean -n", "git clean -nd", "git clean -fdn", "git clean --dry-run", "git clean -f --dry-run"]


def _clean_verdict(command, **kwargs) -> str:
    result = _enveloped(guard.check)(_payload(command, **kwargs))
    return "deny" if result is not None and result["hookSpecificOutput"]["permissionDecision"] == "deny" else "allow"


@pytest.mark.parametrize("command", _CLEAN_DENIED)
def test_subagent_git_clean_non_dry_run_denies(command) -> None:
    assert _clean_verdict(command, agent_type="coordinator:executor") == "deny"


@pytest.mark.parametrize("command", _CLEAN_DRY)
def test_subagent_git_clean_dry_run_allows(command) -> None:
    assert _clean_verdict(command, agent_type="coordinator:executor") == "allow"


@pytest.mark.parametrize("command", _CLEAN_DENIED)
def test_em_git_clean_is_untouched(command) -> None:
    assert _clean_verdict(command, agent_id=None) == "allow"


def test_legacy_free_text_clean_word_without_force_still_allows() -> None:
    assert guard._clean_destroys('commit -m "clean up docs"', anchored=False) is False
    assert guard._clean_destroys("clean -f x", anchored=False) is True
    assert guard._clean_destroys("clean -fn x", anchored=False) is False


def test_dry_run_flag_after_pathspec_separator_is_a_path_not_a_dry_run() -> None:
    assert guard._clean_destroys("-f -- -n", anchored=True) is True
    assert guard._clean_destroys("-n -- x", anchored=True) is False


_HOST_CLEAN = ("git clean -f untracked.txt", "git clean -fd", "git clean -fdx")


# --- read-only git beside a test command is never denied; a destructive segment still is ---

_PYTEST = "python -m pytest coordinator_core/x/tests/test_y.py -q"
_REPO = "D:/agent-klabauter"


def _compound_verdict(command: str, agent_type: str = "coordinator:executor") -> str:
    result = _enveloped(guard.check)(_payload(command, agent_type=agent_type))
    return "deny" if result is not None and result["hookSpecificOutput"]["permissionDecision"] == "deny" else "allow"


@pytest.mark.parametrize("agent_type", ["coordinator:executor", "coordinator:test-runner"])
@pytest.mark.parametrize("operator", [";", "&&"])
@pytest.mark.parametrize(
    "git_segment",
    [
        f"git -C {_REPO} status",
        f"git -C {_REPO} status --short",
        f"git -C {_REPO} --no-optional-locks status --porcelain",
        f"git -C {_REPO} config --get user.name",
        f"git -C {_REPO} symbolic-ref HEAD",
        f"git -C {_REPO} symbolic-ref --short -q HEAD",
        f"git -C {_REPO} submodule status",
        f"git -C {_REPO} sparse-checkout list",
        f"git -C {_REPO} bisect log",
    ],
)
def test_read_only_git_segment_beside_pytest_allows(git_segment, operator, agent_type) -> None:
    assert _compound_verdict(f"{_PYTEST} {operator} {git_segment}", agent_type) == "allow"
    assert _compound_verdict(f"{git_segment} {operator} {_PYTEST}", agent_type) == "allow"


@pytest.mark.parametrize("operator", [";", "&&"])
@pytest.mark.parametrize(
    "git_segment",
    [
        f"git -C {_REPO} reset --hard",
        f"git -C {_REPO} push --force origin main",
        f"git -C {_REPO} stash",
        f"git -C {_REPO} checkout -- a.py",
        f"git -C {_REPO} config user.name evil",
        f"git -C {_REPO} symbolic-ref HEAD refs/heads/other",
        f"git -C {_REPO} symbolic-ref -d HEAD",
        f"git -C {_REPO} symbolic-ref --delete HEAD",
        f"git -C {_REPO} submodule update --init",
        f"git -C {_REPO} sparse-checkout set a",
        f"git -C {_REPO} bisect reset",
        f"git -C {_REPO} gc",
    ],
)
def test_destructive_git_segment_beside_pytest_still_denies(git_segment, operator) -> None:
    assert _compound_verdict(f"{_PYTEST} {operator} {git_segment}") == "deny"
    assert _compound_verdict(f"{git_segment} {operator} {_PYTEST}") == "deny"


# --- a scratchpad fixture repo: `config --get` reads, a config write beyond the identity keys still denies ---


@pytest.fixture
def _scratchpad_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    import tempfile

    temp = tmp_path / "tmp"
    pad = temp / "claude" / "proj" / "sess-cfg" / "scratchpad"
    fixture = pad / "fixture"
    (fixture / ".git").mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    for var in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.setenv(var, str(temp))
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    return fixture, repo


def _in_scratchpad_session(command: str, cwd: Path):
    payload = _payload(command.replace("\\", "/"), agent_type="coordinator:executor", session_id="sess-cfg")
    payload["cwd"] = str(cwd)
    return guard.check(payload)


def test_config_get_in_a_scratchpad_repo_allows_and_a_non_identity_write_still_denies(_scratchpad_fixture) -> None:
    fixture, repo = _scratchpad_fixture
    assert _in_scratchpad_session(f"git -C {fixture} config --get core.hooksPath", repo) is None
    assert _in_scratchpad_session(f"git -C {fixture} config --get user.name", repo) is None
    assert _in_scratchpad_session(f"git -C {fixture} config core.hooksPath evil", repo) is not None
    assert _in_scratchpad_session(f"git -C {fixture} config alias.lg 'log --get'", repo) is not None
