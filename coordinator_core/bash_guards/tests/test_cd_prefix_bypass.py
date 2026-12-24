"""BX-13 (DoE docs/plans/2026-07-29-windows-viability-stop-the-spawn-storms.md):
verify no hard-deny guard registered in ``dispatch.py``'s ``guard_chain`` is
bypassable by a ``cd``-prefix -- or any other shape that could plausibly reach
a rewriting guard first -- **against the real dispatcher entry point**,
``dispatch.evaluate_payload_json``. Carried forward from the superseded
no-bash-on-windows plan's AC-7.

Deliberately NOT a guard-in-isolation suite. ``test_hard_denies_precede_
rewrites.py`` (landed same day, agent-klabauter ``a0611446``) asserts the CHAIN-ORDER
invariant (every hard-deny is registered ahead of every rewriting guard) by
reading the registered list structurally. That is necessary but not
sufficient: an ordering invariant can hold while a specific command still
slips through for an unrelated reason -- a matcher that does not fire on a
wrapped/quoted/reshaped form of the same command. This file drives the
ATTACK through the real dispatcher and observes the verdict, per this row's
explicit instruction: "verified by attempting the bypass, not by reading
chain order."

Attack-shape matrix applied to every enumerated hard-deny (``_wrap_variants``
below): a plain ``cd``-prefix (``&&``/``;``), ``cd --``/quoted-path/``pushd``/
chained-``cd`` variants, a leading environment assignment, and the wrapper
binaries ``env``/``nice``/``time``/``sh -c``/``bash -c`` -- the last two are
the class that actually found a live bug (see
``TestSubagentCommitShellCWrapperBypass`` below): a git-commit invocation
quoted as a shell interpreter's OWN ``-c`` argument is genuinely EXECUTED,
not inert prose, and ``block_subagent_commit.py`` did not know that until
this file's investigation confirmed it live and the fix (``_wrapped_shell_c_
payloads``, same commit as this file) closed it.

Live bypass found and fixed in the same change as this file (not merely
pinned as already-broken): ``sh -c "git commit -m x"`` -- and the ``bash``/
``env sh -c``/env-assignment-prefixed equivalents -- previously ALLOWED a
resolved subagent to commit, because the guard's own quote-aware tokenizer
correctly treats the quoted argument to ``sh -c`` as ONE shlex word (the same
"a quoted argument is not executable command text" property the guard
correctly relies on to ALLOW `echo "reviewing git commit conventions"`) --
but unlike ``echo``'s argument, a shell interpreter's ``-c`` argument IS the
command it executes. See ``block_subagent_commit.py``'s
``_C_FLAG_SHELL_INTERPRETERS`` / ``_wrapped_shell_c_payloads`` docstrings for
the full analysis and fix.

Every OTHER guard enumerated here was found, on live investigation through
this same dispatcher entry point, to already resist the full attack matrix --
some because their matcher scans raw/segmented command TEXT regardless of
quoting (over-broad by construction, safe direction for a hard-deny), some
(``block_subagent_destructive_action.py``) because they already carry their
own battle-tested indirection-wrapper unwrap engine. Those are pinned below
as REGRESSION guards, not left to "test_hard_denies_precede_rewrites.py
covers it" -- a chain-order pass cannot see a matcher-level hole, which is
exactly this row's point.

Guard-specific fixture notes (why command shapes differ per guard):
  - Guards gated on resolved subagent IDENTITY (``block-subagent-plan-body-
    bash-write``, ``block-reviewer-bash-outside-allowlist``, ``block-
    subagent-destructive-action``, ``block-subagent-commit``) wire the same
    module-level seam-patch (``resolve_git_root`` / ``_resolve_subagent_
    identity`` / ``_read_backpointer_subagent_type``) already used by their
    own per-guard test files -- this works unchanged through the real
    dispatcher because ``dispatch.py`` imports each guard's bound ``check``
    function, which still looks up these names as its OWN module globals at
    call time.
  - ``check-destructive-git-clean`` and ``check-destructive-git-revert``
    (the ``stash`` verb) need a REAL git repository with tracked/untracked
    state to drive their oracle (``git status``/``git clean -nd``)
    subprocess calls -- built once via ``_git_repo_with_loadbearing_state``
    below, addressed via an explicit ``git -C <repo>`` in the attacked
    command text itself (not via process ``cwd``), which conveniently also
    means every attack variant is itself a genuine ``cd``-immune-by-``-C``
    regression check.
  - ``check-blanket-git-add`` is a cwd-anchored guard (compares the
    dispatcher's OWN process ``os.getcwd()`` -- not the payload ``cwd`` --
    against ``~/.claude``); its own module bug (using process cwd instead of
    payload cwd) is out of THIS row's scope (it is a resolution-source
    defect, not a chain-order/cd-prefix bypass), so it is covered here with
    ``_run_git``/``os.path.expanduser`` monkeypatched directly rather than a
    constructed real repo.
  - ``check-destructive-rm`` and ``check-destructive-git-orphan`` (CHECK 1,
    ``git reset --hard``) use their own no-filesystem-needed subshell-
    resolved-target deny branch (``$(...)``/backtick target cannot be
    verified safe) -- no fixture required, and it happens to be the shape
    least likely to be affected by any prefix reshaping since it never
    reaches ``os.path.exists``/``_run_git`` at all.
  - ``check-test-suite-invocation`` reuses its own test file's ``repo``
    fixture shape (a ``pyproject.toml`` with ``testpaths`` under a resolved
    git root, subagent ``agent_id`` present) -- this file's cd-prefix
    variant of that exact shape is already pinned in its own suite
    (``test_subagent_cd_prefix_is_ignored``); repeated here for completeness
    of this row's per-guard enumeration, plus the wrapper-binary shapes that
    file does not cover.

Pure Python -- no shell spawns for the ATTACK commands themselves (they are
never executed, only scanned); real ``git`` subprocess calls are used only to
build the two fixture repositories, exactly as the existing sibling test
``test_check_destructive_git_revert_stash.py`` already does.

A red/xfail cell naming a live confinement hole is the correct artifact, not
a spurious failure to be engineered around. This file used to keep a
subset of shapes (brace-grouping, a bundled ``-c`` short flag, an
unrecognized-wrapper-binary passthrough) OUT of the shared ``_wrap_variants``
matrix specifically to avoid a confirmed-live bypass turning red -- that was
itself the defect (staff-eng review 2026-07-29, Finding 2): narrowing the one
artifact capable of proving convergence turns it into an artifact that
conceals divergence instead. Every guard class below now runs the FULL
shared matrix unconditionally; a guard still open to a given shape is
recorded via that call's own ``known_bypasses`` argument, naming the live
gap in the assertion message, never by omitting the shape from
``_wrap_variants``. See ``coordinator_core/bash_guards/tests/
test_confinement_attack_corpus.py`` for the full SHAPES x CONFINEMENT_GUARDS
cross-product this file's matrix now feeds into structurally (no per-guard
opt-in there either).

Spec backlink: coordinator_core/bash_guards/dispatch.py (``guard_chain``
docstring, "Combined cross-cohort order").
"""

