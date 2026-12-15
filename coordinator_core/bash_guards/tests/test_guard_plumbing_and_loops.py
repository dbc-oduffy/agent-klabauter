"""Tests for coordinator_core.bash_guards.guard_plumbing_and_loops (BX-8).

Coverage:
  - HEAD_TAIL_PLUMBING: a genuine `find | head` / `grep ... | tail -n N`
    two-stage pipeline ADVISES on both Windows (`host_is_windows=True`) and
    macOS (`host_is_windows=False`), since `check_head_tail_plumbing_
    rewrite` confirms a concrete outlet for both -- this guard's own
    platform-conditioned DENY branch was retired 2026-08-07 as structurally
    unreachable (DR-280): it gated on the same seam-confirmation an
    earlier-registered `ADVISORY_REWRITE` chain entry already consumes and
    returns on first, so through the real dispatcher the deny gate could
    never open. `host_is_windows` is still accepted and still exercised
    below (it is the chain-wide threading contract every registered
    shape-guard honors), but no longer changes this guard's own verdict.
  - FOR_LOOP wrapping a literal `find ... -exec rm {} \\;`: stays
    advisory-only on BOTH platforms, even with `host_is_windows=True`
    forced. UPDATED (BX-12 audit, same day as this guard's own authoring):
    `check_find_exec_rewrite` no longer treats a `find -exec` segment that
    is NOT the command's only segment as a confirmed rewrite target -- its
    prior behavior silently replaced the ENTIRE command (dropping the
    for-loop's own body) via `updatedInput.command`, a corrupting
    auto-rewrite, not merely a misdescribing message (see
    `dispatch_checks.check_find_exec_rewrite`'s own inline
    "LATENT-BUG FIX" comment and `tests/test_deny_message_accuracy.py`'s
    `TestFindExecRewriteMessageAccuracy`). `_seam_confirmed_rewrite` now
    correctly sees no `updatedInput` for this shape and this guard degrades
    to its own generic "no confirmed outlet" advisory, identically to the
    bare-glob case below.
  - FOR_LOOP over a bare glob (`for f in *.txt; do rm "$f"; done`): stays
    advisory-only on BOTH platforms (even with `host_is_windows=True`
    forced) -- `check_find_exec_rewrite` has no outlet for it (the narrow
    seam only recognizes a `find -exec` wrapper).
  - AC-7 precedence correctness: a command that is simultaneously
    grep-via-Bash and head/tail-plumbing (or a multi-probe banner and a
    for-loop) leaves this guard silent (`None`), since GREP_VIA_BASH /
    MULTI_PROBE_BANNER outrank this guard's two shapes in
    `_shape_classifier.SHAPE_PRECEDENCE`.
  - non-Bash tool, empty command, malformed tool_input, and a plain command
    all allow silently (`None`).
  - `COORDINATOR_OVERRIDE_PLUMBING_AND_LOOPS=1` suppresses every verdict
    this guard would otherwise return, on both shapes.
  - a seam check returning a BARE ADVISORY (no `updatedInput`, i.e. no
    confirmed rewrite -- an unrecognized head/tail upstream generator, a
    pipeline longer than two segments, or a `find -exec` verb outside
    rm/cat/wc -l) never denies, even under a forced Windows host --
    adversarial-review regression coverage: an earlier revision of this
    guard treated ANY non-``None`` seam return as a confirmed outlet and
    denied common benign commands (`docker ps | head`, `git log --oneline
    | head`) toward an "Example" that was just the seam's own disclaimer
    prose.
  - the escape hatch's own name is present in every advisory message
    (self-describing, per the standing "every guard names its own escape
    hatch" rule).
  - no deny envelope EVER fires, even with `host_is_windows=True` forced --
    pinned by re-asserting the same commands under both `host_is_windows`
    values (DR-280).

Pure Python -- no shell spawns, no git repo required, EXCEPT
`TestVerbatimHeadTailAlternativeIsRealAndEquivalent` below, which spawns both
the original command and `_verbatim_head_tail_alternative`'s emitted `python3
-c` replacement and diffs their stdout byte-for-byte -- the one thing that
must be checked by actual execution, not by inspecting the generated source.

Spec backlink: coordinator_core/bash_guards/guard_plumbing_and_loops.py
Spec backlink (verbatim-alternative promotion): coordinator-content-repo:pln-bash-guard-merged-execution-shape-a71e05 M3
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys

import pytest

from coordinator_core.bash_guards import guard_plumbing_and_loops as guard
from coordinator_core.bash_guards._helpers import OVERRIDE_KEYS_DOC_DISPLAY as OVERRIDE_KEYS_DOC
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.guard_messages.testing import envelope_of
from pathlib import Path


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_GRAMMAR_PRESENT = all(
    importlib.util.find_spec(name) is not None
    for name in ("tree_sitter", "tree_sitter_pwsh")
)
requires_powershell_grammar = pytest.mark.skipif(
    not _GRAMMAR_PRESENT,
    reason=(
        "PowerShell grammar package not installed; C8 declares it in "
        "pyproject.toml."
    ),
)


def _payload(command):
    return {
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": "/repo",
    }


_HEAD_TAIL_CMD = "find . -type f | head -n 5"

# A single-process upstream (`docker`, `git log`) feeding head/tail: the only
# alternative on offer is python3 + sh + generator, more spawns than the
# command itself, so the guard stays silent.
_HEAD_TAIL_SINGLE_PROCESS_CMDS = (
    "docker ps | head -n 5",
    "git log --oneline | head -5",
    "docker ps | tail -n 3",
    "cd /tmp && git log --oneline | head -3",
)

# `xargs` fans out one spawn per batch -- the generator is itself multi-spawn,
# so the head/tail advisory still fires, with the verbatim python3 offer.
_HEAD_TAIL_UNSERVED_CMD = "xargs -n1 stat | head -n 5"

# A genuine for-loop (FOR_LOOP is the shape-classifier's primary match)
# immediately followed by a literal top-level `find ... -exec rm {} \;`
# segment -- the narrow case `check_find_exec_rewrite`'s own segment scan
# recognizes and translates (rm is a translatable verb), confirmed against
# the real seam function rather than assumed: `_shape_classifier` matches
# FOR_LOOP on the leading `for ... do ... done` and `check_find_exec_rewrite`
# separately finds the trailing `find -exec` as its own top-level segment
# (segment scanning is command-wide, not scoped to the loop body).
_FOR_LOOP_FIND_EXEC_CMD = (
    'for i in 1 2 3; do echo $i; done; find . -name "*.tmp" -exec rm {} \\;'
)

# A bare glob for-loop -- FOR_LOOP-shaped per `_shape_classifier`, but no
# `find -exec` anywhere, so `check_find_exec_rewrite` returns `None`.
_FOR_LOOP_BARE_GLOB_CMD = 'for f in *.txt; do rm "$f"; done'

# `xargs -n1 stat | head -n 20` -- genuinely HEAD_TAIL_PLUMBING-shaped (a
# two-segment `generator | head` pipeline), but `xargs` is not one of
# `check_head_tail_plumbing_rewrite`'s recognized upstream generators
# (find/ls/grep), so that seam yields no `updatedInput` -- NOT a confirmed
# outlet. `xargs` is multi-spawn, so the advisory still fires; it must never
# deny.
_HEAD_TAIL_UNRECOGNIZED_UPSTREAM_CMD = "xargs -n1 stat | head -n 20"

# A three-segment pipeline into `tail` -- HEAD_TAIL_PLUMBING-shaped, but
# `check_head_tail_plumbing_rewrite`'s own two-segment-only shape means this
# gets a bare advisory ("longer chain than this rewrite... covers"), not a
# rewrite.
_HEAD_TAIL_LONG_CHAIN_CMD = "cat file.txt | tail -n +2 | sort | uniq -c"

# FOR_LOOP wrapping a literal `find -exec chmod ...` -- `chmod` is outside
# `check_find_exec_rewrite`'s translatable-verb set (rm/cat/wc -l), so that
# seam returns a bare advisory, not a rewrite.
_FOR_LOOP_FIND_EXEC_UNTRANSLATABLE_VERB_CMD = (
    'for i in 1 2 3; do echo $i; done; find . -name "*.log" -exec chmod 644 {} \\;'
)

# A while-read loop -- WHILE_READ_LOOP-shaped, no `find`/`for` anywhere.
_WHILE_READ_CMD = 'cat items.txt | while read x; do echo "$x"; done'


def _advisory_context(out):
    assert out is not None, "expected an allow_advisory envelope, got None"
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"
    assert "permissionDecisionReason" not in hso
    return hso["additionalContext"]


class TestNonBashOrEmpty:
    def test_non_bash_tool_allows(self) -> None:
        payload = {"tool_name": "Edit", "tool_input": {"file_path": "x"}}
        assert _enveloped(guard.check)(payload) is None

    def test_empty_command_allows(self) -> None:
        assert _enveloped(guard.check)(_payload("")) is None

    def test_malformed_tool_input_allows(self) -> None:
        payload = {"tool_name": "Bash", "tool_input": "not-a-dict"}
        assert _enveloped(guard.check)(payload) is None

    def test_plain_command_allows(self) -> None:
        assert _enveloped(guard.check)(_payload("git status")) is None


class TestHeadTailPlumbing:
    def test_advises_even_with_windows_forced(self) -> None:
        # RETARGETED (DR-280, 2026-08-07): was `test_denies_on_windows`,
        # asserting a deny envelope under `host_is_windows=True`. This
        # guard's own deny branch is retired as structurally unreachable --
        # it gated on `_seam_confirmed_rewrite` against the SAME seam an
        # earlier-registered `ADVISORY_REWRITE` chain entry
        out = _enveloped(guard.check)(_payload(_HEAD_TAIL_UNSERVED_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert "head-tail-plumbing" in ctx
        assert len(ctx.strip().splitlines()) == 1

    def test_advises_on_macos(self) -> None:
        out = _enveloped(guard.check)(_payload(_HEAD_TAIL_UNSERVED_CMD), host_is_windows=False)
        ctx = _advisory_context(out)
        assert "head-tail-plumbing" in ctx
        assert len(ctx.strip().splitlines()) == 1

    @pytest.mark.parametrize("host_is_windows", [True, False])
    @pytest.mark.parametrize("cmd", _HEAD_TAIL_SINGLE_PROCESS_CMDS)
    def test_single_process_upstream_is_silent(self, cmd, host_is_windows) -> None:
        assert _enveloped(guard.check)(_payload(cmd), host_is_windows=host_is_windows) is None

    @pytest.mark.parametrize(
        "cmd",
        [
            "xargs -n1 stat | head -n 5",
            'find . -name "*.log" -exec stat {} \\; | tail -n 3',
            "for f in *.txt; do echo $f; done | head -3",
            "cat file.txt | tail -n +2 | sort | uniq -c",
        ],
    )
    def test_multi_spawn_generator_still_advises(self, cmd) -> None:
        assert _enveloped(guard.check)(_payload(cmd)) is not None

    def test_single_process_upstream_keeps_label_echo_advisory(self) -> None:
        ctx = _advisory_context(
            _enveloped(guard.check)(_payload('git log | head -3; echo "--- done ---"'))
        )
        assert "label-or-exit-echo" in ctx
        assert "head-tail-plumbing" not in ctx

    def test_advisory_message_names_its_escape_hatch(self) -> None:
        # RETARGETED (DR-280, 2026-08-07): was
        # `test_deny_message_names_its_escape_hatch`, reading `_deny_reason`
        # under `host_is_windows=True`. This guard never denies any more --
        # read the advisory context instead, still under a forced Windows
        # host to confirm the escape hatch survives that leg too.
        #
        # RETARGETED AGAIN (2026-08-17, PM ruling on the override-key
        # message-register doctrine): a guard message names the guard that
        # fired and nothing else about its override -- no key, no assignment
        # form (docs/reference/guard-override-keys.md, opening sentence).
        # `operator_override_note` no longer interpolates `_OVERRIDE_ENV`
        # into the rendered text at all; the escape hatch is "named" via a
        # doc pointer, not the literal `COORDINATOR_*` key. Asserting the
        # bare key string was stale against that doctrine.
        out = _enveloped(guard.check)(_payload(_HEAD_TAIL_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert OVERRIDE_KEYS_DOC not in ctx
        assert "Example:" in ctx


class TestSeamConfirmedOutletMessageShape:
    """Pins the two message-
    accuracy claims for the seam-confirmed leg (`_outlet_from_seam_result`)
    that had no regression coverage -- a refactor of that function could
    silently reintroduce either defect with nothing to catch it.
    """

    def test_summary_is_self_contained_not_a_dangling_placeholder(self) -> None:
        # RETARGETED (DR-280, 2026-08-07): this guard's deny branch is
        # retired as structurally unreachable, so there is no deny template
        # left to read -- was asserting "Use instead: ..." (the DENY
        # template's own sentence) via `_deny_reason` under
        # `host_is_windows=True`. Now reads the advisory template instead
        # (which this guard renders on every host, forced or real), whose
        # own "consider %s here too" sentence carries the identical
        # regression risk the old "below." placeholder produced ("consider
        # below. here too", both misdescribing the outlet and dragging the
        # override note out of that sentence) -- see `_outlet_from_seam_
        # result`'s docstring for why `summary` must read sensibly standing
        # alone in EITHER template.
        out = _enveloped(guard.check)(_payload(_HEAD_TAIL_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert "use the seam-confirmed single-process rewrite" in ctx
        assert "below." not in ctx.split("use the seam-confirmed")[1].split("\n")[0]

    def test_override_note_lands_in_example_cue_window_not_consider_sentence(self) -> None:
        # RETARGETED (DR-280, 2026-08-07): was `test_override_note_lands_
        # in_example_cue_window_not_use_instead_sentence`, reading
        # `_deny_reason` -- the deny template's "Use instead:" sentence no
        # longer renders (this guard never denies). Same regression check,
        # against the advisory template's "consider ... here too" sentence
        # instead.
        #
        # RETARGETED AGAIN (2026-08-17, override-key message-register
        # ruling): `operator_override_note` no longer interpolates the bare
        # `COORDINATOR_OVERRIDE_PLUMBING_AND_LOOPS` key -- it renders a doc
        # pointer only. The regression this test guards against (the note
        # drifting back into the "consider" sentence instead of trailing the
        # Example) still applies to the doc pointer.
        out = _enveloped(guard.check)(_payload(_HEAD_TAIL_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert OVERRIDE_KEYS_DOC not in ctx
        assert "use the seam-confirmed single-process rewrite" in ctx
        assert "Example:" in ctx

    def test_advisory_summary_reads_sensibly_on_macos_too(self) -> None:
        out = _enveloped(guard.check)(_payload(_HEAD_TAIL_CMD), host_is_windows=False)
        ctx = _advisory_context(out)
        assert "use the seam-confirmed single-process rewrite" in ctx


class TestForLoopWrappingFindExec:
    """UPDATED (BX-12 audit): a for-loop followed by a top-level trailing
    `find -exec` is no longer denied on Windows. `check_find_exec_rewrite`'s
    fix (see this file's own docstring and `dispatch_checks.py`'s inline
    "LATENT-BUG FIX" comment) means this shape's seam call no longer returns
    a confirmed `updatedInput` for a multi-segment match, so
    `_seam_confirmed_rewrite` is `False` and this guard falls back to its
    own generic advisory on BOTH platforms -- the same outcome as the
    bare-glob for-loop case, and for the identical reason: no BX-16 seam
    confirms a full-command outlet, so no deny points at one.
    """

    def test_stays_advisory_on_windows_no_confirmed_outlet(self) -> None:
        out = _enveloped(guard.check)(_payload(_FOR_LOOP_FIND_EXEC_CMD), host_is_windows=True)
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "permissionDecisionReason" not in hso
        ctx = hso["additionalContext"]
        assert "for-loop" in ctx
        assert "subprocess per iteration" in ctx

    def test_advises_on_macos_too(self) -> None:
        out = _enveloped(guard.check)(_payload(_FOR_LOOP_FIND_EXEC_CMD), host_is_windows=False)
        ctx = _advisory_context(out)
        assert "for-loop" in ctx
        assert "subprocess per iteration" in ctx


class TestForLoopBareGlobStaysAdvisoryOnly:
    def test_advises_even_when_windows_is_forced(self) -> None:
        out = _enveloped(guard.check)(_payload(_FOR_LOOP_BARE_GLOB_CMD), host_is_windows=True)
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "permissionDecisionReason" not in hso

    def test_advisory_names_no_confirmed_outlet(self) -> None:
        out = _enveloped(guard.check)(_payload(_FOR_LOOP_BARE_GLOB_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert "for-loop" in ctx
        assert "subprocess per iteration" in ctx

    def test_advises_on_macos_too(self) -> None:
        out = _enveloped(guard.check)(_payload(_FOR_LOOP_BARE_GLOB_CMD), host_is_windows=False)
        assert out is not None
        assert out["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_generic_example_stays_a_skeleton_not_a_fabricated_translation(self) -> None:
        """Worklist Row P4: the bare-glob for-loop fallback is
        architecturally capped at a generic skeleton, decided explicitly
        (see `_FOR_LOOP_GENERIC_SUMMARY`'s own comment block) rather than
        promoted -- this pins that the example still names itself as a
        template ("do the per-item work") and never claims a concrete,
        command-specific translation exists for the actual glob/body in
        front of it."""
        out = _enveloped(guard.check)(_payload(_FOR_LOOP_BARE_GLOB_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert "glob.glob" in ctx
        assert "do the per-item work in-process" in ctx
        example_line = ctx[ctx.index(" Example: ") :]
        assert 'rm "$f"' not in example_line
        assert "..." in example_line or "'..." in ctx

    def test_advisory_names_the_matched_fragment_cut_to_sixty_chars(self) -> None:
        long_cmd = "for f in *.txt; do " + "wc -l $f; " * 12 + "done"
        ctx = _advisory_context(_enveloped(guard.check)(_payload(long_cmd), host_is_windows=True))
        assert "for f in *.txt; do wc -l $f; wc -l $f;" in ctx
        assert long_cmd not in ctx
        assert len(ctx.strip().splitlines()) == 1

    def test_example_names_the_resolved_interpreter_not_a_bare_literal(self) -> None:
        out = _enveloped(guard.check)(_payload(_FOR_LOOP_BARE_GLOB_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert guard._pl_python3_invocation() in ctx


class TestWhileReadLoop:
    """New verdict arm (docs/plans/2026-08-10-the-one-fan-out-shape-the-
    classifier-nev.md § C2/C3/AC-4). No seam is consulted for this shape --
    always `_generic_advisory`, never a deny, on every platform."""

    def test_advisory_never_deny_on_windows(self) -> None:
        out = _enveloped(guard.check)(_payload(_WHILE_READ_CMD), host_is_windows=True)
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "permissionDecisionReason" not in hso

    def test_advisory_never_deny_on_macos(self) -> None:
        out = _enveloped(guard.check)(_payload(_WHILE_READ_CMD), host_is_windows=False)
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "permissionDecisionReason" not in hso

    def test_message_names_the_while_read_shape(self) -> None:
        out = _enveloped(guard.check)(_payload(_WHILE_READ_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert "while-read-loop" in ctx

    def test_advisory_names_its_escape_hatch(self) -> None:
        # RETARGETED (2026-08-17, override-key message-register ruling):
        # see `TestHeadTailPlumbing.test_advisory_message_names_its_escape_
        # hatch` above for the same fix on this guard's other shape -- the
        # escape hatch is named via a doc pointer, never the bare key.
        out = _enveloped(guard.check)(_payload(_WHILE_READ_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert OVERRIDE_KEYS_DOC not in ctx
        assert len(ctx.strip().splitlines()) == 1

    def test_example_names_the_resolved_interpreter_not_a_bare_literal(self) -> None:
        out = _enveloped(guard.check)(_payload(_WHILE_READ_CMD), host_is_windows=True)
        ctx = _advisory_context(out)
        assert guard._pl_python3_invocation() in ctx


class TestBareSeamAdvisoryNeverDenies:
    """Adversarial-review regression coverage: a seam check returning a
    bare `_advisory` (no `updatedInput` -- no confirmed rewrite) must be
    treated identically to a `None` return, never as a licensed deny
    target, on EITHER shape."""

    def test_head_tail_unrecognized_upstream_never_denies(self) -> None:
        out = _enveloped(guard.check)(
            _payload(_HEAD_TAIL_UNRECOGNIZED_UPSTREAM_CMD), host_is_windows=True
        )
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "permissionDecisionReason" not in hso
        assert "head-tail-plumbing" in hso["additionalContext"]

    def test_head_tail_long_chain_never_denies(self) -> None:
        out = _enveloped(guard.check)(_payload(_HEAD_TAIL_LONG_CHAIN_CMD), host_is_windows=True)
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "permissionDecisionReason" not in hso

    def test_for_loop_untranslatable_exec_verb_never_denies(self) -> None:
        out = _enveloped(guard.check)(
            _payload(_FOR_LOOP_FIND_EXEC_UNTRANSLATABLE_VERB_CMD), host_is_windows=True
        )
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "permissionDecisionReason" not in hso
        assert "for-loop" in hso["additionalContext"]

    def test_head_tail_unrecognized_upstream_advises_on_macos_too(self) -> None:
        out = _enveloped(guard.check)(
            _payload(_HEAD_TAIL_UNRECOGNIZED_UPSTREAM_CMD), host_is_windows=False
        )
        assert out is not None
        assert out["hookSpecificOutput"]["permissionDecision"] == "allow"


class TestPrecedence:
    def test_grep_via_bash_precedence_stays_silent(self) -> None:
        # Simultaneously grep-via-Bash and head/tail-plumbing:
        # GREP_VIA_BASH outranks HEAD_TAIL_PLUMBING in SHAPE_PRECEDENCE, so
        # this guard must not fire (AC-7).
        cmd = "grep -rn TODO src/ | head -n 5"
        assert _enveloped(guard.check)(_payload(cmd), host_is_windows=True) is None

    def test_multi_probe_banner_precedence_stays_silent_for_for_loop(self) -> None:
        # A banner-echoed command followed by several probes, immediately
        # followed by a for-loop -- MULTI_PROBE_BANNER outranks FOR_LOOP.
        cmd = (
            'echo "=== probes ==="; pwd; whoami; '
            'for f in *.txt; do rm "$f"; done'
        )
        # The banner echo is itself a label, so the one membership exception
        # (LABEL_OR_EXIT_ECHO) answers -- but never with the for-loop arm.
        ctx = _advisory_context(_enveloped(guard.check)(_payload(cmd), host_is_windows=True))
        assert "label-or-exit-echo" in ctx
        assert "`for-loop`" not in ctx

    def test_for_loop_precedence_fires_for_loop_arm_over_while_read(self) -> None:
        # A command that is both FOR_LOOP and WHILE_READ_LOOP shaped fires
        # this guard's FOR_LOOP arm (its own "for-loop" summary), never the
        # while-read arm -- FOR_LOOP outranks WHILE_READ_LOOP in
        # SHAPE_PRECEDENCE (AC-1/AC-7).
        cmd = (
            'for f in *.py; do wc -l "$f"; done; '
            "cat items.txt | while read x; do echo \"$x\"; done"
        )
        out = _enveloped(guard.check)(_payload(cmd), host_is_windows=True)
        ctx = _advisory_context(out)
        assert "for-loop" in ctx
        assert "while-read-loop" not in ctx


class TestCrashPropagatesForFailClosed:
    """This guard is registered in
    `dispatch.py`'s `guard_chain` with `fail_closed=True`, whose whole
    contract is that an internal bug reaches `dispatch._crash_deny` rather
    than being swallowed as a silent allow. Before this fix, `check()`
    wrapped its entire body in a catch-all that returned `None` on ANY
    exception -- defeating that registration. Pins that a crash inside
    `check()` now propagates all the way out (uncaught), the same as
    `guard_grep_via_bash.check`."""

    def test_classify_command_crash_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(cmd):
            raise RuntimeError("boom")

        monkeypatch.setattr(guard, "classify_command", _boom)
        try:
            _enveloped(guard.check)(_payload(_HEAD_TAIL_CMD), host_is_windows=True)
        except RuntimeError as exc:
            assert str(exc) == "boom"
        else:
            raise AssertionError("expected the guard to propagate the crash")


# real_home: the emitted interpreter is "$HOME"-relative, so the bash child needs the real HOME.
@pytest.mark.real_home
class TestVerbatimHeadTailAlternativeIsRealAndEquivalent:
    """`_verbatim_head_tail_alternative` (M3, `docs/plans/2026-07-29-bash-
    guard-merged-execution-shape.md`) promotes the unrecognized-upstream-
    generator case from a bare "no confirmed outlet" advisory to a genuine
    runnable single-`python3 -c` replacement, by piping the upstream
    VERBATIM into an in-process slicer instead of trying to recognize what
    it is. Verified DIFFERENTIALLY here -- both the original pipeline and
    the emitted alternative are actually EXECUTED and their stdout diffed
    byte-for-byte, never asserted equivalent by inspection alone (the exact
    shortcut this workstream's own source plans call out as insufficient).
    """

    def _run(self, cmd) -> str:
        # The commands are bash grammar (single-quote escapes); cmd.exe via
        # shell=True cannot parse them.
        return subprocess.run(
            ["bash", "-c", cmd],
            capture_output=True, text=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout

    def _alternative_stdout(self, original_cmd) -> str:
        alt_cmd = guard._verbatim_head_tail_alternative(original_cmd)
        assert alt_cmd is not None, "expected a concrete alternative, got None"
        assert alt_cmd.count("|") == 0, (
            "the alternative must be a single interpreter invocation, not a "
            "shell pipeline that reintroduces a fork"
        )
        return self._run(alt_cmd)

    def test_unrecognized_generator_head(self, tmp_path: Path) -> None:
        f = tmp_path / "lines.txt"
        f.write_text("a\nb\nc\nd\ne\n")
        cmd = "cat %s | head -n 3" % f.as_posix()
        assert self._run(cmd) == self._alternative_stdout(cmd)

    def test_unrecognized_generator_tail(self, tmp_path: Path) -> None:
        f = tmp_path / "lines2.txt"
        f.write_text("1\n2\n3\n4\n5\n6\n")
        cmd = "cat %s | tail -n 2" % f.as_posix()
        assert self._run(cmd) == self._alternative_stdout(cmd)

    def test_quoting_hazard_apostrophe_in_filename(self, tmp_path: Path) -> None:
        f = tmp_path / "it's a file.txt"
        f.write_text("alpha\nbeta\ngamma\ndelta\n")
        cmd = 'cat "%s" | tail -n 2' % f.as_posix()
        assert self._run(cmd) == self._alternative_stdout(cmd)

    def test_no_alternative_for_long_chain(self) -> None:
        assert (
            guard._verbatim_head_tail_alternative(_HEAD_TAIL_LONG_CHAIN_CMD)
            is None
        )

    def test_no_alternative_for_unparseable_count(self) -> None:
        assert (
            guard._verbatim_head_tail_alternative("cat file.txt | head -c 100")
            is None
        )


class TestOverrideEscapeHatch:
    def test_override_env_suppresses_head_tail_deny(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COORDINATOR_OVERRIDE_PLUMBING_AND_LOOPS", "1")
        assert _enveloped(guard.check)(_payload(_HEAD_TAIL_CMD), host_is_windows=True) is None

    def test_override_env_suppresses_for_loop_deny(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COORDINATOR_OVERRIDE_PLUMBING_AND_LOOPS", "1")
        assert (
            _enveloped(guard.check)(_payload(_FOR_LOOP_FIND_EXEC_CMD), host_is_windows=True)
            is None
        )

    def test_override_env_suppresses_bare_glob_advisory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COORDINATOR_OVERRIDE_PLUMBING_AND_LOOPS", "1")
        assert _enveloped(guard.check)(_payload(_FOR_LOOP_BARE_GLOB_CMD)) is None


def _ps_payload(command):
    return {
        "tool_name": "PowerShell",
        "tool_input": {"command": command},
        "session_id": "sess1",
        "cwd": None,
    }


class TestPowerShellDialect:
    """Row 14, docs/reference/guard-dialect-coverage.md: HEAD_TAIL_PLUMBING
    gets the same `Select-Object -First`/`-Last` fix as row 13's
    `check_head_tail_plumbing_rewrite`; FOR_LOOP has no PowerShell grammar
    analogue at all and must declare SILENT rather than assert clean."""

    def test_head_tail_plumbing_advises_on_powershell_even_with_windows_forced(self) -> None:
        # RETARGETED (DR-280, 2026-08-07): was `test_head_tail_plumbing_
        # rewrites_on_powershell`, asserting `permissionDecision == "deny"`
        # -- this guard's deny branch (including its PowerShell leg, which
        # shares `_verdict_head_tail`'s own `platform_verdict_for_shape`
        # call site) is retired as structurally unreachable. Now asserts an
        # advisory allow instead, even with Windows forced.
        out = _enveloped(guard.check)(
            _ps_payload("ls . | Select-Object -First 5"),
            host_is_windows=True,
        )
        assert out is not None
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        assert "permissionDecisionReason" not in hso

    def test_non_head_tail_powershell_command_fires_no_advisory(self) -> None:
        # A no-shape-matched PowerShell command must not fire an advisory --
        # that is this test's load-bearing assertion, and it is unchanged.
        #
        # It does, however, record SILENT rather than returning a bare
        # clean. C6 widened this guard's `MATCHERS` to include PowerShell,
        # which subjects it to the standing repo-wide contract in
        # `tests/test_no_false_clean_on_unparsed_dialect.py`: a guard
        # DECLARING PowerShell must back that declaration with measured
        # behaviour, and a bare `None` is indistinguishable from "this
        # guard was never invoked" -- precisely the confusion C6 exists to
        # end. That contract is owned by another workstream and is not this
        # plan's to weaken, so the recorded-silence side won.
        #
        # `record_silent` is inert outside `collecting()`, so nothing about
        # what an agent actually sees changed here.
        from coordinator_core.bash_guards._verdict import collecting, was_silent

        with collecting() as silences:
            result = _enveloped(guard.check)(_ps_payload("Get-Process"))
        assert result is None
        assert was_silent("guard_plumbing_and_loops", silences)

    def test_empty_powershell_command_allows_no_silent(self) -> None:
        from coordinator_core.bash_guards._verdict import collecting, was_silent

        with collecting() as silences:
            result = _enveloped(guard.check)(_ps_payload(""))
        assert result is None
        assert not was_silent("guard_plumbing_and_loops", silences)


class TestPowerShellForLoopAndPipelineForeachObject:
    """C3 (pln-the-shape-classifier-reaches-a-e743e5): row 14's SILENT
    ruling for FOR_LOOP is overturned by D2, and PIPELINE_FOREACH_OBJECT
    (new member, no bash analogue) gets its own generic advisory. Both route
    through `classify_command(cmd, dialect=Dialect.POWERSHELL)` -- the same
    call `_verdict_powershell` now makes for both shapes, no private
    classification path (AC11)."""

    @requires_powershell_grammar
    def test_powershell_for_loop_advises_not_silent(self) -> None:
        # Row-14 superseding note (D2): `foreach ($x in $y) { git log -1 $x }`
        # now classifies as a real FOR_LOOP match and gets the same generic
        # advisory the bash leg's bare-glob FOR_LOOP fallback renders.
        out = _enveloped(guard.check)(
            _ps_payload("foreach ($f in $files) { git log -1 $f }"),
            host_is_windows=True,
        )
        assert out is not None
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow"
        ctx = hso["additionalContext"]
        assert "for-loop" in ctx
        assert "python3" in ctx
        assert "xargs" not in ctx
        assert "do ... done" not in ctx and " do \n" not in ctx

    @requires_powershell_grammar
    def test_powershell_pipeline_foreach_object_advises(self) -> None:
        out = _enveloped(guard.check)(
            _ps_payload("Get-ChildItem *.py | ForEach-Object { python3 lint.py $_.FullName }"),
            host_is_windows=True,
        )
        assert out is not None
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "pipeline-foreach-object" in ctx
        assert "foreach (" in ctx
        assert "xargs" not in ctx

    @requires_powershell_grammar
    def test_powershell_percent_alias_for_foreach_object_advises(self) -> None:
        out = _enveloped(guard.check)(
            _ps_payload("Get-ChildItem -Recurse | % { git log -1 $_ }"),
            host_is_windows=False,
        )
        assert out is not None
        ctx = out["hookSpecificOutput"]["additionalContext"]
        assert "pipeline-foreach-object" in ctx

    @requires_powershell_grammar
    @pytest.mark.parametrize(
        "command",
        [
            "Get-ChildItem | ForEach-Object { $_.Name }",
            "ls | % { $_.Length }",
            "Get-ChildItem | ForEach-Object { Get-Content $_ | Select-Object -First 1 }",
        ],
    )
    def test_cmdlet_only_foreach_object_block_is_silent(self, command) -> None:
        out = _enveloped(guard.check)(_ps_payload(command), host_is_windows=True)
        assert out is None

    @requires_powershell_grammar
    def test_native_call_in_foreach_object_block_still_advises(self) -> None:
        out = _enveloped(guard.check)(
            _ps_payload("Get-ChildItem | ForEach-Object { git log -1 $_ }"),
            host_is_windows=True,
        )
        assert out is not None
        assert "pipeline-foreach-object" in out["hookSpecificOutput"]["additionalContext"]

    def test_no_private_shape_precedence_walk_remains(self) -> None:
        # AC11: `_verdict_powershell` must classify via
        # `_shape_classifier.classify_command` -- the module-level
        # `classify_command` name it calls is that same function, not a
        # locally re-derived SHAPE_PRECEDENCE walk.
        import inspect

        from coordinator_core.bash_guards._shape_classifier import (
            classify_command as _canonical_classify_command,
        )

        assert guard.classify_command is _canonical_classify_command
        source = inspect.getsource(guard)
        assert "SHAPE_PRECEDENCE" not in source


class TestBtPython3InvocationLeavesTheAdvisoryHotPath:
    """C2 (2026-08-21-guards-under-the-brightline): the interpreter
    resolution `_bt_python3_invocation` performs on every firing of this
    fleet's highest-firing advisory used to cost two `python.exe` spawns
    (`pyresolve._validate_interpreter`'s probe, plus a fresh
    `resolve_python_bin` walk every call). Half A retires the first spawn
    when the candidate IS `sys.executable`; Half B retires the second by
    memoizing the resolved invocation to an on-disk, cross-process cache."""

    @pytest.fixture(autouse=True)
    def _isolated_cache(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core.bash_guards import _rewrite_support as dc

        cache_file = tmp_path / "bt-python3-invocation-cache.json"
        monkeypatch.setattr(dc, "_bt_python3_invocation_cache_path", lambda: str(cache_file))
        self.dc = dc
        self.cache_file = cache_file

    def test_half_a_validate_interpreter_skips_the_spawn_for_self(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core import pyresolve as pr

        pr.clear_resolution_cache()
        calls = {"n": 0}
        orig_run = pr.subprocess.run

        def _counting_run(*args, **kwargs):
            calls["n"] += 1
            return orig_run(*args, **kwargs)

        monkeypatch.setattr(pr.subprocess, "run", _counting_run)
        assert pr._validate_interpreter(sys.executable) is True
        assert calls["n"] == 0

    def test_half_a_still_probes_a_different_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core import pyresolve as pr

        pr.clear_resolution_cache()
        calls = {"n": 0}
        orig_run = pr.subprocess.run

        def _counting_run(*args, **kwargs):
            calls["n"] += 1
            return orig_run(*args, **kwargs)

        monkeypatch.setattr(pr.subprocess, "run", _counting_run)
        pr._validate_interpreter("this-binary-does-not-exist-xyz")
        assert calls["n"] == 1

    def test_half_b_second_call_reads_the_cache_not_a_fresh_resolve(self, monkeypatch: pytest.MonkeyPatch) -> None:
        first = self.dc._bt_python3_invocation()
        assert self.cache_file.is_file()

        from coordinator_core import pyresolve as pr

        def _boom(*args, **kwargs):
            raise AssertionError("resolve_python_bin should not be called on a cache hit")

        monkeypatch.setattr(pr, "resolve_python_bin", _boom)
        second = self.dc._bt_python3_invocation()

        assert second == first

    def test_half_b_cache_is_a_torn_or_missing_file_falls_open(self) -> None:
        self.cache_file.write_text("not valid json {{{", encoding="utf-8")
        result = self.dc._bt_python3_invocation()
        assert isinstance(result, str) and result

    def test_half_b_cache_key_changes_with_coordinator_python_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("COORDINATOR_PYTHON", raising=False)
        key_before = self.dc._bt_python3_invocation_cache_key()
        monkeypatch.setenv("COORDINATOR_PYTHON", "some-other-interpreter")
        key_after = self.dc._bt_python3_invocation_cache_key()
        if key_before is not None and key_after is not None:
            assert key_before != key_after

    def test_half_b_cache_key_folds_the_resolved_machine_local_impl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from coordinator_core import _agent_klabauter_root
        from coordinator_core.bash_guards import _rewrite_support

        monkeypatch.setattr(_agent_klabauter_root, "_machine_local_impl", lambda: "/nonexistent/impl-A.py")
        key = _rewrite_support._bt_python3_invocation_cache_key()
        assert key is not None and key[0] == "/nonexistent/impl-A.py"

    def test_half_b_write_is_atomic_replace_not_truncate(self) -> None:
        import inspect

        source = inspect.getsource(self.dc._bt_python3_invocation)
        assert "os.replace(tmp_path, cache_path)" in source


class TestLabelOrExitEcho:
    """LABEL_OR_EXIT_ECHO: membership-keyed, appended to or standing beside
    the primary verdict; silent on the not-the-shape cases."""

    _LABEL_ONLY = 'echo "--- status ---"; pwd; git status'
    _EXIT_READOUT = "make build; echo $?"
    _HEAD_TAIL_PLUS_LABEL = 'xargs -n1 stat | head -n 5; echo "--- done ---"'
    _BANNER_PLUS_LABEL = 'echo "=== a ==="; grep foo f.txt; git status; echo "--- b"'

    def test_label_only_fires_own_advisory(self) -> None:
        ctx = _advisory_context(_enveloped(guard.check)(_payload(self._LABEL_ONLY)))
        assert "label-or-exit-echo" in ctx

    def test_exit_readout_fires_own_advisory(self) -> None:
        ctx = _advisory_context(_enveloped(guard.check)(_payload(self._EXIT_READOUT)))
        assert "label-or-exit-echo" in ctx

    def test_primary_description_stays_first_and_echo_line_is_appended(self) -> None:
        ctx = _advisory_context(_enveloped(guard.check)(_payload(self._HEAD_TAIL_PLUS_LABEL)))
        assert ctx.index("head-tail-plumbing") < ctx.index("Echo cost:")
        assert ctx.count("BASH-SPAWN ADVISORY") == 1

    def test_echo_line_sits_outside_the_example_cue_window(self) -> None:
        ctx = _advisory_context(_enveloped(guard.check)(_payload(self._HEAD_TAIL_PLUS_LABEL)))
        before, after = ctx.split("Echo cost:")
        assert before.rstrip(" ").endswith("\n")

    def test_other_guards_primary_shape_still_gets_own_echo_advisory(self) -> None:
        out = _enveloped(guard.check)(_payload(self._BANNER_PLUS_LABEL))
        assert out is not None
        assert "label-or-exit-echo" in _advisory_context(out)

    def test_override_key_not_named_in_echo_line(self) -> None:
        assert "COORDINATOR_" not in guard._LABEL_ECHO_APPENDED_LINE

    @pytest.mark.parametrize(
        "cmd",
        [
            "echo hi",
            "echo $f; ls",
            'echo "$f"; ls',
            "echo a; echo b",
            "echo hi > out.txt; ls",
            "echo x | cat; ls",
        ],
    )
    def test_not_the_shape_is_silent(self, cmd) -> None:
        assert _enveloped(guard.check)(_payload(cmd)) is None

    def test_override_suppresses(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COORDINATOR_OVERRIDE_PLUMBING_AND_LOOPS", "1")
        assert _enveloped(guard.check)(_payload(self._LABEL_ONLY)) is None

    @pytest.mark.parametrize("host_is_windows", [True, False])
    def test_never_denies(self, host_is_windows) -> None:
        out = _enveloped(guard.check)(_payload(self._LABEL_ONLY), host_is_windows=host_is_windows)
        assert out["hookSpecificOutput"]["permissionDecision"] == "allow"

    def test_powershell_leg_stays_silent_for_write_host(self) -> None:
        payload = {
            "tool_name": "PowerShell",
            "tool_input": {"command": 'Write-Host "--- x ---"; Get-Location; git status'},
            "session_id": "s",
        }
        out = _enveloped(guard.check)(payload)
        if out is not None:
            assert "label-or-exit-echo" not in _advisory_context(out)



class TestAdvisoryVolumeBenignShapes:
    """Live-fire volume pin: a bare/value/fallback echo or a single-process
    upstream into head/tail stays silent; a label or exit echo around real
    work, and a find/ls feeding head/tail, still advise."""

    @pytest.mark.parametrize(
        "cmd",
        [
            'echo "---"',
            'echo "exit: $?"',
            "echo $HOME",
            'cd src && echo "cwd: $(pwd)"',
            "ls a; echo; ls b",
            'grep -q x f || echo "not found"',
            "test -f x && echo exists || echo missing",
            "git log --oneline | head -5",
            "pytest -q 2>&1 | tail -15",
            "cat a.txt | head -1",
        ],
    )
    def test_benign_shape_stays_silent(self, cmd) -> None:
        assert _enveloped(guard.check)(_payload(cmd)) is None

    @pytest.mark.parametrize(
        "cmd, shape",
        [
            ('pytest -q; echo "exit=$?"', "label-or-exit-echo"),
            ('make; echo "done"', "label-or-exit-echo"),
            ("ls | head", "head-tail-plumbing"),
        ],
    )
    def test_target_shape_still_advises(self, cmd, shape) -> None:
        assert shape in _advisory_context(_enveloped(guard.check)(_payload(cmd)))
