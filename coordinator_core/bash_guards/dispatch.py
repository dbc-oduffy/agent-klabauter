"""coordinator_core.bash_guards.dispatch -- naked-Python PreToolUse(Bash)
dispatcher. Python port of DoE's ``coordinator/hooks/scripts/
preuse-bash-dispatch.sh``, per the W3a/W3b naked-Python hook migration recipe
(scratch/subagent-sandbox/bash-to-python-migration/W3a-preuse-bash-recipe.md
Sec(c)).

Runs BOTH guard cohorts in one process (collapsing what was ~14 separate
`bash.exe` spawns on the legacy dispatch chain into a single `python3`
invocation -- the whole point of the Windows cold-start-tax fix this
migration exists for):

  1. The subagent-identity cohort ported/added as discovery-style modules in
     this package (``block_reviewer_bash_outside_allowlist``, ``block_subagent_destructive_
     action``, ``block_subagent_commit`` -- CLASS="hard-deny";
     ``block_illegal_filename`` -- CLASS="advisory"). Each exposes
     ``check(payload) -> dict | None`` per write_guards/INTERFACE.md.
     ``nudge_subagent_scoped_commit`` (formerly cohort-1 advisory position 6)
     was RETIRED 2026-07-24 in the same change that added
     ``block_subagent_commit`` -- that module's identity-gate + git-commit
     detection is what ``block_subagent_commit`` builds on, with the verdict
     flipped from advisory-allow to hard-deny and the scoped-pathspec
     exemption removed; leaving both registered would have shipped a
     two-gate stack for the same rule.
  2. The 11 checks in ``dispatch_checks.py`` -- ``check_<name>(cmd,
     session_id[, cwd]) -> dict | None``, mirroring their bash predecessors
     own sourceable-function contract.

Combined cross-cohort order (recipe Sec(c) "Phase structure to preserve
exactly", extended to fold in cohort 1): this dispatcher does NOT batch
"all hard-deny checks first, then soft/content/advisory" across cohorts --
that shape was this module first draft and it is a PARITY BREAK against
legacy. The legacy runtime is 6 SEPARATE PreToolUse:Bash hook processes,
first-non-empty-stdout-wins, in hooks.json REGISTRATION order:

  1. preuse-bash-dispatch.sh (the 11-check fold), which INTERNALLY runs its
     own hard -> soft -> content -> advisory phases in this order:
       a. check_no_verify                  (hard, fail-closed)
       b. check_destructive_git_orphan     (hard, fail-closed)
       c. check_destructive_rm             (hard, fail-closed)
       d. check_destructive_git_clean      (hard, fail-closed)
       e. check_destructive_git_revert     (hard, fail-closed)
       f. check_blanket_git_add            (hard, fail-closed)
       g. check_runaway_find               (hard, fail-closed)
       h. check_offer_git_c                (soft, fail-open; cwd-forwarded)
       i. check_validate_commit            (content, fail-open, NOT
                                             crash-deny-routed)
  2. block_illegal_filename       (cohort 1, Bash leg -- advisory, fail-open)
  4. block_reviewer_bash_outside_allowlist (cohort 1 -- hard, fail-closed)
  5. block_subagent_destructive_action     (cohort 1 -- hard, fail-closed)
 5a. block_subagent_commit                 (hard, fail-closed) -- NO legacy
     bash predecessor; added 2026-07-24 (M4) as the structural teeth for
     the no-self-commit rule (AC6/AC13). Pinned alongside the three guards
     above -- all four fire on git-history protection or identity
     confinement, which outrank a machine-load deny. Supersedes
     ``nudge_subagent_scoped_commit`` (formerly position 6, RETIRED here).
 5b. check_test_suite_invocation           (hard, fail-closed) -- NO legacy
     bash predecessor; added 2026-07-23 for DoE's DR-088 test-breadth ladder.
     It has no parity ordering to preserve, so it sits at the tail of the
     hard-deny run: every guard above it protects git history or an identity
     confinement, both of which outrank a machine-load deny when two would
     fire on the same command.
 5c. check_raw_pid_liveness                (hard, fail-closed) -- NO legacy
     bash predecessor; added 2026-07-27 (DoE C14/RAW-PID-LIVENESS-GUARD) to
     close the RAW-PID-LIVENESS tripwire's long-standing "forthcoming"
     mechanical-enforcement tier. Not identity-gated (unlike 5/5a/5b above,
     it fires on EVERY caller including the EM -- the raw-pid liveness
     anti-pattern is wrong regardless of who types it), and has no parity
     ordering to preserve, so it sits at the very tail: nothing above it
     shares its detection surface.
 5d. block_worktree_creation                (hard, fail-closed) -- NO legacy
     bash predecessor; added 2026-07-28 (coordinator-content-repo, fleet-wide structural
     git-worktree ban, main-loop leg). Not identity-gated, same posture as
     5c: `block_subagent_destructive_action` (5) already denies `git
     worktree add` but ONLY for a resolved subagent, leaving the main-loop
     EM exempt -- this guard has no such exemption. Positioned after 5c for
     the same reason: no parity ordering to preserve, and it shares no
     detection surface with anything above it (it classifies exclusively on
     `git worktree <subcommand>`, never on the destructive-action cohort's
     broader git/rm/chmod surfaces).
 5e. block_approval_sentinel_creation       (hard, fail-closed) -- NO legacy
     bash predecessor; added 2026-07-28 (coordinator-content-repo, doctrine-approval
     sentinel un-creatable-by-agent guard). Not identity-gated, same
     posture as 5c/5d -- the EM is exactly who this sentinel exists to
     constrain, so an EM exemption would defeat its own purpose. Registered
     directly adjacent to 5d ahead of `offer-git-c` for the identical
     short-circuit reason (see its own registration comment above and its
     module docstring "REGISTRATION ORDERING").
 5g. block_stash_destruction                (hard, fail-closed) -- NO legacy
     bash predecessor; added 2026-07-30 (coordinator-content-repo) as the main-loop leg of
     the `git stash drop`/`clear` ban. Entry 5 already classifies both verbs
     as a deny, but its identity gate fails OPEN when no subagent resolves,
     so an EM-typed `git stash drop` was allowed -- and the EM is the caller
     with the most stack drift between its own stash push and its own drop
     (confirmed live: an EM dropped `stash@{0}` believing it its own, and it
     described a peer session's work). Not identity-gated, same posture as
     5c-5f. Deliberately narrower than entry 5: `pop`/`apply` stay allowed
     for the EM, since `pop` is its own restore path -- see that module's
     "WHY DROP/CLEAR AND NOT POP/APPLY".

Because each of the (now 5, post-2026-07-24 retirement of the former #6
advisory nudge) legacy-shaped processes only ever emits EITHER nothing
(silent allow) OR a single deny/advisory envelope, "first-deny-wins" and
"first-non-empty-stdout-wins" coincide: the combined dispatcher below is
therefore ONE FLAT SEQUENTIAL LIST in exactly this 1a..1k, 2, 3, 4, 5, 5a,
5b, 5c order, evaluated strictly top-to-bottom, returning the first
non-``None`` result. Each entry error-handling (crash-deny vs fail-open) is decided by
its OWN class (hard vs soft/content/advisory), not by its position in a
batched phase -- see the per-entry ``fail_closed`` flag in ``guard_chain``
below. F1 (one guard crash must not swallow later guards) still holds
per-entry, uniformly across both cohorts.

check_validate_commit (1i, "content") is deliberately NOT crash-deny-routed
even though it sits between the hard chain and the advisory phase: its bash
predecessor is fail-open on every standalone error path already (non-git-
repo, absent/erroring bin/ delegate, unparseable commit subject); porting it
to fail-CLOSED-on-exception would be a genuine behavior change this
migration must not introduce.

Parse-once contract (recipe Sec(c) "Parse-once contract to preserve"):
stdin is read and ``json.loads``-parsed exactly ONCE by the caller (this
module ``evaluate_payload_json``); ``tool_name``/``command``/``session_id``/
``cwd`` are extracted once at the top. Non-``Bash`` ``tool_name`` -> ``None``
(the caller stub then emits nothing / fail-open ALLOW). CRLF is stripped
ONCE here at dispatcher level AND, per-check, redundantly-but-safely again
inside each ``check_*``/``check(payload)`` call (this double-strip discipline
is deliberate -- see ``dispatch_checks`` module docstring -- so a check
function copy-pasted or reused standalone later does not regain the CRLF bug
the original bash comment explicitly guards against).

F0 (per-target git resolution) is NOT this module concern -- it lives
entirely inside ``check_destructive_rm``/``check_destructive_git_orphan``/
``check_destructive_git_revert`` (each does its own per-target/per-segment
``git -C <dir>`` resolution). This dispatcher passes ``cwd`` to exactly THREE
checks (``check_offer_git_c``; since 2026-07-16 per code-reviewer Finding
2, ``check_validate_commit`` -- its Check 5/7/8 git calls are cwd-sensitive
and were previously silently resolving against this process's own
``os.getcwd()`` instead; and, since 2026-08-19,
``check_heredoc_repo_write_advise``, which takes it as its containment root
and RESOLVES NOTHING -- pure path arithmetic, no git call of any kind, so it
adds no per-check git resolution to this hot path) and must never widen that further to a shared
dispatcher-level ``resolve_git_root()`` reused across checks (recipe Sec(e)
F0 hazard -- "a single resolve_git_root() call accidentally reused as a
shared, dispatcher-level git root passed into EVERY check function" is the
named regression shape).

F1 (one guard crash must not swallow later guards) is realized by wrapping
EACH check call in its OWN ``try/except`` inside the loop -- never one outer
``try`` around a whole phase (recipe Sec(e) F1 "concrete hazard to name for
a reviewer": an outer-try shape would abort the WHOLE chain on the first
exception, silently skipping checks after the one that raised, which is
only accidentally indistinguishable from correct behavior when the raising
check happens to be positioned where a real deny would occur -- NOT a
general guarantee).

F2 (module-level namespace collisions) is closed structurally by Python
per-module/per-function scoping (no ``source``-equivalent leaking locals into
a shared namespace) AND, within ``dispatch_checks.py``, by every
``COORDINATOR_OVERRIDE_*``/``COORDINATOR_ALLOW_*`` env read being an INLINE
``os.environ.get(...)`` call inside each check function body -- see
``dispatch_checks._override()``, called fresh at every site, never hoisted to
module scope.

Port of: preuse-bash-dispatch.sh (DoE 2f8b8450, 2026-07-16)
Spec backlink: scratch/subagent-sandbox/bash-to-python-migration/
W3a-preuse-bash-recipe.md Sec(c)
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Dict, FrozenSet, List, Optional, Tuple, Union

if TYPE_CHECKING:
    from coordinator_core.guard_messages.alternative_record import AlternativeRecord
    from coordinator_core.bash_guards._command_tokenizer import ResolvedCommand as _ResolvedCommand

from coordinator_core.bash_guards._advisory_value import (
    AdvisoryValue,
    resolve_suppressed_envelope as _resolve_suppressed_envelope,
    suppress_advisory as _suppress_advisory,
)
from coordinator_core.bash_guards._platform_verdict import (
    resolve_host_is_windows as _resolve_host_is_windows_public,
)
from coordinator_core.bash_guards._tool_names import (
    COMMAND_TOOL_NAMES,
)
from coordinator_core.bash_guards._dialect import (
    Dialect as _Dialect,
    dialect_from_tool_name as _dialect_from_tool_name,
)
from coordinator_core.git.repo_root import show_toplevel as _show_toplevel
from coordinator_core.session.guard_unlock_sentinel import (
    annotate_deny as _annotate_unlock,
    consume as _consume_unlock,
)
from coordinator_core.bash_guards import dispatch_checks as _dc
from coordinator_core.bash_guards import guard_table as _guard_table
from coordinator_core.bash_guards.leg_attribution import leg as _leg


def _check_deadline(phase: str) -> None:
    """Raise `DeadlineStop(phase)` when a preuse dispatch is past its deadline. A no-op unless
    `hooks._preuse_phases` is already loaded: importing it here would drag the hooks package
    into the cold guard chain, and nothing could be bound without it."""
    mod = sys.modules.get("coordinator_core.hooks._preuse_phases")
    if mod is not None and mod._HOOK_DEADLINE.get() is not None:
        mod.check_deadline(phase)


import contextvars as _contextvars

from coordinator_core.guard_advisory_counter import (
    record_advisory_fire as _record_advisory_fire_impl,
    record_deny_fire as _record_deny_fire_impl,
)
from coordinator_core.bash_guards.chain_arrival_ledger import (
    record_chain_arrival as _record_chain_arrival_impl,
)

_VERDICT_ONLY: "_contextvars.ContextVar[bool]" = _contextvars.ContextVar(
    "bash_guard_verdict_only", default=False
)
"""True while a dispatch runs in verdict-only mode: the chain computes its envelope and
writes no claim, chain-arrival, advisory/deny-fire or advisory-dedupe record."""

_VERDICT_ONLY_ENV = "COORDINATOR_GUARD_VERDICT_ONLY"


def _resolve_verdict_only(verdict_only: Optional[bool]) -> bool:
    """An explicit flag wins; ``None`` reads ``COORDINATOR_GUARD_VERDICT_ONLY == "1"``."""
    if verdict_only is not None:
        return bool(verdict_only)
    import os

    return os.environ.get(_VERDICT_ONLY_ENV) == "1"


def _record_advisory_fire(guard_name: str, session_id: str, cwd: Optional[str] = None) -> None:
    if _VERDICT_ONLY.get():
        return
    _record_advisory_fire_impl(guard_name, session_id, cwd)


def _record_deny_fire(
    guard_name: str,
    session_id: str,
    cleared: bool,
    cwd: Optional[str] = None,
    command: object = None,
) -> None:
    if _VERDICT_ONLY.get():
        return
    _record_deny_fire_impl(guard_name, session_id, cleared, cwd, command)


def _record_chain_arrival(
    session_id: str, has_agent_id: bool, cwd: Optional[str] = None
) -> None:
    if _VERDICT_ONLY.get():
        return
    _record_chain_arrival_impl(session_id, has_agent_id, cwd)


from coordinator_core.warm.caller_context import (
    resolve_caller_context as _resolve_caller_context,
)
from coordinator_core.bash_guards._advisory_dedupe import (
    advisory_dedupe_key as _advisory_dedupe_key,
    already_advised as _already_advised,
    mark_advised as _mark_advised,
    silence_repeat_advisory as _silence_repeat_advisory,
)


def _resolve_gitdir_for_dedupe(*args: Any, **kwargs: Any) -> Any:
    """Deferred `_write_bump_marker.resolve_gitdir`; a module-level name so tests can patch it."""
    from coordinator_core.bash_guards._write_bump_marker import resolve_gitdir

    return resolve_gitdir(*args, **kwargs)


def _resolve_command_positions(*args: Any, **kwargs: Any) -> Any:
    """Deferred `_command_tokenizer.resolve_command_positions`; a module-level name so tests can patch it."""
    from coordinator_core.bash_guards._command_tokenizer import resolve_command_positions

    return resolve_command_positions(*args, **kwargs)


# P070-C3 (eager-import ratchet): the ~34 out-of-line guard-check imports that
# used to sit here at module top are now deferred into `_build_guard_chain`
# (lever (a) of docs/plans/2026-09-11-every-bash-call-pays-23k-lines-of-guard.md
# § "The permitted lever set at C3") -- every one of them is referenced ONLY
# inside that function's lambdas/GuardEntry construction, never at true
# module-execution scope, the same shape `block_disarm_marker_sentinel_
# creation`'s own pre-existing deferred import already established here.
# `_record_write_claims` (`write_claim_record.record_write_claims`) is
# deferred identically into `_record_bash_write_claims`, its sole caller.
# The subset of MATCHERS symbols `_any_declared_matchers` also reads is
# re-imported there under the same rule -- see that function's own deferred
# block for why duplicating the import (rather than sharing across functions)
# is the safe shape given this module's circular-import constraints.


class GuardBand(Enum):
    """The three sequenced bands `guard_chain` below is split into --
    CONFINEMENT_DENY, then ADVISORY_REWRITE, then PLATFORM_CONDITIONED_DENY
    last (CBS-C1, 2026-07-29). Explicit per-entry field, deliberately NOT
    derived from a guard's own `fail_closed` flag: `fail_closed` is
    exception-routing policy (crash-deny vs swallow-as-allow) and is
    orthogonal to which band a guard's OWN verdict vocabulary belongs to --
    the two PLATFORM_CONDITIONED_DENY guards are `fail_closed=True` (a
    crash in them still fails closed) yet must run in the LAST band, after
    every rewrite, for the empirically-tested reason their own registration
    comment below records.

    Band semantics (binding on every entry, not just the named guards):
      - CONFINEMENT_DENY runs to completion in the sense that none of its
        guards ever return a rewrite verdict or an early "allow" with
        content -- every entry in this band emits either a deny or silent
        None, so "first non-None wins" and "first deny wins" coincide here
        by construction.
      - Within ANY band, first deny wins -- registration order is
        precedence order, and a later deny in the same band is discarded
        (never evaluated-and-compared; the loop below still short-circuits
        on the first non-None result, exactly as it always has).
      - ADVISORY_REWRITE is NOT a first-deny-wins band in spirit -- its
        currency is rewrites/advisories, not denials -- but it keeps
        today's first-non-None-wins short-circuit mechanically, same as
        every other band.
      - A crashing guard's `_crash_deny` return keeps its immediate-return
        property regardless of band.
    """

    CONFINEMENT_DENY = "confinement-deny"
    ADVISORY_REWRITE = "advisory-rewrite"
    PLATFORM_CONDITIONED_DENY = "platform-conditioned-deny"


_OVERRIDE_KEY_PREFIXES = ("COORDINATOR_OVERRIDE_", "COORDINATOR_ALLOW_")

_OverrideIdentity = FrozenSet[Tuple[str, str]]


def _override_env_identity(payload: Optional[Dict[str, Any]]) -> _OverrideIdentity:
    """Hashable identity of the override env ONE call would be evaluated
    against -- the cache-key term that makes a memo of a guard verdict safe to
    share between callers.

    Resolves the same way ``dispatch_checks._override`` does (C14c): prefer a
    per-call ``payload["env"]`` mapping, fall back to ambient ``os.environ``.
    Only ``COORDINATOR_OVERRIDE_*``/``COORDINATOR_ALLOW_*`` keys are captured,
    because those are the only names ``_override``/``operator_override_note``
    consult; a full env snapshot would key on PATH churn and defeat the cache.

    NEGATIVE SPEC. This is not a permission check and never decides anything --
    it only distinguishes two calls that must not share a cached verdict. A
    caller reading a truthiness out of the returned set is misusing it; ask
    ``_override`` instead. And it is computed per call, never memoised at
    module scope: the whole point is that ambient env differs between the
    process that fills the cache and the process that reads it.
    """
    import os

    env: Any = None
    if isinstance(payload, dict):
        candidate = payload.get("env")
        if isinstance(candidate, dict):
            env = candidate
    if env is None:
        env = os.environ
    return frozenset(
        (str(k), str(v))
        for k, v in env.items()
        if isinstance(k, str) and k.startswith(_OVERRIDE_KEY_PREFIXES)
    )


@dataclass(frozen=True)
class GuardEntry:
    """One registered entry in ``guard_chain`` (H1, 2026-07-30 --
    os-aware-guard-advisory-defaults row H1). Replaces the former bare
    ``(name, fn, fail_closed, band)`` 4-tuple with a frozen dataclass so a
    fifth field (``advisory_value``) can carry a DEFAULT -- a tuple has no
    defaults, so a 4-tuple entry written by the author of a guard added
    after this change would raise ``ValueError`` on unpack (a crash) the
    moment any code unpacks 5 elements, which is worse than the required
    "an unclassified guard defaults to SHOWN" (AC-4). A dataclass field
    defaulting to ``AdvisoryValue.UNCLASSIFIED`` renders SHOWN while a
    separate registry-validation test (H5) fails loud on any REGISTERED
    guard still carrying that default (AC-1) -- those two requirements are
    only jointly satisfiable with a defaulted field plus a separate test;
    do not collapse them into one check, and do not swap this for a
    ``NamedTuple`` (no per-field defaults on positional construction there
    either).

    Fields:
      name           -- the guard's registration name (unique per entry).
      fn             -- zero-arg closure invoking the guard's own check.
      fail_closed    -- crash-routing policy (see module docstring F1).
      band           -- the `GuardBand` this entry's own verdict vocabulary
                        belongs to (module docstring above).
      advisory_value -- (H1; consumed starting H4) the guard's OS-aware
                        advisory classification -- see `_advisory_value.
                        AdvisoryValue`. Defaults to `AdvisoryValue.
                        UNCLASSIFIED`; every entry classified at H3 sets
                        this explicitly, INCLUDING every `CONFINEMENT_DENY`
                        entry (an exemption for the band that matters most
                        would be a hole in AC-1).
      matchers        -- (C1, docs/plans/2026-08-07-command-guards-fire-
                        under-both-tool-names.md) the command tool names
                        this entry's own detection can read, as a subset of
                        `_tool_names.COMMAND_TOOL_NAMES`. Same defaulted-
                        field shape as `advisory_value` above, for the same
                        reason: the default (`("Bash",)`) is load-bearing --
                        any entry not explicitly widened behaves EXACTLY as
                        it did before this field existed, so introducing it
                        is inert until a guard opts in. Governs CHAIN ENTRY
                        ONLY (whether `evaluate_payload_json`'s loop calls
                        this entry's `fn` at all for the observed
                        `tool_name` -- see that loop's own skip) and confers
                        nothing on a module a registered guard calls
                        internally; widening a delegating guard requires
                        auditing its own callee graph separately.
    """

    name: str
    fn: "Callable[[], Optional[Union[AlternativeRecord, Dict[str, Any]]]]"
    fail_closed: bool
    band: GuardBand
    advisory_value: AdvisoryValue = AdvisoryValue.UNCLASSIFIED
    matchers: Tuple[str, ...] = ("Bash",)


_CRASH_TRIGGER_SUBSTRINGS: Dict[str, Tuple[str, ...]] = _guard_table.CRASH_TRIGGERS
"""Per-guard necessary preconditions, used ONLY on the crash path to scope a
fail-closed deny to the class of command the crashed guard actually polices.

Each entry must be **provably wider** than its guard's own matching: every
command the guard could deny has to contain at least one of these substrings.
These are not guesses about what the guard "looks like it governs" -- each is
read off the guard's own first-branch early return, which is why the mapping
is keyed by guard name rather than derived from anything heuristic:

  - ``check_no_verify``            -- ``re.search(r"\\bgit\\b", flat)``
  - ``check_destructive_git_orphan`` -- ``re.search(r"\\bgit\\b", cmd)``
  - ``check_destructive_git_clean``  -- ``\\bgit\\b`` AND ``\\bclean\\b``
  - ``check_destructive_git_revert`` -- ``\\bgit\\b`` (then a verb test)
  - ``check_blanket_git_add``        -- ``re.search(r"\\bgit\\s+add\\b", cmd)``
  - ``check_destructive_rm``         -- ``re.search(r"\\brm\\b", cmd)``
  - ``check_runaway_find``           -- ``re.search(r"\\bfind\\b", cmd)``
  - ``check_stale_write``            -- a ``>`` token or a ``tee`` head
  - ``block_worktree_creation``      -- ``_WORKTREE_WORD_RE`` on the raw text
  - ``p4_verb_fence``                -- a p4/git/attrib/chmod head, ``P4ALIASES``,
                                        ``-EncodedCommand``, or a governed mention
  - ``block_stash_destruction``      -- ``_STASH_WORD_RE`` on the raw text
  - ``guard_repo_setup_claude_home_refusal`` -- a scaffold-mechanism marker

A word-boundary regex is strictly narrower than the bare substring, and the
two conjunction cases are weakened to one conjunct, so each entry over-matches
on purpose. **A guard absent from this mapping keeps today's chain-wide deny
on crash** -- omission is the safe direction, and no guard should be added
here without reading its early returns and confirming the widening.

The membership test runs against a UNION of normalized variants, not a single
pipeline -- see ``_crash_probe_variants``. Claiming that only ``_crlf_strip``
and ``_join_backslash_newlines`` can manufacture a keyword is FALSE and was
the premise two live crash-path bypasses rested on: ``_strip_ws_quoted_spans``
merges the text flanking a span it deletes, and
``_normalize_git_exe_head_to_bare`` rewrites a ``GIT.EXE`` head to bare
``git``. Each guard normalizes differently, and one of those transforms can
remove a keyword as well as introduce one, so no single normalized string is
wider than all of them.

A derivation is only as good as the normalizations it accounts for, and prose
asserting the derivation was done is not the derivation. What proves each
entry is the per-guard property test in
``tests/test_crash_trigger_is_wider_than_its_guard.py``: for every command the
guard denies, its trigger matches. Do not add an entry here on a reading of
the guard's early returns alone.

Every trigger is lowercase: ``_crash_probe_variants`` case-folds the text it
searches, because the guards' own matching folds case (``normalize_executable_
basename``, ``SentinelCreationDetector._is_target``).
"""


_CRASH_DENY_EXEMPT: Tuple[Tuple[str, str], ...] = (
    (
        "block-topic-branch",
        "advisory only, never denies; the held-branch push deny is block-held-push",
    ),
    (
        "block-noncanonical-branch-creation",
        "denies only inside a hazard repo resolved at call time, so no command text alone proves a crash-path deny",
    ),
    (
        "block-dev-repo-sentinel-removal",
        "its deny leg depends on the resolved repo carrying the dev-repo sentinel, not on command text alone",
    ),
    (
        "block-subagent-plan-body-bash-write",
        "denies only for a subagent caller, which a command-text trigger cannot carry",
    ),
    (
        "deny-subagent-engine-fire",
        "denies only for a subagent caller, which a command-text trigger cannot carry",
    ),
    (
        "guard-subagent-heavy-ue-launch",
        "denies only for a subagent caller, which a command-text trigger cannot carry",
    ),
    (
        "guard-heavy-command-admission",
        "denies by caller identity and measured host state, so no command text alone proves a crash-path deny",
    ),
    (
        "block-reviewer-bash-outside-allowlist",
        "denies every command a confined reviewer runs that is not on its allowlist, so any text can deny",
    ),
    (
        "block-subagent-destructive-action",
        "eight surface probes plus an unresolved-argv0 default-deny; no single necessary substring set",
    ),
    (
        "block-subagent-commit",
        "its pre-filter is 'commit' plus a 24-name hand-maintained op set plus python -c; a copy here would drift",
    ),
    (
        "guard-host-subagent-bash-ban",
        "denies every Bash command for a dispatched agent on an opted-in host; the command text is irrelevant",
    ),
    (
        "guard-host-subagent-bash-spawn-shapes",
        "denies by token-structure shape (loops, pipe stages, echo banners, % alias); no necessary substring",
    ),
    (
        "check-test-suite-invocation",
        "its dynamic pre-filter matches whatever test command the repo configures, which is arbitrary text",
    ),
    (
        "guard-post-executor-verification",
        "denies by token-structure shape (a pytest command word in any segment); no necessary substring",
    ),
    (
        "guard-doctrine-surface-bash-write",
        "its trigger set is the runtime governed-surface manifest plus indirection markers, not a fixed list",
    ),
    (
        "multiprobe-banner",
        "shape classifier over probe segments (echo/printf/git/pwd/date) joined by ===; no cheap necessary substring",
    ),
    (
        "plumbing-and-loops",
        "shape classifier over loops, head/tail pipes and PowerShell foreach aliases; no cheap necessary substring",
    ),
)
"""Fail-closed guards that keep the chain-wide deny on crash because no cheap,
provably-wider necessary precondition exists for them. Each entry is a
decision, not an omission: ``tests/test_crash_deny_out_of_class_coverage.py``
requires every fail-closed guard to be in exactly one of this tuple and
``_CRASH_TRIGGER_SUBSTRINGS``. Moving a guard out means deriving its trigger
from its own early returns and proving it with a per-guard property case."""


_SENTINEL_ELIGIBLE_ADVISORY_GUARDS: "frozenset[str]" = frozenset(
    {"bump-foreign-repo-write", "bump-outside-repo-write"}
)
"""Explicit per-guard opt-in for in-session-operator-unlock sentinel
eligibility among `fail_closed=False` `guard_chain` entries -- Review:
coordinator:code-reviewer P1 (re-derived independently by
review-integrator). Membership rule: a `fail_closed=False` guard belongs
here only if (a) it composes a genuine `permissionDecision: "deny"` on a
normal, non-crash path, AND (b) a sentinel drop is an appropriate remedy
for that deny -- a product judgment made per guard, not a mechanical
consequence of (a) alone. `validate-commit` and
`git-commit-safe-commit-advise` satisfy (a) but fail (b), so they stay
out; see the rationale below. Do not trust any historical count of how
many `fail_closed=False` entries satisfy (a) -- three independent audits
of this chain (two, then four, then five) each found one the last had
missed, so a stated number invites a false sense that the census is
closed rather than a reflection of the actual test. To determine (a) for
a given guard, read its backing module and confirm it can return a
`{"permissionDecision": "deny", ...}` envelope (directly, or via
`_hook_envelope.deny()`) on a path that isn't a bare exception-swallow
`return None`/allow default -- `guard_chain`'s own entries name each
guard's backing check. Audit history, not a live count: a first walk
found two (`bump-foreign-repo-write`, `bump-outside-repo-write`); a
second found two more (`validate-commit`,
`git-commit-safe-commit-advise`); a third found a fifth
(`inprocess-search`, correctly excluded here -- its deny means "already
answered", not "refused", and satisfies (a) but not (b) for the same
reason as the commit-safety pair below).