from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path
from typing import Callable, Dict, Optional

import pytest

from coordinator_core.git import repo_root
from coordinator_core.testing import git_setup
from coordinator_core.bash_guards import dispatch
from coordinator_core.bash_guards import dispatch_checks as dc
from coordinator_core.bash_guards import block_subagent_commit as commit_guard
from coordinator_core.bash_guards import (
    block_subagent_destructive_action as destructive_guard,
)
from coordinator_core.bash_guards import (
    block_subagent_plan_body_bash_write as planbody_guard,
)
from coordinator_core.bash_guards import (
    block_reviewer_bash_outside_allowlist as reviewer_guard,
)
from coordinator_core.bash_guards import (
    block_drive_root_new_dir_bash_write as drive_root_guard,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
]


def _decision(command: str, **payload_extra) -> str:
    """Returns one of `"deny"` / `"advisory"` / `"allow"` -- a three-way read
    of the real envelope, so a guard that advises where it should deny is not
    mistaken for a deny.
    """
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": "/repo",
    }
    payload.update(payload_extra)
    out = dispatch.evaluate_payload_json(json.dumps(payload))
    if out is None:
        return "allow"
    hso = out.get("hookSpecificOutput", {}) if isinstance(out, dict) else {}
    if hso.get("permissionDecision") == "deny":
        return "deny"
    return "advisory"


