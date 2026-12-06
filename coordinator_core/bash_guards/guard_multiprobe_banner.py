"""coordinator_core.bash_guards.guard_multiprobe_banner -- BX-7, the
multi-probe banner-command guard (the 40.1% shape:
`docs/plans/2026-07-29-windows-viability-stop-the-spawn-storms.md` § BX-7,
upstream `docs/plans/2026-07-29-fleet-wide-bash-spawn-fan-out.md` § C4).

Purpose: a single Bash call that echoes a `===`-delimited banner and then
runs several unrelated probe commands in the same call is, per the
1,389-transcript / 62,487-call fork-tax measurement this row cites, the
second-most common bash-spawn shape after grep-via-Bash. Most of what such
a chain re-collects (branch, HEAD sha, staged files, cwd, user, platform)
is already known or cheaply re-derived in one process -- session-fact
RE-DERIVATION rates were measured at 89% / 84% / 71% / 49%, i.e. agents
re-probe facts the session already holds, repeatedly, within one session.

Detection is entirely delegated to `_shape_classifier.classify_command`
(tokenizer-based, never regex-over-raw-command-text -- this module
contains no command-shape regex of its own). Rendering is delegated to
`_platform_verdict.platform_verdict_for_shape`, called with a fixed
``host_is_windows=False`` (this guard's own Windows
deny leg retired as structurally unreachable -- see `check()`'s own
docstring) -- this guard now only ever advises, never denies.

REWRITE TARGET -- gate re-checked at authoring time, and it now EXISTS
------------------------------------------------------------------------
A guard may deny only toward a rewrite target the BX-16 seam can actually
emit. At the start of this task no sixth BX-16 check existed for this
shape; re-checked immediately before shipping this module, a concurrent
chunk had, in the interim, landed
`dispatch_checks.check_multiprobe_banner_rewrite` (registered in
`dispatch.py` as `"multiprobe-banner-rewrite"`, ahead of `offer-git-c`,
returning `_allow_rewrite(...)` for every probe segment it recognizes and
an advisory-with-skeleton fallback otherwise) -- a genuine, working
auto-rewrite into a single `python3 -c` one-liner that batches every probe
(`pwd`, `whoami`, `date`, `uname`, an echoed banner line, and every `git`
fact folded into ONE `git status --porcelain=v2 --branch` call) into one
process. This module's deny/advisory text below names that real mechanism
-- it does not invent one, and it does not merely gesture at "a Bash-to-
Bash equivalent" in the abstract.

THIS MODULE DOES NOT RUN THE REWRITE ITSELF. `check_multiprobe_banner_
rewrite` is registered separately in `dispatch.py`'s chain (a distinct
guard, `"multiprobe-banner-rewrite"`) and is the one that returns
`allow`+`updatedInput`; per its own docstring it "never denies -- BX-7 owns
the Windows deny policy for THAT residue, this row only owns the rewrite
target." This module is that Windows deny policy: it classifies the SAME
shape independently (via `_shape_classifier`, not by importing the rewrite
check's classification) and denies on Windows / advises on macOS,
describing the rewrite that the sibling guard performs.

2026-07-29 (duty-of-care promotion, C -> B, "one detected shape may deny
only toward a CONFIRMED outlet" gap fix): this module used to render its
deny/advisory around a FIXED, generic ``outlet_example`` regardless of
whether the sibling rewrite chain entry would actually produce a rewrite
for THIS exact command -- a caller-text-inventory finding
(`state/audits/2026-07-29-bash-guard-caller-text-inventory.md` § 2, DoE
repo) named this the cheapest available promotion in this row ("the
sibling `check_multiprobe_banner_rewrite` chain entry already computes the
literal per-command rewrite; this guard's own message could reuse that
string instead of a fixed generic example"). Independently, it was also a
correctness gap of the exact shape `guard_plumbing_and_loops.py` already
fixed for its own two shapes (see that module's docstring,
"GATED INDEPENDENTLY, PER SHAPE, AGAINST WHAT BX-16'S SEAM CAN ACTUALLY
EMIT"): denying on Windows toward a generic example when the seam has NOT
actually confirmed a rewrite for this exact command is denying toward a
target that may not exist, the precise deny-before-rewrite hazard the
plan's sequencing rule forbids -- `check_multiprobe_banner_rewrite` returns
a bare, no-`updatedInput` advisory (not a confirmed rewrite) whenever ANY
probe segment in the chain is unrecognized, which is common. This module
now mirrors `guard_plumbing_and_loops.py`'s already-reviewed seam-calling
architecture instead of re-deriving a parallel judgment of "is this
command actually rewritable": it CALLS `check_multiprobe_banner_rewrite`
(the same function the separate `"multiprobe-banner-rewrite"` chain entry
uses to perform the ACTUAL rewrite) purely to read its return value's
`updatedInput.command` when present, and renders the deny/advisory example
around that literal string. This module still never applies a rewrite
itself (no `updatedInput` in anything THIS module returns) -- see "THIS
MODULE DOES NOT RUN THE REWRITE ITSELF" above, unchanged -- it only reads
the sibling's confirmation before deciding whether to deny toward a
concrete target or (2026-08-06, see below) allow silently.

SUBAGENT-AWARE OUTLET, AND DROPPING THE UNDISCHARGEABLE GENERIC ADVISORY
-------------------------------------------------------------------------
2026-08-06 (`state/audits/2026-08-06-architecture-survey-analyst-friction-
digest.md` finding B2, seven of thirteen analysts hit it): two defects,
fixed together because both are about this guard recommending an outlet
the calling agent cannot actually use.

(1) The seam-confirmed leg used to name `python3 -c "..."` as THE outlet
    unconditionally. For a subagent caller that is a dead end:
    `block_subagent_destructive_action` classifies `python3 -c '<inline>'`
    as an "unparseable indirection wrapper" and denies it, with "no
    subagent-honored override for this guard" -- so a subagent following
    this guard's own advice walks straight into the sibling guard's deny.
    `check()` now resolves caller class via `_write_bump_message.
    resolve_agent_class` (the established EM-vs-subagent OR-resolver,
    already used by `bump_foreign_repo_write.py` for the identical
    question) -- skipped entirely (no `resolve_git_root` subprocess paid)
    when the payload carries neither `agent_id` nor `agent_type`, mirroring
    `block_subagent_destructive_action.check`'s identical no-agent-id
    short-circuit -- and, for a subagent, `_outlet_from_seam_result` renders
    `_subagent_script_outlet`'s form instead: write the seam's own script
    body (recovered from its `-c <shlex.quote(...)>` argv, not
    re-derived) to a file under the session scratchpad
    (`_sandbox_script_hint`, mirroring `bump_foreign_repo_write.
    _sandbox_root_hint` / `bump_outside_repo_write._sandbox_root`'s
    already-established always-allowed subagent write target) and invoke
    it as `python3 <path>` -- an outlet neither guard denies. Main-loop
    callers are unaffected: they still get the bare `python3 -c` rewrite.

(2) The unconfirmed-seam leg used to render a FIXED generic advisory
    (`_GENERIC_OUTLET_SUMMARY`/`_GENERIC_OUTLET_EXAMPLE`, a `pwd`/`whoami`/
    `git status` template) regardless of what the command actually
    contained -- an analyst hit this on a command with NONE of those three
    probes, receiving a message that misdescribed their own command and,
    for a subagent, an override note the note's own text says is "for a
    human operator, not this agent". A message that misdescribes the
    command AND offers no action the caller can take is the nag shape
    "design tooling as offers, not nags" forbids. `check()` now returns
    `None` (allow, silently) in this branch instead -- there is no
    per-command outlet to offer, so this guard says nothing rather than
    repeating a warning it cannot discharge. `_generic_advisory` and the
    two constants it rendered are removed; see this module's git history
    for the prior generic-advisory text if it is ever needed again.

Negative-spec
-------------
  - Does NOT reimplement `_shape_classifier`'s MULTI_PROBE_BANNER
    detection or `_platform_verdict`'s envelope shaping -- both are
    imported, never duplicated.
  - Does NOT fire when MULTI_PROBE_BANNER is present but NOT the
    precedence winner (`classification.primary`) -- a command that is
    simultaneously grep-via-Bash and a banner-probe is that OTHER guard's
    business first (AC-7: a deny/advisory message must never misdescribe
    what tripped it, and this module's own message specifically claims
    "multi-probe banner", so it must only speak when that is the correct
    diagnosis).
  - Does NOT reuse `check_multiprobe_banner_rewrite`'s per-segment
    classification (`_bt_probe_segment_kind`) directly -- only its already-
    computed RETURN VALUE (the rendered `updatedInput.command` or bare
    advisory), consumed exactly the way `guard_plumbing_and_loops.py`
    consumes `check_head_tail_plumbing_rewrite`/`check_find_exec_rewrite`.
    This is "consume, don't rebuild" (that module's own phrase): reading a
    sibling's already-computed answer is not re-implementing its
    computation.
  - Does NOT read any environment variable to key its own shape detection
    or platform verdict -- the only environment read is this guard's own
    escape hatch, `COORDINATOR_OVERRIDE_MULTIPROBE_BANNER`, read inline at
    `check()` call time per this package's established F2 discipline
    (never hoisted to module scope). This is a DIFFERENT variable from the
    rewrite guard's own `COORDINATOR_ALLOW_MULTIPROBE_BANNER` -- one
    bypasses this guard's deny/advise, the other bypasses the sibling
    rewrite guard's auto-rewrite; they gate different guards and are not
    interchangeable. Calling `check_multiprobe_banner_rewrite` for its
    return value does not change this: that function reads its OWN
    override inline, on its own call, and returns `None` when it fires --
    this module treats that `None` identically to "no confirmed outlet"
    (allows silently, per the 2026-08-06 change above), never as a reason
    to skip its own override check.

Spec backlink: coordinator-content-repo:pln-windows-viability-stop-the-spa-b969d9 § BX-7
Spec backlink (shape/verdict primitives): coordinator-content-repo:pln-fleet-wide-bash-spawn-fan-out--2f6552 § C2, C6
Spec backlink (rewrite target this guard denies toward): coordinator_core/bash_guards/dispatch_checks.py::check_multiprobe_banner_rewrite
Spec backlink (seam-calling architecture this module now mirrors): coordinator_core/bash_guards/guard_plumbing_and_loops.py
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from coordinator_core.bash_guards._platform_verdict import (
    shape_advisory_record,
    shape_context,
    spawn_shape_summary,
)
from coordinator_core.bash_guards._sanctioned_remedy import (
    CALLER_EM,
    CALLER_SUBAGENT,
    probe_remedy,
)
from coordinator_core.bash_guards._command_tokenizer import (
    exceeds_tokenizable_ceiling as _exceeds_tokenizable_ceiling,
)
from coordinator_core.bash_guards._dialect import (
    Dialect,
    dialect_from_tool_name,
)
from coordinator_core.bash_guards._shape_classifier import (
    Shape,
    ShapeClassification,
    classify_command,
)
from coordinator_core.bash_guards.dispatch_checks import (
    _bt_python3_invocation as _mb_python3_invocation,
    check_multiprobe_banner_rewrite,
)
from coordinator_core.bash_guards._helpers import operator_override_note, resolve_git_root
from coordinator_core.bash_guards._tool_names import COMMAND_TOOL_NAMES
from coordinator_core.bash_guards._verdict import record_silent
from coordinator_core.bash_guards._write_bump_message import (
    AGENT_CLASS_SUBAGENT,
    resolve_agent_class,
)
from coordinator_core.guard_messages.alternative_record import AlternativeRecord
from coordinator_core.session import machinery_paths

_GUARD_NAME = "guard_multiprobe_banner"


def _record_powershell_non_verdict(dialect: Optional[Dialect], reason: str) -> None:
    """Record SILENT when the PowerShell leg returns without a verdict.

    `MATCHERS` declaring `PowerShell` (C6/AC14) is a claim that this guard
    reaches a verdict on a PowerShell payload. `tests/test_no_false_clean_
    on_unparsed_dialect.py` holds every PowerShell-declaring guard to that
    claim by construction: a bare `None` with no SILENT recorded is a
    false clean, indistinguishable from "this guard was never invoked" --
    the exact confusion C6 exists to end.

    Deliberately BASH-inert: the bash leg's own `primary is None` return
    stays byte-for-byte what it was (Anti-scope -- the bash leg's
    behaviour is not changed to make the port symmetrical), and
    `record_silent` is itself a no-op outside a `_verdict.collecting()`
    context, so this adds an assertion surface and no production cost.
    """
    if dialect is Dialect.POWERSHELL:
        record_silent(_GUARD_NAME, reason)


def _classify_for_dialect(cmd: str, dialect: Optional[Dialect]) -> ShapeClassification:
    """Dialect-aware analogue of `_shape_classifier.classify_command` (row 9,
    `docs/reference/guard-dialect-coverage.md`).

    RETIRED AS A CLASSIFICATION PATH (C3, pln-the-shape-classifier-reaches-
    a-e743e5 § AC11): this used to hand-walk `SHAPE_PRECEDENCE` itself
    (a second, independently-reasoned classification loop that predated
    `classify_command` having a `dialect` parameter at all -- C1/C2 of this
    same plan). Now that `classify_command(cmd, dialect=dialect)` IS the
    dialect-aware entry point, re-deriving a parallel walk here is exactly
    the duplication AC11 forbids: this function is kept ONLY as a
    name-stable shim (this guard's own test module,
    `tests/test_guard_multiprobe_banner.py::TestPowerShellDialectWiring`,
    calls it directly and is not in this chunk's write set) -- it does no
    classification of its own any more, it forwards to the canonical
    classifier unconditionally, on every dialect including BASH.

    The old hand-rolled walk deliberately SKIPPED `Shape.FOR_LOOP` on the
    POWERSHELL branch (`_detect_for_loop` keys on bash's `for ... ; do ...
    done` grammar, no PowerShell analogue) -- D2's row-14 superseding note
    OVERTURNS that: `_DETECTOR_TABLE[Dialect.POWERSHELL]` now carries
    `_detect_for_loop_pwsh`, a real predicate over measured tree-sitter-pwsh
    tokens, so FOR_LOOP is a genuine match on the PowerShell leg via
    `classify_command` itself. This guard never reads `Shape.FOR_LOOP`
    (only `Shape.MULTI_PROBE_BANNER`'s precedence position relative to
    `Shape.GREP_VIA_BASH` matters here), so the reversal cannot change this
    guard's own verdict either way -- carried forward for the record, not
    because this function still needs to special-case it.
    """
    return classify_command(cmd, dialect=dialect)

#: Review: code-reviewer -- Finding 5 (nit): vestigial in `bash_guards` --
#: see `guard_grep_via_bash.py`'s identical comment above `CLASS`/
#: `MATCHERS`/`PRIORITY` for the full explanation. `dispatch.py` hardcodes
#: ordering explicitly; this `PRIORITY` governs nothing (it is not unique
#: either -- `block_worktree_creation` reuses `41`).
CLASS = "hard-deny"
#: WIDENED (C6, pln-the-shape-classifier-reaches-a-e743e5 § D6, PM ruling
#: 2026-08-18). The prior hold here named two conditions: the
#: platform-verdict rewrite landing, and `state/bash-guards/known-red.json`'s two
#: `TestSubagentOutlet` `pending_fix` cells clearing. The rewrite landed
#: (`b1e2bc932` / `62f66c01a`); the red cells have NOT cleared -- the PM
#: ruled to widen ahead of that second precondition anyway, accepting the
#: five-cell debt (across this file and `guard_plumbing_and_loops.py`)
#: explicitly (AC17) rather than leave the guard unreachable on a
#: PowerShell payload indefinitely. `guard_plumbing_and_loops.py` is
#: widened in the same change for the identical reason. Reference by
#: DIRECT IDENTITY, never a copy or re-wrap -- `test_tool_name_membership.py`
#: asserts `is`.
MATCHERS = COMMAND_TOOL_NAMES
PRIORITY = 41

#: Escape hatch, read inline at `check()` call time only (F2 discipline --
#: never hoisted to module scope). Distinct from the sibling rewrite
#: guard's own `COORDINATOR_ALLOW_MULTIPROBE_BANNER` -- see module
#: docstring negative-spec.
_OVERRIDE_ENV = "COORDINATOR_OVERRIDE_MULTIPROBE_BANNER"

_SHAPE_NAME = "multi-probe-banner"

_RECORD_GUARD_NAME = "multiprobe-banner"

#: Session-scratchpad script filename this guard recommends a SUBAGENT
#: caller write its batched probe to -- see `_sandbox_script_hint`.
_SCRATCH_SCRIPT_NAME = "multiprobe.py"

#: POWERSHELL-LEG GENERIC ADVISORY (C6 callee-graph audit,
#: pln-the-shape-classifier-reaches-a-e743e5 § AC16). `check_multiprobe_
#: banner_rewrite` (`dispatch_checks.py`, out of this chunk's write scope)
#: classifies its OWN input with `_shape_classifier.classify_command(cmd)`
#: -- no `dialect=` argument, so it takes the `Dialect.BASH` default (D1)
#: and tokenizes via `shlex(posix=True)` regardless of what dialect this
#: guard was actually invoked under. Before C6 widened `MATCHERS`, `check()`
#: below only ever ran on a Bash payload, so that internal bash-default was
#: always correct for the caller's own dialect. Widening `MATCHERS` to
#: `COMMAND_TOOL_NAMES` makes `check()` reachable on a PowerShell payload
#: too, and this guard's own `primary.shape is Shape.MULTI_PROBE_BANNER`
#: gate above is now dialect-aware (`_classify_for_dialect`) -- so a
#: PowerShell command CAN reach the seam call below with PowerShell syntax
#: (a here-string, a backtick escape) as `cmd`, which is exactly the
#: Anti-scope violation ("never feed PowerShell text into the posix
#: tokenizer") this plan forbids. Probed live (here-string and backtick
#: cases): `_command_tokenizer.tokenize_full_command` already catches a
#: `shlex` `ValueError` internally and degrades to `tokens=None` rather
#: than raising, and no probed case produced a false-positive BASH-shape
#: match either (`Write-Host` is not `_bt_probe_segment_kind`'s echo/printf
#: vocabulary) -- so today's blast radius is narrow. It is not zero by
#: construction, though, and the seam has no PowerShell leg to consult in
#: the first place (unlike `check_head_tail_plumbing_rewrite`, which DOES
#: take a `dialect=` parameter): there is nothing this call could confirm
#: for a PowerShell command even if the tokenizer behaved. `check()` below
#: therefore gates this call to `Dialect.BASH` explicitly and renders this
#: fixed, every-platform advisory for the `Dialect.POWERSHELL` leg instead
#: -- the same "no seam to consult, generic advisory" shape
#: `guard_plumbing_and_loops.py` already uses for `PIPELINE_FOREACH_OBJECT`
#: and the bare-glob `FOR_LOOP` fallback, applied here for the identical
#: reason (AC9: the alternative must be PowerShell-valid; a `python3 -c`
#: invocation is a subprocess call, not shell syntax, so it runs the same
#: from a PowerShell prompt).
def _powershell_remedy(caller_class: str, script_hint: str) -> Tuple[str, str]:
    """``(remedy, exemplar)`` for the PowerShell leg, from the shared
    `_sanctioned_remedy.probe_remedy` so this banner and the spawn-shapes
    guard cannot name different outlets for one caller class."""
    remedy, exemplar = probe_remedy(caller_class, Dialect.POWERSHELL, script_hint)
    if caller_class == CALLER_EM and exemplar.startswith("python3 "):
        exemplar = _mb_python3_invocation() + exemplar[len("python3") :]
    return remedy, exemplar


def _resolve_caller(payload: Dict[str, Any], session_id: str) -> Tuple[bool, str, Optional[str]]:
    """``(is_subagent, script_hint, git_root)``; skips `resolve_git_root`
    entirely when the payload carries neither `agent_id` nor `agent_type`."""
    if not (payload.get("agent_id") or payload.get("agent_type")):
        return False, "", None
    git_root = resolve_git_root(payload.get("cwd"))
    if resolve_agent_class(payload, git_root) != AGENT_CLASS_SUBAGENT:
        return False, "", git_root
    return True, _sandbox_script_hint(git_root, session_id), git_root


def _seam_rewrite_command(result: Any) -> str:
    """The seam's rewritten command, from an AlternativeRecord or a legacy
    envelope dict; ``""`` when the seam confirmed nothing."""
    if isinstance(result, dict):
        hso = result.get("hookSpecificOutput")
        updated = hso.get("updatedInput") if isinstance(hso, dict) else None
    else:
        updated = getattr(result, "updated_input", None)
    if not isinstance(updated, dict):
        return ""
    return updated.get("command") or ""


def _seam_confirmed_rewrite(result: Any) -> bool:
    return bool(_seam_rewrite_command(result))


def _sandbox_script_hint(git_root: Optional[str], session_id: str) -> str:
    if not git_root or not session_id:
        return ""
    return str(Path(machinery_paths.share_dir(git_root, session_id)) / _SCRATCH_SCRIPT_NAME)


def _subagent_script_outlet(rewrite_command: str, script_hint: str) -> Tuple[str, str]:
    """Render the SUBAGENT-caller outlet for a seam-confirmed rewrite.

    `python3 -c` (the outlet the main-loop leg names) is a blocked
    indirection-wrapper shape for a subagent under
    `block_subagent_destructive_action` -- "there is NO subagent-honored
    override for this guard" -- so recommending it here would hand a
    subagent a command the very next guard in the chain rejects, the
    deadlock this rewrite closes (see module docstring). `python3 <path>`
    is not that shape and is not blocked for either caller class, so the
    outlet becomes: write the SAME script the seam already computed to a
    file under the session scratchpad, then invoke it by path.

    The script body is recovered from the seam's own
    ``<python3-invocation> -c <shlex.quote(script)>`` argv via
    `shlex.split` -- the exact reverse of `dispatch_checks.
    check_multiprobe_banner_rewrite`'s own `shlex.quote` at emission --
    rather than re-deriving the probe-to-script translation a second time;
    this is "consume, don't rebuild" applied to RENDERING the seam's answer,
    not to computing a new one.
    """
    script_body = ""
    argv: list = []
    if not _exceeds_tokenizable_ceiling(rewrite_command):
        try:
            argv = shlex.split(rewrite_command)
        except ValueError:
            argv = []
    if len(argv) >= 3 and argv[-2] == "-c":
        script_body = argv[-1]

    remedy, run_cmd = probe_remedy(CALLER_SUBAGENT, Dialect.BASH, script_hint)
    summary = remedy
    if script_body:
        example = (
            "write the script body below to the script path, then run:\n\n"
            "  %s\n\n"
            "Script body:\n%s" % (run_cmd, script_body)
        )
    else:
        example = "write the batched-probe script to the script path, then run `%s`" % run_cmd
    return summary, example


def _outlet_from_seam_result(
    result: Any, *, is_subagent: bool, script_hint: str
) -> Tuple[str, str]:
    """``(outlet_summary, outlet_example)`` for a seam-confirmed rewrite record."""
    rewrite = _seam_rewrite_command(result)
    if is_subagent:
        return _subagent_script_outlet(rewrite, script_hint)
    return ("the rewrite", rewrite)


def check(
    payload: Dict[str, Any], host_is_windows: Optional[bool] = None
) -> Optional[AlternativeRecord]:
    if os.environ.get(_OVERRIDE_ENV, "0") == "1":
        return None

    tool_name = payload.get("tool_name") or ""
    dialect = dialect_from_tool_name(tool_name)
    if dialect is None:
        return None

    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return None

    cmd = tool_input.get("command") or ""
    if not cmd:
        return None
    cmd = cmd.replace("\r", "")

    classification = _classify_for_dialect(cmd, dialect)
    if classification.tokens is None:
        _record_powershell_non_verdict(dialect, "unparseable command text")
        return None

    primary = classification.primary
    if primary is None or primary.shape is not Shape.MULTI_PROBE_BANNER:
        _record_powershell_non_verdict(
            dialect, "no MULTI_PROBE_BANNER match on the PowerShell leg"
        )
        return None

    session_id = payload.get("session_id") or ""
    if not isinstance(session_id, str):
        session_id = ""

    # AC16 callee-graph audit (see `_POWERSHELL_BANNER_GENERIC_SUMMARY`'s own
    # comment above): `check_multiprobe_banner_rewrite` classifies internally
    # with a BASH default and has no PowerShell leg to consult -- gate the
    # seam call to Bash explicitly rather than let a PowerShell `cmd` reach
    # its posix tokenizer. This branch is reachable ONLY after C6 widened
    # `MATCHERS`; before that, `check()` never ran on a PowerShell payload.
    if dialect is Dialect.POWERSHELL:
        ps_subagent, ps_hint, ps_root = _resolve_caller(payload, session_id)
        bypass_note = operator_override_note(_OVERRIDE_ENV, payload=payload, git_root=ps_root)
        remedy, exemplar = _powershell_remedy(
            CALLER_SUBAGENT if ps_subagent else CALLER_EM, ps_hint
        )
        return shape_advisory_record(
            spawn_shape_summary(_SHAPE_NAME, remedy),
            exemplar,
            guard_name=_RECORD_GUARD_NAME,
            override_env=_OVERRIDE_ENV,
            em_text=shape_context(
                _SHAPE_NAME, remedy, "%s\n  %s" % (exemplar, bypass_note)
            ),
        )

    # 2026-07-29 duty-of-care promotion: consult the sibling rewrite chain
    # entry's OWN confirmation for this exact command before deciding
    # whether to point the deny/advisory at a concrete outlet. 2026-08-06
    # (B2 friction fix, see module docstring "SUBAGENT-AWARE OUTLET"): the
    # unconfirmed case used to fall back to a fixed generic advisory that
    # named a template unrelated to the segment actually present -- a nag
    # this guard cannot discharge (no outlet describes THIS command) -- so
    # it now allows silently instead of firing an advisory with no
    # actionable, command-accurate content. BASH-only from this point on
    # (see the `dialect is Dialect.POWERSHELL` gate immediately above).
    seam_result = check_multiprobe_banner_rewrite(cmd, session_id)
    if not _seam_confirmed_rewrite(seam_result):
        return None

    is_subagent, script_hint, git_root = _resolve_caller(payload, session_id)

    summary, example = _outlet_from_seam_result(
        seam_result, is_subagent=is_subagent, script_hint=script_hint
    )
    bypass_note = operator_override_note(_OVERRIDE_ENV, payload=payload, git_root=git_root)
    legacy_summary = (
        "%s. %s" % (summary, bypass_note) if is_subagent else "rewrite. %s" % bypass_note
    )
    # Advisory only, never a deny, on every host. The EM's outlet is
    # the seam's own rewrite (a ReadyCommand); a subagent's is a script it
    # writes first, so that one is an AdaptableOffer.
    return shape_advisory_record(
        spawn_shape_summary(_SHAPE_NAME, summary),
        example,
        guard_name=_RECORD_GUARD_NAME,
        override_env=_OVERRIDE_ENV,
        ready=not is_subagent,
        em_text=shape_context(_SHAPE_NAME, legacy_summary, example),
    )