Every `fail_closed=True` (CONFINEMENT_DENY / PLATFORM_CONDITIONED_DENY)
guard stays unconditionally sentinel-eligible (see `_sentinel_eligible`'s
own computation in `evaluate_payload_json`'s loop) -- this allowlist scopes
ONLY the `fail_closed=False` population, restoring the two `bump-*` speed
bumps to clearable/advertised (the original defect this dispatch's parent
fix addressed) while leaving `validate-commit`'s strict-mode scope deny and
`git-commit-safe-commit-advise`'s foreign-staged-index deny NON-clearable
by a sentinel drop -- both are commit-safety denies on a worktree nine-plus
concurrent sessions share, and a single sentinel drop suppressing either
would reintroduce the exact "one session's commit absorbs another's staged
work" hazard `block-subagent-stash-creation`'s own module docstring records
a live incident of, for a different guard in the same worktree-sharing
class. Widening this set to include either commit-safety guard is a
product decision (does a sentinel drop become an appropriate remedy for a
commit-safety deny), not a mechanical consequence of anything here -- if
that is ever wanted, it belongs in a plan of its own, not a silent
allowlist edit.
"""


_RESOLUTION_CLASS_PHRASES: Dict[str, str] = {
    "resolved-engine": "resolved engine",
    "live-working-tree": "live working tree",
    "unresolved": "unresolved",
}
"""Human-readable phrases for DoE's opaque ``resolution_class`` strings, used
ONLY to render the crash-deny envelope. The three keys are owned by DoE's
``coordinator/hooks/scripts/preuse-bash-dispatch.py``/``_engine_root`` and
are treated as opaque here -- nothing is imported from that repo, and any
value absent from this mapping (``None`` included) renders no engine note at
all, restoring the envelope to its pre-``resolution_class`` text exactly.
"""


def _crash_deny_is_out_of_class(guard_name: str, cmd: str) -> bool:
    """True when a crashed fail-closed guard can be skipped instead of denying.

    Answers one question: could this guard, had it not crashed, possibly have
    denied THIS command? If its own necessary precondition is absent, the
    answer is provably no -- the guard would have returned ``None`` -- so
    skipping it and continuing the chain denies nothing the guard would have
    allowed, while leaving the rest of the chain (and the Bash tool) working.

    Fails toward denial on every uncertain path: an unmapped guard, or any
    exception raised while computing the answer, returns ``False`` and restores
    the chain-wide deny.

    An EMPTY command is not an uncertain path and is skippable: no token can be
    present in it, and there is nothing for a guard to have denied. The prose
    here previously listed it alongside the fail-toward-denial cases, which never
    matched the code.
    """
    triggers = _CRASH_TRIGGER_SUBSTRINGS.get(guard_name)
    if not triggers:
        return False
    try:
        variants = _crash_probe_variants(cmd or "")
    except Exception:  # noqa: BLE001 -- normalization must never widen the deny path
        return False
    return not any(token in variant for variant in variants for token in triggers)


def _crash_probe_variants(cmd: str) -> Tuple[str, ...]:
    r"""Every text the mapped guards could have run their precondition against.

    The trigger test must be wider than EVERY guard it is keyed for, and each
    guard normalizes differently before its own first-branch test. Two of those
    normalizations MANUFACTURE a keyword the raw text lacks, and a third DELETES
    one that the raw text has, so no single normalized string is a superset of
    all of them:

      - ``_crlf_strip`` + ``_join_backslash_newlines`` join across a deleted
        newline (``gi\<newline>t`` -> ``git``).
      - ``_strip_ws_quoted_spans`` deletes a whitespace-containing quoted span
        and MERGES the text flanking it, so ``gi"a b"t reset --hard HEAD~3``
        becomes ``git reset --hard HEAD~3``. ``check_destructive_git_orphan``
        runs it before its own ``\bgit\b`` test; the raw text carries no
        ``git``.
      - ``_normalize_git_exe_head_to_bare`` maps a ``GIT.EXE`` head to bare
        ``git``. ``check_destructive_git_revert`` runs it before its own
        ``\bgit\b`` test; a substring test on the un-normalized text is
        case-sensitive and misses it.
      - That same span deletion can also REMOVE a keyword, when the keyword
        lives inside the quoted span it deletes. A guard that does not strip
        (``check_no_verify`` tests its own flattened text) would still have seen
        it, so the stripped text alone is narrower than that guard.

      - ``shlex`` and the PowerShell tokenizer merge adjacent quoted and
        escaped fragments into one token, so ``touch .coordinator-over''ride-
        worktree-guard`` names the sentinel with no contiguous basename in the
        raw text. Every variant is therefore also searched with quote,
        backtick and backslash characters deleted.
      - Several guards fold case before comparing (``GIT.EXE``, a sentinel
        basename), so every variant is searched lowercased.

    So the answer is the union rather than a pipeline: a token found in ANY
    variant counts as present, which keeps the probe wider than each guard
    individually without having to decide which normalization dominates. Adding
    a variant can only widen the deny, never narrow it.
    """
    base = _dc._crlf_strip(cmd)
    base = _dc._join_backslash_newlines(base)
    variants = [cmd, base]
    for transform in (_dc._strip_ws_quoted_spans, _dc._normalize_git_exe_head_to_bare):
        try:
            variants.append(transform(base))
        except Exception:  # noqa: BLE001 -- a transform that raises drops its variant, never the rest
            continue
    try:
        variants.append(_dc._normalize_git_exe_head_to_bare(_dc._strip_ws_quoted_spans(base)))
    except Exception:  # noqa: BLE001
        pass
    variants.extend(_CRASH_QUOTE_CHARS_RE.sub("", variant) for variant in tuple(variants))
    return tuple(variant.lower() for variant in variants)


_CRASH_QUOTE_CHARS_RE = re.compile(r"""['"`\\]""")


def _guard_wanted(cmd: str) -> "Callable[[str], bool]":
    """`name -> bool`: whether `guard_table` says `cmd` can trigger guard `name`. Every guard is wanted when the
    probe variants cannot be computed (an uncertain path never prunes)."""
    try:
        variants = _crash_probe_variants(cmd or "")
    except Exception:  # noqa: BLE001 -- normalization must never narrow the chain
        return lambda _name: True
    return lambda name: _guard_table.trigger_wanted(name, variants)


def _carries_no_identity(payload: Any) -> bool:
    """True when `payload` holds no subagent signal at all (no `agent_id`, `agent_type`, `subagent_type`,
    nor a transcript under a `subagents` directory): the identity-keyed guards return None for it.

    invariant: stricter than each guard's own early return, never looser."""
    if not isinstance(payload, dict):
        return False
    if payload.get("agent_id") or payload.get("agent_type") or payload.get("subagent_type"):
        return False
    transcript = payload.get("transcript_path")
    return not (transcript and (not isinstance(transcript, str) or "subagents" in transcript))


def _crash_deny(guard_name: str, exc: BaseException, resolution_class: Optional[str] = None) -> Dict[str, Any]:
    """Dispatcher-authored generic deny -- mirrors bash
    ``_dispatch_crash_deny``. Fails closed so a buggy hard-deny guard never
    silently permits what it was supposed to block. The message is
    dispatcher-authored, NOT a pass-through of the guard own text.

    The remediation text is written to be actionable WITHOUT the Bash tool:
    once a hard-deny guard crashes, this dispatcher denies every subsequent
    Bash command in the session (including `echo probe`, `git status`, and
    committing already-verified work), so "invoke the standalone check
    function" or "re-run" is advice that requires the exact tool the crash
    just disabled. Confirmed 2026-07-28: a session lost entirely to this,
    unable to even hand-deliver its own bug report. The message must instead
    point at what a human/PM can do from OUTSIDE this session (open the
    guard file, run the repair in their own shell) -- see
    `cross-repo/inbox/2026-07-28-example-game-repo-em-sentinel-guard-fails-closed-and-
    bricked-bash.md`.

    BLAST-RADIUS DECISION (2026-07-29) -- **PARTIALLY REVERSED 2026-07-30 by
    PM ruling; read both halves before touching this path.**

    The original decision: return `_crash_deny(...)` IMMEDIATELY on the first
    crashing guard, without scoping the deny to "only the surface that guard
    governs". Considered and rejected then: narrowing the deny via a keyword
    pre-filter (does this command even mention the sentinel basename / a
    destructive verb / `git worktree`). The stated reason for rejecting it was
    that any such pre-filter is as bypassable as the guard logic it stands in
    for -- an adversarial caller could craft input that both trips the crash
    AND avoids resembling the guarded surface, making the narrowed path a
    genuine new bypass rather than merely a smaller blast radius. Exception-
    type narrowing was rejected on the identical ground.

    What reversed it, and what did NOT. Two things changed:

      1. The mitigation the original decision relied on -- "close the crash's
         root cause before it ships", i.e. land a shared helper's signature
         change and all its consumers as one atomic edit -- was tried and has
         now failed TWICE in three days on the same arity-mismatch shape
         (2026-07-28, and again 2026-07-30). A mitigation that depends on
         every future edit being atomic is a rule, not an artifact, and this
         package's own doctrine says a rule nothing discharges is unfinished
         work. The observed cost is total: every Bash call in every session on
         the machine denied, `echo probe` included, by a git-only guard.
      2. The rejection rests on an ADVERSARIAL caller. This workstream's
         ratified threat model says the opposite -- the caller is an eager
         agent, not an adversary -- and that same premise is what justifies
         declining `setsid`/`strace`/`doas` wrapper coverage elsewhere in this
         package. Holding an adversarial premise here while declining it there
         is incoherent; one of the two had to move.

    What survives the reversal, and is the whole reason it is safe: the
    original objection is CORRECT about hand-guessed pre-filters, and this is
    not one. `_CRASH_TRIGGER_SUBSTRINGS` is derived from each guard's own
    first-branch early return and is provably wider than the guard's matching,
    so a command that fails the trigger is one the guard itself would have
    returned `None` on. There is no input that the guard would deny and the
    trigger would skip -- that is a property of the derivation, not a hope
    about attacker behaviour. A guard with no entry in that mapping keeps this
    function's original chain-wide deny unchanged.

    So: deny-everything-on-crash is retained as the DEFAULT and as the
    fallback on every uncertain path, and is narrowed only where the widening
    is demonstrable per guard.

    ``resolution_class`` (cross-plane signal, 2026-08-05): the opaque engine-
    resolution class DoE's ``preuse-bash-dispatch.py`` computes via its own
    ``_engine_root.resolve_agent_klabauter_root_with_class()`` and feature-detects onto
    ``evaluate_payload_json`` -- see that function's own parameter. Threaded
    here so the deny envelope can name WHICH ENGINE crashed, which matters
    because the single most common crash cause is a sibling repo executing
    this repo's live working tree mid-edit (a multi-file rename leaves a
    module that imports fine and raises at call time) -- from the sibling's
    seat that is indistinguishable from the guard working correctly.
    ``live-working-tree`` is a legitimate, expected state on a co-development
    machine, not an error condition; naming it turns an invisible default
    into a visible, deliberate one. Unknown or absent values (``None``, or any
    string this function does not recognize -- DoE's three values are treated
    as opaque and forward-compatible, never imported) degrade silently: the
    envelope reads EXACTLY as it did before this parameter existed, never a
    partial phrase like "engine: None".
    """
    _engine_phrase = _RESOLUTION_CLASS_PHRASES.get(resolution_class)
    _engine_note = (" (engine: %s)" % _engine_phrase) if _engine_phrase else ""
    from coordinator_core.guard_messages.alternative_record import (
        AlternativeRecord as _AlternativeRecord,
        Audience as _Audience,
        EscalationRoute as _EscalationRoute,
    )
    from coordinator_core.guard_messages.render import render as _render

    return _render(
        _AlternativeRecord(
            verdict_kind="deny",
            guard_name=guard_name,
            members=(
                _EscalationRoute(
                    report_what="the guard name and exception above to whoever dispatched you",
                    authorize_what="a fix to the guard",
                ),
            ),
            summary=(
                "coordinator hook dispatcher: %s guard crashed (%s: %s)%s.\n\n"
                "This is a BUG IN THE GUARD, not a policy verdict -- your "
                "command was never inspected and was not found to violate "
                "anything. Failing closed regardless, so a crashed guard "
                "cannot silently permit what it would otherwise block: THIS "
                "command is denied, and so is every other command whose "
                "shape reaches the same crashing code path. If the crash is "
                "shape-conditioned (e.g. only trips on a specific pipe or "
                "flag combination), commands of a different shape -- "
                "`echo probe`, `git status`, committing work you have "
                "already finished and verified -- may still go through "
                "normally; try a trivial command to find out which case "
                "you are in.\n\n"
                "The most likely cause of a crash like this is NOT a bug "
                "in the guard's own logic: it is a peer session on this "
                "shared tree (standard practice here, no worktrees) "
                "mid-editing a module the guard's import chain pulls in -- "
                "an import line moved while a usage of it was still "
                "present, or similar -- which is not something opening "
                "the guard file will show you, since the file on disk may "
                "already be back to consistent by the time you read it. A "
                "real bug in the guard is still possible and worth "
                "checking, but do not assume one just because this "
                "message fired.\n\n"
                "This does NOT require the Bash tool to diagnose: file-"
                "reading tools reach the guard source directly, without "
                "Bash. Open agent-klabauter's "
                "`coordinator_core/bash_guards/` (the guard named above, or "
                "its dispatcher wiring in `dispatch.py`) to find and fix "
                "the crash. Escalating to a human or PM with their own "
                "shell remains available as a fallback, but is not the "
                "only option -- there is no rule that this can only be "
                "fixed from outside the session."
                % (guard_name, type(exc).__name__, exc, _engine_note)
            ),
        ),
        _Audience.EM,
    )


_PINNED_DICT_RETURNS: Dict[str, str] = {
    "block-drive-root-new-dir-bash-write": "box-degrading deny: returns the deny envelope dict",
    "block-symlink-escape-bash-write": "box-degrading deny: returns the deny envelope dict",
    "block-home-root-bash-write": "returns apply_guard_level's warn advisory below strict",
    "block-worktree-sentinel-creation": "returns apply_guard_level's warn advisory below strict",
    "block-approval-sentinel-creation": "returns apply_guard_level's warn advisory below strict",
    "bump-outside-repo-write": "returns apply_guard_level's warn advisory below strict",
    "bump-foreign-repo-write": "returns apply_guard_level's warn advisory below strict",
    "guard-doctrine-surface-bash-write": "returns apply_guard_level's warn advisory below strict",
}
"""Chain entries still allowed to return a non-deny envelope dict, each with the
reason. A dict from any other entry, or a deny dict from any entry, is a
guard bug and crash-denies. Count-pinned by ``test_guards_return_records_only``;
shrink-only."""


def _admit_guard_result(name: str, out: Any, payload: Optional[Dict[str, Any]]) -> Any:
    """Turn a guard's return into the envelope the loop consumes.

    ``None`` and an AlternativeRecord are the contract. A pinned non-deny dict
    passes through; anything else raises, which the loop routes as a crash.
    """
    if out is None:
        return None
    from coordinator_core.guard_messages.alternative_record import AlternativeRecord

    if isinstance(out, AlternativeRecord):
        return _render_record(out, payload)
    if isinstance(out, dict) and name in _PINNED_DICT_RETURNS:
        from coordinator_core.machine_profile import is_deny_envelope

        if not is_deny_envelope(out):
            return out
    raise TypeError("guard %r returned %s; return an AlternativeRecord" % (name, type(out).__name__))


def _deny_route_line_will_render(record: Any, payload: Optional[Dict[str, Any]]) -> bool:
    """True when ``annotate_deny`` will append this record's route key.

    Mirrors annotate_deny's route gate (payload present, positive EM audience,
    index reachable, valid key); any fault is False so the override note stays.
    """
    if not isinstance(payload, dict):
        return False
    try:
        from coordinator_core.guard_routes.keys import route_key, routes_index_reachable
        from coordinator_core.session.identity import resolves_em_audience

        route_key(record.guard_name.replace("_", "-"))
        return bool(routes_index_reachable() and resolves_em_audience(payload, None))
    except Exception:
        return False


def _render_record(record: Any, payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Render a guard's AlternativeRecord; the only place a record becomes an envelope.

    The audience is resolved only for a record that carries an Override. The
    override note is built here, for EM only, and not at all for a record whose
    ``em_text`` the EM render returns verbatim, nor for a deny whose route key
    (appended by ``annotate_deny``) replaces it.
    """
    from coordinator_core.guard_messages.alternative_record import Audience, Override
    from coordinator_core.guard_messages.render import render

    override = next((m for m in record.members if isinstance(m, Override)), None)
    if override is None:
        return render(record, Audience.EM)
    from coordinator_core.bash_guards._audience import resolve_audience

    audience, _caller_class = resolve_audience(payload if isinstance(payload, dict) else {})
    note = ""
    if (
        audience is Audience.EM
        and record.em_text is None
        and not (record.verdict_kind == "deny" and _deny_route_line_will_render(record, payload))
    ):
        from coordinator_core.bash_guards._helpers import operator_override_note

        note = operator_override_note(
            override.env_var,
            payload=payload,
            reason_placeholder="<reason>" if override.reason_shaped else None,
        )
    return render(record, audience, override_note=note)


_PLUGIN_ROOT_UNRESOLVED_GUARD_NAME = "plugin-root-unresolved"
"""Synthetic ``guard_name`` label ``resolve_plugin_root_loud`` records its
counted event under (``guard_advisory_counter.record_advisory_fire``'s first
positional argument is a bare string, not a registered ``GuardEntry.name`` --
see that module's own docstring, "Guard name and UTC timestamp only"). Not a
`guard_chain` entry itself: a plugin-root miss is a resolution-failure signal
one or more OTHER guards (C3's manifest read, C4/C5's ported guards) may hit
mid-evaluation, not a guard with its own detection surface."""


def resolve_plugin_root_loud(
    payload: Optional[Dict[str, Any]], session_id: str, cwd: str
) -> Optional[str]:
    """Resolve this call's ``plugin_root`` via the shared per-call accessor
    (``warm.caller_context.resolve_caller_context``), LOUD-fail-open on a
    miss rather than the silent ``None`` ``resolve_plugin_root()``'s existing
    cosmetic callers already tolerate (C2, state/dispatch-briefs/2026-08-28-
    the-four-folded-bash-guards-get-registered-not-folded/C2.md).

    Every consumer this dispatcher will grow that needs ``plugin_root`` (C3's
    manifest read, C4/C5's ported guards) is itself a CONFINEMENT_DENY guard
    that already fails open on a resolution miss -- a manifest-less guard has
    nothing to key its detection on, so it correctly declines rather than
    denies. A resolution failure passing silently through that fail-open path
    would therefore look identical to "nothing to deny here", which is wrong:
    an install with a broken/missing plugin root is a DEGRADED guard chain,
    not a clean one, and that degradation must be visible.

    Two DELIBERATELY REJECTED alternatives, both named so a future reader
    does not re-litigate them:

      - A hard fail-closed deny on a miss. Rejected -- bricks Bash entirely
        on an OSS-mirror install with no ``coordinator-claude`` plugin
        installed at all, which is a legitimate (if degraded) install shape,
        not a violation.
      - A silent fail-open (the status quo `resolve_plugin_root()` callers
        already have). Rejected -- a resolution failure of the confinement
        guards' own manifest source is not something today's chain can
        currently even notice happened.

    So: LOUD fail-open -- a `stderr` line (this dispatcher's existing
    diagnostic channel; see every other ``print(..., file=sys.stderr)`` in
    this module) plus a COUNTED event, via the already-landed
    ``guard_advisory_counter.record_advisory_fire`` (this module already
    imports it for the advisory-fire seam in the guard loop below -- this is
    a call to a landed mechanism, not a mechanism to build, per C2's own
    body). The counted event follows that recorder's own no-op-on-
    unresolvable-``session_id``/no-write-failure-propagation contract:
    wrapped in ``try/except Exception: pass`` here, exactly like every other
    call site of this recorder in this module, so a counter write failure can
    never turn this resolution miss into anything worse than the miss itself.

    NEITHER HALF OF "LOUD" REACHES THE CALLING AGENT TODAY (state/bug-
    backlog/2026-08-29-loud-and-counted-is-neither-*). The `stderr` line goes
    to the RESIDENT WARM SERVER's own stderr, a different process from the
    agent whose Bash call this dispatcher just allowed -- it never reaches
    that agent. The counted event lands in
    `state/subagent-share/<session_id>/advisory-fire-counts.jsonl`, but
    nothing in this tree reads that file back: no session-start step, no
    ceremony, no doctor probe, no report. So "LOUD" is accurate only about
    the mechanism's INTENT and its resident-process-local diagnostic; to the
    caller, a miss here is currently indistinguishable from a call this
    dispatcher had nothing to say about. Fixing that is tracked separately
    and is not this function's job -- do not infer observability from this
    docstring alone.

    Returns ``None`` on a miss (never raises) -- the caller (a future
    consuming guard) is responsible for its OWN fail-open behavior on that
    ``None``, same as it always would be for `resolve_plugin_root()`'s
    existing ``Optional[str]`` contract; this function only makes the miss
    LOUD, it does not change what happens next.

    Consumer: `_build_guard_chain`'s `guard-doctrine-surface-bash-write`
    entry calls this directly (C4, 2026-08-28), feeding its result into
    `resolve_governed_authoring_surfaces` below.
    """
    plugin_root = _resolve_caller_context(payload).plugin_root
    if plugin_root is None:
        print(
            "bash_guards.dispatch: plugin_root could not be resolved for this "
            "call (the per-call payload carried none, and the ambient "
            "fallback rungs -- CLAUDE_PLUGIN_ROOT, the coordinator-claude "
            "plugin directory, the content-root pointer -- all missed); any "
            "guard whose detection depends on a plugin-root-rooted manifest "
            "degrades to its own no-manifest fail-open for this call.",
            file=sys.stderr,
        )
        try:
            _record_advisory_fire(_PLUGIN_ROOT_UNRESOLVED_GUARD_NAME, session_id, cwd)
        except Exception:  # noqa: BLE001 -- counter write failure must never widen this miss
            pass
    return plugin_root


_GOVERNED_MANIFEST_UNREADABLE_GUARD_NAME = "governed-surfaces-manifest-unreadable"
"""Synthetic label for the counted event above -- a resolution failure, not a
guard firing. Named separately from `_PLUGIN_ROOT_UNRESOLVED_GUARD_NAME` so the
two misses stay distinguishable in the counter: an install with no plugin at
all and an install whose manifest is corrupt need different remedies."""

_GOVERNED_AUTHORING_SURFACES_MANIFEST_NAME = "governed-authoring-surfaces.json"
"""Filename (never a path) of the flat-list-of-strings manifest DoE-side pins
to their own ``GOVERNED_AUTHORING_SURFACES`` tuple (`coordinator/hooks/scripts/
_claude_md_ledger.py`), with a drift test on their side so staleness fails in
their CI, never inside this deny path (spec: state/dispatch-briefs/2026-08-28-
the-four-folded-bash-guards-get-registered-not-folded/C3.md). Joined onto a
per-call ``plugin_root`` by ``resolve_governed_authoring_surfaces`` below --
never hardcoded as a full path here, since ``plugin_root`` itself is only
known per call (``resolve_plugin_root_loud``)."""


def resolve_governed_authoring_surfaces(
    plugin_root: Optional[str],
    session_id: str = "",
    cwd: str = "",
) -> Optional[List[str]]:
    """Read the flat list of governed-authoring-surface path strings from
    ``<plugin_root>/governed-authoring-surfaces.json``, FRESH ON EVERY CALL.

    NEGATIVE SPEC -- this function does not import DoE's ``_claude_md_ledger``
    module (a non-package module reachable only by ``sys.path.insert``) and
    does not hardcode a copy of ``GOVERNED_AUTHORING_SURFACES`` the way
    ``_RESOLUTION_CLASS_PHRASES`` hardcodes its own copy of DoE's opaque
    strings -- see this function's own spec backlink above for why those two
    axes (import-vs-data, our-copy-vs-read-their-file) are different and why
    this one lands on the read-their-file side of the second axis. It reads
    a JSON manifest DoE pins to their own tuple with a drift test on their
    side, so staleness fails in their CI, never inside this deny path.

    NEVER MEMOIZED -- no module-level cache, unlike ``_ANY_DECLARED_MATCHERS_
    CACHE`` below (which is process-lifetime-stable because it is a union of
    each guard's own hardcoded ``MATCHERS`` tuple, not something read off
    disk per install). A cached manifest here would freeze to whichever
    plugin install happened to be resolved on the call that filled the
    cache -- the exact per-call-vs-resident-process hazard this plan's own
    Anti-scope names ("Do not memoize the governed-authoring-surfaces
    manifest in the resident server. A cached manifest freezes to whichever
    session booted the engine."). Read fresh, every call, no exceptions.

    TWO OUTCOMES THAT MUST NOT LOOK ALIKE, and conflating them was a real
    defect (state/bug-backlog/2026-08-29-the-guard-rehome-is-not-yet-safe-to-
    dele-9f7396118b81.yaml, gap 2). An explicit empty list means "this install
    governs no surfaces" -- a real answer, correctly silent, correctly allow.
    A read failure means "I could not find out what I protect", which is a
    DEGRADED guard, and a confinement guard that silently declines because its
    config is unreadable is indistinguishable from one that had nothing to
    refuse. DoE's cold twin cannot reach this state at all: it does
    ``from _claude_md_ledger import GOVERNED_AUTHORING_SURFACES``, so a broken
    ledger is an ImportError that takes the hook down, never an empty surface
    set. Ours reads a file, so it can -- and did, measured cold DENY / warm
    ALLOW against a plugin_root holding no manifest.

    Still returns ``None`` rather than denying, on the same reasoning C2
    applied to the ROOT miss: a hard deny bricks Bash on an install that
    legitimately has no plugin. The miss is stderr'd and counted, mirroring
    ``resolve_plugin_root_loud`` exactly -- but mirroring that shape also
    means inheriting its limits (see that function's own docstring, "NEITHER
    HALF OF 'LOUD' REACHES THE CALLING AGENT TODAY"): the stderr line lands
    on the resident warm server's own stderr, not the calling agent's, and
    the counted event's `advisory-fire-counts.jsonl` record has no reader
    anywhere in this tree. To the caller, this miss is not currently
    distinguishable from a call this dispatcher had nothing to say about.

    NOT loud when ``plugin_root`` is itself None: that is the OSS-mirror shape,
    ``resolve_plugin_root_loud`` has already spoken for it, and repeating the
    complaint here would double-count one miss and train readers to skip both.
    Never raises.
    """
    if not plugin_root:
        return None
    import os

    manifest_path = os.path.join(plugin_root, _GOVERNED_AUTHORING_SURFACES_MANIFEST_NAME)

    def _unreadable(detail: str) -> None:
        """One stderr line plus one counted event, best-effort, never fatal."""
        print(
            "bash_guards.dispatch: governed-authoring-surfaces manifest at "
            f"{manifest_path} is {detail}; guard-doctrine-surface-bash-write "
            "has no identifier list for this call and will DECLINE rather than "
            "refuse -- this is a degraded guard chain, not a clean one.",
            file=sys.stderr,
        )
        try:
            _record_advisory_fire(_GOVERNED_MANIFEST_UNREADABLE_GUARD_NAME, session_id, cwd)
        except Exception:  # noqa: BLE001 -- counter write failure must never widen this miss
            pass

    try:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        _unreadable("absent")
        return None
    except Exception as exc:  # noqa: BLE001 -- read/parse failure is a miss, never a crash
        _unreadable(f"unreadable or not valid JSON ({type(exc).__name__})")
        return None
    if not isinstance(data, list):
        _unreadable("valid JSON but not a list")
        return None
    if not all(isinstance(entry, str) for entry in data):
        _unreadable("a list containing non-string entries")
        return None
    return data


#: This repo's own CLASS-2 privileged-configuration surface
#: (``coordinator_core/write_guards/guard_doctrine_surface_edits.py``'s
#: ``_PER_REPO_SURFACES``) -- never a member of DoE's own
#: ``governed-authoring-surfaces.json`` manifest, which pins DoE's CLASS-1
#: always-loaded-doctrine tuple only (state/bug-backlog/2026-08-19-doctrine-
#: surface-guard-on-coordinator-lo-9720031728bf.yaml).
_LOCAL_CONFIG_GOVERNED_SURFACE = "coordinator.local.md"


def _with_local_config_surface(
    governed_surfaces: Optional[List[str]],
) -> List[str]:
    """``governed_surfaces`` (the DoE-manifest read, unchanged) plus this
    repo's own CLASS-2 surface, ``coordinator.local.md``.

    THE GAP THIS CLOSES. ``guard_doctrine_surface_edits.py`` (the
    Write/Edit/MultiEdit admission gate) protects ``coordinator.local.md``
    unconditionally -- its frontmatter is the repo's privileged-execution
    surface (the ceremony-executed test-command strings and the Tier-U
    authority declarations that discharge them) -- but the Bash/PowerShell
    mirror here only ever denied on the DoE manifest's own CLASS-1 identifier
    set, which never lists it. A ``python3 -c "open('coordinator.local.md',
    'a').write(...)"`` therefore reached no guard at all: BLOCKED through
    Edit, silent through Bash.

    Composed HERE, in the caller, rather than inside
    ``resolve_governed_authoring_surfaces`` itself -- that function's own
    contract is "read the DoE manifest verbatim, fresh, every call" (see its
    docstring and ``tests/test_governed_surfaces_manifest_miss.py``, which
    pins its return value unchanged on every miss/hit shape); this repo's own
    CLASS-2 addition is not a manifest concern and must not perturb that
    contract.

    UNCONDITIONAL, deliberately: ``coordinator.local.md`` is appended even
    when ``governed_surfaces`` is ``None`` (manifest miss) or ``[]``
    (explicit "no CLASS-1 surfaces governed here") -- mirroring
    ``guard_doctrine_surface_edits.py``'s own CLASS-2 protection, which needs
    no manifest to apply. Idempotent: a manifest that already lists the bare
    basename is not duplicated."""
    surfaces = list(governed_surfaces) if governed_surfaces else []
    if _LOCAL_CONFIG_GOVERNED_SURFACE not in surfaces:
        surfaces.append(_LOCAL_CONFIG_GOVERNED_SURFACE)
    return surfaces


#: MIRRORS a PEER REPO's regex -- ``coordinator-content-repo/coordinator/hooks/scripts/
#: _message_envelope.py``'s ``_WIKI_CITATION_RE`` -- and is not something to
#: reason about locally: read it fresh at source before touching this
#: pattern, every time, rather than trusting any comment (including this
#: one) that claims to describe its current shape. It has moved TWICE in one
#: day (2026-08-29): first narrowed to flat-anchor-only (state/audits/
#: 2026-08-29-unverified-parity-findings-measured.md FINDING B), then widened
#: same-day to admit nested segments, silently turning that measurement
#: stale. The standing obligation this leaves: before relying on any stated
#: behaviour of DoE's resolver, re-read ``_message_envelope.py`` at its
#: current HEAD -- do not copy a pattern out of a plan, brief, or prior
#: comment, this one included.
_WIKI_CITATION_RE = re.compile(
    r"(?:coordinator/)?docs/wiki/((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.md)"
)


def resolve_wiki_citation(text: str, plugin_root: Optional[str]) -> str:
    """Rewrite a ``coordinator/docs/wiki/<page>.md`` citation (flat or
    nested) embedded in ``text`` into an absolute path anchored at
    ``plugin_root`` -- the warm engine's mirror of DoE's
    ``_message_envelope.resolve_wiki_citation()``.

    Renamed from ``resolve_doctrine_surface_wiki_citation`` (2026-08-29): the
    name was doctrine-surface-specific from when this had exactly one
    caller (``guard-doctrine-surface-bash-write``); it is now also threaded
    into ``guard-host-subagent-bash-ban`` and
    ``guard-host-subagent-bash-spawn-shapes``, so a name naming one caller
    was wrong for the other two.

    ``plugin_root`` here plays the same role as DoE's own ``_coordinator_dir()``:
    both name the ``coordinator/`` directory a page path is joined onto (see
    ``resolve_governed_authoring_surfaces`` above, which joins the same
    ``plugin_root`` onto ``governed-authoring-surfaces.json`` and finds it at
    ``<coordinator-content-repo>/coordinator/governed-authoring-surfaces.json`` -- the
    identical root DoE's ``_coordinator_dir()`` resolves to).

    Called ONLY from each caller's own deny path: the overwhelming majority
    of Bash/PowerShell calls never deny, so this substitution never runs for
    them -- placing it here rather than on every call keeps the
    hot-path budget unaffected by a guard that almost never fires.

    Fails open to ``text`` UNCHANGED (never raises, never emits a broken
    absolute path) when: ``plugin_root`` is ``None`` (unresolvable install,
    same shape ``resolve_plugin_root_loud`` already made LOUD/COUNTED
    upstream -- this function does not re-report it), or the citation does
    not match ``_WIKI_CITATION_RE`` at all, or the match does not start at
    the beginning of ``text`` or immediately follow whitespace/an opening
    delimiter (mirrors cold's own double-mangling guard).
    """
    if not plugin_root:
        return text
    from pathlib import Path as _Path

    def _render_resolved(path: "_Path") -> str:
        """Home-collapse a resolved citation so it carries no operator
        identity, mirroring DoE's ``_render_resolved`` (DoE ``367671b59``)
        byte-for-byte -- taken verbatim rather than reimplemented, because
        deny-text parity is measured on the rendered string.

        The ``~/`` prefix is a LITERAL and ``as_posix()`` runs on the
        RELATIVE part only. That is not style: ``str(_Path("~") / rel)``
        renders ``~\\...`` on Windows, and backslash-tilde does not expand
        -- measured against the tool a dispatched agent reads with
        (``~/.claude/CLAUDE.md`` opens, ``~\\.claude\\CLAUDE.md`` does not),
        so the naive collapse would trade an identity leak for an
        UNOPENABLE citation, reintroducing the very defect the resolver
        exists to fix on the one platform where the leak is worst.

        ``relative.parts`` guards the exact-home case, where
        ``relative_to`` yields ``.`` and naive formatting emits ``~/.``.

        Fails open to the absolute path on ``RuntimeError``/``OSError`` as
        well as ``ValueError``: ``Path.home()`` raises when home cannot be
        determined, and leaking a path is recoverable where dropping the
        reader's only pointer is not.
        """
        try:
            relative = path.relative_to(_Path.home())
        except (ValueError, RuntimeError, OSError):
            return str(path)
        return f"~/{relative.as_posix()}" if relative.parts else "~"

    def _sub(match: "re.Match[str]") -> str:
        start = match.start()
        if start > 0 and text[start - 1] not in " \t\n(['\"`":
            return match.group(0)
        # `pathlib.Path`, not `os.path.join` -- matches cold's own
        # `_coordinator_dir() / "docs" / "wiki" / match.group(1)` exactly,
        # INCLUDING its normalization of a nested `match.group(1)`'s
        # internal `/` separators to the platform-native separator on
        # `str()`. `os.path.join` does not perform that normalization on
        # a piece it is handed verbatim, which broke byte-for-byte parity
        # on a nested anchor on Windows (`coordinator-tripwires/page.md`
        # stayed forward-slashed while cold rendered it backslashed).
        return _render_resolved(_Path(plugin_root) / "docs" / "wiki" / match.group(1))

    return _WIKI_CITATION_RE.sub(_sub, text)


_ANY_DECLARED_MATCHERS_CACHE: Optional["frozenset[str]"] = None


def _any_declared_matchers() -> "frozenset[str]":
    """The union of every registered guard's own declared ``matchers`` --
    computed ONCE per process and cached, never per dispatch call (C1,
    docs/plans/2026-08-07-command-guards-fire-under-both-tool-names.md).

    This is the master gate's cheap early-exit set in ``evaluate_payload_
    json`` below: while every ``GuardEntry`` sits at its ``("Bash",)``
    default, this union is just ``{"Bash"}``, so a ``PowerShell`` payload is
    rejected at the master gate -- before ``resolve_command_positions``,
    ``_build_guard_chain``, or the guard loop ever run -- and it widens
    automatically the moment any guard's own ``MATCHERS`` does.

    Deliberately NOT derived by calling ``_build_guard_chain`` itself:
    constructing that list (every lambda, every ``GuardEntry``) is exactly
    the chain-construction cost this gate exists to let a non-matching
    payload skip (see ``evaluate_payload_json``'s own master-gate comment
    below, and AC4 in the plan above). Instead this unions the SAME
    per-module ``MATCHERS`` values (or the ``("Bash",)`` literal, for a
    registration whose backing module declares none) that each
    ``GuardEntry.matchers=`` in ``_build_guard_chain`` is built from -- kept
    in step with that registration list by construction, since both read the
    identical imported names; ``test_tool_name_membership.py`` asserts the
    two agree.
    """
    global _ANY_DECLARED_MATCHERS_CACHE
    if _ANY_DECLARED_MATCHERS_CACHE is None:
        _ANY_DECLARED_MATCHERS_CACHE = _guard_table.DECLARED_MATCHERS
    return _ANY_DECLARED_MATCHERS_CACHE


def _session_advisory_already_fired(
    name: str, out: Dict[str, Any], session_id: str, cwd: str
) -> bool:
    """Per-session, per-(guard,shape) advisory dedupe consult (item 7,
    state/handoffs/2026-07-30-boot-context-bloat-non-orientation-surfaces.md;
    baseline: state/audits/2026-08-14-boot-payload-baseline.md § "Item 7").

    ``True`` only when this EXACT ``(guard name, advisory text)`` pair has
    already fired once this session -- see
    ``_advisory_dedupe.advisory_dedupe_key`` for the shape fingerprint.
    ``False`` (never suppress) on every other path, by construction: this
    function is TOTAL, called from inside `evaluate_payload_json`'s loop
    OUTSIDE the per-guard try/except (mirroring `_suppress_advisory`'s own
    placement one call above it in that loop), so a bug here must degrade to
    "show the advisory" rather than crash the whole dispatch or silently
    swallow one. On the FIRST firing of a given shape this call also records
    the marker (best-effort, itself fail-open inside
    `_advisory_dedupe.mark_advised`) so the SECOND firing sees it.

    Callers are responsible for only invoking this on an envelope already
    confirmed non-hard-deny (`not _is_hard_deny_envelope`) -- this function
    has no notion of "deny" itself; see `_advisory_dedupe`'s own module
    docstring, "NEVER CALLED FOR A BLOCK".
    """
    if not session_id:
        return False
    try:
        shape_key = _advisory_dedupe_key(name, out)
        if shape_key is None:
            return False
        gitdir = _resolve_gitdir_for_dedupe(cwd)
        if gitdir is None:
            # A session rooted above its checkouts (cloud) has no gitdir; a
            # temp-dir store keeps the once-per-session contract.
            from coordinator_core.temp_layout import fleet_temp_root

            gitdir = fleet_temp_root() / "coordinator-gitless-advisory-dedupe"
        if _already_advised(gitdir, session_id, shape_key):
            return True
        if not _VERDICT_ONLY.get():
            _mark_advised(gitdir, session_id, shape_key)
        return False
    except Exception:  # noqa: BLE001 -- fail open: never suppress on a bug here
        return False


def _is_hard_deny_result(result: Union[Dict[str, Any], List[Dict[str, Any]], None]) -> bool:
    """Same predicate `_evaluate_payload_json_budgeted`'s own loop computes
    per-envelope as `_is_hard_deny_envelope` (that function, ``out``/``_hso``
    local vars) -- re-expressed here against the CALL's final result rather
    than an in-loop candidate, since a genuine hard-deny is always the
    single ``Dict`` returned immediately (never folded into the
    ``collect_advisories`` list -- see that function's own docstring)."""
    if not isinstance(result, dict):
        return False
    _hso = result.get("hookSpecificOutput")
    return isinstance(_hso, dict) and _hso.get("permissionDecision") == "deny"


def _record_bash_write_claims(
    raw: str, result: Union[Dict[str, Any], List[Dict[str, Any]], None]
) -> None:
    """C1 (docs/plans/2026-08-30-a-bash-write-reaches-the-ledger-that-
    decides-what-gets-committed.md): fire ``write_claim_record.
    record_write_claims`` for THIS same PreToolUse call, from the ONE seam
    that sees every exit ``_evaluate_payload_json_budgeted`` can take --
    unlike that function's own post-chain ``return (_collected or
    None)...``, reached only when no guard produced an envelope at all,
    which would miss the advisory-allow case (``cat-heredoc-write-advise``)
    this recorder exists for.

    Re-parses ``raw`` independently rather than threading cmd/session_id/cwd
    out of the budgeted call: that function's positional signature is a
    cross-plane contract (see ``evaluate_payload_json``'s own docstring,
    feature-detected by DoE's caller) and must not grow an internal-only
    return channel. The parse reads the same three fields that function
    reads (``tool_input.command``/``session_id``/``cwd``) and is defensive
    where it cannot be sure: a non-dict ``tool_input`` is treated as empty
    rather than rejecting the payload, and a missing ``cmd``/``session_id``
    returns without recording. It is NOT asserted to be byte-identical to
    that function's own parse -- if the two are ever suspected of diverging
    on an exotic payload shape, this is the place to check, and the failure
    direction here is recording nothing. ``root`` is resolved via ``git.repo_root.show_toplevel`` -- a
    walk, never a spawn (see that function's own docstring) -- rather than
    re-deriving a repo-root convention of this module's own.

    Fails toward doing nothing: any parse failure here, and
    ``record_write_claims`` itself, are swallowed -- this function must
    never raise into its caller and must never influence the verdict
    already decided.
    """
    try:
        from coordinator_core.bash_guards.write_claim_record import (
            record_write_claims as _record_write_claims,
        )

        payload = json.loads(raw) if raw else None
        if not isinstance(payload, dict):
            return
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = {}
        cmd = tool_input.get("command") or ""
        if not isinstance(cmd, str):
            cmd = ""
        session_id = payload.get("session_id") or ""
        if not isinstance(session_id, str):
            session_id = ""
        cwd = payload.get("cwd") or ""
        if not isinstance(cwd, str):
            cwd = ""
        if not cmd or not session_id:
            return
        cmd = cmd.replace("\r", "")
        root = _show_toplevel(cwd or None)
        if not root:
            return
        _denied = _is_hard_deny_result(result)
        _record_write_claims(cmd, session_id, root, denied=_denied)
        _record_bash_read_claims(cmd, session_id, root, denied=_denied)
    except Exception:  # noqa: BLE001 -- recording must never affect the verdict
        return


def _record_bash_read_claims(cmd: str, session_id: str, root: str, denied: bool) -> None:
    """C2 RECORD leg (docs/plans/2026-09-02-a-write-that-discards-what-
    you-never-saw.md): best-effort recording of a content-hash fingerprint
    for every in-repo path ``write_claim_record.resolve_read_targets``
    finds this Bash call reading (``cat P``/``head P``/``tail P``/``sed -n
    ... P``/``less P``), appended to THIS session's own touch-record sink
    as a plain TOUCH -- the baseline ``touch_record.last_seen_hash``
    later reads for C2's DENY leg (``dispatch_checks.check_stale_write``).

    Fires from the SAME post-verdict seam ``_record_write_claims`` already
    fires from, immediately alongside it -- never a second post-verdict
    recording seam of its own (C2's own body: "this plan adds no second
    recording seam"). Shares that call's own ``denied`` gate: a read this
    session's own command never actually performed (the call was denied)
    is not a fact this session observed, and recording a baseline for it
    would be exactly the lie ``record_write_claims``'s own docstring warns
    against for the write side.

    Never raises, never influences the verdict: any failure here is
    swallowed, matching ``_record_bash_write_claims``'s own posture. No
    git spawn -- ``compute_content_hash`` is a plain file read/hash, never
    a subprocess.
    """
    if denied or not cmd or not cmd.strip() or not session_id or not root:
        return
    try:
        import os

        from coordinator_core.bash_guards.write_claim_record import (
            resolve_read_targets,
        )
        # Trap: touch_record (+liveness, hashlib, logging) costs ~7ms of cold
        # import; a Bash call with no read target (`echo hi`) must not pay it.
        read_targets = resolve_read_targets(cmd)
        if not read_targets:
            return
        from coordinator_core.session.touch_record import (
            KIND_READ,
            append_touch_claims,
            compute_content_hash,
        )

        rels: List[str] = []
        hashes: Dict[str, str] = {}
        for raw_target in read_targets:
            resolved_target = (
                raw_target
                if os.path.isabs(raw_target)
                else os.path.join(root, raw_target)
            )
            resolved_target = os.path.normpath(resolved_target)
            if not _dc._is_within(resolved_target, root):
                continue
            rel = os.path.relpath(resolved_target, root).replace(os.sep, "/")
            rels.append(rel)
            try:
                h = compute_content_hash(resolved_target)
            except Exception:
                h = None
            if h is not None:
                hashes[rel] = h

        if rels:
            # KIND_READ: this channel is `resolve_read_targets` by construction --
            # `cat`/`head`/`tail`/`sed -n`/`less`. It is the ONLY channel that can
            # say "observed, not mutated", and until it did, a session tracing a
            # bug was recorded as holding every file it opened and refused a
            # peer's commit on all of them.
            append_touch_claims(
                rels, session_id, root, content_hashes=hashes or None, kind=KIND_READ
            )
    except Exception:
        return


def _xs_lane_shell_write_surface(cmd, session_id, cwd, payload):
    """The xs-lane shell-write verdict on the Bash call itself: the hard deny record when one fired,
    else the projectable budget envelope (deny or advisory), else None.

    `guard_xs_lane_shell_write.check` only logs that envelope (the cold chain forwards it via
    `verdict()`); a dispatch that also swallows it leaves the EM advised only indirectly, on a
    later Write. Unmeasurable (unprojectable) shapes stay log-only: they are admitted unmeasured
    by design, so their `Budget unmeasurable` envelope never surfaces here.
    """
    from coordinator_core.bash_guards.guard_xs_lane_shell_write import verdict as _xs_verdict
    from coordinator_core.hooks import _em_post_fire

    hard: list = []
    envelope = _xs_verdict(cmd, session_id, cwd, payload, hard)
    if hard:
        return _em_post_fire.deny_record("xs-lane-shell-write", hard[0])
    if not isinstance(envelope, dict):
        return None
    inner = envelope.get("hookSpecificOutput")
    inner = inner if isinstance(inner, dict) else envelope
    text = str(inner.get("permissionDecisionReason") or inner.get("additionalContext") or inner.get("reason") or "")
    if not text or "unmeasurable" in text.lower():
        return None
    if inner.get("permissionDecision") == "deny":
        return _em_post_fire.deny_record("xs-lane-shell-write", envelope)
    from coordinator_core.bash_guards._rewrite_support import _offer
    from coordinator_core.guard_messages.alternative_record import AlternativeRecord

    return AlternativeRecord(
        verdict_kind="advisory",
        guard_name="xs-lane-shell-write",
        summary=text,
        em_text=text,
        members=(_offer('Workflow({name: "coordinator:engine-ask", args: {ask: "<the request, verbatim>"}})', "<the request, verbatim>"),),
    )


def evaluate_payload_json(
    raw: str,
    policy_file: Optional[str] = None,
    host_is_windows: Optional[bool] = None,
    resolved: Optional[List[_ResolvedCommand]] = None,
    resolution_class: Optional[str] = None,
    *,
    collect_advisories: bool = False,
    verdict_only: Optional[bool] = None,
) -> Union[Dict[str, Any], List[Dict[str, Any]], None]:
    """Arm this dispatch's git-probe budget, then run the chain (see
    ``_evaluate_payload_json_budgeted`` for the whole contract -- this
    wrapper adds nothing else and returns its result unchanged).

    A WRAPPER, not a ``try``/``finally`` around the chain in place, because
    this function's signature is itself a cross-plane contract: DoE's
    ``coordinator/hooks/scripts/preuse-bash-dispatch.py`` feature-detects
    every parameter below via ``inspect.signature(evaluate_payload_json).
    parameters`` before deciding what to pass. The parameters are therefore
    spelled out here explicitly and forwarded positionally-by-name; a
    ``*args, **kwargs`` passthrough would erase them from that signature and
    silently drop ``policy_file``/``resolution_class`` on the floor at the
    only caller that sends them.

    THE SEAM IS DELIBERATELY THIS ONE AND ONLY THIS ONE. The budget exists
    because the door stops waiting on a hook that overruns its window
    (8 000 ms; derivation at `_GIT_PROBE_BUDGET_SECONDS`), and a hook the door
    abandoned delivers NO verdict at all -- the
    2026-08-15 bare-commit sweep landed with neither its deny nor its
    advisory printed, ``durationMs=16336``. This function is the entry point
    of the process that runs inside that window; a check invoked directly
    (every test in this package, ``_alternative_liveness``'s liveness
    harness) is not, keeps no window, and must stay unbudgeted -- see
    ``_dc._git_probe_deadline``'s inert-by-default note.

    ``verdict_only`` (``None`` reads ``COORDINATOR_GUARD_VERDICT_ONLY == "1"``):
    returns the envelope a recording run returns but writes nothing -- no
    touch/read claims, chain-arrival line, fire counters, advisory-dedupe
    marker, nudge log or event claim, and no operator-unlock consumption (a
    deny stays a deny). The door's cold re-verdict after a delivered call
    runs this way so it appends no second record of the same call.
    """
    recording = not _resolve_verdict_only(verdict_only)
    _token = _VERDICT_ONLY.set(not recording)
    _dc._arm_git_probe_deadline()
    try:
        result = _evaluate_payload_json_budgeted(
            raw,
            policy_file,
            host_is_windows,
            resolved,
            resolution_class,
            collect_advisories=collect_advisories,
        )
    finally:
        try:
            _dc._disarm_git_probe_deadline()
        finally:
            _VERDICT_ONLY.reset(_token)
    if recording:
        with _leg("claims"):
            _record_bash_write_claims(raw, result)
    return result


def _apply_guard_level(
    name: str,
    envelope: Any,
    subagent: bool = False,
    session_id: str = "",
    cwd: Optional[str] = None,
    event_id: str = "",
) -> Any:
    """Resolve a deny at the policy point: a ``deny_registry`` guard keeps its deny, any other
    (a crashed unregistered guard included) is logged against ``session_id`` and becomes the
    event's one nudge line (``event_id`` claims it across processes)."""
    from coordinator_core.machine_profile import apply_guard_level

    if _VERDICT_ONLY.get():
        session_id, event_id = "", ""
    return apply_guard_level(
        name, envelope, subagent=subagent, session_id=session_id, cwd=cwd, event_id=event_id
    )


def _event_id(payload: Any, raw_hint: str = "") -> str:
    """The hook event's identity: the payload's ``tool_use_id``, else ``""`` (no cross-process claim)."""
    if isinstance(payload, dict):
        tid = payload.get("tool_use_id")
        if isinstance(tid, str) and tid:
            return tid
    return ""


def _evaluate_payload_json_budgeted(
    raw: str,
    policy_file: Optional[str] = None,
    host_is_windows: Optional[bool] = None,
    resolved: Optional[List[_ResolvedCommand]] = None,
    resolution_class: Optional[str] = None,
    *,
    collect_advisories: bool = False,
) -> Union[Dict[str, Any], List[Dict[str, Any]], None]:
    """Parse ``raw`` (the full PreToolUse JSON payload) exactly ONCE and run
    every folded guard in the COMBINED legacy cross-process order (see module
    docstring). Returns the FIRST non-``None`` envelope dict encountered
    (deny wins the hard chain; soft/content/advisory each contribute at most
    one), or ``None`` if every guard allows silently.

    ``collect_advisories`` (C10, 2026-08-06; mirrors C6's opt-in contract on
    the write leg, ``write_guards.engine.evaluate``): keyword-only,
    defaulting to ``False`` -- every existing caller (this dispatcher's own
    standalone ``main()``, and every caller written before this parameter
    existed) keeps its current single-envelope return BYTE-IDENTICAL, taking
    the exact same code path as before this parameter existed.

    ``True`` opts into aggregation, closing the silent-drop this dispatcher
    inherited from the same shape C6 fixes: today, whichever soft/content/
    advisory envelope fires FIRST wins and every later one in the same call
    is dropped without a trace. Chosen aggregate shape, DELIBERATELY NOT the
    write leg's flat ``List[envelope]``-always shape, because this
    dispatcher's own docstring (see module docstring, `GuardBand`) already
    distinguishes CONFINEMENT_DENY/PLATFORM_CONDITIONED_DENY (hard-deny,
    ``fail_closed=True``) from ADVISORY_REWRITE (soft/content/advisory,
    mostly ``fail_closed=False``) INTERLEAVED in one flat chain -- unlike the
    write leg, where every hard-deny guard runs in its own phase strictly
    before any advisory guard ever executes. A genuine hard-deny envelope can
    therefore appear AFTER one or more advisory/content/soft envelopes have
    already fired earlier in this same chain (e.g. a PLATFORM_CONDITIONED_DENY
    guard, registered at the tail, denying after an ADVISORY_REWRITE guard
    upstream already produced an allow+context envelope). The hard-deny
    short-circuit (this function's own long-standing "deny wins the hard
    chain" contract) is preserved by construction: the return type is
    ``Union[Dict[str, Any], List[Dict[str, Any]], None]`` --

      * a genuine (non-suppressed) hard-deny envelope, whenever hit, is
        returned IMMEDIATELY as a single ``Dict`` -- identical shape and
        identical envelope to what the ``collect_advisories=False`` path
        would have returned for the same input, discarding any
        soft/content/advisory envelopes already collected earlier in this
        same call (deny wins the chain outranks aggregation, exactly as it
        outranks the single-envelope contract today);
      * every soft/content/advisory envelope that fires along the way
        (INCLUDING a suppressed advisory's surviving rewrite leg, per
        ``_suppress_advisory``/``_resolve_suppressed_envelope`` -- see their
        own docstrings for why that leg is never a deny) is instead appended,
        in registration/priority order, to a list, and the chain keeps
        walking instead of stopping at the first one;
      * if the chain completes with the collected list non-empty, that
        ``List[Dict]`` is returned;
      * if the chain completes with nothing collected (every guard allowed
        silently), ``None`` is returned -- symmetric with the
        ``collect_advisories=False`` "every guard allows silently" case.

    Per-guard bookkeeping (``_record_advisory_fire``) fires for EVERY
    returned advisory/content/soft envelope, not just the first (mirrors
    C6's AC8) -- unchanged from today for the single envelope a hard-deny
    short-circuit returns (no bookkeeping call on that path, exactly as
    today). The in-session operator unlock (``_consume_unlock``) is UNCHANGED
    by this parameter -- it already runs, today, ONLY on the hard-deny path
    (see the loop below), which this parameter does not touch; no unlock
    path is added for soft/content/advisory envelopes, since none exists
    today and this chunk is not the place to invent one.

    Mirrors the bash dispatcher stdin-read-once + `[ -z "$INPUT" ] && exit 0`
    + non-Bash-tool-name early exit + CRLF-normalize-once discipline.

    ``policy_file`` (C5a/C6, 2026-07-27): the explicit path to DoE's
    ``subagent-sandbox-policy.yaml``, computed by the calling
    ``preuse-bash-dispatch.py`` the same way ``enforce-agent-dispatch-
    mode.py`` already does for its own subprocess call
    (``Path(__file__).resolve().parents[2] / "subagent-sandbox-policy.yaml"``)
    and threaded through here as the in-process equivalent of that script's
    ``--policy`` subprocess flag. Forwarded ONLY to
    ``block_reviewer_bash_outside_allowlist.check`` (the sole ``bash_policy``
    consumer as of this change) as its ``policy_path`` keyword; every other
    guard in the chain is unaffected. ``None`` (the default -- what every
    caller that predates this change, and this dispatcher's own standalone
    ``main()``, still pass) makes that guard fall through to its own
    hardcoded-fallback AC11 path, exactly as it did before this parameter
    existed.

    ``host_is_windows`` (BX-9, 2026-07-29): the platform-override kwarg
    ``_platform_verdict.platform_verdict``/``platform_verdict_for_shape``
    define and document under "Platform-override contract (AC-8 / AC-11)" in
    ``_platform_verdict.py``. That module's own docstring pins this exact
    signature as "the contract the dispatch-chain-owning chunk authors
    against" -- placing the override only in ``_platform_verdict.py``
    satisfies macOS-exercisability in isolation but fails the requirement
    that every guard be OBSERVED FIRING THROUGH THE REAL DISPATCHER, not in
    isolation. Threaded here as a per-call override (identical shape to
    ``policy_file`` above), defaulting to ``None`` at every hop so an
    ordinary production call -- the harness's own invocation, and this
    dispatcher's own standalone ``main()`` -- falls through unchanged to
    each guard's own ``os.name == "nt"`` read. Three guards in
    ``guard_chain`` below now DO call ``platform_verdict``/``platform_
    verdict_for_shape`` (BX-6/BX-7/BX-8, ``guard_grep_via_
    bash.py`` / ``guard_multiprobe_banner.py`` / ``guard_plumbing_and_
    loops.py``, registered 2026-07-29 at the TAIL of ``guard_chain`` -- see
    that registration's own inline comment for why tail-not-hard-deny-cohort
    is deliberate). Each one's lambda forwards this same keyword (e.g.
    ``lambda: _check_grep_via_bash(payload, host_is_windows=host_is_
    windows)``), exactly as anticipated here.

    ``resolved`` (M5, 2026-07-30): the pre-computed
    ``_command_tokenizer.resolve_command_positions(cmd)`` result, threaded
    through as a per-call override identical in shape to ``policy_file``/
    ``host_is_windows`` above -- ``None`` (every caller that predates this
    parameter, and this dispatcher's own standalone ``main()``) makes the
    dispatcher compute it itself, below. Forwarded ONLY to
    ``_dc.check_no_verify`` as of this change (the sole cohort-A guard
    migrated onto the shared resolver so far -- see that function's own
    docstring for why the other six are NOT yet safe consumers: each
    resolves its own segments through a DIFFERENT, hand-rolled mechanism
    -- raw regex splitting, a bespoke quote-preserving text splitter -- whose
    output shape is not a drop-in replacement for `resolve_command_positions`'s
    shlex-tokenized one without its own guard-specific verdict-parity proof,
    the same class of work M5P did for `check_no_verify`'s own which/type
    fix). A single dispatch computes this AT MOST once, gated on a cheap
    `"git" in cmd` pre-filter so a non-git command (the overwhelming
    majority of real Bash calls) pays no extra walk -- computing it
    unconditionally would be a net ADDITION against AC-8 for exactly the
    commands no cohort-A guard even inspects today.

    ``resolution_class`` (cross-plane signal, 2026-08-05): opaque engine-
    resolution class computed by DoE's ``coordinator/hooks/scripts/preuse-
    bash-dispatch.py`` (its own ``_engine_root.resolve_agent_klabauter_root_with_
    class()``) and feature-detected onto this function via ``inspect.
    signature(evaluate_payload_json).parameters`` -- that caller passes it
    ONLY if this parameter is present in the signature, so its mere
    existence here is the contract, independent of what any caller actually
    sends. One of three DoE-owned opaque strings (``"resolved-engine"``,
    ``"live-working-tree"``, ``"unresolved"``); never imported from DoE's
    repo, only compared against ``_RESOLUTION_CLASS_PHRASES``' keys.
    Forwarded ONLY to ``_crash_deny`` (via the fail-closed branch below), so
    it changes what a crash's deny envelope SAYS, never any allow/deny
    verdict. ``None`` -- every caller that predates this parameter, and this
    dispatcher's own standalone ``main()`` -- degrades the envelope back to
    its pre-existing text exactly; so does any string this dispatch does not
    recognize.
    """
    if not raw:
        return None

    try:
        payload = json.loads(raw)
    except (ValueError, TypeError) as exc:
        print("bash_guards.dispatch: unparseable PreToolUse payload: %s" % exc, file=sys.stderr)
        return None
    if not isinstance(payload, dict):
        return None

    # C1 (docs/plans/2026-08-26-the-http-leg-normalizes-the-tool-name-it-was-
    # handed.md): a LOCAL, gating-only normalized tool-name value, derived
    # once here from the single parse above. `payload["tool_name"]` itself is
    # NEVER written -- every `check_*` below still receives byte-identical
    # what the caller sent. `check_destructive_git_revert` and
    # `check_no_verify` gate on `dialect_from_tool_name(payload["tool_name"])
    # is Dialect.POWERSHELL` to decide whether to run
    # `expand_start_process_invocations` before their regex pipeline;
    # mutating the payload would silently disable that path for every
    # PowerShell-labelled call -- measured live regression, `Start-Process git
    # -ArgumentList 'stash','drop'` under `tool_name="PowerShell"` denies from
    # `check_destructive_git_revert` today and goes SILENT under a rewritten
    # payload (see the plan's "one parse, two values" table). So: one parse,
    # two values -- this LOCAL one for the two gating reads below, the
    # untouched `payload` for everything else.
    #
    # Every value in `_tool_names.COMMAND_TOOL_NAMES` (today: "Bash" and
    # "PowerShell") normalizes to `"Bash"` for gating purposes ONLY -- a
    # guard registered at the `("Bash",)` default now sees a command-shaped
    # call regardless of which shell relayed it, while a guard already
    # widened to `COMMAND_TOOL_NAMES` is unaffected (`"Bash"` is a member of
    # its own declared set either way). A `tool_name` outside that universe
    # (a non-command tool, or `None`) passes through unchanged, so the
    # existing "not a command tool" rejection below is untouched.
    #
    # NEGATIVE SPEC -- no opt-out. This normalization is unconditional: no
    # env var, no settings key, no sentinel file, no payload field disables
    # it. `block_disarm_marker_sentinel_creation` already treats an agent-
    # writable chain-wide self-disarm sentinel as hostile, and DoE's own
    # `_rearm_command_tool_name` docstring records a session-keyed opt-out
    # sentinel that was written and removed again before landing -- harmless
    # under an opt-in default, but a one-line chain-wide self-disarm the
    # moment it inverts to opt-out. Do not add a conditional here to
    # "simplify" this back into that shape; a future guard's own disarm logic
    # belongs in that guard, never in this domain derivation.
    _raw_tool_name = payload.get("tool_name")
    _gating_tool_name = "Bash" if _raw_tool_name in COMMAND_TOOL_NAMES else _raw_tool_name

    # C1 master gate (docs/plans/2026-08-07-command-guards-fire-under-both-
    # tool-names.md): union check against the DECLARED-matchers set, NOT
    # against `_tool_names.COMMAND_TOOL_NAMES` (the observable universe) --
    # gating on the universe would convert this early return from a
    # zero-cost skip into a full chain traverse (the tokenizer walk, chain
    # construction, disarm/host resolution, and the guard loop below) for
    # every payload whose `tool_name` is IN the universe but matched by NO
    # registered guard, on every command issued through this operator's
    # PRIMARY shell, for zero coverage gain until a guard actually widens.
    # `_any_declared_matchers()` is a cached union of exactly the `matchers`
    # each `GuardEntry` below declares -- while every entry sits at its
    # `("Bash",)` default, this restores today's cheap early exit exactly
    # (a `PowerShell` payload is rejected HERE), and it widens automatically
    # the moment any guard's own `MATCHERS` does, with no edit required at
    # this call site. Reads the LOCAL normalized value (C1 above), not
    # `payload["tool_name"]` directly.
    if _gating_tool_name not in _any_declared_matchers():
        return None

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    cmd = tool_input.get("command") or ""
    if not isinstance(cmd, str):
        cmd = ""
    session_id = payload.get("session_id") or ""
    if not isinstance(session_id, str):
        session_id = ""
    agent_id = payload.get("agent_id") or ""
    if not isinstance(agent_id, str):
        agent_id = ""
    cwd = payload.get("cwd") or ""
    if not isinstance(cwd, str):
        cwd = ""

    cmd = cmd.replace("\r", "")

    # Chain-arrival record (2026-08-30,
    # state/audits/2026-08-30-why-the-stash-guards-did-not-fire.md): one line
    # per evaluation that reaches this point, BEFORE
    # `guard_chain` is even built -- piggybacks on the `session_id`/`agent_id`
    # already parsed above rather than resolving identity a second time.
    # `_record_chain_arrival` never raises (see its own module docstring's
    # FAIL-SILENT contract); the outer try/except here is belt-and-braces
    # only, matching the same defensive posture every other call site in this
    # loop takes toward its own recorder.
    try:
        with _leg("chain_arrival"):
            _record_chain_arrival(session_id, bool(agent_id), cwd)
    except Exception:  # noqa: BLE001 -- belt-and-braces; the callee already never raises
        pass

    if (
        resolved is None
        and "git" in cmd
        and _dialect_from_tool_name(_raw_tool_name) is not _Dialect.POWERSHELL
    ):
        try:
            resolved = _resolve_command_positions(cmd)
        except Exception as exc:  # noqa: BLE001 -- degrade to per-guard fallback, never propagate
            print(
                "bash_guards.dispatch: resolve_command_positions crashed (%s: %s); "
                "cohort-A guards fall back to their own tokenize path."
                % (type(exc).__name__, exc),
                file=sys.stderr,
            )
            resolved = None


    with _leg("chain_build"):
        guard_chain = _build_guard_chain(
            cmd, session_id, cwd, payload, policy_file, host_is_windows, resolved, prune=True
        )

    # Blanket-disarm marker (M-disarm-wiring, 2026-07-30): evaluated ONCE per
    # dispatch, never per guard -- `disarm_status` is itself per-process
    # cached by `(session_id, is_em)` (see `_blanket_disarm.py`'s own "HOT-
    # PATH CHEAP" note), so a second call here would cost nothing extra, but
    # computing the verdict once and reusing it for every guard below keeps
    # the loop's own reasoning in one place. `git_root` is deliberately NOT
    # resolved here and threaded in -- `_blanket_disarm._is_em_caller` only
    # needs the payload's top-level `agent_id`/`agent_type` legs to tell an
    # EM apart from a dispatched subagent (see that module's own
    # `blanket_disarm_active` docstring: omitting `git_root` "still resolves
    # the EM/subagent distinction correctly for the two top-level legs...
    # which is what `_is_em_caller` actually depends on"). Adding a
    # dispatcher-level `resolve_git_root()` call here would reintroduce
    # exactly the F0 hazard this module's own docstring warns against
    # ("a single resolve_git_root() call accidentally reused as a shared,
    # dispatcher-level git root passed into EVERY check function").
    #
    # Import deliberately LOCAL, not module-level: `_blanket_disarm` itself
    # imports `GuardBand` FROM this module (it reuses this enum verbatim
    # rather than inventing a second spelling of the three band names -- see
    # that module's own "BAND-SCOPED SUPPRESSION" docstring), so a
    # module-level import here would be a circular import the moment either
    # module is imported first. Deferring to call time is safe and cheap:
    # by the time `evaluate_payload_json` runs, this module has already
    # finished executing its own top level (including the `GuardBand` class
    # statement above), so `_blanket_disarm`'s own module-level `from
    # coordinator_core.bash_guards.dispatch import GuardBand` resolves
    # cleanly against the now-complete module in `sys.modules`.
    from coordinator_core.bash_guards._blanket_disarm import disarm_status as _disarm_status
    # Deferred for the hot-path eager-import ratchet; `_apply_guard_level` is a
    # module-level shim because tests reach it as `dispatch._apply_guard_level`.
    from coordinator_core.machine_profile import is_deny_envelope as _is_deny_envelope

    with _leg("disarm_status"):
        _disarm = _disarm_status(payload)

    # H4 (docs/plans/2026-07-30-os-aware-guard-advisory-defaults.md):
    # resolve the EFFECTIVE host ONCE per dispatch, exactly like `_disarm`
    # above, and reuse it for every guard's suppression check below.
    # `host_is_windows=None` is the PRODUCTION shape (every real harness
    # call passes nothing) and means "read the real host", never "not
    # Windows" -- `_resolve_host_is_windows_public` is the one seam that
    # answers that question; nothing here re-reads `os.name` directly.
    _effective_host_is_windows = _resolve_host_is_windows_public(host_is_windows)

    _collected: List[Dict[str, Any]] = []
    _held_demoted: Optional[Dict[str, Any]] = None
    _event_id_value = _event_id(payload)
    _nudge_claimed = False

    for entry in guard_chain:
        name, fn, fail_closed, _band = entry.name, entry.fn, entry.fail_closed, entry.band
        if _gating_tool_name not in entry.matchers:
            continue
        if (
            _disarm.active
            and _disarm.bands
            and _band is not GuardBand.CONFINEMENT_DENY
            and _band.value in _disarm.bands
        ):
            # Marker names this guard's own band as suppressed -- skip
            # WITHOUT calling `fn()` at all. `_disarm.bands` can never
            # contain `GuardBand.CONFINEMENT_DENY.value` (a marker naming it
            # is rejected in its entirety by `_parse_suppressed_bands` --
            # see that module's own "BAND-SCOPED SUPPRESSION" doctring), but
            # the explicit `_band is not GuardBand.CONFINEMENT_DENY` guard
            # here is deliberate belt-and-suspenders: this loop must never
            # depend SOLELY on the marker-parsing module getting that right,
            # since a suppressed confinement guard would be exactly the
            # bypass this whole package exists to prevent.
            print(
                "bash_guards.dispatch: %s guard skipped -- blanket-disarm "
                "marker suppresses band %s (%s)."
                % (name, _band.value, _disarm.detail),
                file=sys.stderr,
            )
            continue
        _demoted = False
        _check_deadline(name)
        try:
            with _leg(name):
                _raw_out = fn()
            out = _admit_guard_result(name, _raw_out, payload)
        except Exception as exc:  # noqa: BLE001 -- F1: isolate, do not propagate
            if fail_closed:
                if _crash_deny_is_out_of_class(name, cmd):
                    print(
                        "bash_guards.dispatch: %s guard crashed (%s: %s); command is "
                        "outside that guard's own target class, so the deny is scoped "
                        "to the class rather than to the Bash tool. Guard skipped, "
                        "chain continues."
                        % (name, type(exc).__name__, exc),
                        file=sys.stderr,
                    )
                    continue
                _crash = _crash_deny(name, exc, resolution_class=resolution_class)
                out = _apply_guard_level(
                    name, _crash, session_id=session_id, cwd=cwd, event_id=_event_id_value
                )
                if _is_deny_envelope(out):
                    return out
                _demoted = True
                if out is not None:
                    if _nudge_claimed:
                        out = None
                    else:
                        _nudge_claimed = True
            else:
                print(
                    "bash_guards.dispatch: %s guard crashed (%s: %s); "
                    "treating as no-context (advisory, fail-open)."
                    % (name, type(exc).__name__, exc),
                    file=sys.stderr,
                )
                out = None
        if out is not None and _is_deny_envelope(out):
            from coordinator_core.bash_guards.check_test_suite_invocation import _caller_is_subagent
            _leveled = _apply_guard_level(
                name, out, subagent=_caller_is_subagent(payload), session_id=session_id, cwd=cwd,
                event_id=_event_id_value,
            )
            _demoted = not _is_deny_envelope(_leveled)
            out = _leveled
            if _demoted and out is not None:
                if _nudge_claimed:
                    out = None
                else:
                    _nudge_claimed = True
        if (
            out is not None
            and not _demoted
            and _band is GuardBand.CONFINEMENT_DENY
            and not _is_deny_envelope(out)
        ):
            # A guard retired to advisory (or a rewrite) keeps its band slot;
            # hold its envelope like a demoted deny so a later hard deny still fires.
            _demoted = True
            _held_hso = out.get("hookSpecificOutput") if isinstance(out, dict) else None
            if not (isinstance(_held_hso, dict) and "updatedInput" in _held_hso):
                if _nudge_claimed:
                    out = None
                else:
                    _nudge_claimed = True
        if out is not None:
            # In-session operator unlock (docs/plans/2026-08-03-in-session-
            # operator-unlock-for-the-hard-.md § C3): mirrors write_guards/
            # engine.py's own intercept (C2) at the single seam every
            # hard-deny firing passes through here, regardless of which of
            # the 23 CONFINEMENT_DENY/PLATFORM_CONDITIONED_DENY guards fired
            # -- this loop is one flat sequential chain, so this is the ONLY
            # place a hard-deny envelope is ever returned. `fail_closed` is
            # this entry's own hard-deny classification (module docstring
            # F1); it is not sufficient alone -- `block-dev-repo-sentinel-
            # removal` is `fail_closed=True` (CONFINEMENT_DENY) yet can also
            # return an ALLOW+additionalContext advisory envelope for
            # genuinely unexaminable indirection (see its own module
            # docstring "POSTURE"), which must never be treated as a deny to
            # unlock. Gating on the envelope's own `permissionDecision ==
            # "deny"` is what distinguishes an actual hard-deny firing from
            # that allow leg. AC4 is satisfied by construction: this seam is
            # per-guard AT FIRING TIME, not per-guard-name, so the removal-
            # leg guards (block-dev-repo-sentinel-removal, block-worktree-
            # sentinel-creation, block-stash-destruction, and every sibling
            # in the CONFINEMENT_DENY band) route through the identical
            # check as every other hard-deny -- no exemption list, no
            # guard-name carve-out.
            #
            # `session_id` is the SAME variable this function already
            # extracted from the payload above (`payload.get("session_id")
            # or ""`) -- the one existing convention on this seam, not a
            # second one. An unresolvable (empty) session id short-circuits
            # to `False` on the `session_id and ...` guard below without
            # even calling `_consume_unlock`, so a missing session id can
            # never grant: fail closed (AC2/AC3's per-session scoping
            # extends naturally, since a peer session's sentinel is keyed to
            # a DIFFERENT session id and `_consume_unlock` looks up this
            # exact pair).
            #
            # `True` -> skip THIS guard's deny and CONTINUE the loop (a
            # later hard-deny guard, or an advisory further down the chain,
            # must still get its own chance to fire) -- never an early-
            # return ALLOW, which would skip every guard still to come.
            # `False` -> fall through unchanged to the deny return below.
            # Mirror
            # `_advisory_value.suppress_advisory`'s own isinstance discipline
            # one line above in this exact loop, since this computation sits
            # OUTSIDE the per-guard try/except and must therefore be TOTAL BY
            # CONSTRUCTION: `out.get("hookSpecificOutput", {})` would raise
            # AttributeError (uncaught, killing evaluate_payload_json before
            # any deny envelope reaches stdout) if a guard ever returned
            # `{"hookSpecificOutput": None}` or another non-dict value there.
            _hso = out.get("hookSpecificOutput")
            # Gated on the ENVELOPE ALONE (permissionDecision == "deny"),
            # NOT on `fail_closed` -- `fail_closed` is this entry's own
            # crash-routing policy (module docstring F1), orthogonal to
            # whether the envelope its `fn()` actually returned is a real
            # deny. Before this fix the `fail_closed and` conjunct silently
            # excluded every `fail_closed=False` guard that nonetheless
            # emits a genuine deny verdict on its NORMAL (non-crash) path --
            # `bump-foreign-repo-write`/`bump-outside-repo-write` are
            # deliberately `fail_closed=False` (a crash must swallow to
            # allow, per each one's own registration comment) while still
            # returning `permissionDecision: "deny"` as their real, intended
            # verdict, so their deny was neither `guard_unlock_sentinel`-
            # clearable nor advertised one. CORRECTION (Review:
            # coordinator:code-reviewer P1, re-derived independently by
            # review-integrator): the claim below this comment originally
            # made -- that only these two bump guards are affected -- was
            # incomplete. Other `fail_closed=False` entries also compose a
            # genuine `"deny"` on their own normal path (`validate-commit`,
            # `git-commit-safe-commit-advise`, and more found on later
            # audits); see `_SENTINEL_ELIGIBLE_ADVISORY_GUARDS`'s own
            # docstring immediately above this function for the membership
            # rule (not a fixed count -- repeated independent audits have
            # each found a case the last one missed) and why sentinel
            # eligibility for `fail_closed=False` entries is now an
            # explicit per-guard allowlist rather than following from
            # `_is_hard_deny_envelope` alone.
            _is_hard_deny_envelope = (
                isinstance(out, dict)
                and isinstance(_hso, dict)
                and _hso.get("permissionDecision") == "deny"
            )
            # by review-integrator) -- envelope-only (`_is_hard_deny_envelope`
            # alone) is TOO WIDE for sentinel eligibility: it makes every
            # `fail_closed=False` guard that composes a genuine deny on its
            # normal path clearable/advertisable, and this chain has more
            # than the two (`bump-foreign-repo-write`/`bump-
            # outside-repo-write`) the fix that dropped the old `fail_closed
            # and` conjunct was scoped to -- see
            # `_SENTINEL_ELIGIBLE_ADVISORY_GUARDS`'s own docstring for the
            # membership rule; do not trust a fixed count here, repeated
            # independent audits have each turned up a case the last one
            # missed. Guards like `validate-commit`'s strict-mode scope deny
            # and `git-commit-safe-commit-advise`'s foreign-staged-index deny
            # are commit-safety denies on a worktree nine-plus sessions
            # share; a sentinel drop is not an appropriate remedy for either
            # (neither guard's own registration comment argues it should be
            # suppressible this way), so clearability stays an explicit
            # per-guard opt-in rather than a side effect of composing a deny
            # envelope. Every `fail_closed=True` (CONFINEMENT_DENY /
            # PLATFORM_CONDITIONED_DENY) guard remains unconditionally
            # eligible, unchanged from before this fix -- only the
            # `fail_closed=False` population is now gated by this explicit
            # allowlist.
            _sentinel_eligible = fail_closed or name in _SENTINEL_ELIGIBLE_ADVISORY_GUARDS
            # Compute
            # host-default suppression BEFORE consuming any unlock grant
            # (within-iteration reorder only; the guard-chain CALL order
            # above is untouched). `_is_hard_deny_envelope` already requires
            # `permissionDecision == "deny"`, and `suppress_advisory`'s own
            # negative-spec (AC-5) guarantees it returns `False` for any
            # envelope that is not a positively-recognised WINDOWS_COST_ONLY
            # allow -- so a genuine deny is never suppressed today, and this
            # reorder is a no-op against the current guard population. It is
            # still made explicit here (rather than relying on that
            # guarantee holding forever) so a one-shot sentinel is only ever
            # spent on the envelope actually about to be returned, per H4's
            # RUN-THEN-DROP discipline: the guard has already run and
            # produced `out`; the host default is consulted here, AFTER
            # `fn()`, and OUTSIDE the try/except above, so a bug in the
            # predicate itself is never mistaken for a crashing guard and
            # routed through `_crash_deny`.
            _suppressed = _suppress_advisory(
                out,
                advisory_value=entry.advisory_value,
                band=entry.band,
                host_is_windows=_effective_host_is_windows,
            )
            if (
                _is_hard_deny_envelope
                and _sentinel_eligible
                and not _suppressed
                and session_id
                and not _VERDICT_ONLY.get()
                and _consume_unlock(session_id, name)
            ):
                print(
                    "bash_guards.dispatch: %s guard's hard-deny cleared by "
                    "in-session operator unlock (session=%s); chain "
                    "continues." % (name, session_id),
                    file=sys.stderr,
                )
                try:
                    _record_deny_fire(name, session_id, True, cwd, cmd)
                except Exception:
                    pass
                continue
            if _is_hard_deny_envelope and not _suppressed:
                try:
                    _record_deny_fire(name, session_id, False, cwd, cmd)
                except Exception:
                    pass
            if _is_hard_deny_envelope and not _suppressed:
                from coordinator_core.bash_guards._helpers import (
                    _resolve_override_keys_doc_display as _override_keys_doc_display,
                )

                out = _annotate_unlock(
                    out,
                    session_id,
                    name,
                    _override_keys_doc_display(),
                    agent_id=agent_id,
                    payload=payload,
                )
            if _suppressed:
                emitted = _resolve_suppressed_envelope(out)
                print(
                    "bash_guards.dispatch: %s guard suppressed on non-Windows "
                    "host (advisory_value=%s)%s."
                    % (
                        name,
                        entry.advisory_value.value,
                        "" if emitted is None else " -- rewrite leg preserved",
                    ),
                    file=sys.stderr,
                )
                if emitted is None:
                    continue
                if not fail_closed:
                    try:
                        _record_advisory_fire(name, session_id, cwd)
                    except Exception:
                        pass
                if collect_advisories:
                    _collected.append(emitted)
                    continue
                return emitted
            if not fail_closed or _demoted:
                try:
                    _record_advisory_fire(name, session_id, cwd)
                except Exception:
                    pass
            if (
                not _is_hard_deny_envelope
                and _session_advisory_already_fired(name, out, session_id, cwd)
            ):
                # R6 (2026-09-26): a repeat firing of the same (guard, shape)
                # this session puts NO TEXT in context on an allowed call --
                # `silence_repeat_advisory` strips `additionalContext` for an
                # absent/"allow" `permissionDecision` (keeping any
                # `updatedInput` rewrite), leaves "ask" untouched, and
                # collapses to `{}` (no-advisory-equivalent) when nothing but
                # `hookEventName` remains. Still RETURNED below, never
                # `continue`d -- see `degrade_advisory_envelope`'s retired
                # docstring for why a `continue` here would let a
                # lower-precedence guard win the slot a higher-precedence one
                # already claimed. Fail-open, unconditionally (module
                # docstring, "FAIL OPEN, UNCONDITIONALLY"): any error here
                # falls back to the full envelope, never to silence.
                out = _silence_repeat_advisory(out)
            if collect_advisories and not _is_hard_deny_envelope:
                if out:
                    _collected.append(out)
                continue
            if _demoted:
                if _held_demoted is None:
                    _held_demoted = out
                continue
            if _is_hard_deny_envelope or _held_demoted is None:
                return out
            return _held_demoted

    if collect_advisories:
        return _collected or None
    return _held_demoted


_STALE_INDEX_NAMED_PATHS = 5


def _check_stale_temp_index_base(cmd: str, payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Deny a `GIT_INDEX_FILE=<tmp> git commit` whose index undoes a commit landed on HEAD.

    Spawns nothing unless a commit segment carries a leading GIT_INDEX_FILE
    assignment. Fails open on any probe failure. A path carrying an unexpanded
    shell expansion names no file the guard can read: it allows, never probing
    a substitute index.
    """
    if not cmd or "GIT_INDEX_FILE" not in cmd:
        return None
    tokens = _dc._bt_tokenize_full_command(_dc._bt_strip_heredocs(_dc._crlf_strip(cmd)))
    if tokens is None:
        return None
    from coordinator_core.bash_guards._stale_index_base import stale_base_reverted_paths

    for seg_tokens, _pipe in _dc._bt_segments_from_tokens_with_pipe_flag(tokens):
        if not seg_tokens or _dc._bt_git_resolved_subcommand(seg_tokens) != "commit":
            continue
        if _dc._bt_commit_is_noop_invocation(seg_tokens):
            continue
        index_file = _dc._bt_git_index_file_env(seg_tokens)
        if not index_file:
            continue
        if "$" in index_file or "`" in index_file:
            continue
        reverted = stale_base_reverted_paths(
            index_file, _dc._bt_probe_cwd(seg_tokens, payload, cmd), _dc._dc_git_probe._run_git
        )
        if not reverted:
            continue
        from coordinator_core.bash_guards._rewrite_support import _deny_record, _offer

        shown = ", ".join(reverted[:_STALE_INDEX_NAMED_PATHS])
        if len(reverted) > _STALE_INDEX_NAMED_PATHS:
            shown += " (+%d more)" % (len(reverted) - _STALE_INDEX_NAMED_PATHS)
        text = (
            "BLOCKED: this index predates HEAD: committing it reverts %s from commits "
            "landed since. Rebuild the index from the current HEAD (read-tree HEAD) "
            "and reapply your hunks." % shown
        )
        return _deny_record(
            "stale-temp-index-base",
            text,
            em_text=text,
            members=(_offer("GIT_INDEX_FILE=<tmp> git read-tree HEAD", "<tmp>, your scratch index"),),
        )
    return None


def _build_guard_chain(
    cmd: str,
    session_id: str,
    cwd: str,
    payload: Dict[str, Any],
    policy_file: Optional[str],
    host_is_windows: Optional[bool],
    resolved: Optional[List[_ResolvedCommand]] = None,
    prune: bool = False,
) -> List[GuardEntry]:
    """Build the registered guard chain for one call -- pulled out of
    ``evaluate_payload_json`` so the registration ITSELF (name, fail_closed,
    band, advisory_value -- never the per-call closures) is introspectable
    without forcing a caller to fabricate a full PreToolUse payload and run
    every guard's real logic. ``tests/test_guard_band_membership.py`` calls
    this directly with a harmless dummy command/payload and inspects the
    returned ``GuardEntry`` attributes -- it never calls the ``fn``
    closures, so this stays a STRUCTURAL registration check, the same
    posture the retired ``test_hard_denies_precede_rewrites.py`` held via
    source-text regex parsing (fragile against reformatting); introspecting
    the live registration here is the more robust replacement.

    ``resolved`` (M5, 2026-07-30): the shared-resolver segmentation computed
    at most once in ``evaluate_payload_json`` (``None`` for every caller that
    predates this parameter, including the structural test above, which
    passes a dummy command/payload and never needs it). Forwarded ONLY to
    ``no-verify``'s closure -- the sole cohort-A guard migrated onto it so
    far; see ``check_no_verify``'s own docstring for why the other six stay
    on their own hand-rolled segmentation.

    ``prune`` (C5): True imports only the guards ``guard_table`` says ``cmd`` can trigger, plus every
    ALWAYS guard. A guard left out keeps its chain slot with ``matchers=()``, so the loop skips it
    without calling its ``fn``. False (the default every introspecting test uses) builds the full chain.
    """
    def _pruned_check(*_args: Any, **_kwargs: Any) -> None:
        return None

    _wants = _guard_wanted(cmd) if prune else (lambda _name: True)

    _no_identity = prune and _carries_no_identity(payload)
    _rows = _guard_table.ROWS

    if _no_identity:
        _check_plan_body_bash_write = _pruned_check
        _matchers_plan_body_bash_write = _rows["block-subagent-plan-body-bash-write"].matchers
    else:
        from coordinator_core.bash_guards.block_subagent_plan_body_bash_write import (
            check as _check_plan_body_bash_write,
            MATCHERS as _matchers_plan_body_bash_write,
        )
    if _no_identity:
        _check_reviewer_bash_outside_allowlist = _pruned_check
        _matchers_reviewer_bash_outside_allowlist = _rows["block-reviewer-bash-outside-allowlist"].matchers
    else:
        from coordinator_core.bash_guards.block_reviewer_bash_outside_allowlist import (
            check as _check_reviewer_bash_outside_allowlist,
            MATCHERS as _matchers_reviewer_bash_outside_allowlist,
        )
    from coordinator_core.bash_guards.block_subagent_destructive_action import (
        check as _check_subagent_destructive_action,
        MATCHERS as _matchers_subagent_destructive_action,
    )
    from coordinator_core.bash_guards.block_illegal_filename import (
        check as _check_illegal_filename,
        MATCHERS as _matchers_illegal_filename,
    )
    from coordinator_core.bash_guards.check_test_suite_invocation import (
        check as _check_test_suite_invocation,
        MATCHERS as _matchers_test_suite_invocation,
    )
    if _no_identity:
        _check_subagent_commit = _pruned_check
        _matchers_subagent_commit = _rows["block-subagent-commit"].matchers
    else:
        from coordinator_core.bash_guards.block_subagent_commit import (
            check as _check_subagent_commit,
            MATCHERS as _matchers_subagent_commit,
        )
    if _no_identity:
        _check_host_subagent_bash_ban = _pruned_check
        _matchers_host_subagent_bash_ban = _rows["guard-host-subagent-bash-ban"].matchers
    else:
        from coordinator_core.bash_guards.guard_host_subagent_bash_ban import (
            check as _check_host_subagent_bash_ban,
            MATCHERS as _matchers_host_subagent_bash_ban,
        )
    if _no_identity:
        _check_host_subagent_bash_spawn_shapes = _pruned_check
        _matchers_host_subagent_bash_spawn_shapes = _rows["guard-host-subagent-bash-spawn-shapes"].matchers
    else:
        from coordinator_core.bash_guards.guard_host_subagent_bash_spawn_shapes import (
            check as _check_host_subagent_bash_spawn_shapes,
            MATCHERS as _matchers_host_subagent_bash_spawn_shapes,
        )
    if _no_identity:
        _check_subagent_heavy_ue_launch = _pruned_check
        _matchers_subagent_heavy_ue_launch = _rows["guard-subagent-heavy-ue-launch"].matchers
    else:
        from coordinator_core.bash_guards.guard_subagent_heavy_ue_launch import (
            check as _check_subagent_heavy_ue_launch,
            MATCHERS as _matchers_subagent_heavy_ue_launch,
        )
    from coordinator_core.bash_guards.guard_heavy_command_admission import (
        check as _check_heavy_command_admission,
        MATCHERS as _matchers_heavy_command_admission,
    )
    from coordinator_core.bash_guards.guard_disk_fill import (
        check as _check_disk_fill,
        MATCHERS as _matchers_disk_fill,
    )
    from coordinator_core.bash_guards.check_raw_pid_liveness import (
        check as _check_raw_pid_liveness,
        MATCHERS as _matchers_raw_pid_liveness,
    )
    if _wants("block-worktree-creation"):
        from coordinator_core.bash_guards.block_worktree_creation import (
            check as _check_worktree_creation,
            MATCHERS as _matchers_worktree_creation,
        )
    else:
        _check_worktree_creation, _matchers_worktree_creation = _pruned_check, ()
    if _wants("p4-verb-fence"):
        from coordinator_core.bash_guards.p4_verb_fence import (
            check as _check_p4_verb_fence,
            MATCHERS as _matchers_p4_verb_fence,
        )
    else:
        _check_p4_verb_fence, _matchers_p4_verb_fence = _pruned_check, ()
    if _wants("block-approval-sentinel-creation"):
        from coordinator_core.bash_guards.block_approval_sentinel_creation import (
            check as _check_approval_sentinel_creation,
            MATCHERS as _matchers_approval_sentinel_creation,
        )
    else:
        _check_approval_sentinel_creation, _matchers_approval_sentinel_creation = _pruned_check, ()
    if _wants("block-doctrine-guard-lowering"):
        from coordinator_core.bash_guards.block_doctrine_guard_lowering import (
            check as _check_doctrine_guard_lowering,
            MATCHERS as _matchers_doctrine_guard_lowering,
        )
    else:
        _check_doctrine_guard_lowering, _matchers_doctrine_guard_lowering = _pruned_check, ()
    if _wants("block-worktree-sentinel-creation"):
        from coordinator_core.bash_guards.block_worktree_sentinel_creation import (
            check as _check_worktree_sentinel_creation,
            MATCHERS as _matchers_worktree_sentinel_creation,
        )
    else:
        _check_worktree_sentinel_creation, _matchers_worktree_sentinel_creation = _pruned_check, ()
    from coordinator_core.bash_guards.block_home_root_bash_write import (
        check as _check_home_root_bash_write,
        MATCHERS as _matchers_home_root_bash_write,
    )
    from coordinator_core.bash_guards.block_drive_root_new_dir_bash_write import (
        check as _check_drive_root_new_dir_bash_write,
        MATCHERS as _matchers_drive_root_new_dir_bash_write,
    )
    from coordinator_core.bash_guards.guard_recursive_grep_repo_root import (
        check as _check_recursive_grep_repo_root,
        MATCHERS as _matchers_recursive_grep_repo_root,
    )
    from coordinator_core.bash_guards.guard_self_clone_into_repo import (
        check as _check_self_clone_into_repo,
        MATCHERS as _matchers_self_clone_into_repo,
    )
    from coordinator_core.bash_guards.guard_msys_ps_wait import (
        check as _check_msys_ps_wait,
        MATCHERS as _matchers_msys_ps_wait,
    )
    from coordinator_core.bash_guards.guard_codex_exec_windows_sandbox import (
        check as _check_codex_exec_windows_sandbox,
        MATCHERS as _matchers_codex_exec_windows_sandbox,
    )
    from coordinator_core.bash_guards.block_symlink_escape_bash_write import (
        check as _check_symlink_escape_bash_write,
        MATCHERS as _matchers_symlink_escape_bash_write,
    )
    # block_dev_repo_sentinel_removal.py DOES declare a module-level MATCHERS,
    # but on the module whose registered leg here is `check_advisory` -- the
    # `check()` leg that pairs with the declaration was RETIRED from guard_chain
    # (see that registration's own comment below). Treat this registration as
    # having no applicable declaration: no MATCHERS import from this module, and
    # its GuardEntry below passes the ("Bash",) default literally, same as any
    # other registration whose backing module declares nothing.
    from coordinator_core.bash_guards.block_dev_repo_sentinel_removal import (
        check as _check_dev_repo_sentinel_removal,
        check_advisory as _check_dev_repo_sentinel_removal_advisory,
    )
    from coordinator_core.bash_guards.block_topic_branch import (
        check as _check_topic_branch,
        MATCHERS as _matchers_topic_branch,
    )
    if _wants("block-perforce-submit"):
        from coordinator_core.bash_guards.block_perforce_submit import (
            check as _check_perforce_submit,
            MATCHERS as _matchers_perforce_submit,
        )
    else:
        _check_perforce_submit, _matchers_perforce_submit = _pruned_check, ()
    if _wants("block-external-workspace-vcs-write"):
        from coordinator_core.bash_guards.block_external_workspace_vcs_write import (
            check as _check_external_workspace_vcs_write,
            MATCHERS as _matchers_external_workspace_vcs_write,
        )
    else:
        _check_external_workspace_vcs_write, _matchers_external_workspace_vcs_write = _pruned_check, ()
    if _wants("block-push-pr-non-owned-remote"):
        from coordinator_core.bash_guards.block_push_pr_non_owned_remote import (
            check as _check_push_pr_non_owned_remote,
            MATCHERS as _matchers_push_pr_non_owned_remote,
        )
    else:
        _check_push_pr_non_owned_remote, _matchers_push_pr_non_owned_remote = _pruned_check, ()
    if _wants("block-empty-source-push"):
        from coordinator_core.bash_guards.block_empty_source_push import (
            check as _check_empty_source_push,
            MATCHERS as _matchers_empty_source_push,
        )
    else:
        _check_empty_source_push, _matchers_empty_source_push = _pruned_check, ()
    if _wants("block-held-push"):
        from coordinator_core.bash_guards.block_held_push import (
            check as _check_held_push,
            MATCHERS as _matchers_held_push,
        )
    else:
        _check_held_push, _matchers_held_push = _pruned_check, ()
    from coordinator_core.bash_guards.block_clone_shaped_cruft import (
        check as _check_clone_shaped_cruft,
        MATCHERS as _matchers_clone_shaped_cruft,
    )
    from coordinator_core.bash_guards.guard_deploy_dirty_tree import (
        check as _check_deploy_dirty_tree,
        MATCHERS as _matchers_deploy_dirty_tree,
    )
    if _wants("block-editor-kill-by-name"):
        from coordinator_core.bash_guards.block_editor_kill_by_name import (
            check as _check_editor_kill_by_name,
            MATCHERS as _matchers_editor_kill_by_name,
        )
    else:
        _check_editor_kill_by_name, _matchers_editor_kill_by_name = _pruned_check, ()
    if _wants("deny-kill-by-port-or-tree"):
        from coordinator_core.bash_guards.block_kill_by_port_or_tree import (
            check as _check_kill_by_port_or_tree,
            MATCHERS as _matchers_kill_by_port_or_tree,
        )
    else:
        _check_kill_by_port_or_tree, _matchers_kill_by_port_or_tree = _pruned_check, ()
    from coordinator_core.bash_guards.refuse_unrecordable_detached_spawn import (
        check as _check_unrecordable_detached_spawn,
        MATCHERS as _matchers_unrecordable_detached_spawn,
    )
    if _wants("block-whole-filesystem-scan"):
        from coordinator_core.bash_guards.block_whole_filesystem_scan import (
            check as _check_whole_filesystem_scan,
            MATCHERS as _matchers_whole_filesystem_scan,
        )
    else:
        _check_whole_filesystem_scan, _matchers_whole_filesystem_scan = _pruned_check, ()
    if _wants("guard-uncapped-pytest-plugin"):
        from coordinator_core.bash_guards.guard_uncapped_pytest_plugin import (
            check as _check_uncapped_pytest_plugin,
            MATCHERS as _matchers_uncapped_pytest_plugin,
        )
    else:
        _check_uncapped_pytest_plugin, _matchers_uncapped_pytest_plugin = _pruned_check, ()
    if _wants("block-stash-destruction"):
        from coordinator_core.bash_guards.block_stash_destruction import (
            check as _check_stash_destruction,
            check_apply_advisory as _check_stash_apply_advisory,
            MATCHERS as _matchers_stash_destruction,
        )
    else:
        _check_stash_destruction = _check_stash_apply_advisory = _pruned_check
        _matchers_stash_destruction = ()
    from coordinator_core.bash_guards.block_noncanonical_branch_creation import (
        check as _check_block_noncanonical_branch_creation,
        MATCHERS as _matchers_noncanonical_branch_creation,
    )
    from coordinator_core.bash_guards.deny_subagent_engine_fire import (
        check as _check_deny_subagent_engine_fire,
        MATCHERS as _matchers_deny_subagent_engine_fire,
    )
    from coordinator_core.bash_guards.guard_post_executor_verification import (
        check as _check_post_executor_verification,
        MATCHERS as _matchers_post_executor_verification,
    )
    if _wants("guard-repo-setup-claude-home-refusal"):
        from coordinator_core.bash_guards.guard_repo_setup_claude_home_refusal import (
            check as _check_repo_setup_claude_home_refusal,
            MATCHERS as _matchers_repo_setup_claude_home_refusal,
        )
    else:
        _check_repo_setup_claude_home_refusal, _matchers_repo_setup_claude_home_refusal = _pruned_check, ()
    from coordinator_core.bash_guards.guard_doctrine_surface_bash_write import (
        check as _check_doctrine_surface_bash_write,
        MATCHERS as _matchers_doctrine_surface_bash_write,
    )
    from coordinator_core.bash_guards.bump_foreign_repo_write import (
        check_bump_foreign_repo_write as _check_bump_foreign_repo_write,
    )
    from coordinator_core.bash_guards.bump_outside_repo_write import (
        check_bump_outside_repo_write as _check_bump_outside_repo_write,
    )
    from coordinator_core.bash_guards.guard_inprocess_search import (
        check as _check_inprocess_search,
        MATCHERS as _matchers_inprocess_search,
    )
    from coordinator_core.bash_guards.guard_offer_git_c import (
        check_offer_git_c as _check_offer_git_c,
    )
    from coordinator_core.bash_guards.guard_no_optional_locks import (
        check_git_no_optional_locks as _check_git_no_optional_locks,
    )
    from coordinator_core.bash_guards.rewrite_repo_root_search import (
        check as _check_rewrite_repo_root_search,
        MATCHERS as _matchers_rewrite_repo_root_search,
    )
    if _wants("background-publish"):
        from coordinator_core.bash_guards.guard_background_publish import (
            check_background_publish as _check_background_publish,
        )
        _matchers_background_publish = COMMAND_TOOL_NAMES
    else:
        _check_background_publish, _matchers_background_publish = _pruned_check, ()
    if _wants("background-suite-mutex"):
        from coordinator_core.bash_guards.guard_background_suite_mutex import (
            check_background_suite_mutex as _check_background_suite_mutex,
        )
        _matchers_background_suite_mutex = COMMAND_TOOL_NAMES
    else:
        _check_background_suite_mutex, _matchers_background_suite_mutex = _pruned_check, ()
    from coordinator_core.bash_guards.guard_reap_stale_git_lock import (
        check_reap_stale_git_lock as _check_reap_stale_git_lock,
    )
    from coordinator_core.bash_guards.guard_piped_pytest_exit import (
        check_piped_pytest_exit as _check_piped_pytest_exit,
        MATCHERS as _matchers_piped_pytest_exit,
    )
    from coordinator_core.bash_guards.guard_headless_claude_plugin_dir import (
        check_headless_claude_plugin_dir as _check_headless_claude_plugin_dir,
        MATCHERS as _matchers_headless_claude_plugin_dir,
    )
    from coordinator_core.bash_guards.guard_head_tail_rewrite import (
        check_head_tail_plumbing_rewrite as _check_head_tail_plumbing_rewrite,
    )
    from coordinator_core.bash_guards.guard_em_post_fire_shell_write import (
        check as _check_em_post_fire_shell_write,
    )
    from coordinator_core.bash_guards.guard_xs_lane_shell_write import (
        check as _check_xs_lane_shell_write,
    )
    from coordinator_core.bash_guards.guard_trailing_background_ampersand import (
        check_trailing_background_ampersand as _check_trailing_background_ampersand,
    )
    from coordinator_core.bash_guards.guard_move_from_inside_cwd import (
        check_move_from_inside_cwd as _check_move_from_inside_cwd,
    )
    from coordinator_core.bash_guards.guard_grep_via_bash import (
        check as _check_grep_via_bash,
        MATCHERS as _matchers_grep_via_bash,
    )
    from coordinator_core.bash_guards.guard_powershell_via_bash import (
        check as _check_powershell_via_bash,
        MATCHERS as _matchers_powershell_via_bash,
    )
    from coordinator_core.bash_guards.guard_multiprobe_banner import (
        check as _check_multiprobe_banner,
        MATCHERS as _matchers_multiprobe_banner,
    )
    if _wants("offer-invoke-params-stdin"):
        from coordinator_core.bash_guards.guard_offer_invoke_params_stdin import (
            check_offer_invoke_params_stdin as _check_offer_invoke_params_stdin,
        )
        _matchers_offer_invoke_params_stdin = ("Bash",)
    else:
        _check_offer_invoke_params_stdin, _matchers_offer_invoke_params_stdin = _pruned_check, ()
    from coordinator_core.bash_guards.guard_plumbing_and_loops import (
        check as _check_plumbing_and_loops,
        MATCHERS as _matchers_plumbing_and_loops,
    )

    # `check_destructive_git_revert`'s hard-deny leg and its advisory sibling
    # (`check_destructive_git_revert_advisory`) both compute from
    # `_dc._check_destructive_git_revert_full` -- the same `git status`/`git
    # rev-parse` oracle calls. Cache the result for THIS dispatch call only
    # (never module-scope: see `_check_destructive_git_revert_full`'s own
    # docstring for why lru_cache there would leak stale test-mock results
    # across unrelated cases) so a dispatch pass that evaluates both legs
    # -- see the CONFINEMENT_DENY registration and the ADVISORY_REWRITE
    # registration further below, Review: staff-eng Finding 0 -- never
    # re-spawns the oracle.
    #
    # The cache key is `(cmd, session_id, override_identity)`. The third term
    # is not redundant with the first two: the oracle reads a caller override
    # (`COORDINATOR_OVERRIDE_GIT_REVERT`) through `_override(payload=...)`,
    # which C14c re-keyed to prefer `payload["env"]` over ambient `os.environ`.
    # Two calls agreeing on `cmd` and `session_id` but carrying different
    # override env therefore have DIFFERENT correct verdicts.
    #
    # Within one `_build_guard_chain` call the third term is constant --
    # `payload` is a single closed-over value -- so it buys nothing today and
    # costs one env scan per call. It is here so that hoisting this cache onto
    # anything that outlives one call (module scope, a warm-server-scoped memo)
    # cannot serve one session's override verdict to another session's
    # identical `cmd`. That hazard is invisible to every existing test: the
    # narrow key passes them all and only fails in production, on a warm
    # server, as a disarmed guard.
    _override_identity = _override_env_identity(payload)

    _git_revert_cache: Dict[
        Tuple[str, str, _OverrideIdentity],
        Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]],
    ] = {}

    def _git_revert_full() -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        key = (cmd, session_id, _override_identity)
        if key not in _git_revert_cache:
            _git_revert_cache[key] = _dc._check_destructive_git_revert_full(cmd, session_id, hook_payload=payload)
        return _git_revert_cache[key]

    def _doctrine_surface_bash_write_entry() -> Optional[Dict[str, Any]]:
        """``guard-doctrine-surface-bash-write``'s per-call closure --
        resolves ``plugin_root`` ONCE (`resolve_plugin_root_loud`) and reuses
        it for both ``governed_surfaces`` (as before) and the deny-message
        wiki citation, rather than resolving `plugin_root` twice (which would
        double-count `resolve_plugin_root_loud`'s own LOUD/COUNTED miss
        signal). The citation resolver is passed as a THUNK
        (`resolve_wiki_citation` bound to this call's
        `plugin_root`) -- `check()` only invokes it from its own deny path
        (`_compose_deny_message`), so the regex substitution never runs for
        the overwhelming majority of calls that allow (hot-path
        budget; see `resolve_wiki_citation`'s own
        docstring)."""
        plugin_root = resolve_plugin_root_loud(payload, session_id, cwd)
        governed_surfaces = resolve_governed_authoring_surfaces(plugin_root, session_id, cwd)
        return _check_doctrine_surface_bash_write(
            payload,
            _with_local_config_surface(governed_surfaces),
            resolve_wiki_citation=lambda citation: resolve_wiki_citation(citation, plugin_root),
        )

    guard_chain: List[GuardEntry] = [
        # 1. preuse-bash-dispatch.sh own internal 11-check order.
        # `payload=payload` / `hook_payload=payload` threaded into every `_override()`-
        # consuming check below (C14b, state/handoffs/2026-08-23-the-warm-guard-op-gets-
        # registered.md): C14c re-keyed `dispatch_checks._override()` to prefer
        # `payload["env"]` over ambient `os.environ`, but that re-key does nothing unless
        # THIS chain actually hands each check its own payload -- before this edit, every
        # entry below called its check with only `(cmd, session_id[, ...])`, so
        # `_override` always fell through to `os.environ` regardless of what the caller's
        # payload carried. Harmless in the cold path (a fresh child process's own environ
        # IS the caller's shell env, so the fallback was always correct there), but on a
        # warm server this was the exact invisible-disarm/dead-override hazard C14c's own
        # docstring warns about, undetected because no existing test drives an override
        # through a NON-`os.environ` payload at this layer. Additive-only: a payload
        # carrying no `"env"` key (every cold caller, every pre-existing test) falls back
        # to `os.environ` unchanged -- see `_override`'s own docstring.
        # C3 (pln-the-destructive-core-learns-the-she, docs/plans/2026-08-26-
        # the-destructive-core-learns-the-shell-it-guards.md): declaration
        # LAST, per entry, only once the check's own detection reads the
        # dialect -- `check_no_verify` already does (C2's dialect-aware
        # segmentation seam), `check_destructive_rm` (this chunk's
        # `_PS_REMOVE_VERBS` table-driven PowerShell leg), and now the
        # three git-shaped checks below (`_ps_git_bypass_segments` --
        # git's own argv is byte-identical across dialects, so the work
        # was the anti-bypass surface, not new vocabulary). `runaway-find`
        # stays `("Bash",)`: POSIX `find` has no PowerShell-equivalent
        # argv shape to widen onto (reclassified Bash-only-by-construction
        # in the matchers ratchet, not merely deferred).
        GuardEntry("no-verify", lambda: _dc.check_no_verify(cmd, session_id, resolved=resolved, hook_payload=payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("destructive-git-orphan", lambda: _dc.check_destructive_git_orphan(cmd, session_id, payload=payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("destructive-rm", lambda: _dc.check_destructive_rm(cmd, session_id, payload=payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("stale-write", lambda: _dc.check_stale_write(cmd, session_id, cwd, payload=payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("destructive-git-clean", lambda: _dc.check_destructive_git_clean(cmd, session_id, payload=payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        # Hard-deny leg ONLY -- never returns the advisory half (Review:
        # staff-eng, Finding 0: an advisory returned from THIS
        # CONFINEMENT_DENY slot would short-circuit `evaluate_payload_json`
        # and shadow every hard-deny guard registered after it, which
        # `GuardBand`'s own docstring forbids for this band). The advisory
        # leg is `destructive-git-revert-advisory`, registered below in
        # ADVISORY_REWRITE, after every CONFINEMENT_DENY guard.
        # Widened from ("Bash",) to COMMAND_TOOL_NAMES 2026-08-21. The
        # unscoped-`git stash` deny this guard carries is the only EM-side
        # coverage for a shape `block_subagent_stash_creation` (subagent-
        # only) and `block_stash_destruction` (drop/clear only) do not
        # cover -- and both of THOSE already declare COMMAND_TOOL_NAMES, so
        # a Bash-only matcher here left `git stash` reachable from the
        # PowerShell tool for exactly the caller the other two exempt.
        # Observed: three unscoped stashes on this shared tree in one day
        # (14:02, 16:18, 18:27), the last capturing 144 files of concurrent
        # sessions' uncommitted work, while every stash shape this guard
        # classifies denied correctly on a Bash payload.
        #
        # PARTIAL COVERAGE, NOT DIALECT PARITY -- scoped honestly here
        # because the first draft of this comment overclaimed it, and a
        # reviewer was right to call it. `git stash`, `git -C <path> stash
        # push -u` and `& "git" stash` were each verified to deny through a
        # `tool_name: "PowerShell"` payload before this line changed, and
        # they are the shapes the incident actually produced. But all three
        # are POSIX-idiom spellings that happen to `shlex`-tokenize; the
        # body behind this entry (`_check_destructive_git_revert_full`) is
        # regex-over-raw-string plus `shlex`, NOT the tree-sitter dialect
        # tokenizer the 2026-08-19 held-cohort conversion built
        # (`archive/specs/2026-08/2026-08-19-the-held-guard-cohort-becomes-
        # dialect-safe.md`). PowerShell-native shapes still evade it:
        # `Start-Process git -ArgumentList 'stash'`, splatting
        # (`git @('stash')`), and aliased invocation.
        #
        # Widening is still right: those shapes evaded on the Bash tool too,
        # so this closes a real hole (the plain `git stash` that took the
        # tree) without opening one. What it does NOT do is make this guard
        # dialect-safe, and nobody should read the matcher as saying it did.
        #
        # NOT RATCHET-COVERED, and that is the governance gap worth naming:
        # `tests/test_guard_matchers_ratchet.py` watches modules carrying a
        # module-level `MATCHERS` constant and skips `dispatch.py` via
        # `_NON_GUARD_MODULES`. This guard is registered inline here with no
        # backing module, so its matchers are policed by nothing -- neither
        # this widening nor a future narrowing would fail a test. Census
        # entry: `docs/reference/guard-tool-name-membership.md` § 3.
        GuardEntry("destructive-git-revert", lambda: _git_revert_full()[0], True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("blanket-git-add", lambda: _dc.check_blanket_git_add(cmd, session_id, hook_payload=payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("stale-temp-index-base", lambda: _check_stale_temp_index_base(cmd, payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("runaway-find", lambda: _dc.check_runaway_find(cmd, session_id, payload=payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=("Bash",)),
        GuardEntry("block-worktree-creation", lambda: _check_worktree_creation(payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_worktree_creation)),
        GuardEntry("p4-verb-fence", lambda: _check_p4_verb_fence(payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_p4_verb_fence)),
        GuardEntry(
            "block-approval-sentinel-creation",
            lambda: _check_approval_sentinel_creation(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_approval_sentinel_creation),
        ),
        GuardEntry(
            "block-doctrine-guard-lowering",
            lambda: _check_doctrine_guard_lowering(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_doctrine_guard_lowering),
        ),
        GuardEntry(
            "block-worktree-sentinel-creation",
            lambda: _check_worktree_sentinel_creation(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_worktree_sentinel_creation),
        ),
        GuardEntry(
            "block-home-root-bash-write",
            lambda: _check_home_root_bash_write(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_home_root_bash_write),
        ),
        GuardEntry(
            "block-drive-root-new-dir-bash-write",
            lambda: _check_drive_root_new_dir_bash_write(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_drive_root_new_dir_bash_write),
        ),
        GuardEntry(
            "block-symlink-escape-bash-write",
            lambda: _check_symlink_escape_bash_write(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_symlink_escape_bash_write),
        ),
        # Deny leg of `block-dev-repo-sentinel-removal` (direct match); its
        # advisory leg (indirection) is registered in ADVISORY_REWRITE below.
        # Same ahead-of-`offer-git-c` ordering as the sentinel guards above.
        GuardEntry(
            "block-dev-repo-sentinel-removal",
            lambda: _check_dev_repo_sentinel_removal(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=COMMAND_TOOL_NAMES,
        ),
        GuardEntry(
            "block-stash-destruction",
            lambda: _check_stash_destruction(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_stash_destruction),
        ),
        GuardEntry(
            "block-topic-branch",
            lambda: _check_topic_branch(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_topic_branch),
        ),
        # Box policy: no changelist reaches this box's Perforce server.
        GuardEntry(
            "block-perforce-submit",
            lambda: _check_perforce_submit(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_perforce_submit),
        ),
        # Registered external workspaces hold someone else's code: no git history write in or into one.
        GuardEntry(
            "block-external-workspace-vcs-write",
            lambda: _check_external_workspace_vcs_write(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_external_workspace_vcs_write),
        ),
        # Publish is the line: no push or PR toward a remote the box does not own.
        GuardEntry(
            "block-push-pr-non-owned-remote",
            lambda: _check_push_pr_non_owned_remote(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_push_pr_non_owned_remote),
        ),
        # A push with an empty refspec source deletes the remote branch.
        GuardEntry(
            "block-empty-source-push",
            lambda: _check_empty_source_push(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_empty_source_push),
        ),
        # A held branch is not pushed: a plain push, or a source that is not the allow-sha, is refused.
        GuardEntry(
            "block-held-push",
            lambda: _check_held_push(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_held_push),
        ),
        # A hand-made repo tree copy is unowned disk fill: a regular subagent is denied, the EM and a named reviewer warned. Fail-open.
        GuardEntry(
            "block-clone-shaped-cruft",
            lambda: _check_clone_shaped_cruft(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_clone_shaped_cruft),
        ),
        # A deploy builds the working tree: uncommitted peer edits ship. Fail-open.
        GuardEntry(
            "deploy-dirty-tree",
            lambda: _check_deploy_dirty_tree(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_deploy_dirty_tree),
        ),
        # Editors die by the PID of their own launch, never by image name.
        GuardEntry(
            "block-editor-kill-by-name",
            lambda: _check_editor_kill_by_name(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_editor_kill_by_name),
        ),
        # No kill chosen by listening port, process name or process tree.
        GuardEntry(
            "deny-kill-by-port-or-tree",
            lambda: _check_kill_by_port_or_tree(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_kill_by_port_or_tree),
        ),
        # No detached launch whose command the spawn ledger cannot record.
        GuardEntry(
            "refuse-unrecordable-detached-spawn",
            lambda: _check_unrecordable_detached_spawn(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_unrecordable_detached_spawn),
        ),
        # No search rooted at a whole filesystem or drive.
        GuardEntry(
            "block-whole-filesystem-scan",
            lambda: _check_whole_filesystem_scan(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_whole_filesystem_scan),
        ),
        # Production Bash legs ported native: a grep storm, a clone into a work tree, and the two win32 legs.
        GuardEntry(
            "guard-recursive-grep-repo-root",
            lambda: _check_recursive_grep_repo_root(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_recursive_grep_repo_root),
        ),
        GuardEntry(
            "guard-self-clone-into-repo",
            lambda: _check_self_clone_into_repo(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_self_clone_into_repo),
        ),
        GuardEntry(
            "guard-msys-ps-wait",
            lambda: _check_msys_ps_wait(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_msys_ps_wait),
        ),
        GuardEntry(
            "guard-codex-exec-windows-sandbox",
            lambda: _check_codex_exec_windows_sandbox(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_codex_exec_windows_sandbox),
        ),
        # pytest -p <ad-hoc plugin> outside the capped launcher: an uncapped recursive spawn.
        GuardEntry(
            "guard-uncapped-pytest-plugin",
            lambda: _check_uncapped_pytest_plugin(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_uncapped_pytest_plugin),
        ),
        GuardEntry(
            "block-noncanonical-branch-creation",
            lambda: _check_block_noncanonical_branch_creation(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_noncanonical_branch_creation),
        ),
        # A subagent never fires an engine run (coordinator-invoke engine_ask.submit|dispatch.emit|workflow.fire).
        GuardEntry(
            "deny-subagent-engine-fire",
            lambda: _check_deny_subagent_engine_fire(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_deny_subagent_engine_fire),
        ),
        GuardEntry(
            "block-subagent-plan-body-bash-write",
            lambda: _check_plan_body_bash_write(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_plan_body_bash_write),
        ),
        #
        # The three identity/confinement hard-denies below sit AHEAD of
        # `offer-git-c` for the same reason as the three sentinel/worktree
        # guards above it, and they were the ones that had drifted behind it.
        # `offer-git-c` returns allow+updatedInput for any `cd <dir> && git
        # <sub>`, which short-circuits the rest of the chain -- so while these
        # sat below it, every one of them was bypassable by prefixing a `cd`:
        # a subagent barred from committing could commit by typing
        # `cd <repo> && git commit`, and the reviewer bash confinement and the
        # destructive-git ban were both evadable the same way. The guards
        # were reachable only for commands `offer-git-c` happened not to
        # rewrite, which is the opposite of a confinement. Anything that
        # returns a rewrite must come after every hard-deny.
        GuardEntry(
            "block-reviewer-bash-outside-allowlist",
            lambda: _check_reviewer_bash_outside_allowlist(payload, policy_path=policy_file),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_reviewer_bash_outside_allowlist),
        ),
        GuardEntry("block-subagent-destructive-action", lambda: _check_subagent_destructive_action(payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_subagent_destructive_action)),
        GuardEntry("block-subagent-commit", lambda: _check_subagent_commit(payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_subagent_commit)),
        # guard-host-subagent-bash-ban -- registered port of DoE's folded
        # `_run_folded_bash_guards` entry (C6, state/dispatch-briefs/2026-08-
        # 28-the-four-folded-bash-guards-get-registered-not-folded/C6.md).
        # Pinned alongside the three identity/confinement guards above for
        # the identical reason: fires on identity confinement (a resolved
        # subagent + this host's `subagent_bash_policy: deny` opt-in), which
        # outranks a machine-load deny, and must sit ahead of `offer-git-c`
        # so a `cd <dir> && <cmd>` prefix cannot bypass it via that guard's
        # rewrite short-circuit. MATCHERS pinned to ("Bash",) ONLY -- see
        # that module's own docstring "SCOPED TO `Bash`" section; do not
        # widen this one onto COMMAND_TOOL_NAMES alongside its siblings.
        GuardEntry(
            "guard-host-subagent-bash-ban",
            lambda: _check_host_subagent_bash_ban(
                payload,
                resolve_wiki_citation=lambda citation: resolve_wiki_citation(
                    citation, resolve_plugin_root_loud(payload, session_id, cwd)
                ),
            ),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_host_subagent_bash_ban),
        ),
        # guard-host-subagent-bash-spawn-shapes -- registered port of DoE's
        # folded `_run_folded_bash_guards` entry (C7, state/dispatch-briefs/
        # 2026-08-28-the-four-folded-bash-guards-get-registered-not-folded/
        # C7.md). Same cohort/CONFINEMENT_DENY posture as the sibling
        # guard-host-subagent-bash-ban above -- registered directly adjacent
        # to it, ahead of `offer-git-c`. Unlike that guard, this one is NOT
        # Bash-only -- it denies a SHAPE (fan-out spawn), not the shell
        # itself, and the fan-out harm exists identically in PowerShell; see
        # that module's own docstring "BOTH DIALECTS" section.
        #
        # COLLISION 1 (staff-eng review, findings 1/7): this guard's own
        # `check()` DECLINES (returns None) on a command whose primary
        # shape is GREP_VIA_BASH -- `inprocess-search` (registered below,
        # ADVISORY_REWRITE) already answers that family in-process at zero
        # spawn cost, so a CONFINEMENT_DENY entry here would deny toward an
        # outcome the chain already achieves for free. This is guard-level
        # logic (`_declines_for_inprocess_answer`), not a chain-order
        # dependency -- see that module's own "DECLINE PREDICATE" section.
        #
        # COLLISION 2: this guard SHADOWS `plumbing-and-loops`'s advisory
        # (registered far below, PLATFORM_CONDITIONED_DENY) for the opt-in
        # subagent cohort on HEAD_TAIL_PLUMBING/FOR_LOOP/WHILE_READ_LOOP --
        # DECIDED as advisory-subsumed-by-design, not preserved: this
        # guard's own deny message already names the tripped shape and
        # offers the identical in-process alternative. See that module's
        # own "SECOND COLLISION" section for the full reasoning.
        GuardEntry(
            "guard-host-subagent-bash-spawn-shapes",
            lambda: _check_host_subagent_bash_spawn_shapes(
                payload,
                resolve_wiki_citation=lambda citation: resolve_wiki_citation(
                    citation, resolve_plugin_root_loud(payload, session_id, cwd)
                ),
            ),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_host_subagent_bash_spawn_shapes),
        ),
        # guard-subagent-heavy-ue-launch -- port of DoE's cold script (169088ceb): a
        # dispatched agent never launches UBT/RunUAT/build-plugin/UnrealEditor; those are
        # Group EM slot legs. Same subagent cohort and CONFINEMENT_DENY posture as above.
        GuardEntry(
            "guard-subagent-heavy-ue-launch",
            lambda: _check_subagent_heavy_ue_launch(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_subagent_heavy_ue_launch),
        ),
        # This one is a hard-deny (fail_closed) and belongs on this side of every
        # rewriting guard for the same reason as the three above. It previously sat
        # further down the chain, behind `offer-git-c`. No bypass was demonstrated for
        # it — `offer-git-c` only rewrites `cd <dir> && git <sub>`, and a suite
        # invocation wears no such shape — but the safety of its
        # position depended on reasoning about which rewrites could match which command
        # shapes, and that reasoning has to be redone correctly every time a rewriting
        # guard is added. The uniform rule
        # (every hard-deny precedes every rewrite) needs no such reasoning and cannot
        # rot, so it moves here and joins the invariant's set. (`check-raw-pid-
        # liveness`, formerly its sibling in this pair, RETIRED from here in C13
        # -- see its own new ADVISORY_REWRITE registration below.)
        GuardEntry("check-test-suite-invocation", lambda: _check_test_suite_invocation(payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_test_suite_invocation)),
        # guard-heavy-command-admission -- a heavy command (typecheck, build, unscoped test
        # tier, UE, reindex) is admitted by caller identity, box free-RAM floor and
        # per-session cap, all from measured state. Directly after the DR-088 suite guard so
        # its identity, grant and mutex legs diagnose suite runs first. Hard-deny and
        # spawn-free; strict by machine_profile.GUARD_DEFAULT_LEVEL.
        GuardEntry(
            "guard-heavy-command-admission",
            lambda: _check_heavy_command_admission(payload),
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_heavy_command_admission),
        ),
        # guard-disk-fill -- a bulk write or copy whose declared or estimated output would
        # leave the target volume under disk_budget's volume floor. Fail-open, spawn-free;
        # strict but lowerable by machine_profile.GUARD_DEFAULT_LEVEL (not a floor guard).
        GuardEntry(
            "guard-disk-fill",
            lambda: _check_disk_fill(payload),
            False,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_disk_fill),
        ),
        # block-subagent-grant-acquisition -- see module docstring entry 5i.
        # guard-post-executor-verification -- main-EM-only: after the session has
        # dispatched a coordinator:executor, a second pytest run routes through
        # coordinator:test-runner. Hard-deny, spawn-free, escape = dispatch sentinel.
        GuardEntry("guard-post-executor-verification", lambda: _check_post_executor_verification(payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_post_executor_verification)),
        # guard-repo-setup-claude-home-refusal -- ported from coordinator-content-repo's
        # in-process fold (docs/plans/2026-08-28-the-four-folded-bash-
        # guards-get-registered-not-folded.md, C5). Hard-deny, NOT identity-
        # gated (fires for every caller, EM included): makes repo-setup's
        # "never target ~/.claude" precondition executable rather than
        # prose. Its predicate keys on command text naming the scaffold
        # mechanism plus a resolved target root, structurally disjoint from
        # every guard above and below it, so its position among the
        # CONFINEMENT_DENY entries is a convenience, not a behaviour
        # dependency -- registered at the tail of the hard-deny run, same
        # `offer-git-c` short-circuit ordering requirement as every entry in
        # this CONFINEMENT_DENY run.
        GuardEntry("guard-repo-setup-claude-home-refusal", lambda: _check_repo_setup_claude_home_refusal(payload), True, GuardBand.CONFINEMENT_DENY, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_repo_setup_claude_home_refusal)),
        # guard-doctrine-surface-bash-write -- ported from coordinator-content-repo's
        # in-process fold (docs/plans/2026-08-28-the-four-folded-bash-
        # guards-get-registered-not-folded.md, C4). Hard-deny, NOT identity-
        # gated (fires for every caller, EM included): closes the Bash/
        # PowerShell escape from the C7 doctrine admission gate
        # (Write|Edit|MultiEdit only) -- a shell redirect, sed -i, a
        # heredoc, or a python3 -c write reaches a governed doctrine
        # surface with that gate never firing. Band/advisory class decided
        # in-plan (CONFINEMENT_DENY / NOT_COST_ARGUED, per DR-277): a
        # doctrine-surface write is git-recoverable, but an advisory verdict
        # would leave the admission gate closable by construction on every
        # Bash dialect, which is the exact escape this guard exists to
        # close -- so a hard deny, not an advisory, is correct.
        # `governed_surfaces` is resolved HERE, per call, never memoized
        # (plan Anti-scope) -- `resolve_plugin_root_loud` then
        # `resolve_governed_authoring_surfaces` (C1-C3), both already
        # defined above in this module; the guard module itself imports
        # neither, to avoid a circular import back into this file. Its
        # predicate keys on command text mentioning a governed identifier
        # plus a write/indirection marker in the same segment, structurally
        # disjoint from every guard above and below it, so its position
        # among the CONFINEMENT_DENY entries is a convenience, not a
        # behaviour dependency -- registered at the tail of the hard-deny
        # run, same `offer-git-c` short-circuit ordering requirement as
        # every entry in this CONFINEMENT_DENY run. Closure factored out to
        # `_doctrine_surface_bash_write_entry` (defined above, next to
        # `_git_revert_full`'s own single-resolve-and-reuse closure) so
        # `plugin_root` is resolved once per call and reused for both the
        # governed-surfaces manifest AND the deny-message wiki citation
        # (`resolve_wiki_citation`, invoked only from
        # `check()`'s own deny path; also threaded into
        # `guard-host-subagent-bash-ban`/`guard-host-subagent-bash-spawn-
        # shapes` below the same way).
        GuardEntry(
            "guard-doctrine-surface-bash-write",
            _doctrine_surface_bash_write_entry,
            True,
            GuardBand.CONFINEMENT_DENY,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_doctrine_surface_bash_write),
        ),
        # Advisory (never a deny) sibling of `destructive-git-revert` above
        # (Review: staff-eng, Finding 0). Registered here -- after EVERY
        # CONFINEMENT_DENY hard-deny guard, and ahead of `offer-git-c`'s
        # allow+updatedInput rewrite further below -- so it can never
        # shadow a hard deny: it is the first non-CONFINEMENT_DENY entry in
        # the chain and `offer-git-c` still gets a chance to fire after it
        # for a command this guard does not advise on. `fail_closed=False`
        # (unlike its hard-deny sibling): a crash in the advisory leg must
        # swallow to allow, never route through the hard-deny crash path --
        # the same reasoning `bump-foreign-repo-write`'s own registration
        # comment states for its identical choice.
        # Matches its hard-deny leg's matchers (above): the two split out of
        # one guard and share `_git_revert_full`'s body, so a payload the
        # deny leg classifies must be able to reach the advisory leg too --
        # otherwise a PowerShell sweep that does not meet the deny bar
        # passes with no nudge at all.
        GuardEntry("destructive-git-revert-advisory", lambda: _git_revert_full()[1], False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        # Advisory (never a deny) sibling of `block-dev-repo-sentinel-
        # removal` above (same CONFINEMENT_DENY shadowing hazard
        # `destructive-git-revert-advisory` above fixes; see this guard's
        # own module docstring "TWO-LEG SPLIT"). Registered here -- after
        # EVERY CONFINEMENT_DENY hard-deny guard, and ahead of
        # `offer-git-c`'s allow+updatedInput rewrite further below -- so it
        # can never shadow a hard deny: an input tripping both this
        # advisory and a later hard deny (e.g. `block-approval-sentinel-
        # creation` at an earlier chain position) still returns that deny
        # first, unaffected by this entry's position.
        # Widened from ("Bash",) to COMMAND_TOOL_NAMES (C4,
        # docs/plans/2026-08-26-the-destructive-core-learns-the-shell-it-
        # guards.md, Bucket B): `check_advisory` itself is ALREADY fully
        # dialect-aware -- it resolves `dialect_from_tool_name(payload.get(
        # "tool_name"))` and declines to rule (`dialect is None`) rather than
        # assuming Bash, then calls the shared `_evaluate(cmd, dialect)`. The
        # registered leg has carried working PowerShell detection since it
        # was authored; only the chain-entry `matchers` gate here kept a
        # PowerShell payload from ever reaching it, per the master-gate note
        # in `_any_declared_matchers`. This is connecting a built dialect
        # leg to the dispatcher, not authoring new detection -- same shape as
        # `bump-outside-repo-write`'s own C4 widening above. The literal
        # tuple (not a `MATCHERS` import) stays for the reason given in the
        # comment above: the declaration on this module's dead `check()` leg
        # does not describe `check_advisory`'s own tool-name coverage.
        GuardEntry("block-dev-repo-sentinel-removal-advisory", lambda: _check_dev_repo_sentinel_removal_advisory(payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        # `stash-apply-verification-advisory` -- the ADVISORY_REWRITE sibling
        # of the two CONFINEMENT_DENY stash guards above, and deliberately
        # NOT one of them. `git stash apply` used as a data-loss CHECK is a
        # false-green generator: a clean result proves only that the
        # OVERLAPPING files match, and says nothing about content unique to
        # the stash when the stash's base is behind HEAD. Measured incident
        # 2026-08-29 -- a peer read that no-op as "no data loss" and filed
        # it, while three assertions in test_no_uncounted_spawn_on_budgeted_
        # path.py sat red at HEAD from the content it had not looked at.
        # ADVISORY per DR-277's default, argued rather than assumed: the
        # harm is a wrong CONCLUSION, not lost work (the entry survives), and
        # the command text cannot separate "verifying" from the EM's
        # legitimate "inspecting an entry I own without popping it" -- so a
        # deny would block real work to prevent a misreading. Ordering matches
        # the sentinel/worktree/stash guards above for the same `offer-git-c`
        # short-circuit reason.
        GuardEntry("stash-apply-verification-advisory", lambda: _check_stash_apply_advisory(payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_stash_destruction)),
        # Same ordering requirement as the sentinel/worktree/stash/branch
        # guards above, for the identical `offer-git-c` short-circuit
        # reason: that check rewrites `cd <dir> && git <sub>` into `git -C
        # <dir> <sub>` and returns allow+updatedInput, which short-circuits
        # the rest of the chain -- so C4's write-confinement speed bump
        # below (`bump-foreign-repo-write`) must sit ahead of it too, or a
        # bare `cd <foreign-repo> && git commit` never reaches it at all.
        # This is the defect this move fixes for `bump-foreign-repo-write`:
        # both that guard and `offer-git-c` were registered in the same
        # `GuardBand.ADVISORY_REWRITE` band, and only the first non-None
        # result in chain order wins, so `offer-git-c` answered first for
        # every un-pathspec'd `cd <dir> && git commit` and the bump C2 built
        # a destination-class message axis for was never seen -- a message
        # split nobody ever sees is not a fix.
        #
        # `bump-outside-repo-write` (C5, immediately below C4) moves here
        # too, but NOT for that same defect: its own module docstring
        # ("WRITE-SINK CLASSIFICATION") deliberately excludes git
        # subcommands from its candidate set, and `_write_bump_sink_shapes.
        # py`'s binary table has no `"git"` entry at all -- a `cd <dir> &&
        # git <sub>` shape was never in this guard's candidate scope, at
        # any chain position, so `offer-git-c` never had anything to shadow
        # for it. It moves purely for registration-shape consistency with
        # its sibling C4, both C4/C5 speed bumps sitting together ahead of
        # the git-rewrite guard they're grouped with in the plan, not
        # because of a `cd <foreign-repo> && git commit` reachability gap.
        #
        # Reordering also moves both bumps ahead of the now-deleted nudge
        # guard this comment used to name (docs/plans/2026-08-21-the-
        # advisory-band-gets-smaller-cheaper-and-honest.md C5) and
        # `block-illegal-filename` below (previously the bumps sat at the
        # TAIL of the ADVISORY_REWRITE band, after both) -- a repeated or
        # illegally-named cross-repo/outside-repo bash write now hits the
        # bump's stronger, destination-specific signal first instead of
        # those guards' more generic advisories. Judged safe: both shadowed
        # guards are non-blocking advisories and the bump's deny is the more
        # useful signal on overlap.
        #
        # Not identity-gated -- fires for every caller including the
        # main-loop EM. Unlike the CONFINEMENT_DENY guards above, these two
        # stay ADVISORY_REWRITE (see each one's own attribute-explanation
        # comment immediately below) -- band and chain-order are
        # orthogonal; a guard need not be a hard-deny for `offer-git-c`'s
        # rewrite to be capable of shadowing it, it only needs to sit after
        # it in registration order.
        #
        # C4, docs/plans/2026-08-02-write-confinement-guards.md (coordinator-content-repo
        # repo) -- the Bash-surface CROSS-REPO write-confinement speed bump.
        # THIS IS A SPEED BUMP, NOT A SECURITY BOUNDARY (see that plan's
        # "Design posture -- passable by construction"); every attribute
        # below is named explicitly rather than copied from a neighbour.
        #
        #   fail_closed=False -- the OPPOSITE of every neighbouring
        #     CONFINEMENT_DENY entry above (all `True`): this guard's whole
        #     job is an advisory nudge, never a confinement, so a crash
        #     inside it must be swallowed as "allow" via `_crash_deny`'s own
        #     `fail_closed=False` contract, never routed through the
        #     hard-deny crash path -- crashing closed here would turn a
        #     deliberately passable bump into an accidental hard wall the
        #     moment this module has a bug.
        #   band=GuardBand.ADVISORY_REWRITE, NOT CONFINEMENT_DENY -- the
        #     blanket-disarm marker (`_blanket_disarm.py`) can suppress
        #     every band EXCEPT CONFINEMENT_DENY, so registering a
        #     DELIBERATELY passable bump in the one band that switch cannot
        #     suppress would make it the single LEAST passable, least
        #     disarmable guard in this whole suite -- exactly backwards for
        #     a speed bump. Matches C7's `CLASS = 'advisory'` choice on the
        #     tool-surface guard for cross-surface consistency.
        #   advisory_value=AdvisoryValue.NOT_COST_ARGUED -- this guard's
        #     message is about which REPO a write lands in, never about
        #     Windows spawn cost, so it is neither WINDOWS_COST_ONLY nor
        #     HOST_INDEPENDENT; left at the UNCLASSIFIED default would fail
        #     `dispatch.py`'s own registry-validation test (AC-1).
        #
        # `cwd` consumption is genuinely required here, not the widened-
        # sharing this module warns against: a `git -C <dir>`/`cd <dir> &&
        # git ...`/plain-bash-write-sink target is always resolved RELATIVE
        # to wherever the command actually runs, i.e. the live payload cwd
        # -- this guard resolves that relative path itself, locally, once
        # per candidate, never caching a resolved root for reuse by another
        # guard. C2 (`_write_bump_applicability.resolve_launch_anchor`)
        # anchors applicability on the session's STABLE launch root instead
        # of this same live cwd precisely because the payload cwd moves
        # under an ordinary `cd` -- the two are answering different
        # questions ("where did this session start" vs "where does THIS
        # command's own relative-path resolution begin") and both are
        # needed.
        GuardEntry(
            name="bump-foreign-repo-write",
            fn=lambda: _check_bump_foreign_repo_write(cmd, session_id, cwd, payload),
            fail_closed=False,
            band=GuardBand.ADVISORY_REWRITE,
            advisory_value=AdvisoryValue.NOT_COST_ARGUED,
            # Widened from ("Bash",) to COMMAND_TOOL_NAMES by
            matchers=COMMAND_TOOL_NAMES,
        ),
        # C5, docs/plans/2026-08-02-write-confinement-guards.md (coordinator-content-repo
        # repo) -- the Bash-surface OUTSIDE-repo write-confinement speed
        # bump, C4's sibling: fires when a plain-bash write-sink TARGET
        # resolves under NO git root at all (C4 fires when it resolves
        # under a DIFFERENT git root -- see that guard's own module
        # docstring for the full split). THIS IS A SPEED BUMP, NOT A
        # SECURITY BOUNDARY -- every attribute below mirrors C4's own
        # registration exactly, for the identical stated reasons:
        #
        #   fail_closed=False -- a crash inside this guard must swallow to
        #     "allow", never route through the hard-deny crash path, for the
        #     same reason C4's own registration comment states.
        #   band=GuardBand.ADVISORY_REWRITE, NOT CONFINEMENT_DENY -- the
        #     blanket-disarm marker can suppress every band except
        #     CONFINEMENT_DENY; registering a deliberately passable bump
        #     there would make it the LEAST passable, least disarmable guard
        #     in the suite. Matches C7's `CLASS = 'advisory'` choice on the
        #     tool-surface guard, and C4's identical band choice, for
        #     cross-surface consistency.
        #   advisory_value=AdvisoryValue.NOT_COST_ARGUED -- this guard's
        #     message is about which git root (if any) a write lands under,
        #     never about Windows spawn cost, so it is neither
        #     WINDOWS_COST_ONLY nor HOST_INDEPENDENT; left at the
        #     UNCLASSIFIED default would fail `dispatch.py`'s own
        #     registry-validation test (AC19).
        #
        # `cwd` consumption is genuinely required here for the identical
        # reason C4's own registration comment states: a plain-bash-write-
        # sink target is always resolved RELATIVE to wherever the command
        # actually runs (the live payload cwd), not the session's stable
        # launch anchor C2 uses for applicability.
        GuardEntry(
            name="bump-outside-repo-write",
            fn=lambda: _check_bump_outside_repo_write(cmd, session_id, cwd, payload),
            fail_closed=False,
            band=GuardBand.ADVISORY_REWRITE,
            advisory_value=AdvisoryValue.NOT_COST_ARGUED,
            # Widened from ("Bash",) to COMMAND_TOOL_NAMES by
            # docs/plans/2026-08-07-liveness-seam-validates-its-repo-root.md
            # C4 (2026-08-07): this module already carried a complete
            # `_check_bump_outside_repo_write_powershell` leg behind a
            # `Dialect.POWERSHELL` gate that could never fire while this
            # entry stayed pinned to ("Bash",) -- the dispatcher's C1 master
            # gate rejected any PowerShell payload before the chain ran, so
            # the leg had been dead since it shipped. C4 does not author
            # detection, only connects the built PowerShell leg to the
            # dispatcher. `bump-foreign-repo-write` immediately above is
            # deliberately NOT widened here -- it has no PowerShell leg yet;
            # that is C5's job.
            matchers=COMMAND_TOOL_NAMES,
        ),
        # Soft: one of two checks that receive `cwd` (F0-adjacent note
        # above; the other is `reap-stale-git-lock` immediately below).
        # Ungated chain member (C1 audit finding): guard_offer_git_c.py
        # declares no MATCHERS and carries no tool_name gate of its own.
        # Bash-only is correct by construction, not unconverted -- reason:
        # docs/reference/guard-tool-name-membership.md §8.
        # invariant: these two stay ahead of offer-git-c (its allow+updatedInput rewrite would shadow
        # their deny) and fail_closed=False (DR-402: a crash allows).
        GuardEntry("block-em-post-fire-product-write", lambda: _check_em_post_fire_shell_write(cmd, session_id, cwd, payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=("Bash",)),
        GuardEntry("xs-lane-shell-write", lambda: _xs_lane_shell_write_surface(cmd, session_id, cwd, payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=("Bash",)),
        GuardEntry("offer-git-c", lambda: _check_offer_git_c(cmd, session_id, cwd), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=("Bash",)),
        # Self-heal leg of the fleet-wide `.git/index.lock` contention
        # campaign: a stat-gated (zero-subprocess in the common no-lock case)
        # pre-op check that reaps an ORPHANED `.git/index.lock` ahead of a raw
        # lock-taking git invocation (add/commit/status/diff/mv/stash),
        # reusing `ops.reap_stale_locks`' own age-and-stability gate
        # untouched -- see guard_reap_stale_git_lock.py's own module
        # docstring. Always returns None (side-effect-only guard, never a
        # rewrite/deny).
        #
        # INVARIANT: a side-effect-only guard (always returns None) must be
        # registered ahead of any rewriting guard in this first-wins chain
        # (see dispatch.py:~1315's `return out` on first non-None envelope).
        # A rewrite envelope returned by a guard downstream in registration
        # order never runs -- placing a side-effect-only guard after one
        # starves it by construction. `git-no-optional-locks` returns a
        # rewrite envelope for `git status`/bare `git diff`, so
        # `reap-stale-git-lock` must precede it here.
        #
        # Widened from ("Bash",) to COMMAND_TOOL_NAMES (C4, docs/plans/
        # 2026-08-26-the-destructive-core-learns-the-shell-it-guards.md,
        # Bucket B): `_find_lock_taking_git_invocation` splits `cmd` into
        # segments and matches each on the literal substring `"git"` plus a
        # resolved subcommand -- a `git`-shaped invocation is spelled
        # identically under PowerShell (`git add`/`git commit`/... take no
        # dialect-specific form), so this is a foreign-binary-argv case per
        # C1's audit rule: correct without a `_dialect` reference. No
        # detection change; only the chain-entry gate moves.
        GuardEntry("background-publish", lambda: _check_background_publish(payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_background_publish)),
        GuardEntry("background-suite-mutex", lambda: _check_background_suite_mutex(payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_background_suite_mutex)),
        GuardEntry("reap-stale-git-lock", lambda: _check_reap_stale_git_lock(cmd, cwd, session_id), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        # Widened from ("Bash",) to COMMAND_TOOL_NAMES (C4, same plan/Bucket
        GuardEntry("git-no-optional-locks", lambda: _check_git_no_optional_locks(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("rewrite-repo-root-search", lambda: _check_rewrite_repo_root_search(payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_rewrite_repo_root_search)),
        # Widened from ("Bash",) to COMMAND_TOOL_NAMES (C4, same plan/Bucket
        GuardEntry("validate-commit", lambda: _dc.check_validate_commit(cmd, session_id, cwd, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("inprocess-search", lambda: _check_inprocess_search(payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_inprocess_search)),
        GuardEntry("block-illegal-filename", lambda: _check_illegal_filename(payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_illegal_filename)),
        # 5b. check-test-suite-invocation -- no legacy bash predecessor (new
        # 2026-07-23, DoE DR-088 layers 1/2/6). Positioned at the TAIL of the
        # hard-deny cohort-1 run rather than interleaved: it has no parity
        # ordering to preserve, and every guard above it protects git history
        # or an identity confinement, which outrank a machine-load deny when
        # two would fire on the same command.
        # 5c. check-raw-pid-liveness -- no legacy bash predecessor (new
        # 2026-07-27, DoE C14/RAW-PID-LIVENESS-GUARD). Not identity-gated
        # (fires on every caller, EM included -- see its module docstring);
        # has no parity ordering to preserve, so it sits at the very tail.
        # BX-16 (DoE docs/plans/2026-07-29-windows-viability-stop-the-spawn-
        # storms.md) -- generalises offer-git-c's rewrite seam from
        # cd-over-git to bash-over-op. Registered at the very TAIL,
        # deliberately after every hard-deny above (including the two
        # (check-test-suite-invocation, check-raw-pid-liveness) that
        # themselves sit after offer-git-c and so already carry the same
        # "must not be preceded by anything that can short-circuit the
        # chain" requirement -- appending here rather than interleaving
        # near offer-git-c cannot introduce a NEW bypass of any existing
        # hard-deny, regardless of what row later fixes that ordering).
        # None of these five ever deny (see their shared module comment) --
        # they only offer an auto-rewrite or an advisory, so their own
        # position relative to EACH OTHER carries no confinement risk.
        # `inprocess-search` (formerly registered here) moved up -- see
        # that entry's own comment above for why.
        # Bash-only is correct by construction, not unconverted -- reason:
        # docs/reference/guard-tool-name-membership.md §8.
        GuardEntry("find-exec-rewrite", lambda: _dc.check_find_exec_rewrite(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.WINDOWS_COST_ONLY, matchers=("Bash",)),
        GuardEntry("grep-via-bash-rewrite", lambda: _dc.check_grep_via_bash_rewrite(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=("Bash",)),
        GuardEntry("sed-range-read-advise", lambda: _dc.check_sed_range_read_advise(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=("Bash",)),
        GuardEntry("cat-heredoc-write-advise", lambda: _dc.check_cat_heredoc_write_advise(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=("Bash",)),
        GuardEntry("heredoc-repo-write-advise", lambda: _dc.check_heredoc_repo_write_advise(cmd, session_id, payload, cwd), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=("Bash",)),
        # Bash-only: PowerShell's `&` is the call operator, not job control
        # (docs/reference/guard-tool-name-membership.md §8).
        GuardEntry("trailing-background-ampersand", lambda: _check_trailing_background_ampersand(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=("Bash",)),
        GuardEntry("move-from-inside-cwd", lambda: _check_move_from_inside_cwd(cmd, session_id, payload=payload, cwd=cwd), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.WINDOWS_COST_ONLY, matchers=COMMAND_TOOL_NAMES),
        GuardEntry("git-commit-safe-commit-advise", lambda: _dc.check_git_commit_safe_commit_advise(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=("Bash", "PowerShell")),
        # BX-7/BX-8's missing rewrite targets, closing the two-shape gap this
        # dispatch was sent to close (DoE docs/plans/2026-07-29-windows-
        # viability-stop-the-spawn-storms.md, row BX-16): MULTI_PROBE_BANNER
        # (40.1% of forks) and HEAD_TAIL_PLUMBING (25%) had no rewrite target
        # in this section until now. Registered at the tail, after every
        # existing BX-16 entry above, for the identical reason those five are
        # tail-registered: neither ever denies (see this section's module
        # comment in dispatch_checks.py), so position relative to the other
        # rewrite/advisory-only checks carries no confinement risk, and both
        # still sit after every hard-deny above per the chain's own ordering
        # invariant (test_hard_denies_precede_rewrites.py).
        # Bash-only is correct by construction, not unconverted -- per-leg
        # reason (distinct from its dual-declaring sibling `multiprobe-
        # banner`): docs/reference/guard-tool-name-membership.md §8a.
        GuardEntry("multiprobe-banner-rewrite", lambda: _dc.check_multiprobe_banner_rewrite(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=("Bash",)),
        # guard_head_tail_rewrite.py declares no module MATCHERS but reads
        # dialect via `check_head_tail_plumbing_rewrite`'s own docstring
        # (AC16 CALLEE-GRAPH AUDIT, C6 pln-the-shape-classifier-reaches-
        # a-e743e5), which named this exact registration's literal
        # `("Bash",)` as out of that chunk's write scope. Built-but-not-
        # wired (Bucket D, state/audits/2026-08-26-guard-detection-
        # language-dependence-recensus.md Finding 4); C9 closes the
        # deferral by widening to the declared universe AND passing
        # `dialect=` explicitly -- unlike `bump-outside-repo-write`'s own
        # callee, this function does not derive dialect from `payload`
        # internally; its `dialect is Dialect.POWERSHELL` gate only fires
        # on an explicit caller-supplied `dialect=`, per this function's
        # own AC16 docstring.
        GuardEntry("head-tail-plumbing-rewrite", lambda: _check_head_tail_plumbing_rewrite(cmd, session_id, dialect=_dialect_from_tool_name(payload.get("tool_name") if isinstance(payload, dict) else None), payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.WINDOWS_COST_ONLY, matchers=COMMAND_TOOL_NAMES),
        # Registered in the rewrite band for the same reason as the entries
        # above it (its rewrite is provably params-identical -- see that
        # module's rung-A argument), with one difference worth naming: unlike
        # the five BX-16 entries, this one CAN deny, on the multi-line command
        # it cannot splice a heredoc into. That deny is not a confinement
        # boundary and so is deliberately absent from
        # test_hard_denies_precede_rewrites.py's CONFINEMENT_HARD_DENIES --
        # it protects a payload's integrity, not an identity gate, and there
        # is no reshape-around-a-rewrite evasion to close (the only guard that
        # rewrites this command shape is this one).
        #
        # Chain-position note: because the guard chain returns on the first
        # non-None result, any command this guard rewrites OR denies shadows
        # the PLATFORM_CONDITIONED_DENY band below (`grep-via-bash-guard`,
        # `multiprobe-banner`, `plumbing-and-loops`) -- those three never see
        # a `coordinator_core.invoke` call this guard has already handled.
        # This is safe only because the target shapes don't overlap (invoke
        # calls don't look like `grep -r`, the multiprobe banner shape, or
        # `find | head`); it is an assumption, not an asserted invariant, and
        # any future guard added ahead of the tail band should re-check it.
        # Ungated chain member (C1 audit finding): guard_offer_invoke_params_
        # stdin.py declares no MATCHERS and carries no tool_name gate of its
        # own.
        # Bash-only is correct by construction, not unconverted -- reason:
        # docs/reference/guard-tool-name-membership.md §8.
        GuardEntry("offer-invoke-params-stdin", lambda: _check_offer_invoke_params_stdin(cmd, session_id), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.NOT_COST_ARGUED, matchers=tuple(_matchers_offer_invoke_params_stdin)),
        # `grep-via-bash-guard` moved from PLATFORM_CONDITIONED_DENY to
        # ADVISORY_REWRITE (H11(a), 2026-07-30, docs/plans/2026-07-30-os-
        # aware-guard-advisory-defaults.md) -- its own substitutable/deny
        # branch (`_platform_verdict_for_shape`) was removed the same day
        # because it produced 0 denies on either platform across the full
        # corpus, provably unreachable. What remains (`_composed_advisory`)
        # never denied on any host to begin with, so this guard has no deny
        # vocabulary left -- band and `fail_closed` are deliberately
        # orthogonal (see `GuardBand`'s own docstring above), so BOTH are
        # changed explicitly in this one edit: band to ADVISORY_REWRITE, and
        # `fail_closed` to `False` (was `True`) so a crash inside this
        # now-purely-advisory guard degrades to allow via `_crash_deny`'s
        # own `fail_closed=False` contract, rather than denying a
        # machine-wide 30.8%-of-Bash-traffic shape for a crash in a guard
        # that can no longer deny on its own verdict.
        #
        # PHYSICALLY RELOCATED here (was at the tail, alongside
        # multiprobe-banner/plumbing-and-loops) -- the band model's own
        # contiguity invariant (`test_bands_are_contiguous_and_in_fixed_
        # sequence`) requires every ADVISORY_REWRITE entry to sit together,
        # ahead of the PLATFORM_CONDITIONED_DENY band; a band-label change
        # with no matching move would put this entry's rank BEHIND the two
        # still-PLATFORM_CONDITIONED_DENY guards below, breaking that
        # invariant. Chain position still does not affect this guard's own
        # correctness (`check()` re-derives substitutability internally and
        # self-suppresses for anything `grep-via-bash-rewrite` already
        # claims, regardless of relative registration order), so the move is
        # purely to satisfy band contiguity, not a behavioural requirement.
        #
        # `advisory_value` ALSO reclassified, WINDOWS_COST_ONLY ->
        # HOST_INDEPENDENT (H11 dispatch, 2026-07-30 -- not itself named by
        # the plan row, found while confirming AC-4). Left at
        # WINDOWS_COST_ONLY, H4's own suppression default would SILENCE
        # this guard on non-Windows -- exactly the host its own surviving
        # message is about (`_composed_advisory`'s GNU-only-construct leg
        # names "behavior can diverge on BSD grep (macOS)" -- a BSD-vs-GNU
        # divergence has nothing to do with Windows spawn cost). Verified
        # empirically: at WINDOWS_COST_ONLY the guard fired on Windows and
        # was silently suppressed on macOS for the one command class its
        # message is written for. The guard's OTHER remaining leg (the
        # partial-pipe fork-reduction advisory) is the same fork-reduction
        # argument its sibling `grep-via-bash-rewrite` already carries as
        # HOST_INDEPENDENT (line above, in this same band) -- matching that
        # precedent rather than inventing a third value for a guard that is
        # now, in substance, this guard's own narrower cousin.
        GuardEntry("grep-via-bash-guard", lambda: _check_grep_via_bash(payload, host_is_windows=host_is_windows), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_grep_via_bash)),
        # cross-repo/inbox/ dispatch, "Guard powershell-via-bash mangling"
        # (2026-08-08): registered adjacent to `grep-via-bash-guard` above --
        # same theme (an advisory naming a Bash-spawn hazard, never a deny),
        # same band-contiguity requirement (ADVISORY_REWRITE, ahead of the
        # two PLATFORM_CONDITIONED_DENY guards below). Never denies (module
        # docstring "Never denies"), so `fail_closed=False` -- a crash here
        # degrades to allow/no-context, matching every other pure-advisory
        # entry in this band.
        # Bash-only is correct by construction, not unconverted -- its whole
        # subject is PowerShell invoked FROM bash, so widening to the
        # PowerShell tool matches nothing it exists to catch. Reason:
        # docs/reference/guard-tool-name-membership.md §8.
        GuardEntry("powershell-via-bash-guard", lambda: _check_powershell_via_bash(payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_powershell_via_bash)),
        # check-raw-pid-liveness returns a deny that the policy point levels;
        # it is no confinement, so it sits at the band tail, behind the rewrites.
        GuardEntry(
            "check-raw-pid-liveness",
            lambda: _check_raw_pid_liveness(payload),
            False,
            GuardBand.ADVISORY_REWRITE,
            AdvisoryValue.NOT_COST_ARGUED,
            matchers=tuple(_matchers_raw_pid_liveness),
        ),
        # Rewrite/deny on headless `claude -p` without --plugin-dir; tail of the
        # advisory band, after every hard block.
        GuardEntry("headless-claude-plugin-dir", lambda: _check_headless_claude_plugin_dir(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_headless_claude_plugin_dir)),
        # Advisory-only: piped pytest whose exit code is the filter's.
        GuardEntry("piped-pytest-exit-advisory", lambda: _check_piped_pytest_exit(cmd, session_id, payload=payload), False, GuardBand.ADVISORY_REWRITE, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_piped_pytest_exit)),
        # BX-7/BX-8's own platform-conditioned advisory policy
        # (`guard_multiprobe_banner.py` / `guard_plumbing_and_loops.py`) --
        # deliberately registered at the very TAIL, AFTER every rewrite/
        # advise entry above (including `offer-git-c` and, as of H11,
        # `grep-via-bash-guard` right above this comment -- ADVISORY_REWRITE
        # now, no longer part of this cohort, but still registered adjacent
        # to it for the same reason: after every rewrite, before nothing
        # else matters ordering-wise).
        #
        # Each of these two is CLASS="hard-deny"/`fail_closed=True` (a crash
        # inside either still fails closed), but NEITHER GUARD CAN ITSELF
        # PRODUCE A DENY VERDICT ANY MORE: each guard's
        # own platform-conditioned deny branch gated on
        # `_seam_confirmed_rewrite` against the SAME seam an
        # earlier-registered `ADVISORY_REWRITE` chain entry (e.g.
        # `multiprobe-banner-rewrite`) already consumes and returns on
        # first, so that gate could never open through the real dispatcher
        # -- the deny branch was retired as dead code, not narrowed. Both
        # guards still fire, and still call
        # `_platform_verdict.platform_verdict_for_shape`, but now always
        # render its advisory template (see each guard's own `check()`
        # docstring). `fail_closed=True` and `PLATFORM_CONDITIONED_DENY`
        # membership are unchanged by this -- `band` is verdict-vocabulary
        # classification, not a promise every member currently uses every
        # verdict in that vocabulary (see `GuardBand`'s own docstring:
        # `fail_closed` and `band` are explicitly orthogonal fields).
        #
        # Tail placement itself is UNCHANGED and still load-bearing: placed
        # BEFORE the rewrites, on macOS the guard's own shape would stop
        # being auto-rewritten into the cheaper equivalent and become an
        # ignorable advisory instead -- the fix this guard exists to
        # encourage would never apply. Placed AFTER (here), every
        # shape/platform combination correctly auto-rewrites first, and
        # each guard's own advisory still fires when the rewrite's own
        # `COORDINATOR_ALLOW_*` override has disabled it (or the seam
        # offers no confirmed outlet for this exact command -- see
        # `guard_plumbing_and_loops._seam_confirmed_rewrite`); that
        # override/no-outlet case is each guard's actual value, and it only
        # works correctly at the tail. An integration review once
        # recommended moving these two ahead of the rewrites (this rationale
        # applied identically to `grep-via-bash-guard` before H11 narrowed
        # its own deny branch away entirely -- see that guard's own
        # registration comment above); that was tested empirically and
        # REVERTED for the reason just given.
        #
        # Deliberately NOT added to `CONFINEMENT_HARD_DENIES` in
        # `test_hard_denies_precede_rewrites.py`: that invariant exists to
        # stop a caller EVADING a security boundary (identity gates,
        # git-history protection, the subagent-commit ban) by reshaping a
        # command around a rewrite. These two are machine-load guards with
        # no adversarial-evasion shape -- none of their target shapes are
        # reachable via the `cd <dir> && git ...` mechanism that invariant
        # closes -- so forcing them into that set would require the exact
        # ordering that causes the regression described above.
        GuardEntry("multiprobe-banner", lambda: _check_multiprobe_banner(payload, host_is_windows=host_is_windows), True, GuardBand.PLATFORM_CONDITIONED_DENY, AdvisoryValue.HOST_INDEPENDENT, matchers=tuple(_matchers_multiprobe_banner)),
        GuardEntry("plumbing-and-loops", lambda: _check_plumbing_and_loops(payload, host_is_windows=host_is_windows), True, GuardBand.PLATFORM_CONDITIONED_DENY, AdvisoryValue.WINDOWS_COST_ONLY, matchers=tuple(_matchers_plumbing_and_loops)),
    ]
    return guard_chain


def main() -> int:
    """Standalone entry point (mirrors the bash dispatcher direct-invocation
    path): read stdin ONCE, evaluate, print the envelope JSON on non-None,
    always exit 0 (ALLOW/DENY is conveyed via stdout, never exit code).

    Wraps the evaluate call in `cli_entry.recording_declared_writes` (D4,
    docs/plans/2026-09-11-state-writers-claim-through-one-seam.md § C6) so a
    to-fix guard's seam-routed write (e.g. `block_subagent_destructive_
    action._log_fail_open`) lands a claim instead of running with no
    collection open -- wrapped ONCE at this entry, never per guard site.
    The recorder import is deferred inside this function so a Bash tool
    call that hits zero to-fix guards still pays no import cost beyond
    this module's own; `cli_entry`'s own imports were confirmed at
    authoring time to add no measurable `-X importtime` delta over this
    dispatcher's existing baseline."""
    from coordinator_core.cli_entry import recording_declared_writes  # noqa: PLC0415 -- deferred, see docstring

    raw = sys.stdin.read()
    with recording_declared_writes():
        out = evaluate_payload_json(raw)
    if out is not None:
        sys.stdout.write(json.dumps(out))
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