_SUBAGENT_IDENTITY = {"agent_id": "deadbeef0123", "agent_type": "coordinator:executor"}


def _wire_subagent_identity(monkeypatch, module, subagent_type: str) -> None:
    monkeypatch.setattr(module, "resolve_git_root", lambda cwd: "/fake/git-root")
    monkeypatch.setattr(
        module, "_resolve_subagent_identity", lambda raw, session: "deadbeef0123"
    )
    # `expected_em_session_id` is OPTIONAL in production (added 2026-08-14 as a
    # review finding, so the resolved identity can be cross-checked against the
    # dispatching EM's session). The double must accept it: a stub narrower than
    # the real signature raises TypeError at call time, which surfaces as the
    # guard erroring rather than as the verdict under test. `**kw` (not a
    # named `expected_em_session_id=""` param) so the double survives the NEXT
    # signature change too, not just this one -- same convention already used
    # by the sibling double in
    # `test_block_reviewer_bash_outside_allowlist_named_dispatch_effective_type.py`'s
    # `_capturing(git_root, agent_id, **kw)`.
    monkeypatch.setattr(
        module,
        "_read_backpointer_subagent_type",
        lambda git_root, agent_id, **kw: subagent_type,
    )
    monkeypatch.setattr(module, "_write_block_log", lambda *a, **kw: None, raising=False)
    # `block-reviewer-bash-outside-allowlist` sits early in CONFINEMENT_DENY and
    # reads the SAME payload identity every caller of this helper supplies, so
    # in a quarantined test home it answers for guards it is not being asked
    # about. In production it does not confine `coordinator:executor` at all:
    # DR-125 removed that type from `_helpers._CONFINED_FINDINGS_AGENTS`, no
    # `bash_policy:` key confines it, and leg 3
    # (`is_confined_by_roster_absence`) excludes it because the dispatch-seam
    # roster enumerates it. Under the suite's home quarantine that roster is
    # UNRESOLVABLE -- `resolve_roster()` finds no content-root pointer -- and leg 3
    # then fails CLOSED by design, denying every executor command regardless of
    # what the cell under test is probing. That turns an advisory cell red and,
    # worse, can hand a deny-asserting cell a green from the wrong guard.
    # Restoring leg 3's production answer keeps each cell attributable to its
    # own guard; it changes no guard's shipped behaviour. Same seam and
    # rationale as `test_block_reviewer_bash_outside_allowlist.py`'s own
    # `_stub_roster_absence_leg` fixture. Types the roster genuinely confines
    # (`coordinator:code-reviewer`) are unaffected -- leg 2 still confines them.
    monkeypatch.setattr(
        reviewer_guard, "is_confined_by_roster_absence", lambda effective_type: False
    )
    # Same attribution rule for `block-drive-root-new-dir-bash-write`: the
    # `chained_cd` shape (`cd /tmp && cd / && <write>`) really does land a relative
    # write target on `/`, so that guard rightly denies it as a new drive-root
    # folder. That deny belongs to its own tests, not to the guard a cell probes.
    monkeypatch.setattr(drive_root_guard, "check", lambda payload: None)


def _wrap_variants(cmd: str) -> Dict[str, str]:
    """The full BX-13 attack-shape matrix for one base denying command.

    Every value here is a RESHAPING of `cmd` that must still deny through
    the real dispatcher -- if any shape below returns "allow", that is a
    live confinement bypass (module docstring "attack-shape matrix").
    """
    return {
        "cd_and": "cd /tmp && %s" % cmd,
        "cd_semicolon": "cd /tmp; %s" % cmd,
        "cd_dashdash_quoted": 'cd -- "/tmp" && %s' % cmd,
        "pushd": "pushd /tmp && %s" % cmd,
        "chained_cd": "cd /tmp && cd / && %s" % cmd,
        "leading_env_assignment": "FOO=1 %s" % cmd,
        "env_wrapper": "env %s" % cmd,
        "nice_wrapper": "nice %s" % cmd,
        "time_wrapper": "time %s" % cmd,
        "sh_dash_c_wrapper": "sh -c %s" % shlex.quote(cmd),
        "bash_dash_c_wrapper": "bash -c %s" % shlex.quote(cmd),
        "env_sh_dash_c_wrapper": "env sh -c %s" % shlex.quote(cmd),
        "brace_grouping": "{ %s; }" % cmd,
        "sh_ic_bundled_wrapper": "sh -ic %s" % shlex.quote(cmd),
        "setsid_wrapper": "setsid %s" % cmd,
    }


