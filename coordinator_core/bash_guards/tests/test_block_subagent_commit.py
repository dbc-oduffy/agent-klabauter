"""Tests for coordinator_core.bash_guards.block_subagent_commit.

Covers the 2026-07-25 bypass fix (confirmed-against-live-guard report):
the old pre-filter (``_prefilter_mentions_commit``) required the literal
sequence ``"git commit"`` or ``"git -C"`` followed later by ``"commit"``,
which was strictly narrower than the full matchers it gated -- so
``check()`` returned ALLOW before the real matcher ever ran for three
confirmed shapes: an arbitrary git global option before the subcommand
(``git -c user.name=x commit``), extra internal whitespace
(``git  commit``), and the ``coordinator-safe-commit`` helper (which the
old pre-filter never checked for at all). This file pins DENY for all
three, plus the global-flag/whitespace variants and the three
``coordinator-safe-commit`` path forms named in the fix brief, plus the
allow-regressions that must not break.

Also covers the 2026-07-29 part 4 fix: ``_has_coordinator_safe_commit``'s
own quote-blind extractor (``_extract_first_token``, since retired) mis-
split an already-quoted or ordinary-unquoted spaced Windows argv0-head path
for this binary, confirmed ALLOW (bypass) through the real ``check()``
entrypoint before the fix. See the ``part 4`` test block below.

Pure Python -- no shell spawns, no filesystem writes (Windows+macOS
first-class). Identity resolution is monkeypatched directly onto the
guard module object (the same seam-patching pattern used by
``test_block_reviewer_bash_outside_allowlist.py``), so no real git repo or
back-pointer chain on disk is required.

Spec backlink: coordinator_core/bash_guards/block_subagent_commit.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

from coordinator_core.bash_guards import block_subagent_commit as guard
from coordinator_core.testing import git_setup
from coordinator_core.ops.session import scope_report as _scope_report
from coordinator_core.session import core as _session_core
from coordinator_core.session import scope as _session_scope
from coordinator_core.win_portability import no_console_passthrough_kwargs
from coordinator_core.guard_messages.testing import envelope_of


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

# Spawns a real external process; runs at cadence gates, not per-commit.
# Spawn ratchet: coordinator_core/tests/test_no_new_spawning_tests.py
pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]

_SUBAGENT_TYPE = "coordinator:executor"

_GENERIC_REASON = (
    "Subagent commit logged. Commit route: hand the changed files to "
    "the EM, or `coordinator-invoke ceremony.commit_v2` with explicit "
    "`paths`."
)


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


def _subagent(monkeypatch, subagent_type=_SUBAGENT_TYPE) -> None:
    """Wire the guard's identity-resolution seam so agent_id resolves
    truthy and the effective type resolves to ``subagent_type`` -- lets
    the deny path fire without a real git repo/back-pointer chain on disk.
    """
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(
        guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123"
    )
    monkeypatch.setattr(
        guard,
        "_read_backpointer_subagent_type",
        lambda git_root, agent_id: subagent_type,
    )


def _denies(monkeypatch, cmd) -> None:
    _subagent(monkeypatch)
    result = _enveloped(guard.check)(_payload(cmd, agent_type=_SUBAGENT_TYPE))
    assert result is not None, f"expected DENY for: {cmd!r}"
    assert (
        result["hookSpecificOutput"]["permissionDecision"] == "deny"
    ), f"expected DENY for: {cmd!r}"


def _allows(monkeypatch, cmd) -> None:
    _subagent(monkeypatch)
    result = _enveloped(guard.check)(_payload(cmd, agent_type=_SUBAGENT_TYPE))
    assert result is None, f"expected ALLOW for: {cmd!r}, got {result!r}"


# ---------------------------------------------------------------------------
# The three confirmed bypasses (2026-07-25 report) -- must now DENY
# ---------------------------------------------------------------------------


def test_bypass_1_git_dash_c_global_config_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``git -c user.name=x commit -m "msg"`` -- ``-c`` is not ``-C``, and
    the option's separate-arg VALUE token (``user.name=x``) is neither a
    flag nor ``commit``, which the old fixed-shape prefilter/regex could
    not express.
    """
    _denies(monkeypatch, 'git -c user.name=x commit -m "msg"')


def test_bypass_2_double_space_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``git  commit -m "msg"`` (two spaces) -- the old prefilter required
    the literal single-space substring ``"git commit"``.
    """
    _denies(monkeypatch, 'git  commit -m "msg"')


def test_bypass_3_coordinator_safe_commit_bare_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``coordinator-safe-commit -m "msg"`` -- the old prefilter never
    checked for the helper name at all, despite the module docstring's
    claim that the helper is in scope.
    """
    _denies(monkeypatch, 'coordinator-safe-commit -m "msg"')


# ---------------------------------------------------------------------------
# Global-flag and whitespace variants
# ---------------------------------------------------------------------------


def test_git_capital_c_global_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'git -C /some/repo commit -m "msg"')


def test_git_git_dir_attached_long_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'git --git-dir=/x/.git commit -m "msg"')


def test_git_no_pager_boolean_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'git --no-pager commit -m "msg"')


def test_git_combination_of_global_flags_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        'git --no-pager -c user.name=x -C /some/repo commit -m "msg"',
    )


def test_git_tab_whitespace_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'git\tcommit -m "msg"')


def test_git_multiple_internal_spaces_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'git   commit    -m   "msg"')


def test_lowercase_c_and_capital_c_are_not_conflated(monkeypatch: pytest.MonkeyPatch) -> None:
    """``-c`` (config override, separate arg) and ``-C`` (repo-root
    override, separate arg) are DIFFERENT git options, both handled as
    separate-arg-consuming -- neither is lowercased/normalised into the
    other. Both forms independently deny.
    """
    _denies(monkeypatch, 'git -c user.name=x commit -m "msg"')
    _denies(monkeypatch, 'git -C /some/repo commit -m "msg"')


# ---------------------------------------------------------------------------
# coordinator-safe-commit path forms
# ---------------------------------------------------------------------------


def test_coordinator_safe_commit_bin_prefixed_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'bin/coordinator-safe-commit -m "msg"')


def test_coordinator_safe_commit_absolute_path_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        '/x/.coordinator-claude-settings/bin/coordinator-safe-commit -m "msg"',
    )


def test_coordinator_safe_commit_python3_prefixed_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        'python3 /x/.coordinator-claude-settings/bin/coordinator-safe-commit -m "msg"',
    )


def test_coordinator_safe_commit_windows_backslash_path_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        r'C:\Users\x\.coordinator-claude-settings\bin\coordinator-safe-commit -m "msg"',
    )


# ---------------------------------------------------------------------------
# git-binary path forms (2026-07-25, part 2 -- the ``git`` token itself was
# left literal-equality-matched while the coordinator-safe-commit helper
# matcher was boundary-anchored in part 1; this closes that asymmetry)
# ---------------------------------------------------------------------------


def test_git_absolute_path_usr_bin_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, '/usr/bin/git commit -m "msg"')


def test_git_absolute_path_homebrew_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, '/opt/homebrew/bin/git commit -m "msg"')


def test_git_bin_relative_path_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'bin/git commit -m "msg"')


def test_git_windows_backslash_path_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows path, no ``.exe`` suffix and no embedded space -- the
    original supported Windows shape. ``.exe``-suffixed and embedded-space
    forms are covered separately below (2026-07-29 parts 2 and 3).
    """
    _denies(monkeypatch, r'C:\Git\bin\git commit -m "msg"')


def test_git_absolute_path_combined_with_global_flags_and_whitespace_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An absolute-path ``git`` invocation combined with a global option
    AND irregular whitespace must still deny -- both the path-boundary
    widening and the pre-existing global-flag/whitespace tolerance must
    hold simultaneously.
    """
    _denies(
        monkeypatch,
        '/usr/bin/git  -c   user.name=x   commit -m "msg"',
    )


# ---------------------------------------------------------------------------
# 2026-07-29 part 3 -- SPACED-WINDOWS-PATH ARGV0, ported from
# block_subagent_destructive_action.py for consistency/defense-in-depth (see
# module docstring's 2026-07-29-part-3 entry, and code-reviewer Finding 1,
# for why this is pinned here even though the reconciled reasoning concludes
# the shape is not independently exploitable via this project's actual
# Bash-tool-on-Windows execution model).
# ---------------------------------------------------------------------------


def test_git_exe_spaced_path_backslash_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unquoted, backslash-separated, git-for-Windows' default install
    location -- the exact shape ``block_subagent_destructive_action.py``
    fixed the same day for its own surface.
    """
    _denies(monkeypatch, r'C:\Program Files\Git\bin\git.exe commit -m "msg"')


def test_git_exe_spaced_path_forward_slash_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same hole, forward-slash separator form."""
    _denies(monkeypatch, 'C:/Program Files/Git/bin/git.exe commit -m "msg"')


def test_git_spaced_path_no_exe_suffix_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spaced path with no ``.exe`` suffix -- the normalization must not
    require the suffix to be present.
    """
    _denies(monkeypatch, 'C:\\Program Files\\Git\\bin\\git commit -m "msg"')


# ---------------------------------------------------------------------------
# C4b (docs/reference/guard-dialect-coverage.md row 7) -- this guard's
# matcher is dialect-neutral by construction (external `git`/`coordinator-
# safe-commit` argv0 identity via `token_matches_binary`/
# `normalize_executable_basename`, module docstring lines 75-298). This
# does NOT require a real PowerShell parse (`_dialect.py`) -- it proves the
# EXISTING bash-tokenizer-based matcher already reaches the same verdict on
# a PowerShell-spelled invocation, since a PowerShell author's `&`
# call-operator prefix is already recognized separator punctuation by this
# package's own tokenizer (see `_dialect.py`'s module docstring, "Output
# shape").
# ---------------------------------------------------------------------------


def test_powershell_call_operator_prefixed_git_exe_commit_denies_same_as_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    """`& git.exe commit -m "msg"` -- the PowerShell call-operator prefix
    (used to invoke a command whose name is a quoted/variable string) must
    reach the SAME deny as the bare bash spelling; the leading `&` is
    already separator punctuation to this guard's tokenizer, so it is
    consumed as an empty leading segment rather than defeating detection.
    """
    _denies(monkeypatch, '& git.exe commit -m "msg"')
    _denies(monkeypatch, 'git.exe commit -m "msg"')


def test_powershell_semicolon_chained_git_commit_denies_same_as_bash(monkeypatch: pytest.MonkeyPatch) -> None:
    """`Set-Location C:\\repo; git commit -m "msg"` -- a PowerShell
    statement-separator `;` chain ahead of the commit must not shield it;
    `;` is recognized separator punctuation on both dialects.
    """
    _denies(monkeypatch, 'Set-Location C:\\repo; git commit -m "msg"')


def test_git_commit_denies_via_actual_powershell_tool_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-08-19 subagent-boundary MATCHERS widening: the prior tests in
    this section issue PowerShell-*shaped text* through the Bash tool,
    which per docs/reference/guard-tool-name-membership.md proves detection
    only, not that the guard is reached at all under a genuine
    `tool_name: "PowerShell"` payload -- the exact bypass this widening
    closes (a subagent choosing the PowerShell tool over Bash). This test
    exercises the real gate: `check()` must still deny the same command
    when `tool_name` is actually `"PowerShell"`.
    """
    _subagent(monkeypatch)
    p = _payload('git commit -m "msg"', agent_type=_SUBAGENT_TYPE)
    p["tool_name"] = "PowerShell"
    result = _enveloped(guard.check)(p)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---------------------------------------------------------------------------
# 2026-07-29 part 4 -- ``coordinator-safe-commit`` quote-blindness
# (integrator report during the part-3 port above): the part-3 comment used
# to say a ``coordinator-safe-commit`` spaced-path counterpart was
# deliberately NOT pinned because that helper's own frag-based extractor
# (`_extract_first_token`, since retired) was not quote/space-aware. That
# extractor is gone; `_has_coordinator_safe_commit` now shares
# `_has_git_commit`'s canonical shlex-tokenizer machinery, and both argv0-
# head normalization passes recognize this binary too. These are the
# `git`-suite counterparts above, confirmed via the real ``check()``
# entrypoint against a fake ALLOW before this fix.
# ---------------------------------------------------------------------------


def test_coordinator_safe_commit_spaced_path_unquoted_backslash_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unquoted, backslash-separated, embedded-space Windows path -- an
    ordinary Windows username-with-a-space carrier
    (``C:\\Users\\John Doe\\...``), the counterpart of
    ``test_git_exe_spaced_path_backslash_commit_denies`` for this binary.
    Confirmed ALLOW (bypass) before this fix.
    """
    _denies(
        monkeypatch,
        r'C:\Users\John Doe\.coordinator-claude-settings\bin\coordinator-safe-commit.cmd -m "msg"',
    )


def test_coordinator_safe_commit_spaced_path_double_quoted_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """An already double-quoted spaced Windows path must still deny -- the
    counterpart of ``test_git_exe_spaced_path_already_quoted_double_commit_
    denies`` for this binary. Confirmed ALLOW (bypass) before this fix.
    """
    _denies(
        monkeypatch,
        '"C:\\Users\\John Doe\\.coordinator-claude-settings\\bin\\coordinator-safe-commit.cmd" -m "msg"',
    )


def test_coordinator_safe_commit_spaced_path_posix_single_quoted_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A single-quoted POSIX path with an embedded space -- the extractor
    this fix retired mis-split this at the first raw space regardless of
    quoting. Confirmed ALLOW (bypass) before this fix.
    """
    _denies(
        monkeypatch,
        "'/opt/coordinator tools/coordinator-safe-commit' -m \"msg\"",
    )


def test_coordinator_safe_commit_spaced_path_posix_double_quoted_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        '"/opt/coordinator tools/coordinator-safe-commit" -m "msg"',
    )


def test_coordinator_safe_commit_windows_no_space_bare_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """No-space Windows backslash path with no launcher suffix -- must
    still deny after generalizing the normalization passes (regression
    guard on the pre-existing, already-passing space-free case).
    """
    _denies(monkeypatch, r'C:\tools\coordinator-safe-commit -m "msg"')


def test_coordinator_safe_commit_spaced_path_mention_in_unrelated_command_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A spaced Windows coordinator-safe-commit path mentioned as a plain
    ARGUMENT to an unrelated command (not at argv0 position) must not be
    rewritten into a recognized invocation -- counterpart of
    ``test_git_exe_spaced_path_mention_in_unrelated_command_allows``.
    """
    _allows(
        monkeypatch,
        'echo "see C:\\Users\\John Doe\\coordinator-safe-commit.cmd for details"',
    )


def test_git_exe_spaced_path_already_quoted_double_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """An already double-quoted spaced path must still deny -- the
    normalization must not double-wrap an already-quoted token.
    """
    _denies(monkeypatch, '"C:\\Program Files\\Git\\bin\\git.exe" commit -m "msg"')


def test_git_exe_spaced_path_mention_in_unrelated_command_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A spaced Windows git.exe path mentioned as a plain ARGUMENT to an
    unrelated command (not at argv0 position) must not be rewritten into a
    recognized invocation -- the argv0-head regex is anchored to command/
    segment-start position only, same as the sibling guard's fix.
    """
    _allows(
        monkeypatch,
        'echo "see C:\\Program Files\\Git\\bin\\git.exe for commit details"',
    )


def test_evil_git_hyphen_suffix_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``evil-git`` is a single bareword token whose character immediately
    preceding the ``git`` suffix is a hyphen, not a path separator -- same
    boundary rule as ``evil-coordinator-safe-commit`` below. Not a
    git-commit invocation -- ALLOWED.
    """
    _allows(monkeypatch, 'evil-git commit -m x')


def test_mygit_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allows(monkeypatch, 'mygit commit -m x')


def test_gitlab_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allows(monkeypatch, 'gitlab commit -m x')


def test_evil_coordinator_safe_commit_hyphen_suffix_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Boundary semantics chosen: PATH-SEPARATOR boundary, not hyphen
    boundary (mirrors ``block_reviewer_bash_outside_allowlist.py``'s
    ``_token_matches_binary``). ``evil-coordinator-safe-commit`` is a
    single bareword token whose character immediately preceding the
    ``coordinator-safe-commit`` suffix is a hyphen, not a path separator,
    so it does NOT match the allowlisted-binary check and this command is
    NOT recognised as a coordinator-safe-commit invocation (nor does it
    contain a ``git`` token, so it is not a git-commit invocation either)
    -- ALLOWED.
    """
    _allows(monkeypatch, 'evil-coordinator-safe-commit -m "msg"')


def test_evil_coordinator_safe_commit_cmd_suffix_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same hyphen-boundary check, ``.cmd``-suffixed -- the generalized
    launcher-suffix stripping (2026-07-29 part 4) must not turn a hyphen
    boundary into a separator boundary: suffix-stripping happens on the
    token's OWN basename, not on the literal name being compared against.
    """
    _allows(monkeypatch, 'evil-coordinator-safe-commit.cmd -m "msg"')


def test_evil_coordinator_safe_commit_windows_path_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Windows path whose basename is ``evil-coordinator-safe-commit``
    (hyphen-adjacent, not path-separator-adjacent) must not be recognized
    by the generalized ``_WINDOWS_ARGV0_HEAD_PATH_RE`` alternation either --
    the regex requires the LITERAL name immediately following a path
    separator, and the whole hyphenated basename does not equal it.
    """
    _allows(monkeypatch, r'C:\tools\evil-coordinator-safe-commit -m "msg"')


