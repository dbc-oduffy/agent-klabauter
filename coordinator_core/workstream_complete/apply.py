"""
coordinator_core.workstream_complete.apply — the `workstream-complete`
computed-skill engine's MUTATING half, standalone-conformant per
Coordinator-content-repo `coordinator/docs/wiki/computed-skills.md` § The compute/apply
split and § What bounds a mutating apply half. Mirrors
`coordinator_core.workday_complete.apply` and
`coordinator_core.workweek_complete.apply`'s shape (Lineage 2, D-1 of the
spec-backlinked plan) — see those modules for the shared design rationale
(closed dispatch, halt contract, in-process invocation); this module's own
deviations from them are named below.

Purpose: recomputes `workstream_complete.brief()` in-process (never trusts
a caller-supplied decision object), applies the HALT CONTRACT (per-
directive, disposition-value-aware — see `_execute_directives` below), and
executes every execution-ready `directives[]` entry through a CLOSED,
literal dispatch table naming every `CONSUMES_MANIFEST` member (C3).
Deliberately does NOT build or depend on `coordinator_core.contract.
apply_base` (the D1 shared mutating-apply runner) — see Negative-spec.

Best-effort directives (docs/plans/2026-08-08-a-best-effort-directive-
cannot-fail-a-ce.md, chunk C1): a directive carrying `best_effort: True`
(absent key means `False` — every pre-existing directive keeps today's
behaviour) that dispatches and exits non-zero lands in `report["degraded"]`
instead of `report["failed"]` — recorded, never silent, but never able to
move the exit code off `SUCCESS` the way a `failed` entry does. The
captured stderr (when the CLI produced any) is folded into the `error`
string on BOTH the `failed` and `degraded` paths, after the existing
`"<cli> exited <n> (args=[...])"` prefix — the field an operator actually
reads back previously named only the args, which is why every one of the
three cross-repo reporters this plan cites suspected the argument instead
of the real cause.

Plugin-local route (docs/plans/2026-09-07-directive-resolution-reaches-a-
plugin-local-cli.md, T2): a `_PLUGIN_LOCAL_CLIS` member resolves its script
under the SECOND, DoE-anchored root (`cli_dispatch.
resolve_plugin_cli_script_root`), never this module's own engine root —
see `docs/reference/plugin-local-cli-dispatch.md` for the full route and
`cli_dispatch.py`'s own module docstring for the two-root model this
module composes rather than re-derives.

Contract (frozen, reviewed): coordinator-content-repo coordinator/docs/wiki/computed-skills.md
Spec backlink: docs/plans/2026-07-26-workstream-complete-computed-frontage.md, chunk C4
Spec backlink (no-commit row guard): coordinator-content-repo docs/plans/2026-07-29-pm-approved-
provenance-write-time-closure-gate.md, chunk C13

Deviation from the workday/workweek exemplars (both noted, both forced by
`workstream_complete`'s own landed shape, not authored fresh here):

    1. `workstream_complete.brief()` does not return a `(exit_code,
       envelope)` tuple the way `workday_complete.brief`/`workweek_complete.
       brief` do — it returns the envelope `Mapping` directly and raises
       `TransportFailure` on a repo-root/bin-module resolution failure
       (`__init__.py:683-692`). `apply()` below adapts to that shape by
       catching `TransportFailure` itself rather than checking a returned
       code, everything downstream (directive extraction, the halt
       contract) is unchanged.
    2. The C4 plan body's own text says to pin and assert-equal a 4-member
       CLI tuple (`wsc-coverage-gate-runner.py`,
       `check-workstream-complete-deletion-blocks.py`, `archive-session-scope.py`,
       `wsc-tail.py`) against `CONSUMES_MANIFEST`. That text predates C3
       landing the full 7-submodule wiring (C2a-C2i): C3's actual
       `CONSUMES_MANIFEST` carries 20 members, and
       `test_workstream_complete_contract.py`'s phantom-verb guard
       (`test_no_directive_names_a_cli_outside_the_manifest`) already
       enforces that every directive's `cli` is a `CONSUMES_MANIFEST`
       member — a hand-typed 4-tuple asserted equal to a 20-member manifest
       would fail on import against current disk-truth, not protect
       anything. This module instead dispatches over the FULL
       `CONSUMES_MANIFEST` (mirroring `workday_complete.apply`/
       `workweek_complete.apply`'s own `{name: path for name in
       CONSUMES_MANIFEST}` construction) so `apply()` can execute every
       directive `brief()` is capable of emitting, not only the four
       "legacy" Convert #2 ones. The four names above remain individually
       correct and are still `CONSUMES_MANIFEST` members; they are simply
       not the whole manifest any more. Flagged to the EM for plan-text
       reconciliation — this is a disk-truth-over-stale-plan-text call, not
       a silent scope cut.
    3. `directives_completion.build_reconcile_completion_commits_directive`
       — REMOVED (completion.reconcile_commits kill, 2026-08-23): its CLI,
       `coordinator/bin/reconcile-completion-commits.py`, is deleted, and
       `directives_completion.py` no longer builds `d-reconcile-completion-
       commits`. What follows is retained as history, since the general
       `{<producer-id>.entry_path}`/`.landed`/`.argv` arg-token mechanism it
       motivated remains live infrastructure (`_resolve_arg_tokens` below),
       now unused pending a fresh consumer. This directive used to emit a
       LITERAL, unresolved inter-directive token in its args
       (`RECONCILE_ENTRY_PATH_TOKEN`, `"{d-complete-entry.entry_path}"`) in
       place of the real completion-entry path, which `d-complete-entry`
       (its `depends_on` producer) only knew at RUN time (that CLI's own
       idempotency guard, LoE computation, and today's-date filename
       derivation all happen in-process — see `directives_completion.py`'s
       module docstring, Design note 3). `workday_complete.apply`/
       `workweek_complete.apply` already solve the general "thread a
       producer's runtime output into a later directive" problem via
       `stdin_from` (pipe a producer's captured stdout into a consumer's
       stdin) — but `reconcile-completion-commits.py` took its entry-path
       as a POSITIONAL ARGUMENT, not stdin content, so `stdin_from` could
       not express that directive's need. This module extended the
       family's own idiom rather than inventing a new templating language:
       `_invoke_cli_main` captures stdout exactly as the stdin_from family
       already does (mirrors `workday_complete.apply._invoke_cli_main`'s
       `stdout_buf` capture), and `_resolve_arg_tokens` (below) substitutes
       a `{<producer-id>.entry_path}` token in a directive's `args` with
       the FIRST LINE of that producer's captured stdout — matching
       `coordinator-complete-entry.py`'s own single-line `print(entry_path)`
       contract (`coordinator_core/ops/coordinator_complete_entry.py:726`).
       An unresolvable token (producer never landed this pass, landed with
       no stdout, or any `{...}` token this function doesn't recognize
       survives substitution) still fails the directive loud into
       `report["failed"]` — see `_resolve_arg_tokens` — it is NEVER
       dispatched with the literal token string as a live argument.

       Defect C fix (same plan, chunk C1): an `already_satisfied` directive
       is registered in `stdout_by_id` with `""` (empty string) the moment
       `_execute_directives` appends it to `landed`, rather than being
       skipped entirely. A `{<id>.landed}` token naming such a producer now
       resolves (it substitutes the empty string, same as any other landed
       producer's ordering-only use) instead of failing with "did not land
       before this directive this pass" — a false statement about a
       directive that IS in `landed`. A `{<id>.entry_path}` token naming the
       same producer still fails, correctly: the empty-stdout guard in
       `_resolve_arg_tokens` fires on the registered `""`, producing the
       honest "landed but captured no stdout to resolve its {entry_path}
       token from" rather than the dishonest "did not land" message.
    4. `directives_commit_tail.build_release_plan_claim_directive`/
       `build_emit_cadence_directive` — both REMOVED (ceremony.wsc_tail
       kill, 2026-08-23) — used to set `depends_on="d-run-wsc-tail"` —
       a sibling-directive id, which `_directive_gate_open` deliberately
       does not gate on (see that function's docstring: gating a
       directive-id dependency there would route a failed producer into
       `HALTED_AT_JUDGMENT`, a state no disposition can ever clear).
       Neither directive's CLI needed a VALUE from `d-run-wsc-tail`'s
       output, so the `.entry_path` token shape didn't fit — but each
       still needed to refuse to dispatch when the commit-tail producer
       never landed this pass (blocked at a judgment point, or failed).
       `_resolve_arg_tokens`'s `.landed` field (below) covered exactly this
       case, and remains live infrastructure for a future producer/consumer
       pair with the same need: an ordering-only token that substitutes to
       the empty string once its producer is confirmed landed, otherwise
       fails the directive loud the same way `.entry_path` does.

No-commit row guard (coordinator-content-repo docs/plans/2026-07-29-pm-approved-
provenance-write-time-closure-gate.md, chunk C13): before dispatching any
directive, `apply()` checks whether the governing plan carries a
commit-required task-spine row (disposition `open`/`coded`) that this
session's commit-coverage oracle (`close_out_and_stamp._determine_shipped`,
reused verbatim, never re-derived) found no covering commit for. Verified
against the running code before this chunk landed: NO such guard existed
anywhere in this module or `judgments.py` — every prior `commit`-adjacent
gate here (`jp-commit-subject-missing`, `jp-completion-entry-scaffold`)
concerns THIS session's own commit, never a plan-spine row's. A no-commit
row must resolve to one of five named exits (`shipped`/`spun-off`/
`backlogged`/`wont-do`/`carried-forward`, `judgments.
build_no_commit_row_disposition_judgment_point` — per the five-exit ruling,
cross-repo/inbox/2026-08-05-coordinator-content-repo-em-plan-tasks-five-exits-ruling.md)
— "deferred, ignore the guard" is deliberately not a sixth option. This
check gates the WHOLE apply, not one directive's `depends_on`: unlike
every judgment point
`brief()` itself emits (which gate individual directives via the halt
contract below), this judgment is computed independently, in `apply()`
itself rather than in `__init__.py`'s `brief()`/`_build_preserved_
judgment_points` — this chunk's own file scope is `apply.py`+`judgments.py`
only, so governing-plan resolution is recomputed here via the same
`directives_lessons_plan.resolve_governing_plan_with_source` call `brief()`
itself makes (not a second implementation), narrowed to the
decisions-slug/decisions-path/fixed-fallback legs (the chain-terminal
consumed-handoff `governing_plan:` frontmatter leg lives behind
`__init__.py`'s own session-shape gate machinery, out of this chunk's
scope — see `_no_commit_row_judgment`'s own docstring for the exact
narrowing and why "resolve to None, check nothing" is the safe direction
there). Anti-scope, restated from the governing plan: this is NOT a hard
block on finishing a workstream with rows genuinely `open` and carried
forward (AC22) — only the SILENT sixth exit (an unclassified no-commit
row) halts.

HALT CONTRACT: identical to `workday_complete.apply`/`workweek_complete.
apply` — composed, not re-derived, from `coordinator_core.ceremony_common.
apply_halt` (C2g/C2h): `_directive_gate_open`, `UnrecognizedDirective`, and
the shared `build_ceremony_halt_exit_codes` ladder. A directive `d` gated
on judgment_point `j` fires iff `decisions[j_id]["disposition"]` names a
disposition whose OWN `resolves` list includes `d["id"]` — never merely
"some disposition was picked." A directive whose `depends_on` is `None`
always fires.

Security-load-bearing (mirrors the two exemplars' own shape): the
executable universe this module can reach is a CLOSED CONSTRUCTION.
`directives[].cli` resolves through `_CLI_DISPATCH` — a literal, hardcoded
`dict[str, Path]` naming exactly `CONSUMES_MANIFEST` — never `getattr`,
never `importlib.import_module` on a brief-derived string, never a
subprocess/shell invocation built from `directives[].args`. Every named
script is loaded ONCE, by a fixed literal path resolved from THIS module's
own location (`Path(__file__)`), and invoked IN-PROCESS via its own
`main(argv)`/`main()` entrypoint — never spawned as a child process. An
unrecognized `cli` raises before that directive dispatches (the other
ready directives this pass are unaffected — see `_execute_directives`).

Negative-spec:
    - Do NOT add a dispatch entry resolved via `getattr`/`importlib.
      import_module`/any brief-derived string — every `_CLI_DISPATCH` key
      is a literal `CONSUMES_MANIFEST` member, and every value is a fixed
      `Path(__file__)`-relative script path.
    - Do NOT call `subprocess.run`/`Popen`/`os.system` anywhere in this
      module — every consumes-manifest CLI is loaded and invoked in-process
      via `importlib.util.spec_from_file_location` + its own `main`
      entrypoint, never spawned.
    - Do NOT import or compose `coordinator_core.contract.apply_base`'s
      directive-execution engine (`execute_directives`/`resolve_cli`/
      `resolve_op`) — that module (D1) is a separate baton's anti-scope
      surface (plan § Anti-scope); this module's directive-execution
      engine, closed dispatch, and halt-contract composition are
      authored/assembled locally instead (this module composes the trio
      from `ceremony_common.apply_halt` — see module docstring above — it
      does not hand-copy a third instance of it, and it does not reach for
      `apply_base`'s execution engine). The ONE named exception (C7,
      `docs/plans/2026-08-19-directives-name-an-op-not-a-cli.md`) is
      `apply_base.assert_dispatchable` — the single shared admission check
      against `authz.dispatchable.ASSEMBLER_DISPATCHABLE`, called from
      `_resolve_cli` below so the membership check is never hand-copied
      into three private bodies. It does not resolve, dispatch, or execute
      anything; it only raises.
    - Do NOT auto-resolve a `judgment_points[]` entry — a directive only
      ever fires off an EXPLICIT `decisions[jp_id]["disposition"]` whose
      OWN `resolves` list names it; an unresolved (or non-terminally-
      resolved) judgment point blocks every directive naming it in
      `depends_on`, never auto-fires one.
    - Do NOT treat `recommendation` on a judgment point as a control-flow
      input anywhere in `_execute_directives` — it is offer-only, per the
      shipped `build_judgment_point` contract's own docstring.
    - Do NOT hand-copy `_directive_gate_open`/`_disposition_resolves_
      directive`/the exit-code ladder locally — compose them from
      `coordinator_core.ceremony_common.apply_halt` (this is the exact
      duplication that module's own extraction context paragraph exists to
      prevent; see that module's docstring).
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence, Union

from coordinator_core.ceremony_common.apply_halt import (
    UnrecognizedDirective,
    _directive_gate_open,
    _disposition_resolves_directive,
    _normalize_depends_on,
    assert_disjoint_dependency_namespaces,
    budget_advisory_mid_directive,
    budget_check_post_mutation,
    budget_check_pre_mutation,
    build_ceremony_halt_exit_codes,
    exit_code_label,
)
from coordinator_core.ceremony_common.json_payload_flag import (
    detect_conflicting_payload_channels,
    resolve_json_payload_flag,
)
from coordinator_core.ceremony_common.cli_dispatch import (
    resolve_cli_script_root,
    resolve_plugin_cli_script_root,
    UNRESOLVED_PLUGIN_CLI_ROOT,
    invoke_cli_main as _shared_invoke_cli_main,
    load_cli_module as _shared_load_cli_module,
)
from coordinator_core.ceremony_common.cli_rejection import (
    CliExitClass,
    describe_exit_class,
)
from coordinator_core.execute_plan_assemble.close_out_and_stamp import _determine_shipped
from coordinator_core.git.commit import CommitRefused, _index_key
from coordinator_core.repo_identity_gate import compute_repo_identity_gate  # C2: foreign-repo gate
from coordinator_core.pickup_assemble import resolve_repo_root  # spawns `git rev-parse --show-toplevel` via `_run_git`, not zero-spawn
from coordinator_core.telemetry.composition_record import (
    flush_composition_record,
    make_fleet_budget,
)
from coordinator_core.workstream_complete import CONSUMES_MANIFEST, TransportFailure, brief
from coordinator_core.workstream_complete import close_residue
from coordinator_core.workstream_complete import completion_verdict as _completion_verdict
from coordinator_core.workstream_complete import decision_keys
from coordinator_core.workstream_complete import directives_commit_tail
from coordinator_core.workstream_complete import directives_completion
from coordinator_core.workstream_complete import directives_lessons_plan
from coordinator_core.workstream_complete import directives_review
from coordinator_core.workstream_complete import push_pending
from coordinator_core.workstream_complete.directives_session_hygiene import AFTER_CLOSE_COMMIT_KEY
from coordinator_core.workstream_complete import judgments as _judgments
from coordinator_core.ops.dispatch_emit.run_close import DISCHARGED_BY_KEY, close_job_path
from coordinator_core.contract.apply_base import assert_dispatchable
from coordinator_core.contract.apply_base import judgment_points_by_id as _judgment_points_by_id
from coordinator_core.contract.apply_base import normalize_decisions

if TYPE_CHECKING:
    from coordinator_core.composition_budget import CompositionBudget

# ---------------------------------------------------------------------------
# Exit-code contract (apply-side) — SEPARATE from `__init__.py`'s own
# EXIT_OK/EXIT_BUSINESS_FAIL/EXIT_USAGE/EXIT_TRANSPORT_FAIL (the `brief`
# subcommand's ladder). Built from the shared `ceremony_common.apply_halt`
# ladder (C2g/C2h) so this module's numbering can never independently drift
# from `workday_complete.apply.WorkdayApplyExitCode`/`workweek_complete.
# apply.WorkweekApplyExitCode`'s own.
# ---------------------------------------------------------------------------
WorkstreamApplyExitCode = build_ceremony_halt_exit_codes("WorkstreamApplyExitCode")

#: The "legacy" Convert #2 CLI names the C4 plan body names by hand —
#: still individually correct, still `CONSUMES_MANIFEST` members, but no
#: longer the whole manifest (see module docstring, deviation 2). Originally
#: four; `wsc-tail` was REMOVED (ceremony.wsc_tail kill, 2026-08-23 — the
#: trampoline it named is deleted) and `wsc-close` followed it off the
#: manifest 2026-08-30 (its last directive emitter went with `wsc-close
#: tail-args`; see the manifest's own note). Kept as a named constant (not inlined)
#: purely so a future reader can grep for exactly the ones the plan text
#: called out, without this module treating them as an exhaustive dispatch
#: boundary.
_LEGACY_CONVERT2_CLI_NAMES: tuple[str, ...] = (
    "wsc-coverage-gate-runner",
    "check-workstream-complete-deletion-blocks",
)
assert set(_LEGACY_CONVERT2_CLI_NAMES) <= set(CONSUMES_MANIFEST), (
    "workstream_complete.apply: the legacy Convert #2 CLI names must "
    "remain a subset of CONSUMES_MANIFEST (C1's single oracle for the "
    "tuple) — if this fails, either a name was renamed on the manifest "
    "side or this module's own pinned constant drifted from it"
)

#: THE closed dispatch table (security-load-bearing — see module docstring).
#: Every key is a literal member of `CONSUMES_MANIFEST` (imported from
#: `workstream_complete.__init__`, C3 — the single oracle for the tuple);
#: every value is this module's own fixed, `Path(__file__)`-relative script
#: location under `coordinator/bin/`. Resolved once at import time — never
#: mutated at runtime, never resolved via glob/search.
_CLI_SCRIPT_ROOT = resolve_cli_script_root()

#: The `CONSUMES_MANIFEST` members whose script ships from the SECOND,
#: DoE-anchored root (`_PLUGIN_CLI_SCRIPT_ROOT` below), never the engine
#: root — hand-typed literal, per T1b's manifest comment
#: (`coordinator_core/workstream_complete/__init__.py`, "Plugin-local
#: barewords"). No glob, no listing: membership picks the prefix, and
#: only membership.
_PLUGIN_LOCAL_CLIS: frozenset[str] = frozenset({"baton-chain-closure"})

#: The SECOND, DoE-anchored `coordinator/bin` root (docs/plans/2026-09-07-
#: directive-resolution-reaches-a-plugin-local-cli.md, T1/T2) —
#: `resolve_plugin_cli_script_root()` returns `None` on a box with no
#: coordinator-content-repo clone, never raises; `UNRESOLVED_PLUGIN_CLI_ROOT` is the
#: sentinel `Path` that keeps this module's dispatch table's value type
#: `Path`, never `Optional[Path]`, on such a box.
_PLUGIN_CLI_SCRIPT_ROOT = resolve_plugin_cli_script_root() or UNRESOLVED_PLUGIN_CLI_ROOT


def _resolve_script_path(name: str) -> Path:
    """Every `CONSUMES_MANIFEST` member is a bareword (no `.py` suffix) —
    the shape the installed `$COORDINATOR_SETTINGS_HOME/bin/` forwarders
    expose to a human/agent reader of `directives[].cli`. On disk under
    `coordinator/bin/`, a CLI ships as either `<name>.py` or an
    extensionless launcher shim `<name>` — both shapes are fixed, literal
    candidates checked in that order (mirrors `workweek_complete.apply.
    _resolve_script_path`); this is not a glob/search, just a two-candidate
    literal lookup. A CLI backed by a real `.py` script (e.g. `wsc-tail`)
    resolves on the first candidate; a CLI that is ALREADY a bareword shim
    on disk (e.g. `session-claim-cli`) resolves on the second. Neither
    candidate existing on disk (see module docstring's "Known
    dispatch-table gap" paragraph) is tolerated here — resolution still
    returns a path, and any failure to load it surfaces per-directive at
    dispatch time, never at import time.

    Prefix selection (docs/plans/2026-09-07-directive-resolution-reaches-
    a-plugin-local-cli.md, T2): a `_PLUGIN_LOCAL_CLIS` member resolves
    under `_PLUGIN_CLI_SCRIPT_ROOT` (the second, DoE-anchored root —
    `UNRESOLVED_PLUGIN_CLI_ROOT` when that root did not resolve); every
    other name resolves under `_CLI_SCRIPT_ROOT` (the engine root),
    exactly as before. Membership alone picks the prefix — no glob, no
    listing, no runtime mutation."""
    script_root = _PLUGIN_CLI_SCRIPT_ROOT if name in _PLUGIN_LOCAL_CLIS else _CLI_SCRIPT_ROOT
    if name in _PLUGIN_LOCAL_CLIS and (_CLI_SCRIPT_ROOT / f"{name}.py").exists():
        # The DoE copy is a forwarder with no `main`: loading it runs
        # `sys.exit(forward(...))` against this process's own argv.
        script_root = _CLI_SCRIPT_ROOT
    py_path = script_root / f"{name}.py"
    if py_path.exists():
        return py_path
    return script_root / name


_CLI_DISPATCH: dict[str, Path] = {name: _resolve_script_path(name) for name in CONSUMES_MANIFEST}

_LOADED_MODULES: dict[str, ModuleType] = {}


def _resolve_cli(cli_name: str) -> Path:
    """The one seam `directives[].cli` ever passes through. Closed over a
    literal dict — an unrecognized name raises before any directive in the
    run dispatches. Additionally gated (C7) by the shared
    `apply_base.assert_dispatchable` admission check against
    `authz.dispatchable.ASSEMBLER_DISPATCHABLE["workstream_complete"]` — no
    table dispatching a registered op is left with review-only admission."""
    if cli_name not in _CLI_DISPATCH:
        raise UnrecognizedDirective(
            f"workstream_complete.apply: unrecognized cli {cli_name!r} — not a "
            f"member of the consumes-manifest {sorted(_CLI_DISPATCH)!r}"
        )
    assert_dispatchable("workstream_complete", cli_name)
    return _CLI_DISPATCH[cli_name]


def _load_cli_module(cli_name: str) -> ModuleType:
    """Loads (once, cached) the script named by `cli_name` via a fixed
    literal path — never a brief-derived import target. Never spawns a
    subprocess. Raises whatever `importlib`/the filesystem raises (e.g.
    `FileNotFoundError` for a `CONSUMES_MANIFEST` member with no real
    `coordinator/bin/` wrapper on disk) — the caller (`_dispatch_directive`,
    via `_execute_directives`) catches that as an ordinary per-directive
    dispatch failure.
    `_resolve_cli` (admission) runs BEFORE the cache check (F6, cold
    review 2026-08-19) so the control is a per-dispatch check, never
    merely a first-load one.

    Routes through the shared `ceremony_common.cli_dispatch.load_cli_module`
    primitive (C1/C5) rather than a private `importlib` copy — this
    module's own cache (`_LOADED_MODULES`) is unchanged; only the load
    mechanics themselves are now the ONE shared implementation. This module
    already always passed an explicit `SourceFileLoader` (matching the
    shared primitive's own superset behaviour — `cli_dispatch`'s module
    docstring, Contested behaviour 3), so no capability changes here. The
    shared primitive's `ValueError` on an unloadable spec is translated to
    `UnrecognizedDirective` to keep this module's own exception contract
    unchanged for its callers (`_dispatch_directive`, via
    `_execute_directives`, still catches it as an ordinary per-directive
    dispatch failure — same as the `FileNotFoundError` case this
    docstring's first paragraph already documents).

    Per-directive plugin-local refusal (docs/plans/2026-09-07-directive-
    resolution-reaches-a-plugin-local-cli.md, T2): immediately after
    `script_path = _resolve_cli(cli_name)` and BEFORE the cache check
    below, a `_PLUGIN_LOCAL_CLIS` member whose resolved
    `script_path.parent == UNRESOLVED_PLUGIN_CLI_ROOT` raises
    `UnrecognizedDirective` naming the unresolved root and the ladder
    rungs tried — this box has no coordinator-content-repo clone (or a stale/moved one),
    so this one directive refuses without halting the whole run. Holds
    the same ahead-of-cache position the admission check above already
    holds, so a directive that already resolved successfully once cannot
    mask a since-vanished root on a later dispatch."""
    script_path = _resolve_cli(cli_name)
    if cli_name in _PLUGIN_LOCAL_CLIS and script_path.parent == UNRESOLVED_PLUGIN_CLI_ROOT:
        raise UnrecognizedDirective(
            f"workstream_complete.apply: plugin-local cli {cli_name!r} has no "
            f"resolvable DoE-anchored root (rungs 1, 2, 2.5, 2.75 tried via "
            f"resolve_plugin_cli_script_root) — resolved sentinel {script_path.parent}"
        )
    if cli_name in _LOADED_MODULES:
        return _LOADED_MODULES[cli_name]
    module_name = f"_workstream_complete_cli_{cli_name.replace('-', '_').replace('.', '_')}"
    try:
        module = _shared_load_cli_module(module_name, script_path)
    except ValueError as exc:
        raise UnrecognizedDirective(
            f"workstream_complete.apply: could not load {cli_name!r} from {script_path}"
        ) from exc
    _LOADED_MODULES[cli_name] = module
    return module


def _invoke_cli_main(module: ModuleType, args: list[str]) -> tuple[int, str, str, CliExitClass]:
    """Invokes `module.main` in-process (never a subprocess) — accepts
    either an `argv`-taking `main(argv)` or a zero-arg `main()`. Returns
    `(exit_code, stdout, stderr, exit_class)`: the resolved integer exit code (`main`'s
    own return value when it returns one, else the code a `SystemExit` it
    raises carries, else `0` on a clean fallthrough) paired with everything
    the call printed to stdout and, separately, to stderr.

    Zero-arg `main()` trampolines (per the 2026-07-26 arg-mismatch audit;
    mirrors `workday_complete.apply`/`workweek_complete.apply`'s identical
    fix) are `def main() -> None` wrappers whose body still calls
    `sys.exit(op_main(sys.argv[1:]))` — they parse `sys.argv` themselves
    rather than accepting a caller-supplied argv. Calling `main_fn()` bare
    hands them the APPLY PROCESS's own `sys.argv`, silently discarding
    `args`. This splices `args` into `sys.argv` (dummy `argv[0]`, restored
    in `finally`) for the duration of the call so a directive's emitted
    args reach the op the same way an `argv`-taking `main(argv)` would
    receive them — checked at every dispatch (not just once), since the
    closed table spans 20 heterogeneous CLIs and either shape may appear.

    Stdout capture (module docstring, deviation 3): `module`'s own stdout
    is captured via `contextlib.redirect_stdout` rather than left to print
    straight through, so `_execute_directives` can thread a producer
    directive's captured text into a later directive's `args` via
    `_resolve_arg_tokens`'s `{<id>.entry_path}` / `{<id>.landed}` substitution — mirrors
    `workday_complete.apply._invoke_cli_main`'s identical capture (there,
    used for `stdin_from` piping rather than arg-token substitution; the
    capture mechanism itself is the same). `_dispatch_directive` re-emits
    the captured text onto apply's own stdout afterward so ceremony-run
    console visibility is unchanged for every directive, producer or not.

    Stderr capture (2026-07-27 finding): `module`'s own stderr is captured
    the same way, via `contextlib.redirect_stderr` — a non-zero directive's
    diagnostic text (e.g. `wsc-tail.py`'s exit-2 diagnostics block, printed
    unconditionally to `sys.stderr`) was previously neither captured nor
    threaded into `_dispatch_directive`'s result dict at all, so it never
    reached `report["results"]`/`report["failed"]` — the one place a
    caller (the skill, the EM) could read it back. `_dispatch_directive`
    re-emits it onto apply's own stderr afterward, mirroring the stdout
    re-emission, so live console visibility is unchanged.

    The fourth return value is `ceremony_common.cli_rejection.
    classify_cli_exit`'s verdict over this invocation: `CliExitClass.
    ARGV_REJECTED` when the callee raised `SystemExit(2)` with
    argparse-shaped stderr (the argv itself was rejected before any
    op-level code ran), else `CliExitClass.RETURNED` — including every
    zero-arg trampoline's own raised, semantic exit. This does not change
    `exit_code` itself or what a ceremony reports upward; it only names,
    for the caller, whether the exit code above actually means something
    the callee decided.

    Routes through the shared `ceremony_common.cli_dispatch.invoke_cli_main`
    primitive (C1/C5) — this module's own 4-tuple return shape and stdout/
    stderr capture behaviour ARE the primitive's superset shape (`stdin_
    text` is simply never passed here — this module threads inter-directive
    data via captured stdout and `_resolve_arg_tokens`, never stdin, see the
    module docstring's deviation 3), so no narrowing is needed beyond the
    `ValueError`-on-no-`main` ->`UnrecognizedDirective` mapping this
    module's own exception contract already required."""
    try:
        return _shared_invoke_cli_main(module, args)
    except ValueError as exc:
        raise UnrecognizedDirective(
            f"workstream_complete.apply: {module.__name__} exposes no main() entrypoint"
        ) from exc


#: Matches the three inter-directive token shapes this manifest emits, all
#: generalized over the producer id so any directive naming any field
#: resolves through the same seam without a code change:
#:   - `.entry_path` — `directives_completion.RECONCILE_ENTRY_PATH_TOKEN`'s
#:     own literal, `"{d-complete-entry.entry_path}"` — a VALUE-threading
#:     token, substituted with the producer's captured stdout (see
#:     `_resolve_arg_tokens`).
#:   - `.landed` — an ORDERING-only token (no value threaded; substitutes
#:     to the empty string) for a directive whose CLI needs no data from
#:     its producer but must still refuse to dispatch when that producer
#:     never landed this pass. `depends_on` naming a sibling directive id
#:     is deliberately NOT gated by `ceremony_common.apply_halt.
#:     _directive_gate_open` (see that function's docstring) — producer
#:     readiness for a directive-id dependency is this module's own
#:     concern, and a directive with nothing to thread still needs a way
#:     to express it.
#:   - `.argv` — a WHOLE-ARG, list-expanding token (formerly `directives_
#:     commit_tail.build_wsc_tail_directive`'s `"{d-close-tail-args.argv}"`,
#:     removed in the ceremony.wsc_tail kill, 2026-08-23):
#:     every non-blank line of the producer's captured stdout becomes its
#:     own element of the consumer's resolved argv, in order. Only legal
#:     when it is the ENTIRE arg string — splicing a multi-token list into
#:     the middle of a larger string is meaningless, so an `.argv` token
#:     embedded in a bigger arg fails loud rather than partially
#:     resolving (see `_resolve_arg_tokens`).
#: Deliberately closed to exactly these three fields: a future producer
#: field beyond `entry_path`/`landed`/`argv` is a deliberate, reviewed
#: addition to this regex, never a silently-broadened catch-all.
#: `directives_completion.build_complete_entry_directive`'s own id. The
#: completion-entry fold (`apply()`'s close-commit tail) reads this
#: directive's captured stdout for the entry path it must fold into --
#: `coordinator-complete-entry.py`'s single-line `print(entry_path)`
#: contract, the same one the `{d-complete-entry.entry_path}` arg token
#: was built on.
_COMPLETE_ENTRY_DIRECTIVE_ID = "d-complete-entry"

_ARG_TOKEN_RE = re.compile(r"\{([A-Za-z0-9_-]+)\.(entry_path|landed|argv)\}")

#: The whole-arg shape `.argv` requires — anchored so an `.argv` token
#: embedded in a larger string never matches here (it still matches
#: `_ARG_TOKEN_RE` above, which is how `_resolve_arg_tokens` detects and
#: rejects that embedded case).
_ARGV_TOKEN_RE = re.compile(r"^\{([A-Za-z0-9_-]+)\.argv\}$")

#: Fail-loud backstop: a NAME-shaped `{...}` still present in an arg
#: after `_ARG_TOKEN_RE` substitution is a bug — either a token this
#: module doesn't (yet) recognize (e.g. `{d-foo.unknown_field}`), or a
#: genuine unresolved placeholder. Never passed through to a live
#: dispatch (see `_resolve_arg_tokens`). Deliberately shaped to mirror
#: the identifier grammar `_ARG_TOKEN_RE` actually implements
#: (`{name}` or `{name.field}`) rather than "any brace-delimited span":
#: a serialized JSON payload (e.g. `directives_commit_tail.
#: build_close_tail_args_directive`'s `--review-slice <json>`, that
#: builder removed in the ceremony.wsc_tail kill, 2026-08-23) is
#: brace-delimited but contains quotes, colons, and spaces, so it can
#: never match this pattern — that is the point, it was never a token
#: candidate to begin with. The one deliberate residual: a braced span
#: that is neither identifier-shaped nor JSON-shaped now passes through
#: unflagged. Accepted because this module's grammar could never have
#: produced such a span as an unresolved token — anything it emits is
#: either `_ARG_TOKEN_RE`-shaped (and thus caught here if unresolved)
#: or literal data from a producer's stdout.
_RESIDUAL_TOKEN_RE = re.compile(r"\{[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?\}")


def _resolve_arg_tokens(
    args: list[str], stdout_by_id: dict[str, str]
) -> tuple[Optional[list[str]], Optional[str]]:
    """Substitutes every `{<producer-id>.entry_path}`/`{<producer-id>.
    landed}`/`{<producer-id>.argv}` token in `args`. All three fields
    share ONE precondition — the named producer must be a key of
    `stdout_by_id`, i.e. a directive that already landed (exit 0) earlier
    THIS pass (see `_execute_directives`) — then diverge on what
    "resolved" produces:

    - `.entry_path` substitutes the FIRST LINE (stripped) of the
      producer's captured stdout, failing if that stdout is empty/
      whitespace-only. Matches `coordinator-complete-entry.py`'s own
      single-line `print(entry_path)` contract
      (`coordinator_core/ops/coordinator_complete_entry.py:726`) —
      trailing residue (e.g. a second `stand-down:` stderr-only line
      never reaches stdout, so "first line" and "the whole payload"
      coincide here).
    - `.landed` substitutes the EMPTY STRING unconditionally once the
      producer precondition holds — it threads no value, only proves the
      producer ran and exited 0 before this directive dispatches. An arg
      that is ONLY that token is dropped from the resolved argv (an empty
      positional is a usage error for strict-argparse CLIs). Exists
      for a directive whose CLI needs nothing from its producer's output
      (a pure ordering dependency) but still must not dispatch silently
      when the producer never landed.
    - `.argv` is a WHOLE-ARG, list-expanding token: legal only when the
      arg string is EXACTLY `{<producer-id>.argv}` (an `.argv` token
      embedded in a larger string fails loud — splicing a multi-token
      list into the middle of a string is meaningless). Every non-blank
      line of the producer's captured stdout, stripped, becomes its own
      element of the resolved arg list, in order. Unlike `.entry_path`,
      EMPTY producer stdout is legal here and resolves to ZERO args —
      `wsc-close tail-args` prints nothing when none of its optional
      flag groups were supplied, and that is the ordinary case, not a
      failure.

    Returns `(resolved_args, None)` on success, or `(None, error_message)`
    on ANY of: a named producer that never landed this pass (failed,
    blocked, or sequenced after this directive in `directives[]`); an
    `.entry_path` producer that landed but captured empty/whitespace-only
    stdout; an `.argv` token embedded in a larger arg string; or a
    `{...}` token surviving substitution (an unrecognized token shape) —
    never a silent literal-token passthrough to dispatch, this is exactly
    the break-class defect this function exists to close."""
    resolved: list[str] = []
    for arg in args:
        argv_match = _ARGV_TOKEN_RE.match(arg)
        if argv_match:
            producer_id = argv_match.group(1)
            if producer_id not in stdout_by_id:
                return None, (
                    f"token producer {producer_id!r} did not land before this "
                    "directive this pass (failed, blocked, or not yet dispatched) "
                    "— refusing to dispatch with an unresolved token"
                )
            producer_stdout = stdout_by_id[producer_id]
            resolved.extend(line.strip() for line in producer_stdout.splitlines() if line.strip())
            continue

        resolved_arg = arg
        whole_arg_landed = False
        for producer_id, field in _ARG_TOKEN_RE.findall(arg):
            if field == "argv":
                return None, (
                    f"'{{{producer_id}.argv}}' must be the entire arg string, not "
                    f"embedded within {arg!r} — .argv is a whole-arg, "
                    "list-expanding token and cannot be spliced into a larger string"
                )
            if producer_id not in stdout_by_id:
                return None, (
                    f"token producer {producer_id!r} did not land before this "
                    "directive this pass (failed, blocked, or not yet dispatched) "
                    "— refusing to dispatch with an unresolved token"
                )
            if field == "landed":
                resolved_arg = resolved_arg.replace(f"{{{producer_id}.landed}}", "")
                if not resolved_arg:
                    whole_arg_landed = True
                continue
            producer_stdout = stdout_by_id[producer_id]
            first_line = producer_stdout.splitlines()[0].strip() if producer_stdout.strip() else ""
            if not first_line:
                return None, (
                    f"token producer {producer_id!r} landed but captured no stdout "
                    "to resolve its {entry_path} token from"
                )
            resolved_arg = resolved_arg.replace(f"{{{producer_id}.entry_path}}", first_line)
        if whole_arg_landed and not resolved_arg:
            continue
        resolved.append(resolved_arg)

    for resolved_arg in resolved:
        residual = _RESIDUAL_TOKEN_RE.search(resolved_arg)
        if residual:
            return None, (
                f"unresolved inter-directive token {residual.group(0)!r} remains "
                f"in arg {resolved_arg!r} after substitution"
            )
    return resolved, None


def _dispatch_directive(
    directive: dict[str, Any], *, args: Optional[list[str]] = None
) -> dict[str, Any]:
    """Loads and invokes the one CLI a single `directives[]` entry names,
    returning a small result record. Raises `UnrecognizedDirective`/
    `FileNotFoundError`/any other load-time exception before any dispatch
    on an unrecognized or unresolvable `cli` — `_execute_directives` is the
    one place that catches it. `args` is `_execute_directives`'s already
    token-resolved argument list (see `_resolve_arg_tokens`) when supplied
    — `None` falls back to the directive's own literal `args` unchanged,
    which is correct for the overwhelming majority of directives that
    carry no inter-directive token at all. The producing CLI's own captured
    stdout and stderr are each re-emitted onto apply's own stdout/stderr
    here (see `_invoke_cli_main`'s docstring) so nothing that used to
    print to the ceremony run's console goes silent."""
    module = _load_cli_module(directive["cli"])
    effective_args = directive.get("args", []) if args is None else args
    exit_code, stdout_text, stderr_text, exit_class = _invoke_cli_main(module, effective_args)
    if stdout_text:
        sys.stdout.write(stdout_text)
    if stderr_text:
        sys.stderr.write(stderr_text)
    return {
        "id": directive["id"],
        "cli": directive["cli"],
        "args": list(effective_args),
        "exit_code": exit_code,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "exit_class": exit_class.value,
    }


# ---------------------------------------------------------------------------
# Halt contract — per-directive, disposition-value-aware (module docstring).
# Composed from `ceremony_common.apply_halt` (`_directive_gate_open`), never
# re-derived locally.
# ---------------------------------------------------------------------------


def _first_blocking_judgment_point_id(
    directive: dict[str, Any],
    jp_by_id: dict[str, dict[str, Any]],
    decisions: dict[str, Any],
) -> Optional[str]:
    """AC4's remedy-naming half of the halt contract: WHICH `depends_on`
    member is actually holding a blocked directive's gate shut.
    `_directive_gate_open` (`ceremony_common.apply_halt`) only returns a
    bool — this walks the SAME `depends_on` list, in the same order, using
    the same two primitives (`_normalize_depends_on`,
    `_disposition_resolves_directive`) it does, stopping at the first
    judgment-point member whose gate is not yet open (no disposition
    chosen, or a chosen disposition that does not name this directive in
    its own `resolves`). This is never called for a directive whose gate
    IS open (only `_execute_directives`'s `blocked` branch calls it), so
    a `depends_on` member has already been proven to exist and to fail.

    Returns `None` when every `depends_on` member is a directive-id
    ordering dependency (never gates) or an id in neither namespace (fails
    closed with nothing to name a remedy against) — a directive can be
    blocked with no judgment-point remedy to report; the caller degrades
    to an empty `blocked_remedy` entry for that id rather than fabricating
    one.
    """
    for dep in _normalize_depends_on(directive.get("depends_on")):
        judgment_point = jp_by_id.get(dep)
        if judgment_point is None:
            continue
        decision = decisions.get(dep)
        chosen_value = _decided_disposition(dep, decision)
        if not chosen_value or not _disposition_resolves_directive(judgment_point, chosen_value, directive["id"]):
            return dep
    return None


def _build_blocked_remedy_entry(
    directive: dict[str, Any],
    jp_by_id: dict[str, dict[str, Any]],
    decisions: dict[str, Any],
) -> dict[str, Any]:
    """AC4: `{"judgment_point_id": <gating jp id>, "dispositions": [<jp's
    disposition values whose OWN resolves list names this directive>]}`
    for one blocked directive — every field read straight off the SAME
    `judgment_points[]` this pass already has in hand (via `jp_by_id`), no
    new computation. `judgment_point_id` is `None` (and `dispositions` is
    `[]`) in the rare case `_first_blocking_judgment_point_id` finds no
    judgment-point member to name (see that function's docstring)."""
    jp_id = _first_blocking_judgment_point_id(directive, jp_by_id, decisions)
    if jp_id is None:
        return {"judgment_point_id": None, "dispositions": []}
    judgment_point = jp_by_id[jp_id]
    dispositions = [
        entry["value"]
        for entry in judgment_point.get("dispositions", [])
        if directive["id"] in entry.get("resolves", [])
    ]
    return {"judgment_point_id": jp_id, "dispositions": dispositions}


def render_blocked_remedy_lines(blocked_remedy: dict[str, Any]) -> list[str]:
    """AC5: the human-readable apply-tail line(s), one per blocked
    directive — `BLOCKED <directive-id> — set decisions["<jp-id>"].
    disposition to one of: <values>`. Reads only `report["blocked_remedy"]`
    (AC4) already computed by `_execute_directives`; no new computation.
    A blocked directive with no nameable judgment point (`judgment_point_id`
    is `None` — see `_first_blocking_judgment_point_id`) is skipped: there
    is no `decisions[...]` key to name a remedy against."""
    lines: list[str] = []
    for directive_id, remedy in blocked_remedy.items():
        jp_id = remedy.get("judgment_point_id")
        if jp_id is None:
            continue
        dispositions = remedy.get("dispositions") or []
        values = ", ".join(dispositions) if dispositions else "(no disposition resolves this directive)"
        lines.append(f'BLOCKED {directive_id} — set decisions["{jp_id}"].disposition to one of: {values}')
    return lines


#: The phrase `op_budget_suspension.refusal_message` puts between the op name and
#: its evidence. Paired with a name from `SUSPENDED_OPS`, it identifies a refusal
#: that a suspension produced rather than one the directive itself produced.
#: `test_apply.py` pins it against the live `refusal_message`, so a reworded
#: refusal fails a test instead of silently costing the operator this line.
_SUSPENSION_MARKER = " is off"


def render_disabled_op_lines(report: dict[str, Any]) -> list[str]:
    """Name, one line per occurrence, any directive that failed because an op is OFF.

    A disabled op is not the same class of event as a directive that failed. Both
    arrive in `report["failed"]` as an `error` string, and at exit 4 that report is
    sixty lines of JSON whose single load-bearing line is a refusal buried inside
    one entry's `error` — an operator reading it has to know the suspension table
    exists to recognise what they are looking at. This renders the distinction
    ahead of the JSON, where it is read first.

    Membership comes from `op_budget_suspension.SUSPENDED_OPS`, never from a local
    list: the table is the authority on what is off, and it is meant to shrink.

    Negative-spec: names no remedy. Only one row in that table carries a sanctioned
    `fallback`, and inventing a plausible one for the rest is the improvisation that
    field exists to prevent.
    """
    from coordinator_core.op_budget_suspension import SUSPENDED_OPS

    lines: list[str] = []
    for bucket in ("failed", "degraded"):
        for entry in report.get(bucket) or []:
            error = str(entry.get("error", ""))
            for op in SUSPENDED_OPS:
                if f"{op}{_SUSPENSION_MARKER}" in error:
                    lines.append(
                        f"DISABLED OP {op} — off for the op budget bar; "
                        f"{entry.get('id', '(unnamed directive)')} did not run."
                    )
                    break
    return lines


def _emit_progress(message: str) -> None:
    """Directive-granularity liveness signal on apply's own stderr.

    Purpose: `_dispatch_directive` captures each CLI's stdout AND stderr
    for the duration of the call and re-emits them only AFTER it returns,
    so a long directive is indistinguishable from a hang from outside the
    process — an operator watching a zero-byte stream for ten minutes has
    every incentive to kill a ceremony that is merely slow. Cross-repo
    memo, example-retrieval-repo-em, 2026-08-15 ("why EMs don't cap the wsc
    ceremony", Finding 3).

    Written to `sys.stderr` (never stdout — the report JSON owns stdout)
    and flushed per line, since a buffered progress line is not a progress
    line. Register per docs/wiki/guard-messaging.md: one fact, no prose.

    Negative-spec:
    - Do NOT thread this through `_dispatch_directive`'s redirect
      context — these writes must land OUTSIDE `contextlib.redirect_
      stderr`, or they are captured into the very buffer they exist to
      pre-empt.
    - Do NOT state a predicted duration for a directive: no threshold
      data is computed anywhere in this module, and an invented ETA is
      worse than none.
    """
    sys.stderr.write(f"wsc-apply: {message}\n")
    sys.stderr.flush()


def _decided_disposition(key: str, entry: Any) -> Optional[str]:
    """The disposition of one decisions entry (`value` is its equivalent; a
    bare string is the disposition), `None` when the entry is absent. An
    entry of unrecognized shape raises ValueError, naming the key and accepted
    shapes; callers run inside apply, so the raise aborts the run rather than
    returning a structured transport-fail report. Unlike
    `ceremony_common.apply_halt.chosen_disposition`, which returns `None` for
    both a bare string and an unrecognized entry, this accepts the bare string."""
    if entry is None:
        return None
    normalized, malformed = normalize_decisions({key: entry})
    if malformed:
        raise ValueError(
            f"wsc-apply: decisions[{key!r}] has an unrecognized shape ({entry!r}); "
            f'accepted: "<disposition>", {{"disposition": <v>}}, {{"value": <v>}}'
        )
    return normalized[key].get("disposition")


def _decided_nature(decisions: dict[str, Any]) -> Optional[str]:
    """`decisions["nature"]`, else the `completion-nature-classification`
    judgment's disposition."""
    nature = decisions.get("nature")
    if nature:
        return str(nature)
    return _decided_disposition(
        "completion-nature-classification", decisions.get("completion-nature-classification")
    )


def _entry_prose_unfilled(text: str) -> bool:
    """True while the entry still holds its scaffold prose placeholder: no close
    has filled it, so any title on it is the scaffold's computed one."""
    from coordinator_core.completion_record_integrity import PROSE_PLACEHOLDER_MARKERS

    return any(marker in text for marker in PROSE_PLACEHOLDER_MARKERS)


def _adopt_decided_title(repo_root: Path, entry: Path, decided_title: Any) -> None:
    """Replaces the computed title of the scaffold this close just filled with
    the close's decided title; `fill_authored_surfaces` only replaces the placeholder."""
    wanted = str(decided_title or "").strip()
    if not wanted:
        return
    from coordinator_core.frontmatter.primitives import (
        read_fm_field,
        rebuild,
        replace_fm_field_raw,
        split_frontmatter,
    )
    from coordinator_core.locked_write import LockTimeout, MutateAbort, locked_rmw
    from coordinator_core.ops.ceremony.completion_entry import _yaml_quote

    def _mutate(text: str) -> str:
        split = split_frontmatter(text)
        if split is None:
            return text
        current = (read_fm_field(split.fm_text, "title") or "").strip().strip("\"'")
        if not current or current == wanted:
            return text
        return rebuild(split, replace_fm_field_raw(split.fm_text, "title", _yaml_quote(wanted)))

    try:
        locked_rmw(entry, _mutate, repo_root=repo_root)
    except (LockTimeout, MutateAbort, OSError):
        return


def _entry_title_collision(entry: Path, decided_title: Any, placeholder: str) -> Optional[str]:
    """An error when `entry` already carries an authored title that differs from
    the close's decided title: the CLI stood down onto another close's entry,
    and filling would be a silent no-op that drops this close's title/prose."""
    wanted = str(decided_title or "").strip()
    if not wanted:
        return None
    try:
        from coordinator_core.frontmatter.schema_validate import parse_frontmatter

        text = entry.read_text(encoding="utf-8")
        fm = parse_frontmatter(text).get("frontmatter") or {}
    except OSError:
        return None
    current = str(fm.get("title") or "").strip()
    from coordinator_core.ops.coordinator_complete_entry import _ACCOMPLISHED_PREFIX as scaffold_prefix

    if (
        not current
        or _entry_prose_unfilled(text)
        or placeholder in current
        or current == wanted
        or current == scaffold_prefix + wanted
    ):
        return None
    return (
        f"completion entry collision: {entry.name} already carries title {current!r}, "
        f"not this close's {wanted!r}; set decisions.governing_plan_slug to the closing "
        "plan's own slug so the entry is keyed on it"
    )


def _rekey_complete_entry_args(args: "list[str]", decisions: dict[str, Any]) -> "list[str]":
    """`args` with `--governing-plan-slug` set to the stem of
    `decisions["governing_plan_path"]` (the closing plan), so the entry's chain
    key and filename follow the plan being closed, not a chain-wide slug that an
    earlier close on the same chain already holds."""
    plan_path = decisions.get("governing_plan_path")
    stem = Path(str(plan_path)).stem if plan_path else ""
    if not stem:
        stem = str(decisions.get("governing_plan_slug") or "").strip()
    if not stem:
        return args
    out = list(args)
    if "--governing-plan-slug" in out:
        i = out.index("--governing-plan-slug")
        if i + 1 < len(out):
            out[i + 1] = stem
            return out
    return [*out, "--governing-plan-slug", stem]


def _fill_completion_entry_surfaces(
    repo_root: Optional[Path], stdout: str, decisions: dict[str, Any], review_notes_section: str = ""
) -> Optional[str]:
    """Writes the decided title/nature/prose into the entry `d-complete-entry`
    printed. Returns an error naming the missing `decisions` key(s) when a
    placeholder surface has no decided value, else `None`. An entry the CLI
    did not leave on disk is not this function's to judge. A non-empty
    `review_notes_section` is appended to the entry's prose body (never its
    frontmatter) once."""
    lines = (stdout or "").strip().splitlines()
    if repo_root is None or not lines:
        return None
    entry = Path(lines[0].strip())
    if not entry.is_absolute():
        entry = repo_root / entry
    if not entry.is_file():
        return None
    from coordinator_core.ops.ceremony.completion_entry import (
        PLACEHOLDER_TITLE,
        AuthoredSurfaceMissing,
        fill_authored_surfaces,
    )

    surfaces = decision_keys.resolve_entry_surfaces(decisions)
    collision = _entry_title_collision(entry, surfaces.title, PLACEHOLDER_TITLE)
    if collision is not None:
        return collision
    was_unfilled = _entry_prose_unfilled(entry.read_text(encoding="utf-8"))
    try:
        fill_authored_surfaces(
            repo_root,
            str(entry),
            title=surfaces.title,
            nature=surfaces.nature_key_value or _decided_nature(decisions),
            prose=surfaces.prose,
        )
    except AuthoredSurfaceMissing as exc:
        return f"{entry.name} left placeholder; set decisions key(s): {', '.join(exc.keys)}"
    if was_unfilled:
        _adopt_decided_title(repo_root, entry, surfaces.title)
    if review_notes_section:
        text = entry.read_text(encoding="utf-8")
        if "## Review notes" not in text:
            entry.write_text(text.rstrip("\n") + "\n\n" + review_notes_section, encoding="utf-8")
    return None


def _discharged_entry_path(
    directive: dict[str, Any], resolve_root: "Callable[[], Optional[Path]]"
) -> str:
    """The completion entry a discharged `d-complete-entry` stands on, or `""`.

    A run-less close is keyed on its entry's path, so `discharged_by` is that path. A
    plan-run close is keyed on its run id; the entry is read from that run's close-job
    record. An unresolvable entry yields `""`, which fails a dependant's
    `{d-complete-entry.entry_path}` token loud rather than letting it dispatch blind."""
    by = str(directive[DISCHARGED_BY_KEY])
    if by.endswith(".md"):
        return by
    repo_root = resolve_root()
    if repo_root is None:
        return ""
    try:
        record = json.loads((Path(repo_root) / close_job_path(by)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    entry = record.get("completion_entry") if isinstance(record, dict) else None
    return entry if isinstance(entry, str) else ""


def _undischarged_ship_dispositions(
    decisions: dict[str, Any], discharged: dict[str, str]
) -> dict[str, Any]:
    """`decisions` without the `handoff_dispositions` of batons a run already shipped
    (`d-ship-consumed-handoff:<basename>` discharged), so the close tail never
    re-stamps their `shipped_in`. Returns `decisions` itself when nothing is dropped."""
    prefix = "d-ship-consumed-handoff:"
    shipped = {did[len(prefix):] for did in discharged if did.startswith(prefix)}
    dispositions = decisions.get("handoff_dispositions")
    if not shipped or not isinstance(dispositions, dict):
        return decisions
    return {
        **decisions,
        "handoff_dispositions": {k: v for k, v in dispositions.items() if k not in shipped},
    }


def _claim_minted_batons(
    worktree_root: "Union[Path, str]", sid: Optional[str], decisions: dict[str, Any]
) -> list[str]:
    """Claims, for `sid`, each active baton named in `decisions["handoff_dispositions"]`
    whose `authoring_session` is `sid` and that no claim holds yet, so the ship/close
    resolvers (which select held claims only) see it. Best-effort; returns the basenames
    claimed. A baton authored by another session is never claimed here."""
    dispositions = decisions.get("handoff_dispositions")
    if not sid or not isinstance(dispositions, dict) or not dispositions:
        return []
    from coordinator_core.ops._fm_util import extract_frontmatter_scalar
    from coordinator_core.session.claims import claim_handoff

    try:
        held = set(directives_commit_tail._held_handoff_basenames(worktree_root, sid))  # noqa: SLF001 - the exact reader the resolvers use
    except Exception:  # noqa: BLE001 - best-effort pre-pass
        return []
    claimed: list[str] = []
    for basename in dispositions:
        if basename in held:
            continue
        active_rel = directives_commit_tail.active_handoff_relpath(worktree_root, basename)
        if active_rel is None:
            continue
        path = Path(worktree_root) / active_rel
        try:
            authored_by = extract_frontmatter_scalar(path.read_text(encoding="utf-8"), "authoring_session")
        except OSError:
            continue
        if authored_by != sid:
            continue
        try:
            if claim_handoff(basename, cwd=str(worktree_root)):
                claimed.append(basename)
        except Exception:  # noqa: BLE001 - best-effort
            continue
    return claimed


def _run_post_close_directives(directives: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Dispatches the directives held back for after the close commit (those
    carrying `AFTER_CLOSE_COMMIT_KEY`), in list order, each through the same
    closed `_CLI_DISPATCH` seam as the main pass. Returns one record per
    directive: `id`, `exit_code`, and `output` when the CLI printed anything
    (a skip reason, a signal), or `error` when dispatch itself raised.

    Never raises and never moves apply's exit code: the commit these follow
    has already landed, and each CLI reports its own skip.
    """
    results: list[dict[str, Any]] = []
    for directive in directives:
        record: dict[str, Any] = {"id": directive["id"]}
        if directive.get(DISCHARGED_BY_KEY):
            record[DISCHARGED_BY_KEY] = directive[DISCHARGED_BY_KEY]
            results.append(record)
            continue
        try:
            outcome = _dispatch_directive(directive)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - best-effort by contract; a CLI can `sys.exit` at import
            record["error"] = f"{type(exc).__name__}: {exc}"
        else:
            record["exit_code"] = outcome["exit_code"]
            output = (outcome["stdout"] or outcome["stderr"] or "").strip()
            if output:
                record["output"] = output
        results.append(record)
    return results


def _execute_directives(
    directives: list[dict[str, Any]],
    judgment_points: list[dict[str, Any]],
    decisions: dict[str, Any],
    repo_root: Optional[Path] = None,
    sid: Optional[str] = None,
    composition_budget: "Optional[CompositionBudget]" = None,
    review_notes_section: str = "",
) -> tuple[int, dict[str, Any]]:
    """THE directive-execution seam (halt contract). Iterates `directives`
    in list order; each entry whose gate is open (per
    `_directive_gate_open`) dispatches through the closed `_CLI_DISPATCH`
    table, each blocked entry is recorded (never dispatched, never silently
    dropped), and every OTHER ready directive still executes even when one
    entry is blocked or fails — the halt is PER-DIRECTIVE, never whole-run.

    Returns `(exit_code, report)`. `report["landed"]` names directive ids
    that dispatched AND exited 0; `report["blocked"]` names directive ids
    whose judgment-point gate stayed closed this pass — paired 1:1 with
    `report["blocked_remedy"]` (AC4,
    docs/plans/2026-07-29-workstream-complete-the-envelope-names-t.md): for
    each blocked directive id, the gating judgment-point id and the
    disposition values whose OWN `resolves` list names that directive —
    see `_build_blocked_remedy_entry`. `report["failed"]`
    names directive ids whose dispatch either raised (including the
    documented `FileNotFoundError` gap for a `CONSUMES_MANIFEST` member
    with no real `coordinator/bin/` wrapper on disk) OR
    returned a non-zero `exit_code` — a directive never joins `landed`
    merely because dispatch didn't raise. `report["degraded"]` is `failed`'s
    best-effort sibling (docs/plans/2026-08-08-a-best-effort-directive-
    cannot-fail-a-ce.md, chunk C1): a directive carrying `best_effort: True`
    whose dispatch returns a non-zero `exit_code` lands its `{"id",
    "error"}` record here INSTEAD of in `failed` — still visible to an
    operator, never silent, but never able to move the exit code. Both
    `failed` and `degraded` entries fold the directive's captured stderr
    into `error` (after the `"<cli> exited <n> (args=[...])"` prefix) when
    the CLI produced any. Exit code: `HALTED_AT_JUDGMENT`
    when anything was blocked and nothing failed; `PARTIAL_MUTATION` when
    something failed but something else also landed; `DIRECTIVE_FAILED`
    when something failed and nothing landed at all; `SUCCESS` when every
    directive fired clean OR the only non-zero exits were `degraded` ones —
    the exit-code ladder reads `failed` only, never `degraded`, by
    construction.

    Inter-directive arg-token threading (module docstring, deviation 3):
    `stdout_by_id` accumulates the captured stdout of every directive that
    LANDED this pass (exit 0), keyed by directive id — mirrors `workday_
    complete.apply`'s identical `stdout_by_id` accumulator (there consumed
    by `stdin_from`; here consumed by `_resolve_arg_tokens`). Before
    dispatch, each directive's `args` is passed through `_resolve_arg_
    tokens` against the accumulator so far; a directive naming a producer
    in a `{<id>.entry_path}` token (threads the producer's captured stdout)
    or a `{<id>.landed}` token (ordering-only, substitutes to the empty
    string) that never landed THIS pass — failed,
    blocked, or (a brief-authoring bug) sequenced AFTER the consumer in
    `directives` — is recorded in `failed` WITHOUT dispatching, the same
    honesty property `_dispatch_directive`'s `stdin_from` sibling
    established: refusing to dispatch with an unresolved token, rather
    than letting the literal token string reach the CLI as a live
    argument.

    Gate verdict memo (C4, AC6, docs/plans/2026-08-10-commit-event-5s-cap-
    and-the-silent-tail.md, retry #3): EXECUTION-TIME is the only place this
    module records the gate verdict memo `directives_review.
    build_review_brightline_gate_directive` builder consult (read-only) at
    build time. After a directive lands this pass (dispatched, exit 0),
    `directives_review.
    record_gate_verdict_if_passed(repo_root, directive, exit_code, stdout)`
    is called — a no-op for every directive id other than the single live
    gate it knows about (`_LIVE_GATE_MEMO_DIRECTIVE_IDS` in
    `directives_review.py`; K-001 removed the coverage gate's own id from
    that set, so there is no coverage-gate verdict-awareness left).
    `repo_root` is
    resolved once, lazily, via `resolve_repo_root()` (the same resolver
    `brief()` itself uses — NOT zero-spawn: it runs `git rev-parse
    --show-toplevel` through `pickup_assemble._run_git`, one subprocess
    spawn per resolution) the first time a landed
    directive actually needs it, when the caller did not supply one — never
    up front, so a caller exercising directives that never touch a gate
    pays no resolution cost. The memo write is wrapped in a bare
    `try/except OSError` here (never inside `directives_review.
    record_gate_verdict_if_passed`, which stays fail-loud per `record_gate_
    memo`'s own contract): a memo I/O failure degrades this pass to "the
    next pass re-walks the gate," never to a reported apply failure —
    memoisation is a performance optimization, and a miss is always the
    safe direction (see the module-level "Gate verdict memo" docstring in
    `directives_review.py`).

    Foreign-repo gate (C2, docs/plans/2026-08-11-ceremony-closes-against-a-
    foreign-repo.md): mirrors `brief()`'s own `compute_repo_identity_gate`
    call at THIS mutating dispatch site, once per call (cached via
    `_repo_identity_checked`, computed the first time a landed directive
    resolves `gate_root`) — `apply` is where the reported near-miss would
    actually have written. `sid` needs no re-derivation here for the same
    ordering reason `brief()` documents at its own call site:
    `resolve_session_id` is a pure env read that ignores the root it is
    passed. Gated ONLY when `repo_root` was NOT supplied to this call
    (cwd-derived) — an explicitly-supplied `repo_root` is caller intent
    that never touched cwd and is never refused on here, matching `brief()`.
    MISMATCH raises `TransportFailure`; the caller (`apply()`) catches it
    and degrades to `WorkstreamApplyExitCode.TRANSPORT_FAIL`, the same
    contract `brief()`'s own MISMATCH raise already has one layer up."""
    _repo_root_was_cwd_derived = repo_root is None
    _repo_identity_checked: list[bool] = [False]
    jp_by_id = _judgment_points_by_id(judgment_points)
    directive_ids = {d["id"] for d in directives}
    # `depends_on` is a UNION namespace (judgment-point id OR sibling
    # directive id — `ceremony_common.apply_halt._directive_gate_open`
    # docstring). `directives_completion.build_reconcile_completion_
    # commits_directive` sets `depends_on` to a DIRECTIVE id
    # (`"d-complete-entry"`, its arg-token producer), never a judgment
    # point (module docstring, deviation 3); the gate resolves that case
    # itself now rather than this loop special-casing it (former
    # `is_producer_dependency` local, retired — commit `82f8fa4f`'s
    # workaround is now the shared, tested behavior). Assert the two
    # namespaces are disjoint once per envelope so an id collision is a
    # loud producer bug, not a silent precedence accident.
    assert_disjoint_dependency_namespaces(jp_by_id, directive_ids)

    pre_mutation_breach = budget_check_pre_mutation(composition_budget)
    if pre_mutation_breach is not None:
        return int(WorkstreamApplyExitCode.DIRECTIVE_FAILED), {
            "landed": [],
            "blocked": [],
            "blocked_remedy": {},
            "failed": [
                {
                    "id": "budget-breach:pre-mutation",
                    "error": pre_mutation_breach,
                }
            ],
            "degraded": [],
            "results": [],
            "budget_breach": pre_mutation_breach,
        }

    landed: list[str] = []
    blocked: list[str] = []
    blocked_remedy: dict[str, Any] = {}
    failed: list[dict[str, Any]] = []
    degraded: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    stdout_by_id: dict[str, str] = {}
    alias_report: dict[str, Any] = {}
    unfilled_entry: Optional[tuple[str, str]] = None
    discharged: dict[str, str] = {}
    replayed: dict[str, str] = {}
    _resolved_repo_root: list[Optional[Path]] = [repo_root]
    _repo_root_resolved: list[bool] = [repo_root is not None]

    # Whole-run admission pre-pass (F1, cold review 2026-08-19): an
    # un-admitted `cli` must fail the WHOLE run before any directive
    # dispatches, mirroring `apply_base.execute_directives`'s own
    # whole-list pre-validation — never degrade to a per-directive
    # skip-and-continue on an admission/manifest-membership refusal. This
    # is admission-only (`_resolve_cli` raising `UnrecognizedDirective`);
    # the per-directive halt contract below (gates, non-zero exits,
    # `best_effort`) is untouched. Scope, stated because the first cut of
    # this pre-pass widened it silently: every directive that CAN dispatch in
    # this run is checked, including a gate-blocked one; an `already_satisfied`
    # directive is skipped, because it cannot.
    try:
        for directive in directives:
            # An `already_satisfied` directive ran in an earlier pass and hits
            # `continue` below without ever dispatching, so its verb name is
            # never resolved by the main loop either. Admission-checking it here
            # would refuse the WHOLE run over a name that cannot dispatch --
            # a false refusal on a replayed directive whose verb has since left
            # `ASSEMBLER_DISPATCHABLE` (slice-B review finding 1, 2026-08-20).
            # A gate-blocked directive is deliberately NOT skipped: it is still
            # a live member of this run's list and dispatches the moment its
            # gate resolves, so an un-admitted verb there is a structurally
            # invalid list, which is exactly what this pre-pass exists to catch.
            if directive.get("already_satisfied") or directive.get(DISCHARGED_BY_KEY):
                continue
            _resolve_cli(directive["cli"])
    except UnrecognizedDirective as exc:
        return int(WorkstreamApplyExitCode.DIRECTIVE_FAILED), {
            "landed": [],
            "blocked": [],
            "blocked_remedy": {},
            "failed": [{"id": None, "error": str(exc)}],
            "degraded": [],
            "results": [],
        }

    def _lazy_repo_root() -> Optional[Path]:
        # Resolved at most once per `_execute_directives` call, only when a
        # directive that actually landed needs it for the gate verdict
        # memo — see this function's own "Gate verdict memo" docstring
        # paragraph. A `list` cell (not a plain local) so this nested
        # function can both read and write it under Python's closure rules.
        if not _repo_root_resolved[0]:
            _resolved_repo_root[0] = resolve_repo_root()
            _repo_root_resolved[0] = True
        return _resolved_repo_root[0]

    for directive in directives:
        if directive.get("already_satisfied"):
            landed.append(directive["id"])
            # Defect C (docs/plans/2026-08-08-a-best-effort-directive-
            # cannot-fail-a-ce.md, chunk C1): register the producer with an
            # empty captured-stdout value even though it never dispatched
            # this pass, so a `{<id>.landed}` token naming it resolves
            # instead of falsely reporting "did not land" — see module
            # docstring, deviation 3.
            stdout_by_id[directive["id"]] = ""
            continue

        if directive.get(DISCHARGED_BY_KEY):
            discharged[directive["id"]] = directive[DISCHARGED_BY_KEY]
            stdout_by_id[directive["id"]] = (
                _discharged_entry_path(directive, _lazy_repo_root)
                if directive["id"] == _COMPLETE_ENTRY_DIRECTIVE_ID
                else ""
            )
            continue

        try:
            gate_open = _directive_gate_open(directive, jp_by_id, decisions, directive_ids)
        except Exception as exc:  # noqa: BLE001 - malformed envelope is per-directive
            failed.append({"id": directive["id"], "error": f"gate evaluation error: {exc}"})
            continue
        if not gate_open:
            blocked.append(directive["id"])
            blocked_remedy[directive["id"]] = _build_blocked_remedy_entry(directive, jp_by_id, decisions)
            continue

        _emit_progress(f"{directive['id']} ({directive['cli']})")

        resolved_args, token_error = _resolve_arg_tokens(directive.get("args", []), stdout_by_id)
        if token_error is not None:
            failed.append(
                {
                    "id": directive["id"],
                    "error": f"unresolved inter-directive token: {token_error}",
                }
            )
            continue

        if directive["id"] == _COMPLETE_ENTRY_DIRECTIVE_ID:
            resolved_args = _rekey_complete_entry_args(resolved_args, decisions)

        started = time.monotonic()
        try:
            result = _dispatch_directive(directive, args=resolved_args)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - closed-table dispatch failure; a script exiting at import is still one directive's failure
            _emit_progress(f"{directive['id']} raised after {time.monotonic() - started:.1f}s")
            entry = {"id": directive["id"], "error": str(exc) or type(exc).__name__}
            if directive.get("best_effort"):
                degraded.append(entry)
            else:
                failed.append(entry)
            budget_advisory_mid_directive(composition_budget, directive["id"])
            continue
        budget_advisory_mid_directive(composition_budget, directive["id"])
        _emit_progress(
            f"{directive['id']} exited {result.get('exit_code', 0)} "
            f"in {time.monotonic() - started:.1f}s"
        )
        if result.get("exit_code", 0) != 0:
            error = f"{directive['cli']} exited {result['exit_code']} (args={result.get('args', [])})"
            exit_class_note = describe_exit_class(
                CliExitClass(result.get("exit_class", CliExitClass.RETURNED.value))
            )
            if exit_class_note:
                error = f"{error} — {exit_class_note}"
            captured_stderr = (result.get("stderr") or "").strip()
            if captured_stderr:
                error = f"{error} — stderr: {captured_stderr}"
            entry = {"id": directive["id"], "error": error}
            if directive.get("best_effort"):
                degraded.append(entry)
            else:
                failed.append(entry)
            results.append(result)
            continue
        if directive["id"] == _COMPLETE_ENTRY_DIRECTIVE_ID:
            fill_error = _fill_completion_entry_surfaces(
                _lazy_repo_root(), result.get("stdout", ""), decisions, review_notes_section
            )
            aliased = decision_keys.resolve_entry_surfaces(decisions).aliased
            if aliased:
                alias_report["aliased"] = list(aliased)
            if fill_error is not None:
                failed.append({"id": directive["id"], "error": fill_error})
                results.append(result)
                printed = (result.get("stdout") or "").strip().splitlines()
                if printed:
                    unfilled_entry = (printed[0].strip(), fill_error)
                continue
        results.append(result)
        landed.append(directive["id"])
        stdout_by_id[directive["id"]] = result.get("stdout", "")
        replay_line = next(
            (
                ln.strip()
                for ln in (result.get("stdout") or "").splitlines()
                if ln.startswith("already_satisfied ")
            ),
            None,
        )
        if directive["id"].startswith("d-ship-consumed-handoff:") and replay_line:
            replayed[directive["id"]] = replay_line

        gate_root = _lazy_repo_root()
        if gate_root is not None:
            if not _repo_identity_checked[0]:
                _repo_identity_checked[0] = True
                repo_identity_gate = compute_repo_identity_gate(gate_root, sid)
                if _repo_root_was_cwd_derived and repo_identity_gate["verdict"] == "MISMATCH":
                    raise TransportFailure(repo_identity_gate["message"])
            try:
                directives_review.record_gate_verdict_if_passed(
                    gate_root, directive, result.get("exit_code", 0), result.get("stdout", "")
                )
            except OSError:
                # Memo write is best-effort — see this function's own "Gate
                # verdict memo" docstring paragraph. A failure here degrades
                # to "the next pass re-walks," never to a reported failure.
                pass

    report = {
        "landed": landed,
        "blocked": blocked,
        "blocked_remedy": blocked_remedy,
        "failed": failed,
        "degraded": degraded,
        "results": results,
        "discharged": discharged,
    }
    if replayed:
        report["already_satisfied_directives"] = replayed

    # The one `stdout_by_id` value that outlives this function. `apply()`'s
    # close-commit tail folds the sha it lands into the completion entry
    # `d-complete-entry` just wrote, and that entry's path is knowable only at
    # runtime (today's date, plus a chain-slug idempotency guard that may
    # resolve to an entry under a different date entirely) -- which is why the
    # CLI prints it and why nothing here re-derives it. Named explicitly
    # rather than exporting the whole accumulator: `stdout_by_id` carries
    # every directive's captured output, and a report is not the place for it.
    completion_entry_stdout = (stdout_by_id.get(_COMPLETE_ENTRY_DIRECTIVE_ID) or "").strip()
    if completion_entry_stdout:
        report["completion_entry_path"] = completion_entry_stdout.splitlines()[0].strip()
        report["completion_entry_filled"] = True
    elif unfilled_entry is not None:
        report["completion_entry_path"] = unfilled_entry[0]
        report["completion_entry_filled"] = False
        report["completion_entry_fill_error"] = unfilled_entry[1]
    if alias_report:
        report["decision_keys"] = alias_report

    if failed and landed:
        return int(WorkstreamApplyExitCode.PARTIAL_MUTATION), report
    if failed:
        return int(WorkstreamApplyExitCode.DIRECTIVE_FAILED), report
    if blocked:
        return int(WorkstreamApplyExitCode.HALTED_AT_JUDGMENT), report
    post_mutation_breach = budget_check_post_mutation(composition_budget)
    if post_mutation_breach is not None:
        report["budget_breach"] = post_mutation_breach
    return int(WorkstreamApplyExitCode.SUCCESS), report


# ---------------------------------------------------------------------------
# Close-commit tail (DR-358, docs/plans/2026-08-25-the-close-ceremony-
# rebuilt-from-the-requirement.md, chunk C13) -- the rebuilt `d-run-wsc-tail`
# wired at the seam the removed directive used to occupy. See
# `directives_commit_tail.py`'s own module docstring ("Step 3/3.5, 2026-08-23
# kill ... 2026-08-25 rebuild") for why this is an IN-PROCESS call here,
# never a re-added `directives[]` entry -- DR-358 rules a directive would add
# dispatch/argv/CLI-boundary overhead hard constraint 1's budget forbids for
# a call that is itself in-process.
# ---------------------------------------------------------------------------


def _resolve_close_commit_kwargs(
    decisions: dict[str, Any], sid: Optional[str]
) -> Optional[dict[str, Any]]:
    """The removed `d-close-tail-args` step's argument computation, merged
    into this one place per DR-358's own ruling on that row ("its
    requirement is entirely subsumed by `d-run-wsc-tail`'s ... rather than as
    a separate directive"). Every value is a caller-supplied, already-decided
    `decisions[...]` fact -- this function composes no message text and
    decides no path list itself, mirroring `run_close_commit`'s own Negative-
    spec one layer down.

    Returns `None` when there is nothing to commit: no caller-supplied
    `decisions["subject"]` (commit-message-authoring stays `judgments.py`'s
    call, never guessed here), or no resolved session id. This is the same
    "nothing to commit" gate the removed `jp-commit-subject-missing`/
    `jp-stage-paths-missing` judgment points formerly enforced in front of
    `d-run-wsc-tail` -- those points now have nothing left to gate (see
    `__init__.py`'s `build_directives` docstring, "Authoring-window halts in
    front of d-run-wsc-tail -- REMOVED"), so this is a plain data-
    availability check, not a re-implementation of a judgment point."""
    subject = decisions.get("subject")
    if not subject or not sid:
        return None
    return {
        "session_id": sid,
        "subject": subject,
        "prose": decisions.get("prose") or "",
        "deleted_paths": decisions.get("deleted_paths") or (),
        "kept_entries": decisions.get("kept_entries") or (),
        "stage_paths": decisions.get("stage_paths") or (),
        "governing_plan_slug": decisions.get("governing_plan_slug"),
        "deliverable_id": decisions.get("deliverable_id"),
        "attributed_session_id": decisions.get("attributed_session_id"),
    }


#: `_check_completion_entry_landed` states that mean the completion entry is
#: not durably committed. `unverified` is deliberately absent.
_ENTRY_NOT_LANDED_STATES = frozenset({"untracked", "uncommitted", "dirty"})


def _completion_entry_stage_path(
    worktree_root: "Union[Path, str]", entry_path: Optional[str]
) -> Optional[str]:
    """The repo-relative, forward-slash spelling of the completion entry
    `d-complete-entry` printed, or `None` when there is no entry or it lies
    outside the repository (nothing this commit may stage)."""
    if not entry_path:
        return None
    try:
        return _index_key(Path(worktree_root), entry_path)
    except (CommitRefused, OSError):
        return None


def _emit_waiver_receipt(
    worktree_root: "Union[Path, str]",
    decisions: dict[str, Any],
    sid: Optional[str],
    session_shape: dict[str, Any],
    error_sink: Optional[list[str]] = None,
) -> Optional[str]:
    """Writes the wsc receipt carrying the close's advisory-gate waivers and
    returns its repo-relative path; `None` when there is nothing to record
    (no waiver values, or no sid) or the write failed. A failure's message is
    appended to `error_sink`; nothing raises out of the close.

    The path is passed to `emit_receipt` explicitly: with `out_path=None` it
    reuses the session's latest receipt, so a second waiver-bearing close in
    one session would overwrite the first close's waivers. `scope_mode` stays
    empty because the close carries no derived light/full label."""
    from coordinator_core.workstream_complete import WAIVER_KEYS

    waivers = {
        k: sorted({str(x) for x in decisions.get(k) or ()}) for k in WAIVER_KEYS
    }
    waivers = {k: v for k, v in waivers.items() if v}
    if not waivers or not sid:
        return None

    from datetime import datetime, timezone

    from coordinator_core.ops.ceremony import receipt_emit
    from coordinator_core.ops.ceremony.pipeline_context import PipelineContext
    from coordinator_core.wire_paths import rel_id

    root = Path(worktree_root)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ctx = PipelineContext(
        ceremony="wsc",
        scope_mode="",
        disposition=session_shape.get("disposition", ""),
        consumed_handoff=session_shape.get("consumed_handoff", ""),
        sid=sid,
        waivers=waivers,
    )
    try:
        path, _tail = receipt_emit.emit_receipt(
            ctx,
            receipt_emit.default_receipt_path(root, "wsc", sid=sid, emitted_at=ts),
            repo_root=root,
            sid=sid,
            tail_phase="archival",
            receipt_phase="phase-2",
            emitted_at=ts,
        )
    except OSError as exc:
        if error_sink is not None:
            error_sink.append(str(exc))
        return None
    return rel_id(path, root)


def _run_close_commit_tail(
    worktree_root: "Union[Path, str]",
    decisions: dict[str, Any],
    sid: Optional[str],
    completion_entry_path: Optional[str] = None,
    extra_stage_paths: "Sequence[str]" = (),
    residue_snapshot: "Optional[close_residue.ResidueSnapshot]" = None,
    entry_unstaged_reason: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Invokes `directives_commit_tail.run_close_commit_and_release_claims`
    -- never bare `run_close_commit`, which releases neither claim (see that
    function's own docstring) -- at the seam the removed `d-run-wsc-tail`
    directive used to occupy: the terminal step of the close sequence,
    called unconditionally after `_execute_directives` returns, REGARDLESS
    of that pass's own `landed`/`blocked`/`failed` outcome.

    This unconditional placement is deliberate, not an oversight: DR-358
    rules that claim release fires "whether the commit step itself succeeded
    or failed" via `run_close_commit_and_release_claims`'s own `finally` --
    gating this call on an earlier directive's success would short-circuit
    that `finally` for every session whose close sequence hit an unrelated
    directive failure or blocked judgment point first, silently reintroducing
    the invisible-loss failure mode DR-358 closes.

    Returns `None` (no attempt made, nothing folded into the report) when
    `_resolve_close_commit_kwargs` finds no subject/sid to commit against.
    Otherwise always attempts the call and folds either its `PipelineResult`
    or a raised exception into a plain dict -- a raise here must not crash
    the whole `apply()` pass, since claim release has already run in the
    wrapped call's own `finally` by the time any exception reaches this
    frame."""
    kwargs = _resolve_close_commit_kwargs(decisions, sid)
    if kwargs is not None:
        # THE CEREMONY'S OWN ARTIFACT RIDES ITS OWN COMMIT, unconditionally.
        # The entry is authored by a sibling directive in this same pass, so
        # no caller has reason to name it in `decisions["stage_paths"]`, and
        # the tail's other sources never sweep it: left out, the pass exits 0
        # with the completion record an untracked worktree file.
        entry_rel = _completion_entry_stage_path(worktree_root, completion_entry_path)
        if entry_rel is not None:
            existing = list(kwargs.get("stage_paths") or ())
            if entry_rel not in {str(p).replace("\\", "/") for p in existing}:
                kwargs["stage_paths"] = existing + [entry_rel]
        if extra_stage_paths:
            existing = list(kwargs.get("stage_paths") or ())
            kwargs["stage_paths"] = existing + [
                p for p in extra_stage_paths if p not in existing
            ]
        # C2 (docs/plans/2026-08-30-the-close-ships-the-baton-it-closed.md):
        # ship-stamp the session's own delivered batons BEFORE the commit
        # call (constraint (b) — a pathspec commit re-reads the tree at
        # commit time, so a write landing after the call is silently
        # omitted), then fold the stamped paths into the SAME `stage_paths`
        # sequence this commit already stages. See
        # `directives_commit_tail`'s own module comment for the candidate
        # rule and the two validating writers this routes through.
        _claim_minted_batons(worktree_root, sid, decisions)
        ship_candidates = directives_commit_tail.resolve_ship_stamp_candidates(
            worktree_root, sid, decisions
        )
        ship_backups: dict[str, str] = {}
        if ship_candidates:
            ship_outcome, ship_backups = directives_commit_tail.apply_ship_stamps(
                worktree_root, ship_candidates
            )
            if ship_outcome.stamped_paths:
                existing = list(kwargs.get("stage_paths") or ())
                merged = existing + [
                    p for p in ship_outcome.stamped_paths if p not in existing
                ]
                kwargs["stage_paths"] = merged
        else:
            # RAN, FOUND NOTHING TO DO -- distinguishable from "never ran"
            # per the plan's Anti-scope (the retired design's
            # `empty_consumed_set` flag had no reader; this one is read by
            # `apply()`'s own report, below). `resolve_ship_stamp_candidates`
            # always executes whenever a commit is being attempted at all.
            # shared constant instead of a second inline construction, so the
            # two sites cannot drift on field values.
            ship_outcome = directives_commit_tail.EMPTY_SHIP_STAMP_OUTCOME

        # THE NON-SHIPPED HALF OF THE SAME FORK, and it is here because its
        # absence was the whole defect. `resolve_ship_stamp_candidates` above
        # positively selects `disposition == "shipped"`; `closed`/`abandoned`/
        # `continued` fall through it by design (nothing delivered, so nothing
        # may claim `shipped_in`) -- and until this block existed they fell
        # through to NOTHING AT ALL: no terminal stamp, no claim release. A
        # baton closed on any non-shipped disposition stayed
        # `deployment_state: in_flight` with its ledger claim held, which is
        # indistinguishable to every downstream reader from live work. That is
        # what let a later `/pickup` in the same session read a closed baton as
        # inheritable and supersede the newly picked-up baton into an empty
        # placeholder scaffold.
        # Same placement rule as the ship half for the same reason: the write
        # must land BEFORE the commit call, because a pathspec commit re-reads
        # the tree at commit time. Same fold into the same `stage_paths`.
        # `apply_close_stamps` performs the stamp and the claim release in that
        # order internally -- the sequence is load-bearing, never incidental:
        # the reverse leaves a window where the record reads "claim gone, still
        # live", which is exactly the input `pickup_assemble`'s resume path acts
        # on. See `directives_commit_tail.apply_close_stamps`.
        close_candidates = directives_commit_tail.resolve_close_stamp_candidates(
            worktree_root, sid, decisions
        )
        dropped_dispositions = directives_commit_tail.dropped_disposition_diagnostics(
            worktree_root, sid, decisions
        )
        close_backups: dict[str, str] = {}
        if close_candidates:
            close_outcome, close_backups = directives_commit_tail.apply_close_stamps(
                worktree_root, close_candidates
            )
            if close_outcome.disposed_paths:
                existing = list(kwargs.get("stage_paths") or ())
                merged = existing + [
                    p for p in close_outcome.disposed_paths if p not in existing
                ]
                kwargs["stage_paths"] = merged
        else:
            # RAN, FOUND NOTHING TO DISPOSE -- distinguishable from "never ran",
            # exactly as the ship half above.
            close_outcome = directives_commit_tail.EMPTY_CLOSE_STAMP_OUTCOME
    if kwargs is None:
        # A SKIP IS REPORTED, NEVER SILENT (2026-08-27). This used to return
        # `None`, and `apply()` then folded nothing into the report at all: a
        # session that closed with no `decisions["subject"]` got exit 0, no
        # commit, and no record anywhere that a commit had been declined or
        # why. That is indistinguishable, to an operator and to any downstream
        # reader of the report, from a commit step that ran and found nothing
        # -- and it is one of the two mechanisms behind fleet reports of "the
        # close commit isn't running".
        #
        # The SKIP ITSELF is correct and unchanged: commit-message authoring is
        # `judgments.py`'s call and is never guessed here, so absent a
        # caller-supplied subject there is genuinely nothing to commit. Only
        # its invisibility was the defect. `attempted: False` distinguishes
        # this from every attempted-commit shape, and carries no
        # `commit_failed` key, so the exit-code arm in `apply()` reads it as
        # falsy and leaves SUCCESS standing -- a declined commit is not a
        # failed one.
        missing = "subject" if not decisions.get("subject") else "session-id"
        return {
            "attempted": False,
            "skipped": f"close-commit:no-{missing}",
            "diagnostics": [
                f"close commit not attempted: no {missing} resolved; "
                "commit-message authoring is the caller's, never guessed here",
                *directives_commit_tail.dropped_disposition_diagnostics(
                    worktree_root,
                    sid,
                    decisions,
                    skipped_reason=f"close commit not attempted (missing decisions.{missing})",
                ),
            ],
        }
    try:
        result = directives_commit_tail.run_close_commit_and_release_claims(
            worktree_root, residue_snapshot=residue_snapshot, **kwargs
        )
    except Exception as exc:  # noqa: BLE001 - closed call, fold rather than crash
        # WRITE-LANDS-THEN-COMMIT-FAILS: a raise here means the commit's own
        # outcome is unknown/failed -- any ship-stamp write already landed on
        # disk (see the block above) rides no commit, so it is reverted
        # rather than left standing for the archival sweep to act on.
        # `ship_outcome` is always a
        # value here (never None): both branches above assign one, and the
        # `kwargs is None` path already returned before this frame is
        # reached. Dropped the dead `is not None` guard.
        if ship_outcome.stamped_paths:
            directives_commit_tail.revert_ship_stamps(
                worktree_root, ship_outcome.stamped_paths, ship_backups
            )
        # The disposal half rides the SAME commit, so it takes the same
        # revert on the same unknown/failed outcome. Leaving a baton stamped
        # terminal on a commit that never landed is the worse direction: the
        # record would read disposed while the work is still live.
        if close_outcome.disposed_paths:
            directives_commit_tail.revert_close_stamps(
                worktree_root, close_outcome.disposed_paths, close_backups
            )
        return {"attempted": True, "commit_failed": True, "error": str(exc)}

    report = {
        "attempted": True,
        "commit_failed": result.commit_failed,
        "committed_sha": result.committed_sha,
        "pushed": result.pushed,
        "integrity_breach": result.integrity_breach,
        "diagnostics": list(result.diagnostics),
    }
    # `ship_outcome` is always-a-value
    # here (see the earlier guard's own note); dropped the equivalent dead
    # `is not None` check that used to wrap this block.
    # WRITE-LANDS-THEN-COMMIT-FAILS: the stamp is durable only once this
    # commit is KNOWN to have succeeded -- a failed/refused commit
    # (commit_failed True) or a no-op (no committed_sha, e.g. nothing
    # else to stage) leaves the ship-stamp write with no commit carrying
    # it, so it is reverted rather than reported as landed.
    if result.commit_failed or not result.committed_sha:
        directives_commit_tail.revert_ship_stamps(
            worktree_root, ship_outcome.stamped_paths, ship_backups
        )
        directives_commit_tail.revert_close_stamps(
            worktree_root, close_outcome.disposed_paths, close_backups
        )
        reverted = ship_outcome.stamped_paths
        close_reverted = close_outcome.disposed_paths
        landed = ()
        close_landed = ()
    else:
        reverted = ()
        close_reverted = ()
        landed = ship_outcome.stamped_paths
        close_landed = close_outcome.disposed_paths
    report["ship_stamp"] = {
        "attempted": ship_outcome.attempted,
        "stamped": list(landed),
        "reverted": list(reverted),
        "skipped": list(ship_outcome.skipped_paths),
        "diagnostics": [*ship_outcome.diagnostics, *dropped_dispositions],
    }
    # Reported on its own key rather than folded into `ship_stamp`: a
    # disposal is not a ship, and a reader counting shipped batons must not
    # see closed ones in that number.
    report["close_stamp"] = {
        "attempted": close_outcome.attempted,
        "disposed": list(close_landed),
        "reverted": list(close_reverted),
        "skipped": list(close_outcome.skipped_paths),
        "diagnostics": list(close_outcome.diagnostics),
    }
    if not result.commit_failed and not result.committed_sha:
        # Read after the stamp reverts above. No sha is a landed close only
        # when every stage path already matches HEAD (an idempotent re-close);
        # a path still dirty means the commit did not land what it meant to.
        stage_paths = [str(p).replace("\\", "/") for p in kwargs.get("stage_paths") or ()]
        states = close_residue.landing_states(worktree_root, stage_paths)
        not_landed = [
            p
            for p, state in states.items()
            if state not in (close_residue.LANDED, close_residue.ABSENT)
        ]
        if not_landed:
            report["not_landed"] = not_landed
        elif stage_paths:
            report["already_landed"] = True
            report["already_satisfied"] = True
        else:
            causes = [str(d) for d in result.diagnostics]
            if entry_unstaged_reason:
                causes.append(entry_unstaged_reason)
            report["commit_failed"] = True
            report["nothing_committed"] = True
            report["error"] = "close commit attempted but nothing was committed" + (
                f": {'; '.join(causes)}" if causes else ""
            )
    return report


def _check_completion_entry_landed(
    worktree_root: "Union[Path, str]", entry_path: Optional[str]
) -> Optional[dict[str, Any]]:
    """Post-commit assertion that the completion entry this pass produced is
    tracked in HEAD and its worktree bytes match it. Zero git spawns.

    Returns `None` when the pass produced no entry. Otherwise
    `{"path", "state"}` with `state` one of `landed`, `untracked` (not in the
    index), `uncommitted` (staged, absent from HEAD), `dirty` (tracked, but
    index or worktree differs from HEAD), or `unverified` (the index, HEAD or
    worktree could not be read, or the byte comparison declined). Only
    `untracked`/`uncommitted`/`dirty` are failures -- a check that cannot
    answer must not turn a landed close red.

    "Clean" compares worktree to index by stat, settled by
    `content_matches_index_sha` for a stat mismatch, and index to HEAD by
    `(mode, sha)`: two hops, because HEAD is the only durable side."""
    rel = _completion_entry_stage_path(worktree_root, entry_path)
    if rel is None:
        return None
    state = close_residue.landing_states(worktree_root, [rel])[rel]
    if state == close_residue.DELETED:
        state = close_residue.DIRTY
    elif state == close_residue.ABSENT:
        state = close_residue.UNVERIFIED
    return {"path": rel, "state": state}


def _fold_failure(report: dict[str, Any], failure_id: str, error: str, **detail: Any) -> None:
    """Appends one `failed` entry. Every non-success downgrade of apply's exit
    goes through here, so `failed` is never empty beside a non-success exit."""
    report.setdefault("failed", []).append({"id": failure_id, "error": error, **detail})


def _post_close_peer_claimed(worktree_root: "Union[Path, str]", sid: str) -> set[str]:
    """Paths a live peer touch-claims, for the residue reading's `contested`
    split. Empty when the peer read is unavailable: an unreadable peer set
    must not hide the session's own residue."""
    try:
        return directives_commit_tail.live_peer_touch_claimed_paths(worktree_root, sid)
    except directives_commit_tail.PeerAttributionUnavailable:
        return set()


def _fold_close_residue(
    report: dict[str, Any],
    envelope: dict[str, Any],
    worktree_root: "Union[Path, str]",
    sid: Optional[str],
    snap: "close_residue.ResidueSnapshot",
    decisions: Optional[dict[str, Any]] = None,
) -> None:
    """Sets `report["completion_verdict"]` from the post-close residue readings
    plus the brief envelope's census gates (the plan-only gates read
    not-applicable when `decisions` answers `no-governing-plan` with
    `no-plan-governed`), and folds an `open` residue reading
    into `report["failed"]`. `snap` was taken before the close commit released
    the session's claims; `excluded` is empty because anything owned and still
    dirty after the commit is residue."""
    owned = close_residue.owned_uncommitted_payload(worktree_root, snap)
    if owned["verdict"] == "open" and sid:
        owned = close_residue.owned_uncommitted_payload(
            worktree_root, snap, peer_claimed=_post_close_peer_claimed(worktree_root, sid)
        )
    batons = close_residue.unstamped_run_batons_payload(worktree_root, snap)

    gates = envelope.get("gates") or {}
    readers = {
        "completeness_checklist": _completion_verdict.completeness_checklist,
        "open_spine_row_worklist": _completion_verdict.open_spine_row_worklist,
        "consumed_handoff_completeness": _completion_verdict.consumed_handoff_completeness,
        "landed_reconciliation": _completion_verdict.landed_reconciliation,
        "review_scale": _completion_verdict.review_scale,
    }
    plan_less = _completion_verdict.no_plan_governed(decisions)
    readings = {
        name: (
            _completion_verdict.plan_only_not_applicable(name)
            if plan_less and name in _completion_verdict.PLAN_ONLY_GATES
            else reader(gates[name])
        )
        for name, reader in readers.items()
        if name in gates
    }
    readings[_completion_verdict.OWNED_UNCOMMITTED] = _completion_verdict.owned_uncommitted(owned)
    readings[_completion_verdict.UNSTAMPED_RUN_BATONS] = _completion_verdict.unstamped_run_batons(batons)
    report["completion_verdict"] = _completion_verdict.compose_completion_verdict(readings)

    if readings[_completion_verdict.OWNED_UNCOMMITTED].status == "open":
        _fold_failure(
            report,
            "close-residue:owned-uncommitted",
            f"session still owns {len(owned['items'])} file(s) not committed",
            paths=list(owned["items"]),
            contested=list(owned["contested"]),
        )
    if readings[_completion_verdict.UNSTAMPED_RUN_BATONS].status == "open":
        _fold_failure(
            report,
            "close-residue:unstamped-baton",
            f"session still holds {len(batons['items'])} run baton(s) not stamped",
            batons=list(batons["items"]),
        )


def _run_completion_entry_fold(
    worktree_root: "Union[Path, str]",
    entry_path: Optional[str],
    committed_sha: Optional[str],
) -> Optional[dict[str, Any]]:
    """Fold the sha this pass just committed into the `commits:` list of the
    completion entry `d-complete-entry` wrote earlier in the SAME pass.

    THE DEFECT THIS CLOSES: the fold itself has existed in
    `ops/ceremony/post_commit_tail.py` since 2026-08-30 and has never once
    run. It takes a caller-supplied entry path -- deliberately, because that
    path is a runtime value guarded by a chain-slug idempotency check nothing
    else may re-derive -- and no caller supplied one. `/execute-plan`'s
    close-out, the only live caller of that module's `run()`, writes no
    completion entry and so has no path to pass. THIS pass does: the entry
    was written minutes earlier by a directive whose CLI prints its path on
    stdout, and `_execute_directives` now carries that line out on the report.
    So the two halves are joined here, at the one seam where both the entry
    path and the sha are in hand.

    Placed AFTER `_run_close_commit_tail` and BEFORE
    `_push_cadence_report`, and gated -- unlike either of those -- on
    that commit having actually landed: without a sha there is nothing to
    fold, and folding a sha the ceremony failed to produce would write a
    commits list naming a commit that does not exist. Running before the push
    tail is what lets the fold's own follow-up commit publish in the same
    pass rather than waiting for the next session's push.

    Returns `None` when there is nothing to attempt (no entry path, no
    landed sha) -- nothing is folded into the report in that case, matching
    `_run_close_commit_tail`'s own shape for a step that did not run. The
    fold never raises: soft-fail is `post_commit_tail`'s own contract for
    this leg (a stale `commits:` list is the status quo ante, so this step
    can only improve on it), and a failure surfaces as a `failed` entry in
    the returned dict, never as a downgraded exit code for a ceremony whose
    commit landed."""
    if not entry_path or not committed_sha:
        return None
    from coordinator_core.ops.ceremony.post_commit_tail import fold_completion_entry_commit

    return fold_completion_entry_commit(Path(worktree_root), entry_path, committed_sha)


def _push_cadence_report(worktree_root: "Union[Path, str]") -> dict[str, Any]:
    """The close's push leg: publishing belongs to the warm engine's push
    cadence (DR-329, `warm.push_cadence`), never to an inline network call.

    `push_outstanding` carries a 120s retry ceiling, above the 30s warm
    dispatch backstop (`ipc.DISPATCH_TIMEOUT_SECS`), and a measured 2.1-2.5s
    of network round trip inside one apply. A prior round's committed,
    still-unpushed work is swept by the same cadence, so skipping the call
    loses nothing. `cadence-pending` is the success vocabulary
    (`compute_push_landed_gate`).

    `push_pending` is report-only: local commits the upstream lacks, with the
    command that publishes them. A failure reading it omits the key and is
    named in `push_pending_error`; a report leg never crashes a landed close."""
    report: dict[str, Any] = {
        "push_status": "cadence-pending",
        "acted": [],
        "skipped": [],
        "failed": [],
        "unconfirmed": [],
    }
    try:
        pending = push_pending.push_pending(worktree_root)
    except Exception as exc:  # noqa: BLE001 - report leg must not crash a landed close
        report["push_pending_error"] = f"{type(exc).__name__}: {exc}"
    else:
        if pending is not None:
            report["push_pending"] = pending
    return report


# ---------------------------------------------------------------------------
# No-commit row guard (coordinator-content-repo docs/plans/2026-07-29-pm-approved-
# provenance-write-time-closure-gate.md, chunk C13) -- see module docstring
# § No-commit row guard for the design rationale and why this lives in
# `apply()` rather than `__init__.py`'s `brief()`/`_build_preserved_
# judgment_points`.
# ---------------------------------------------------------------------------


def _no_commit_row_judgment(
    decisions: dict[str, Any], root: Path
) -> Optional[dict[str, Any]]:
    """Surfaces `jp-no-commit-row-disposition` (`judgments.
    build_no_commit_row_disposition_judgment_point`) when the governing
    plan has a commit-required task-spine row (disposition `open`/`coded`)
    this session's commit-coverage oracle found no covering commit for,
    AND that row is not already named in `decisions["no_commit_row_
    dispositions"]` (the EM's already-recorded classification -- a mapping
    of row-id -> one of `shipped`/`spun-off`/`backlogged`/`wont-do`/
    `carried-forward`, supplied back by the caller once the judgment is
    answered).

    Reuses `coordinator_core.execute_plan_assemble.close_out_and_stamp.
    _determine_shipped` verbatim (the SAME oracle `/execute-plan` Phase 4's
    close-out already trusts for "did every commit-required chunk-id land a
    commit") rather than re-deriving a second git-log scan -- per this
    chunk's own governing instruction: duplicating commit-scanning logic is
    the desync hazard this plan keeps hitting. `_determine_shipped` already
    handles the absent-spine (nothing to check) and malformed-spine (fails
    loud via its own `error` return, treated here as "cannot judge, do not
    guess" and skipped rather than guessed past) cases -- none of that is
    reimplemented here.

    C3 (2026-08-21, "the close ceremony stops paying for the join"):
    `_determine_shipped` no longer returns a `join_provenance` string --
    the commit-subject/`Deliverable-Id` join it once classified is deleted.
    Its evidence-source-absent case (formerly `JOIN_PROVENANCE_NO_EVIDENCE_
    SOURCE`) still always returns an empty `missing_chunk_ids` too (the
    no-spine/no-ledger case has nothing to name as missing), so this guard
    still returns `None` for it via the `not missing_chunk_ids` check below
    without any special-casing.

    Governing-plan resolution reuses `directives_lessons_plan.
    resolve_governing_plan_with_source` (the SAME function `__init__.py`'s
    own `brief()` calls) rather than a second plan-locate implementation.
    The one case this narrows relative to `brief()`'s own resolution: the
    chain-terminal consumed-handoff `governing_plan:` frontmatter leg is
    not threaded through here (that leg lives behind `__init__.py`'s own
    session-shape gate machinery, out of this chunk's file scope -- see
    module docstring), so an explicit `decisions["governing_plan_slug"]`/
    `["governing_plan_path"]` (or the fixed `tasks/todo.md`/`tasks/plan.md`
    fallback) is what this guard can see; a plan resolved ONLY via the
    consumed-handoff leg is not checked by this guard. Returns `None`
    (nothing to check) rather than guessing in that case -- the safe
    failure direction for a guard, per this same fix's own posture on
    every other conservative choice.

    Returns `None` when: no governing plan resolves, the plan text cannot
    be read, `_determine_shipped` reports an error (malformed spine or a
    broken git-log query -- fails loud elsewhere, never guessed past
    here), every commit-required row already has a covering commit, or
    every row missing one is already named in `decisions["no_commit_row_
    dispositions"]`. Otherwise returns the built judgment point for the
    still-unresolved row-id subset.

    `judgments.build_no_commit_row_disposition_judgment_point` is called
    with `unresolved` alone (C3, 2026-08-21) -- no `join_provenance` to
    thread through any more; that builder's own `join_provenance` parameter
    keeps its `"joined"` default and its pre-existing evidence wording."""
    governing_plan, _source = directives_lessons_plan.resolve_governing_plan_with_source(
        root, decisions
    )
    if governing_plan is None:
        return None
    try:
        plan_text = governing_plan.path.read_text(encoding="utf-8")
    except OSError:
        return None

    _is_shipped, missing_chunk_ids, _evidence_backed, error = _determine_shipped(
        plan_text, str(governing_plan.path), root
    )
    if error is not None or not missing_chunk_ids:
        return None

    already_resolved = decisions.get("no_commit_row_dispositions") or {}
    unresolved = [cid for cid in missing_chunk_ids if cid not in already_resolved]
    if not unresolved:
        return None
    from coordinator_core.execute_plan_assemble.close_out_and_stamp import _parse_spine_rows
    from coordinator_core.ops.dispatch_emit.spine_read import _has_uncleared_execution_gate

    rows, _ = _parse_spine_rows(plan_text, str(governing_plan.path))
    gated = [
        r["id"] for r in rows or []
        if isinstance(r, dict) and r.get("id") in unresolved and _has_uncleared_execution_gate(r)
    ]
    return _judgments.build_no_commit_row_disposition_judgment_point(unresolved, gated_row_ids=gated)


def apply(*, decisions: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
    """`apply()` — recomputes the brief in-process (never trusts a
    caller-supplied decision object) and executes every execution-ready
    `directives[]` entry per the halt contract. `decisions` is the EM-
    resolved `{judgment_point_id: {disposition, ...}}` map — omitted
    entries leave their gated directives blocked, not auto-fired.

    Unlike `workday_complete.apply`/`workweek_complete.apply` (whose
    `brief()` returns `(exit_code, envelope)`), `workstream_complete.
    brief()` returns the envelope `Mapping` directly and raises
    `TransportFailure` on a resolution failure (see module docstring,
    deviation 1) — that exception is the one this function's `try` guards.

    Constructs a fresh composition budget (never module-level — see
    `telemetry.composition_record`'s own PER-CALL FACTORY note) and flushes
    exactly one record for it in a `finally`, regardless of outcome
    (§ `flush_composition_record`'s own docstring) — including the
    no-commit-row-guard and TRANSPORT_FAIL early returns below, neither of
    which reaches the directive loop.
    """
    composition_budget = make_fleet_budget("workstream_complete")
    outcome = "directive_failed"
    exit_label = None
    try:
        try:
            envelope = brief(decisions=decisions)
        except TransportFailure as exc:
            brief_transport_fail_report = {
                "error": str(exc),
                "landed": [],
            }
            exit_label = exit_code_label(
                int(WorkstreamApplyExitCode.TRANSPORT_FAIL), brief_transport_fail_report
            )
            return int(WorkstreamApplyExitCode.TRANSPORT_FAIL), brief_transport_fail_report

        directives = envelope.get("directives", [])
        post_close = [d for d in directives if d.get(AFTER_CLOSE_COMMIT_KEY)]
        directives = [d for d in directives if not d.get(AFTER_CLOSE_COMMIT_KEY)]
        judgment_points = envelope.get("judgment_points", [])
        effective_decisions = decisions if decisions is not None else envelope.get("decisions", {})

        refused_keys = decision_keys.refused_decision_keys(effective_decisions)
        if refused_keys:
            refused_keys_report = {
                "error": decision_keys.refusal_message(refused_keys),
                "refused_decision_keys": list(refused_keys),
                "landed": [],
                "blocked": [],
                "blocked_remedy": {},
                "failed": [],
                "results": [],
            }
            exit_label = exit_code_label(
                int(WorkstreamApplyExitCode.HALTED_AT_JUDGMENT), refused_keys_report
            )
            return int(WorkstreamApplyExitCode.HALTED_AT_JUDGMENT), refused_keys_report

        # No-commit row guard (C13) — checked BEFORE dispatch, not woven into
        # the ordinary directive halt contract above: this judgment gates the
        # WHOLE apply (no directive names it in `depends_on`), because a
        # no-commit row's disposition is a scope question, not a step any
        # single directive's execution depends on. See `_no_commit_row_
        # judgment`'s own docstring for why this recomputes governing-plan
        # resolution here rather than reading it back out of `envelope` (that
        # value never made it into the envelope's own shape — see module
        # docstring § No-commit row guard).
        artifact_path = envelope.get("artifact", {}).get("path")
        if artifact_path:
            pending_jp = _no_commit_row_judgment(effective_decisions, Path(artifact_path))
            if pending_jp is not None:
                no_commit_row_report = {
                    "error": (
                        "task-spine row(s) with no covering commit require an explicit "
                        "disposition (shipped/spun-off/backlogged/wont-do/carried-forward) "
                        "in decisions['no_commit_row_dispositions'] before this workstream "
                        "can close — see judgment_points[0]"
                    ),
                    "judgment_points": [pending_jp],
                    "landed": [],
                    "blocked": [pending_jp["id"]],
                    "blocked_remedy": {},
                    "failed": [],
                    "results": [],
                }
                exit_label = exit_code_label(
                    int(WorkstreamApplyExitCode.HALTED_AT_JUDGMENT), no_commit_row_report
                )
                return int(WorkstreamApplyExitCode.HALTED_AT_JUDGMENT), no_commit_row_report

        undecided_notes_jp = next(
            (jp for jp in judgment_points if jp.get("id") == "jp-review-notes-undecided"), None
        )
        if undecided_notes_jp is not None:
            review_notes_report = {
                "error": (
                    "review notes (em_may_think_differently) lack written decisions -- set "
                    "decisions['review_note_decisions'] before this workstream can close; "
                    "see judgment_points[0]"
                ),
                "judgment_points": [undecided_notes_jp],
                "landed": [],
                "blocked": [undecided_notes_jp["id"]],
                "blocked_remedy": {},
                "failed": [],
                "results": [],
            }
            exit_label = exit_code_label(
                int(WorkstreamApplyExitCode.HALTED_AT_JUDGMENT), review_notes_report
            )
            return int(WorkstreamApplyExitCode.HALTED_AT_JUDGMENT), review_notes_report

        plan_resolution = envelope.get("preflight", {}).get("governing_plan_resolution") or {}
        review_notes = directives_completion.read_review_notes(
            Path(plan_resolution["path"]) if plan_resolution.get("path") else None
        )
        review_notes_section = (
            directives_completion.render_review_notes_section(review_notes, effective_decisions)
            if review_notes
            else ""
        )

        sid = envelope.get("preflight", {}).get("session_shape", {}).get("sid")
        try:
            exit_code, report = _execute_directives(
                directives,
                judgment_points,
                effective_decisions,
                sid=sid,
                composition_budget=composition_budget,
                review_notes_section=review_notes_section,
            )
        except TransportFailure as exc:
            # 2026-08-25 bug-backlog (a TransportFailure abort releases no
            # claim at all): this branch sits ABOVE the unconditional
            # `_run_close_commit_tail` seam below, so a transport failure out
            # of `_execute_directives` used to return without releasing
            # either claim class DR-358 requires -- a session that died here
            # looked, to every downstream reader, identical to one still
            # actively holding both claims. Best-effort, matching the same
            # release calls `_run_close_commit_tail`'s own unconditional
            # placement makes on every other exit path; neither helper ever
            # raises (see each one's own docstring), so this cannot turn a
            # transport failure into a worse one.
            worktree_root = envelope.get("artifact", {}).get("path")
            if worktree_root:
                directives_commit_tail._release_committed_path_claims(  # noqa: SLF001 - same best-effort release _run_close_commit_tail's own seam makes unconditionally
                    worktree_root, sid or "", effective_decisions.get("stage_paths") or ()
                )
                directives_commit_tail._release_governing_plan_claim(  # noqa: SLF001 - AC5 companion release, same seam
                    worktree_root, effective_decisions.get("governing_plan_slug")
                )
            execute_transport_fail_report = {
                "error": str(exc),
                "landed": [],
            }
            exit_label = exit_code_label(
                int(WorkstreamApplyExitCode.TRANSPORT_FAIL), execute_transport_fail_report
            )
            return int(WorkstreamApplyExitCode.TRANSPORT_FAIL), execute_transport_fail_report
        # DR-358, C13 (docs/plans/2026-08-25-the-close-ceremony-rebuilt-from-
        # the-requirement.md): the rebuilt `d-run-wsc-tail` close-commit step
        # -- an in-process call, never a re-added `directives[]` entry -- at
        # the seam the removed directive used to occupy. Called
        # UNCONDITIONALLY here, never gated on `exit_code`/`report` above --
        # see `_run_close_commit_tail`'s own docstring for why gating this on
        # an earlier directive's outcome would short-circuit DR-358's
        # unconditional claim-release ruling.
        worktree_root = envelope.get("artifact", {}).get("path")
        if worktree_root:
            completion_entry_path = report.get("completion_entry_path")
            entry_filled = report.get("completion_entry_filled", True)
            entry_unstaged_reason = (
                None
                if entry_filled or not completion_entry_path
                else f"completion entry {completion_entry_path} not staged: "
                f"{report.get('completion_entry_fill_error')}"
            )
            waiver_errors: list[str] = []
            waiver_receipt = _emit_waiver_receipt(
                worktree_root,
                effective_decisions,
                sid,
                envelope.get("preflight", {}).get("session_shape", {}),
                waiver_errors,
            )
            report["waiver_receipt"] = waiver_receipt
            if waiver_errors:
                report["waiver_receipt_error"] = waiver_errors[0]
            # Taken BEFORE the close commit: its `finally` releases the
            # session's whole claim surface, which is the set being measured.
            residue_snapshot = close_residue.snapshot(worktree_root, sid)
            close_commit_report = _run_close_commit_tail(
                worktree_root,
                _undischarged_ship_dispositions(effective_decisions, report.get("discharged") or {}),
                sid,
                completion_entry_path if entry_filled else None,
                extra_stage_paths=[waiver_receipt] if waiver_receipt else (),
                residue_snapshot=residue_snapshot,
                entry_unstaged_reason=entry_unstaged_reason,
            )
            if close_commit_report is not None:
                report["close_commit"] = close_commit_report
                if close_commit_report.get("commit_failed"):
                    _fold_failure(
                        report,
                        "close-commit:nothing-committed"
                        if close_commit_report.get("nothing_committed")
                        else "close-commit:commit-failed",
                        str(close_commit_report.get("error") or "close commit failed"),
                    )
                elif close_commit_report.get("not_landed"):
                    _fold_failure(
                        report,
                        "close-commit:not-landed",
                        "close commit produced no commit and stage paths are still not in HEAD",
                        paths=list(close_commit_report["not_landed"]),
                    )

            # The completion-entry commit-ledger fold -- see
            # `_run_completion_entry_fold`'s own docstring for why this seam
            # is where the entry path and the sha first exist together, and
            # why it sits between the commit and the push rather than after
            # both.
            fold_report = _run_completion_entry_fold(
                worktree_root,
                completion_entry_path if entry_filled else None,
                (close_commit_report or {}).get("committed_sha"),
            )
            if fold_report is not None:
                report["completion_entry_fold"] = fold_report

            # Asserted AFTER the fold, which rewrites the entry and lands its
            # own follow-up commit: only then is "tracked and clean" final. An
            # entry that is not is a close whose central artifact is one
            # `git clean` from gone, so it is never exit 0. PARTIAL_MUTATION
            # because the pass wrote the entry and did not land it.
            landing = _check_completion_entry_landed(worktree_root, completion_entry_path)
            if landing is not None:
                report["completion_entry_landing"] = landing
                if landing["state"] in _ENTRY_NOT_LANDED_STATES:
                    _fold_failure(
                        report,
                        f"completion-entry:{landing['state']}",
                        f"completion entry {landing['path']} is {landing['state']}, not committed",
                        path=landing["path"],
                    )

            _fold_close_residue(report, envelope, worktree_root, sid, residue_snapshot, effective_decisions)
            if report.get("failed") and exit_code == int(WorkstreamApplyExitCode.SUCCESS):
                exit_code = int(WorkstreamApplyExitCode.PARTIAL_MUTATION)

            # C4b (2026-08-25): the push leg `run_close_commit` itself never
            # attempts (push_mode=PUSH_MODE_NEVER, hard constraints 5/6) --
            # called unconditionally, matching `_run_close_commit_tail`'s own
            # placement, so a still-outstanding push from an earlier round
            # is not left behind by a session whose own commit attempt found
            # nothing new to commit.
            report["push"] = _push_cadence_report(worktree_root)

            # Only a close that completed and whose commit step ran clean has a
            # committed tree for these to act on. A halted, partial or failed
            # pass also reaches this line, as does one that attempted no commit.
            if (
                exit_code == int(WorkstreamApplyExitCode.SUCCESS)
                and (close_commit_report or {}).get("attempted")
                and not (close_commit_report or {}).get("commit_failed")
            ):
                report["post_close"] = _run_post_close_directives(post_close)
                # The fold above commits after the tail's own release, so a
                # path it touched would otherwise stay claimed.
                directives_commit_tail._release_committed_path_claims(  # noqa: SLF001 - same seam as the tail's own release
                    worktree_root, sid or "", ()
                )

            # A FAILED PUSH DOES NOT DOWNGRADE A SUCCEEDED COMMIT (2026-08-27).
            # This block used to read `push_status == "push-failed" and
            # exit_code == SUCCESS` -> `PARTIAL_MUTATION`, which made the
            # ceremony report partial mutation for a session whose commit had
            # landed cleanly. Fleet symptom: operators read exit 4 as "the
            # close commit never ran" and blamed `ceremony.wsc_tail`, an op
            # killed 2026-08-23 that cannot run at all.
            #
            # WHY THE DOWNGRADE IS WRONG, not merely noisy. `PARTIAL_MUTATION`
            # means this pass mutated some of what it set out to mutate and not
            # the rest -- a statement about THIS session's writes. A push
            # publishes commits that are already durably landed, including
            # earlier rounds' (the warm push cadence sweeps
            # a prior round's already-committed, still-unpushed work), so its
            # failure leaves this pass's mutations exactly as complete as they
            # were. It is a publication outcome, not a mutation outcome, and it
            # is separately owned: `push.outstanding` carries its own retry
            # ladder, branch gate and protected-branch policy, and can report
            # `push-failed` on a timeout AFTER the push already succeeded.
            #
            # NOT SUPPRESSED, RE-HOMED: the outcome stays fully reported in
            # `report["push"]` above, which is where a caller that cares about
            # publication reads it. What changes is only that it no longer
            # overwrites an exit code that describes the commit.
            #
            # Negative-spec: do not restore this by widening the condition to
            # some other push status. A push outcome must never be the thing
            # that decides `exit_code` here. If a future requirement genuinely
            # needs "closed but unpublished" to be visible in the exit status,
            # it takes its own code -- never `PARTIAL_MUTATION`, whose meaning
            # this block was borrowing and corrupting.

        exit_label = exit_code_label(exit_code, report)
        if exit_code == int(WorkstreamApplyExitCode.SUCCESS):
            outcome = "success"
        elif exit_code == int(WorkstreamApplyExitCode.PARTIAL_MUTATION):
            outcome = "partial_mutation"
        return exit_code, report
    finally:
        flush_composition_record(composition_budget, outcome, exit_code_label=exit_label)


def main(argv: list[str]) -> int:
    """`main()`'s `apply` dispatch arm — `--decisions <json>` (or its
    file-borne sibling `--decisions-file <path>`) is the one supported flag,
    mirroring `workday_complete.apply`/`workweek_complete.
    apply`'s CLI shape. Invoked via `workstream_complete.__init__._main_apply`
    (C3's `apply` subcommand wiring), never directly by an operator."""
    decisions: Optional[dict[str, Any]] = None
    from coordinator_core.workstream_complete import (
        merge_commits_flag,
        merge_plan_flag,
        take_commits_flag,
        take_plan_flag,
    )

    argv, plan_arg, plan_error = take_plan_flag(argv)
    if plan_error is not None:
        print(f"workstream-complete-apply: {plan_error}", file=sys.stderr)
        return int(WorkstreamApplyExitCode.TRANSPORT_FAIL)
    argv, commits_arg, commits_error = take_commits_flag(argv)
    if commits_error is not None:
        print(f"workstream-complete-apply: {commits_error}", file=sys.stderr)
        return int(WorkstreamApplyExitCode.TRANSPORT_FAIL)
    conflict = detect_conflicting_payload_channels(argv)
    if conflict is not None:
        print(f"workstream-complete-apply: {conflict}", file=sys.stderr)
        return int(WorkstreamApplyExitCode.TRANSPORT_FAIL)
    i = 0
    while i < len(argv):
        tok = argv[i]
        if (payload := resolve_json_payload_flag(argv, i)).consumed:
            if payload.error is not None:
                print(f"workstream-complete-apply: {payload.error}", file=sys.stderr)
                return int(WorkstreamApplyExitCode.TRANSPORT_FAIL)
            decisions = payload.value
            i += payload.consumed
        else:
            print(f"workstream-complete-apply: unrecognized argument {tok!r}", file=sys.stderr)
            return int(WorkstreamApplyExitCode.TRANSPORT_FAIL)

    decisions = merge_commits_flag(merge_plan_flag(decisions, plan_arg), commits_arg)
    exit_code, report = apply(decisions=decisions)
    # STDOUT IS THE JSON AND NOTHING ELSE -- both prose blocks are diagnostics,
    # and on stdout they broke `json.loads(stdout)` for every caller.
    for line in render_disabled_op_lines(report):
        print(line, file=sys.stderr)
    print(json.dumps(report, indent=2, sort_keys=True))
    # Flushed because stdout is block-buffered when piped: without it the
    # trailing stderr lines can reach a combined stream ahead of the JSON.
    sys.stdout.flush()
    for line in render_blocked_remedy_lines(report.get("blocked_remedy") or {}):
        print(line, file=sys.stderr)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