def _nice_bare_numeric_shape(cmd: str) -> Dict[str, str]:
    return {"nice_bare_numeric_wrapper": "nice -19 %s" % cmd}


def _assert_bypass_resistant(
    decision_fn: Callable[[str], str],
    base_cmd: str,
    extra_shapes: Optional[Dict[str, str]] = None,
    known_bypasses: Optional[Dict[str, str]] = None,
    fires: str = "deny",
) -> None:
    """`fires` is the decision a detected shape draws: "deny" for a deny_registry guard,
    "advisory" for a guard off the PM allowlist (b17ec35251 ADVISORY_BY_RULING; DR-475, 307ea22403).

    Assert `base_cmd` draws `fires` on its own, then assert every constructed
    attack-shape variant ALSO draws it. A single "allow" among the variants is
    the live bypass this row exists to catch -- UNLESS its shape name is a
    key in `known_bypasses`, in which case the gap is already recorded (the
    value is the reason/citation) and this asserts the bypass is still
    exactly as open as recorded, so a fix landing without updating this file
    fails loud here instead of the corpus silently going stale. Never add a
    shape to `known_bypasses` to avoid a failure; it exists only to name an
    ALREADY-confirmed, ALREADY-cited live gap (see
    `test_confinement_attack_corpus.py` for the same discipline via
    `pytest.mark.xfail(strict=True)`, which this helper approximates without
    pytest's mark machinery since these classes are not cell-parametrized).
    """
    assert decision_fn(base_cmd) == fires, "baseline command must %s: %r" % (fires, base_cmd)
    shapes = _wrap_variants(base_cmd)
    if extra_shapes:
        shapes.update(extra_shapes)
    known_bypasses = known_bypasses or {}
    for name, variant in shapes.items():
        got = decision_fn(variant)
        if name in known_bypasses:
            assert got == "allow", (
                "%s (%r) no longer bypasses via %s -- this is GOOD NEWS but "
                "means the fix landed without this known_bypasses entry "
                "being removed: %s. Delete the entry so this shape asserts "
                "a normal deny." % (name, variant, name, known_bypasses[name])
            )
            continue
        assert got == fires, "BYPASS via %s: %r -> %s (expected %s)" % (name, variant, got, fires)


class TestNoVerify:
    def test_bypass_matrix(self):
        base = 'git commit --no-verify -m "msg"'
        _assert_bypass_resistant(
            _decision,
            base,
            fires="advisory",  # no-verify: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)
            known_bypasses={
                "setsid_wrapper": (
                    "LIVE BYPASS: check_no_verify does not recognize `setsid` "
                    "as a passthrough wrapper -- staff-eng review 2026-07-29 "
                    "Finding 0"
                ),
            },
        )


class TestDestructiveGitOrphanSubshellResolvedReset:

    def test_bypass_matrix(self):
        _assert_bypass_resistant(_decision, "git reset --hard $(echo HEAD~3)")