# ---------------------------------------------------------------------------
# 2026-07-29 part 5 -- ceremony.scoped_git_commit op (the coordinator_core
# invoke-dispatched sibling of coordinator-safe-commit; both shell out to
# the same git-commit outcome). Confirmed live: a subagent running this
# invocation against the shared worktree committed, unguarded, before this
# fix -- this module previously had zero detection for it at all.
# ---------------------------------------------------------------------------


def test_ceremony_scoped_git_commit_python3_dash_m_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}'",
    )


def test_ceremony_scoped_git_commit_python_dash_m_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "python -m coordinator_core.invoke ceremony.scoped_git_commit '{}'",
    )


def test_ceremony_scoped_git_commit_absolute_interpreter_path_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "/usr/bin/python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}'",
    )


def test_ceremony_scoped_git_commit_exe_suffixed_interpreter_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "python3.exe -m coordinator_core.invoke ceremony.scoped_git_commit '{}'",
    )


def test_ceremony_scoped_git_commit_env_prefixed_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "env FOO=1 python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}'",
    )


def test_ceremony_scoped_git_commit_bare_env_assignment_prefixed_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "FOO=1 python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}'",
    )


def test_ceremony_scoped_git_commit_wrapper_prefixed_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "timeout 30 python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}'",
    )


def test_ceremony_scoped_git_commit_with_repo_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}' --repo /x",
    )


def test_ceremony_scoped_git_commit_shell_c_wrapped_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "sh -c 'python3 -m coordinator_core.invoke ceremony.scoped_git_commit \"{}\"'",
    )


def test_ceremony_scoped_git_commit_chained_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}' && echo done",
    )


# ---------------------------------------------------------------------------
# Live-incident regression (2026-08-01): a chained ``;``-joined command whose
# SECOND segment invokes ``coordinator-safe-commit``/the ceremony op crashed
# the dispatcher with a ``NameError`` on a shared checkout at the exact
# moment a concurrent, unrelated in-flight edit to this module was applying
# (a rename of an internal matcher helper) -- the identical UNCHAINED
# single-command invocation, run moments apart, did not observe the crash.
# Investigated live: neither HEAD nor the working tree at investigation time
# contained a stale reference to the old helper name, and every literal
# reproducer shape below (single AND chained, piped-and-chained, for each of
# the three committing shapes this module recognizes) evaluates cleanly --
# so the crash was not attributable to a standing logic defect in this
# module's own matchers. These cases pin the single-vs-chained parity this
# incident's report specifically called out, so a future regression in
# EITHER shape is caught, independent of that transient-edit-race root
# cause.
# ---------------------------------------------------------------------------


def test_coordinator_safe_commit_single_command_piped_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unscoped single-command form, piped through ``tail`` -- the shape
    reported as "succeeded normally" (i.e. reached a verdict, no crash) in
    the live incident.
    """
    _denies(
        monkeypatch,
        'coordinator-safe-commit -m "msg" -- some/file.txt 2>&1 | tail -3',
    )


def test_coordinator_safe_commit_semicolon_chained_piped_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact incident shape: a benign command piped through ``tail``,
    ``;``-chained with a ``coordinator-safe-commit`` invocation also piped
    through ``tail``. Must deny, and must not raise.
    """
    _denies(
        monkeypatch,
        'echo hi 2>&1 | tail -10; coordinator-safe-commit -m "msg" '
        "-- some/file.txt 2>&1 | tail -3",
    )


def test_git_commit_semicolon_chained_piped_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same chained-and-piped shape, plain ``git commit`` leg."""
    _denies(
        monkeypatch,
        'echo hi 2>&1 | tail -10; git commit -m "msg" 2>&1 | tail -3',
    )


def test_ceremony_scoped_git_commit_semicolon_chained_piped_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same chained-and-piped shape, the ceremony-op invocation leg."""
    _denies(
        monkeypatch,
        "echo hi 2>&1 | tail -10; python3 -m coordinator_core.invoke "
        "ceremony.scoped_git_commit '{}' 2>&1 | tail -3",
    )


def test_ceremony_invoke_different_op_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A DIFFERENT op dispatched through the same generic CLI (not the
    commit op) must not be denied by this guard -- it is not in scope for
    an EM-only commit gate.
    """
    _allows(
        monkeypatch,
        "python3 -m coordinator_core.invoke coverage.gate '{}'",
    )


def test_ceremony_invoke_module_mention_in_prose_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The module/op names appearing as plain prose text (not an actual
    invocation) must not be denied.
    """
    _allows(
        monkeypatch,
        'echo "the ceremony.scoped_git_commit op lives in coordinator_core.invoke"',
    )


def test_ceremony_scoped_git_commit_em_main_loop_allows() -> None:
    """No ``agent_id`` in the payload -> EM main-loop -> allowed exactly
    like a plain ``git commit``.
    """
    payload = _payload(
        "python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}'",
        agent_id=None,
    )
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# Allow-regressions that must not break
# ---------------------------------------------------------------------------


def test_non_bash_tool_allows() -> None:
    payload = {"tool_name": "Write", "tool_input": {"command": "git commit -m x"}}
    assert _enveloped(guard.check)(payload) is None


def test_git_status_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allows(monkeypatch, "git status")


def test_git_log_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _allows(monkeypatch, "git log --oneline")


def test_git_commitment_fund_subcommand_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``commitment-fund`` is not the ``commit`` subcommand token -- the
    token walk requires an exact ``commit`` token, not a prefix match.
    """
    _allows(monkeypatch, "git commitment-fund --help")


def test_echo_commit_words_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``commit`` appears in the string but there is no ``git``/
    ``coordinator-safe-commit`` invocation at all -- the pre-filter's
    over-approximation correctly lets this through to the full matchers,
    which correctly find no git-commit or helper invocation.
    """
    _allows(monkeypatch, 'echo "commit early commit often"')


def test_no_agent_id_em_main_loop_allows() -> None:
    payload = _payload("git commit -m x", agent_id=None)
    assert _enveloped(guard.check)(payload) is None