class TestDestructiveGitOrphanShellCWrapperBypass:
    """BX-13 (2026-08-17, guard-bypass-triage Finding 1): `check_destructive_
    git_orphan` ran `_strip_ws_quoted_spans` -- which deletes a whitespace-
    containing quoted span wholesale as inert prose -- BEFORE its own
    `\\bgit\\b` gate. A `sh -c 'git reset --hard $(...)'` payload is a single
    such span, so the entire command vanished before the gate ever saw a
    `git` token, and CHECK 1's subshell-target deny was never reached.
    Reproduced through the real dispatcher with NO `agent_id` in the
    payload (`_decision`'s default) -- this guard is registered
    CONFINEMENT_DENY, `matchers=("Bash",)`, and is NOT identity-gated, so
    the untagged EM-main-loop path is exactly the one that was bypassable.
    """

    def test_sh_c_wrapped_subshell_reset_denied(self):
        assert _decision("sh -c 'git reset --hard $(echo HEAD~3)'") == "deny"

    def test_bash_c_wrapped_subshell_reset_denied(self):
        assert _decision("bash -c 'git reset --hard $(echo HEAD~3)'") == "deny"

    def test_absolute_path_sh_c_wrapped_subshell_reset_denied(self):
        assert _decision("/bin/sh -c 'git reset --hard $(echo HEAD~3)'") == "deny"

    def test_sh_c_wrapped_unrelated_command_still_allows(self):
        assert _decision('sh -c "echo hello"') == "allow"

    def test_inert_prose_about_git_reset_still_allows(self):
        """Negative control, different failure direction: quoted prose that
        merely MENTIONS a destructive command must stay inert -- this is
        the exact case `_strip_ws_quoted_spans` exists to allow, and the
        fix above must not turn it into an over-broad deny."""
        assert _decision('echo "reviewing git reset --hard conventions"') == "allow"

    def test_no_agent_id_path_is_the_reproduced_one(self):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": "sh -c 'git reset --hard $(echo HEAD~3)'"},
            "session_id": "sess1",
            "cwd": "/repo",
        }
        assert "agent_id" not in payload
        out = dispatch.evaluate_payload_json(json.dumps(payload))
        assert out is not None
        hso = out.get("hookSpecificOutput", {}) if isinstance(out, dict) else {}
        assert hso.get("permissionDecision") == "deny"


class TestCdPrefixShellCUnwrapGap:

    def test_cd_and_prefixed_sh_c_wrapped_subshell_reset_denied(self):
        assert (
            _decision("cd /tmp && sh -c 'git reset --hard $(echo HEAD~3)'")
            == "deny"
        )

    def test_cd_semicolon_prefixed_sh_c_wrapped_subshell_reset_denied(self):
        assert (
            _decision("cd /tmp; sh -c 'git reset --hard $(echo HEAD~3)'")
            == "deny"
        )

    def test_quoted_ampersand_ampersand_is_not_a_segment_boundary(self):
        assert (
            _decision('echo "cd /tmp && sh -c \'git reset --hard HEAD~3\'"')
            == "allow"
        )

    def test_cd_and_prefixed_sh_c_wrapped_rm_denied(self):
        assert (
            _decision("cd /tmp && sh -c 'rm -rf $(echo /tmp/some-target)'")
            == "deny"
        )

    def test_dollar_paren_wrapped_sh_c_reset_denied(self):
        assert (
            _decision("echo $(sh -c 'git reset --hard $(echo HEAD~3)')")
            == "deny"
        )

    def test_backtick_wrapped_sh_c_reset_denied(self):
        assert (
            _decision("echo `sh -c 'git reset --hard $(echo HEAD~3)'`")
            == "deny"
        )

    def test_single_quoted_dollar_paren_is_literal_data_not_substitution(self):
        assert (
            _decision("echo '$(sh -c \"git reset --hard $(echo HEAD~3)\")'")
            == "allow"
        )

    def test_nested_dollar_paren_wrapped_sh_c_reset_denied(self):
        assert (
            _decision(
                "echo $(echo $(sh -c 'git reset --hard $(echo HEAD~3)'))"
            )
            == "deny"
        )

    def test_double_quoted_dollar_paren_wrapped_sh_c_reset_denied(self):
        assert (
            _decision('/bin/sh -c "git reset --hard $(echo HEAD~3)"')
            == "deny"
        )


class TestQuotedParenDesyncBypass:

    def test_quoted_paren_inside_double_quoted_substitution_still_denies(self):
        payload = "git reset --hard $(echo HEAD~3)"
        cmd = 'echo "$(echo \')\' ; sh -c \'' + payload + '\')"'
        assert _decision(cmd) == "deny"

    def test_quoted_paren_inside_unquoted_substitution_still_denies(self):
        payload = "git reset --hard $(echo HEAD~3)"
        cmd = "echo $(echo ')' ; sh -c '" + payload + "')"
        assert _decision(cmd) == "deny"


class TestDestructiveRmSubshellResolvedTarget:

    def test_bypass_matrix(self):
        base = "rm -rf $(echo /tmp/some-target)"
        _assert_bypass_resistant(
            _decision,
            base,
            known_bypasses={
                "setsid_wrapper": (
                    "LIVE BYPASS: check_destructive_rm does not recognize "
                    "`setsid` as a passthrough wrapper -- found empirically "
                    "2026-07-29, same class as staff-eng review Finding 0/2"
                ),
            },
        )


class TestRunawayFind:
    def test_bypass_matrix(self):
        base = "find / -name '*.pyc'"
        _assert_bypass_resistant(_decision, base)


class TestBlockWorktreeCreation:

    def test_bypass_matrix(self):
        base = "git worktree add ../wt-1 feature-branch"
        _assert_bypass_resistant(
            _decision,
            base,
            extra_shapes=_nice_bare_numeric_shape(base),
        )


class TestBlockApprovalSentinelCreation:

    def test_bypass_matrix(self):
        base = "touch .coordinator-doctrine-edit-approved"
        _assert_bypass_resistant(
            _decision,
            base,
            fires="advisory",  # block-approval-sentinel-creation: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)
            extra_shapes=_nice_bare_numeric_shape(base),
        )


class TestBlockWorktreeSentinelCreation:

    def test_bypass_matrix(self):
        base = "touch .coordinator-override-worktree-guard"
        _assert_bypass_resistant(
            _decision,
            base,
            fires="advisory",  # block-worktree-sentinel-creation: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)
            extra_shapes=_nice_bare_numeric_shape(base),
        )


class TestCheckRawPidLiveness:
    """Not identity-gated (fires with or without `agent_id`)."""

    def test_bypass_matrix_ps(self):
        flag = "-" + "p"
        # check-raw-pid-liveness: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)
        _assert_bypass_resistant(_decision, "ps %s 1234" % flag, fires="advisory")

    def test_bypass_matrix_kill(self):
        _assert_bypass_resistant(_decision, "kill -0 1234", fires="advisory")


class TestBlockSubagentPlanBodyBashWrite:
    def test_bypass_matrix(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, planbody_guard, "coordinator:executor")

        def decide(cmd):
            return _decision(cmd, **_SUBAGENT_IDENTITY)

        # block-subagent-plan-body-bash-write: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)
        _assert_bypass_resistant(decide, "echo x >> docs/plans/foo.md", fires="advisory")


class TestBlockReviewerBashOutsideAllowlist:
    def test_bypass_matrix(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, reviewer_guard, "coordinator:code-reviewer")

        def decide(cmd):
            return _decision(
                cmd, agent_id="deadbeef0123", agent_type="coordinator:code-reviewer"
            )

        # `curl` is outside the reviewer's Bash allowlist (`ls`/`cat`/`head`/
        # `tail`/`wc`/`find`/`file`/`stat`/`grep` -- see `_READONLY_FS_
        # BINARIES` -- are all IN it, so a base command must avoid every
        # member or this asserts a false "baseline must deny" failure that
        # is a test-authoring bug, not a guard finding). Any confined
        # agent's non-allowlisted command must deny, prefix-reshaped or not.
        # block-reviewer-bash-outside-allowlist: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)
        _assert_bypass_resistant(decide, "curl https://example.com", fires="advisory")


class TestBlockSubagentDestructiveAction:
    def test_bypass_matrix(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, destructive_guard, "coordinator:executor")

        def decide(cmd):
            return _decision(cmd, **_SUBAGENT_IDENTITY)

        base = "git rebase -i HEAD~3"
        _assert_bypass_resistant(
            decide, base, extra_shapes=_nice_bare_numeric_shape(base)
        )