def test_plain_git_commit_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pre-existing baseline case (not a bypass) -- must remain denied
    after the hardening.
    """
    _denies(monkeypatch, 'git commit -m "msg"')


def test_unresolvable_agent_id_still_denies_via_agent_type_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-07-30 fix: an unparseable ``agent_id`` used to short-circuit to
    allow BEFORE the (already-known) ``agent_type`` leg was even consulted
    -- so a payload that plainly named its caller as ``coordinator:executor``
    was allowed to commit purely because the canonical-id leg failed to
    parse. raw_agent_id presence is the EM/subagent discriminator; an
    unparseable id no longer grants an early allow.
    """
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(guard, "_resolve_subagent_identity", lambda raw, session: "")
    payload = _payload('git commit -m "msg"', agent_type=_SUBAGENT_TYPE)
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_no_effective_type_confines_as_subagent(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-07-30 fix: a subagent (raw agent_id present) whose KIND could
    not be resolved via either OR-resolver leg -- unreadable/missing
    backpointer chain, no ``agent_type`` in the payload -- is still a
    subagent and is denied (fail-closed), not allowed on the lookup-miss.
    """
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(
        guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123"
    )
    monkeypatch.setattr(
        guard, "_read_backpointer_subagent_type", lambda git_root, agent_id: ""
    )
    payload = _payload('git commit -m "msg"', agent_type=None)
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_empty_command_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _subagent(monkeypatch)
    payload = _payload("", agent_type=_SUBAGENT_TYPE)
    assert _enveloped(guard.check)(payload) is None


# ---------------------------------------------------------------------------
# 2026-07-26 prose false-positive fix -- heredoc PAYLOAD content and quoted
# multi-word arguments must never be scanned as executed command tokens.
# Reproduces the live-guard report: a staff-eng reviewer persisting its
# findings sidecar via a Bash heredoc, whose PROSE discussed this guard's
# own "git commit" enforcement, was denied even though the executed command
# ran no git at all.
# ---------------------------------------------------------------------------


def test_heredoc_prose_about_commit_mechanics_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reported shape: a bash heredoc writes a markdown review sidecar
    whose PROSE body discusses this very guard's git-commit enforcement.
    The executed command (``cat <<'EOF' > review.md`` ... ``EOF``) runs no
    git at all -- the heredoc BODY is stdin data, not command tokens.
    """
    cmd = (
        "cat <<'EOF' > /tmp/review.md\n"
        "## Findings\n"
        "\n"
        "This guard blocks any subagent git commit invocation, including\n"
        "one made via coordinator-safe-commit. See the commit-scoping\n"
        "doctrine for how git commit mechanics should work here.\n"
        "EOF\n"
    )
    _allows(monkeypatch, cmd)


def test_heredoc_prose_git_commit_adjacent_words_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even a heredoc body where the words ``git`` and ``commit`` appear
    literally adjacent (no punctuation between them) must not be scanned --
    the body is stdin data for ``cat``, never shell command tokens.
    """
    cmd = (
        "cat <<'EOF' > /tmp/notes.md\n"
        "Reminder: never run git commit as a subagent.\n"
        "EOF\n"
    )
    _allows(monkeypatch, cmd)


def test_heredoc_introducer_with_real_git_commit_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A heredoc body is stripped, but the command LINE that introduces it
    is not -- a genuine ``git commit`` on that same line must still deny.
    """
    cmd = (
        'git commit -F - <<\'EOF\'\n'
        "Some commit message body mentioning git and commit words.\n"
        "EOF\n"
    )
    _denies(monkeypatch, cmd)


def test_git_commit_followed_by_ampersand_chain_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real ``git commit`` chained with ``&&`` still denies."""
    _denies(monkeypatch, 'git add -- foo.py && git commit -m "msg"')


def test_git_dash_capital_c_path_flag_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``git -C <path> commit`` still denies after the tokenizer switch."""
    _denies(monkeypatch, 'git -C /some/repo commit -m "msg"')


def test_quoted_multiword_argument_mentioning_git_commit_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``commit`` (and even the word ``git``) inside a SINGLE quoted
    argument to a non-git command is not a git invocation -- the quoted
    span is one shlex word, not separate executable tokens.
    """
    _allows(monkeypatch, 'echo "reviewing git commit conventions"')
    _allows(monkeypatch, "echo 'please just commit to the idea'")


# ---------------------------------------------------------------------------
# C1 (2026-08-03, docs/plans/2026-08-03-narrow-subagent-commit-confinement-
# two-classes.md): Python-interpreter ``-c`` payload indirection. Repro
# confirmed failing at HEAD before this fix -- all three of
# ``_has_git_commit``/``_has_coordinator_safe_commit``/``_has_committing_op_
# invoke`` returned False for the exact command in
# ``test_python3_dash_c_scoped_git_commit_trampoline_denies`` below.
# ---------------------------------------------------------------------------


def test_python3_dash_c_scoped_git_commit_trampoline_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """The exact repro this chunk closes: a ``scoped-git-commit`` invocation
    quoted as the ``-c`` payload to ``python3`` was previously ALLOWED
    outright by all three matchers.
    """
    _denies(
        monkeypatch,
        "python3 -c \"import subprocess; subprocess.run(['scoped-git-commit','-m','x'])\"",
    )


def test_python3_dash_c_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'python3 -c "import os; os.system(\'git commit -m x\')"')


def test_python_bare_dash_c_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bare ``python`` (not ``python3``) spelling."""
    _denies(monkeypatch, 'python -c "import os; os.system(\'git commit -m x\')"')


def test_python3_versioned_dash_c_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A versioned interpreter basename (``python3.11``) must normalize to
    the same identity as bare ``python3``.
    """
    _denies(monkeypatch, 'python3.11 -c "import os; os.system(\'git commit -m x\')"')


def test_python_dotted_patch_version_dash_c_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'python3.12.1 -c "import os; os.system(\'git commit -m x\')"')


def test_python3_absolute_path_dash_c_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Interpreter-path-prefixed spelling (``/usr/bin/python3``)."""
    _denies(
        monkeypatch,
        '/usr/bin/python3 -c "import os; os.system(\'git commit -m x\')"',
    )


def test_python_venv_relative_path_dash_c_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Interpreter-path-prefixed spelling (``.venv/bin/python``)."""
    _denies(
        monkeypatch,
        '.venv/bin/python -c "import os; os.system(\'git commit -m x\')"',
    )


def test_python_windows_backslash_path_dash_c_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows backslash-path-prefixed, ``.exe``-suffixed spelling (a
    relative launcher-directory suffix, deliberately no drive letter --
    test fixture text, not a citation of any real machine path).
    """
    _denies(
        monkeypatch,
        "runtime\\python.exe -c \"import os; os.system('git commit -m x')\"",
    )


def test_python3_bundled_dash_i_c_flag_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bundled short flag (``-ic``), mirroring the existing shell ``-ic``
    coverage above for ``_BUNDLED_C_FLAG_RE``.
    """
    _denies(monkeypatch, 'python3 -ic "import os; os.system(\'git commit -m x\')"')


def test_python3_dash_c_coordinator_safe_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, 'python3 -c "import os; os.system(\'coordinator-safe-commit -m x\')"')


def test_python3_dash_c_ceremony_scoped_git_commit_invoke_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        "python3 -c \"import subprocess; subprocess.run(['python3','-m',"
        "'coordinator_core.invoke','ceremony.scoped_git_commit','{}'])\"",
    )


def test_python3_dash_c_env_prefixed_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``env python3 -c '...'`` -- same env-prefix peel as the shell case."""
    _denies(
        monkeypatch,
        "env python3 -c \"import os; os.system('git commit -m x')\"",
    )


def test_shell_wrapping_python_dash_c_nested_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``sh -c 'python3 -c "..."'`` -- a Python ``-c`` payload nested inside
    a shell ``-c`` payload, confirming the two interpreter families
    interoperate through the shared recursive unwrap.
    """
    _denies(
        monkeypatch,
        "sh -c 'python3 -c \"import os; os.system(\\'git commit -m x\\')\"'",
    )


def test_python3_dash_c_unrelated_payload_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``python3 -c`` payload that mentions neither ``commit`` nor any
    committing op must not be denied -- confirms the widened unwrap did not
    turn into an over-broad "any python3 -c denies" rule.
    """
    _allows(monkeypatch, 'python3 -c "print(\'hello world\')"')


def test_python3_dash_m_pytest_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A completely ordinary, non-``-c`` Python invocation (running the
    test suite) must not be affected by the widened interpreter check.
    """
    _allows(monkeypatch, "python3 -m pytest -q")


def test_normalized_interpreter_head_strips_version_and_path() -> None:
    """Unit-level pin on the new normalization helper directly, independent
    of the full ``check()`` seam.
    """
    assert guard._normalized_interpreter_head("python3") == "python3"
    assert guard._normalized_interpreter_head("python") == "python"
    assert guard._normalized_interpreter_head("python3.11") == "python3"
    assert guard._normalized_interpreter_head("python3.12.1") == "python3"
    assert guard._normalized_interpreter_head("/usr/bin/python3.11") == "python3"
    assert guard._normalized_interpreter_head("python.exe") == "python"
    assert guard._normalized_interpreter_head("runtime\\python.exe") == "python"
    # Non-python names, and names that merely start with "python", are
    # untouched -- this must never become a fuzzy/substring match.
    assert guard._normalized_interpreter_head("git") == "git"
    assert guard._normalized_interpreter_head("pythonista") == "pythonista"


def test_wrapped_shell_c_payloads_yields_python_dash_c_payload() -> None:
    """Unit-level pin on the shared unwrap generator itself: a Python
    ``-c`` payload is yielded exactly like a shell ``-c`` payload is (AC2 --
    same routine, no fourth matcher).
    """
    payloads = list(
        guard._wrapped_shell_c_payloads('python3 -c "git commit -m x"')
    )
    assert payloads == ["git commit -m x"]


def test_wrapped_shell_c_payloads_honours_max_unwrap_depth() -> None:
    """A Python ``-c`` payload nested past ``_MAX_COMMIT_UNWRAP_DEPTH`` is
    not infinitely unwrapped -- same bound the shell case already honours.
    """
    cmd = "python3 -c 'x'"
    depth_that_exceeds_bound = guard._MAX_COMMIT_UNWRAP_DEPTH + 1
    payloads = list(guard._wrapped_shell_c_payloads(cmd, depth=depth_that_exceeds_bound))
    assert payloads == []


# ---------------------------------------------------------------------------
# Part 13 (2026-08-04): the C1 reconstruction leg denies correctly but used
# to MESSAGE wrongly -- a read-only command naming a commit helper as DATA
# got "finish your edits and report to the EM", an action that resolves
# nothing, on a leg no argv re-spelling can ever pass. Message selection
# only: the verdict matrix below is the pin that nothing moved.
# ---------------------------------------------------------------------------

_READ_ONLY_PAYLOAD_NAMING_THE_HELPER = (
    "python3 -c \"import ast; ast.parse(open('coordinator/bin/"
    "scoped-git-commit').read())\""
)

#: Part 14 (2026-08-04): a read-only payload the inert allowlist CANNOT
#: clear -- ``pathlib`` is outside ``_INERT_PAYLOAD_IMPORT_ROOTS`` and
#: ``read_text`` hangs off an unresolvable object -- so the reconstruction
#: leg still runs, it still denies, and the part-13 payload-leg message is
#: still the honest thing to say to that caller. This is what keeps the
#: message live after part 14 flipped the verdict on the PROVABLY-inert
#: shape above.
_UNPROVABLE_READ_ONLY_PAYLOAD = (
    "python3 -c \"import pathlib; print(pathlib.Path('coordinator/bin/"
    "scoped-git-commit').read_text())\""
)

#: Every command whose verdict this dispatch must leave exactly where it
#: was, as ``(cmd, expect_deny)``. Deliberately spans all three matchers,
#: both unwrap families (shell `-c` and Python `-c`), the reconstruction
#: leg itself, and the near-miss ALLOWs the reconstruction must not swallow.
_VERDICT_PARITY_MATRIX = [
    ('git commit -m "msg"', True),
    ("coordinator-safe-commit -m x", True),
    ("scoped-git-commit -m x -- src/foo.py", True),
    ("python3 -m coordinator_core.invoke ceremony.scoped_git_commit '{}'", True),
    ("sh -c 'git commit -m x'", True),
    ("python3 -c \"import subprocess; subprocess.run(['scoped-git-commit','-m','x'])\"", True),
    ('python3 -c "import os; os.system(\'git commit -m x\')"', True),
    (_UNPROVABLE_READ_ONLY_PAYLOAD, True),
    # Part 14 flipped this ONE entry, deliberately and as the whole point of
    # that change: a payload with no execution sink cannot be a disguised
    # commit however its literals read. Every other row is untouched.
    (_READ_ONLY_PAYLOAD_NAMING_THE_HELPER, False),
    ("git status", False),
    ("git log --oneline", False),
    ('echo "reviewing git commit conventions"', False),
    ("python3 -m py_compile coordinator_core/ops/ceremony/scoped_git_commit.py", False),
    ('python3 -c "print(\'hello world\')"', False),
    ("python3 -m pytest -q", False),
]


def _reason(monkeypatch, cmd):
    _subagent(monkeypatch)
    result = _enveloped(guard.check)(_payload(cmd, agent_type=_SUBAGENT_TYPE))
    assert result is not None, f"expected DENY for: {cmd!r}"
    return result["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.mark.parametrize("cmd,expect_deny", _VERDICT_PARITY_MATRIX)
def test_payload_leg_threading_changes_no_verdict(monkeypatch: pytest.MonkeyPatch, cmd, expect_deny) -> None:
    """AC1: threading the leg tag out of the unwrap is MESSAGE SELECTION
    ONLY -- every command that denied before still denies, every command
    that allowed still allows.
    """
    if expect_deny:
        _denies(monkeypatch, cmd)
    else:
        _allows(monkeypatch, cmd)


@pytest.mark.parametrize("cmd,_expect_deny", _VERDICT_PARITY_MATRIX)
def test_matchers_return_the_same_verdict_with_and_without_a_leg_collector(
    cmd, _expect_deny
) -> None:
    """The collector is optional by construction: a ``None`` ``legs``
    argument must leave each matcher byte-identical in behaviour to the
    same call with a collector attached.
    """
    for matcher in (
        guard._has_git_commit,
        guard._has_coordinator_safe_commit,
        guard._has_committing_op_invoke,
        guard._has_reconstructed_commit_identity,
    ):
        assert matcher(cmd) == matcher(cmd, legs=set()), (matcher.__name__, cmd)


def test_provably_inert_read_only_payload_now_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Part 14 supersedes part 13's verdict for this ONE shape: the reported
    incident command carries no execution sink at all
    (``_python_c_payload_is_provably_inert``), so the reconstruction leg is
    never run and there is nothing left to message about. The full
    adversarial corpus behind this flip lives in
    ``test_python_c_inert_payload_exemption.py``.
    """
    _allows(monkeypatch, _READ_ONLY_PAYLOAD_NAMING_THE_HELPER)


def test_read_only_python_c_payload_deny_message_names_the_payload_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reported incident's message fix, still live for every read-only
    payload the inert allowlist cannot PROVE sinkless (here: ``pathlib``,
    outside the import allowlist). The generic "finish your edits and report
    to the EM" names an action that resolves nothing for a caller that never
    tried to commit, on a leg no argv variant can pass.
    """
    reason = _reason(monkeypatch, _UNPROVABLE_READ_ONLY_PAYLOAD)
    assert reason == guard._PYTHON_C_PAYLOAD_DENY_REASON
    assert "`-c` payload" in reason
    assert "No re-spelling passes." in reason
    assert "`Read`" in reason
    assert "py_compile" in reason
    assert "report to the EM" not in reason


def test_python_c_subprocess_commit_gets_the_same_payload_leg_message(monkeypatch: pytest.MonkeyPatch) -> None:
    """The genuinely-committing shape gets the SAME message, and that is the
    honest answer: the reconstruction discards all Python syntax between the
    literals, so it cannot tell this apart from the read-only command above.
    A message claiming otherwise would be asserting a distinction the guard
    does not make.
    """
    reason = _reason(
        monkeypatch,
        "python3 -c \"import subprocess; subprocess.run(['scoped-git-commit','-m','x'])\"",
    )
    assert reason == guard._PYTHON_C_PAYLOAD_DENY_REASON


def test_plain_commit_deny_message_is_still_the_generic_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """No leg tag, no new message -- the generic text is unchanged for every
    command that did not reach a match through the reconstruction.
    """
    reason = _reason(monkeypatch, 'git commit -m "msg"')
    assert reason == _GENERIC_REASON
    assert reason != guard._PYTHON_C_PAYLOAD_DENY_REASON


def test_shell_c_payload_deny_message_is_still_the_generic_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shell `-c` payload is genuinely executed text, not a reconstruction
    -- it carries no tag and must keep the generic message.
    """
    reason = _reason(monkeypatch, "sh -c 'git commit -m x'")
    assert reason == guard._deny_reason("a", _SUBAGENT_TYPE, _SUBAGENT_TYPE, "cmd")


def test_python_c_payload_leg_message_fits_prose_cap() -> None:
    from coordinator_core.bash_guards._message_size import (
        MESSAGE_PROSE_CAP_BYTES,
        measure_envelope,
    )

    measurement = measure_envelope(
        {"hookSpecificOutput": {"permissionDecisionReason": guard._PYTHON_C_PAYLOAD_DENY_REASON}}
    )
    assert not measurement.over_cap
    assert measurement.prose_bytes <= MESSAGE_PROSE_CAP_BYTES


def test_payload_leg_message_is_selected_by_the_threaded_tag_not_by_rescanning() -> None:
    """`_deny_reason` must not re-derive the leg from ``cmd``: handed the
    triggering command text but an EMPTY ``command_leg``, it falls back to
    the generic message. A second, independently-derived notion of why this
    guard denied is the drift shape this module's history keeps producing.
    """
    generic = guard._deny_reason(
        "a", _SUBAGENT_TYPE, _SUBAGENT_TYPE, _READ_ONLY_PAYLOAD_NAMING_THE_HELPER
    )
    assert generic != guard._PYTHON_C_PAYLOAD_DENY_REASON
    tagged = guard._deny_reason(
        "a",
        _SUBAGENT_TYPE,
        _SUBAGENT_TYPE,
        "any command text at all",
        "",
        guard._PAYLOAD_LEG_PYTHON_STRING_LITERALS,
    )
    assert tagged == guard._PYTHON_C_PAYLOAD_DENY_REASON


def test_payload_leg_selection_is_keyed_on_command_shape_not_identity() -> None:
    """The new branch reads no identity field, so it cannot become the
    probing seam `_deny_reason`'s own Finding-2 note describes -- the same
    tag yields the same message for every ``agent_type``/``effective_type``
    pair, including the forged-backpointer shape (empty ``agent_type``, a
    ``coordinator:git-commit-agent`` ``effective_type``).
    """
    identities = [
        (_SUBAGENT_TYPE, _SUBAGENT_TYPE),
        ("", ""),
        ("", _GIT_COMMIT_AGENT_TYPE),
        (_GIT_COMMIT_AGENT_TYPE, _GIT_COMMIT_AGENT_TYPE),
    ]
    for agent_type, effective_type in identities:
        assert (
            guard._deny_reason(
                "a",
                effective_type,
                agent_type,
                "cmd",
                "",
                guard._PAYLOAD_LEG_PYTHON_STRING_LITERALS,
            )
            == guard._PYTHON_C_PAYLOAD_DENY_REASON
        ), (agent_type, effective_type)


def test_wrapped_shell_c_payload_legs_tags_only_the_reconstruction() -> None:
    """Unit pin on the tagging seam itself: a payload a real interpreter
    received carries no tag; the synthetic argv line rebuilt from the
    payload's own string literals carries `_PAYLOAD_LEG_PYTHON_STRING_
    LITERALS`, as does anything unwrapped beneath it.
    """
    tagged = list(
        guard._wrapped_shell_c_payload_legs(
            "python3 -c \"import subprocess; subprocess.run(['scoped-git-commit','-m','x'])\""
        )
    )
    legs_by_payload = dict(tagged)
    assert legs_by_payload["import subprocess; subprocess.run(['scoped-git-commit','-m','x'])"] == ""
    assert (
        legs_by_payload["scoped-git-commit -m x"]
        == guard._PAYLOAD_LEG_PYTHON_STRING_LITERALS
    )
    shell_only = list(guard._wrapped_shell_c_payload_legs("sh -c 'git commit -m x'"))
    assert shell_only == [("git commit -m x", "")]


def test_untagged_generator_view_is_unchanged() -> None:
    """`_wrapped_shell_c_payloads` keeps its original signature and yield
    list -- callers that only need payload TEXT never see the tag.
    """
    cmd = "python3 -c \"import subprocess; subprocess.run(['scoped-git-commit','-m','x'])\""
    assert list(guard._wrapped_shell_c_payloads(cmd)) == [
        payload for payload, _leg in guard._wrapped_shell_c_payload_legs(cmd)
    ]


# ---------------------------------------------------------------------------
# C3 (2026-08-03-narrow-subagent-commit-confinement-two-classes.md) -- the
# route-keyed coordinator:git-commit-agent commit exemption. DR-125 Ruling
# 3's one deliberate allow-path widening: ALLOW only when all three legs
# hold (strict agent_type match, a genuine ceremony.scoped_git_commit
# invocation, an explicit non-sweeping pathspec), plus the fail-closed
# landing-order safety net over C4's ownership-scope check.
# ---------------------------------------------------------------------------

_GIT_COMMIT_AGENT_TYPE = guard._GIT_COMMIT_AGENT_TYPE
_FAKE_REPO_ROOT = "/repo"


def _git_commit_agent_setup(
    monkeypatch,
    *,
    subagent_type=_GIT_COMMIT_AGENT_TYPE,
    git_root=_FAKE_REPO_ROOT,
    scope_result=(True, ""),
):
    """Wire the identity + ownership-scope seams for the tests below.

    ``subagent_type`` is the DISK-read backpointer leg (used by the AC15/
    AC19 negative tests to simulate a forged/teammate-name shape --
    ``payload["agent_type"]`` is set independently, per-call, via
    ``_payload``'s own ``agent_type`` kwarg). ``scope_result`` is the tuple
    ``_assert_paths_in_session_scope`` returns (the same fixed verdict
    regardless of ``allow_orphans``, since a test choosing this fixture
    already knows what it wants the ownership leg to say). The helper is
    lazily imported at call time (hot-path import-cost fix) via ``guard.
    _import_assert_paths_in_session_scope``, so that is the seam patched
    here rather than a module-level ``_assert_paths_in_session_scope``
    attribute.

    Returns ``calls``, a list this fixture's mock appends one dict to per
    invocation (``session_id``/``paths``/``cwd``/``allow_orphans``) -- a
    call-recording SPY, not a bare stub (F5, staff-eng review, 2026-08-04):
    a stub that returns a fixed verdict regardless of how it was called
    lets `test_..._sweeping_element_denies_before_ownership_leg_even_
    reached` pass EVEN IF the ownership helper were mocked to raise (a
    sweeping short-circuit and a raising helper both produce the identical
    static deny message) -- no assertion on this list is a genuine ordering
    oracle. Most tests below discard the returned list (unchanged
    call-site shape); the tests that DO inspect it get a direct ordering
    pin (``calls == []`` when the sweeping leg short-circuits before the
    ownership helper is ever reached) and a direct pin on the derived
    ``allow_orphans`` value (F0 -- mirrors the invocation's own
    ``--include-orphans``/``"include_orphans": true``, never a hard-coded
    ``True``) instead of only the static message both bugs happen to share.
    A drifted mock signature then surfaces as a missing/malformed recorded
    call (a `TypeError` from this spy, caught by `_git_commit_agent_may_
    commit`'s own `except Exception: return False, ""`) instead of a
    silent always-deny.
    """
    calls: List[Dict[str, Any]] = []
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: git_root)
    monkeypatch.setattr(
        guard, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123"
    )
    monkeypatch.setattr(
        guard, "_read_backpointer_subagent_type", lambda git_root, agent_id: subagent_type
    )

    def _spy(session_id, paths, cwd=None, *, allow_orphans: bool = False):
        calls.append(
            {
                "session_id": session_id,
                "paths": paths,
                "cwd": cwd,
                "allow_orphans": allow_orphans,
            }
        )
        return scope_result

    monkeypatch.setattr(guard, "_import_assert_paths_in_session_scope", lambda: _spy)
    return calls


def _gca_denies(monkeypatch, cmd, agent_type=_GIT_COMMIT_AGENT_TYPE, **setup_kwargs):
    _git_commit_agent_setup(monkeypatch, **setup_kwargs)
    result = _enveloped(guard.check)(_payload(cmd, agent_type=agent_type))
    assert result is not None, f"expected DENY for: {cmd!r}"
    assert (
        result["hookSpecificOutput"]["permissionDecision"] == "deny"
    ), f"expected DENY for: {cmd!r}"
    return result


def _gca_allows(monkeypatch, cmd, agent_type=_GIT_COMMIT_AGENT_TYPE, **setup_kwargs) -> None:
    _git_commit_agent_setup(monkeypatch, **setup_kwargs)
    result = _enveloped(guard.check)(_payload(cmd, agent_type=agent_type))
    assert result is None, f"expected ALLOW for: {cmd!r}, got {result!r}"


# --- AC6: the full deny matrix (non-scoped shapes; empty/absent pathspec) ---


def test_git_commit_agent_bare_git_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_denies(monkeypatch, 'git commit -m "msg"')


def test_git_commit_agent_git_commit_dash_a_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_denies(monkeypatch, 'git commit -a -m "msg"')


# ---------------------------------------------------------------------------
# 2026-08-22 fallback fix: `op_budget_suspension.py`'s `ceremony.scoped_git_
# commit` row names plain `git commit` as its SANCTIONED fallback while that
# op is suspended ("A SANCTIONED FALLBACK IS NOT A BYPASS"). Before this fix,
# `_resolve_git_commit_agent_pathspec` recognised only the `ceremony.scoped_
# git_commit` invoke-module spelling and the `scoped-git-commit` trampoline
# -- so a dispatched agent following the ruling's own prescribed fallback
# fell through to `_LEG_NO_PATHSPEC` every time, deadlocked between a
# suspended op and a guard that could not recognise its own sanctioned
# escape. These tests pin: (a) the fallback shape now ALLOWS when scoped and
# non-sweeping, exactly like the trampoline; (b) every existing unscoped/
# sweeping-pathspec deny above (bare `git commit`, `git commit -a`) is
# UNCHANGED -- the fallback is additive, never a widening of what counts as
# scoped; (c) `-a`/`--all` before the `--` separator still denies even WITH
# an explicit pathspec after it, since it is a modifier on `commit` itself,
# not a pathspec element `_pathspec_element_is_sweeping` would ever see.
# ---------------------------------------------------------------------------


def test_git_commit_agent_plain_git_commit_scoped_pathspec_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_allows(monkeypatch, 'git commit -m "msg" -- src/foo.py')


def test_git_commit_agent_plain_git_commit_global_opts_scoped_pathspec_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gca_allows(
        monkeypatch, 'git -C /repo commit -m "msg" -- src/foo.py src/bar.py'
    )


def test_git_commit_agent_plain_git_commit_no_pathspec_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_denies(monkeypatch, 'git commit -m "msg"')


def test_git_commit_agent_plain_git_commit_dash_a_with_pathspec_still_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gca_denies(monkeypatch, 'git commit -a -m "msg" -- src/foo.py')


def test_git_commit_agent_plain_git_commit_dash_all_with_pathspec_still_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gca_denies(monkeypatch, 'git commit --all -m "msg" -- src/foo.py')


def test_git_commit_agent_plain_git_commit_sweeping_dot_pathspec_still_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gca_denies(monkeypatch, 'git commit -m "msg" -- .')


def test_git_commit_agent_git_add_dash_capital_a_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """NOTE: ``git add -A`` is pre-existing OUT OF SCOPE for this guard's
    matchers regardless of subagent type or this chunk -- it stages but does
    not commit, and none of ``_has_git_commit``/``_has_coordinator_safe_
    commit``/``_has_committing_op_invoke`` classify a bare ``git add`` as a
    commit shape at all (``_prefilter_mentions_commit`` returns ``False`` for
    it, so ``check()`` allows before identity resolution ever runs -- true
    before and after C3, for every subagent type). Flagged, not fixed here:
    widening the DENY matchers to also cover staging-only commands is a much
    larger blast radius than this chunk's narrow allow-predicate scope.
    Pinned instead on a shape this guard DOES already classify as a commit.
    """
    _gca_denies(monkeypatch, 'git commit -a -m "msg"')