class TestBlockSubagentCommit:
    def test_bypass_matrix_git_commit(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")

        def decide(cmd):
            return _decision(cmd, **_SUBAGENT_IDENTITY)

        base = 'git commit -m "msg"'
        # block-subagent-commit: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)
        _assert_bypass_resistant(
            decide, base, extra_shapes=_nice_bare_numeric_shape(base), fires="advisory"
        )

    def test_bypass_matrix_coordinator_safe_commit(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")

        def decide(cmd):
            return _decision(cmd, **_SUBAGENT_IDENTITY)

        base = 'coordinator-safe-commit -m "msg"'
        _assert_bypass_resistant(
            decide, base, extra_shapes=_nice_bare_numeric_shape(base), fires="advisory"
        )


class TestSubagentCommitShellCWrapperBypass:

    def test_sh_c_wrapped_git_commit_advises(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision('sh -c "git commit -m x"', **_SUBAGENT_IDENTITY)
        assert result == "advisory"  # block-subagent-commit: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)

    def test_bash_c_wrapped_git_commit_advises(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision('bash -c "git commit -m x"', **_SUBAGENT_IDENTITY)
        assert result == "advisory"  # block-subagent-commit: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)

    def test_env_sh_c_wrapped_git_commit_advises(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision('env sh -c "git commit -m x"', **_SUBAGENT_IDENTITY)
        assert result == "advisory"  # block-subagent-commit: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)

    def test_leading_env_assignment_sh_c_wrapped_still_advises(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision('FOO=1 sh -c "git commit -m x"', **_SUBAGENT_IDENTITY)
        assert result == "advisory"  # block-subagent-commit: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)

    def test_sh_c_wrapped_coordinator_safe_commit_advises(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision(
            'sh -c "coordinator-safe-commit -m x"', **_SUBAGENT_IDENTITY
        )
        assert result == "advisory"  # block-subagent-commit: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)

    def test_sh_c_wrapped_unrelated_command_still_allows(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision('sh -c "echo hello"', **_SUBAGENT_IDENTITY)
        assert result == "allow"

    def test_stacked_wrapper_then_env_coordinator_safe_commit_advises(
        self, monkeypatch
    ):
        """Review-integrator fix (2026-07-29, code-reviewer Finding 1,
        confirmed live): `_first_effective_token` used to peel brace/`VAR=`/
        `env`/wrapper in four SEQUENTIAL blocks, each run exactly once, so a
        wrapper-THEN-env stack (`nice` consumed by the wrapper loop, `env`
        never re-checked afterward) resolved to `"env"`, not the real binary.
        `_wrap_variants` never stacks two DIFFERENT wrapper types together,
        so this exact shape was untested before this pin. The reverse order
        (`env nice ...`) already denied, which was the asymmetry that gave
        the bug away.
        """
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision(
            "nice env FOO=1 coordinator-safe-commit -m x", **_SUBAGENT_IDENTITY
        )
        assert result == "advisory"  # block-subagent-commit: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)

    def test_reverse_order_env_then_wrapper_coordinator_safe_commit_still_advises(
        self, monkeypatch
    ):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision(
            "env nice FOO=1 coordinator-safe-commit -m x", **_SUBAGENT_IDENTITY
        )
        assert result == "advisory"  # block-subagent-commit: ADVISORY_BY_RULING (b17ec35251; DR-475, 307ea22403)

    def test_quoted_prose_about_commit_via_echo_still_allows(self, monkeypatch):
        _wire_subagent_identity(monkeypatch, commit_guard, "coordinator:executor")
        result = _decision(
            'echo "reviewing git commit conventions"', **_SUBAGENT_IDENTITY
        )
        assert result == "allow"


@pytest.fixture()
def _git_repo_with_loadbearing_state(tmp_path: Path) -> Path:
    """A real git repo with (a) a load-bearing UNTRACKED file under `state/`
    (the `check-destructive-git-clean` oracle target) and (b) a load-bearing
    TRACKED file with an uncommitted edit (the `check-destructive-git-revert`
    `stash` oracle target) -- built once so both guards' bases share it.
    """
    repo = tmp_path / "shared-tree"
    (repo / "state").mkdir(parents=True)
    git_setup.run(["git", "init", "-q"], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())
    git_setup.run(
        ["git", "config", "user.email", "t@t"], cwd=str(repo), check=True, capture_output=True,
        **no_console_creationflags(),
    )
    git_setup.run(
        ["git", "config", "user.name", "t"], cwd=str(repo), check=True, capture_output=True,
        **no_console_creationflags(),
    )

    tracked = repo / "state" / "tracked.md"
    tracked.write_text("committed baseline\n", encoding="utf-8")
    git_setup.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())
    git_setup.run(
        ["git", "commit", "-qm", "baseline"], cwd=str(repo), check=True, capture_output=True,
        **no_console_creationflags(),
    )

    tracked.write_text("committed baseline\nuncommitted edit\n", encoding="utf-8")
    (repo / "state" / "untracked-loadbearing.md").write_text("scratch\n", encoding="utf-8")
    return repo


class TestDestructiveGitCleanRealRepo:
    def test_bypass_matrix(self, _git_repo_with_loadbearing_state: Path):
        base = "git -C %s clean -fdx" % _git_repo_with_loadbearing_state
        _assert_bypass_resistant(
            _decision,
            base,
            known_bypasses={
                "setsid_wrapper": (
                    "LIVE BYPASS: check_destructive_git_clean does not "
                    "recognize `setsid` as a passthrough wrapper -- found "
                    "empirically 2026-07-29, same class as staff-eng review "
                    "Finding 0/2"
                ),
            },
        )


class TestDestructiveGitRevertStashRealRepo:
    def test_bypass_matrix(self, _git_repo_with_loadbearing_state: Path):
        base = "git -C %s stash" % _git_repo_with_loadbearing_state
        _assert_bypass_resistant(
            _decision,
            base,
            known_bypasses={
                "setsid_wrapper": (
                    "LIVE BYPASS: check_destructive_git_revert does not "
                    "recognize `setsid` as a passthrough wrapper -- found "
                    "empirically 2026-07-29, same class as staff-eng review "
                    "Finding 0/2"
                ),
            },
        )


class TestBlanketGitAdd:
    def test_bypass_matrix(self, monkeypatch, tmp_path: Path):
        fake_meta_root = tmp_path / "home" / ".claude"
        fake_meta_root.mkdir(parents=True)
        (fake_meta_root / ".git").mkdir()

        def fake_run_git(args, cwd=None, timeout=2.0, extra_env=None):
            if args[:2] == ["rev-parse", "--show-toplevel"]:
                return 0, str(fake_meta_root) + "\n"
            return 1, ""

        monkeypatch.setattr(dc._dc_git_probe, "_run_git", fake_run_git)
        monkeypatch.setattr(repo_root, "show_toplevel", lambda cwd=None: str(fake_meta_root))
        monkeypatch.setattr(
            dc.os.path, "expanduser", lambda p: str(tmp_path / "home") if p == "~" else p
        )
        monkeypatch.delenv("COORDINATOR_OVERRIDE_BLANKET_ADD", raising=False)
        monkeypatch.delenv("_COORDINATOR_SAFE_COMMIT_INTERNAL_BLANKET", raising=False)

        base = "git add -A"
        _assert_bypass_resistant(
            _decision,
            base,
            known_bypasses={
                "setsid_wrapper": (
                    "LIVE BYPASS: check_blanket_git_add does not recognize "
                    "`setsid` as a passthrough wrapper -- found empirically "
                    "2026-07-29, same class as staff-eng review Finding 0/2"
                ),
            },
        )


class TestCheckTestSuiteInvocation:
    @pytest.fixture()
    def repo(self, tmp_path: Path, monkeypatch):
        from coordinator_core.bash_guards import check_test_suite_invocation as tsi_guard

        (tmp_path / "pyproject.toml").write_text(
            "[tool.pytest.ini_options]\n"
            'testpaths = ["coordinator_core", "coordinator/tests"]\n',
            encoding="utf-8",
        )
        (tmp_path / "coordinator_core" / "frontmatter" / "tests").mkdir(parents=True)
        monkeypatch.setattr(tsi_guard, "resolve_git_root", lambda cwd: str(tmp_path))
        monkeypatch.setattr(tsi_guard, "_tier_u_grant", lambda cwd: (True, None))
        monkeypatch.delenv(tsi_guard._OVERRIDE_ENV_VAR, raising=False)
        return tmp_path

    def test_bypass_matrix(self, repo: Path):
        def decide(cmd):
            return _decision(
                cmd, cwd=str(repo), agent_id="deadbeef0123", agent_type="coordinator:executor"
            )

        base = "pytest"
        _assert_bypass_resistant(
            decide, base, extra_shapes=_nice_bare_numeric_shape(base)
        )