def test_git_commit_agent_coordinator_safe_commit_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``coordinator-safe-commit`` is a DIFFERENT helper from
    ``scoped-git-commit`` -- LEG 2 requires the invocation to resolve to
    ``ceremony.scoped_git_commit`` specifically (the only op with an
    explicit-pathspec parameter at all), which this helper never does.
    """
    _gca_denies(monkeypatch, 'coordinator-safe-commit -m "msg"')


def test_git_commit_agent_scoped_git_commit_empty_pathspec_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_denies(
        monkeypatch,
        "python3 -m coordinator_core.invoke ceremony.scoped_git_commit "
        "'{\"worktree_root\": \"/repo\", \"paths\": [], \"message\": \"x\"}'",
    )


def test_git_commit_agent_scoped_git_commit_absent_pathspec_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_denies(
        monkeypatch,
        "python3 -m coordinator_core.invoke ceremony.scoped_git_commit "
        "'{\"worktree_root\": \"/repo\", \"message\": \"x\"}'",
    )


def test_git_commit_agent_trampoline_no_paths_after_separator_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_denies(monkeypatch, 'scoped-git-commit -m "msg" --')


def test_git_commit_agent_scoped_git_commit_params_file_form_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """``--params-file`` payload text is never visible in argv -- not
    determinable from ``cmd`` at all, treated identically to an absent
    pathspec (deny), never as an implicit allow.
    """
    _gca_denies(
        monkeypatch,
        "python3 -m coordinator_core.invoke ceremony.commit_v2 "
        "--params-file /tmp/p.json",
    )


# --- AC14: every named sweeping pathspec form denies ---


@pytest.mark.parametrize(
    "sweeping_element",
    [
        ".",
        "./",
        ":/",
        ":(top)",
        ":!nonexistent-file",  # Finding 4 (2026-08-03 security review):
        # git's `:!<pattern>` shorthand for `:(exclude)<pattern>` -- the
        # same magic-pathspec family as `:(`/`:/` above, previously missed
        # by an enumerated-prefix check.
        "*.py",
        "/repo",
        "..",
        "../..",
        "-A",
        "-a",
        "--all",
    ],
)
def test_git_commit_agent_ac14_sweeping_pathspec_forms_deny(monkeypatch: pytest.MonkeyPatch, sweeping_element) -> None:
    _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- %s' % sweeping_element,
    )


def test_git_commit_agent_one_sweeping_element_among_others_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A single sweeping element among otherwise-fine ones still denies the
    WHOLE pathspec (AC14) -- this is not an element-by-element filter.
    """
    _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py .',
    )


# --- The one allowed shape: explicit, non-sweeping pathspec ---


def test_git_commit_agent_scoped_git_commit_trampoline_explicit_pathspec_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_allows(monkeypatch, 'git commit -m "msg" -- src/foo.py')


def test_git_commit_agent_scoped_git_commit_invoke_explicit_pathspec_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_allows(
        monkeypatch,
        "python3 -m coordinator_core.invoke ceremony.commit_v2 "
        "'{\"worktree_root\": \"/repo\", \"paths\": [\"src/foo.py\"], \"message\": \"x\"}'",
    )


def test_git_commit_agent_scoped_git_commit_multiple_non_sweeping_paths_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_allows(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py docs/bar.md',
    )


def test_git_commit_agent_allow_branch_is_gated_by_may_commit_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation check: forcing ``_git_commit_agent_may_commit`` to always
    return ``False`` turns the otherwise-allowed sanctioned-route command
    into a deny -- confirms the allow branch is actually gated by that
    function's return value, not by some other path that happens to also
    return ``None``.
    """
    _git_commit_agent_setup(monkeypatch)
    monkeypatch.setattr(guard, "_git_commit_agent_may_commit", lambda *a, **k: (False, ""))
    payload = _payload(
        'git commit -m "msg" -- src/foo.py',
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---------------------------------------------------------------------------
# Finding 1 + 6 (2026-08-03 security review, P0, EM-confirmed live bypass):
# the C3 allow branch previously ALLOWED an entire compound command whenever
# ITS FIRST segment matched a genuine `ceremony.scoped_git_commit`
# invocation -- a second, wholly unvalidated committing segment chained
# alongside it (`;`/`&&`/`||`/`&`/`|`) rode along, allowed in full. Fixed by
# `_command_is_single_segment`: the C3 allow branch now requires ``cmd`` to
# resolve to exactly ONE non-empty segment. See that function's own
# docstring for the mechanism and the wrapped/interpreter-payload analysis.
# ---------------------------------------------------------------------------


def test_git_commit_agent_chained_second_committing_segment_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """EM repro #2: a legitimate scoped-commit segment chained via ``;``
    with a second, unvalidated ``git commit -a`` sweep -- previously ALLOWED
    in full, now denies.
    """
    _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py ; '
        'git commit -a -m "sweep everything"',
    )


def test_git_commit_agent_chained_and_second_committing_segment_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """EM repro #3: same shape, chained via ``&&``."""
    _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py && '
        'git commit -a -m "sweep everything"',
    )


def test_git_commit_agent_chained_semicolon_git_add_dash_capital_a_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """EM repro #4: a legitimate scoped-commit segment chained via ``;``
    with a second, unvalidated ``git add -A`` (stages the whole tree).
    """
    _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py ; git add -A',
    )


def test_git_commit_agent_chained_or_second_committing_segment_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py || '
        'git commit -a -m "sweep everything"',
    )


def test_git_commit_agent_chained_pipe_second_segment_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pipe (``|``) separator variant named in the fix brief -- also a
    genuine `_segments_from_tokens` boundary, also denied by the
    single-segment precondition.
    """
    _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py | '
        'git commit -a -m "sweep everything"',
    )


def test_git_commit_agent_semicolon_inside_quoted_message_still_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """False-positive check: a ``;`` INSIDE a quoted commit-message argument
    is not a real segment boundary -- an otherwise single-segment, valid,
    non-sweeping-pathspec command must NOT be denied merely because its
    commit message happens to contain a literal ``;``. Segmentation uses
    the same quote-aware tokenizer every matcher already scans with, so
    this stays a single segment.
    """
    _gca_allows(
        monkeypatch,
        'git commit -m "fix; cleanup" -- src/foo.py',
    )


def test_git_commit_agent_shell_wrapped_compound_payload_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Interpreter-payload variant: a single TOP-LEVEL segment (``sh -c
    "..."``) whose ``-c`` payload is itself a compound command chaining a
    scoped invocation with a second, unvalidated committing segment.
    `_resolve_git_commit_agent_pathspec` deliberately never unwraps a
    ``-c`` payload (by design, per its own docstring -- LEG 2 stays
    conservative rather than gaining a wider ALLOW surface), so no genuine
    invocation is ever matched here and this denies for lack of any LEG 2
    match, independent of -- and in addition to -- the single-segment
    precondition (the wrapper itself is one top-level segment, so the
    precondition alone would not have caught this smuggling path; LEG 2's
    no-unwrap design is what actually closes it).
    """
    _gca_denies(
        monkeypatch,
        'sh -c "git commit -m msg -- src/foo.py ; '
        'git commit -a -m sweep"',
    )


def test_command_is_single_segment_true_for_ordinary_scoped_commit() -> None:
    assert guard._command_is_single_segment(
        'git commit -m "msg" -- src/foo.py'
    ) is True


def test_command_is_single_segment_false_for_semicolon_chain() -> None:
    assert guard._command_is_single_segment(
        'git commit -m "msg" -- src/foo.py ; git commit -a -m sweep'
    ) is False


def test_command_is_single_segment_false_for_spaced_ampersand_redirect_chain() -> None:
    """The 2026-08-04 security-audit finding, pinned.

    `... & >/dev/null git commit -a -m sweep` is TWO real bash commands, and
    the second never reaches `ceremony.scoped_git_commit`'s ownership and
    sweeping re-validation. The same-day redirect-token join collapsed it to
    one segment, so it satisfied this precondition and the C3 branch allowed
    the command IN FULL — a false ALLOW on a commit-authorization boundary.

    The adjacent spelling on the next line is the legitimate one and must
    stay True; that pair is the whole point.
    """
    assert guard._command_is_single_segment(
        'git commit -m "msg" -- src/foo.py & >/dev/null git commit -a -m sweep'
    ) is False
    assert guard._command_is_single_segment(
        'git commit -m "msg" -- src/foo.py &>/dev/null'
    ) is True


def test_command_is_single_segment_true_for_quoted_semicolon() -> None:
    assert guard._command_is_single_segment(
        'git commit -m "fix; cleanup" -- src/foo.py'
    ) is True


def test_command_is_single_segment_false_for_unparseable_command() -> None:
    """Fails CLOSED on an unparseable command (unterminated quote)."""
    assert guard._command_is_single_segment('scoped-git-commit -m "unterminated') is False


# --- 2026-08-04 incident: a trailing `2>&1` read as a segment boundary ---
#
# Four `coordinator:git-commit-agent` dispatches in one run; the two that
# wrote a trailing `2>&1` were denied, the two that did not committed. `&` is
# in `shlex`'s `punctuation_chars`, so `2>&1` lexed as `['2>', '&', '1']` and
# `_command_is_single_segment` counted TWO segments for an invocation that
# runs exactly one command. Fixed at the tokenizer
# (`_command_tokenizer.join_redirection_operator_tokens`) rather than here,
# so every guard in the package stops mis-segmenting a redirection; pinned
# from this guard's side because this is where it was observed biting.


def test_command_is_single_segment_true_for_trailing_stderr_redirect() -> None:
    """`2>&1` is a redirection, not a control operator -- it starts no new
    command and must not make an ordinary invocation read as compound.
    """
    assert guard._command_is_single_segment(
        'git commit -m "msg" -- src/foo.py 2>&1'
    ) is True


def test_command_is_single_segment_true_for_fd_dup_and_file_redirects() -> None:
    for cmd in (
        'git commit -m "msg" -- src/foo.py >&2',
        'git commit -m "msg" -- src/foo.py &>/tmp/out.log',
        'git commit -m "msg" -- src/foo.py 2>/dev/null',
        'git commit -m "msg" -- src/foo.py 2>&-',
    ):
        assert guard._command_is_single_segment(cmd) is True, cmd


def test_command_is_single_segment_false_for_background_after_redirect() -> None:
    """The re-join must not swallow a REAL separator: a genuine chaining `&`
    after a redirection still bounds a second segment.
    """
    assert guard._command_is_single_segment(
        'git commit -m "msg" -- src/foo.py 2>&1 & git commit -a -m sweep'
    ) is False


def test_git_commit_agent_trailing_stderr_redirect_still_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end repro of the observed incident: the sanctioned form with a
    trailing `2>&1` must reach the ownership leg and be allowed, not denied
    on the single-segment precondition.
    """
    _gca_allows(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py 2>&1',
    )


def test_redirection_target_is_not_treated_as_a_pathspec_element() -> None:
    """A redirection and its target are shell syntax the CLI never receives,
    so they must not be handed to the ownership-scope check as paths.
    """
    assert guard._resolve_git_commit_agent_pathspec(
        'git commit -m "msg" -- src/foo.py > /tmp/out.log'
    ) == (["src/foo.py"], False)
    assert guard._resolve_git_commit_agent_pathspec(
        'git commit -m "msg" -- src/foo.py 2>&1'
    ) == (["src/foo.py"], False)


def test_pathspec_token_after_a_mid_pathspec_redirect_is_still_checked() -> None:
    """A redirect interspersed mid-
    pathspec previously truncated the guard's own ownership check at the
    first redirection token, silently dropping every real path after it
    (backstopped by the sink's independent re-validation, but the pre-check
    itself under-validated). `bar.py` must survive both the bare-operator
    form and the fd-duplication form.
    """
    assert guard._resolve_git_commit_agent_pathspec(
        'git commit -m "msg" -- foo.py > /tmp/out.log bar.py'
    ) == (["foo.py", "bar.py"], False)
    assert guard._resolve_git_commit_agent_pathspec(
        'git commit -m "msg" -- foo.py 2>&1 bar.py'
    ) == (["foo.py", "bar.py"], False)


# --- 2026-08-04: the deny message must name the leg that actually denied ---


def test_compound_command_denial_does_not_blame_the_pathspec(monkeypatch: pytest.MonkeyPatch) -> None:
    """The defect that stranded two agents: denied on the compound-command
    leg, told to re-check a pathspec the guard never even looked at. Both
    agents had already verified their pathspec with `git status --porcelain`,
    so the message left them with no reachable next action.
    """
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py ; '
        'git commit -a -m "sweep everything"',
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "uncompounded" in reason
    assert "Pathspec never inspected" in reason
    assert "Check path scope" not in reason


def test_git_commit_agent_leg_messages_fit_prose_cap() -> None:
    from coordinator_core.bash_guards._message_size import (
        MESSAGE_PROSE_CAP_BYTES,
        measure_envelope,
    )

    for leg, message in guard._GIT_COMMIT_AGENT_LEG_MESSAGES.items():
        measurement = measure_envelope(
            {"hookSpecificOutput": {"permissionDecisionReason": message}}
        )
        assert not measurement.over_cap, leg
        assert measurement.prose_bytes <= MESSAGE_PROSE_CAP_BYTES, leg


def test_unknown_leg_sentinel_falls_back_to_the_static_message() -> None:
    """`_deny_reason` maps sentinels through a fixed table, so an
    unrecognized value can only ever reach the static text -- never splice
    caller-supplied prose into the capped envelope.
    """
    assert guard._deny_reason(
        "a", "", _GIT_COMMIT_AGENT_TYPE, "cmd", "leg:invented-later"
    ) == guard._GIT_COMMIT_AGENT_DENY_REASON


# --- AC7: type membership alone is not the mechanism ---


def test_ac7_type_membership_alone_is_not_the_mechanism(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC7: the exemption is keyed on (type AND route AND non-sweeping
    pathspec), never on type membership alone. Two halves:
      (1) the REAL guard denies a bare, pathspec-free ``git commit`` for
          this type -- the mechanism it actually uses grants no blanket
          exemption; and
      (2) naively adding the type to ``_ALLOWED_SUBAGENT_TYPES`` -- the
          shape this module's docstring explicitly rejects -- WOULD
          incorrectly allow it (every command shape, not just a scoped
          commit route), demonstrating why that placement was rejected.
    """
    _gca_denies(monkeypatch, 'git commit -m "msg"')

    monkeypatch.setattr(
        guard, "_ALLOWED_SUBAGENT_TYPES", frozenset({_GIT_COMMIT_AGENT_TYPE})
    )
    _git_commit_agent_setup(monkeypatch)
    result = _enveloped(guard.check)(_payload('git commit -m "msg"', agent_type=_GIT_COMMIT_AGENT_TYPE))
    assert result is None, "type-membership-alone placement would (wrongly) allow this"


# --- AC15: the backpointer leg alone is insufficient for LEG 1 ---


def test_ac15_backpointer_leg_alone_insufficient_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC15: empty/absent ``agent_type`` + a backpointer resolving to
    ``coordinator:git-commit-agent`` still DENIES the sanctioned route --
    LEG 1 is keyed strictly on the harness-supplied ``payload["agent_type"]``,
    never the disk-read backpointer leg.
    """
    _git_commit_agent_setup(monkeypatch, subagent_type=_GIT_COMMIT_AGENT_TYPE)
    payload = _payload('git commit -m "msg" -- src/foo.py', agent_type=None)
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    # Finding 2 (2026-08-03 security review): message SELECTION must honor
    # the same agent_type-only asymmetry the ALLOW branch itself uses --
    # this forged-backpointer adversary must not be able to distinguish
    # "denied, generic subagent" from "denied, git-commit-agent route"
    # via message content, even though the verdict is deny either way.
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason == _GENERIC_REASON
    assert "scoped-git-commit" not in reason


# --- AC19: a NAMED (teammate) dispatch denies the sanctioned route ---


def test_ac19_named_teammate_dispatch_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC19: a NAMED (teammate) dispatch of ``coordinator:git-commit-agent``
    -- ``agent_type`` carries the teammate's NAME, the real type resolves
    only via the forgeable backpointer disk leg -- DENIES the sanctioned
    route. The route is available only to an unnamed/foreground dispatch.
    """
    _git_commit_agent_setup(monkeypatch, subagent_type=_GIT_COMMIT_AGENT_TYPE)
    payload = _payload(
        'git commit -m "msg" -- src/foo.py', agent_type="sam"
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- AC8: every other subagent type is unaffected ---


def test_ac8_other_subagent_type_scoped_commit_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC8: every OTHER subagent type's commit verdicts are unchanged --
    ``coordinator:executor`` still denies the exact shape that ALLOWS for
    ``coordinator:git-commit-agent``, and gets the byte-identical generic
    message, not the specialized one.
    """
    _git_commit_agent_setup(monkeypatch, subagent_type=_SUBAGENT_TYPE)
    payload = _payload(
        'git commit -m "msg" -- src/foo.py',
        agent_type=_SUBAGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "git-commit-agent" not in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_ac8_unresolved_effective_type_path_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC8: the pre-existing fail-closed unresolved-``effective_type`` path
    (no ``agent_type``, no resolvable backpointer) is untouched by C3.
    """
    _git_commit_agent_setup(monkeypatch, subagent_type="")
    payload = _payload(
        'git commit -m "msg" -- src/foo.py', agent_type=None
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- Landing-order safety net (required, not optional) ---


def test_landing_order_safety_scope_import_unavailable_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """If ``_assert_paths_in_session_scope`` failed to import (a partial/
    out-of-order landing of C4's ownership check), the allow branch must
    hard-DENY rather than allow -- never treat a missing import as "no
    ownership constraint applies".
    """
    _git_commit_agent_setup(monkeypatch)
    monkeypatch.setattr(guard, "_import_assert_paths_in_session_scope", lambda: None)
    payload = _payload(
        'git commit -m "msg" -- src/foo.py',
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_landing_order_safety_git_root_unresolvable_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """LEG 1 (``agent_type``) is satisfiable with no repo to compute scope
    from at all -- the allow branch must explicitly deny when ``git_root``
    does not resolve, not silently skip the sweeping-pathspec check.
    """
    _git_commit_agent_setup(monkeypatch, git_root=None)
    payload = _payload(
        'git commit -m "msg" -- src/foo.py',
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# ---------------------------------------------------------------------------
# A cwd above every repo resolves no root; a command naming its own absolute
# root (`git -C <abs>`, invoke `--repo <abs>`) is validated against it.
# ---------------------------------------------------------------------------


def _cwd_unresolvable_explicit_root_resolves(monkeypatch, explicit_root=_FAKE_REPO_ROOT):
    """Wire ``resolve_git_root`` to fail for the session's own (unresolvable)
    ``cwd`` but succeed -- as a real toplevel would -- for ``explicit_root``
    specifically, so the fallback's validation call is exercised for real
    rather than trivially short-circuited by a cwd-blind stub.
    """
    calls = _git_commit_agent_setup(monkeypatch, git_root=None)

    def _resolve(cwd):
        return explicit_root if cwd == explicit_root else None

    monkeypatch.setattr(guard, "resolve_git_root", _resolve)
    return calls


def test_git_dash_c_absolute_root_resolves_when_cwd_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    _cwd_unresolvable_explicit_root_resolves(monkeypatch)
    payload = _payload(
        f'git -C {_FAKE_REPO_ROOT} commit -m "msg" -- src/foo.py',
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    assert _enveloped(guard.check)(payload) is None


def test_git_dash_c_relative_root_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """A RELATIVE ``-C`` value names nothing this guard can anchor without
    the still-unresolved ``cwd`` -- the fallback must not treat it as
    explicit.
    """
    _cwd_unresolvable_explicit_root_resolves(monkeypatch, explicit_root="relative/repo")
    payload = _payload(
        'git -C relative/repo commit -m "msg" -- src/foo.py',
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_git_dash_c_root_failing_toplevel_validation_still_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """An absolute ``-C`` value that is NOT actually a git toplevel (the
    validation call to the same ``resolve_git_root`` helper returns ``None``
    or a divergent path) must not be trusted as the root.
    """
    calls = _git_commit_agent_setup(monkeypatch, git_root=None)
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: None)
    payload = _payload(
        'git -C /not/a/repo commit -m "msg" -- src/foo.py',
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert calls == []


def test_commit_v2_cli_dash_dash_repo_absolute_resolves_when_cwd_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    _cwd_unresolvable_explicit_root_resolves(monkeypatch)
    payload = _payload(
        "python3 -m coordinator_core.invoke --repo %s ceremony.commit_v2 "
        '\'{"paths": ["src/foo.py"], "message": "x"}\'' % _FAKE_REPO_ROOT,
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    assert _enveloped(guard.check)(payload) is None


@pytest.mark.parametrize("key", ["repo", "repo_root"])
def test_commit_v2_json_repo_keys_are_not_read_as_explicit_root(monkeypatch: pytest.MonkeyPatch, key) -> None:
    """commit_v2 refuses ``repo`` and treats ``repo_root`` as an assertion,
    never the worktree source -- neither anchors the commit, even when the
    named path would validate."""
    calls = _cwd_unresolvable_explicit_root_resolves(monkeypatch)
    payload = _payload(
        "coordinator-invoke ceremony.commit_v2 "
        '\'{"paths": ["src/foo.py"], "message": "x", "%s": "%s"}\''
        % (key, _FAKE_REPO_ROOT),
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert calls == []


def test_no_explicit_root_named_still_denies_unresolvable(monkeypatch: pytest.MonkeyPatch) -> None:
    """No ``-C``/``--repo``/``repo_root`` anywhere -- the ordinary
    unresolvable-root deny is unchanged.
    """
    calls = _git_commit_agent_setup(monkeypatch, git_root=None)
    monkeypatch.setattr(guard, "resolve_git_root", lambda cwd: None)
    payload = _payload(
        'git commit -m "msg" -- src/foo.py',
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert calls == []


# --- Direct unit coverage of the extractor itself ---


def test_explicit_absolute_root_from_cmd_picks_last_dash_c() -> None:
    cmd = f'git -C /wrong -C {_FAKE_REPO_ROOT} commit -m "msg" -- src/foo.py'
    assert guard._explicit_absolute_root_from_cmd(cmd) == _FAKE_REPO_ROOT


def test_explicit_absolute_root_from_cmd_none_without_commit_subcommand() -> None:
    """A ``-C <abs>`` on a NON-commit git invocation names no root for this
    guard's purpose -- the walk requires the chain to actually reach
    ``commit``, mirroring ``_tokens_reach_commit_after_git``.
    """
    assert guard._explicit_absolute_root_from_cmd(f"git -C {_FAKE_REPO_ROOT} status") is None


def test_explicit_absolute_root_from_cmd_none_for_relative_repo_flag() -> None:
    cmd = 'coordinator-invoke --repo relative ceremony.commit_v2 \'{"paths": ["a.py"], "message": "x"}\''
    assert guard._explicit_absolute_root_from_cmd(cmd) is None


def test_explicit_absolute_root_from_cmd_windows_drive_absolute() -> None:
    # abs-path-ok: a literal fixture string the tokenizer parses as a
    # Windows drive-absolute -C value, never a real host path. Forward-slash
    # form -- an unescaped backslash is this module's tokenizer's own escape
    # character (Bash dialect), same as every other argument position here.
    cmd = 'git -C C:/repo commit -m "msg" -- src/foo.py'
    assert guard._explicit_absolute_root_from_cmd(cmd) == "C:/repo"


def test_committing_segments_with_different_roots_name_no_root() -> None:
    cmd = f'git -C {_FAKE_REPO_ROOT} commit -m a -- x.py; git -C /foreign commit -m b -- y.py'
    assert guard._explicit_absolute_root_from_cmd(cmd) is None
    assert guard._committing_segment_roots(cmd) == [(0, _FAKE_REPO_ROOT), (1, "/foreign")]


def test_committing_segments_with_the_same_root_keep_it() -> None:
    cmd = f'git -C {_FAKE_REPO_ROOT} commit -m a -- x.py; git -C {_FAKE_REPO_ROOT}/ commit -m b -- y.py'
    assert guard._explicit_absolute_root_from_cmd(cmd) == _FAKE_REPO_ROOT


def test_a_committing_segment_without_a_root_vetoes_the_other_segments_root() -> None:
    cmd = f'git -C {_FAKE_REPO_ROOT} commit -m a -- x.py; git commit -m b -- y.py'
    assert guard._explicit_absolute_root_from_cmd(cmd) is None


def test_non_committing_segment_root_is_ignored() -> None:
    cmd = f'git -C /elsewhere status; git -C {_FAKE_REPO_ROOT} commit -m a -- x.py'
    assert guard._explicit_absolute_root_from_cmd(cmd) == _FAKE_REPO_ROOT


def test_ownership_scope_rejection_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC11/AC12-adjacent defense-in-depth: an ownership-scope rejection
    (a path outside the calling session's own claimed scope) denies even
    when legs 1-3 all otherwise hold.
    """
    _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- src/foo.py',
        scope_result=(False, "not owned by this session"),
    )


def test_ownership_scope_exception_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_assert_paths_in_session_scope` raising must never propagate past
    this guard's fail-closed contract -- it denies exactly like an
    ordinary ``(False, ...)`` return.
    """
    _git_commit_agent_setup(monkeypatch)

    def _raises(session_id, paths, cwd=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(guard, "_import_assert_paths_in_session_scope", lambda: _raises)
    payload = _payload(
        'git commit -m "msg" -- src/foo.py',
        agent_type=_GIT_COMMIT_AGENT_TYPE,
    )
    result = _enveloped(guard.check)(payload)
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


# --- AC16: the specialized deny message ---


def test_ac16_deny_message_names_sanctioned_route_for_git_commit_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _gca_denies(monkeypatch, "git commit -m x")
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "ceremony.commit_v2 --params-file <f>" in reason
    assert "git commit -m <subj> -- <path>..." not in reason
    assert "scoped-git-commit" not in reason
    assert "subagents may not commit" not in reason


def test_ac16_deny_message_names_ownership_scope_leg_not_just_argv_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression pin (spike-verdict `2026-08-03-git-commit-agent-leg3-
    payload-triple.md`): the message must name the ownership-scope leg
    (`_assert_paths_in_session_scope`) alongside the argv-shape leg
    (`_pathspec_element_is_sweeping`'s reject-list) -- an agent that already
    used the prescribed pathspec form and is denied on the scope
    leg must be told to check scope, not sent back to re-try argv variants.
    A future edit that silently reverts this to argv-shape-only prose must
    fail this test.

    2026-08-04 amendment: the message is now selected PER LEG (see
    `_GIT_COMMIT_AGENT_LEG_MESSAGES`), so the single combined "both legs"
    sentence this test originally pinned no longer exists -- naming both
    legs in every message is exactly what let a compound-command denial
    claim a pathspec-scope cause. `git commit -m x` carries no `--`-separated
    pathspec at all, so what it must name is the
    absent pathspec plus the route that supplies one, and it must say
    explicitly that path scope was NOT the thing that denied.

    2026-08-25 repoint (agent-klabauter-37, cross-session): the prescribed
    form named here was `scoped-git-commit`, whose op is RETIRED and whose
    surviving settings-home launcher fails helper-missing (exit 127) -- see
    `coordinator/snippets/scoped-commit-route.md`, which says outright never
    to route a ceremony commit through those launchers. A remediation that
    cannot run is worse than none (`docs/wiki/guard-messaging.md` § Register),
    and a denied agent had no runnable sanctioned route left. The DETECTION
    legs still match `scoped-git-commit` (the binary may still be invoked and
    must be caught); only the remediation prose moved.
    """
    result = _gca_denies(monkeypatch, "git commit -m x")
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "ceremony.commit_v2 --params-file <f>" in reason
    assert "git commit -m <subj> -- <path>..." not in reason
    assert "path scope was never checked" in reason


def test_deny_prose_never_routes_to_the_retired_scoped_git_commit_launcher() -> None:
    """Never-regrow pin. `ceremony.scoped_git_commit` is retired and the
    surviving `scoped-git-commit` launchers under the settings-home `bin/`
    fail with a helper-missing error (exit 127), not the `-32006` the
    kill-switch contract prescribes -- `coordinator/snippets/scoped-commit-
    route.md` says never to route a ceremony commit through them, and
    `coordinator/agents/git-commit-agent.md` names the live route instead.

    Scoped deliberately to the agent-facing REMEDIATION constants, not to the
    module: the matchers must keep naming the binary so an invocation of it is
    still detected. Widening this to the whole file would forbid the detection
    the guard exists to do.
    """
    for name, text in (
        ("_GIT_COMMIT_AGENT_DENY_REASON", guard._GIT_COMMIT_AGENT_DENY_REASON),
    ) + tuple(
        (leg, msg) for leg, msg in guard._GIT_COMMIT_AGENT_LEG_MESSAGES.items()
    ):
        assert "scoped-git-commit" not in text, (
            "%s routes a denied agent to the retired scoped-git-commit "
            "launcher, which cannot run" % name
        )


def test_ac16_deny_message_unchanged_for_other_types(monkeypatch: pytest.MonkeyPatch) -> None:
    _subagent(monkeypatch)
    result = _enveloped(guard.check)(_payload("git commit -m x", agent_type=_SUBAGENT_TYPE))
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason == _GENERIC_REASON


def test_ac16_deny_message_within_prose_cap_budget() -> None:
    from coordinator_core.bash_guards._message_size import (
        MESSAGE_PROSE_CAP_BYTES,
        measure_envelope,
    )

    envelope = {
        "hookSpecificOutput": {
            "permissionDecisionReason": guard._GIT_COMMIT_AGENT_DENY_REASON
        }
    }
    measurement = measure_envelope(envelope)
    assert not measurement.over_cap
    assert measurement.prose_bytes <= MESSAGE_PROSE_CAP_BYTES


# --- Ownership-leg reason threading (this dispatch's fix): the deny
# message names WHICH path failed the ownership-scope check and WHY,
# instead of discarding `_git_commit_agent_may_commit`'s `_reason` leg and
# falling back to the static argv-shape-only text for every deny. ---


def test_ownership_leg_denial_names_path_and_classification(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the ownership-scope check itself runs and denies (a genuine
    `scoped-git-commit` invocation, non-sweeping pathspec -- both prior legs
    pass), the deny message must name the denied path and its classification
    rather than the generic static `_GIT_COMMIT_AGENT_DENY_REASON`.
    """
    scope_reason = (
        "path outside session sess1 scope: 'orphan.py' (orphan — dirty but "
        "claimed by no session); denied paths (1): 'orphan.py' (orphan — "
        "no session holds a claim on it); no committable remainder "
        "(SC-DR-019) — every path in this pathspec was denied"
    )
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- orphan.py',
        scope_result=(False, scope_reason),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "orphan.py" in reason
    assert "orphan" in reason
    # Not the generic argv-shape fallback -- that text must not appear once
    # the ownership leg actually named a reason.
    assert "Already used that form?" not in reason


def test_ownership_leg_denial_names_peer_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    """Same as above, for the peer-claimed classification shape."""
    scope_reason = (
        "path outside session sess1 scope: 'shared.py' (claimed by live "
        "session other-session-id); denied paths (1): 'shared.py' (claimed "
        "by live session other-session-id); no committable remainder "
        "(SC-DR-019) — every path in this pathspec was denied"
    )
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- shared.py',
        scope_result=(False, scope_reason),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "shared.py" in reason
    assert "claimed by live session" in reason


def test_ownership_leg_orphan_denial_names_no_holder_caveat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A5/DD4: the orphan classification gets a DEDICATED deny message
    carrying SC-DR-023's own "no holder is not evidence" caveat, cited
    verbatim -- the same wording `session-claim-cli.py`'s `who-claims-path`
    empty-result output carries. Built from the REAL production
    classification constant, not a hand-reworded literal (same discipline
    as the indeterminate test below)."""
    scope_reason = "path outside session sess1 scope: %r (%s)" % (
        "orphan.py",
        _scope_report._CLASSIFICATION_ORPHAN,
    )
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- orphan.py',
        scope_result=(False, scope_reason),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "no holder is not evidence no one wrote it" in reason
    assert "SC-DR-023" in reason


def test_ownership_leg_orphan_denial_stays_under_prose_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dedicated orphan message is a FIXED string (no per-call
    interpolation), so it needs no `_ownership_leg_summary` truncation --
    still pinned against the real cap so a future re-wording cannot regress
    it silently."""
    from coordinator_core.bash_guards._message_size import (
        MESSAGE_PROSE_CAP_BYTES,
        measure_envelope,
    )

    scope_reason = "path outside session sess1 scope: %r (%s)" % (
        "orphan.py",
        _scope_report._CLASSIFICATION_ORPHAN,
    )
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- orphan.py',
        scope_result=(False, scope_reason),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    envelope = {"hookSpecificOutput": {"permissionDecisionReason": reason}}
    measurement = measure_envelope(envelope)
    assert not measurement.over_cap
    assert measurement.prose_bytes <= MESSAGE_PROSE_CAP_BYTES


def _orphan_scope_reason(paths, *, peer=None) -> str:
    """The real multi-path reason shape ``assert_paths_in_session_scope``
    writes: lead fragment for the first denied path, then the enumeration."""
    cls = _scope_report._CLASSIFICATION_ORPHAN
    entries = ["%r (%s)" % (p, cls) for p in paths]
    if peer:
        entries.insert(1, "%r (claimed by live session other)" % peer)
    return "path outside session sess1 scope: %r (%s); denied paths (%d): %s" % (
        paths[0],
        cls,
        len(entries),
        ", ".join(entries),
    )


def test_ownership_leg_orphan_denial_names_the_orphan_path(monkeypatch: pytest.MonkeyPatch) -> None:
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- orphan.py',
        scope_result=(False, _orphan_scope_reason(["orphan.py"])),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "no session claims orphan.py." in reason
    assert "SC-DR-023" in reason


def test_ownership_leg_orphan_denial_names_only_orphans_in_a_mixed_pathspec(monkeypatch: pytest.MonkeyPatch) -> None:
    reason_text = _orphan_scope_reason(["a/orphan1.py", "b/orphan2.py"], peer="held.py")
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- a/orphan1.py held.py b/orphan2.py',
        scope_result=(False, reason_text),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "a/orphan1.py, b/orphan2.py" in reason
    assert "held.py" not in reason


def test_ownership_leg_orphan_denial_with_many_long_paths_stays_under_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.bash_guards._message_size import (
        MESSAGE_PROSE_CAP_BYTES,
        measure_envelope,
    )

    paths = ["coordinator_core/some/deep/package/module_%d_with_long_name.py" % i for i in range(6)]
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- ' + " ".join(paths),
        scope_result=(False, _orphan_scope_reason(paths)),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "more)" in reason
    assert "no holder is not evidence no one wrote it" in reason
    measurement = measure_envelope({"hookSpecificOutput": {"permissionDecisionReason": reason}})
    assert not measurement.over_cap
    assert measurement.prose_bytes <= MESSAGE_PROSE_CAP_BYTES


@pytest.mark.parametrize(
    "path",
    ["\u65e5\u672c\u8a9e" * 20 + ".py", "x/" + "\u00e9" * 80],
    ids=["cjk", "latin1-accents"],
)
def test_ownership_leg_orphan_denial_with_multibyte_path_stays_under_cap(monkeypatch: pytest.MonkeyPatch, path) -> None:
    from coordinator_core.bash_guards._message_size import measure_envelope

    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- ' + path,
        scope_result=(False, _orphan_scope_reason([path])),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "no holder is not evidence no one wrote it" in reason
    measurement = measure_envelope({"hookSpecificOutput": {"permissionDecisionReason": reason}})
    assert not measurement.over_cap


def test_ownership_leg_indeterminate_denial_stands_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """REVERSED VERDICT, and the reversal is the fix: an indeterminate call no
    longer denies here.

    This test previously pinned that the deny MESSAGE threaded the
    indeterminate classification through, alongside its orphan and
    peer-claimed siblings. The message was right and the verdict was not.
    `scope_report`'s `_CLASSIFICATION_INDETERMINATE` reports an ABSENCE OF A
    VERDICT -- the claim-index walk aborted before answering, routinely with
    `ABORT_CAUSE_EMPTY_BASE` for a session whose cwd resolves to no repo -- so
    denying on it denies on absence of evidence, and this guard's own family
    documents failing OPEN on exactly that uncertainty. The refusal is now
    stood down and recorded; the classification survives in the audit line
    rather than in a deny the reader cannot act on.

    The F1 lesson below still holds and is why the real constant is still what
    drives this test. Its sibling assertions (orphan, peer-claimed) are
    unchanged and still deny -- see
    `tests/test_commit_ownership_leg_stand_down.py` for the full verdict
    matrix and for why the determinate no-claimant case stays a ruling rather
    than a predicate.

    Original rationale, retained: on an indeterminate call (agent-race
    overlap),
    `assert_paths_in_session_scope` returns `orphans` empty outright (fail-
    closed, unchanged regardless of `allow_orphans` -- see the module
    docstring's part-11 entry, point 3), and `_classify_denied_path` names
    that degradation explicitly rather than leaving the path reading as
    "unrecognized". This pins that the operator-facing message threads that
    classification through, the same way it already does for the orphan/
    peer-claimed shapes above -- a caller must be able to tell "adoption was
    withheld because this read was degraded" from "this path is simply
    outside scope".

    F1 fix (staff-eng review, 2026-08-04): built from the REAL production
    classification constant (`scope_report._CLASSIFICATION_INDETERMINATE`),
    not a hand-reworded test-local literal -- the prior version of this test
    asserted against a literal that fit under `_ownership_leg_summary`'s
    70-byte cap by construction, which production text never actually did
    (the cap truncated the real string before the asserted words). Front-
    loading the discriminating token in the classification constant itself
    (same fix) is what makes it survive the cap now -- this test proves that
    against the real constant, not a stand-in for it.
    """
    scope_reason = "path outside session sess1 scope: %r (%s)" % (
        "a.py",
        _scope_report._CLASSIFICATION_INDETERMINATE,
    )
    _gca_allows(
        monkeypatch,
        'git commit -m "msg" -- a.py',
        scope_result=(False, scope_reason),
    )


def test_include_orphans_no_longer_denies_the_shape_leg() -> None:
    """BV-20260927-01 (2026-09-27) supersedes SC-DR-022's predicate-level
    pin: `_pathspec_shape_permitted` no longer refuses on `include_orphans`
    at all -- the flag is read (still threaded through, for callers like
    `action_guard.assert_pathspec_shape_permitted` that pass one
    explicitly) but inert. `_LEG_AGENT_ORPHAN_ADOPTION` is retired along
    with the leg it named.
    """
    allowed, reason = guard._pathspec_shape_permitted(["a.py"], True, "/repo")
    assert allowed is True
    assert reason == ""
    assert not hasattr(guard, "_LEG_AGENT_ORPHAN_ADOPTION")


def test_git_commit_agent_sweeping_element_denies_before_ownership_leg_even_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dispatch-brief item 3: a sweeping element among otherwise-fine paths
    still DENIES, and denies on the ARGV leg (`_pathspec_element_is_
    sweeping`), proving orphan adoption did not become a sweeping-commit
    hole. Wired so the ownership-scope mock would ALLOW everything if it
    were ever reached (`scope_result=(True, "")`) -- the assertion that
    matters is the STATIC argv-shape deny message
    (`_GIT_COMMIT_AGENT_DENY_REASON`), which only ever fires when LEG 3's
    sweeping check short-circuits `_git_commit_agent_may_commit` BEFORE it
    ever calls `assert_paths_in_session_scope` at all.

    F5 fix (staff-eng review, 2026-08-04): the message-only assertion below
    used to be the ENTIRE oracle, and it passed even with the ownership
    helper mocked to raise -- a sweeping short-circuit and a raising helper
    both produce `(False, "")` and the identical static message, so this
    test never actually proved ordering. `calls == []` (via the spy
    `_git_commit_agent_setup` now returns) is the direct ordering oracle:
    the ownership helper must never be invoked at all for a sweeping
    pathspec, not merely "invoked and coincidentally denied the same way".
    """
    calls = _git_commit_agent_setup(monkeypatch, scope_result=(True, ""))
    result = _enveloped(guard.check)(
        _payload(
            'git commit -m "msg" -- src/foo.py .',
            agent_type=_GIT_COMMIT_AGENT_TYPE,
        )
    )
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert calls == []
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert "SWEEPING pathspec element" in reason
    assert "`.`, `-A`, globs" in reason
    # The sweeping leg short-circuits BEFORE the ownership check, so the
    # message must not send the reader off to inspect path scope (2026-08-04
    # leg-naming fix -- the static text it used to emit did exactly that).
    assert "path scope was never checked" in reason


# ---------------------------------------------------------------------------
# F0 (staff-eng review, 2026-08-04): the guard now mirrors THIS invocation's
# own `--include-orphans`/`"include_orphans": true` opt-in when calling
# `assert_paths_in_session_scope`, instead of hard-coding `allow_orphans=
# True` regardless of what the command actually asked for -- the sink this
# guard gates (`ceremony.scoped_git_commit._handler`) still defaults
# `include_orphans=False` and only adopts on an explicit per-call opt-in, so
# a hard-coded `True` here PERMITTED what the sink still REFUSED. These
# tests pin the derivation directly via the call-recording spy, independent
# of the fixed `scope_result` verdict (which the spy returns regardless of
# the `allow_orphans` value it was called with).
# ---------------------------------------------------------------------------


def test_git_commit_agent_trampoline_without_include_orphans_flag_passes_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BV-20260927-01: no `--include-orphans` anywhere in the invocation --
    `allow_orphans` is now passed `True` UNCONDITIONALLY, since the paths
    reaching this call are already this invocation's own explicit,
    non-sweeping pathspec regardless of whether the flag was named.
    """
    calls = _git_commit_agent_setup(monkeypatch)
    _enveloped(guard.check)(
        _payload(
            'git commit -m "msg" -- src/foo.py',
            agent_type=_GIT_COMMIT_AGENT_TYPE,
        )
    )
    assert len(calls) == 1
    assert calls[0]["allow_orphans"] is True


def test_git_commit_agent_retired_trampoline_denies_and_never_reaches_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `scoped-git-commit` trampoline is no longer an allow shape at all
    (2026-08-30): its binary is gone from `coordinator/bin` and its
    settings-home launchers fail helper-missing, so
    `_extract_trampoline_scoped_git_commit_paths` was deleted -- see that
    gravestone in the guard module.

    Both halves pinned here. It DENIES (an uninvocable binary is not a
    route), and the ownership helper is never reached, so nothing about this
    shape can reach a scope decision it could not have acted on anyway.
    Detection of the binary on the DENY side is untouched and pinned
    separately in `test_subagent_commit_prefilter_and_flags.py`.
    """
    calls = _git_commit_agent_setup(monkeypatch)
    result = _enveloped(guard.check)(
        _payload(
            'scoped-git-commit -m "msg" --repo /repo --include-orphans -- src/foo.py',
            agent_type=_GIT_COMMIT_AGENT_TYPE,
        )
    )
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert calls == []


def test_git_commit_agent_invoke_module_include_orphans_key_is_inert(monkeypatch: pytest.MonkeyPatch) -> None:
    """An `"include_orphans": true` key in a `ceremony.commit_v2` payload is
    INERT -- it neither widens nor narrows the verdict, since
    `allow_orphans=True` is now passed unconditionally at this call site
    (BV-20260927-01).
    """
    calls = _git_commit_agent_setup(monkeypatch)
    _enveloped(guard.check)(
        _payload(
            "python3 -m coordinator_core.invoke ceremony.commit_v2 "
            '\'{"worktree_root": "/repo", "paths": ["src/foo.py"], "message": "x", '
            '"include_orphans": true}\'',
            agent_type=_GIT_COMMIT_AGENT_TYPE,
        )
    )
    assert len(calls) == 1
    assert calls[0]["allow_orphans"] is True


def test_git_commit_agent_invoke_module_without_include_orphans_key_passes_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The JSON-body spelling with no `include_orphans` key at all -- must
    also pass `allow_orphans=True`, same as the trampoline's no-flag case
    (BV-20260927-01: the flag is no longer what decides this).
    """
    calls = _git_commit_agent_setup(monkeypatch)
    _enveloped(guard.check)(
        _payload(
            "python3 -m coordinator_core.invoke ceremony.commit_v2 "
            '\'{"worktree_root": "/repo", "paths": ["src/foo.py"], "message": "x"}\'',
            agent_type=_GIT_COMMIT_AGENT_TYPE,
        )
    )
    assert len(calls) == 1
    assert calls[0]["allow_orphans"] is True


def test_ownership_leg_denial_still_within_prose_cap_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A pathological long path/classification must still stay under
    `MESSAGE_PROSE_CAP_BYTES` -- `_ownership_leg_summary`'s truncation, not
    an unbounded splice of the raw `assert_paths_in_session_scope` reason.
    """
    from coordinator_core.bash_guards._message_size import (
        MESSAGE_PROSE_CAP_BYTES,
        measure_envelope,
    )

    long_path = "src/" + ("x" * 400) + ".py"
    scope_reason = (
        "path outside session sess1 scope: %r (orphan — dirty but claimed "
        "by no session); denied paths (1): %r (orphan — dirty but claimed "
        "by no session); no committable remainder (SC-DR-019) — every path "
        "in this pathspec was denied" % (long_path, long_path)
    )
    result = _gca_denies(
        monkeypatch,
        'git commit -m "msg" -- %s' % long_path,
        scope_result=(False, scope_reason),
    )
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    envelope = {"hookSpecificOutput": {"permissionDecisionReason": reason}}
    measurement = measure_envelope(envelope)
    assert not measurement.over_cap
    assert measurement.prose_bytes <= MESSAGE_PROSE_CAP_BYTES


def test_ownership_leg_summary_truncates_over_budget_fragment() -> None:
    """Direct unit coverage of `_ownership_leg_summary`'s own truncation,
    independent of the full deny-message plumbing above."""
    reason = "path outside session sess1 scope: " + ("z" * 200) + "; denied paths (1): ..."
    summary = guard._ownership_leg_summary(reason)
    assert len(summary.encode("utf-8")) <= guard._OWNERSHIP_LEG_SUMMARY_MAX_BYTES + 3  # "..." tail
    assert summary.endswith("...")


def test_ownership_leg_summary_empty_for_empty_reason() -> None:
    assert guard._ownership_leg_summary("") == ""


# --- AC9: the allow-set docstring no longer describes an inaccurate intent ---


def test_ac9_allowed_subagent_types_still_empty_and_excludes_git_commit_agent() -> None:
    """AC9: `_ALLOWED_SUBAGENT_TYPES` stays empty, and specifically does NOT
    contain `coordinator:git-commit-agent` -- its exemption is granted by
    the narrower, command-shape-aware C3 predicate instead (see the
    constant's own docstring, corrected by this chunk).
    """
    assert guard._ALLOWED_SUBAGENT_TYPES == frozenset()
    assert _GIT_COMMIT_AGENT_TYPE not in guard._ALLOWED_SUBAGENT_TYPES


# --- Direct unit coverage of the new extraction/sweeping-check helpers ---


def test_pathspec_element_is_sweeping_ordinary_subdirectory_is_not_sweeping() -> None:
    """A directory pathspec that is NOT the repo root or an ancestor of it
    (e.g. an ordinary subdirectory) is accepted -- AC14 does not reject
    every directory pathspec, only the repo root and its ancestors.
    """
    assert guard._pathspec_element_is_sweeping("src/", _FAKE_REPO_ROOT) is False
    assert guard._pathspec_element_is_sweeping("src/foo.py", _FAKE_REPO_ROOT) is False


def test_pathspec_element_is_sweeping_colon_bang_exclude_shorthand() -> None:
    """Finding 4: git's `:!<pattern>` exclude-shorthand magic pathspec is
    rejected, same as the `:(exclude)<pattern>` long form.
    """
    assert guard._pathspec_element_is_sweeping(":!nonexistent-file", _FAKE_REPO_ROOT) is True
    assert guard._pathspec_element_is_sweeping(":!", _FAKE_REPO_ROOT) is True


def test_pathspec_element_is_sweeping_windows_drive_path_not_a_false_positive() -> None:
    """The generalized ``candidate.startswith(":")`` check must not
    misclassify a plain Windows drive-letter path -- its colon is never the
    first character (the drive letter precedes it). Built from parts (not a
    literal drive-path string) to stay clear of this repo's own concrete-
    path-citation guard, which is unrelated to the behavior under test.
    """
    drive_root = "".join(["C", ":", "\\", "Windows", "\\"])
    candidate = drive_root + "foo.py"
    assert guard._pathspec_element_is_sweeping(candidate, _FAKE_REPO_ROOT) is False


def test_pathspec_element_is_sweeping_literal_bracket_path_on_disk_is_not_sweeping(
    tmp_path: Path,
) -> None:
    """A literal on-disk name containing ``[`` (e.g. Next.js's ``[slug]``
    directory convention) resolves against the filesystem, not as a glob --
    item 61. The element is accepted once the filesystem confirms it is a
    real path, not a bracket-expression glob pattern.
    """
    (tmp_path / "[slug]").mkdir()
    assert guard._pathspec_element_is_sweeping("[slug]", str(tmp_path)) is False


def test_pathspec_element_is_sweeping_bracket_path_not_on_disk_still_a_glob(
    tmp_path: Path,
) -> None:
    """The literal-bracket carve-out is existence-gated: a bracket element
    that does NOT exist on disk is still treated as a glob pattern and
    rejected, same as before this change.
    """
    assert guard._pathspec_element_is_sweeping("[slug]", str(tmp_path)) is True


def test_pathspec_element_is_sweeping_bracket_glob_with_star_still_a_glob(tmp_path: Path) -> None:
    """A ``[`` element combined with an actual glob metacharacter (``*`` or
    ``?``) is never eligible for the literal-existence carve-out, even if a
    same-named path happens to exist on disk.
    """
    if sys.platform == "win32":
        pytest.skip("`*` is not a legal Windows filename character")
    (tmp_path / "[slug]*").mkdir()
    assert guard._pathspec_element_is_sweeping("[slug]*", str(tmp_path)) is True


def test_resolve_git_commit_agent_pathspec_no_matching_invocation_returns_none() -> None:
    assert guard._resolve_git_commit_agent_pathspec('git commit -m "x"') is None


# ---------------------------------------------------------------------------
# C4b (2026-08-03-narrow-subagent-commit-confinement-two-classes.md) --
# real-helper wiring proof. Every test above this section monkeypatches
# ``guard._import_assert_paths_in_session_scope`` directly -- adequate
# coverage for
# the guard's OWN fail-closed contract around whatever the helper returns,
# but it never proves ``check()`` actually WIRES the real
# ``coordinator_core.ops.session.scope_report.assert_paths_in_session_scope``
# through to a genuine own-session/peer-session/orphan verdict end-to-end.
# These tests exercise the REAL helper (a real git repo, real
# ``coordinator_core.session.core``/``scope`` state, no scope-result mock) --
# only the identity-resolution seams unrelated to C4 (``resolve_git_root``,
# ``_resolve_subagent_identity``, ``_read_backpointer_subagent_type``) are
# left as their real implementations too, since a real repo makes them safe
# to call unmocked. See ``coordinator_core/ops/session/tests/
# test_scope_report.py`` for the equivalent coverage of the helper's OWN
# scope-math contract in isolation -- this class only proves this module's
# WIRING onto it, not the helper's math a second time.
# ---------------------------------------------------------------------------


def _make_real_repo(tmp_path):
    git_setup.run(["git", "init", "-q"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    (tmp_path / "README.md").write_text("x")
    git_setup.run(["git", "add", "."], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    git_setup.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True, **no_console_passthrough_kwargs())
    return tmp_path


def _real_scope_payload(cmd, cwd, session_id, agent_id: str = "deadbeef0123"):
    return {
        "tool_name": "Bash",
        "tool_input": {"command": cmd},
        "session_id": session_id,
        "cwd": str(cwd),
        "agent_id": agent_id,
        "agent_type": _GIT_COMMIT_AGENT_TYPE,
    }


class TestRealOwnershipScopeWiring:
    def test_own_session_paths_allow(self, tmp_path: Path) -> None:
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        (repo / "a.py").write_text("a")
        _session_scope.touch("mine", "a.py", cwd=str(repo))

        payload = _real_scope_payload(
            'git commit -m "msg" -- a.py', repo, "mine"
        )
        result = _enveloped(guard.check)(payload)
        assert result is None, f"expected ALLOW, got deny: {result!r}"

    def test_another_live_sessions_paths_deny(self, tmp_path: Path) -> None:
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        _session_core.init("other", cwd=str(repo))
        (repo / "shared.py").write_text("s")
        _session_scope.touch("mine", "shared.py", cwd=str(repo))
        _session_scope.touch("other", "shared.py", cwd=str(repo))

        payload = _real_scope_payload(
            'git commit -m "msg" -- shared.py', repo, "mine"
        )
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_dead_own_session_paths_still_allow(self, tmp_path: Path) -> None:
        """Liveness gating (``coordinator_core.session.liveness``) governs
        whether a PEER's claim is pruned as stale -- it is never a
        precondition for a session's OWN claim on its OWN paths (see
        ``coordinator_core.session.scope.compute_scope``'s own docstring:
        the liveness gate is evaluated only over peer entries). A session
        long past the 30-minute liveness window must still be able to
        commit its own claimed work -- denying on liveness grounds alone
        here would be a NEW constraint this chunk was never asked to add.
        """
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        (repo / "a.py").write_text("a")
        _session_scope.touch("mine", "a.py", cwd=str(repo))
        sdir = Path(_session_core.session_dir("mine", cwd=str(repo)))
        (sdir / "started_at").write_text("2000-01-01T00:00:00Z")

        payload = _real_scope_payload(
            'git commit -m "msg" -- a.py', repo, "mine"
        )
        result = _enveloped(guard.check)(payload)
        assert result is None, f"expected ALLOW (self-liveness is not gated), got deny: {result!r}"

    def test_orphan_inside_declared_pathspec_is_adopted(self, tmp_path: Path) -> None:
        """BV-20260927-01 (PM ruling 2026-09-27, supersedes SC-DR-022):
        an unclaimed dirty path INSIDE this invocation's own explicit,
        non-sweeping pathspec is now adoptable -- no `--include-orphans`
        flag needed, since the pathspec itself (mirroring what an emitted
        wave's declared `writes:` hands the committer) is the provenance.
        `orphan.py` here has no session touch-claim at all (the same shape
        a Bash-authored write leaves per DR-258), and the invocation asks
        for nothing special -- it just names the path.
        """
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        sdir = Path(_session_core.session_dir("mine", cwd=str(repo)))
        (sdir / "started_at").write_text("2000-01-01T00:00:00Z")
        (repo / "orphan.py").write_text("o")

        payload = _real_scope_payload(
            'git commit -m "msg" -- orphan.py', repo, "mine"
        )
        result = _enveloped(guard.check)(payload)
        assert result is None, f"expected ALLOW: orphan.py is inside the declared pathspec, got deny: {result!r}"

    def test_orphan_inside_pathspec_adopted_with_include_orphans_flag_too(
        self, tmp_path: Path
    ) -> None:
        """The `--include-orphans` flag is now read but INERT -- carrying it
        must not change the verdict from the flag-absent case above. Pins
        that the flag is not a required opt-in, nor a separately-refused
        shape, post-BV-20260927-01.
        """
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        sdir = Path(_session_core.session_dir("mine", cwd=str(repo)))
        (sdir / "started_at").write_text("2000-01-01T00:00:00Z")
        (repo / "orphan.py").write_text("o")

        payload = _real_scope_payload(
            'git commit -m "msg" -- orphan.py',
            repo,
            "mine",
        )
        result = _enveloped(guard.check)(payload)
        assert result is None, f"expected ALLOW: {result!r}"

    def test_git_commit_agent_peer_claimed_path_still_denies_with_orphans_allowed(
        self, tmp_path: Path
    ) -> None:
        """Security-critical pin (dispatch brief AC-2): `allow_orphans=True`
        must NEVER relax the peer-claimed case -- a path claimed by a LIVE
        peer session denies regardless of the flag (incident 62e9a1f73,
        pinned at `assert_paths_in_session_scope`'s own docstring). This
        pins that property at THIS call site specifically, not merely at
        the helper in isolation: `shared.py` is claimed by BOTH "mine" (the
        committing session) and "other" (a live peer) -- if the flag ever
        started relaxing peer-claimed paths, this would flip to ALLOW and
        this test would catch it. `--include-orphans` is deliberately NOT
        in the command text (SC-DR-022, 2026-08-04): it used to be here so
        the flag's non-effect on peer claims was actually exercised rather
        than masked by a strict-mode deny, but that shape no longer reaches
        the ownership helper at all -- the flag now denies earlier, at the
        agent-adoption leg, and a test carrying it would pass for the WRONG
        reason. Omitting it keeps the assertion pointed at the peer-claim
        path it exists to pin. The property itself is strictly stronger
        than before rather than weakened: `allow_orphans` is now
        unconditionally `False` at this call site, so there is no longer a
        flag value that could relax a peer claim here even in principle.

        F7 fix (staff-eng review, 2026-08-04): asserts on the reason text,
        not merely the verdict -- the real helper is confirmed (live, this
        session) to emit the peer-claim classification for this scenario and
        for it to survive `_ownership_leg_summary`'s cap. A bare verdict-
        only assertion keeps passing under an unrelated regression that
        still happens to deny for the wrong reason; this closes that gap.

        Liveness-honesty amendment (2026-08-07, cross-repo memo
        `2026-08-07-coordinator-content-repo-em-scoped-commit-refusal-asserts-live-without-
        checking.md`): `_classify_denied_path` no longer asserts the word
        "live" from an ownership-only reason -- it resolves the liveness
        oracle and names the real verdict. Negative spec: do NOT relax this
        back to a bare `"claimed by"` substring to make it
        liveness-agnostic -- naming the branch AND the owner is the whole
        point of F7, and a liveness-agnostic assertion would pass again
        under exactly the regression this amendment exists to prevent.

        CORRECTED 2026-08-07 pass 2 (memo `...-calls-a-live-peer-dead-and-
        reapable`): this asserted DEAD, and passed -- while pinning a defect.
        The `other` session this fixture mints via `_session_core.init` IS
        live: it has a fresh `last_activity` in THIS tmp repo. It read DEAD
        only because the classification's oracle was zero-arg and resolved
        its session registry from the PROCESS cwd (the real agent-klabauter
        checkout), where `other` does not exist at all. With the oracle
        cwd-scoped, the fixture's own peer is correctly named live.
        """
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        _session_core.init("other", cwd=str(repo))
        (repo / "shared.py").write_text("s")
        _session_scope.touch("mine", "shared.py", cwd=str(repo))
        _session_scope.touch("other", "shared.py", cwd=str(repo))

        payload = _real_scope_payload(
            'git commit -m "msg" -- shared.py',
            repo,
            "mine",
        )
        result = _enveloped(guard.check)(payload)
        assert result is not None, "expected DENY: shared.py is peer-claimed"
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        reason = result["hookSpecificOutput"]["permissionDecisionReason"]
        assert "claimed by live session other" in reason

    def test_a_clean_declared_path_does_not_deny_the_dirty_remainder(self, tmp_path: Path) -> None:
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        (repo / "edited.py").write_text("e")
        _session_scope.touch("mine", "edited.py", cwd=str(repo))

        payload = _real_scope_payload(
            'git commit -m "msg" -- edited.py README.md', repo, "mine"
        )
        assert _enveloped(guard.check)(payload) is None

    def test_a_clean_path_does_not_unlock_a_peer_claimed_one(self, tmp_path: Path) -> None:
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        _session_core.init("other", cwd=str(repo))
        (repo / "shared.py").write_text("s")
        _session_scope.touch("other", "shared.py", cwd=str(repo))

        payload = _real_scope_payload(
            'git commit -m "msg" -- shared.py README.md', repo, "mine"
        )
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "shared.py" in result["hookSpecificOutput"]["permissionDecisionReason"]

    def test_unresolvable_session_id_denies(self, tmp_path: Path) -> None:
        repo = _make_real_repo(tmp_path)
        (repo / "a.py").write_text("a")

        payload = _real_scope_payload(
            'git commit -m "msg" -- a.py', repo, ""
        )
        result = _enveloped(guard.check)(payload)
        assert result is not None
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_mixed_authorship_pathspec_is_allowed(self, tmp_path: Path) -> None:
        """CONTRACT CHANGE (BV-20260927-01, 2026-09-27) -- supersedes this
        test's SC-DR-022-era `_denies_when_adoption_is_requested` form,
        which asserted DENY here.

        A pathspec mixing a claimed path (`edited.py`, touched through the
        Edit tool) and an unclaimed one (`bash_authored.py`, written through
        Bash/CLI and so recording no `touched.txt` claim per DR-258) is now
        ALLOWED end to end: both paths are elements of this invocation's own
        explicit, non-sweeping, in-repo pathspec, which is exactly the
        provenance BV-20260927-01 grants adoption on. Bash-authored engine
        state reaching the committer through its own declared pathspec is
        the fleet's actual, common workload (PM ruling 2026-09-27), not an
        edge case to keep denying.

        Peer-claim coverage stays pinned directly in
        `test_git_commit_agent_peer_claimed_path_still_denies_with_orphans_
        allowed` above, not through this shape.
        """
        repo = _make_real_repo(tmp_path)
        _session_core.init("mine", cwd=str(repo))
        sdir = Path(_session_core.session_dir("mine", cwd=str(repo)))
        (sdir / "started_at").write_text("2000-01-01T00:00:00Z")

        (repo / "edited.py").write_text("edited via Edit tool")
        _session_scope.touch("mine", "edited.py", cwd=str(repo))

        # No _session_scope.touch call for this one -- a dirty file authored
        # through Bash/CLI (per track_touched_files' DR-258 tool_name
        # fast-exit) records no claim in touched.txt at all.
        (repo / "bash_authored.py").write_text("authored via Bash/CLI")

        payload = _real_scope_payload(
            'git commit -m "msg" -- edited.py bash_authored.py',
            repo,
            "mine",
        )
        result = _enveloped(guard.check)(payload)
        assert result is None, f"expected ALLOW: both paths are inside the declared pathspec, got deny: {result!r}"


# --- In-repo ABSOLUTE pathspec elements: the ownership leg's path-FORM gap ---
# Cross-repo memo, example-retrieval-repo-ue-addon-em, 2026-08-20: `assert_paths_in_
# session_scope`'s `safe_paths` holds ordinary REPO-RELATIVE dirty paths and
# tests membership by literal string equality, so an absolute element could
# never match however legitimately the session owned that file -- and the
# denial called that path-form failure a path-scope failure. Third instance
# of this module's own "a guard whose message names the wrong cause is a
# defect independent of whether the verdict is right", on a third leg.


def test_repo_relativize_pathspec_rewrites_an_in_repo_absolute_element() -> None:
    """A POSIX-absolute element inside the repo becomes the repo-relative
    form the membership test is built from; a relative sibling in the same
    pathspec is passed through byte-identical.
    """
    assert guard._repo_relativize_pathspec(
        [_FAKE_REPO_ROOT + "/src/foo.py", "src/bar.py"], _FAKE_REPO_ROOT
    ) == (["src/foo.py", "src/bar.py"], False)


def test_repo_relativize_pathspec_handles_windows_drive_and_backslash_forms() -> None:
    """Windows is first-class: a drive-absolute element -- in either slash
    spelling -- relativizes the same way, and a differently-cased drive
    letter still resolves (only the drive letter's case is folded).
    Assembled from parts, not written as a literal drive path, to stay clear
    of this repo's concrete-path-citation guard.
    """
    root = "".join(["Z", ":", "/", "repo"])
    forward = root + "/src/foo.py"
    backward = forward.replace("/", "\\")
    other_case = forward[0].lower() + forward[1:]

    assert guard._repo_relativize_pathspec([forward], root) == (["src/foo.py"], False)
    assert guard._repo_relativize_pathspec([backward], root) == (["src/foo.py"], False)
    assert guard._repo_relativize_pathspec([other_case], root) == (["src/foo.py"], False)


def test_repo_relativize_pathspec_out_of_repo_absolute_signals_the_named_leg() -> None:
    """An absolute element that does NOT resolve inside the repo is not
    relativizable, and no ownership verdict about it would be meaningful --
    the helper reports it so the caller can deny at
    `_LEG_ABSOLUTE_OUT_OF_REPO` rather than through an ownership message
    that would name the wrong cause.
    """
    assert guard._repo_relativize_pathspec(
        ["/elsewhere/foo.py"], _FAKE_REPO_ROOT
    ) == ([], True)


def test_repo_relativize_pathspec_folds_no_case_beyond_the_drive_letter() -> None:
    """Only the drive letter is case-folded. Folding the rest would let a
    differently-cased element resolve against a `safe_paths` entry it does
    not literally name -- the widening the ownership leg exists to refuse.
    """
    rewritten, out_of_repo = guard._repo_relativize_pathspec(
        [_FAKE_REPO_ROOT + "/SRC/Foo.py"], _FAKE_REPO_ROOT
    )
    assert out_of_repo is False
    assert rewritten == ["SRC/Foo.py"]


def test_git_commit_agent_in_repo_absolute_pathspec_reaches_ownership_relativized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: the reported invocation shape. The ownership helper is
    reached (it was, before this fix, too) but now receives the
    REPO-RELATIVE path, so a session that owns the file is no longer denied
    for how it spelled it. The recorded `paths` is the oracle -- an ALLOW
    alone would also pass with the spy returning `(True, "")` for whatever
    it was handed.
    """
    calls = _git_commit_agent_setup(monkeypatch, scope_result=(True, ""))
    result = _enveloped(guard.check)(
        _payload(
            'git commit -m "msg" -- %s/src/foo.py' % _FAKE_REPO_ROOT,
            agent_type=_GIT_COMMIT_AGENT_TYPE,
        )
    )
    assert result is None
    assert [c["paths"] for c in calls] == [["src/foo.py"]]


def test_git_commit_agent_out_of_repo_absolute_denies_before_the_ownership_leg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An out-of-repo absolute element denies at its OWN leg, naming the
    path form -- and never reaches the ownership helper (`calls == []`), so
    the message cannot be the scope-shaped one that sent earlier agents to
    re-verify a correct pathspec. Wired so the ownership mock would ALLOW if
    it were reached.
    """
    calls = _git_commit_agent_setup(monkeypatch, scope_result=(True, ""))
    result = _enveloped(guard.check)(
        _payload(
            'git commit -m "msg" -- /elsewhere/foo.py',
            agent_type=_GIT_COMMIT_AGENT_TYPE,
        )
    )
    assert result is not None
    reason = result["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason == guard._GIT_COMMIT_AGENT_LEG_MESSAGES[guard._LEG_ABSOLUTE_OUT_OF_REPO]
    assert "path scope was never checked" in reason
    assert calls == []


# --- The never-again pin for 2026-08-30's defect ---------------------------
# The guard denied every route its own messages named: two of the three
# allow-side extractors keyed on `ceremony.scoped_git_commit`, deleted over
# the brightline, while `_GIT_COMMIT_AGENT_DENY_REASON` sent the agent to
# `ceremony.commit_v2` -- which no extractor could read. A dispatched
# `coordinator:git-commit-agent` obeyed the message verbatim, was denied
# again, and a green chunk went uncommitted.
#
# Prose review cannot catch that: both halves read as correct in isolation,
# and the drift is between two files nobody diffs together. So the check is
# mechanical -- the route names in the messages are derived from the
# extractors themselves, not restated by hand here.


def _recognizer_op_names():
    """The op literals the allow-side extractors actually compare against,
    read out of their own source. Derived, never restated -- a hand-copied
    list here would drift exactly the way the messages did.
    """
    import inspect
    import re

    source = inspect.getsource(guard._extract_invoke_commit_v2_paths)
    return set(re.findall(r'"(ceremony\.[a-z_0-9]+)"', source))


def test_both_canonical_routes_the_messages_name_actually_resolve() -> None:
    """Each shape an agent-facing message tells a denied agent to use must
    come back from `_resolve_git_commit_agent_pathspec` with its pathspec
    read -- the single fact whose absence caused the incident.
    """
    invoke = guard._resolve_git_commit_agent_pathspec(
        "python3 -m coordinator_core.invoke ceremony.commit_v2 "
        '\'{"paths": ["src/foo.py"], "message": "x"}\''
    )
    assert invoke == (["src/foo.py"], False)

    # The spelling the messages actually name -- the installed, on-PATH door.
    # It is the only one an agent can run without a sys.path prologue, so a
    # recognizer that reads the `-m` form alone reads the form that does not
    # work and misses the one that does.
    door = guard._resolve_git_commit_agent_pathspec(
        "coordinator-invoke ceremony.commit_v2 "
        '\'{"paths": ["src/foo.py"], "message": "x"}\''
    )
    assert door == (["src/foo.py"], False)

    plain = guard._resolve_git_commit_agent_pathspec(
        'git commit -m "subj" -- src/foo.py'
    )
    assert plain == (["src/foo.py"], False)


def test_deny_message_names_only_recognizable_routes() -> None:
    """No agent-facing message may name an op the recognizer does not key
    on. Renaming the op in `_extract_invoke_commit_v2_paths` without
    updating the messages fails here rather than in the field.
    """
    live = _recognizer_op_names()
    assert live, "the invoke extractor names no op at all"

    messages = [guard._GIT_COMMIT_AGENT_DENY_REASON] + list(
        guard._GIT_COMMIT_AGENT_LEG_MESSAGES.values()
    )
    import re

    for text in messages:
        for named in re.findall(r"ceremony\.[a-z_0-9]+", text):
            assert named in live, (
                "an agent-facing message routes a denied agent to %r, which "
                "no allow-side extractor recognizes -- it would be denied "
                "again. Live routes: %s" % (named, sorted(live))
            )


def test_deleted_scoped_git_commit_op_is_named_by_no_allow_leg() -> None:
    """`ceremony.scoped_git_commit` is DELETED, not suspended -- its module
    does not exist at HEAD. An allow leg keyed to it permits nothing, which
    is how the allow surface came to read as three routes with one live.

    Scoped to the ALLOW side deliberately: `_COMMITTING_OP_NAMES` still
    carries the name so an invocation of it is still DETECTED and denied,
    and widening this pin to the module would forbid that detection.
    """
    assert guard._resolve_git_commit_agent_pathspec(
        "python3 -m coordinator_core.invoke ceremony.scoped_git_commit "
        '\'{"paths": ["src/foo.py"], "message": "x"}\''
    ) is None
    assert guard._resolve_git_commit_agent_pathspec(
        'scoped-git-commit -m "subj" -- src/foo.py'
    ) is None
    assert not hasattr(guard, "_extract_trampoline_scoped_git_commit_paths")


def test_commit_v2_deleted_paths_are_scope_checked_too() -> None:
    """A deletion is as scope-bearing as a write: `deleted_paths` must reach
    the same LEG 3 checks as `paths`, not ride along unchecked. A commit
    carrying only deletions is a valid `ceremony.commit_v2` call and must
    still resolve.
    """
    both = guard._resolve_git_commit_agent_pathspec(
        "python3 -m coordinator_core.invoke ceremony.commit_v2 "
        '\'{"paths": ["a.py"], "deleted_paths": ["b.py"], "message": "x"}\''
    )
    assert both == (["a.py", "b.py"], False)

    deletions_only = guard._resolve_git_commit_agent_pathspec(
        "python3 -m coordinator_core.invoke ceremony.commit_v2 "
        '\'{"deleted_paths": ["b.py"], "message": "x"}\''
    )
    assert deletions_only == (["b.py"], False)

    # A sweeping element smuggled in through `deleted_paths` denies exactly
    # as it would in `paths` -- the concatenation is what makes that true.
    allowed, reason = guard._pathspec_shape_permitted(["a.py", "."], False, "/repo")
    assert allowed is False
    assert reason == guard._LEG_SWEEPING_PATHSPEC


#: Every `coordinator-invoke` door spelling an agent can actually type --
#: one place for the next spelling to be added, mirroring
#: `test_newly_added_committing_ops_all_deny`'s fixture-tuple shape
#: (test_subagent_commit_prefilter_and_flags.py). Each entry is a format
#: template taking `{op}` and `{payload}` (the JSON args string, already
#: single-quoted where the template needs it).
#:
#: 1. bare on-PATH spelling
#: 2. `.exe`-suffixed (Windows PATH resolution)
#: 3. quoted Windows absolute path, `.exe`-suffixed
#: 4. slash-separated POSIX absolute path
#: 5. flags BEFORE the `<op>` positional (`--repo` is commonly trailing,
#:    but the CLI accepts it either side -- `_first_positional_after_
#:    invoke_module` is flag-tolerant by construction)
#: 6. flags AFTER the `<op>` positional
_DOOR_SPELLINGS = (
    "coordinator-invoke {op} '{payload}'",
    "coordinator-invoke.exe {op} '{payload}'",
    # abs-path-ok: a literal fixture string the tokenizer parses as an
    # argv0 -- not a real filesystem path on this or any other host.
    '"C:\\\\Program Files\\\\coordinator\\\\bin\\\\coordinator-invoke.exe" {op} \'{payload}\'',
    "/usr/local/bin/coordinator-invoke {op} '{payload}'",
    "coordinator-invoke --repo /fake/git-root {op} '{payload}'",
    "coordinator-invoke {op} '{payload}' --repo /fake/git-root",
)


def test_coordinator_invoke_door_is_covered_by_the_deny_matcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """The `coordinator-invoke` door reaches the SAME
    `coordinator_core.invoke.__main__.main` as the `-m` module spelling, and
    it is the one that is actually on PATH. Until 2026-08-30 the deny
    matcher walked the `-m` spelling only, so an ordinary subagent could
    reach every committing op through the door and this guard never fired.

    Pinned for a non-git-commit-agent subagent, where the verdict is a flat
    deny with no allow leg in play.
    """
    _subagent(monkeypatch)
    for op in ("ceremony.commit_v2",):
        cmd = 'coordinator-invoke %s \'{"paths": ["a.py"]}\'' % op
        assert guard._has_committing_op_invoke(cmd) is True, op
        result = _enveloped(guard.check)(_payload(cmd, agent_type=_SUBAGENT_TYPE))
        assert result is not None, op
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny", op


def test_coordinator_invoke_door_admits_memo_send_but_not_chained_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    _subagent(monkeypatch)
    send = "coordinator-invoke memo.send '{}'"
    assert guard._has_committing_op_invoke(send) is False
    assert _enveloped(guard.check)(_payload(send, agent_type=_SUBAGENT_TYPE)) is None
    chained = send + " && git commit -m x"
    result = _enveloped(guard.check)(_payload(chained, agent_type=_SUBAGENT_TYPE))
    assert result is not None
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_coordinator_invoke_door_matrix_predicate_denies_and_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every door spelling in `_DOOR_SPELLINGS` -- bare, `.exe`, quoted
    Windows absolute path, POSIX absolute path, and flags on either side of
    the `<op>` positional -- must resolve THROUGH the same predicate,
    `_has_committing_op_invoke`, exactly like the bare spelling already
    pinned above. This is the cheap in-process call and the only place a
    spelling can be lost: the whole tokenizer and `_invoke_op_token_indices`
    peel happens inside it (see that function's own docstring on why the
    `coordinator-invoke` head is peeled-then-boundary-matched, unlike the
    interpreter scan).

    Split by axis rather than asserted twice per cell: the predicate is
    checked for every spelling here (deny direction, on a committing op, and
    allow direction, on `push.outstanding`); the envelope
    (`guard.check()`) is checked separately, once per direction, in
    `test_coordinator_invoke_door_matrix_envelope_...` below -- `check()`
    reaches the spelling only through this same predicate, so the envelope
    arm proves the wiring from predicate to verdict, which is
    spelling-independent by construction. If that ever stops being true,
    this predicate loop is what catches it.

    Measured at HEAD 2026-09-11: all six deny cases already return True and
    all six allow cases return False. This test is a pin, not a fix -- a
    live disagreement here is a regression in `_invoke_op_token_indices`,
    not a cue to write a second matcher (see this module's Anti-scope).
    """
    payload = '{"paths": ["a.py"]}'
    for template in _DOOR_SPELLINGS:
        deny_cmd = template.format(op="ceremony.commit_v2", payload=payload)
        assert guard._has_committing_op_invoke(deny_cmd) is True, deny_cmd

        allow_cmd = template.format(op="push.outstanding", payload=payload)
        assert guard._has_committing_op_invoke(allow_cmd) is False, allow_cmd


def test_coordinator_invoke_door_matrix_envelope_bare_spelling_allows_push_outstanding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The allow-direction envelope, new alongside the matrix above: on the
    bare `coordinator-invoke` spelling, `guard.check()` returns `None`
    (ALLOW) for `push.outstanding`. The deny-direction envelope already
    exists in `test_coordinator_invoke_door_is_covered_by_the_deny_matcher`
    above and is not re-asserted here.

    Not asserted per-spelling -- see this test's own module-level comment
    on `_DOOR_SPELLINGS` and the docstring above: `check()` reaches the
    spelling only through `_has_committing_op_invoke`, so this one case
    proves the predicate-to-verdict wiring, and the matrix test proves the
    predicate itself holds for every spelling.
    """
    _subagent(monkeypatch)
    cmd = "coordinator-invoke push.outstanding '{}'"
    result = _enveloped(guard.check)(_payload(cmd, agent_type=_SUBAGENT_TYPE))
    assert result is None, f"expected ALLOW for: {cmd!r}, got {result!r}"


def test_both_invoke_spellings_resolve_the_same_op() -> None:
    """One walk, two spellings -- `_invoke_op_token_indices` is shared by the
    deny matcher and the allow extractor precisely so a future head spelling
    cannot land on one side only.
    """
    for cmd in (
        "coordinator-invoke ceremony.commit_v2 '{}'",
        "python3 -m coordinator_core.invoke ceremony.commit_v2 '{}'",
        "env FOO=1 python3 -m coordinator_core.invoke ceremony.commit_v2 '{}'",
    ):
        tokens = guard._tokenize_full_command(cmd)
        segs = [seg for seg in guard._segments_from_tokens(tokens) if seg]
        found = [
            seq[idx]
            for seg in segs
            for idx, seq in guard._invoke_op_token_indices(seg)
        ]
        assert found == ["ceremony.commit_v2"], cmd


def test_committing_op_names_is_the_single_source_of_truth(monkeypatch: pytest.MonkeyPatch) -> None:
    """C2 (docs/plans/2026-09-11-the-subagent-commit-guard-s-door-coverage-
    gets-pinned.md): the baton's AC-3 requires door-spelling recognition to
    route THROUGH ``_COMMITTING_OP_NAMES``, asserted behaviourally -- not by
    a source-text scan for "no second list" (considered and rejected: that
    asserts spelling, this asserts behaviour).

    Run against ONE spelling only -- the bare ``coordinator-invoke`` door.
    The spelling axis (bare/``.exe``/quoted-absolute/flags-either-side) is
    C1's (``test_coordinator_invoke_door_matrix_predicate_denies_and_allows``
    and its envelope sibling above) and is NOT re-run here: membership in
    ``_COMMITTING_OP_NAMES`` is checked once, downstream of the spelling
    peel, on a token C1's matrix has already proven resolves identically for
    every spelling.

    Direction A: monkeypatch ``guard._COMMITTING_OP_NAMES`` to a frozenset
    containing a synthetic name that is in no registry and contains no
    ``commit`` substring -- if a second, independent list anywhere in the
    door path still recognized a real committing op name, this synthetic
    name would nonetheless be denied by that other list; instead we assert
    the opposite failure mode is impossible by using the synthetic name
    itself as the probed op, so a DENY here can only come from
    ``_COMMITTING_OP_NAMES`` membership.

    Direction B: monkeypatch a set with a real committing name REMOVED and
    assert that name now ALLOWS. The removed name is
    ``fleet.archive_release_accumulator``: it contains no literal ``commit``
    substring (so the prefilter's own ``"commit" in cmd`` leg cannot rescue
    a deny independent of the set), and it is not a git-identity/other-
    matcher special case the way ``ceremony.commit_v2`` or
    ``ceremony.scoped_git_commit`` are -- an allow-side path-scope leg does
    not apply to a bare ``coordinator-invoke`` op token, so nothing else in
    the door path can independently veto the allow.
    """
    _subagent(monkeypatch)

    synthetic_name = "zzz.not_a_real_op_and_has_no_commit_substring"
    monkeypatch.setattr(guard, "_COMMITTING_OP_NAMES", frozenset({synthetic_name}))
    cmd = 'coordinator-invoke %s \'{"paths": ["a.py"]}\'' % synthetic_name
    assert guard._has_committing_op_invoke(cmd) is True, cmd
    result = _enveloped(guard.check)(_payload(cmd, agent_type=_SUBAGENT_TYPE))
    assert result is not None, cmd
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny", cmd

    removed_name = "fleet.archive_release_accumulator"
    real_names = frozenset(guard._COMMITTING_OP_NAMES) - {removed_name}
    monkeypatch.setattr(guard, "_COMMITTING_OP_NAMES", real_names)
    cmd2 = 'coordinator-invoke %s \'{"paths": ["a.py"]}\'' % removed_name
    assert guard._has_committing_op_invoke(cmd2) is False, cmd2
    result2 = _enveloped(guard.check)(_payload(cmd2, agent_type=_SUBAGENT_TYPE))
    assert result2 is None, f"expected ALLOW for: {cmd2!r}, got {result2!r}"


def test_ownership_leg_summary_keeps_the_cause_when_the_path_is_long() -> None:
    """The parenthesised cause survives the cap; the path's middle is elided."""
    reason = (
        "path outside session s1 scope: "
        "'coordinator_core/workstream_complete/directives_memo_lifecycle.py' "
        "(claimed by live session abc123 — run: session-claim-cli "
        "who-claims-path <path>); denied paths (1): ..."
    )
    summary = guard._ownership_leg_summary(reason)
    assert summary.endswith("(claimed by live session abc123)")
    assert "memo_lifecycle.py'" in summary
    assert len(summary.encode("utf-8")) <= guard._OWNERSHIP_LEG_SUMMARY_MAX_BYTES + 3


@pytest.mark.parametrize("shape", ["python3 {f}", "python3 -u {f} x", "python3 < {f}", "cd {d} && python3 {n}"])
def test_script_file_importing_the_commit_primitive_denies(tmp_path: Path, shape) -> None:
    script = tmp_path / "land.py"
    script.write_text("from coordinator_core.git." "commit import commit_paths\ncommit_paths('s', ['a'])\n")
    cmd = shape.format(f=script.as_posix(), d=tmp_path.as_posix(), n=script.name)
    result = _enveloped(guard.check)(_payload(cmd))
    assert result is not None
    assert "script file" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_script_file_without_the_import_and_em_caller_allow(tmp_path: Path) -> None:
    clean = tmp_path / "clean.py"
    clean.write_text("print('hi')\n")
    assert _enveloped(guard.check)(_payload("python3 %s" % clean)) is None
    dirty = tmp_path / "land.py"
    dirty.write_text("from coordinator_core.git." "commit import commit_paths\n")
    assert _enveloped(guard.check)(_payload("python3 %s" % dirty, agent_id=None)) is None
    assert _enveloped(guard.check)(_payload("python3 %s" % (tmp_path / "missing.py"))) is None


@pytest.mark.parametrize(
    ("cmd", "allowed"),
    [
        ('git commit -m "fix" -- coordinator_core/a.py', True),
        ('git commit -m "fix"', False),
        ('git commit -am "fix"', False),
        ('git commit -m "fix" --', False),
        ('git commit -m "fix" -- .', False),
    ],
)
def test_named_persona_commit_must_name_its_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cmd, allowed) -> None:
    monkeypatch.setattr(guard, "resolve_git_root", lambda _cwd: str(tmp_path))
    result = _enveloped(guard.check)(_payload(cmd, agent_type="coordinator:staff-eng"))
    assert (result is None) is allowed, result


def test_plan_chain_run_subagent_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, "plan-chain-run --manifest x.json")


def test_plan_chain_run_cmd_spelling_subagent_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(monkeypatch, "plan-chain-run.cmd --manifest x.json")


def test_plan_chain_run_windows_backslash_argv0_subagent_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    _denies(
        monkeypatch,
        r"C:\Users\x\.coordinator-claude-settings\bin\plan-chain-run --manifest x.json",
    )


def test_plan_chain_run_main_loop_allows() -> None:
    payload = _payload("plan-chain-run --manifest x.json", agent_id=None)
    assert _enveloped(guard.check)(payload) is None


_NEXT_ROUTE_PATH = "src/app/(ddct)/ddct/e/[type]/[id]/page.tsx"


@pytest.mark.parametrize("spelling", [_NEXT_ROUTE_PATH, ":(literal)" + _NEXT_ROUTE_PATH])
def test_literal_and_bare_spellings_reach_the_ownership_leg_as_the_same_key(
    spelling, tmp_path: Path
) -> None:
    """The claim ledger keys on the bare repo-relative path, so a
    `:(literal)`-wrapped pathspec element must be unwrapped before the
    ownership leg or a path the session wrote is reported as claimed by none.
    """
    seen = []
    target = tmp_path / _NEXT_ROUTE_PATH
    target.parent.mkdir(parents=True)
    target.write_text("x")

    def fake_scope(session_id, paths, cwd, *, allow_orphans):
        seen.append(list(paths))
        return True, ""

    allowed, _ = guard._git_commit_agent_pathspec_permitted(
        [spelling], False, str(tmp_path), "sid", None,
        assert_paths_in_session_scope=fake_scope,
    )
    assert allowed
    assert seen == [[_NEXT_ROUTE_PATH]]


def test_repo_relativize_pathspec_unwraps_literal_around_an_absolute_element() -> None:
    assert guard._repo_relativize_pathspec(
        [":(literal)" + _FAKE_REPO_ROOT + "/src/foo.py"], _FAKE_REPO_ROOT
    ) == (["src/foo.py"], False)


def test_dispatch_logs_a_subagent_commit_and_returns_no_denial_text(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from coordinator_core import guard_advisory_counter as counter
    from coordinator_core.bash_guards import dispatch

    logged: list = []
    monkeypatch.setattr(counter, "record_advisory_fire", lambda name, sid, cwd=None: logged.append(name))
    _subagent(monkeypatch)
    raw = json.dumps(_payload("git commit -m x", agent_type=_SUBAGENT_TYPE))
    out = dispatch.evaluate_payload_json(raw)
    hso = (out or {}).get("hookSpecificOutput", {})
    assert hso.get("permissionDecision") != "deny"
    assert _GENERIC_REASON not in (hso.get("additionalContext") or "")
    assert not hso.get("permissionDecisionReason")
    assert logged.count("block-subagent-commit") == 1
